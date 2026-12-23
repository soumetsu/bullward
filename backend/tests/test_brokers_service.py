"""Brokerage snapshots and the unmounted read-only routes: caching, isolation between providers, privacy."""
import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from hashlib import sha256
import json
import logging
import os
import stat

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx2 as httpx
import pytest

from backend import schwab, settings
from backend.brokers import rejections, routes, service as service_module, webull_live
from backend.brokers.base import Balances, BrokerAccount, BrokerError, Capabilities, ConnectionState as State, Page, Position
from backend.brokers.identity import Identities
from backend.brokers.schwab_accounts import SchwabAccounts
from backend.brokers.service import BrokerService
from backend.brokers.webull_live import WebullLiveReader

NOW = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)
HELD = Page((Position("AAPL", "equity", long_quantity=D(1)),))


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


class FakeAdapter:
    order_days = 7
    stamp = "1"

    def login_stamp(self):
        return self.stamp and sha256(self.stamp.encode()).hexdigest()

    def __init__(self, known, provider="schwab", *, accounts=1, equity=D(100), positions=HELD, delay=0.0):
        self.known, self.provider, self.delay = known, provider, delay
        self.ids = [f"{provider.upper()}RAWID{index}" for index in range(accounts)]
        self.equity, self.held, self.calls, self.fail, self.read = equity, positions, [], {}, set()

    async def _call(self, name, index=0):
        self.calls.append(name)
        if name != "accounts":
            self.read.add(index)
        await asyncio.sleep(self.delay)
        if error := self.fail.get((name, index)) or self.fail.get(name):
            raise error

    async def accounts(self):
        await self._call("accounts")
        self.prints = self.known.remember(self.provider, [{"id": raw, "number": raw} for raw in self.ids])
        return tuple(BrokerAccount(self.provider, fingerprint, "••1234") for fingerprint in self.prints)

    def describe(self, account):
        return account

    async def balances(self, fingerprint):
        await self._call("balances", self.prints.index(fingerprint))
        return Balances(NOW, equity=self.equity, cash=self.equity)

    async def positions(self, fingerprint):
        await self._call("positions", self.prints.index(fingerprint))
        return self.held

    async def orders(self, fingerprint, since, until):
        await self._call("orders", self.prints.index(fingerprint))
        return Page(())

    def capabilities(self, fingerprint):
        return Capabilities("aggregate", True, False)

    def drop_cached(self):
        pass

    async def aclose(self):
        self.calls.append("closed")


@pytest.fixture
def ids(tmp_path):
    return Identities(tmp_path / "broker-fingerprint.key")


class Owned:
    """The service as one owner uses it: every account the fake adapter has is linked, unless ``linked`` says otherwise."""

    def __init__(self, service, adapters):
        self.service = service
        # no fingerprints can be computed with the damaged key that one test uses
        self.linked = {adapter.provider: frozenset(adapter.known._digest(f"{adapter.provider}:{raw}") for raw in adapter.ids)
                       for adapter in adapters if not adapter.known.path.exists() or adapter.known.path.read_text() != "{"}

    def __getattr__(self, name):
        return getattr(self.service, name)

    async def snapshot(self, provider, **options):
        return await self.service.snapshot(provider, linked=self.linked.get(provider, frozenset({"f" * 64})), **options)

    async def snapshots(self, **options):
        return await self.service.snapshots(self.linked, **options)


def build(ids, *adapters, **options):
    clock = Clock()
    return Owned(BrokerService(list(adapters), ids, clock=clock, now=lambda: NOW, **options), adapters), clock


def error(state, sent=True):
    return BrokerError(state, f"reading failed: {state}", sent=sent)


def test_snapshot_is_reused_until_its_ttl(ids):
    adapter = FakeAdapter(ids)
    service, clock = build(ids, adapter, ttl=30)

    async def run():
        first = await service.snapshot("schwab")
        clock.now = 29.9
        assert await service.snapshot("schwab") is first
        clock.now = 30
        assert await service.snapshot("schwab") is not first

    asyncio.run(run())
    assert adapter.calls.count("accounts") == 2


def test_concurrent_callers_share_one_refresh_even_when_one_gives_up(ids):
    adapter = FakeAdapter(ids, delay=0.01)
    service, _ = build(ids, adapter)

    async def run():
        impatient = asyncio.create_task(service.snapshot("schwab"))
        others = [asyncio.create_task(service.snapshot("schwab")) for _ in range(5)]
        await asyncio.sleep(0.005)
        impatient.cancel()
        results = await asyncio.gather(*others)
        assert all(result is results[0] for result in results) and results[0].state is State.CONNECTED
        with pytest.raises(asyncio.CancelledError):
            await impatient

    asyncio.run(run())
    assert adapter.calls == ["accounts", "balances", "positions", "orders"]


def test_one_failing_provider_does_not_hide_the_other(ids):
    broken, healthy = FakeAdapter(ids, "webull"), FakeAdapter(ids)
    broken.fail["accounts"] = RuntimeError("payload with WEBULLRAWID0")
    service, _ = build(ids, broken, healthy)
    webull, good = asyncio.run(service.snapshots())
    assert webull.state is State.PROVIDER_ERROR and "RAWID" not in webull.message
    assert [row.state for row in webull.accounts] == [State.PROVIDER_ERROR] and webull.accounts[0].balances is None
    assert good.state is State.CONNECTED and len(good.accounts) == 1


@pytest.mark.parametrize("equity, positions, state", [
    (D(0), Page(()), State.CONNECTED_EMPTY), (D(0), None, State.PROVIDER_ERROR), (D(0), HELD, State.CONNECTED),
    (D("0.01"), Page(()), State.CONNECTED), (None, Page(()), State.CONNECTED), (None, None, State.PROVIDER_ERROR),
    (D(0), Page((), complete=False), State.CONNECTED), (D(0), Page(()), State.CONNECTED_EMPTY)])
def test_an_empty_account_is_a_successful_connection(ids, equity, positions, state):
    service, _ = build(ids, FakeAdapter(ids, equity=equity, positions=positions))
    snapshot = asyncio.run(service.snapshot("schwab"))
    assert snapshot.state is state and snapshot.accounts[0].state is state


def test_no_shared_account_is_a_permission_problem_not_an_empty_account(ids):
    service, _ = build(ids, FakeAdapter(ids, accounts=0))
    snapshot = asyncio.run(service.service.snapshot("schwab", linked=frozenset({"a" * 64})))
    assert snapshot.state is State.PERMISSION_UNAVAILABLE


def test_a_denied_account_is_reported_but_does_not_hide_or_slow_the_others(ids):
    adapter = FakeAdapter(ids, accounts=2)
    adapter.fail["balances", 0] = error(State.PERMISSION_UNAVAILABLE)
    service, clock = build(ids, adapter)

    async def run():
        for step in range(3):
            clock.now = step * 30
            snapshot = await service.snapshot("schwab")
        return snapshot

    snapshot = asyncio.run(run())
    denied, fine = snapshot.accounts
    assert snapshot.state is State.PERMISSION_UNAVAILABLE and snapshot.message == str(adapter.fail["balances", 0])
    assert denied.state is State.PERMISSION_UNAVAILABLE and denied.balances is None and denied.positions == HELD
    assert fine.state is State.CONNECTED and not fine.problems and adapter.calls.count("accounts") == 3


@pytest.mark.parametrize("name", ["balances", "positions", "orders"])
@pytest.mark.parametrize("state", [State.AUTH_EXPIRED, State.RATE_LIMITED, State.PROVIDER_ERROR, State.PERMISSION_UNAVAILABLE])
@pytest.mark.parametrize("provider", ["schwab", "webull"])
def test_a_provider_with_a_failed_section_is_not_called_connected(ids, provider, state, name):
    adapter = FakeAdapter(ids, provider)
    adapter.fail[name] = error(state)
    service, _ = build(ids, adapter)

    async def run():
        for fresh in (False, True, True):
            snapshot = await service.snapshot(provider, fresh=fresh)
            row = snapshot.accounts[0]
            assert (snapshot.state, row.state, row.sections[name].state) == (state, state, state)
            assert snapshot.message == row.sections[name].message == str(adapter.fail[name])
            assert set(row.problems) == {key for key, part in row.sections.items() if part.state is not State.CONNECTED}

    asyncio.run(run())
    if state in (State.AUTH_EXPIRED, State.RATE_LIMITED):
        assert adapter.calls.count("accounts") == 1


