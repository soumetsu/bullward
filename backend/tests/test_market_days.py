"""Notices for days on which the stock market is closed or closes early."""

import asyncio
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from backend import market_days, schwab

ET = ZoneInfo("America/New_York")


def texts(year, month, day, hour=9, minute=0, reports=None):
    return [notice["text"] for notice in market_days.notices(datetime(year, month, day, hour, minute, tzinfo=ET), reports)]


def answer(day, *, is_open=True, end="16:00:00-05:00", **extra):
    hours = {"sessionHours": {"regularMarket": [{"start": f"{day}T09:30:00-05:00", "end": f"{day}T{end}"}]}} if end else {}
    return {"equity": {"EQ": {"date": str(day), "isOpen": is_open, **hours, **extra}}}


@pytest.fixture(autouse=True)
def forget():
    market_days._reports.clear()
    yield
    market_days._reports.clear()


def test_christmas_eve_names_the_early_close_and_the_closed_day():
    assert texts(2026, 12, 24) == [
        "Market closes early today at 1:00 PM ET (Christmas Eve).",
        "Market is closed tomorrow, Fri, Dec 25 (Christmas). Opens again Mon, Dec 28, 9:30 AM ET."]
    assert texts(2026, 12, 24, 13)[0] == "Market closed early today at 1:00 PM ET (Christmas Eve)."


def test_the_day_before_an_early_close_and_the_holiday_itself():
    assert texts(2026, 12, 23) == ["Market closes early tomorrow, Thu, Dec 24, at 1:00 PM ET (Christmas Eve)."]
    assert texts(2026, 12, 25) == ["Market is closed today (Christmas). Opens again Mon, Dec 28, 9:30 AM ET."]
    assert texts(2026, 11, 26) == [
        "Market is closed today (Thanksgiving). Opens again Fri, Nov 27, 9:30 AM ET.",
        "Market closes early tomorrow, Fri, Nov 27, at 1:00 PM ET (Black Friday)."]


def test_a_monday_holiday_is_announced_from_friday_on():
    monday = "(Dr. Martin Luther King Jr. Day). Opens again Tue, Jan 19, 9:30 AM ET."
    assert texts(2027, 1, 15) == [f"Market is closed on Mon, Jan 18 {monday}"]
    assert texts(2027, 1, 16) == [f"Market is closed on Mon, Jan 18 {monday}"]
    assert texts(2027, 1, 17) == [f"Market is closed tomorrow, Mon, Jan 18 {monday}"]


def test_usual_days_and_weekends_say_nothing():
    assert texts(2026, 12, 21) == texts(2026, 12, 26) == texts(2026, 12, 27) == texts(2026, 7, 6) == []


def test_the_day_is_the_one_in_new_york():
    late = datetime(2026, 12, 25, 3, 0, tzinfo=ZoneInfo("UTC"))         # still Dec 24, 10 PM in New York
    assert market_days.notices(late)[0]["day"] == "2026-12-24"


def test_schwab_adds_an_unscheduled_closure_or_early_close():
    today, tomorrow = date(2026, 12, 15), date(2026, 12, 16)
    assert texts(2026, 12, 15, reports={today: {"closed": True, "close": None}}) == [
        "Market is closed today (reported by Schwab, not a scheduled holiday). Opens again Wed, Dec 16, 9:30 AM ET."]
    assert texts(2026, 12, 15, reports={tomorrow: {"closed": False, "close": datetime(2026, 12, 16, 12).time()}}) == [
        "Market closes early tomorrow, Wed, Dec 16, at 12:00 PM ET (reported by Schwab)."]


def test_the_next_open_day_is_after_every_closed_one():
    closed = {"closed": True, "close": None}
    assert texts(2026, 12, 25, reports={date(2026, 12, 28): closed}) == [
        "Market is closed today (Christmas). Opens again Tue, Dec 29, 9:30 AM ET.",
        "Market is closed on Mon, Dec 28 (reported by Schwab, not a scheduled holiday). Opens again Tue, Dec 29, 9:30 AM ET."]


def test_schwab_never_hides_a_scheduled_day():
    usual = {"closed": False, "close": None}
    assert texts(2026, 12, 24, reports={date(2026, 12, 24): usual, date(2026, 12, 25): usual}) == texts(2026, 12, 24)
    half = {"closed": False, "close": datetime(2026, 12, 25, 13).time()}
    assert texts(2026, 12, 25, reports={date(2026, 12, 25): half}) == texts(2026, 12, 25)


