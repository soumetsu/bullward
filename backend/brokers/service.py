"""In-memory snapshots of the linked brokerage accounts. Nothing here is written to SQLite; only the count of rejected
logins is kept over a restart (``rejections``).

A broker login can reach accounts its owner never linked, so every read names the linked accounts it is for (``linked``,
fingerprints from the caller's own registry) and nothing else is read or returned. Only ``discover`` lists the others.

One refresh per provider runs at a time and is shared by every caller with the same accounts; its result is kept for
``ttl`` seconds. A provider that refuses the login, limits the requests or cannot list its accounts is left alone for a
while, whoever asks. A failure of one account or section concerns only the snapshots with that account. Providers are
independent: one that fails never hides the other. Use it from the app's event loop only.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import logging
import math
import time

from . import rejections
from ..settings import setting
from .base import (Balances, BrokerAccount, BrokerAdapter, BrokerError, Capabilities, ConnectionState as State, Page)
from .redaction import redact
from .schwab_accounts import SchwabAccounts
from .identity import Identities, IdentityError, mask
from .webull_live import WebullLiveReader

log = logging.getLogger("bullward.brokers")

DEFAULT_TTL = 30.0
MAX_BACKOFF = 300.0     # a provider that keeps refusing is asked less and less often, up to this many seconds apart
# After a rejected login (HTTP 401), by the number of rejections in a row: the third one stops all reads until the
# credentials change or ``reset``. Webull locks an app key for 24 hours after 100 failed logins in a day, and other
# production code may use the same key.
AUTH_BACKOFF = {"webull": (900.0, 3600.0, math.inf)}
STOPPED = "Reading has stopped until the login changes."
SECTIONS = ("balances", "positions", "orders")
CONNECTED = (State.CONNECTED, State.CONNECTED_EMPTY)
WORST = (State.AUTH_EXPIRED, State.RATE_LIMITED, State.NOT_CONFIGURED, State.PERMISSION_UNAVAILABLE, State.PROVIDER_ERROR)


@dataclass(frozen=True)
class Section:
    """How reading one section of one account went. ``as_of``: when its data was read, or when the read failed."""
    state: State
    message: str
    as_of: datetime


@dataclass(frozen=True)
class AccountSnapshot:
    account: BrokerAccount
    state: State                        # the worst of its sections
    capabilities: Capabilities
    sections: dict[str, Section]        # balances, positions and orders, always all three
    balances: Balances | None = None
    positions: Page | None = None       # None: not read, or the broker did not state them (a problem of the section)
    orders: Page | None = None

    @property
    def problems(self) -> dict[str, Section]:
        """The sections that could not be read."""
        return {name: section for name, section in self.sections.items() if section.state not in CONNECTED}


@dataclass(frozen=True)
class ProviderSnapshot:
    provider: str
    state: State                                # the worst section of any account
    message: str
    as_of: datetime
    accounts: tuple[AccountSnapshot, ...] = ()
    found: tuple[BrokerAccount, ...] = ()       # only from ``discover``: every account of the login, linked or not


@dataclass
class _Flight:
    """One running refresh. ``scope`` is the linked accounts it reads, or None for a discovery."""
    number: int
    scope: frozenset[str] | None
    task: asyncio.Task | None = None
    outdated: bool = False      # it began before an ``invalidate``


@dataclass(frozen=True)
class _Rejected:
    """Logins the broker rejected in a row, all with the same credentials."""
    stamp: str | None
    count: int
    scope: frozenset[str]       # the accounts that must be read completely before the count starts again
    until: float
    refusal: ProviderSnapshot   # without accounts
    damaged: bool = False       # the saved record is lost, so any login may be the rejected one: only the owner ends it

    def concerns(self, stamp: str | None) -> bool:
        return self.damaged or stamp == self.stamp


@dataclass(frozen=True)
class _Kept:
    number: int                 # of the refresh
    until: float
    snapshot: ProviderSnapshot


def _empty(balances: Balances, positions: Page | None) -> bool:
    """No money and no positions. The broker must state all of it: zero equity, zero cash and a complete, empty list of
    positions. An unstated value is not zero."""
    amounts = (balances.equity, balances.cash, balances.settled_cash, balances.unsettled_cash, balances.buying_power,
               balances.option_buying_power, balances.day_trading_buying_power)
    return (balances.equity == 0 and balances.cash == 0 and not any(amounts)
            and positions is not None and not positions.rows and positions.complete)


def _worst(problems: list[Section]) -> Section:
    return min(problems, key=lambda problem: WORST.index(problem.state))


class BrokerService:
    def __init__(self, adapters: list[BrokerAdapter], identities: Identities, *, ttl: float = DEFAULT_TTL,
                 clock=time.monotonic, now=lambda: datetime.now(UTC)):
        self.adapters = {adapter.provider: adapter for adapter in adapters}
        self.identities, self.ttl, self.clock, self.now = identities, ttl, clock, now
        self._cache: dict[str, dict[frozenset[str] | None, _Kept]] = {}     # provider -> scope -> last result
        self._flights: dict[str, _Flight] = {}
        self._held: dict[str, tuple[float, ProviderSnapshot]] = {}      # provider -> (left alone until, its refusal)
        self._refusals: dict[str, int] = {}
        self._rejected: dict[str, _Rejected] = {}
        self._restored = False
        self._disconnected: set[str] = set()
        self._count = 0

    # ----- reads

    async def snapshot(self, provider: str, *, linked: frozenset[str] | None, fresh: bool = False) -> ProviderSnapshot:
        """The accounts of this provider in ``linked``: fingerprints of this provider that the caller's profile owns.
        Without any, nothing is asked and nothing returned; None is no exception, only ``discover`` lists others.

        ``fresh`` returns data read entirely after this call instead of a cached or half-finished snapshot, except while
        a refusing broker is being left alone: then the last answer comes back, with its own state and time."""
        if not linked:
            return ProviderSnapshot(provider, State.NOT_CONFIGURED, "No account of this brokerage is linked.", self.now())
        return await self._load(provider, frozenset(linked), fresh)

    async def snapshots(self, linked: Mapping[str, frozenset[str]], *, fresh: bool = False) -> tuple[ProviderSnapshot, ...]:
        """One snapshot for each provider that has linked accounts (provider -> fingerprints)."""
        return tuple(await asyncio.gather(*(self.snapshot(provider, linked=linked[provider], fresh=fresh)
                                            for provider in self.adapters if linked.get(provider))))

    async def discover(self, provider: str) -> ProviderSnapshot:
        """Every account of the login in ``found``, linked or not, as fingerprints and masks without any account data.
        Only for the owner's own "choose the accounts to add" step. A disconnected provider needs ``connect`` first."""
        return await self._load(provider, None, True)

    async def _load(self, provider: str, scope: frozenset[str] | None, fresh: bool) -> ProviderSnapshot:
        begun = self._count
        if provider not in self.adapters:
            return ProviderSnapshot(provider, State.NOT_CONFIGURED, "Unknown brokerage.", self.now())
        while True:
            if provider in self._disconnected:
                return ProviderSnapshot(provider, State.NOT_CONFIGURED, "This brokerage is disconnected.", self.now())
            self._check_login(provider)
            kept = self._cache.get(provider, {}).get(scope)
            held = self._held.get(provider)
            if held and self.clock() < held[0]:
                return kept.snapshot if kept else self._unread(held[1], scope)
            if kept and self.clock() < kept.until and (not fresh or kept.number > begun):
                return kept.snapshot
            flight = self._flights.get(provider)
            if flight is None or flight.task.done():
                self._count += 1
                flight = self._flights[provider] = _Flight(self._count, scope)
                flight.task = asyncio.create_task(self._refresh(provider, flight))
            elif flight.scope != scope or flight.outdated or (fresh and flight.number <= begun):
                await self._join(provider, flight)      # not the data asked for, but only one refresh runs at a time
                continue
            return await self._join(provider, flight)

    def _check_login(self, provider: str) -> None:
        """Compare the credentials with the rejected ones. Others end the back-off by themselves. None (switched off or
        removed) end it too, because then nothing is sent and the adapter says why; the count stays, and the same
        credentials, back again or after a restart, still have to wait. After a damaged record, other credentials do not
        end it."""
        self._restore()
        rejected, held = self._rejected.get(provider), self._held.get(provider)
        if rejected is None or provider in self._flights:
            return
        stamp, stopped = self.adapters[provider].login_stamp(), held is not None and held[1].state is State.AUTH_EXPIRED
        if stamp is None and stopped:
            self._cache.pop(provider, None)
            del self._held[provider]
        elif stamp is None:
            return
        elif not rejected.concerns(stamp):
            if stopped:
                self.reset(provider)
        elif held is None and self.clock() < rejected.until:
            self._cache.pop(provider, None)
            self._held[provider] = rejected.until, rejected.refusal

    async def _join(self, provider: str, flight: _Flight) -> ProviderSnapshot:
        try:
            return await asyncio.shield(flight.task)
        except asyncio.CancelledError:
            if not flight.task.cancelled() or asyncio.current_task().cancelling():
                raise
            return ProviderSnapshot(provider, State.PROVIDER_ERROR, "The connection was reset.", self.now())

    # ----- control

    def refresh_order_windows(self, provider: str, fingerprints=None) -> None:
        """Expire the historical windows before an explicit account refresh or order control."""
        if refresh := getattr(self.adapters.get(provider), "refresh_order_windows", None):
            refresh(fingerprints)

    def invalidate(self, provider: str, fingerprint: str) -> bool:
        """This account changed: the next read asks the broker again, unless the broker is being left alone after a
        refusal. A refresh that is already running still answers its own callers but is not cached. False when the
        provider has no such account in memory."""
        if self.identities.resolve(provider, fingerprint) is None:
            return False
        held = self._held.get(provider)
        if held is None or self.clock() >= held[0]:
            self._cache.pop(provider, None)
        if flight := self._flights.get(provider):
            flight.outdated = True
        self.adapters[provider].drop_cached()
        return True

    def reset(self, provider: str) -> None:
        """Drop what is cached, stop a running refresh and end a back-off, for example after a new login or a newly
        approved token. Rejected logins are forgotten, also a damaged record of them, so this is only for a step the
        owner takes. A disconnected provider stays disconnected. An unknown provider is a ValueError."""
        self._drop(provider)
        self._restore()
        if self._rejected.pop(provider, None):
            self._save()

    def _drop(self, provider: str) -> None:
        if provider not in self.adapters:
            raise ValueError("Unknown brokerage.")
        if flight := self._flights.pop(provider, None):
            flight.task.cancel()
        for kept in (self._cache, self._held, self._refusals):
            kept.pop(provider, None)
        self.adapters[provider].drop_cached()
        self.refresh_order_windows(provider)

    def forget(self, provider: str) -> bool:
        """Disconnect: stop the refresh first, so it cannot bring the identifiers back, then clear them from memory.
        Broker logins stay. Nothing asks this provider again until ``connect``. This lasts as long as the process; after
        a restart the caller's registry, without linked accounts for the provider, has the same effect. Rejected logins
        stay counted: disconnecting does not make a bad login good.

        This is for the whole workstation, whose owner disconnects the login: every profile loses the provider. To
        unlink accounts of one profile only, leave them out of ``linked``."""
        self._drop(provider)
        self._disconnected.add(provider)
        return self.identities.forget(provider)

    def connect(self, provider: str) -> None:
        """The owner connects this provider (again): reads and ``discover`` work, and a back-off ends."""
        self.reset(provider)
        self._disconnected.discard(provider)

    async def aclose(self) -> None:
        """The process ends. This is no new login, so rejected logins stay counted."""
        for provider in self.adapters:
            self._drop(provider)
        for adapter in self.adapters.values():
            await adapter.aclose()

    # ----- rejected logins

    def _restore(self) -> None:
        """Once: the rejections of an earlier process. Its monotonic clock is gone, so the rest of a wait comes from the
        wall clock, and is never longer than the wait itself. A damaged file stops the providers it may be about, and
        stays as it is, until the owner connects them."""
        if self._restored:
            return
        try:
            records = rejections.load(self._rejections_path, AUTH_BACKOFF, self.now().timestamp())
        except rejections.Damaged as error:
            self._restored = True
            log.error("The saved record of rejected broker logins is damaged: %s.", error)
            for provider in AUTH_BACKOFF.keys() & self.adapters.keys():
                name = provider.capitalize()
                refusal = ProviderSnapshot(
                    provider, State.AUTH_EXPIRED, f"The saved record of rejected {name} logins is damaged, so reading has "
                    f"stopped. Check the {name} login, then choose Connect.", self.now())
                self._rejected[provider] = _Rejected(None, len(AUTH_BACKOFF[provider]), frozenset(), math.inf, refusal,
                                                     damaged=True)
            return
        self._restored = True       # not before: an error nobody expected must not look like "nothing was saved"
        for provider, saved in records.items():
            if provider not in self.adapters:
                continue
            waits = AUTH_BACKOFF[provider]
            wait = math.inf if saved.until == math.inf else waits[min(saved.count, len(waits)) - 1]
            message = f"{provider.capitalize()} rejected the login before the last restart."
            if wait != math.inf:
                wait = max(0.0, min(wait, saved.until - self.now().timestamp()))
            else:
                message = f"{message} {STOPPED}"
            self._rejected[provider] = _Rejected(
                saved.login, saved.count, saved.scope, self.clock() + wait,
                ProviderSnapshot(provider, State.AUTH_EXPIRED, message, datetime.fromtimestamp(saved.at, UTC)))

    def _save(self) -> None:
        if any(one.damaged for one in self._rejected.values()):
            return      # the file on disk must keep saying so after a restart
        ahead, records = self.now().timestamp() - self.clock(), {}
        for provider, one in self._rejected.items():
            if one.stamp is not None:
                at = one.refusal.as_of.timestamp()      # a wall clock set back since then would put the end before it
                records[provider] = rejections.Record(one.stamp, one.count, one.scope, at, max(at, one.until + ahead))
        rejections.save(self._rejections_path, records)

    @property
    def _rejections_path(self):
        return self.identities.path.with_name(rejections.FILE_NAME)

    def _accepted(self, provider: str, stamp: str | None, snapshot: ProviderSnapshot) -> None:
        """Start the count again once every account that was rejected has been read completely. A list of accounts, or
        another account, may work while the login is still refused for these."""
        rejected = self._rejected.get(provider)
        read = {row.account.fingerprint for row in snapshot.accounts if not row.problems}
        if rejected is None or rejected.damaged or not read:
            return
        left = rejected.scope - read if rejected.concerns(stamp) else None
        if not left:
            del self._rejected[provider]
        elif left != rejected.scope:
            self._rejected[provider] = replace(rejected, scope=left)
        else:
            return
        self._save()

    # ----- refresh

    async def _refresh(self, provider: str, flight: _Flight) -> ProviderSnapshot:
        try:
            waits = AUTH_BACKOFF.get(provider)
            stamp = self.adapters[provider].login_stamp() if waits else None    # before anything is sent with it
            snapshot, refusal = await self._read(provider, flight.scope)
            now = self.clock()
            if refusal:         # it concerns the whole provider, so no other scope may show older data as current
                self._refusals[provider] = count = self._refusals.get(provider, 0) + 1
                wait = min(MAX_BACKOFF, self.ttl * 2 ** min(count - 1, 10))
                if waits and refusal.state is State.AUTH_EXPIRED:
                    before = self._rejected.get(provider)
                    if before and not before.concerns(stamp):
                        before = None
                    count = before.count + 1 if before else 1
                    wait = waits[min(count, len(waits)) - 1]
                    if wait == math.inf:
                        refusal = BrokerError(refusal.state, f"{refusal} {STOPPED}")
                        snapshot = replace(snapshot, message=str(refusal))
                until = now + max(self.ttl, wait)
                held = ProviderSnapshot(provider, refusal.state, str(refusal), snapshot.as_of)
                self._held[provider] = until, held
                if waits and refusal.state is State.AUTH_EXPIRED:
                    failed = {row.account.fingerprint for row in snapshot.accounts if row.problems}
                    self._rejected[provider] = _Rejected(
                        stamp, count, frozenset(failed | (before.scope if before else set())), until, held,
                        damaged=before is not None and before.damaged)
                    self._save()
                self._cache[provider] = {flight.scope: _Kept(flight.number, until, snapshot)}
                return snapshot
            self._refusals.pop(provider, None)
            self._held.pop(provider, None)
            self._accepted(provider, stamp, snapshot)
            kept = {scope: old for scope, old in self._cache.get(provider, {}).items() if now < old.until}
            if flight.scope is not None and not flight.outdated:        # a discovery is always asked anew
                kept[flight.scope] = _Kept(flight.number, now + self.ttl, snapshot)
            self._cache[provider] = kept
            if not kept:
                del self._cache[provider]
            return snapshot
        finally:
            if self._flights.get(provider) is flight:
                del self._flights[provider]

    async def _read(self, provider: str, scope: frozenset[str] | None) -> tuple[ProviderSnapshot, BrokerError | None]:
        """(snapshot, the broker's own error when it concerns the whole provider: the list of accounts, a dead login or a
        rate limit). A failure of one account or section is only in the snapshot."""
        adapter, errors = self.adapters[provider], []
        listed = await self._section(provider, "accounts", adapter.accounts, errors)
        if errors:
            failed = ProviderSnapshot(provider, errors[0].state, str(errors[0]), self.now())
            return self._unread(failed, scope), errors[0] if errors[0].sent else None
        if not listed:
            return self._unread(ProviderSnapshot(provider, State.PERMISSION_UNAVAILABLE,
                                                 "The login works, but it shares no account.", self.now()), scope), None
        if scope is None:
            return ProviderSnapshot(provider, State.CONNECTED, "Connected.", self.now(), found=tuple(listed)), None
        accounts = [account for account in listed if account.fingerprint in scope]
        missing = sorted(scope - {account.fingerprint for account in accounts})
        rows = []
        for account in accounts:
            rows.append(await self._account(adapter, account, errors))
        gone = Section(State.PERMISSION_UNAVAILABLE, "The login no longer shares this account.", self.now())
        rows += [self._without_data(provider, fingerprint, gone) for fingerprint in missing]
        problems = [problem for row in rows for problem in row.problems.values()]
        if problems:
            worst = _worst(problems)
            state, message = worst.state, worst.message
        elif all(row.state is State.CONNECTED_EMPTY for row in rows):
            state, message = State.CONNECTED_EMPTY, "Connected. No cash and no positions."
        else:
            state, message = State.CONNECTED, "Connected."
        order_warnings = dict.fromkeys(row.orders.warning for row in rows if row.orders and row.orders.warning)
        if order_warnings:
            message = " ".join([message, *order_warnings])
        severe = (e for e in errors if e.sent and e.state in (State.RATE_LIMITED, State.AUTH_EXPIRED))
        return ProviderSnapshot(provider, state, message, self.now(), tuple(rows)), next(severe, None)

    def _unread(self, snapshot: ProviderSnapshot, scope: frozenset[str] | None) -> ProviderSnapshot:
        """``snapshot`` with a row for each linked account, which has the provider's own state and no data."""
        problem = Section(snapshot.state, snapshot.message, snapshot.as_of)
        return replace(snapshot, accounts=tuple(self._without_data(snapshot.provider, fingerprint, problem)
                                                for fingerprint in sorted(scope or ())))

    def _without_data(self, provider: str, fingerprint: str, problem: Section) -> AccountSnapshot:
        adapter, known = self.adapters[provider], self.identities.resolve(provider, fingerprint) or {}
        account = adapter.describe(BrokerAccount(provider, fingerprint, mask(known.get("number") or known.get("id"))))
        return AccountSnapshot(account, problem.state, adapter.capabilities(fingerprint), dict.fromkeys(SECTIONS, problem))

    async def _account(self, adapter: BrokerAdapter, account: BrokerAccount, errors: list[BrokerError]) -> AccountSnapshot:
        until, fingerprint = self.now(), account.fingerprint
        reads = {"balances": lambda: adapter.balances(fingerprint), "positions": lambda: adapter.positions(fingerprint),
                 "orders": lambda: adapter.orders(fingerprint, until - timedelta(days=adapter.order_days), until)}
        values, sections = {}, {}
        for name, read in reads.items():
            # After a rate limit or a dead login, every further request would fail too and make a limit worse.
            stop = next((e for e in errors if e.state in (State.RATE_LIMITED, State.AUTH_EXPIRED)), None)
            before, as_of = len(errors), self.now()
            values[name] = None if stop else await self._section(adapter.provider, name, read, errors)
            if failed := stop or next(iter(errors[before:]), None):
                sections[name] = Section(failed.state, str(failed), as_of)
            elif values[name] is None:      # neither an error nor an answer
                sections[name] = Section(State.PROVIDER_ERROR, f"The brokerage did not state the {name}.", as_of)
            else:       # the time the read began, unless the data is known to be older
                reported = getattr(values[name], "as_of", None) or as_of
                warning = values[name].warning if name == "orders" else ""
                sections[name] = Section(State.CONNECTED, warning or "Connected.", min(reported, as_of))
        failures = [section for section in sections.values() if section.state is not State.CONNECTED]
        if failures:
            state = _worst(failures).state
        elif _empty(values["balances"], values["positions"]):
            state = State.CONNECTED_EMPTY
            for name in ("balances", "positions"):
                sections[name] = replace(sections[name], state=state)
        else:
            state = State.CONNECTED
        return AccountSnapshot(adapter.describe(account), state, adapter.capabilities(fingerprint), sections, **values)

    async def _section(self, provider: str, name: str, read, errors: list[BrokerError]):
        try:
            return await read()
        except BrokerError as error:
            failure = error
        except IdentityError as error:
            failure = BrokerError(State.PROVIDER_ERROR, str(error), sent=False)
        except Exception as error:      # a response shape nobody expected: name the type only, its text may quote data
            failure = BrokerError(State.PROVIDER_ERROR, f"The {name} could not be understood ({type(error).__name__}).")
        errors.append(failure)
        if failure.state is not State.NOT_CONFIGURED:
            log.warning("%s", redact(f"{provider} {name}: {failure.state}: {failure}"))
        return None


# --------------------------------------------------------------------------- singleton

_service: BrokerService | None = None


def _ttl() -> float:
    try:
        return max(5.0, min(600.0, float(setting("BULLWARD_LIVE_BROKER_TTL") or DEFAULT_TTL)))
    except ValueError:
        return DEFAULT_TTL


def get_service() -> BrokerService:
    global _service
    if _service is None:
        identities = Identities()
        _service = BrokerService([SchwabAccounts(identities), WebullLiveReader(identities)], identities, ttl=_ttl())
    return _service


def set_service(service: BrokerService | None) -> None:
    """Test hook."""
    global _service
    _service = service