def test_every_section_has_its_own_state_and_time(ids):
    adapter = FakeAdapter(ids)
    adapter.fail["positions"] = error(State.PERMISSION_UNAVAILABLE)
    times = iter(NOW + timedelta(seconds=step) for step in range(100))
    service, _ = build(ids, adapter)
    service.service.now = lambda: next(times)
    row = asyncio.run(service.snapshot("schwab")).accounts[0]
    states = {name: part.state for name, part in row.sections.items()}
    assert states == {"balances": State.CONNECTED, "positions": State.PERMISSION_UNAVAILABLE, "orders": State.CONNECTED}
    assert row.sections["balances"].as_of == NOW                    # the broker data's own time
    assert row.sections["balances"].as_of < row.sections["positions"].as_of < row.sections["orders"].as_of


def test_the_worst_section_of_any_account_decides(ids):
    adapter = FakeAdapter(ids, accounts=3)
    adapter.fail["positions", 0] = error(State.PROVIDER_ERROR)
    adapter.fail["orders", 1] = error(State.PERMISSION_UNAVAILABLE)
    service, _ = build(ids, adapter)
    snapshot = asyncio.run(service.snapshot("schwab"))
    assert snapshot.state is State.PERMISSION_UNAVAILABLE and snapshot.accounts[2].state is State.CONNECTED
    adapter.fail["orders", 2] = error(State.RATE_LIMITED)
    assert asyncio.run(service.snapshot("schwab", fresh=True)).state is State.RATE_LIMITED


# --- one account's failure stays its own (N7), and what is not stated is not empty (N8, N10) -------------------------

@pytest.mark.parametrize("state", [State.PERMISSION_UNAVAILABLE, State.PROVIDER_ERROR])
@pytest.mark.parametrize("sections", [("balances",), ("balances", "positions", "orders")])
def test_a_failing_account_leaves_other_scopes_alone(ids, state, sections):
    adapter = FakeAdapter(ids, accounts=2)
    service, clock = build(ids, adapter)
    a, b = (ids._digest(f"schwab:{raw}") for raw in adapter.ids)
    read = lambda *linked, **options: asyncio.run(  # noqa: E731
        service.service.snapshot("schwab", linked=frozenset(linked), **options))
    healthy = read(b)
    for name in sections:
        adapter.fail[name, 0] = error(state)
    denied = read(a)
    assert denied.state is state and service._held == {}
    assert read(b) is healthy                                       # still cached
    assert read(a) is denied                                        # and so is the failure, for its own time only
    fresh = read(b, fresh=True)
    assert fresh.state is State.CONNECTED and fresh.accounts[0].balances is not None
    assert service.invalidate("schwab", b) and read(b).state is State.CONNECTED
    both = {row.account.fingerprint: row.state for row in read(a, b).accounts}
    assert both == {a: state, b: State.CONNECTED}
    calls = adapter.calls.count("accounts")
    clock.now = 30
    read(a)
    assert adapter.calls.count("accounts") == calls + 1


@pytest.mark.parametrize("state", [State.AUTH_EXPIRED, State.RATE_LIMITED])
def test_a_provider_level_failure_concerns_every_scope(ids, state):
    adapter = FakeAdapter(ids, accounts=2)
    service, _ = build(ids, adapter)
    a, b = (ids._digest(f"schwab:{raw}") for raw in adapter.ids)
    asyncio.run(service.service.snapshot("schwab", linked=frozenset({b})))
    adapter.fail["orders", 0] = error(state)
    asyncio.run(service.service.snapshot("schwab", linked=frozenset({a})))
    calls = len(adapter.calls)
    other = asyncio.run(service.service.snapshot("schwab", linked=frozenset({b}), fresh=True))
    assert other.state is state and len(adapter.calls) == calls
    assert [(row.account.fingerprint, row.state, row.account.mask) for row in other.accounts] == [(b, state, "••WID1")]


def test_positions_the_broker_did_not_state_are_an_error_not_an_empty_account(ids):
    service, _ = build(ids, FakeAdapter(ids, equity=D(0), positions=None))
    snapshot = asyncio.run(service.snapshot("schwab"))
    row = snapshot.accounts[0]
    assert (snapshot.state, row.state, row.positions) == (State.PROVIDER_ERROR, State.PROVIDER_ERROR, None)
    assert row.sections["positions"].state is State.PROVIDER_ERROR and "did not state" in row.sections["positions"].message
    assert row.sections["balances"].state is State.CONNECTED and row.balances.equity == 0


@pytest.mark.parametrize("failure, state", [
    (None, State.PERMISSION_UNAVAILABLE), (error(State.AUTH_EXPIRED), State.AUTH_EXPIRED),
    (error(State.PROVIDER_ERROR), State.PROVIDER_ERROR), (error(State.NOT_CONFIGURED, sent=False), State.NOT_CONFIGURED)])
def test_linked_accounts_stay_listed_when_the_login_lists_none(ids, failure, state):
    adapter = FakeAdapter(ids)
    service, clock = build(ids, adapter)
    linked = service.linked["schwab"]
    asyncio.run(service.snapshot("schwab"))
    if failure:
        adapter.fail["accounts"] = failure
    else:
        adapter.ids = []
    clock.now = 31
    snapshot = asyncio.run(service.snapshot("schwab"))
    assert snapshot.state is state and {row.account.fingerprint for row in snapshot.accounts} == linked
    (row,) = snapshot.accounts
    assert row.state is state and {part.state for part in row.sections.values()} == {state}
    assert (row.balances, row.positions, row.orders) == (None, None, None)
    found = asyncio.run(service.discover("schwab"))
    assert (found.state, found.accounts, found.found) == (state, (), ())


def test_a_section_is_never_newer_than_the_start_of_its_read(ids):
    adapter = FakeAdapter(ids)
    service, _ = build(ids, adapter)
    service.service.now = lambda: NOW - timedelta(seconds=12)       # the adapter stamps NOW, 12 s after the read began
    row = asyncio.run(service.snapshot("schwab")).accounts[0]
    assert {part.as_of for part in row.sections.values()} == {NOW - timedelta(seconds=12)}


def test_a_rate_limit_stops_the_refresh_and_backs_off(ids):
    adapter = FakeAdapter(ids, accounts=3)
    adapter.fail["positions", 0] = error(State.RATE_LIMITED)
    service, clock = build(ids, adapter)

    async def refreshes(until):
        while clock.now < until:
            await service.snapshot("schwab")
            clock.now += 10

    asyncio.run(refreshes(10))
    assert adapter.calls == ["accounts", "balances", "positions"]
    snapshot = asyncio.run(service.snapshot("schwab"))
    assert snapshot.state is State.RATE_LIMITED and snapshot.accounts[2].problems.keys() == {"balances", "positions", "orders"}
    asyncio.run(refreshes(2000))
    assert 7 <= adapter.calls.count("accounts") <= 11           # 30, 60, 120, 240 and then every 300 seconds
    adapter.fail.clear()
    service.reset("schwab")
    assert asyncio.run(service.snapshot("schwab")).state is State.CONNECTED


def test_a_problem_found_locally_is_rechecked_at_the_normal_pace(ids):
    adapter = FakeAdapter(ids)
    adapter.fail["accounts"] = error(State.AUTH_EXPIRED, sent=False)
    service, clock = build(ids, adapter)

    async def run():
        for step in range(5):
            clock.now = step * 30
            await service.snapshot("schwab")

    asyncio.run(run())
    assert len(adapter.calls) == 5


def test_forget_stops_a_running_refresh_so_nothing_comes_back(ids):
    adapter = FakeAdapter(ids, delay=0.01)
    service, _ = build(ids, adapter)

    async def run():
        fingerprint = (await service.snapshot("schwab")).accounts[0].account.fingerprint
        service.reset("schwab")
        running = asyncio.create_task(service.snapshot("schwab"))
        await asyncio.sleep(0.005)
        assert service.forget("schwab") is True
        assert (await running).state is State.PROVIDER_ERROR
        await asyncio.sleep(0.03)
        assert ids.resolve("schwab", fingerprint) is None

        assert (await service.snapshot("schwab")).accounts == ()

    asyncio.run(run())
    assert adapter.calls.count("accounts") == 2