def test_reading_schwabs_hours():
    day = date(2026, 12, 24)
    assert market_days.read_hours(answer(day), day) == {"closed": False, "close": None}
    assert str(market_days.read_hours(answer(day, end="13:00:00-05:00"), day)["close"]) == "13:00:00"
    assert market_days.read_hours(answer(day, is_open=False, end=None), day) == {"closed": True, "close": None}


@pytest.mark.parametrize("body", [
    None, [], {}, {"equity": []}, {"equity": {}}, {"equity": {"EQ": None}},
    answer(date(2026, 12, 23)),                                     # another day
    answer(date(2026, 12, 23), is_open=False, end=None),
    answer(date(2026, 12, 24), is_open=False),                      # closed, but with hours
    answer(date(2026, 12, 24), is_open=None, end=None),
    answer(date(2026, 12, 24), end=None),                           # open without hours
    answer(date(2026, 12, 24), end="13:00:00"),                     # no time zone
    answer(date(2026, 12, 24), end="09:00:00-05:00"),
    {"equity": {"EQ": answer(date(2026, 12, 24))["equity"]["EQ"], "other": {}}},
])
def test_an_unclear_answer_says_nothing(body):
    assert market_days.read_hours(body, date(2026, 12, 24)) is None


class Client:
    def __init__(self, replies, state="ok"):
        self.replies, self.asked, self._state = list(replies), [], state

    def state(self):
        return self._state

    def redact(self, text):
        return text

    async def market_hours(self, day):
        self.asked.append(day)
        await asyncio.sleep(0)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def test_schwab_is_asked_once_an_hour_and_a_failure_keeps_the_last_word(monkeypatch):
    day, now = date(2026, 12, 15), [1000.0]
    monkeypatch.setattr(market_days, "monotonic", lambda: now[0])
    client = Client([answer(day, is_open=False, end=None), schwab.SchwabError("down"), answer(day)])
    closed = {"closed": True, "close": None}

    async def twice():
        return await asyncio.gather(market_days.ask(day, client), market_days.ask(day, client))

    assert asyncio.run(twice()) == [closed, None] and len(client.asked) == 1
    now[0] += market_days.AGAIN - 1
    assert asyncio.run(market_days.ask(day, client)) == closed and len(client.asked) == 1
    now[0] += 2
    assert asyncio.run(market_days.ask(day, client)) == closed and len(client.asked) == 2       # failed
    now[0] += market_days.AGAIN_AFTER_FAILURE
    assert asyncio.run(market_days.ask(day, client)) == {"closed": False, "close": None} and len(client.asked) == 3


def test_without_a_schwab_sign_in_the_calendar_decides(monkeypatch):
    client = Client([], state="needs_login")
    monkeypatch.setattr(schwab, "get_client", lambda: client)
    found = asyncio.run(market_days.current(datetime(2026, 12, 25, 12, tzinfo=ET)))
    assert [notice["kind"] for notice in found["notices"]] == ["closed"] and client.asked == []


def test_both_days_are_asked_and_an_outage_leaves_the_calendar(monkeypatch):
    client = Client([schwab.SchwabError("down"), RuntimeError("something else")])
    monkeypatch.setattr(schwab, "get_client", lambda: client)
    found = asyncio.run(market_days.current(datetime(2026, 12, 24, 9, tzinfo=ET)))
    assert [notice["day"] for notice in found["notices"]] == ["2026-12-24", "2026-12-25"]
    assert client.asked == [date(2026, 12, 24), date(2026, 12, 25)]
    assert found["schwab"] == {"2026-12-24": None, "2026-12-25": None}


def test_what_schwab_said_is_in_the_answer(monkeypatch):
    client = Client([answer("2026-12-24", end="13:00:00-05:00"), answer("2026-12-25", is_open=False, end=None)])
    monkeypatch.setattr(schwab, "get_client", lambda: client)
    found = asyncio.run(market_days.current(datetime(2026, 12, 24, 9, tzinfo=ET)))
    assert found["schwab"] == {"2026-12-24": "13:00:00", "2026-12-25": "closed"} and len(found["notices"]) == 2
