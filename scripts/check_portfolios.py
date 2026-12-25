"""Check profile persistence and isolation of paper portfolios."""

from datetime import datetime, timedelta
from decimal import Decimal
from math import isclose
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from backend.decisions import SnapshotRequest, create_snapshot
from backend.observations import initialize_database, record_observation
from backend.paper import LIVE_BOOK, closed_positions, execute_action, paper_state, process_live_account
from backend.workspace import (
    PortfolioSettings, ProfileSettings, create_portfolio, create_profile,
    update_portfolio, update_profile, workspace,
)

TICKER = "AAPL"
from backend.live_feed import SYMBOL as DEFAULT_SYMBOL  # noqa: E402


def at(day, time):
    return datetime.fromisoformat(f"2026-11-{day:02}T{time}Z")


def observe(database, day, time, price):
    receipt = at(day, time)
    if DEFAULT_SYMBOL != TICKER:
        # The always-on market feed's marks set the Dashboard's trading-day clock (daily change); mirror them here.
        record_observation(database, {"id": DEFAULT_SYMBOL, "time": int(receipt.timestamp() * 1000), "price": 500},
                           receipt)
    return record_observation(
        database, {"id": TICKER, "time": int(receipt.timestamp() * 1000), "price": price}, receipt,
    )


class PaperClock(datetime):
    current = at(9, "14:31:00")

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


def order(database, book, quantity, cursor=None):
    return execute_action(database, book, TICKER, "buy", str(uuid4()), quantity, cursor)


def portfolios(database):
    return {str(row["id"]): row for row in workspace(database)["portfolios"]}