def test_fresh_reads_begin_after_the_call_and_are_shared(ids):
    adapter = FakeAdapter(ids, delay=0.01)
    service, _ = build(ids, adapter)

    async def run():
        cached = await service.snapshot("schwab")
        assert await service.snapshot("schwab") is cached
        fresh = await service.snapshot("schwab", fresh=True)
        assert fresh is not cached and await service.snapshot("schwab") is fresh
        # a refresh that already runs is too old for a fresh caller; two such callers share the next one
        service.reset("schwab")
        running = asyncio.create_task(service.snapshot("schwab"))
        await asyncio.sleep(0.005)
        first, second = await asyncio.gather(*(service.snapshot("schwab", fresh=True) for _ in range(2)))
        assert first is second and first is not await running

    asyncio.run(run())
    assert adapter.calls.count("accounts") == 4


# --- only linked accounts (F1) --------------------------------------------------------------------------------------

def test_only_linked_accounts_are_read_or_listed(ids):
    adapter = FakeAdapter(ids, accounts=3)
    service, _ = build(ids, adapter)
    prints = [ids._digest(f"schwab:{raw}") for raw in adapter.ids]
    snapshot = asyncio.run(service.service.snapshot("schwab", linked=frozenset({prints[1]})))
    assert [row.account.fingerprint for row in snapshot.accounts] == [prints[1]] and snapshot.state is State.CONNECTED
    assert adapter.read == {1}
    other = asyncio.run(service.service.snapshot("schwab", linked=frozenset({prints[2]})))      # another profile
    assert [row.account.fingerprint for row in other.accounts] == [prints[2]] and adapter.read == {1, 2}


@pytest.mark.parametrize("linked", [None, frozenset()])
def test_without_a_linked_account_nothing_is_asked_or_returned(ids, linked):
    adapter = FakeAdapter(ids)
    service, _ = build(ids, adapter)
    snapshot = asyncio.run(service.service.snapshot("schwab", linked=linked))
    assert (snapshot.state, snapshot.accounts, adapter.calls) == (State.NOT_CONFIGURED, (), [])
    assert asyncio.run(service.service.snapshots({"schwab": linked})) == () and adapter.calls == []
    assert asyncio.run(service.service.snapshots({})) == ()


def test_the_scope_has_no_default(ids):
    service, _ = build(ids, FakeAdapter(ids))
    with pytest.raises(TypeError):
        asyncio.run(service.service.snapshot("schwab"))
    with pytest.raises(TypeError):
        asyncio.run(service.service.snapshots())


def test_discovery_lists_every_account_but_reads_none(ids):
    adapter = FakeAdapter(ids, accounts=3)
    service, _ = build(ids, adapter)
    found = asyncio.run(service.discover("schwab"))
    assert found.state is State.CONNECTED and len(found.found) == 3 and found.accounts == ()
    assert adapter.calls == ["accounts"]
    empty = build(ids, FakeAdapter(ids, accounts=0))[0]
    assert asyncio.run(empty.discover("schwab")).state is State.PERMISSION_UNAVAILABLE


def test_a_linked_account_the_broker_no_longer_shares_is_shown_as_such(ids):
    adapter = FakeAdapter(ids)
    service, _ = build(ids, adapter)
    gone = "a" * 64
    snapshot = asyncio.run(service.service.snapshot("schwab", linked=service.linked["schwab"] | {gone}))
    fine, missing = sorted(snapshot.accounts, key=lambda row: row.account.fingerprint == gone)
    assert fine.state is State.CONNECTED and missing.state is State.PERMISSION_UNAVAILABLE
    assert missing.balances is None and set(missing.problems) == {"balances", "positions", "orders"}


def test_a_disconnected_provider_stays_disconnected_until_connect(ids):
    adapter = FakeAdapter(ids)
    service, _ = build(ids, adapter)

    async def run():
        await service.snapshot("schwab")
        service.forget("schwab")
        calls = len(adapter.calls)
        for snapshot in (await service.snapshot("schwab"), await service.snapshot("schwab", fresh=True),
                         *await service.snapshots(), await service.discover("schwab")):
            assert (snapshot.state, snapshot.accounts, snapshot.found) == (State.NOT_CONFIGURED, (), ())
        service.reset("schwab")                 # e.g. after a new login for market data
        await service.snapshot("schwab")
        assert len(adapter.calls) == calls and ids.resolve("schwab", next(iter(service.linked["schwab"]))) is None
        service.connect("schwab")
        assert (await service.snapshot("schwab")).state is State.CONNECTED

    asyncio.run(run())


def test_forget_stops_a_running_discovery_too(ids):
    adapter = FakeAdapter(ids, delay=0.01)
    service, _ = build(ids, adapter)

    async def run():
        running = asyncio.create_task(service.discover("schwab"))
        waiting = asyncio.create_task(service.snapshot("schwab"))       # waits for the discovery to end
        await asyncio.sleep(0.005)
        service.forget("schwab")
        assert (await running).found == () and (await waiting).accounts == ()
        await asyncio.sleep(0.03)

    asyncio.run(run())
    assert adapter.calls == ["accounts"] and ids._accounts == {}


# --- back-off (F6) --------------------------------------------------------------------------------------------------

def test_a_rejected_webull_login_is_left_alone_for_long(ids):
    """Webull locks an app key for 24 hours after 100 failed logins in a day."""
    adapter = FakeAdapter(ids, "webull")
    adapter.fail["accounts"] = error(State.AUTH_EXPIRED)
    service, clock = build(ids, adapter)

    async def run():
        while clock.now < 86400:
            await service.snapshot("webull", fresh=clock.now % 60 == 0)
            service.invalidate("webull", next(iter(service.linked["webull"])))
            clock.now += 30

    asyncio.run(run())
    assert len(adapter.calls) == 3
    clock.now += 86400 * 30
    stopped = asyncio.run(service.snapshot("webull"))
    assert len(adapter.calls) == 3 and "until the login changes" in stopped.message
    adapter.fail.clear()
    assert asyncio.run(service.snapshot("webull")).state is State.AUTH_EXPIRED
    service.connect("webull")
    assert asyncio.run(service.snapshot("webull")).state is State.CONNECTED


def rejected(ids, times=3):
    adapter = FakeAdapter(ids, "webull")
    adapter.fail["orders"] = error(State.AUTH_EXPIRED)
    service, clock = build(ids, adapter)
    for _ in range(times):
        asyncio.run(service.snapshot("webull"))
        clock.now += 4000
    assert adapter.calls.count("accounts") == times
    return adapter, service, clock


@pytest.mark.parametrize("times", [1, 3])
def test_a_changed_login_ends_the_breaker_by_itself(ids, times):
    adapter, service, clock = rejected(ids, times)
    if times == 1:
        clock.now = 10          # still inside the first wait
    adapter.stamp = "2"
    adapter.fail.clear()
    assert asyncio.run(service.snapshot("webull")).state is State.CONNECTED
    assert adapter.calls.count("accounts") == times + 1


def test_a_changed_login_does_not_end_a_rate_limit(ids):
    adapter, service, clock = rejected(ids, 1)
    adapter.fail["orders"] = error(State.RATE_LIMITED)
    asyncio.run(service.snapshot("webull"))
    calls = len(adapter.calls)
    adapter.stamp = "2"
    assert asyncio.run(service.snapshot("webull")).state is State.RATE_LIMITED and len(adapter.calls) == calls


def test_a_changed_login_that_is_rejected_too_starts_the_waits_again(ids):
    adapter, service, clock = rejected(ids)
    adapter.stamp = "2"
    asyncio.run(service.snapshot("webull"))
    clock.now += 899
    asyncio.run(service.snapshot("webull"))
    assert adapter.calls.count("accounts") == 4
    clock.now += 2
    asyncio.run(service.snapshot("webull"))
    assert adapter.calls.count("accounts") == 5


def test_a_login_replaced_during_the_rejected_refresh_is_tried(ids):
    adapter = FakeAdapter(ids, "webull", delay=0.01)
    adapter.fail["accounts"] = error(State.AUTH_EXPIRED)
    service, _ = build(ids, adapter)

    async def run():
        running = asyncio.create_task(service.snapshot("webull"))
        await asyncio.sleep(0.005)
        adapter.stamp = "2"
        await running
        adapter.fail.clear()
        assert (await service.snapshot("webull")).state is State.CONNECTED

    asyncio.run(run())


