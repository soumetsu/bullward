"""Import a local Webull tool export into the chart cache without creating replay receipts."""

import argparse
import json
from pathlib import Path

from backend.market_bars import store_bars
from backend.observations import DEFAULT_DB_PATH, initialize_database


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, help="JSON with symbol AAPL and a result array of one-minute Webull bars")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    args = parser.parse_args()
    data = json.loads(args.file.read_text(encoding="utf-8-sig"))
    if data.get("symbol") != "AAPL" or not isinstance(data.get("result"), list):
        parser.error("Expected AAPL minute bars.")
    initialize_database(args.db)
    print("New completed Webull bars:", store_bars(args.db, "AAPL", data["result"], "Webull connector"))


if __name__ == "__main__":
    main()
