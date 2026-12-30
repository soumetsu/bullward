"""Decimal-exact local paper ledger for Multi-Asset trading (Prompt 100).

Supports all 5 asset classes inside isolated ``ma_*`` tables (PAPER mode only):
- Spot fractional assets (Crypto, Fixed Income/Commodity ETFs)
- Binary YES/NO event contracts ($0.01-$0.99 collateral, $1.00/$0.00 expiry settlement)
- Margined long & short contracts (Futures with multipliers/ticks/initial+maintenance margin;
  Forex with exact USD notional/P&L conversion, pip/lot sizing & margin leverage)

Safety invariants:
- Entries refuse stale, future, delayed, crossed/one-sided, or indicative-only quotes,
  calendar blackout windows (e.g., CME Globex maintenance), and settled event contracts.
- Idempotent orders via UNIQUE(account_id, request_id).
- Atomic reduce-only position closes and in-place working stop/stop-limit transitions.
- Short SQLite BEGIN IMMEDIATE write transactions; zero network calls inside locks.
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable
from uuid import uuid4

from ..paper import stamp, transaction
from ..timeframes import INTERVAL_MINUTES
from . import calendars
from .feeds.forex import FOREX_BY_SYMBOL, fx_notional_usd, fx_quote_to_usd
from .feeds.futures import FUTURES_BY_SYMBOL, front_month_info
from .types import ASSET_CLASS_META, normalize_symbol, validate_asset_class

D = Decimal
ZERO = D("0")
ONE = D("1")

# Maximum quote age allowed for new entries by asset class (ms).
MAX_QUOTE_AGE_MS = {
    "crypto": 30_000,
    "events": 120_000,
    "futures": 15_000,
    "forex": 15_000,
    "fixed_income": 60_000,
}

# Maximum relative spread allowed for new entries (fraction of mid).
MAX_SPREAD_PCT = {
    "crypto": 0.015,        # 150 bps max (protects against thin weekend spikes)
    "events": 0.12,         # 12% of mid / bounded <= $0.08 checked separately
    "futures": 0.0025,      # 25 bps
    "forex": 0.0015,        # ~15 pips max hard safety gate
    "fixed_income": 0.005,  # 50 bps
}

MAX_FUTURE_CLOCK_SKEW_MS = 5_000
MAX_MARGINED_UTIL_FRAC = D("0.80")  # hard ledger safety ceiling on post-fill margin utilization


class LedgerError(ValueError):
    """Invalid order, insufficient cash/margin, or failed pre-trade gate."""


def _dec(value: Any, default: Decimal = ZERO) -> Decimal:
    if value is None or value == "":
        return default
    try:
        out = D(str(value))
    except (InvalidOperation, ValueError):
        return default
    return out if out.is_finite() else default


def _q2(val: Decimal) -> Decimal:
    return val.quantize(D("0.01"), rounding=ROUND_HALF_UP)


def _q_step(val: Decimal, step: Decimal) -> Decimal:
    if step <= ZERO:
        return val
    return (val / step).to_integral_value(rounding=ROUND_DOWN) * step


def _reader(db_path: Path):
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def _fx_quote_lookup(conn: sqlite3.Connection, *, require_non_indicative: bool = False) -> Callable[[str], Decimal | None]:
    """Return a symbol -> mark Decimal lookup over cached ``ma_quotes`` FX pairs for USD cross conversions."""
    rows = conn.execute(
        "SELECT symbol, mark, last, bid, ask, indicative FROM ma_quotes WHERE asset_class = 'forex'"
    ).fetchall()
    table: dict[str, Decimal] = {}
    for r in rows:
        if require_non_indicative and r["indicative"]:
            continue
        for field in ("mark", "last", "bid", "ask"):
            v = _dec(r[field], ZERO)
            if v > ZERO:
                table[str(r["symbol"]).upper()] = v
                break
    return lambda sym: table.get(sym.upper())


# --------------------------------------------------------------------------- Accounts

def create_account(
    db_path: Path,
    *,
    profile_id: str,
    asset_class: str,
    name: str,
    starting_cash: str | float | Decimal | None = None,
    symbol: str | None = None,
    leverage_limit: str | float | Decimal | None = None,
    account_kind: str = "local_paper",
    venue: str = "local",
) -> dict[str, Any]:
    ac = validate_asset_class(asset_class)
    if account_kind not in ("local_paper", "sandbox_linked"):
        raise LedgerError("account_kind must be local_paper or sandbox_linked.")
    meta = ASSET_CLASS_META[ac]
    clean_name = " ".join(str(name or "").split())[:60]
    if not clean_name:
        raise LedgerError("Account name is required.")
    cash_dec = _q2(_dec(starting_cash if starting_cash is not None else meta["default_cash"]))
    if cash_dec < D("10") or cash_dec > D("100000000"):
        raise LedgerError("Starting cash must be between $10 and $100,000,000.")
    lev_dec = _dec(leverage_limit if leverage_limit is not None else meta["default_leverage"])
    max_lev = D("50") if meta["margined"] else ONE
    if lev_dec < ONE or lev_dec > max_lev:
        raise LedgerError(f"Leverage limit for {ac} must be between 1 and {max_lev}.")

    acc_id = "ma_" + uuid4().hex
    now_iso = stamp(datetime.now(UTC))
    icon = (str(symbol or meta["icon"]).strip()[:4]) or meta["icon"]
    with transaction(db_path) as conn:
        if not conn.execute("SELECT 1 FROM workstation_profiles WHERE id = ?", (str(profile_id),)).fetchone():
            raise LedgerError("Profile not found.")
        conn.execute(
            """INSERT INTO ma_accounts (
                id, profile_id, asset_class, account_kind, venue, name, symbol, base_currency,
                starting_cash, cash, reserved_margin, realized_pnl, leverage_limit, archived_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'USD', ?, ?, '0', '0', ?, NULL, ?)""",
            (acc_id, str(profile_id), ac, account_kind, venue, clean_name, icon,
             str(cash_dec), str(cash_dec), str(lev_dec), now_iso),
        )
    return get_account(db_path, acc_id)


def list_accounts(db_path: Path, profile_id: str, asset_class: str | None = None, *, include_archived: bool = False) -> list[dict[str, Any]]:
    where = ["profile_id = ?"]
    params: list[Any] = [str(profile_id)]
    if asset_class is not None:
        where.append("asset_class = ?")
        params.append(validate_asset_class(asset_class))
    if not include_archived:
        where.append("archived_at IS NULL")
    with _reader(db_path) as conn:
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM ma_accounts WHERE {' AND '.join(where)} ORDER BY created_at DESC", params
        )]
        out = []
        for acc in rows:
            out.append(_enrich_account(conn, acc))
    return out


def get_account(db_path: Path, account_id: str) -> dict[str, Any] | None:
    with _reader(db_path) as conn:
        row = conn.execute("SELECT * FROM ma_accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            return None
        return _enrich_account(conn, dict(row))


def add_contribution(db_path: Path, account_id: str, amount: str | float | Decimal, request_id: str) -> dict[str, Any]:
    amt = _q2(_dec(amount))
    if amt <= ZERO or amt > D("10000000"):
        raise LedgerError("Contribution must be between $0.01 and $10,000,000.")
    now_iso = stamp(datetime.now(UTC))
    with transaction(db_path) as conn:
        acc = conn.execute("SELECT * FROM ma_accounts WHERE id = ? AND archived_at IS NULL", (account_id,)).fetchone()
        if not acc:
            raise LedgerError("Account not found.")
        exists = conn.execute(
            "SELECT 1 FROM ma_contributions WHERE account_id = ? AND request_id = ?", (account_id, str(request_id))
        ).fetchone()
        if not exists:
            conn.execute(
                "INSERT INTO ma_contributions (account_id, request_id, amount, added_at) VALUES (?, ?, ?, ?)",
                (account_id, str(request_id), str(amt), now_iso),
            )
            new_cash = _q2(_dec(acc["cash"]) + amt)
            conn.execute("UPDATE ma_accounts SET cash = ? WHERE id = ?", (str(new_cash), account_id))
    return get_account(db_path, account_id)


def archive_account(db_path: Path, account_id: str) -> bool:
    now_iso = stamp(datetime.now(UTC))
    with transaction(db_path) as conn:
        conn.execute(
            "UPDATE ma_automation_runs SET enabled = 0, stopped_at = COALESCE(stopped_at, ?) WHERE account_id = ? AND enabled = 1",
            (now_iso, account_id),
        )
        cur = conn.execute(
            "UPDATE ma_accounts SET archived_at = ? WHERE id = ? AND archived_at IS NULL", (now_iso, account_id)
        )
    return cur.rowcount > 0


# --------------------------------------------------------------------------- Valuation & Margin Math

def _quote_mark(quote_row: dict[str, Any] | None, side: str, fallback: Decimal) -> Decimal:
    if not quote_row:
        return fallback
    if side == "no":
        yes_mid = _dec(quote_row.get("mark") or quote_row.get("last"), fallback)
        return max(D("0.01"), min(D("0.99"), ONE - yes_mid))
    for field in ("mark", "last", "bid", "ask"):
        v = _dec(quote_row.get(field), ZERO)
        if v > ZERO:
            return v
    return fallback


def _position_unrealized(
    pos: dict[str, Any],
    mark: Decimal,
    *,
    fx_lookup: Callable[[str], Decimal | None] | None = None,
) -> Decimal:
    qty = _dec(pos["quantity"])
    entry = _dec(pos["avg_entry"])
    mult = _dec(pos["multiplier"], ONE)
    raw = ((entry - mark) if pos["side"] == "short" else (mark - entry)) * qty * mult
    if pos["asset_class"] == "forex":
        try:
            return _q2(fx_quote_to_usd(pos["symbol"], raw, mark, quote_lookup=fx_lookup))
        except ValueError:
            return ZERO
    return _q2(raw)


def _enrich_account(conn: sqlite3.Connection, acc: dict[str, Any]) -> dict[str, Any]:
    acc_id = acc["id"]
    ac = acc["asset_class"]
    meta = ASSET_CLASS_META[ac]
    positions = [dict(r) for r in conn.execute(
        "SELECT * FROM ma_positions WHERE account_id = ? AND status = 'open' ORDER BY opened_at DESC", (acc_id,)
    )]
    contrib_row = conn.execute(
        "SELECT COALESCE(SUM(CAST(amount AS REAL)), 0) FROM ma_contributions WHERE account_id = ?", (acc_id,)
    ).fetchone()
    contrib = _q2(_dec(contrib_row[0] if contrib_row else 0))
    cash = _dec(acc["cash"])
    reserved = _dec(acc["reserved_margin"])
    realized = _dec(acc["realized_pnl"])
    starting = _dec(acc["starting_cash"]) + contrib
    fx_lookup = _fx_quote_lookup(conn) if ac == "forex" else None

    unrealized_total = ZERO
    market_value_total = ZERO
    maint_margin_total = ZERO
    for pos in positions:
        q = conn.execute(
            "SELECT * FROM ma_quotes WHERE asset_class = ? AND symbol = ?", (ac, pos["symbol"])
        ).fetchone()
        inst = conn.execute(
            "SELECT * FROM ma_instruments WHERE asset_class = ? AND symbol = ?", (ac, pos["symbol"])
        ).fetchone()
        mark = _quote_mark(dict(q) if q else None, pos["side"], _dec(pos["avg_entry"]))
        unrl = _position_unrealized(pos, mark, fx_lookup=fx_lookup)
        unrealized_total += unrl
        if meta["margined"]:
            mm_unit = _dec(inst["maintenance_margin"]) if inst else ZERO
            if mm_unit > ZERO:
                maint_margin_total += mm_unit * _dec(pos["quantity"])
            else:
                maint_margin_total += _dec(pos["margin_used"]) * D("0.75")
        else:
            market_value_total += _q2(mark * _dec(pos["quantity"]) * _dec(pos["multiplier"], ONE))

    if meta["margined"]:
        equity = _q2(cash + reserved + unrealized_total)
        free_margin = _q2(equity - reserved)
        margin_util_pct = float((reserved / equity * D("100")).quantize(D("0.01"))) if equity > ZERO else 0.0
        margin_health_pct = float((equity / maint_margin_total * D("100")).quantize(D("0.01"))) if maint_margin_total > ZERO else 999.0
    else:
        equity = _q2(cash + market_value_total)
        free_margin = cash
        margin_util_pct = 0.0
        margin_health_pct = 100.0

    total_pnl = _q2(equity - starting)
    total_pnl_pct = float((total_pnl / starting * D("100")).quantize(D("0.01"))) if starting > ZERO else 0.0
    run = conn.execute(
        "SELECT id, strategy, interval, risk_level, enabled, paused_at, last_tick_at FROM ma_automation_runs "
        "WHERE account_id = ? AND enabled = 1 LIMIT 1", (acc_id,)
    ).fetchone()
    return {
        **acc,
        "cash": str(cash),
        "starting_cash": str(_dec(acc["starting_cash"])),
        "contributions": str(contrib),
        "reserved_margin": str(reserved),
        "realized_pnl": str(realized),
        "unrealized_pnl": str(unrealized_total),
        "equity": str(equity),
        "free_margin": str(free_margin),
        "maintenance_margin": str(_q2(maint_margin_total)),
        "margin_utilization_pct": margin_util_pct,
        "margin_health_pct": margin_health_pct,
        "total_pnl": str(total_pnl),
        "total_pnl_pct": total_pnl_pct,
        "open_positions": len(positions),
        "automation": dict(run) if run else None,
    }


def account_state(db_path: Path, account_id: str) -> dict[str, Any]:
    with _reader(db_path) as conn:
        row = conn.execute("SELECT * FROM ma_accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            raise LedgerError("Multi-asset account not found.")
        acc = _enrich_account(conn, dict(row))
        ac = acc["asset_class"]
        fx_lookup = _fx_quote_lookup(conn) if ac == "forex" else None
        open_positions = []
        for r in conn.execute(
            "SELECT * FROM ma_positions WHERE account_id = ? AND status = 'open' ORDER BY opened_at DESC", (account_id,)
        ):
            pos = dict(r)
            q = conn.execute("SELECT * FROM ma_quotes WHERE asset_class = ? AND symbol = ?", (ac, pos["symbol"])).fetchone()
            mark = _quote_mark(dict(q) if q else None, pos["side"], _dec(pos["avg_entry"]))
            pos["mark_price"] = str(mark)
            pos["unrealized_pnl"] = str(_position_unrealized(pos, mark, fx_lookup=fx_lookup))
            pos["meta"] = json.loads(pos.pop("meta_json")) if pos.get("meta_json") else {}
            open_positions.append(pos)
        closed_positions = []
        for r in conn.execute(
            "SELECT * FROM ma_positions WHERE account_id = ? AND status != 'open' ORDER BY closed_at DESC LIMIT 80",
            (account_id,),
        ):
            pos = dict(r)
            pos["meta"] = json.loads(pos.pop("meta_json")) if pos.get("meta_json") else {}
            closed_positions.append(pos)
        orders = [dict(r) for r in conn.execute(
            "SELECT * FROM ma_orders WHERE account_id = ? ORDER BY submitted_at DESC LIMIT 80", (account_id,)
        )]
    return {"account": acc, "positions": open_positions, "closed_positions": closed_positions, "orders": orders}


# --------------------------------------------------------------------------- Quotes & Instrument Cache Helpers

def upsert_instrument(db_path: Path, spec: dict[str, Any]) -> None:
    ac = validate_asset_class(spec["asset_class"])
    sym = normalize_symbol(ac, spec["symbol"])
    now_iso = stamp(datetime.now(UTC))
    meta_json = json.dumps(spec.get("event_meta"), separators=(",", ":")) if spec.get("event_meta") is not None else None
    with transaction(db_path) as conn:
        conn.execute(
            """INSERT INTO ma_instruments (
                asset_class, symbol, display_name, venue, quote_currency, base_currency,
                tick_size, qty_step, multiplier, initial_margin, maintenance_margin, fee_bps,
                calendar_id, expiry_at, roll_symbol, event_meta_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(asset_class, symbol) DO UPDATE SET
                display_name=excluded.display_name, venue=excluded.venue,
                tick_size=excluded.tick_size, qty_step=excluded.qty_step, multiplier=excluded.multiplier,
                initial_margin=excluded.initial_margin, maintenance_margin=excluded.maintenance_margin,
                fee_bps=excluded.fee_bps, calendar_id=excluded.calendar_id, expiry_at=excluded.expiry_at,
                roll_symbol=excluded.roll_symbol, event_meta_json=COALESCE(excluded.event_meta_json, event_meta_json),
                updated_at=excluded.updated_at""",
            (
                ac, sym, str(spec.get("display_name") or sym), str(spec.get("venue") or "public"),
                str(spec.get("quote_currency") or "USD"), str(spec.get("base_currency") or ""),
                str(spec.get("tick_size") or "0.01"), str(spec.get("qty_step") or "1"),
                str(spec.get("multiplier") or "1"), str(spec.get("initial_margin") or "0"),
                str(spec.get("maintenance_margin") or "0"), str(spec.get("fee_bps") or "0"),
                str(spec.get("calendar_id") or ASSET_CLASS_META[ac]["calendar_id"]),
                spec.get("expiry_at"), spec.get("roll_symbol"), meta_json, now_iso,
            ),
        )


def upsert_quote(db_path: Path, quote: dict[str, Any]) -> None:
    ac = validate_asset_class(quote["asset_class"])
    sym = normalize_symbol(ac, quote["symbol"])
    extra_json = json.dumps(quote.get("extra"), separators=(",", ":")) if quote.get("extra") is not None else None
    with transaction(db_path) as conn:
        conn.execute(
            """INSERT INTO ma_quotes (
                asset_class, symbol, bid, ask, bid_size, ask_size, last, mark,
                quote_time_ms, recv_ts_ms, source, delayed, indicative, extra_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(asset_class, symbol) DO UPDATE SET
                bid=excluded.bid, ask=excluded.ask, bid_size=excluded.bid_size, ask_size=excluded.ask_size,
                last=excluded.last, mark=excluded.mark, quote_time_ms=excluded.quote_time_ms,
                recv_ts_ms=excluded.recv_ts_ms, source=excluded.source, delayed=excluded.delayed,
                indicative=excluded.indicative, extra_json=excluded.extra_json""",
            (
                ac, sym, quote.get("bid"), quote.get("ask"), quote.get("bid_size"), quote.get("ask_size"),
                quote.get("last"), quote.get("mark"), int(quote["quote_time_ms"]), int(quote["recv_ts_ms"]),
                str(quote.get("source") or "public"), int(bool(quote.get("delayed"))),
                int(bool(quote.get("indicative"))), extra_json,
            ),
        )


def upsert_bars(db_path: Path, asset_class: str, symbol: str, interval: str, bars: list[dict[str, Any]], source: str) -> int:
    if not bars:
        return 0
    ac = validate_asset_class(asset_class)
    sym = normalize_symbol(ac, symbol)
    with transaction(db_path) as conn:
        for b in bars:
            conn.execute(
                """INSERT INTO ma_bars (asset_class, symbol, interval, bar_start, open, high, low, close, volume, source, ended)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(asset_class, symbol, interval, bar_start) DO UPDATE SET
                       open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close,
                       volume=excluded.volume, source=excluded.source, ended=excluded.ended""",
                (ac, sym, interval, str(b["timestamp"]), float(b["open"]), float(b["high"]),
                 float(b["low"]), float(b["close"]), b.get("volume"), source, int(bool(b.get("ended", True)))),
            )
    return len(bars)


def record_quote_bar(
    db_path: Path,
    asset_class: str,
    symbol: str,
    price: float,
    ts_ms: int,
    *,
    interval: str = "15m",
    source: str = "schwab",
) -> None:
    """Fold a live non-indicative quote into ``ma_bars`` and mark earlier buckets completed (ended=1)."""
    if price <= 0 or ts_ms <= 0:
        return
    ac = validate_asset_class(asset_class)
    sym = normalize_symbol(ac, symbol)
    step_s = INTERVAL_MINUTES.get(interval, 15) * 60
    bucket_s = (int(ts_ms // 1000) // step_s) * step_s
    bar_start = datetime.fromtimestamp(bucket_s, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with transaction(db_path) as conn:
        conn.execute(
            "UPDATE ma_bars SET ended = 1 WHERE asset_class = ? AND symbol = ? AND interval = ? AND bar_start < ? AND ended = 0",
            (ac, sym, interval, bar_start),
        )
        existing = conn.execute(
            "SELECT open, high, low FROM ma_bars WHERE asset_class = ? AND symbol = ? AND interval = ? AND bar_start = ?",
            (ac, sym, interval, bar_start),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE ma_bars SET high = ?, low = ?, close = ?, source = ? "
                "WHERE asset_class = ? AND symbol = ? AND interval = ? AND bar_start = ?",
                (max(float(existing["high"]), price), min(float(existing["low"]), price), price, source,
                 ac, sym, interval, bar_start),
            )
        else:
            conn.execute(
                """INSERT INTO ma_bars (asset_class, symbol, interval, bar_start, open, high, low, close, volume, source, ended)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 0)""",
                (ac, sym, interval, bar_start, price, price, price, price, source),
            )


# --------------------------------------------------------------------------- Order Execution & Risk Gates

def _resolve_instrument(conn: sqlite3.Connection, ac: str, sym: str) -> dict[str, Any]:
    """Return registered instrument spec; strictly require known contract specs for futures and forex."""
    inst_row = conn.execute("SELECT * FROM ma_instruments WHERE asset_class = ? AND symbol = ?", (ac, sym)).fetchone()
    if inst_row:
        return dict(inst_row)
    if ac == "futures":
        spec = FUTURES_BY_SYMBOL.get(sym)
        if not spec:
            raise LedgerError(f"Unregistered futures contract '{sym}'. Only registered CME contracts are permitted.")
        roll = front_month_info(sym)
        return {
            "symbol": sym, "venue": "cme_globex", "tick_size": spec["tick_size"], "qty_step": "1",
            "multiplier": spec["multiplier"], "initial_margin": spec["initial_margin"],
            "maintenance_margin": spec["maintenance_margin"], "fee_bps": "0",
            "expiry_at": roll["expiry_at"], "roll_symbol": roll["front_month"], "event_meta_json": None,
        }
    if ac == "forex":
        spec = FOREX_BY_SYMBOL.get(sym)
        if not spec:
            raise LedgerError(f"Unregistered FX pair '{sym}'.")
        return {
            "symbol": sym, "venue": "fx_interbank", "tick_size": spec["pip"], "qty_step": "1000",
            "multiplier": "1", "initial_margin": "0", "maintenance_margin": "0", "fee_bps": "0",
            "event_meta_json": None,
        }
    meta = ASSET_CLASS_META[ac]
    return {
        "symbol": sym, "venue": "public", "tick_size": "0.01",
        "qty_step": "0.0001" if meta["supports_fractional"] else "1",
        "multiplier": "1", "initial_margin": "0", "maintenance_margin": "0",
        "fee_bps": "10" if ac == "crypto" else "0", "event_meta_json": None,
    }


def _check_entry_quote_gates(ac: str, quote: dict[str, Any], now_ms: int) -> None:
    if quote.get("delayed"):
        raise LedgerError("Cannot open a new position on a delayed quote.")
    if quote.get("indicative"):
        raise LedgerError("Quote is indicative/reference-only; live L1 bid/ask is required to open a position.")
    q_ms = int(quote.get("quote_time_ms") or 0)
    if q_ms <= 0:
        raise LedgerError("Quote has no valid provider timestamp.")
    if q_ms > now_ms + MAX_FUTURE_CLOCK_SKEW_MS:
        raise LedgerError("Quote timestamp is in the future; refusing entry.")
    age = now_ms - q_ms
    max_age = MAX_QUOTE_AGE_MS[ac]
    if age > max_age:
        raise LedgerError(f"Quote is stale ({age // 1000}s old; max {max_age // 1000}s for {ac}).")
    bid = _dec(quote.get("bid"), ZERO)
    ask = _dec(quote.get("ask"), ZERO)
    if bid <= ZERO or ask <= ZERO or ask < bid:
        raise LedgerError("Valid two-sided L1 bid/ask quote is required to open a position.")
    mid = (bid + ask) / D("2")
    spread_pct = float((ask - bid) / mid) if mid > ZERO else 1.0
    if ac == "events" and (ask - bid) > D("0.08"):
        raise LedgerError(f"Event bid-ask spread (${ask - bid:.2f}) exceeds $0.08 entry cap.")
    elif ac != "events" and spread_pct > MAX_SPREAD_PCT[ac]:
        raise LedgerError(f"Spread ({spread_pct * 100:.2f}%) exceeds {ac} entry cap.")


def _execution_price(ac: str, quote: dict[str, Any], side: str, tick: Decimal, *, require_two_sided: bool = True) -> tuple[Decimal, Decimal]:
    """Return (executable fill price, slippage_bps). Buys cross ask; sells cross bid."""
    is_buy = side in ("buy", "buy_yes", "buy_no")
    bid = _dec(quote.get("bid"), ZERO)
    ask = _dec(quote.get("ask"), ZERO)
    last = _dec(quote.get("last") or quote.get("mark"), ZERO)
    if require_two_sided and (bid <= ZERO or ask <= ZERO or ask < bid):
        raise LedgerError("Two-sided L1 bid/ask required for execution.")
    if side in ("buy_no", "sell_no"):
        yes_bid = bid if bid > ZERO else last
        yes_ask = ask if ask > ZERO else last
        raw = (ONE - yes_bid) if side == "buy_no" else (ONE - yes_ask)
        raw = max(D("0.01"), min(D("0.99"), raw))
    else:
        raw = (ask if ask > ZERO else last) if is_buy else (bid if bid > ZERO else last)
    if raw <= ZERO:
        raise LedgerError("No executable quote price available.")
    slip_bps = D("2") if ac in ("crypto", "forex") else (D("1") if ac == "futures" else D("0"))
    slip = raw * slip_bps / D("10000")
    px = (raw + slip) if is_buy else max(tick, raw - slip)
    if ac == "events":
        px = max(D("0.01"), min(D("0.99"), px.quantize(D("0.01"), rounding=ROUND_HALF_UP)))
    elif tick > ZERO:
        px = (px / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick
    return px, slip_bps


def _encode_pending_protection(stop_loss, take_profit, trail_dist, playbook) -> str | None:
    box = {}
    if stop_loss is not None:
        box["stop_loss"] = str(_dec(stop_loss))
    if take_profit is not None:
        box["take_profit"] = str(_dec(take_profit))
    if trail_dist is not None:
        box["trail_dist"] = str(_dec(trail_dist))
    if playbook:
        box["playbook"] = str(playbook)
    return json.dumps({"pending_protection": box}, separators=(",", ":")) if box else None


def _decode_pending_protection(reason: str | None) -> dict[str, Any]:
    if not reason or not str(reason).startswith("{"):
        return {}
    try:
        parsed = json.loads(reason)
        if isinstance(parsed, dict) and isinstance(parsed.get("pending_protection"), dict):
            return parsed["pending_protection"]
    except ValueError:
        pass
    return {}


def _execute_fill_in_tx(
    conn: sqlite3.Connection,
    *,
    acc: dict[str, Any],
    inst: dict[str, Any],
    ac: str,
    sym: str,
    side: str,
    qty: Decimal,
    fill_px: Decimal,
    slip_bps: Decimal,
    is_reducing: bool,
    target_pos_side: str,
    target_position_id: str | None,
    source: str,
    run_id: str | None,
    playbook: str | None,
    stop_loss: Decimal | None,
    take_profit: Decimal | None,
    trail_dist: Decimal | None,
    now_iso: str,
) -> tuple[str, Decimal]:
    """Apply cash, margin, position, and account updates inside an existing BEGIN IMMEDIATE tx."""
    meta = ASSET_CLASS_META[ac]
    mult = _dec(inst["multiplier"], ONE)
    fee_bps = _dec(inst["fee_bps"], ZERO)
    fx_lookup = _fx_quote_lookup(conn, require_non_indicative=not is_reducing) if ac == "forex" else None

    if ac == "forex":
        try:
            notional_usd = _q2(fx_notional_usd(sym, qty, fill_px, quote_lookup=fx_lookup))
        except ValueError as exc:
            raise LedgerError(str(exc)) from exc
    else:
        notional_usd = _q2(qty * fill_px * mult)

    fee = _q2(notional_usd * fee_bps / D("10000"))
    if ac == "futures":
        fee = _q2(qty * D("0.85"))
    elif ac == "events":
        fee = _q2(min(fill_px, ONE - fill_px) * qty * D("0.015"))

    cash = _dec(acc["cash"])
    reserved = _dec(acc["reserved_margin"])
    realized = _dec(acc["realized_pnl"])
    pos_id = None

    if is_reducing:
        if target_position_id:
            pos = conn.execute(
                "SELECT * FROM ma_positions WHERE id = ? AND account_id = ? AND status = 'open'",
                (target_position_id, acc["id"]),
            ).fetchone()
        else:
            pos = conn.execute(
                "SELECT * FROM ma_positions WHERE account_id = ? AND symbol = ? AND side = ? AND status = 'open' LIMIT 1",
                (acc["id"], sym, target_pos_side),
            ).fetchone()
        if not pos:
            raise LedgerError(f"No open {target_pos_side} position in {sym} to reduce or close.")
        held_qty = _dec(pos["quantity"])
        if qty > held_qty:
            raise LedgerError(f"Cannot close {qty} {sym}; only {held_qty} held.")
        pos_id = pos["id"]
        avg_entry = _dec(pos["avg_entry"])
        raw_diff = ((avg_entry - fill_px) if pos["side"] == "short" else (fill_px - avg_entry)) * qty * mult
        if ac == "forex":
            try:
                gross_pnl = _q2(fx_quote_to_usd(sym, raw_diff, fill_px, quote_lookup=fx_lookup))
            except ValueError as exc:
                raise LedgerError(str(exc)) from exc
        else:
            gross_pnl = _q2(raw_diff)
        pos_meta = json.loads(pos["meta_json"]) if pos["meta_json"] else {}
        entry_fee_rem = _dec(pos_meta.get("entry_fee_remaining"), ZERO)
        frac = qty / held_qty
        entry_fee_alloc = _q2(entry_fee_rem * frac)
        trade_pnl = _q2(gross_pnl - fee - entry_fee_alloc)
        margin_release = _q2(_dec(pos["margin_used"]) * frac)
        basis_release = _q2(_dec(pos["cost_basis"]) * frac)
        if meta["margined"]:
            # Entry fee was already debited from cash on open; return margin + gross_pnl - exit_fee.
            cash = _q2(cash + margin_release + gross_pnl - fee)
            reserved = max(ZERO, _q2(reserved - margin_release))
        else:
            cash = _q2(cash + notional_usd - fee)
        realized = _q2(realized + trade_pnl)
        pos_meta["entry_fee_remaining"] = str(max(ZERO, _q2(entry_fee_rem - entry_fee_alloc)))
        rem_qty = held_qty - qty
        if rem_qty <= ZERO:
            conn.execute(
                """UPDATE ma_positions SET quantity='0', margin_used='0', realized_pnl=?, status='closed',
                   closed_at=?, close_reason=?, meta_json=? WHERE id=?""",
                (str(_q2(_dec(pos["realized_pnl"]) + trade_pnl)), now_iso,
                 "manual_close" if source == "manual" else "automation_exit",
                 json.dumps(pos_meta, separators=(",", ":")), pos_id),
            )
        else:
            conn.execute(
                """UPDATE ma_positions SET quantity=?, cost_basis=?, margin_used=?, realized_pnl=?, meta_json=?
                   WHERE id=?""",
                (str(rem_qty), str(max(ZERO, _dec(pos["cost_basis"]) - basis_release)),
                 str(max(ZERO, _dec(pos["margin_used"]) - margin_release)),
                 str(_q2(_dec(pos["realized_pnl"]) + trade_pnl)),
                 json.dumps(pos_meta, separators=(",", ":")), pos_id),
            )
    else:
        # Opening or adding to a position.
        if meta["margined"]:
            im_unit = _dec(inst.get("initial_margin"), ZERO)
            if ac == "futures":
                if im_unit <= ZERO:
                    raise LedgerError(f"Futures contract {sym} lacks initial margin specification.")
                req_margin = _q2(im_unit * qty)
            else:
                lev = max(ONE, _dec(acc["leverage_limit"], ONE))
                req_margin = _q2(notional_usd / lev)
            # Check marked free margin AND post-fill utilization against marked equity (never raw cash alone).
            enriched = _enrich_account(conn, acc)
            marked_eq = _dec(enriched["equity"])
            marked_free = _dec(enriched["free_margin"])
            if marked_free < req_margin + fee:
                raise LedgerError(f"Insufficient free margin: need ${req_margin + fee:.2f}, have ${marked_free:.2f}.")
            if marked_eq <= ZERO or (reserved + req_margin) > (marked_eq * MAX_MARGINED_UTIL_FRAC):
                raise LedgerError(f"Order exceeds {int(MAX_MARGINED_UTIL_FRAC * 100)}% post-fill margin utilization limit.")
            cash = _q2(cash - req_margin - fee)
            reserved = _q2(reserved + req_margin)
            cost_added = _q2(notional_usd + fee)
            margin_added = req_margin
        else:
            total_cost = _q2(notional_usd + fee)
            if cash < total_cost:
                raise LedgerError(f"Insufficient cash: need ${total_cost:.2f}, have ${cash:.2f}.")
            cash = _q2(cash - total_cost)
            cost_added = total_cost
            margin_added = ZERO

        existing_same = conn.execute(
            "SELECT * FROM ma_positions WHERE account_id = ? AND symbol = ? AND side = ? AND status = 'open' LIMIT 1",
            (acc["id"], sym, target_pos_side),
        ).fetchone()
        if existing_same:
            pos_id = existing_same["id"]
            old_qty = _dec(existing_same["quantity"])
            new_qty = old_qty + qty
            new_avg = ((_dec(existing_same["avg_entry"]) * old_qty + fill_px * qty) / new_qty).quantize(D("0.000001"))
            pos_meta = json.loads(existing_same["meta_json"]) if existing_same["meta_json"] else {}
            pos_meta["entry_fee_remaining"] = str(_q2(_dec(pos_meta.get("entry_fee_remaining"), ZERO) + fee))
            conn.execute(
                """UPDATE ma_positions SET quantity=?, initial_quantity=?, avg_entry=?, cost_basis=?, margin_used=?, meta_json=?
                   WHERE id=?""",
                (str(new_qty), str(max(_dec(existing_same["initial_quantity"]), new_qty)), str(new_avg),
                 str(_q2(_dec(existing_same["cost_basis"]) + cost_added)),
                 str(_q2(_dec(existing_same["margin_used"]) + margin_added)),
                 json.dumps(pos_meta, separators=(",", ":")), pos_id),
            )
        else:
            pos_id = "map_" + uuid4().hex
            pos_meta = {"venue": inst.get("venue", "local"), "entry_fee_remaining": str(fee)}
            if ac == "futures":
                pos_meta["roll_symbol"] = inst.get("roll_symbol") or front_month_info(sym)["front_month"]
                pos_meta["expiry_at"] = inst.get("expiry_at") or front_month_info(sym)["expiry_at"]
            conn.execute(
                """INSERT INTO ma_positions (
                    id, account_id, asset_class, symbol, side, quantity, initial_quantity, avg_entry,
                    cost_basis, margin_used, multiplier, realized_pnl, status, source, run_id, playbook,
                    stop_price, target_price, trail_dist, high_water, scaled_levels_done, opened_at, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '0', 'open', ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                (
                    pos_id, acc["id"], ac, sym, target_pos_side, str(qty), str(qty), str(fill_px),
                    str(cost_added), str(margin_added), str(mult), source, run_id, playbook,
                    str(stop_loss) if stop_loss is not None else None,
                    str(take_profit) if take_profit is not None else None,
                    str(trail_dist) if trail_dist is not None else None,
                    str(fill_px), now_iso, json.dumps(pos_meta, separators=(",", ":")),
                ),
            )

    conn.execute(
        "UPDATE ma_accounts SET cash = ?, reserved_margin = ?, realized_pnl = ? WHERE id = ?",
        (str(cash), str(reserved), str(realized), acc["id"]),
    )
    return pos_id, fee


def place_order(
    db_path: Path,
    *,
    account_id: str,
    symbol: str,
    side: str,
    quantity: str | float | Decimal,
    order_type: str = "market",
    limit_price: str | float | Decimal | None = None,
    stop_price: str | float | Decimal | None = None,
    request_id: str | None = None,
    source: str = "manual",
    run_id: str | None = None,
    playbook: str | None = None,
    stop_loss: str | float | Decimal | None = None,
    take_profit: str | float | Decimal | None = None,
    trail_dist: str | float | Decimal | None = None,
    now: datetime | None = None,
    target_position_id: str | None = None,
    require_active_run_id: str | None = None,
    decision_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Place (and immediately fill if marketable) a multi-asset paper order with full margin/collateral/calendar gates."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    now_iso = stamp(now)
    now_ms = int(now.timestamp() * 1000)
    req_id = str(request_id or uuid4().hex)

    with transaction(db_path) as conn:
        existing = conn.execute(
            "SELECT * FROM ma_orders WHERE account_id = ? AND request_id = ?", (account_id, req_id)
        ).fetchone()
        if existing:
            return dict(existing)

        if require_active_run_id:
            active = conn.execute(
                "SELECT enabled, paused_at FROM ma_automation_runs WHERE id = ? AND account_id = ?",
                (require_active_run_id, account_id),
            ).fetchone()
            if not active or not active["enabled"] or active["paused_at"] is not None:
                raise LedgerError("Automation run is stopped or paused; refusing entry.")

        acc_row = conn.execute("SELECT * FROM ma_accounts WHERE id = ? AND archived_at IS NULL", (account_id,)).fetchone()
        if not acc_row:
            raise LedgerError("Multi-asset paper account not found.")
        acc = dict(acc_row)
        ac = acc["asset_class"]
        meta = ASSET_CLASS_META[ac]
        sym = normalize_symbol(ac, symbol)

        valid_sides = ("buy_yes", "buy_no", "sell_yes", "sell_no") if meta["binary"] else ("buy", "sell")
        if side not in valid_sides:
            raise LedgerError(f"Invalid side '{side}' for {ac}. Expected one of {', '.join(valid_sides)}.")
        if order_type not in ("market", "limit", "stop", "stop_limit"):
            raise LedgerError(f"Unsupported order_type '{order_type}'.")

        inst = _resolve_instrument(conn, ac, sym)
        tick = _dec(inst["tick_size"], D("0.01"))
        step = _dec(inst["qty_step"], ONE)

        qty = _q_step(_dec(quantity), step)
        if qty <= ZERO:
            raise LedgerError(f"Quantity must be at least {step}.")

        lim = _dec(limit_price, ZERO) if limit_price is not None else None
        stp = _dec(stop_price, ZERO) if stop_price is not None else None
        if order_type in ("limit", "stop_limit") and (lim is None or lim <= ZERO):
            raise LedgerError("Limit orders require a positive limit_price.")
        if order_type in ("stop", "stop_limit") and (stp is None or stp <= ZERO):
            raise LedgerError("Stop orders require a positive stop_price.")

        quote_row = conn.execute("SELECT * FROM ma_quotes WHERE asset_class = ? AND symbol = ?", (ac, sym)).fetchone()
        if not quote_row:
            raise LedgerError(f"No live quote cached for {sym} yet.")
        quote = dict(quote_row)

        # Determine whether this order reduces/closes an existing position or opens/adds risk.
        if target_position_id is not None:
            pos_row = conn.execute(
                "SELECT * FROM ma_positions WHERE id = ? AND account_id = ? AND status = 'open'",
                (target_position_id, account_id),
            ).fetchone()
            if not pos_row:
                raise LedgerError("Open position no longer exists (already closed).")
            is_reducing = True
            target_pos_side = pos_row["side"]
            qty = min(qty, _dec(pos_row["quantity"]))
        elif meta["binary"]:
            target_pos_side = "yes" if side in ("buy_yes", "sell_yes") else "no"
            is_reducing = side in ("sell_yes", "sell_no")
        else:
            existing_pos = conn.execute(
                "SELECT * FROM ma_positions WHERE account_id = ? AND symbol = ? AND status = 'open' LIMIT 1",
                (account_id, sym),
            ).fetchone()
            if existing_pos:
                is_reducing = (existing_pos["side"] == "long" and side == "sell") or (existing_pos["side"] == "short" and side == "buy")
                target_pos_side = existing_pos["side"]
            else:
                is_reducing = False
                target_pos_side = "long" if side == "buy" else "short"

        if not is_reducing and target_pos_side == "short" and not meta["supports_short"]:
            raise LedgerError(f"{meta['label']} accounts do not support shorting; sell only what you hold.")

        if not is_reducing:
            # Enforce exchange/session/maintenance blackout calendar directly in the common ledger gate!
            cal = calendars.market_status(ac, now)
            if not cal.get("entry_allowed", True):
                raise LedgerError(f"{meta['label']} entries paused ({cal.get('label', cal.get('session'))}).")
            # Reject settled/closed event contracts.
            if ac == "events" and inst.get("event_meta_json"):
                ev_meta = None
                try:
                    ev_meta = json.loads(inst["event_meta_json"])
                except json.JSONDecodeError:
                    ev_meta = None
                if isinstance(ev_meta, dict):
                    st = str(ev_meta.get("status") or "open").lower()
                    if st.startswith("settled") or st == "closed":
                        raise LedgerError(f"Event contract {sym} is {st}; new entries are blocked.")
            _check_entry_quote_gates(ac, quote, now_ms)

        fill_px, slip_bps = _execution_price(ac, quote, side, tick, require_two_sided=not is_reducing)
        order_id = "mao_" + uuid4().hex

        marketable = order_type == "market"
        if order_type == "limit" and lim is not None:
            is_buy = side in ("buy", "buy_yes", "buy_no")
            marketable = (fill_px <= lim) if is_buy else (fill_px >= lim)
            if marketable:
                fill_px = min(fill_px, lim) if is_buy else max(fill_px, lim)
        elif order_type in ("stop", "stop_limit") and stp is not None:
            marketable = False

        if not marketable:
            pending_reason = _encode_pending_protection(stop_loss, take_profit, trail_dist, playbook)
            conn.execute(
                """INSERT INTO ma_orders (
                    id, account_id, request_id, asset_class, symbol, side, position_effect, order_type,
                    quantity, filled_qty, limit_price, stop_price, fill_price, fee_paid, slippage_bps,
                    status, reason, source, run_id, submitted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '0', ?, ?, NULL, '0', '0', 'working', ?, ?, ?, ?)""",
                (order_id, account_id, req_id, ac, sym, side, "close" if is_reducing else "open", order_type,
                 str(qty), str(lim) if lim else None, str(stp) if stp else None, pending_reason, source, run_id, now_iso),
            )
            return dict(conn.execute("SELECT * FROM ma_orders WHERE id = ?", (order_id,)).fetchone())

        pos_id, fee = _execute_fill_in_tx(
            conn, acc=acc, inst=inst, ac=ac, sym=sym, side=side, qty=qty, fill_px=fill_px, slip_bps=slip_bps,
            is_reducing=is_reducing, target_pos_side=target_pos_side, target_position_id=target_position_id,
            source=source, run_id=run_id, playbook=playbook,
            stop_loss=_dec(stop_loss) if stop_loss is not None else None,
            take_profit=_dec(take_profit) if take_profit is not None else None,
            trail_dist=_dec(trail_dist) if trail_dist is not None else None,
            now_iso=now_iso,
        )
        conn.execute(
            """INSERT INTO ma_orders (
                id, account_id, request_id, asset_class, symbol, side, position_effect, order_type,
                quantity, filled_qty, limit_price, stop_price, fill_price, fee_paid, slippage_bps,
                status, reason, source, run_id, position_id, submitted_at, filled_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'filled', NULL, ?, ?, ?, ?, ?)""",
            (
                order_id, account_id, req_id, ac, sym, side, "close" if is_reducing else "open", order_type,
                str(qty), str(qty), str(lim) if lim else None, str(stp) if stp else None, str(fill_px),
                str(fee), str(slip_bps), source, run_id, pos_id, now_iso, now_iso,
            ),
        )
        if decision_record is not None:
            conn.execute(
                """INSERT OR IGNORE INTO ma_automation_decisions (
                    id, run_id, account_id, asset_class, symbol, bar_start, action, reason_code,
                    reason_text, tier2_provider, tier2_verdict_json, order_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "mad_" + uuid4().hex, decision_record["run_id"], account_id, ac, sym,
                    decision_record["bar_start"], decision_record["action"], decision_record["reason_code"],
                    decision_record["reason_text"], decision_record.get("tier2_provider"),
                    json.dumps(decision_record["tier2_verdict"], separators=(",", ":")) if decision_record.get("tier2_verdict") else None,
                    order_id, now_iso,
                ),
            )
            conn.execute("UPDATE ma_automation_runs SET last_tick_at = ? WHERE id = ?", (now_iso, decision_record["run_id"]))
        return dict(conn.execute("SELECT * FROM ma_orders WHERE id = ?", (order_id,)).fetchone())


def cancel_order(db_path: Path, account_id: str, order_id: str) -> dict[str, Any]:
    now_iso = stamp(datetime.now(UTC))
    with transaction(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM ma_orders WHERE id = ? AND account_id = ?", (order_id, account_id)
        ).fetchone()
        if not row:
            raise LedgerError("Order not found.")
        if row["status"] not in ("pending", "working"):
            raise LedgerError(f"Order is already {row['status']}.")
        conn.execute(
            "UPDATE ma_orders SET status = 'cancelled', cancelled_at = ? WHERE id = ?", (now_iso, order_id)
        )
        return dict(conn.execute("SELECT * FROM ma_orders WHERE id = ?", (order_id,)).fetchone())


def close_position(
    db_path: Path,
    account_id: str,
    position_id: str,
    *,
    quantity: str | float | Decimal | None = None,
    source: str = "manual",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Atomic reduce-only close bound strictly to ``position_id`` (can never race into an opening opposite trade)."""
    with _reader(db_path) as conn:
        pos = conn.execute(
            "SELECT * FROM ma_positions WHERE id = ? AND account_id = ? AND status = 'open'", (position_id, account_id)
        ).fetchone()
    if not pos:
        raise LedgerError("Open position not found.")
    qty = _dec(quantity) if quantity is not None else _dec(pos["quantity"])
    side_map = {"long": "sell", "short": "buy", "yes": "sell_yes", "no": "sell_no"}
    return place_order(
        db_path, account_id=account_id, symbol=pos["symbol"], side=side_map[pos["side"]],
        quantity=qty, order_type="market", source=source, run_id=pos["run_id"], now=now,
        target_position_id=position_id,
    )


def settle_event_contract(db_path: Path, symbol: str, outcome: str, *, now: datetime | None = None) -> int:
    """Atomically settle open YES/NO positions ($1.00 winner / $0.00 loser), persist resolution, and cancel working orders."""
    clean_outcome = str(outcome or "").strip().lower()
    if clean_outcome not in ("yes", "no"):
        raise LedgerError("Event outcome must be 'yes' or 'no'.")
    sym = normalize_symbol("events", symbol)
    now_iso = stamp((now or datetime.now(UTC)).astimezone(UTC))
    status_str = f"settled_{clean_outcome}"
    settled_count = 0
    with transaction(db_path) as conn:
        # Cancel any working orders on this settled contract.
        conn.execute(
            "UPDATE ma_orders SET status = 'cancelled', cancelled_at = ?, reason = ? "
            "WHERE asset_class = 'events' AND symbol = ? AND status IN ('pending', 'working')",
            (now_iso, f"Contract {status_str}.", sym),
        )
        # Persist resolved status on instrument so future entries are rejected.
        inst_row = conn.execute(
            "SELECT event_meta_json FROM ma_instruments WHERE asset_class = 'events' AND symbol = ?", (sym,)
        ).fetchone()
        if inst_row:
            try:
                ev_meta = json.loads(inst_row["event_meta_json"]) if inst_row["event_meta_json"] else {}
            except ValueError:
                ev_meta = {}
            ev_meta["status"] = status_str
            ev_meta["settled_at"] = now_iso
            conn.execute(
                "UPDATE ma_instruments SET event_meta_json = ?, updated_at = ? WHERE asset_class = 'events' AND symbol = ?",
                (json.dumps(ev_meta, separators=(",", ":")), now_iso, sym),
            )
        rows = conn.execute(
            "SELECT * FROM ma_positions WHERE asset_class = 'events' AND symbol = ? AND status = 'open'", (sym,)
        ).fetchall()
        for pos in rows:
            qty = _dec(pos["quantity"])
            payout_per = ONE if pos["side"] == clean_outcome else ZERO
            payout = _q2(qty * payout_per)
            basis = _dec(pos["cost_basis"])
            pnl = _q2(payout - basis)
            acc = conn.execute("SELECT cash, realized_pnl FROM ma_accounts WHERE id = ?", (pos["account_id"],)).fetchone()
            if acc:
                conn.execute(
                    "UPDATE ma_accounts SET cash = ?, realized_pnl = ? WHERE id = ?",
                    (str(_q2(_dec(acc["cash"]) + payout)), str(_q2(_dec(acc["realized_pnl"]) + pnl)), pos["account_id"]),
                )
            conn.execute(
                """UPDATE ma_positions SET quantity='0', realized_pnl=?, status='settled',
                   closed_at=?, close_reason=? WHERE id=?""",
                (str(_q2(_dec(pos["realized_pnl"]) + pnl)), now_iso, status_str, pos["id"]),
            )
            settled_count += 1
    return settled_count


def snapshot_daily_equities(db_path: Path, *, now: datetime | None = None) -> int:
    """Record one daily equity row per active multi-asset account (read outside lock, short write per batch)."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    day_str = now.date().isoformat()
    now_iso = stamp(now)
    with _reader(db_path) as conn:
        enriched = [_enrich_account(conn, dict(r)) for r in conn.execute("SELECT * FROM ma_accounts WHERE archived_at IS NULL")]
    if not enriched:
        return 0
    with transaction(db_path) as conn:
        for acc in enriched:
            conn.execute(
                """INSERT INTO ma_equity_snapshots (
                    account_id, session_date, equity, cash, unrealized_pnl, realized_pnl,
                    margin_used, open_positions, captured_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, session_date) DO UPDATE SET
                    equity=excluded.equity, cash=excluded.cash, unrealized_pnl=excluded.unrealized_pnl,
                    realized_pnl=excluded.realized_pnl, margin_used=excluded.margin_used,
                    open_positions=excluded.open_positions, captured_at=excluded.captured_at""",
                (acc["id"], day_str, acc["equity"], acc["cash"], acc["unrealized_pnl"],
                 acc["realized_pnl"], acc["reserved_margin"], acc["open_positions"], now_iso),
            )
    return len(enriched)


def _process_working_order_atomic(db_path: Path, order_id: str, now: datetime) -> str | None:
    """Atomically evaluate and transition ONE working order in-place inside a single BEGIN IMMEDIATE tx.
    Stop-limit orders respect their limit price and never market-fill past it; original protection is preserved."""
    now_iso = stamp(now)
    now_ms = int(now.timestamp() * 1000)
    with transaction(db_path) as conn:
        ord_row = conn.execute("SELECT * FROM ma_orders WHERE id = ? AND status = 'working'", (order_id,)).fetchone()
        if not ord_row:
            return None
        order = dict(ord_row)
        ac = order["asset_class"]
        sym = order["symbol"]
        q_row = conn.execute("SELECT * FROM ma_quotes WHERE asset_class = ? AND symbol = ?", (ac, sym)).fetchone()
        if not q_row or q_row["indicative"] or q_row["delayed"]:
            return None
        q = dict(q_row)
        acc_row = conn.execute("SELECT * FROM ma_accounts WHERE id = ? AND archived_at IS NULL", (order["account_id"],)).fetchone()
        if not acc_row:
            return None
        acc = dict(acc_row)
        inst = _resolve_instrument(conn, ac, sym)
        tick = _dec(inst["tick_size"], D("0.01"))
        is_buy = order["side"] in ("buy", "buy_yes", "buy_no")
        is_reducing = order["position_effect"] in ("close", "reduce")
        try:
            exec_px, slip_bps = _execution_price(ac, q, order["side"], tick, require_two_sided=not is_reducing)
        except LedgerError:
            return None
        lim = _dec(order["limit_price"], ZERO)
        stp = _dec(order["stop_price"], ZERO)
        mark = _quote_mark(q, "no" if order["side"] in ("buy_no", "sell_no") else "long", ZERO)
        if mark <= ZERO:
            return None

        fill_px: Decimal | None = None
        if order["order_type"] == "limit" and lim > ZERO:
            if (exec_px <= lim) if is_buy else (exec_px >= lim):
                fill_px = min(exec_px, lim) if is_buy else max(exec_px, lim)
        elif order["order_type"] == "stop" and stp > ZERO:
            if (mark >= stp) if is_buy else (mark <= stp):
                fill_px = exec_px
        elif order["order_type"] == "stop_limit" and stp > ZERO and lim > ZERO:
            if (mark >= stp) if is_buy else (mark <= stp):
                # Triggered: check limit price strictly! If executable price violates limit, convert to working limit.
                if (exec_px <= lim) if is_buy else (exec_px >= lim):
                    fill_px = min(exec_px, lim) if is_buy else max(exec_px, lim)
                else:
                    conn.execute(
                        "UPDATE ma_orders SET order_type = 'limit', stop_price = NULL WHERE id = ? AND status = 'working'",
                        (order_id,),
                    )
                    return "stop_triggered_resting_limit"

        if fill_px is None:
            return None

        if not is_reducing:
            cal = calendars.market_status(ac, now)
            if not cal.get("entry_allowed", True):
                return None
            try:
                _check_entry_quote_gates(ac, q, now_ms)
            except LedgerError:
                return None

        prot = _decode_pending_protection(order.get("reason"))
        meta = ASSET_CLASS_META[ac]
        if meta["binary"]:
            target_side = "yes" if order["side"] in ("buy_yes", "sell_yes") else "no"
        else:
            existing_pos = conn.execute(
                "SELECT side FROM ma_positions WHERE account_id = ? AND symbol = ? AND status = 'open' LIMIT 1",
                (acc["id"], sym),
            ).fetchone()
            target_side = existing_pos["side"] if (existing_pos and is_reducing) else ("long" if order["side"] == "buy" else "short")

        try:
            pos_id, fee = _execute_fill_in_tx(
                conn, acc=acc, inst=inst, ac=ac, sym=sym, side=order["side"], qty=_dec(order["quantity"]),
                fill_px=fill_px, slip_bps=slip_bps, is_reducing=is_reducing, target_pos_side=target_side,
                target_position_id=None, source=order["source"], run_id=order["run_id"],
                playbook=prot.get("playbook"),
                stop_loss=_dec(prot["stop_loss"]) if prot.get("stop_loss") else None,
                take_profit=_dec(prot["take_profit"]) if prot.get("take_profit") else None,
                trail_dist=_dec(prot["trail_dist"]) if prot.get("trail_dist") else None,
                now_iso=now_iso,
            )
        except LedgerError:
            return None

        conn.execute(
            """UPDATE ma_orders SET status = 'filled', filled_qty = quantity, fill_price = ?, fee_paid = ?,
               slippage_bps = ?, position_id = ?, reason = NULL, filled_at = ?
               WHERE id = ? AND status = 'working'""",
            (str(fill_px), str(fee), str(slip_bps), pos_id, now_iso, order_id),
        )
        return "triggered_fill"


def check_protective_and_margin(db_path: Path, *, now: datetime | None = None) -> list[tuple[str, str]]:
    """Tier-1 exit monitor: transitions working orders in-place, enforces stops/targets/trails/trims on
    non-indicative execution-quality marks, and liquidates margined accounts breaching maintenance margin."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    events: list[tuple[str, str]] = []
    with _reader(db_path) as conn:
        working_ids = [r["id"] for r in conn.execute("SELECT id FROM ma_orders WHERE status = 'working'")]
        open_pos = [dict(r) for r in conn.execute("SELECT * FROM ma_positions WHERE status = 'open'")]
        quotes = {(r["asset_class"], r["symbol"]): dict(r) for r in conn.execute("SELECT * FROM ma_quotes")}
        margined_accs = [dict(r) for r in conn.execute(
            "SELECT * FROM ma_accounts WHERE archived_at IS NULL AND asset_class IN ('futures', 'forex')"
        )]
        enriched_margined = [_enrich_account(conn, a) for a in margined_accs]

    # 1. Atomically transition working limit / stop / stop-limit orders on their original row.
    for oid in working_ids:
        outcome = _process_working_order_atomic(db_path, oid, now)
        if outcome:
            events.append((oid, outcome))

    # 2. Enforce protective hard stop, staged trim, trailing stop, and take-profit strictly on non-indicative marks.
    for pos in open_pos:
        q = quotes.get((pos["asset_class"], pos["symbol"]))
        if not q or q.get("indicative"):
            continue
        mark = _quote_mark(q, pos["side"], ZERO)
        if mark <= ZERO:
            continue
        long_side = pos["side"] in ("long", "yes", "no")
        stop = _dec(pos["stop_price"], ZERO)
        target = _dec(pos["target_price"], ZERO)
        trail = _dec(pos["trail_dist"], ZERO)
        hw = _dec(pos["high_water"], _dec(pos["avg_entry"]))
        entry = _dec(pos["avg_entry"])

        new_hw = max(hw, mark) if long_side else min(hw, mark)
        new_stop = stop
        if trail > ZERO:
            cand_stop = (new_hw - trail) if long_side else (new_hw + trail)
            if long_side and (stop <= ZERO or cand_stop > stop):
                new_stop = cand_stop
            elif (not long_side) and (stop <= ZERO or cand_stop < stop):
                new_stop = cand_stop

        # Hard/trailing stop has strict priority.
        hit_stop = stop > ZERO and ((long_side and mark <= stop) or ((not long_side) and mark >= stop))
        if hit_stop:
            try:
                close_position(db_path, pos["account_id"], pos["id"], source="automation", now=now)
                events.append((pos["id"], "stop_exit"))
                continue
            except LedgerError:
                pass

        # Staged winner trim at +1R (trim 35% + move stop to breakeven).
        done = int(pos.get("scaled_levels_done") or 0)
        if done == 0 and stop > ZERO and entry > ZERO:
            r_dist = abs(entry - stop)
            if r_dist > ZERO:
                trim_px = (entry + r_dist) if long_side else (entry - r_dist)
                hit_trim = (mark >= trim_px) if long_side else (mark <= trim_px)
                if hit_trim:
                    qty = _dec(pos["quantity"])
                    meta = ASSET_CLASS_META[pos["asset_class"]]
                    trim_qty = (qty * D("0.35")).quantize(D("0.0001") if meta["supports_fractional"] else ONE, rounding=ROUND_DOWN)
                    if trim_qty > ZERO and trim_qty < qty:
                        try:
                            close_position(db_path, pos["account_id"], pos["id"], quantity=trim_qty, source="automation", now=now)
                            events.append((pos["id"], "scale_out_trim"))
                        except LedgerError:
                            pass
                    new_stop = max(new_stop, entry) if long_side else (min(new_stop, entry) if new_stop > ZERO else entry)
                    done = 1

        # Take-profit target.
        hit_tp = target > ZERO and ((long_side and mark >= target) or ((not long_side) and mark <= target))
        if hit_tp:
            try:
                close_position(db_path, pos["account_id"], pos["id"], source="automation", now=now)
                events.append((pos["id"], "take_profit"))
                continue
            except LedgerError:
                pass

        if new_hw != hw or new_stop != stop or done != int(pos.get("scaled_levels_done") or 0):
            with transaction(db_path) as conn:
                conn.execute(
                    "UPDATE ma_positions SET high_water = ?, stop_price = ?, scaled_levels_done = ? WHERE id = ? AND status = 'open'",
                    (str(new_hw), str(new_stop) if new_stop > ZERO else None, done, pos["id"]),
                )

    # 3. Deterministic maintenance-margin liquidation guard (strictly when account marks are non-indicative).
    for acc in enriched_margined:
        maint = _dec(acc["maintenance_margin"])
        eq = _dec(acc["equity"])
        if maint > ZERO and eq < maint:
            acc_positions = [p for p in open_pos if p["account_id"] == acc["id"]]
            # Never liquidate on indicative/missing quotes.
            if any((not quotes.get((p["asset_class"], p["symbol"]))) or quotes[(p["asset_class"], p["symbol"])].get("indicative") for p in acc_positions):
                continue
            for pos in acc_positions:
                try:
                    close_position(db_path, acc["id"], pos["id"], source="automation", now=now)
                    with transaction(db_path) as conn:
                        conn.execute(
                            "UPDATE ma_positions SET status='liquidated', close_reason='margin_liquidation' WHERE id=?",
                            (pos["id"],),
                        )
                    events.append((pos["id"], "margin_liquidation"))
                except LedgerError:
                    continue
    return events