def test_other_failures_in_between_do_not_reset_the_count_of_rejected_logins(ids):
    adapter, service, clock = rejected(ids, 2)
    for failure in (error(State.RATE_LIMITED), error(State.AUTH_EXPIRED, sent=False)):
        adapter.fail["accounts"] = failure
        asyncio.run(service.snapshot("webull"))
        clock.now += 4000
    adapter.fail["accounts"] = error(State.AUTH_EXPIRED)
    asyncio.run(service.snapshot("webull"))         # the third in a row
    calls = len(adapter.calls)
    clock.now += 86400
    asyncio.run(service.snapshot("webull"))
    assert len(adapter.calls) == calls


def test_only_a_full_read_of_the_rejected_accounts_resets_the_count(ids):
    """N9: the account list may work while the login is refused for account data."""
    adapter = FakeAdapter(ids, "webull", accounts=2)
    a, b = (ids._digest(f"webull:{raw}") for raw in adapter.ids)
    adapter.fail["orders", 0] = error(State.AUTH_EXPIRED)
    service, clock = build(ids, adapter)
    read = lambda *linked: asyncio.run(service.service.snapshot("webull", linked=frozenset(linked)))  # noqa: E731
    for step in range(3):
        assert adapter.calls.count("orders") == step
        read(a)
        clock.now += 3601
        if step < 2:
            assert asyncio.run(service.discover("webull")).found        # none of these reads account A completely
            assert read("f" * 64).state is State.PERMISSION_UNAVAILABLE
            adapter.fail["balances", 0] = error(State.RATE_LIMITED, sent=False)
            read(a)
            del adapter.fail["balances", 0]
            clock.now += 31
    clock.now += 86400
    calls = len(adapter.calls)
    assert "until the login changes" in read(a).message and len(adapter.calls) == calls
    assert read(b).state is State.AUTH_EXPIRED


def test_another_account_does_not_reset_the_count_but_a_wider_read_does(ids):
    adapter = FakeAdapter(ids, "webull", accounts=2)
    a, b = (ids._digest(f"webull:{raw}") for raw in adapter.ids)
    adapter.fail["orders", 0] = error(State.AUTH_EXPIRED)
    service, clock = build(ids, adapter)
    read = lambda *linked: asyncio.run(service.service.snapshot("webull", linked=frozenset(linked)))  # noqa: E731
    read(a)
    clock.now += 901
    assert read(b).state is State.CONNECTED and service._rejected["webull"].count == 1
    adapter.fail.clear()
    assert read(a, b).state is State.CONNECTED and service._rejected == {}


def off(adapter, state=State.NOT_CONFIGURED):
    """Webull switched off, or its credentials removed: found locally, nothing is sent."""
    adapter.stamp, adapter.kept = None, dict(adapter.fail)
    adapter.fail = {"accounts": error(state, sent=False)}


def on(adapter):
    adapter.stamp, adapter.fail = "1", adapter.kept


@pytest.mark.parametrize("times", [1, 3])
@pytest.mark.parametrize("state", [State.NOT_CONFIGURED, State.AUTH_EXPIRED])
def test_a_login_that_is_gone_ends_the_stop_but_not_the_count(ids, times, state):
    """N12. The same bad login, back again, is still stopped."""
    adapter, service, clock = rejected(ids, times)
    clock.now -= 3999
    off(adapter, state)
    snapshot = asyncio.run(service.snapshot("webull"))
    assert snapshot.state is state and "until the login changes" not in snapshot.message
    assert snapshot.accounts[0].balances is None                    # nothing is left of the last partial read
    on(adapter)
    calls = len(adapter.calls)
    assert asyncio.run(service.snapshot("webull")).state is State.AUTH_EXPIRED and len(adapter.calls) == calls
    if times == 1:
        clock.now += 3600
        asyncio.run(service.snapshot("webull"))
        assert service._rejected["webull"].count == 2


# --- rejected logins survive a restart --------------------------------------------------------------------------------

def restarted(ids, adapter, clock, wall):
    """A new process: nothing in memory, another monotonic clock, the same files."""
    service = BrokerService([adapter], Identities(ids.path), clock=clock, now=lambda: wall)
    return Owned(service, [adapter])


def test_a_restart_does_not_retry_a_stopped_login(ids):
    adapter, service, _ = rejected(ids)
    asyncio.run(service.aclose())
    path = ids.path.with_name("broker-rejections.json")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not [raw for raw in adapter.ids if raw in path.read_text()]
    assert {one.name for one in ids.path.parent.glob("broker-*")} == {ids.path.name, path.name}      # no temporary file
    calls = adapter.calls.count("accounts")
    for _ in range(3):
        again = restarted(ids, adapter, Clock(), NOW + timedelta(days=30))
        snapshot = asyncio.run(again.snapshot("webull", fresh=True))
        assert snapshot.state is State.AUTH_EXPIRED and "until the login changes" in snapshot.message
        assert snapshot.as_of == NOW and [row.state for row in snapshot.accounts] == [State.AUTH_EXPIRED]
        assert asyncio.run(again.discover("webull")).found == () and adapter.calls.count("accounts") == calls
    adapter.stamp = "2"
    adapter.fail.clear()
    assert asyncio.run(again.snapshot("webull")).state is State.CONNECTED and not path.exists()


def test_a_restart_keeps_the_count_and_the_rest_of_the_wait(ids):
    adapter, _, _ = rejected(ids, 1)
    clock = Clock()
    again = restarted(ids, adapter, clock, NOW + timedelta(seconds=600))
    asyncio.run(again.snapshot("webull"))
    clock.now = 299
    asyncio.run(again.snapshot("webull"))
    assert adapter.calls.count("accounts") == 1
    clock.now = 301
    asyncio.run(again.snapshot("webull"))
    assert adapter.calls.count("accounts") == 2 and again._rejected["webull"].count == 2
    # a wall clock that was set back cannot make the wait longer than it was
    clock, before = Clock(), restarted(ids, adapter, Clock(), NOW - timedelta(hours=9))
    before.service.clock = clock
    asyncio.run(before.snapshot("webull"))
    clock.now = 3601
    asyncio.run(before.snapshot("webull"))
    assert adapter.calls.count("accounts") == 3


def test_a_login_rejected_at_discovery_is_forgotten_after_a_good_read(ids):
    adapter = FakeAdapter(ids, "webull")
    adapter.fail["accounts"] = error(State.AUTH_EXPIRED)
    service, clock = build(ids, adapter)
    path = ids.path.with_name("broker-rejections.json")
    asyncio.run(service.discover("webull"))
    clock.now = 901
    adapter.fail.clear()
    assert asyncio.run(service.discover("webull")).found and path.exists()
    assert asyncio.run(service.snapshot("webull")).state is State.CONNECTED
    assert service._rejected == {} and not path.exists()


@pytest.mark.parametrize("control", ["reset", "connect"])
def test_the_owner_can_end_a_stop_after_a_restart(ids, control):
    adapter, _, _ = rejected(ids)
    again = restarted(ids, adapter, Clock(), NOW)
    getattr(again, control)("webull")
    adapter.fail.clear()
    assert asyncio.run(again.snapshot("webull")).state is State.CONNECTED
    assert not ids.path.with_name("broker-rejections.json").exists()


def saved(ids, **changes):
    """The rejection file as this version writes it, with some values changed."""
    entry = {"login": sha256(b"1").hexdigest(), "count": 1, "scope": ["a" * 64], "at": NOW.timestamp() - 60,
             "until": NOW.timestamp() + 840} | changes
    path = ids.path.with_name("broker-rejections.json")
    ids._read_key()
    path.write_text(json.dumps({"webull": entry}))
    return path


def held_as_damaged(ids, path):
    """Nothing is asked, whatever the login is now, over restarts and with the file as it was, until the owner connects."""
    adapter = FakeAdapter(ids, "webull")
    before = path.read_bytes() if path.is_file() else None
    for stamp, wall in (("1", NOW), ("2", NOW + timedelta(days=30))):
        adapter.stamp = stamp
        service = restarted(ids, adapter, Clock(), wall)
        for _ in range(2):
            snapshot = asyncio.run(service.snapshot("webull", fresh=True))
            assert snapshot.state is State.AUTH_EXPIRED and [row.state for row in snapshot.accounts] == [snapshot.state]
            assert "damaged" in snapshot.message and "Connect" in snapshot.message
            assert asyncio.run(service.discover("webull")).found == ()
            service.service.clock.now += 10**7
        asyncio.run(service.aclose())
    assert adapter.calls.count("accounts") == 0 and (before is None or path.read_bytes() == before)
    service.connect("webull")
    assert asyncio.run(service.snapshot("webull")).state is State.CONNECTED
    return service


