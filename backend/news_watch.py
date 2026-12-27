"""Held-position news watch (Tier 2, out of band): the source of the exit engine's news "tighten" state.

``run(db_path)`` is a backend task (main.py lifespan). From 30 minutes before the regular open to the close it reads
the symbols that paper automation holds, fetches their headlines through the pooled news client and asks the
``held_news`` router task (DeepSeek, OpenAI fallback) whether new headlines are material and whether they are bad or
good for the side held. Each headline is judged once per symbol and side. Verdicts act from process memory and are also
stored in SQLite (backend/news_store.py); ``run`` restores them before its first pass, so a restart neither ends a
running window nor judges the same headline again. The Tier-1 exit engine only calls ``material()``, a dictionary read
without any database access, and the one possible effect is the profile's existing
``event_tighten`` stop candidate: a stop can move toward price, never away from it.

A material verdict that is not good news acts for ACT_SECONDS from the first moment the exit engine can use it, and
only on positions opened before its headlines were published (the entry review saw the older ones). After that the stop
stays where it is and the normal exit rules continue. No later verdict shortens a running window.

The watch reads paper automation and news tables only, writes only news and never creates, changes or cancels an order.
A failed, slow, capped or invalid check marks nothing as judged and is retried after MIN_JUDGE_SECONDS. Headlines wait
in memory for their verdict (at most MAX_WAITING per symbol and side, until they leave the news window), so newer news
cannot push them out, and each is in one of the next MAX_WAITING / 2 requests. A backend restart forgets what was
waiting, and the next pass finds it again while it is in the news window. BULLWARD_HELD_NEWS_WATCH=0 turns the watch off.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import count
import logging
from pathlib import Path
import sqlite3
import threading
from typing import Literal

from pydantic import model_validator

from . import ai_router, news, news_store
from .run_pause import next_open, previous_sessions
from .settings import setting
from .timeframes import trading_bounds

log = logging.getLogger(__name__)

TASK = "held_news"
ENABLE_NAME = "BULLWARD_HELD_NEWS_WATCH"
WATCH_SECONDS = 120.0        # pause between passes
MIN_JUDGE_SECONDS = 300.0    # pause between model requests for one symbol and side, failed ones included
ACT_SECONDS = 1800.0         # how long one bad verdict may tighten stops
PRE_OPEN_LEAD = timedelta(minutes=30)
MAX_SYMBOLS = 20             # per pass; the symbols checked longest ago go first
CONCURRENCY = 4
NEWS_LIMIT = 8               # same request as the entry path, so both share one cached fetch
MAX_WAITING = 32             # headlines remembered without a verdict, per symbol and side

INSTRUCTIONS = (
    news.NEWS_JUDGE_INSTRUCTIONS
    + " The trade is a position that is already open: 'side' is its direction and 'horizon' (or 'interval') how long it "
      "is meant to be held. Judge whether the headlines would plausibly move the symbol while it is held. effect: what "
      "they mean for that side, where long gains when the symbol rises and short gains when it falls: adverse, "
      "favorable, or unclear when they are mixed or you cannot tell."
)
EFFECTS = ("adverse", "favorable", "unclear")
EFFECT_QUESTION = {
    "type": "choice", "name": "effect",
    "instructions": "What do the headlines mean for the position's 'side'? Long gains when the symbol rises, short "
                    "gains when it falls.",
    "choices": [
        {"value": "adverse", "description": "Likely to move price against the position."},
        {"value": "favorable", "description": "Likely to move price in the position's favor."},
        {"value": "unclear", "description": "Mixed, or it cannot be told."},
    ],
}


class HeldVerdict(news.NewsVerdict):
    effect: Literal[EFFECTS]

    @model_validator(mode="before")
    @classmethod
    def _clamp_effect(cls, data):
        """Any other or missing effect is "unclear", which protects the position like bad news."""
        return {**data, "effect": "unclear"} if isinstance(data, dict) and data.get("effect") not in EFFECTS else data


ai_router.register_openai_adapter(TASK, partial(news._openai_route, extra=(EFFECT_QUESTION,)))

# Runs whose positions the watch covers. Stopped runs count: the exit engine still manages what they hold.
_WATCHED_RUN = "r.replay_start IS NULL AND s.ignore_news = 0"

_lock = threading.Lock()                       # guards the dictionaries only; never held across I/O or an await
_verdicts: dict[tuple[str, str], tuple] = {}   # (symbol, side) -> its verdicts, oldest first; see _judge
_checked: dict[str, datetime] = {}             # symbol -> last time a pass looked at it
_asked: dict[tuple[str, str], datetime] = {}   # (symbol, side) -> last model request

# (symbol, side) -> {marker: (turn, headline)}: seen, but without a verdict. ``turn`` is when a headline was first seen
# or last sent; the lowest has waited longest. Only the watch task uses this, never the exit engine, so it has no lock.
_waiting: dict[tuple[str, str], dict[str, tuple[int, dict]]] = {}
_turns = count()


def enabled() -> bool:
    return setting(ENABLE_NAME).lower() not in ("0", "false", "no", "off")


def clear() -> None:
    """Test hook."""
    with _lock:
        for state in (_verdicts, _checked, _asked, _waiting):
            state.clear()


# --------------------------------------------------------------------------- read side (exit engine, insights)

def _concerning(symbol, side, opened) -> list[dict]:
    """The verdicts for ``side`` whose headlines were all published since the position opened (ISO time)."""
    with _lock:
        verdicts = _verdicts.get((str(symbol or "").upper(), side), ())
    if not verdicts:
        return []
    opened = datetime.fromisoformat(opened).timestamp()
    return [v for v in verdicts if opened <= v["published"]]


def material(symbol: str, now: datetime, side: str, opened: str) -> bool:
    """True while a bad or unclear material verdict acts on a position of this side and open time. Memory only."""
    return any(v["acts"] and v["acts"][0] <= now <= v["acts"][1] for v in _concerning(symbol, side, opened))


def status(symbol: str, side: str, opened: str, now: datetime | None = None) -> dict | None:
    """What the news means for one position now, for insights, or None without a verdict. ``state`` is active,
    upcoming (acts from the next open), expired, favorable or quiet. A window that still acts goes before later news."""
    verdicts, now = _concerning(symbol, side, opened), now or datetime.now(UTC)
    if not verdicts:
        return None
    running = [v for v in verdicts if v["acts"] and now <= v["acts"][1]]
    verdict = max(running, key=lambda v: v["acts"][1]) if running else verdicts[-1]
    acts = verdict["acts"]
    state = ("upcoming" if now < acts[0] else "active" if running else "expired") if acts else \
        "favorable" if verdict["material"] else "quiet"
    return {"symbol": str(symbol).upper(), "state": state, "until": acts and acts[1],
            **{key: verdict[key] for key in ("material", "effect", "horizon", "provider")},
            "category": verdict["reason"], "checked_at": verdict["checked_at"].isoformat(timespec="seconds")}


def covers(connection, run_id: str) -> bool:
    """Whether the watch may act on this run's positions: another run can hold the same symbol with news off."""
    return connection.execute(f"""SELECT 1 FROM paper_automation_runs r JOIN automation_run_settings s ON s.run = r.id
                                  WHERE r.id = ? AND {_WATCHED_RUN}""", (run_id,)).fetchone() is not None


