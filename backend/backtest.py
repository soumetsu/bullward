"""Walk a single recording forward by receipt time without touching any paper portfolio."""

import argparse
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

from pydantic import AwareDatetime, BaseModel, Field

from .indicators import SmaPair, Window
from .observations import DEFAULT_DB_PATH
from .paper import STARTING_CASH, _price, stamp, trade_balances
from .timeframes import EASTERN, session_bounds

MINUTE = timedelta(minutes=1)


class BacktestRequest(BaseModel, extra="forbid"):
    symbol: str = Field(min_length=1, max_length=64, pattern=r"^\S+$")
    source: str = Field(min_length=1, max_length=64)
    start: AwareDatetime
    end: AwareDatetime
    short: Window = 2
    long: Window = 3
    through_id: int | None = Field(default=None, ge=1, le=2**63 - 1)


def valuation(account, price):
    unrealized = account["shares"] * price - Decimal(account["cost_basis"])
    equity = Decimal(account["cash"]) + account["shares"] * price
    return {**account, "unrealized": str(unrealized), "equity": str(equity)}


def simulate(rows, pair, start):
    account = {"cash": STARTING_CASH, "shares": 0, "cost_basis": "0", "realized": "0"}
    candles, signals = [], []
    # Keep individual quotes only until a minute closes so in-time revisions can replace them.
    open_minutes = {}
    previous_clock = start
    mark = closed_mark = pending = None
    receipt_count = ignored = through_id = 0
    for row_id, source_ms, received, raw_price, revision in rows:
        through_id = max(through_id, row_id)
        receipt_count += 1
        clock = datetime.fromisoformat(received)
        market = datetime.fromtimestamp(source_ms / 1000, UTC)
        minute = market.replace(second=0, microsecond=0)
        bounds = session_bounds(market.astimezone(EASTERN).date())
        price = _price(raw_price)
        valid = (price is not None and start <= market <= clock and bounds
                 and bounds[0] <= market < bounds[1] and previous_clock < minute + MINUTE
                 and clock <= minute + MINUTE)
        if valid and revision is not None:
            for quotes in open_minutes.values():
                quotes.pop(revision, None)
        if valid:
            open_minutes.setdefault(minute, {})[row_id] = (market, receipt_count, price)
        else:
            ignored += 1

        # An order already had to exist before this receipt. A decision below cannot fill here.
        if pending and clock >= pending["expires"]:
            pending.update(status="unfilled", reason="Session ended before a fill.")
            pending = None
        if (pending and valid and clock > pending["submitted"]
                and market >= pending["submitted"] and clock < bounds[1]):
            try:
                account = trade_balances(account, pending["side"], 1, price)
                pending.update(status="filled", fill_price=str(price), filled_at=received,
                               fill_id=row_id, market_time=stamp(market), **valuation(account, price))
            except ValueError as error:
                pending.update(status="rejected", reason=str(error), rejected_at=received)
            pending = None

        for opened in sorted(key for key in open_minutes if key + MINUTE <= clock):
            quotes = open_minutes.pop(opened)
            if not quotes:
                continue
            closed_mark = max(quotes.values())
            close = closed_mark[2]
            short, long, direction = pair.add(close)
            point = {"minute": stamp(opened), "close": str(close), "decided_at": received,
                     "decision_id": row_id, "short": float(short) if short is not None else None,
                     "long": float(long) if long is not None else None, "crossover": direction}
            candles.append(point)
            if not direction:
                continue
            signal = {**point, "status": "skipped"}
            signals.append(signal)
            expires = session_bounds(opened.astimezone(EASTERN).date())[1]
            if clock >= expires:
                signal["reason"] = "Session already ended."
            elif pending:
                signal["reason"] = "An earlier order is pending."
            elif direction == "up" and account["shares"]:
                signal["reason"] = "Already holding one share."
            elif direction == "down" and not account["shares"]:
                signal["reason"] = "No shares to sell."
            else:
                signal.update(side="buy" if direction == "up" else "sell", quantity=1,
                              status="unfilled", submitted=clock,
                              expires=expires)
                pending = signal
        previous_clock = clock

    mark = max((quote for quotes in open_minutes.values() for quote in quotes.values()), default=closed_mark)
    if mark is None:
        raise ValueError("No eligible regular-session prices in this recording and time range.")
    if pending:
        pending["reason"] = "Recording ended before a fill."
    final = valuation(account, mark[2])
    change = Decimal(final["equity"]) - Decimal(STARTING_CASH)
    return {
        "through_id": through_id, "receipts": receipt_count, "ignored": ignored,
        "last_receipt": stamp(previous_clock), "mark": str(mark[2]), "mark_time": stamp(mark[0]),
        "starting_cash": STARTING_CASH, **final, "profit": str(change),
        "return_percent": str(change / Decimal(STARTING_CASH) * 100),
        "orders": sum("side" in s for s in signals),
        "fills": sum(s["status"] == "filled" for s in signals),
        "signals": signals, "candles": candles,
    }


def run_backtest(db_path, request):
    start, end = request.start.astimezone(UTC), request.end.astimezone(UTC)
    if start >= end:
        raise ValueError("Choose an end after the start.")
    pair = SmaPair(request.short, request.long)
    symbol = request.symbol.upper()
    if not db_path.exists():
        raise ValueError("Record market observations before running a backtest.")
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            """SELECT id, source_time_ms, received_at_utc, source_message_json ->> '$.price', revision_of_id
               FROM observations WHERE source = ? AND ticker = ? AND received_at_utc >= ?
                 AND received_at_utc < ? AND id <= ? ORDER BY received_at_utc, id""",
            (request.source, symbol, stamp(start), stamp(end), request.through_id or 2**63 - 1),
        )
        result = simulate(rows, pair, start)
    return {**request.model_dump(mode="json"), "symbol": symbol, **result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol")
    parser.add_argument("source", help="Recorded provider identifier, e.g. webull or yahoo_finance")
    parser.add_argument("start", help="Inclusive receipt time, ISO 8601 with timezone")
    parser.add_argument("end", help="Exclusive receipt time, ISO 8601 with timezone")
    parser.add_argument("--short", type=int, default=2)
    parser.add_argument("--long", type=int, default=3)
    parser.add_argument("--through-id", type=int)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--summary", action="store_true", help="Omit detailed candles and trades")
    args = vars(parser.parse_args())
    db, summary = args.pop("db"), args.pop("summary")
    try:
        result = run_backtest(db, BacktestRequest(**args))
    except (ValueError, sqlite3.Error) as error:
        parser.error(str(error))
    result.update(completed=len(result["candles"]), crossovers=len(result["signals"]))
    if summary:
        del result["candles"], result["signals"]
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()