def test_an_undamaged_file_is_understood(ids):
    saved(ids)                                                      # the base of the cases below is itself valid
    adapter = FakeAdapter(ids, "webull")
    snapshot = asyncio.run(restarted(ids, adapter, Clock(), NOW).snapshot("webull"))
    assert snapshot.state is State.AUTH_EXPIRED and "damaged" not in snapshot.message and adapter.calls == []


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b"{}", b"null", b"\x00" * 200, b"\xff\xfe", b'{"webull": 1}',
                                     b'{"webull": {}}', b"[" * 100_000])
def test_a_damaged_rejection_file_holds_the_provider(ids, content):
    """N13. The file exists only while a login is being held off, so one that cannot be understood is not "no hold"."""
    path = saved(ids)
    path.write_bytes(content)
    held_as_damaged(ids, path)
    assert not path.exists()


def test_a_truncated_rejection_file_holds_the_provider(ids):
    path = saved(ids)
    whole = path.read_bytes()
    for size in range(0, len(whole), 40):
        path.write_bytes(whole[:size])
        held_as_damaged(ids, path)


def test_an_unreadable_rejection_file_holds_the_provider(ids, monkeypatch):
    path = saved(ids)
    read = type(path).read_text

    def denied(self, *args, **options):
        if self == path:
            raise PermissionError("denied")
        return read(self, *args, **options)

    monkeypatch.setattr(type(path), "read_text", denied)
    held_as_damaged(ids, path)


def test_an_unexpected_error_with_the_rejection_file_never_lets_a_request_through(ids, monkeypatch):
    saved(ids)
    monkeypatch.setattr("backend.brokers.rejections.json.loads", lambda *_args: 1 / 0)
    adapter = FakeAdapter(ids, "webull")
    service = restarted(ids, adapter, Clock(), NOW)
    for _ in range(2):
        with pytest.raises(ZeroDivisionError):
            asyncio.run(service.snapshot("webull"))
    assert adapter.calls == []


INVALID = [
    {"count": -1}, {"count": 0}, {"count": True}, {"count": 1.0}, {"count": "3"}, {"count": None},
    {"login": ""}, {"login": 1}, {"login": None}, {"login": "abc"}, {"login": "G" * 64},
    {"scope": "a" * 64}, {"scope": {"a" * 64: 1}}, {"scope": [1]}, {"scope": [""]}, {"scope": None}, {"scope": ["abc"]},
    *({name: value} for name in ("at", "until") for value in (
        float("-inf"), float("inf"), float("nan"), "-inf", "1", True, False, 0, -1, 1.0, 10**400, [], 4e9, 1e300)),
    {"at": None}, {"extra": 1}, {"until": rejections.EARLIEST}, {"until": NOW.timestamp() - 61},
    {"count": 3, "until": NOW.timestamp() - 61}]


@pytest.mark.parametrize("change", INVALID, ids=str)
def test_an_invalid_value_in_the_rejection_file_holds_the_provider(ids, change):
    """N15."""
    held_as_damaged(ids, saved(ids, **change))


@pytest.mark.parametrize("missing", ["login", "count", "scope", "at", "until"])
def test_a_missing_value_in_the_rejection_file_holds_the_provider(ids, missing):
    path = saved(ids)
    data = json.loads(path.read_text())
    del data["webull"][missing]
    path.write_text(json.dumps(data))
    held_as_damaged(ids, path)


@pytest.mark.parametrize("name", ["nobody", "schwab", "WEBULL", ""])
@pytest.mark.parametrize("alone", [True, False])
def test_an_unknown_provider_in_the_rejection_file_holds_the_known_one(ids, name, alone):
    path = saved(ids)
    data = json.loads(path.read_text())
    path.write_text(json.dumps({name: data["webull"]} if alone else {**data, name: data["webull"]}))
    held_as_damaged(ids, path)


def test_a_wait_that_is_over_is_not_damage(ids):
    saved(ids, until=NOW.timestamp() - 60)                          # as early as its rejection, the limit
    adapter = FakeAdapter(ids, "webull")
    assert asyncio.run(restarted(ids, adapter, Clock(), NOW).snapshot("webull")).state is State.CONNECTED


def test_a_clock_that_was_set_back_never_makes_us_save_a_damaged_record(ids):
    adapter = FakeAdapter(ids, "webull", accounts=2)
    a, _ = (ids._digest(f"webull:{raw}") for raw in adapter.ids)
    adapter.fail["orders", 0] = error(State.AUTH_EXPIRED)
    service, clock = build(ids, adapter)
    asyncio.run(service.snapshot("webull"))
    adapter.fail.clear()
    clock.now, service.service.now = 901, lambda: NOW - timedelta(hours=2)
    assert asyncio.run(service.service.snapshot("webull", linked=frozenset({a}))).state is State.CONNECTED
    calls = adapter.calls.count("accounts")
    again = restarted(ids, adapter, Clock(), NOW - timedelta(hours=2))
    assert "damaged" not in asyncio.run(again.snapshot("webull")).message       # one account is still to be read
    assert again._rejected["webull"].count == 1 and adapter.calls.count("accounts") == calls


@pytest.mark.parametrize("folder", ["", "missing"])
def test_removing_a_rejection_file_that_is_not_there_does_nothing(tmp_path, monkeypatch, caplog, folder):
    """N19."""
    monkeypatch.setattr(os, "fsync", lambda _fd: pytest.fail("nothing changed, so nothing is synced"))
    home = tmp_path / "home"
    home.mkdir()
    rejections.save(home / folder / rejections.FILE_NAME, {})
    assert caplog.records == [] and list(home.iterdir()) == []


def test_an_unending_stop_does_not_depend_on_the_count(ids):
    saved(ids, until=None)
    adapter, clock = FakeAdapter(ids, "webull"), Clock()
    service = restarted(ids, adapter, clock, NOW)
    asyncio.run(service.snapshot("webull"))
    clock.now = 10**9
    assert "until the login changes" in asyncio.run(service.snapshot("webull")).message and adapter.calls == []


def test_a_damaged_file_does_not_hide_that_webull_is_off_and_holds_again_when_it_is_on(ids):
    path = saved(ids, count=-1)
    adapter = FakeAdapter(ids, "webull")
    off(adapter)
    service = restarted(ids, adapter, Clock(), NOW)
    assert asyncio.run(service.snapshot("webull")).state is State.NOT_CONFIGURED
    on(adapter)
    calls = len(adapter.calls)
    snapshot = asyncio.run(service.snapshot("webull"))
    assert snapshot.state is State.AUTH_EXPIRED and "damaged" in snapshot.message
    off(adapter)
    assert asyncio.run(service.snapshot("webull")).state is State.NOT_CONFIGURED
    assert adapter.calls.count("accounts") == calls + 1 and path.exists()


def test_a_damaged_file_does_not_stop_the_other_provider(ids):
    saved(ids, count=-1)
    schwab_adapter, webull_adapter = FakeAdapter(ids), FakeAdapter(ids, "webull")
    service, _ = build(ids, schwab_adapter, webull_adapter)
    found = asyncio.run(service.snapshots())
    assert [one.state for one in found] == [State.CONNECTED, State.AUTH_EXPIRED] and webull_adapter.calls == []


def test_the_rejection_file_is_written_durably(ids, monkeypatch):
    """N14: the data is on the disk before the name points to it, and the name before the read is answered."""
    steps = []
    fsync, replace = os.fsync, os.replace

    def synced(fd):
        info = os.fstat(fd)
        steps.append("directory" if stat.S_ISDIR(info.st_mode) else ("file", stat.S_IMODE(info.st_mode), info.st_size > 0))
        fsync(fd)

    def replaced(source, target):
        assert os.path.dirname(source) == os.path.dirname(target) == str(ids.path.parent)
        steps.append("replace")
        replace(source, target)

    ids._read_key()
    monkeypatch.setattr(os, "fsync", synced)
    monkeypatch.setattr(os, "replace", replaced)
    adapter, service, _ = rejected(ids, 1)
    assert steps == [("file", 0o600, True), "replace", "directory"]
    service.connect("webull")
    assert steps[3:] == ["directory"]                               # the removal too