def check(database):
    initialize_database(database)
    PaperClock.current = at(9, "14:31:00")
    observe(database, 9, "14:30:05", 95)
    # Round prices: the modelled trading costs of a simulated fill have their own tests.
    with (patch("backend.paper.datetime", PaperClock), patch("backend.workspace.datetime", PaperClock),
          patch("backend.costs.fill_friction", return_value=0.0)):
        existing_order = order(database, LIVE_BOOK, 1)
        first_fill_id = observe(database, 9, "14:31:05", 100)
        PaperClock.current = at(9, "14:31:10")
        process_live_account(database)
        legacy = paper_state(database, LIVE_BOOK, TICKER)
        assert legacy["orders"][0]["id"] == existing_order["id"]
        assert legacy["orders"][0]["observation_id"] == first_fill_id
        assert (legacy["account"]["shares"], Decimal(legacy["account"]["cash"])) == (1, 900)
        initial = workspace(database)
        default_profile = str(initial["default_profile_id"])
        assert len(initial["profiles"]) == len(initial["portfolios"]) == 1
        assert (initial["portfolios"][0]["id"], initial["portfolios"][0]["name"]) == (LIVE_BOOK, "Default")
        assert str(initial["portfolios"][0]["profile_id"]) == default_profile
        assert paper_state(database, LIVE_BOOK, TICKER) == legacy

        profile = create_profile(database, ProfileSettings(name="Research", avatar="★", bio="Swing journal"))
        profile_id = str(profile["id"])
        update_profile(database, profile_id, ProfileSettings(name="Swing", avatar="◆", bio="Notes"))
        profile = next(row for row in workspace(database)["profiles"] if str(row["id"]) == profile_id)
        assert (profile["name"], profile["avatar"], profile["bio"]) == ("Swing", "◆", "Notes")
        second_default, = [row for row in portfolios(database).values() if str(row["profile_id"]) == profile_id]
        assert second_default["name"] == "Default"
        alternate = create_portfolio(database, default_profile, PortfolioSettings(name="Active", symbol="▲"))
        book = str(alternate["id"])
        update_portfolio(database, default_profile, book, PortfolioSettings(name="Momentum", symbol="◇"))
        renamed = portfolios(database)[book]
        # New portfolios start on the app's default chart symbol, not the fixture ticker.
        assert (renamed["name"], renamed["symbol"], renamed["ticker"]) == ("Momentum", "◇", DEFAULT_SYMBOL)
        try:
            update_portfolio(database, profile_id, book, PortfolioSettings(name="Wrong profile"))
        except LookupError:
            pass
        else:
            raise AssertionError("A portfolio accepted an edit through another profile.")

        PaperClock.current = at(9, "20:58:00")
        replay_book = str(uuid4())
        replay_order = order(database, replay_book, 1, cursor=first_fill_id)
        try:
            order(database, book, 1, cursor=first_fill_id)
        except ValueError:
            pass
        else:
            raise AssertionError("A live portfolio accepted a replay cursor.")
        new_order = order(database, book, 2)
        alternate_fill_id = observe(database, 9, "20:59:05", 110)
        PaperClock.current = at(9, "20:59:10")
        process_live_account(database)
        process_live_account(database)
        assert paper_state(database, replay_book, TICKER)["orders"][0]["id"] == replay_order["id"]
        assert paper_state(database, replay_book, TICKER)["orders"][0]["status"] == "pending"
        alternate_orders = paper_state(database, book, TICKER)["orders"]
        assert [(i["id"], i["status"], i["observation_id"]) for i in alternate_orders] == [
            (new_order["id"], "filled", alternate_fill_id),
        ]
        assert replay_book not in portfolios(database)

        observe(database, 10, "15:00:05", 130)
        PaperClock.current = at(10, "15:00:10")
        process_live_account(database)
        summary = portfolios(database)
        active, original, flat = summary[book], summary[LIVE_BOOK], summary[str(second_default["id"])]
        held = {row["symbol"]: row["shares"] for row in active["position_details"]}
        assert (held[TICKER], Decimal(active["cash"]), Decimal(active["value"])) == (2, 780, 1040), active
        assert isclose(float(active["day_change_percent"]), 4, abs_tol=0.005)
        assert (original["shares"], Decimal(original["cash"]), Decimal(original["value"])) == (1, 900, 1030)
        assert isclose(float(original["day_change_percent"]), 100 * (1030 - 1010) / 1010, abs_tol=0.005)
        assert (flat["shares"], Decimal(flat["cash"]), Decimal(flat["value"])) == (0, 1000, 1000)
        assert float(flat["day_change_percent"]) == 0

        snapshot = create_snapshot(database, SnapshotRequest(symbol=TICKER, book=book, timestamp=at(10, "15:00:00")), "Fixture")
        frozen = snapshot["facts"]["account"]
        assert (frozen["book"], frozen["shares"], Decimal(frozen["cash"])) == (book, 2, 780)

        execute_action(database, book, TICKER, "close", str(uuid4()))
        observe(database, 10, "15:00:15", 130)
        PaperClock.current = at(10, "15:00:20")
        process_live_account(database)
        closed = portfolios(database)[book]
        assert (closed["shares"], Decimal(closed["cash"]), Decimal(closed["value"])) == (0, 1040, 1040)
        assert float(closed["day_change_percent"]) == 4  # Sale preserves today's realized gain.

        execute_action(database, LIVE_BOOK, "MSFT", "buy", str(uuid4()), 2)
        receipt = at(10, "15:00:30")
        record_observation(database, {"id": "MSFT", "time": int(receipt.timestamp()*1000), "price": 50}, receipt)
        PaperClock.current = at(10, "15:00:40")
        process_live_account(database)
        msft = paper_state(database, LIVE_BOOK, "MSFT")
        assert msft["account"]["shares"] == 2 and Decimal(msft["account"]["cash"]) == 800
        assert paper_state(database, LIVE_BOOK, "AAPL")["account"]["shares"] == 1
        assert paper_state(database, book, "MSFT")["account"]["shares"] == 0
        assert Decimal(portfolios(database)[LIVE_BOOK]["value"]) == 1030
        execute_action(database, LIVE_BOOK, "MSFT", "close", str(uuid4()), quote_id=msft["last_trade"]["id"])
        assert paper_state(database, LIVE_BOOK, "MSFT")["account"]["shares"] == 0
        assert paper_state(database, LIVE_BOOK, "AAPL")["account"]["shares"] == 1

        daily = closed_positions(database, book, "daily", now=at(10, "15:05:00"))
        assert Decimal(daily["total_gain"]) == 40
        assert len(daily["items"]) == 1 and daily["items"][0]["symbol"] == TICKER
        assert daily["items"][0]["shares"] == 2 and Decimal(daily["items"][0]["gain"]) == 40
        assert closed_positions(database, book, "daily", now=at(12, "15:05:00"))["items"] == []
        weekly = closed_positions(database, book, "weekly", now=at(12, "15:05:00"))
        assert len(weekly["items"]) == 1 and Decimal(weekly["total_gain"]) == 40
        assert closed_positions(database, book, "weekly", now=at(25, "15:05:00"))["items"] == []
        monthly = closed_positions(database, book, "monthly", now=at(25, "15:05:00"))
        assert len(monthly["items"]) == 1 and Decimal(monthly["total_gain"]) == 40
        later = at(10, "15:05:00") + timedelta(days=40)
        assert closed_positions(database, book, "monthly", now=later)["items"] == []
        assert len(closed_positions(database, book, "all", now=later)["items"]) == 1
    print("PASS: default migration, profile edits, isolated live fills, chart evidence, closed positions and daily portfolio values")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="invest-portfolios-") as directory:
        check(Path(directory) / "workspace.sqlite3")