# --------------------------------------------------------------------------- restart

def _saved(verdict, symbol, side, model, headline) -> dict:
    """One verdict as news_store.save_verdict arguments. The context holds what ``_restored`` needs to rebuild it."""
    acts = verdict["acts"]
    return {
        "symbol": symbol, "as_of_utc": verdict["checked_at"], "verdict": verdict["effect"],
        "materiality": news_store.MATERIAL if verdict["material"] else news_store.NOT_MATERIAL,
        "action": news_store.TIGHTEN if acts else news_store.NO_ACTION, "tighten_until": acts and acts[1],
        "summary": f"{news.REASONS[verdict['reason']]}, {verdict['effect']} for a {side} position: {headline}",
        "article_ids": sorted(verdict["ids"]), "provider": verdict["provider"], "model": model,
        "context": {"source": TASK, "side": side, "reason": verdict["reason"], "horizon": verdict["horizon"],
                    "published": verdict["published"], "newest": verdict["newest"],
                    "checked_at": verdict["checked_at"].isoformat(),
                    "acts_from": acts and acts[0].isoformat(), "acts_until": acts and acts[1].isoformat()},
    }


def _restored(row) -> tuple[tuple[str, str], dict] | None:
    """((symbol, side), verdict) from a stored row, or None for a verdict of another task."""
    context = row["context"]
    if context.get("source") != TASK:
        return None
    acts = context["acts_from"] and tuple(datetime.fromisoformat(context[key]) for key in ("acts_from", "acts_until"))
    return (row["symbol"], context["side"]), {
        "material": row["materiality"] == news_store.MATERIAL, "reason": context["reason"],
        "horizon": context["horizon"], "effect": row["verdict"], "provider": row["provider"],
        "checked_at": datetime.fromisoformat(context["checked_at"]), "ids": frozenset(row["article_ids"]),
        "published": float(context["published"]), "newest": float(context["newest"]), "acts": acts or None}


