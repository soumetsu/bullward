"""Unified cross-asset Dashboard summary, Performance report cards, and digest formatting (Prompt 100)."""

from __future__ import annotations

from contextlib import closing
from decimal import Decimal
import json
import math
from pathlib import Path
import sqlite3
from typing import Any

from . import ledger
from .feeds import base as feed_base
from .types import ASSET_CLASSES, ASSET_CLASS_META

D = Decimal


def _reader(db_path: Path):
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def profile_overview(db_path: Path, profile_id: str) -> dict[str, Any]:
    """Cross-asset summary per asset class for the Dashboard & Markets dropdown."""
    accounts = ledger.list_accounts(db_path, profile_id)
    by_class: dict[str, dict[str, Any]] = {}
    for ac in ASSET_CLASSES:
        meta = ASSET_CLASS_META[ac]
        subset = [a for a in accounts if a["asset_class"] == ac]
        total_eq = sum((D(a["equity"]) for a in subset), D("0"))
        total_pnl = sum((D(a["total_pnl"]) for a in subset), D("0"))
        starting = sum((D(a["starting_cash"]) + D(a["contributions"]) for a in subset), D("0"))
        pnl_pct = float((total_pnl / starting * D("100")).quantize(D("0.01"))) if starting > 0 else 0.0
        active_auto = sum(1 for a in subset if a.get("automation") and not a["automation"].get("paused_at"))
        paused_auto = sum(1 for a in subset if a.get("automation") and a["automation"].get("paused_at"))
        open_pos = sum(int(a.get("open_positions") or 0) for a in subset)
        by_class[ac] = {
            "asset_class": ac,
            "label": meta["label"],
            "short_label": meta["short_label"],
            "icon": meta["icon"],
            "accounts": len(subset),
            "equity": str(total_eq.quantize(D("0.01"))),
            "total_pnl": str(total_pnl.quantize(D("0.01"))),
            "total_pnl_pct": pnl_pct,
            "open_positions": open_pos,
            "active_automations": active_auto,
            "paused_automations": paused_auto,
        }
    grand_equity = sum((D(v["equity"]) for v in by_class.values()), D("0"))
    grand_pnl = sum((D(v["total_pnl"]) for v in by_class.values()), D("0"))
    return {
        "asset_classes": list(by_class.values()),
        "by_class": by_class,
        "total_accounts": len(accounts),
        "total_equity": str(grand_equity.quantize(D("0.01"))),
        "total_pnl": str(grand_pnl.quantize(D("0.01"))),
        "total_active_automations": sum(v["active_automations"] for v in by_class.values()),
        "feeds": feed_base.all_health(),
    }


def _report_card(positions: list[dict[str, Any]], orders: list[dict[str, Any]], equity_curve: list[dict[str, Any]],
                 asset_class: str) -> dict[str, Any]:
    closed = [p for p in positions if p["status"] != "open"]
    pnls = [float(p["realized_pnl"]) for p in closed]
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x < 0]
    win_rate = round(len(wins) / len(pnls) * 100.0, 2) if pnls else None
    gross_win, gross_loss = sum(wins), abs(sum(losses))
    pf = round(gross_win / gross_loss, 3) if gross_loss > 0 else (None if not gross_win else 99.0)
    net_pnl = round(sum(pnls), 2)
    total_fees = round(sum(float(o["fee_paid"] or 0) for o in orders if o["status"] == "filled"), 2)
    gross = net_pnl + total_fees
    cost_drag = round(total_fees / abs(gross) * 100.0, 2) if abs(gross) > 1e-6 else None

    # Asset-specific diagnostics.
    extra: dict[str, Any] = {}
    if asset_class == "events":
        brier_terms = []
        settled_units = 0.0
        for p in closed:
            if p.get("close_reason") in ("settled_yes", "settled_no"):
                outcome = 1.0 if p["close_reason"] == f"settled_{p['side']}" else 0.0
                prob = float(p["avg_entry"])
                units = float(p.get("initial_quantity") or 1.0)
                brier_terms.append((prob - outcome) ** 2)
                settled_units += units
        extra["brier_score"] = round(sum(brier_terms) / len(brier_terms), 4) if brier_terms else None
        extra["brier_basis"] = "entry_market_odds"
        extra["settled_positions"] = len(brier_terms)
        extra["settled_contracts"] = int(round(settled_units))
    elif asset_class in ("futures", "forex"):
        long_pnl = round(sum(float(p["realized_pnl"]) for p in closed if p["side"] == "long"), 2)
        short_pnl = round(sum(float(p["realized_pnl"]) for p in closed if p["side"] == "short"), 2)
        peak_margin = max((float(pt.get("margin_used") or 0) for pt in equity_curve), default=0.0)
        extra["long_pnl"] = long_pnl
        extra["short_pnl"] = short_pnl
        extra["peak_margin_used"] = round(peak_margin, 2)

    return {
        "closed_trades": len(closed),
        "open_positions": sum(1 for p in positions if p["status"] == "open"),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": win_rate,
        "profit_factor": pf,
        "net_pnl": net_pnl,
        "total_fees": total_fees,
        "cost_drag_pct": cost_drag,
        **extra,
    }


def performance_summary(db_path: Path, profile_id: str, asset_class: str | None = None) -> dict[str, Any]:
    accounts = ledger.list_accounts(db_path, profile_id, asset_class=asset_class)
    items = []
    with _reader(db_path) as conn:
        for acc in accounts:
            acc_id = acc["id"]
            positions = [dict(r) for r in conn.execute(
                "SELECT * FROM ma_positions WHERE account_id = ? ORDER BY opened_at DESC LIMIT 300", (acc_id,)
            )]
            orders = [dict(r) for r in conn.execute(
                "SELECT * FROM ma_orders WHERE account_id = ? ORDER BY submitted_at DESC LIMIT 300", (acc_id,)
            )]
            curve = [dict(r) for r in conn.execute(
                "SELECT * FROM ma_equity_snapshots WHERE account_id = ? ORDER BY session_date ASC LIMIT 365", (acc_id,)
            )]
            card = _report_card(positions, orders, curve, acc["asset_class"])
            items.append({"account": acc, "card": card, "curve": curve, "recent_closed": [p for p in positions if p["status"] != "open"][:40]})
    return {"items": items, "asset_class": asset_class or "all"}


def digest_markdown_section(db_path: Path) -> str:
    """Plain-Markdown summary block appended to the nightly paper performance digest."""
    with _reader(db_path) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ma_accounts'").fetchone():
            return ""
        accounts = [dict(r) for r in conn.execute("SELECT * FROM ma_accounts WHERE archived_at IS NULL ORDER BY asset_class, name")]
        if not accounts:
            return ""
        lines = ["\n## Multi-Asset Paper Accounts\n"]
        for raw in accounts:
            acc = ledger._enrich_account(conn, raw)
            auto_txt = "no automation"
            if acc.get("automation"):
                auto_txt = f"{acc['automation']['strategy']} ({'paused' if acc['automation'].get('paused_at') else 'running'})"
            lines.append(
                f"- **{ASSET_CLASS_META[acc['asset_class']]['short_label']} · {acc['name']}** ({acc['account_kind']}): "
                f"equity ${acc['equity']}, total P&L ${acc['total_pnl']} ({acc['total_pnl_pct']:+.2f}%), "
                f"open {acc['open_positions']}, {auto_txt}"
            )
    return "\n".join(lines) + "\n"