def test_a_loose_rejection_file_is_made_private(ids):
    path = saved(ids)
    path.chmod(0o644)
    asyncio.run(restarted(ids, FakeAdapter(ids, "webull"), Clock(), NOW).snapshot("webull"))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("times", [1, 3])
def test_disconnecting_does_not_end_a_stop(ids, times):
    """N16. The disconnect itself lasts only as long as the process."""
    adapter, service, _ = rejected(ids, times)
    path = ids.path.with_name("broker-rejections.json")
    before = path.read_bytes()
    service.forget("webull")
    assert path.read_bytes() == before and "disconnected" in asyncio.run(service.snapshot("webull")).message
    again = restarted(ids, adapter, Clock(), NOW)
    assert asyncio.run(again.snapshot("webull")).state is State.AUTH_EXPIRED
    assert asyncio.run(again.discover("webull")).found == () and adapter.calls.count("accounts") == times
    again.forget("webull")
    again.connect("webull")
    adapter.fail.clear()
    assert asyncio.run(again.snapshot("webull")).state is State.CONNECTED and not path.exists()


def test_a_rejection_that_cannot_be_saved_still_counts_in_memory(ids, monkeypatch):
    def broken(*_args):
        raise OSError("read-only")
    monkeypatch.setattr("backend.brokers.rejections.os.replace", broken)
    adapter, service, clock = rejected(ids)
    clock.now += 86400
    asyncio.run(service.snapshot("webull"))
    assert adapter.calls.count("accounts") == 3
    assert {one.name for one in ids.path.parent.glob("broker-*")} == {ids.path.name}


def test_an_accepted_login_resets_the_count_of_rejected_logins(ids):
    adapter, service, clock = rejected(ids, 2)
    adapter.fail.clear()
    asyncio.run(service.snapshot("webull"))
    adapter.fail["orders"] = error(State.AUTH_EXPIRED)
    clock.now += 31
    asyncio.run(service.snapshot("webull"))
    calls = adapter.calls.count("accounts")
    clock.now += 901
    asyncio.run(service.snapshot("webull"))
    assert adapter.calls.count("accounts") == calls + 1


def test_unknown_providers_are_handled(ids):
    service = build(ids, FakeAdapter(ids))[0].service
    for snapshot in (asyncio.run(service.snapshot("nobody", linked=frozenset({"a" * 64}))),
                     asyncio.run(service.discover("nobody"))):
        assert (snapshot.state, snapshot.accounts, snapshot.found) == (State.NOT_CONFIGURED, (), ())
    assert service.invalidate("nobody", "a" * 64) is False
    for control in (service.connect, service.forget, service.reset):
        with pytest.raises(ValueError, match="Unknown brokerage"):
            control("nobody")
    assert "nobody" not in service._disconnected


def test_the_first_rejected_login_already_opens_the_breaker(ids):
    adapter = FakeAdapter(ids, "webull")
    adapter.fail["balances", 0] = error(State.AUTH_EXPIRED)     # the list still works, the account does not
    service, clock = build(ids, adapter)
    asyncio.run(service.snapshot("webull"))
    clock.now = 899
    asyncio.run(service.snapshot("webull"))
    assert adapter.calls == ["accounts", "balances"]


@pytest.mark.parametrize("state", [State.AUTH_EXPIRED, State.RATE_LIMITED])
def test_a_fresh_caller_that_joined_a_failing_refresh_does_not_ask_again(ids, state):
    adapter = FakeAdapter(ids, "webull", delay=0.01)
    adapter.fail["accounts"] = error(state)
    service, _ = build(ids, adapter)

    async def run():
        running = asyncio.create_task(service.snapshot("webull"))
        await asyncio.sleep(0.005)
        results = await asyncio.gather(*(service.snapshot("webull", fresh=True) for _ in range(3)))
        first = await running
        assert all(result is first for result in results)

    asyncio.run(run())
    assert adapter.calls == ["accounts"]


def test_invalidate_does_not_end_a_back_off(ids):
    adapter = FakeAdapter(ids, "webull", delay=0.01)
    service, clock = build(ids, adapter)

    async def run():
        fingerprint = (await service.snapshot("webull")).accounts[0].account.fingerprint
        adapter.fail["positions"] = error(State.RATE_LIMITED)
        clock.now = 31
        running = asyncio.create_task(service.snapshot("webull"))
        await asyncio.sleep(0.005)
        assert service.invalidate("webull", fingerprint)            # while the refresh that will be refused runs
        refused, calls = await running, len(adapter.calls)
        assert service.invalidate("webull", fingerprint)
        for fresh in (False, True):
            assert await service.snapshot("webull", fresh=fresh) is refused
        # another set of accounts and a discovery are held back as well, without borrowing the first one's rows
        other = await service.service.snapshot("webull", linked=frozenset({"a" * 64}))
        found = await service.discover("webull")
        assert (other.state, other.as_of, other.message) == (State.RATE_LIMITED, refused.as_of, refused.message)
        (row,) = other.accounts
        assert (row.account.fingerprint, row.state, row.balances) == ("a" * 64, State.RATE_LIMITED, None)
        assert (found.state, found.found) == (State.RATE_LIMITED, ()) and len(adapter.calls) == calls
        adapter.fail.clear()
        clock.now = 62
        assert (await service.snapshot("webull")).state is State.CONNECTED

    asyncio.run(run())


def test_nothing_is_kept_of_a_finished_refresh_that_was_outdated(ids):
    adapter = FakeAdapter(ids, delay=0.01)
    service, _ = build(ids, adapter)

    async def run():
        fingerprint = (await service.snapshot("schwab")).accounts[0].account.fingerprint
        service.invalidate("schwab", fingerprint)
        running = asyncio.create_task(service.snapshot("schwab"))
        await asyncio.sleep(0.005)
        service.invalidate("schwab", fingerprint)
        await running

    asyncio.run(run())
    assert service._flights == {} and service._cache == {}


@pytest.mark.parametrize("change", [
    dict(equity=None, buying_power=D(50000), settled_cash=D(10000)), dict(equity=None), dict(cash=None, equity=None),
    dict(settled_cash=D(1)), dict(unsettled_cash=D(1)), dict(buying_power=D(1)), dict(option_buying_power=D(1)),
    dict(day_trading_buying_power=D(1)), dict(cash=D(5)), dict(cash=None)])
def test_an_account_is_empty_only_when_the_broker_says_so(change):
    known = dict(equity=D(0), cash=D(0), buying_power=D(0), settled_cash=D(0))
    assert service_module._empty(Balances(NOW, **known), Page(()))
    assert not service_module._empty(Balances(NOW, **known), None)
    assert not service_module._empty(Balances(NOW, **{**known, **change}), Page(()))


def test_fresh_reads_do_not_hammer_a_refusing_broker(ids):
    adapter = FakeAdapter(ids)
    adapter.fail["accounts"] = error(State.RATE_LIMITED)
    service, clock = build(ids, adapter)

    async def run():
        for _ in range(5):
            assert (await service.snapshot("schwab", fresh=True)).state is State.RATE_LIMITED
        clock.now = 31
        await service.snapshot("schwab", fresh=True)

    asyncio.run(run())
    assert len(adapter.calls) == 2


def test_invalidate_makes_the_next_read_ask_again(ids):
    adapter = FakeAdapter(ids, delay=0.01)
    service, _ = build(ids, adapter)

    async def run():
        first = await service.snapshot("schwab")
        fingerprint = first.accounts[0].account.fingerprint
        assert service.invalidate("schwab", "0" * 64) is False and await service.snapshot("schwab") is first
        assert service.invalidate("webull", fingerprint) is False
        assert service.invalidate("schwab", fingerprint) is True
        running = asyncio.create_task(service.snapshot("schwab"))
        await asyncio.sleep(0.005)
        service.invalidate("schwab", fingerprint)           # e.g. an order was sent while this refresh ran
        later = await service.snapshot("schwab")
        assert (await running).state is State.CONNECTED and later is not await running
        assert await service.snapshot("schwab") is later

    asyncio.run(run())
    assert adapter.calls.count("accounts") == 3