def restore(db_path, *, now: datetime | None = None) -> int:
    """Read the stored verdicts that still matter into memory; returns how many were added. One short read. Verdicts
    already in memory stay as they are."""
    now = now or datetime.now(UTC)
    rows = news_store.recent_verdicts(db_path, since=now - _window(now) - timedelta(days=1), until=now)
    found: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        try:
            entry = _restored(row)
        except (KeyError, TypeError, ValueError) as error:
            log.warning("A stored news verdict could not be restored (%s).", type(error).__name__)
            continue
        if entry:
            found.setdefault(entry[0], []).append(entry[1])
    added = 0
    with _lock:
        for key, stored in found.items():
            known = _verdicts.get(key, ())
            missing = [v for v in stored if not any(v["ids"] == other["ids"] for other in known)]
            _verdicts[key] = tuple(sorted((*missing, *known), key=lambda v: v["checked_at"]))
            added += len(missing)
    _forget(now)
    return added


async def _store_verdict(db_path, **values) -> None:
    """A storage problem is logged; the verdict in memory acts all the same, until a restart."""
    try:
        await asyncio.to_thread(news_store.save_verdict, db_path, **values)
    except (sqlite3.Error, ValueError) as error:
        log.warning("The news verdict for %s could not be stored (%s).", values["symbol"], type(error).__name__)


# --------------------------------------------------------------------------- watch side

def _connect(db_path):
    return sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)


