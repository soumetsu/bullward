"""Independent window sums, crossover directions, prefix stability and execution checks."""

import argparse
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.backtest import BacktestRequest, run_backtest
from backend.observations import DEFAULT_DB_PATH, SOURCE, initialize_database, record_observation
from scripts.check_prompt9 import at, save


def reference(result):
    closes, previous = [], None
    for row in result["candles"]:
        closes.append(Decimal(row["close"]))
        expected = []
        for name in ("short", "long"):
            length = result[name]
            average = sum(closes[-length:]) / length if len(closes) >= length else None
            assert row[name] == (float(average) if average is not None else None)
            expected.append(average)
        a, b = expected
        direction = None
        if b is not None and a != b:
            above = a > b
            if previous is not None and above != previous:
                direction = "up" if above else "down"
            previous = above
        assert row["crossover"] == direction
    assert [(s["minute"], s["crossover"]) for s in result["signals"]] == [
        (c["minute"], c["crossover"]) for c in result["candles"] if c["crossover"]]
    for trade in result["signals"]:
        if trade["status"] == "filled":
            assert datetime.fromisoformat(trade["filled_at"]) > trade["submitted"]
            assert datetime.fromisoformat(trade["market_time"]) >= trade["submitted"]
    assert Decimal(result["profit"]) == Decimal(result["realized"]) + Decimal(result["unrealized"])
    print(f"PASS: independent SMA values and directions on {len(closes)} closes, "
          f"{len(result['signals'])} crossovers, {result['fills']} fills, equity {result['equity']}.")


def check(db):
    initialize_database(db)
    request = BacktestRequest(symbol="AAPL", source=SOURCE, start=at("14:30:00"), end=at("15:00:00"))
    for i, price in enumerate([13, 10, 7, 13, 19, 7]):
        save(db, "AAPL", f"14:{30+i}:05", price)
    prefix = run_backtest(db, request)
    assert len(prefix["candles"]) == 5 and prefix["orders"] == 1 and prefix["fills"] == 0
    # Neither a later receipt of an older price nor a different provider may fill the order.
    record_observation(db, {"id": "AAPL", "price": 999, "time": int(at("14:34:55").timestamp()*1000)},
                       at("14:35:06"))
    record_observation(db, {"id": "AAPL", "price": 888, "time": int(at("14:35:07").timestamp()*1000)},
                       at("14:35:07"), source="yahoo_finance")
    save(db, "AAPL", "14:35:15", 8)
    save(db, "AAPL", "14:36:05", 11)
    opened = run_backtest(db, request)
    assert opened["shares"] == 1 and Decimal(opened["cash"]) == 992 and Decimal(opened["unrealized"]) == 3
    save(db, "AAPL", "14:37:05", 12)
    save(db, "AAPL", "14:37:15", 14)
    before = db.read_bytes()
    result = run_backtest(db, request)
    reference(result)
    assert result["candles"][:5] == prefix["candles"]
    assert result["signals"][0]["decision_id"] == prefix["signals"][0]["decision_id"]
    assert result["shares"] == 0 and Decimal(result["realized"]) == 6
    assert run_backtest(db, request.model_copy(update={"through_id": prefix["through_id"]})) == prefix
    assert db.read_bytes() == before
    print("PASS: isolated source, stale receipt excluded, open mark, realized exit, stable prefix, unchanged ledger.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recorded", action="store_true", help="Also verify the local December 3 AAPL audit.")
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        check(Path(directory) / "test.sqlite3")
    if args.recorded:
        reference(run_backtest(DEFAULT_DB_PATH, BacktestRequest(
            symbol="AAPL", source="yahoo_finance", start="2026-12-03T14:30:00Z",
            end="2026-12-03T16:30:00Z", through_id=207555)))