def test_a_damaged_key_is_reported(ids):
    ids.path.write_text("{")
    service, _ = build(ids, FakeAdapter(ids))
    snapshot = asyncio.run(service.snapshot("schwab"))
    assert snapshot.state is State.PROVIDER_ERROR and "key is damaged" in snapshot.message


def test_default_service_ttl_is_configurable_and_clamped(monkeypatch):
    for value, expected in (("", 30), ("60", 60), ("0", 5), ("x", 30), ("99999", 600)):
        monkeypatch.setenv("BULLWARD_LIVE_BROKER_TTL", value)
        service_module.set_service(None)
        assert service_module.get_service().ttl == expected
    assert set(service_module.get_service().adapters) == {"schwab", "webull"}


# --- both real adapters, end to end -------------------------------------------------------------------------------

NUMBER, HASH, ORDER_ID = "87654321", "A1B2C3D4E5F60718293A4B5C6D7E8F90", 1000200030004
WB_ID, WB_NUMBER, WB_ORDER, WB_CLIENT = "LOJTESTACCOUNT0000000ISA", "10010048", "0352UTESTORDER000000", "CLIENTORDERTEST01"
TOKEN = "0123456789abcdef0123456789abcdef"
RAW = [NUMBER, HASH, str(ORDER_ID), WB_ID, WB_NUMBER, WB_ORDER, WB_CLIENT, TOKEN, "ACCESS-VALUE-1", "REFRESH-VALUE-1",
       "live-app-key-1", "live-app-secret-1"]


@pytest.fixture
def real(mock_transport, tmp_path, monkeypatch, ids):
    for name, value in {"SCHWAB_CLIENT_ID": "client-id-value", "SCHWAB_CLIENT_SECRET": "client-secret-value",
                        "WEBULL_LIVE_APP_KEY": "live-app-key-1", "WEBULL_LIVE_APP_SECRET": "live-app-secret-1",
                        "WEBULL_LIVE_READ_ENABLED": "1"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(webull_live, "_limiters", {"live-app-key-1": schwab.RateLimiter(1000, 1)})
    now = datetime.now(UTC).timestamp()
    token = settings.ENV_FILE.parent / webull_live.DEFAULT_TOKEN_PATH
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text(json.dumps({"token": TOKEN, "expires_at": int((now + 9999) * 1000)}))
    mock = mock_transport({
        "/trader/v1/accounts/accountNumbers": [{"accountNumber": NUMBER, "hashValue": HASH}],
        f"/trader/v1/accounts/{HASH}": {"securitiesAccount": {
            "type": "CASH", "accountNumber": NUMBER, "currentBalances": {"totalCash": 0.0, "liquidationValue": 0.0},
            "positions": []}},
        f"/trader/v1/accounts/{HASH}/orders": [{"orderId": ORDER_ID, "accountNumber": int(NUMBER), "status": "CANCELED",
                                                "quantity": 1.0}],
        webull_live.ACCOUNTS: [{"account_id": WB_ID, "account_number": WB_NUMBER, "account_type": "MARGIN"}],
        webull_live.BALANCES: {"total_net_liquidation_value": "1000.50", "total_cash_balance": "0.50"},
        webull_live.POSITIONS: [{"symbol": "AAPL", "instrument_type": "EQUITY", "quantity": "5", "last_price": "200",
                                 "cost_price": "190"}],
        webull_live.OPEN_ORDERS: {"data": [{"client_order_id": WB_CLIENT, "orders": [
            {"order_id": WB_ORDER, "client_order_id": WB_CLIENT, "symbol": "AAPL", "status": "SUBMITTED",
             "total_quantity": "5"}]}]},
        webull_live.ORDER_HISTORY: {"data": []}})
    client = schwab.SchwabClient(transport=mock.async_transport, path=tmp_path / "schwab-token.json")
    client._save({"access_token": "ACCESS-VALUE-1", "refresh_token": "REFRESH-VALUE-1", "access_expires_at": now + 1700,
                  "refresh_issued_at": now, "refresh_expires_at": now + 86400 * 6})
    service = BrokerService([SchwabAccounts(ids, client), WebullLiveReader(ids, transport=mock.async_transport)], ids)
    service_module.set_service(service)
    return mock, service


@pytest.fixture
def scope(ids):
    """What the registry says the signed-in owner has linked."""
    return {"schwab": frozenset({ids._digest(f"schwab:{NUMBER}")}), "webull": frozenset({ids._digest(f"webull:{WB_ID}")})}


@pytest.fixture
def web(scope):
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_live_scope] = lambda: scope
    with TestClient(app) as client:     # one event loop for the whole test, as in the app
        yield client


def assert_private(text):
    assert not [raw for raw in RAW if raw.lower() in text.lower()]


def test_routes_and_logs_never_show_a_raw_identifier(real, web, caplog):
    mock, service = real
    with caplog.at_level(logging.DEBUG):
        status = web.get("/api/live/brokers/status")
        accounts = web.get("/api/live/brokers/accounts").json()
        bodies = [status.text, json.dumps(accounts)]
        found = {}
        for provider in accounts["providers"]:
            fingerprint = provider["accounts"][0]["fingerprint"]
            for name in ("balances", "positions", "orders"):
                reply = web.get(f"/api/live/brokers/accounts/{fingerprint}/{name}")
                assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
                bodies.append(reply.text)
                found[provider["provider"], name] = reply.json()
    assert any("api.schwabapi.com/trader/v1/accounts/[redacted]/orders" in record.getMessage() for record in caplog.records)
    assert any("api.webull.com" in record.getMessage() for record in caplog.records)
    assert_private(caplog.text)
    assert_private(" ".join(bodies))
    assert_private(repr(service._cache))
    states = {row["provider"]: (row["state"], row["accounts"]) for row in status.json()["providers"]}
    assert states == {"schwab": ("connected_empty", 1), "webull": ("connected", 1)}
    assert found["webull", "balances"]["balances"]["equity"] == "1000.50"
    assert found["webull", "balances"]["balances"]["settled_cash"] is None
    assert found["webull", "positions"]["positions"][0]["market_value"] == "1000" and found["webull", "positions"]["complete"]
    order = found["schwab", "orders"]["orders"][0]
    assert order["outcome"] == "uncertain" and "broker_order_id" not in order and len(order["ref"]) == 64
    assert accounts["providers"][0]["accounts"][0]["mask"] == "••4321"
    assert accounts["providers"][0]["accounts"][0]["capabilities"]["trading"] is False
    assert all(request.method == "GET" for request in mock.requests)


def test_failures_stay_private_and_visible(real, web, caplog):
    mock, service = real
    fingerprint = web.get("/api/live/brokers/accounts").json()["providers"][1]["accounts"][0]["fingerprint"]
    mock.routes[webull_live.POSITIONS] = (403, {"message": f"denied {WB_ID}"})
    mock.routes["/trader/v1/accounts/accountNumbers"] = (401, {"message": f"expired {NUMBER}"})
    mock.routes["/v1/oauth/token"] = (400, {"error": "invalid_grant"})
    service.reset("webull")
    service.reset("schwab")
    with caplog.at_level(logging.DEBUG):
        reply = web.get(f"/api/live/brokers/accounts/{fingerprint}/positions")
        status = web.get("/api/live/brokers/status")
    assert reply.json()["state"] == "permission_unavailable" and reply.json()["positions"] is None
    assert reply.json()["complete"] is False and reply.json()["mask"] == "••0048"
    assert [row["state"] for row in status.json()["providers"]] == ["auth_expired", "permission_unavailable"]
    assert_private(caplog.text + reply.text + status.text)
    # a known account stays addressable while its provider is down
    mock.routes[webull_live.ACCOUNTS] = (500, {})
    service.reset("webull")
    down = web.get(f"/api/live/brokers/accounts/{fingerprint}/balances").json()
    assert (down["state"], down["balances"], down["mask"]) == ("provider_error", None, "••0048")
    # after a restart nothing is known of a linked account but its fingerprint
    service.reset("webull")
    service.identities.forget("webull")
    down = web.get(f"/api/live/brokers/accounts/{fingerprint}/balances")
    assert (down.status_code, down.json()["state"], down.json()["mask"]) == (200, "provider_error", "••••")