def held(db_path) -> dict[str, list[dict]]:
    """{symbol: [{side, horizon, interval, opened}]} for the open paper automation positions the watch covers.
    One short read."""
    from .paper_automation import _position_direction
    with closing(_connect(db_path)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(f"""
            SELECT p.symbol, p.instrument, p.code, p.opened_at, r.interval,
                   json_extract(p.exit_state, '$.state.side') AS side,
                   COALESCE(json_extract(p.exit_state, '$.horizon'), s.horizon) AS horizon
            FROM automation_positions p JOIN paper_automation_runs r ON r.id = p.run
                 JOIN automation_run_settings s ON s.run = r.id
            WHERE p.status IN ('open', 'exiting') AND p.opened_at IS NOT NULL AND {_WATCHED_RUN}""").fetchall()
    found: dict[str, list[dict]] = {}
    for row in rows:
        # The exit engine asks for the side in a stock position's exit state.
        side = row["side"] if row["instrument"] == "stock" and row["side"] else _position_direction(row)
        found.setdefault(row["symbol"].upper(), []).append({
            "side": side, "horizon": row["horizon"], "interval": row["interval"],
            "opened": datetime.fromisoformat(row["opened_at"]).timestamp()})
    return found


def _window(now) -> timedelta:
    """How far back headlines count: to the previous session's close, so news from the night or weekend is seen."""
    closed = next((bounds[1] for bounds in previous_sessions(now)), now)
    return max(news.RELEVANCE_WINDOW, now - closed)


def _acting(at) -> tuple[datetime, datetime]:
    """When a bad verdict given at ``at`` acts: price exits run in the regular session only."""
    bounds = trading_bounds(at, "RTH")
    start = at if bounds and bounds[0] <= at < bounds[1] else next_open(at) or at
    return start, start + timedelta(seconds=ACT_SECONDS)


def _marker(item) -> str:
    return str(item.get("id") or item.get("title"))


def _published(item) -> float:
    return news._published(item).timestamp()


def _concerned(positions, item) -> list:
    return [p for p in positions if p["opened"] <= _published(item)]


def _remember(symbol, side, positions, candidates) -> None:
    """Add the headlines of this pass that concern a held position to those waiting for a verdict, longest waiting
    first. When the memory is full, new headlines wait for room; only those whose positions are gone make way."""
    with _lock:
        judged = {marker for verdict in _verdicts.get((symbol, side), ()) for marker in verdict["ids"]}
    waiting, turn = dict(_waiting.get((symbol, side), {})), next(_turns)
    for item in candidates:
        if _marker(item) not in judged and _concerned(positions, item):
            waiting.setdefault(_marker(item), (turn, item))
    order = sorted(waiting.items(), key=lambda entry: (
        not _concerned(positions, entry[1][1]), entry[1][0], -_published(entry[1][1])))
    _waiting[symbol, side] = dict(order[:MAX_WAITING])


def _unjudged(symbol, side, positions) -> list[tuple[list, list]]:
    """[(positions, headlines)] still to judge, longest waiting first. A headline concerns the positions opened before
    it was published. Headlines that concern different positions are judged apart, so that each verdict fits all of its
    own."""
    groups: dict[int, tuple[list, list]] = {}
    for _, item in _waiting[symbol, side].values():
        if concerned := _concerned(positions, item):
            groups.setdefault(len(concerned), (concerned, []))[1].append(item)
    return list(groups.values())


def _batch(symbol, items) -> list:
    """The headlines for one request: the two that waited longest, the newest, then the others in order while they fit.
    Two of the longest lines fit, and new headlines queue behind the waiting ones, so a request takes at least two
    from the front and every waiting headline is sent within MAX_WAITING / 2 requests, failed ones included."""
    batch = []
    for item in (*items[:2], max(items, key=_published), *items[2:]):
        if item in batch:
            continue
        lines = news._judge_input(symbol, [*batch, item], None)["headlines"].count("\n") + 1
        if batch and lines != len(batch) + 1:
            break
        batch.append(item)
    return batch


async def _judge(db_path, symbol, side, positions, items, clock) -> None:
    facts = {key: ", ".join(sorted({p[key] for p in positions if p[key]})) or None for key in ("horizon", "interval")}
    items, waiting, turn = _batch(symbol, items), _waiting[symbol, side], next(_turns)
    waiting.update({_marker(item): (turn, item) for item in items})     # without a verdict they queue again, at the end
    payload = {**news._judge_input(symbol, items, facts), "side": side}
    result = await ai_router.ask_json(TASK, instructions=INSTRUCTIONS, payload=payload, schema=HeldVerdict,
                                      environment="paper")
    if result.output is None:
        log.info("Held-position news check for %s gave no verdict (%s).", symbol, result.error)
        return
    at, output, times = clock(), result.output, [_published(item) for item in items]
    verdict = {"material": output.material, "reason": output.reason, "horizon": output.horizon,
               "effect": output.effect, "provider": result.provider, "checked_at": at,
               "ids": frozenset(map(_marker, items)), "published": min(times), "newest": max(times),
               "acts": _acting(at) if output.material and output.effect != "favorable" else None}
    with _lock:
        _verdicts[symbol, side] = (*_verdicts.get((symbol, side), ()), verdict)
    for item in items:
        waiting.pop(_marker(item), None)
    await _store_verdict(db_path, **_saved(verdict, symbol, side, result.model, max(items, key=_published)["title"]))


async def _check_symbol(db_path, symbol, positions, clock) -> None:
    window = _window(clock())
    lookback = max(news.LOOKBACK, timedelta(days=window.days + 1))     # whole days keep the cache key stable
    results = await asyncio.gather(*(news.fetch_news(ticker, limit=NEWS_LIMIT, lookback=lookback)
                                     for ticker in (symbol, None)))
    now = clock()
    candidates = news.prefilter(symbol, list(results), now=now, window=window, limit=2 * NEWS_LIMIT)
    with _lock:
        _checked[symbol] = now
    for side in sorted({p["side"] for p in positions}):
        own = [p for p in positions if p["side"] == side]
        _remember(symbol, side, own, candidates)
        with _lock:
            asked = _asked.get((symbol, side))
        if asked is not None and (now - asked).total_seconds() < MIN_JUDGE_SECONDS:
            continue
        for concerned, items in _unjudged(symbol, side, own):
            with _lock:
                _asked[symbol, side] = now
            await _judge(db_path, symbol, side, concerned, items, clock)


def _forget(now) -> None:
    """Drop verdicts and waiting headlines that have left the window: they can no longer be judged (again)."""
    start = (now - _window(now)).timestamp()
    for key, waiting in list(_waiting.items()):
        _waiting[key] = {marker: entry for marker, entry in waiting.items() if _published(entry[1]) >= start}
        if not _waiting[key]:
            del _waiting[key]
    with _lock:
        for key, verdicts in list(_verdicts.items()):
            kept = tuple(v for v in verdicts if v["newest"] >= start or v["acts"] and v["acts"][1] >= now)
            if kept:
                _verdicts[key] = kept
            else:
                del _verdicts[key]


async def check(db_path, *, now: datetime | None = None) -> list[str]:
    """One pass. Returns the symbols looked at."""
    clock = (lambda: now) if now is not None else (lambda: datetime.now(UTC))
    moment = clock()
    bounds = trading_bounds(moment, "RTH")     # price exits act in the regular session only
    if not news.configured() or not bounds or not bounds[0] - PRE_OPEN_LEAD <= moment < bounds[1]:
        return []
    positions = await asyncio.to_thread(held, db_path)
    _forget(moment)
    with _lock:
        oldest_first = sorted(positions, key=lambda s: (_checked[s].timestamp() if s in _checked else 0.0, s))
    symbols = oldest_first[:MAX_SYMBOLS]
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(symbol):
        async with gate:
            try:
                await _check_symbol(db_path, symbol, positions[symbol], clock)
            except Exception as error:   # noqa: BLE001 - one symbol never stops the others
                log.warning("Held-position news check for %s failed (%s).", symbol, type(error).__name__)

    await asyncio.gather(*map(one, symbols))
    return symbols


async def run(db_path) -> None:
    """Backend task (main.py lifespan); cancelled at shutdown. From here on fetched news is stored in ``db_path``, also
    when the watch is switched off; then no verdict is restored and none acts."""
    news.configure(db_path)
    if not enabled():
        log.info("Held-position news watch is off (%s=0).", ENABLE_NAME)
        return
    restored = False
    try:
        while True:
            if not restored:
                try:
                    await asyncio.to_thread(restore, db_path)
                    restored = True
                except sqlite3.Error as error:       # tried again before the next pass
                    log.warning("Stored news verdicts could not be read (%s).", type(error).__name__)
            try:
                await check(db_path)
            except Exception as error:   # noqa: BLE001 - the watch keeps running; stops never depend on it
                log.error("Held-position news watch pass failed (%s).", type(error).__name__)
            await asyncio.sleep(WATCH_SECONDS)
    finally:
        news.configure(None)