def test_a_fingerprint_works_after_a_restart_and_no_identifier_is_on_disk(real, web, ids, tmp_path):
    _, service = real
    fingerprint = web.get("/api/live/brokers/accounts").json()["providers"][0]["accounts"][0]["fingerprint"]
    for provider in ("schwab", "webull"):
        service.reset(provider)             # as after a restart: only the key file is left
        ids.forget(provider)
    assert web.get(f"/api/live/brokers/accounts/{fingerprint}/balances").json()["balances"]["cash"] == "0.0"
    stored = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert ids.path in stored
    for path in stored:
        content = path.read_bytes().decode("latin-1")
        assert not [raw for raw in (NUMBER, HASH, str(ORDER_ID), WB_ID, WB_NUMBER, WB_ORDER, WB_CLIENT) if raw in content]


ROUTES = ["status", "accounts", *(f"accounts/{'0' * 64}/{name}" for name in ("balances", "positions", "orders"))]


@pytest.mark.parametrize("path", ROUTES)
def test_routes_refuse_everything_until_the_owner_scope_is_provided(real, path):
    app = FastAPI()
    app.include_router(routes.router)
    with TestClient(app) as client:
        assert client.get(f"/api/live/brokers/{path}").status_code == 403
    assert real[0].requests == []


def test_an_owner_sees_only_their_own_accounts(real, web, scope):
    mock, service = real
    schwab_print, webull_print = next(iter(scope["schwab"])), next(iter(scope["webull"]))
    asyncio.run(service.discover("schwab"))         # the process knows both accounts
    asyncio.run(service.discover("webull"))
    del scope["schwab"]
    before = len(mock.requests)
    assert [row["provider"] for row in web.get("/api/live/brokers/status").json()["providers"]] == ["webull"]
    listed = web.get("/api/live/brokers/accounts")
    assert schwab_print not in listed.text and webull_print in listed.text
    for name in ("balances", "positions", "orders"):
        assert web.get(f"/api/live/brokers/accounts/{schwab_print}/{name}").status_code == 404
    assert not [r for r in mock.requests[before:] if "schwab" in r.url.host]
    scope.clear()
    before = len(mock.requests)
    assert web.get("/api/live/brokers/accounts").json() == {"providers": []}
    assert web.get(f"/api/live/brokers/accounts/{webull_print}/orders").status_code == 404
    assert len(mock.requests) == before


def test_a_disconnected_provider_is_not_brought_back_by_a_route(real, web, scope):
    mock, service = real
    fingerprint = next(iter(scope["schwab"]))
    assert web.get(f"/api/live/brokers/accounts/{fingerprint}/balances").json()["state"] == "connected_empty"
    service.forget("schwab")
    before = len(mock.requests)
    body = web.get(f"/api/live/brokers/accounts/{fingerprint}/balances").json()
    assert (body["state"], body["balances"], body["mask"]) == ("not_configured", None, "••••")
    assert not [r for r in mock.requests[before:] if "schwab" in r.url.host]
    service.connect("schwab")
    assert web.get(f"/api/live/brokers/accounts/{fingerprint}/balances").json()["state"] == "connected_empty"


def test_an_unknown_account_is_404_without_a_request_even_when_a_provider_is_down(real, web):
    mock, _ = real
    mock.routes[webull_live.ACCOUNTS] = (500, {})
    for name in ("balances", "positions", "orders"):
        assert web.get(f"/api/live/brokers/accounts/{'0' * 64}/{name}").status_code == 404
    assert mock.requests == []


def test_each_section_route_reports_its_own_state(real, web, scope):
    mock, _ = real
    mock.routes[webull_live.BALANCES] = (403, {})
    mock.routes[webull_live.ORDER_HISTORY] = (429, {})
    replies = {name: web.get(f"/api/live/brokers/accounts/{next(iter(scope['webull']))}/{name}").json()
               for name in ("balances", "positions", "orders")}
    assert {name: reply["state"] for name, reply in replies.items()} == {
        "balances": "permission_unavailable", "positions": "connected", "orders": "rate_limited"}
    assert replies["positions"]["message"] == "Connected." and len(replies["positions"]["positions"]) == 1
    assert replies["balances"]["balances"] is None and replies["orders"]["orders"] is None
    assert len({reply["as_of"] for reply in replies.values()}) == 3
    provider = web.get("/api/live/brokers/status").json()["providers"][1]
    assert (provider["provider"], provider["state"]) == ("webull", "rate_limited")
    row = web.get("/api/live/brokers/accounts").json()["providers"][1]["accounts"][0]
    assert {name: part["state"] for name, part in row["sections"].items()} == {
        name: reply["state"] for name, reply in replies.items()}
    assert set(row["problems"]) == {"balances", "orders"} and row["state"] == "rate_limited"
    assert row["sections"]["positions"]["as_of"] == replies["positions"]["as_of"]


def test_routes_never_call_missing_data_connected_or_empty(real, web, scope):
    mock, service = real
    schwab_print, webull_print = next(iter(scope["schwab"])), next(iter(scope["webull"]))
    body = mock.routes[f"/trader/v1/accounts/{HASH}"]
    del body["securitiesAccount"]["positions"]
    mock.routes[webull_live.BALANCES] = httpx.Response(200, json={})
    positions = web.get(f"/api/live/brokers/accounts/{schwab_print}/positions").json()
    assert (positions["state"], positions["positions"], positions["complete"]) == ("provider_error", None, False)
    balances = web.get(f"/api/live/brokers/accounts/{webull_print}/balances").json()
    assert (balances["state"], balances["balances"]) == ("provider_error", None)
    states = {row["provider"]: row["state"] for row in web.get("/api/live/brokers/status").json()["providers"]}
    assert states == {"schwab": "provider_error", "webull": "provider_error"}
    # the login shares nothing any more: the linked accounts are still there
    mock.routes["/trader/v1/accounts/accountNumbers"] = httpx.Response(200, json=[])
    service.reset("schwab")
    row, = web.get("/api/live/brokers/accounts").json()["providers"][0]["accounts"]
    assert (row["fingerprint"], row["state"]) == (schwab_print, "permission_unavailable")
    assert set(row["sections"]) == {"balances", "positions", "orders"}


def test_switching_webull_off_is_reported_at_once_and_sends_nothing(real, web, scope, monkeypatch):
    mock, service = real
    mock.routes[webull_live.ORDER_HISTORY] = (401, {})
    fingerprint = next(iter(scope["webull"]))
    url = f"/api/live/brokers/accounts/{fingerprint}/balances"
    assert web.get("/api/live/brokers/status").json()["providers"][1]["state"] == "auth_expired"
    sent = len(mock.requests)
    monkeypatch.setenv("WEBULL_LIVE_READ_ENABLED", "0")
    assert (web.get(url).json()["state"], web.get(url).json()["balances"]) == ("not_configured", None)
    monkeypatch.setenv("WEBULL_LIVE_READ_ENABLED", "1")
    assert web.get("/api/live/brokers/status").json()["providers"][1]["state"] == "auth_expired"
    monkeypatch.setenv("WEBULL_LIVE_APP_SECRET", "")
    assert web.get(url).json()["state"] == "not_configured"
    assert len([r for r in mock.requests[sent:] if "webull" in r.url.host]) == 0


def test_an_account_read_asks_only_its_own_provider(real, web, scope):
    mock, _ = real
    mock.routes[webull_live.ACCOUNTS] = (500, {})
    reply = web.get(f"/api/live/brokers/accounts/{next(iter(scope['schwab']))}/balances")
    assert reply.json()["state"] == "connected_empty" and {r.url.host for r in mock.requests} == {"api.schwabapi.com"}


def test_unknown_accounts_and_writes_are_refused(real, web):
    assert web.get(f"/api/live/brokers/accounts/{'0' * 64}/orders").status_code == 404
    assert web.get(f"/api/live/brokers/accounts/{NUMBER}/orders").status_code == 422
    assert {method for route in routes.router.routes for method in route.methods} == {"GET"}


def test_messages_survive_their_own_redaction(real):
    """The redactor must not eat ordinary words from the fixed messages."""
    from backend.brokers import schwab_accounts
    for status in (401, 403, 429, 500):
        assert "[redacted]" not in str(schwab_accounts._broker_error(status))
        assert "[redacted]" not in str(webull_live._broker_error(webull_live.httpx.Response(status)))
