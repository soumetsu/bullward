"""Compare market-data feeds (Webull REST/stream, Schwab REST/stream, option chains) side by side.

Read-only diagnostics. No orders, no LLM calls, no database writes. Sampling is injectable: every source is
a small object (REST pollers expose ``fetch(symbols)``, streams expose ``open()`` returning a
``webull.StreamTransport``), and the clock/sleep are parameters, so tests run on fakes with no network.

Metrics per source and symbol (all computed by pure functions below):
  completeness   share of samples carrying each Level 1 field (bid, ask, bid_size, ask_size, last,
                 quote_time_ms). A quote time is only counted when the venue sent one, not a trade-time fallback.
  update rate    distinct quote updates per second (identical consecutive samples are not updates).
  inter-arrival  median / p95 milliseconds between updates.
  latency        recv_ts_ms minus quote_time_ms on each update (local clock vs venue clock; skew included).
  staleness      quote age (recv_ts_ms minus quote_time_ms) at every sample, updates or not.
  agreement      mid-price difference in bps versus the median mid of all sources at each second.
  crossed/locked quotes where bid > ask / bid == ask.
  options        Greeks, IV, OI, volume, bid/ask/size and quote-time coverage of a near-the-money chain.
Unavailable sources are reported as "not configured", "not authorized" or "not available"; no number is
ever filled in for a source that produced no data.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
import importlib
import inspect
import logging
from math import ceil, isfinite
import re
import statistics
import time
from typing import Any, Awaitable, Callable

log = logging.getLogger("bullward.feed_compare")

L1_FIELDS = ("bid", "ask", "bid_size", "ask_size", "last", "quote_time_ms")
OPTION_FIELDS = ("bid", "ask", "bid_size", "ask_size", "quote_time_ms",
                 "delta", "gamma", "theta", "vega", "imp_vol", "open_interest", "volume")
SOURCE_LABELS = {
    "webull_rest": "Webull REST snapshot",
    "webull_stream": "Webull stream",
    "schwab_rest": "Schwab REST quote",
    "schwab_stream": "Schwab stream",
    "webull_chain": "Webull option chain",
    "schwab_chain": "Schwab option chain",
}
NOT_CONFIGURED, NOT_AUTHORIZED, NOT_AVAILABLE = "not configured", "not authorized", "not available"
MIN_SECONDS, MAX_SECONDS, MAX_SYMBOLS = 5, 120, 10
SYMBOL_RE = re.compile(r"[A-Z][A-Z0-9.\-]{0,15}")


class SourceUnavailable(Exception):
    """A source cannot be sampled at all (credentials, login or module missing)."""

    def __init__(self, status: str, detail: str = ""):
        super().__init__(detail or status)
        self.status = status
        self.detail = detail


def now_ms() -> int:
    return int(time.time() * 1000)


def parse_symbols(value) -> tuple[str, ...]:
    items = value.split(",") if isinstance(value, str) else list(value or ())
    symbols = tuple(dict.fromkeys(s.strip().upper() for s in items if s and s.strip()))
    if not symbols:
        raise ValueError("Supply at least one symbol.")
    if len(symbols) > MAX_SYMBOLS:
        raise ValueError(f"Compare at most {MAX_SYMBOLS} symbols.")
    bad = [s for s in symbols if not SYMBOL_RE.fullmatch(s)]
    if bad:
        raise ValueError("Unsupported symbol: " + ", ".join(bad))
    return symbols


# --------------------------------------------------------------------------- normalization

def _num(value):
    if value is None or isinstance(value, bool) or value == "":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if isfinite(out) else None


def _ms(value):
    out = _num(value)
    return int(out) if out is not None and out >= 1_000_000_000_000 else None


def l1_sample(quote: dict, recv_ts_ms: int, *, native_quote_time: bool | None = None) -> dict:
    """Reduce any normalized quote (Webull or Schwab shape) to the comparison sample."""
    bid, ask = _num(quote.get("bid")), _num(quote.get("ask"))
    last = _num(quote.get("last"))
    if last is None:
        last = _num(quote.get("price"))
    quote_time = _ms(quote.get("quote_time_ms"))
    if native_quote_time is False:
        quote_time = None
    return {
        "bid": bid if bid and bid > 0 else None, "ask": ask if ask and ask > 0 else None,
        "bid_size": _num(quote.get("bid_size")), "ask_size": _num(quote.get("ask_size")),
        "last": last if last and last > 0 else None, "quote_time_ms": quote_time,
        "trade_time_ms": _ms(quote.get("trade_time_ms")) or _ms(quote.get("time")),
        "recv_ts_ms": int(recv_ts_ms),
    }


def generic_stream_quote(raw: dict, recv_ts_ms: int) -> tuple[str | None, dict]:
    """Normalize a stream message: Webull MQTT shape first, then any flat L1 dict."""
    from . import webull
    symbol = None
    # Prefer the transport's own receipt stamp (taken in its network callback) over our dequeue time.
    own = _ms(raw.get("recv_ts_ms")) if isinstance(raw, dict) else None
    if own is not None and own <= recv_ts_ms:
        recv_ts_ms = own
    if isinstance(raw, dict):
        symbol = raw.get("symbol") or raw.get("id") or (raw.get("basic") or {}).get("symbol")
    native = isinstance(raw, dict) and any(raw.get(k) not in (None, "") for k in ("quote_time", "quote_time_ms"))
    try:
        quote = webull.normalize_stream_message(raw, recv_ts_ms)
        return quote["id"], l1_sample(quote, recv_ts_ms, native_quote_time=native)
    except Exception:
        pass
    if not isinstance(raw, dict) or not symbol:
        raise ValueError("Unrecognized stream message.")
    flat = dict(raw)
    flat.setdefault("quote_time_ms", raw.get("quote_time"))
    return str(symbol).upper(), l1_sample(flat, recv_ts_ms)


# --------------------------------------------------------------------------- sources

class PollSource:
    kind = "rest"

    def __init__(self, name: str, fetch: Callable[[tuple[str, ...]], Awaitable[dict]], *,
                 interval: float = 1.0, check: Callable[[], Any] | None = None, timeout: float = 5.0):
        self.name, self.fetch, self.interval, self.timeout = name, fetch, interval, timeout
        self._check = check

    async def check(self):
        if self._check is not None:
            result = self._check()
            if inspect.isawaitable(result):
                await result


class StreamSource:
    kind = "stream"

    def __init__(self, name: str, open_transport: Callable[[], Any], *, check: Callable[[], Any] | None = None,
                 normalize=generic_stream_quote):
        self.name, self.open_transport, self.normalize = name, open_transport, normalize
        self._check = check

    async def check(self):
        if self._check is not None:
            result = self._check()
            if inspect.isawaitable(result):
                await result

    async def open(self):
        transport = self.open_transport()
        if inspect.isawaitable(transport):
            transport = await transport
        if transport is None:
            raise SourceUnavailable(NOT_CONFIGURED, "No stream transport is configured.")
        return transport


class ChainSource:
    def __init__(self, name: str, fetch: Callable[[str], Awaitable[dict]], *, check: Callable[[], Any] | None = None):
        self.name, self.fetch, self._check = name, fetch, check

    async def check(self):
        if self._check is not None:
            result = self._check()
            if inspect.isawaitable(result):
                await result


def _webull_check():
    from .settings import setting
    if not (setting("WEBULL_API_KEY") and setting("WEBULL_API_SECRET")):
        raise SourceUnavailable(NOT_CONFIGURED, "WEBULL_API_KEY / WEBULL_API_SECRET are not set.")


def _webull_unavailable(error):
    from . import webull
    if isinstance(error, webull.WebullError):
        if error.status == "unconfigured":
            return SourceUnavailable(NOT_CONFIGURED, str(error))
        if error.status in ("unauthorized", "token", "forbidden", "subscription"):
            return SourceUnavailable(NOT_AUTHORIZED, str(error))
    return None


async def webull_rest_fetch(symbols: tuple[str, ...]) -> dict[str, dict]:
    """One batched snapshot request. Keeps whether Webull sent a real quote_time (not a trade-time fallback)."""
    from . import webull
    try:
        rows = await webull.market_request_async(webull.SNAPSHOTS, {"category": "US_STOCK", "symbols": ",".join(symbols)})
    except webull.WebullError as error:
        raise _webull_unavailable(error) or error
    recv = now_ms()
    out = {}
    for symbol in symbols:
        native = any(isinstance(r, dict) and r.get("symbol") == symbol and r.get("quote_time") not in (None, "")
                     for r in rows or [])
        try:
            quote = webull.normalize_snapshot(rows, symbol, recv)
        except webull.WebullError:
            continue
        out[symbol] = {**quote, "_native_quote_time": native}
    return out


def _schwab_check():
    from . import schwab
    state = schwab.get_client().state()
    if state == "unconfigured":
        raise SourceUnavailable(NOT_CONFIGURED, "SCHWAB_CLIENT_ID / SCHWAB_CLIENT_SECRET are not set.")
    if state in ("needs_login", "expired"):
        raise SourceUnavailable(NOT_AUTHORIZED, "Schwab login required (state: %s)." % state)


async def schwab_rest_fetch(symbols: tuple[str, ...]) -> dict[str, dict]:
    from . import schwab
    try:
        return await schwab.get_client().quotes(list(symbols))
    except schwab.SchwabError as error:
        if error.status == 401:
            raise SourceUnavailable(NOT_AUTHORIZED, "Schwab rejected the login.") from None
        raise


def _stream_factory(module_name: str):
    def open_transport():
        try:
            module = importlib.import_module(f"{__package__}.{module_name}")
        except ImportError:
            raise SourceUnavailable(NOT_AVAILABLE, f"backend/{module_name}.py is not installed yet.") from None
        factory = getattr(module, "make_transport", None)
        if factory is None:
            raise SourceUnavailable(NOT_AVAILABLE, f"{module_name}.make_transport() is missing.")
        return factory()
    return open_transport


async def webull_chain_fetch(symbol: str, count: int = 4) -> dict:
    """Near-the-money Webull chain without touching the database (option_chain.chain() writes IV history)."""
    from . import option_chain, webull
    try:
        spot = (await webull.snapshots_async((symbol,)))[symbol]["price"]
        today = option_chain.today()
        width = max(5, spot * 0.025)
        near = await asyncio.to_thread(
            option_chain.listed, symbol, strike_price_gte=str(max(0, int(spot - width))),
            strike_price_lte=str(int(spot + width)), start_date=today.isoformat(),
            end_date=(today + timedelta(days=30)).isoformat())
    except webull.WebullError as error:
        raise _webull_unavailable(error) or error
    dates = sorted({r["expiry"] for r in near if r["expiry"] >= today.isoformat()})
    if not dates:
        raise ValueError("No Webull expirations within 30 days.")
    expiry = next((d for d in dates if d > today.isoformat()), dates[0])
    rows = [r for r in near if r["expiry"] == expiry]
    strikes = sorted({r["strike"] for r in rows}, key=lambda v: abs(v - spot))[:count]
    codes = [r["symbol"] for r in rows if r["strike"] in strikes][:20]
    params = {"category": "US_OPTION", "symbols": ",".join(codes)}
    origin = "production"
    try:
        data = await webull.market_request_async(option_chain.QUOTES, params)
    except webull.WebullError as error:  # same fallback as option_chain.quotes(); say why
        data = await webull.market_request_async(option_chain.QUOTES, params, paper=True)
        origin = f"sandbox; production {error.status}"
    received = now_ms()
    contracts = []
    for q in data if isinstance(data, list) else []:
        if not isinstance(q, dict) or q.get("symbol") not in codes:
            continue
        first = option_chain._first
        contracts.append({
            "symbol": q["symbol"], "bid": _num(q.get("bid")), "ask": _num(q.get("ask")),
            "bid_size": _num(first(q, "bid_size", "bid_volume", "bid_qty")),
            "ask_size": _num(first(q, "ask_size", "ask_volume", "ask_qty")),
            "quote_time_ms": _ms(q.get("quote_time")), "recv_ts_ms": received,
            "delta": _num(q.get("delta")), "gamma": _num(q.get("gamma")), "theta": _num(q.get("theta")),
            "vega": _num(q.get("vega")), "imp_vol": _num(q.get("imp_vol")),
            "open_interest": _num(q.get("open_interest")), "volume": _num(q.get("volume")),
            "delay": _num(q.get("delay_minutes")),
        })
    return {"expiry": expiry, "origin": origin, "requested": len(codes), "contracts": contracts}


async def schwab_chain_fetch(symbol: str, count: int = 4) -> dict:
    from . import schwab
    data = await schwab.get_client().chain(symbol, count=count)
    return {"expiry": data.get("expiry"), "origin": "delayed" if data.get("delayed") else "real-time",
            "requested": len(data.get("contracts") or []), "contracts": data.get("contracts") or []}


def default_sources() -> list:
    return [
        PollSource("webull_rest", webull_rest_fetch, interval=1.0, check=_webull_check),
        StreamSource("webull_stream", _stream_factory("webull_stream"), check=_webull_check),
        PollSource("schwab_rest", schwab_rest_fetch, interval=2.0, check=_schwab_check),  # 120 req/min app limit
        StreamSource("schwab_stream", _stream_factory("schwab_stream"), check=_schwab_check),
    ]


def default_chain_sources() -> list:
    return [ChainSource("webull_chain", webull_chain_fetch, check=_webull_check),
            ChainSource("schwab_chain", schwab_chain_fetch, check=_schwab_check)]


# --------------------------------------------------------------------------- sampling

class Recorder:
    def __init__(self, names):
        self.samples: dict[str, dict[str, list[dict]]] = {n: defaultdict(list) for n in names}
        self.status = {n: "ok" for n in names}
        self.detail = {n: "" for n in names}
        self.attempts = Counter()
        self.successes = Counter()
        self.errors = {n: Counter() for n in names}

    def unavailable(self, name, error: SourceUnavailable):
        self.status[name], self.detail[name] = error.status, error.detail

    def error(self, name, error: BaseException):
        kind = getattr(error, "status", None)
        self.errors[name][str(kind) if kind is not None else type(error).__name__] += 1


async def _poll(source: PollSource, symbols, rec: Recorder, deadline: int, clock, sleep):
    wanted = set(symbols)
    while clock() < deadline:
        started = clock()
        rec.attempts[source.name] += 1
        try:
            quotes = await asyncio.wait_for(source.fetch(symbols), source.timeout)
            recv = clock()  # receipt after the response, not before the request
            for symbol, quote in (quotes or {}).items():
                if symbol in wanted and isinstance(quote, dict):
                    native = quote.get("_native_quote_time")
                    rec.samples[source.name][symbol].append(l1_sample(quote, recv, native_quote_time=native))
            rec.successes[source.name] += 1
        except SourceUnavailable as error:
            rec.unavailable(source.name, error)
            return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            rec.error(source.name, error)
        remaining = deadline - clock()
        wait = min(source.interval - (clock() - started) / 1000, remaining / 1000)
        if wait > 0:
            await sleep(wait)
        elif remaining > 0:
            await sleep(0)


async def _stream(source: StreamSource, symbols, rec: Recorder, deadline: int, clock):
    wanted = set(symbols)
    rec.attempts[source.name] += 1
    try:
        transport = await source.open()
    except SourceUnavailable as error:
        rec.unavailable(source.name, error)
        return
    except Exception as error:
        rec.error(source.name, error)
        rec.status[source.name], rec.detail[source.name] = NOT_AVAILABLE, _safe_detail(error)
        return
    try:
        await transport.connect()
        await transport.subscribe(tuple(symbols))
        rec.successes[source.name] += 1
        while clock() < deadline:
            try:
                raw = await transport.receive(max(0.05, min(1.0, (deadline - clock()) / 1000)))
            except (TimeoutError, asyncio.TimeoutError):
                continue
            recv = clock()
            try:
                symbol, sample = source.normalize(raw, recv)
            except Exception as error:
                rec.error(source.name, error)
                continue
            if symbol in wanted:
                rec.samples[source.name][symbol].append(sample)
    except asyncio.CancelledError:
        raise
    except SourceUnavailable as error:
        rec.unavailable(source.name, error)
    except Exception as error:
        rec.error(source.name, error)
        rec.detail[source.name] = _safe_detail(error)
        if type(error).__name__ == "LoginRequired":  # schwab_stream: unconfigured or browser login needed
            rec.status[source.name] = NOT_AUTHORIZED
    finally:
        for step in ("unsubscribe", "disconnect"):
            try:
                if step == "unsubscribe":
                    await transport.unsubscribe(tuple(symbols))
                else:
                    await transport.disconnect()
            except Exception:
                pass


_SECRET_NAMES = ("WEBULL_API_KEY", "WEBULL_API_SECRET", "WEBULL_ACCESS_TOKEN", "SCHWAB_CLIENT_ID",
                 "SCHWAB_CLIENT_SECRET")


def _redact(text: str) -> str:
    from .settings import setting
    for name in _SECRET_NAMES:
        value = setting(name)
        if value and len(value) >= 4:
            text = text.replace(value, "***")
    return text


def _safe_detail(error: BaseException) -> str:
    """Only messages from sanitized error types (venue errors, stream errors) are shown, and those are redacted
    again; anything else is reduced to its type name."""
    from . import schwab, webull
    if isinstance(error, (webull.WebullError, schwab.SchwabError, webull.StreamUnavailable, ValueError)) \
            or "Stream" in type(error).__name__:
        return _redact(f"{type(error).__name__}: {error}")[:200]
    return type(error).__name__


async def _chain(source: ChainSource, symbol: str, clock) -> dict:
    try:
        await source.check()
        started = clock()
        data = await asyncio.wait_for(source.fetch(symbol), 20)
        return {"status": "ok", "elapsed_ms": clock() - started, **option_coverage(data.get("contracts") or []),
                "expiry": data.get("expiry"), "origin": data.get("origin"), "requested": data.get("requested")}
    except SourceUnavailable as error:
        return {"status": error.status, "detail": error.detail}
    except asyncio.CancelledError:
        raise
    except Exception as error:
        return {"status": "error", "detail": _safe_detail(error)}


async def compare_feeds(symbols, seconds: float, *, options: bool = False, sources=None, chain_sources=None,
                        clock: Callable[[], int] = now_ms, sleep=asyncio.sleep, wall=None) -> dict:
    """Sample every source concurrently for ``seconds`` and return the structured comparison."""
    symbols = parse_symbols(symbols)
    if not 1 <= float(seconds) <= 3600:
        raise ValueError("seconds out of range")
    sources = default_sources() if sources is None else list(sources)
    chain_sources = (default_chain_sources() if chain_sources is None else list(chain_sources)) if options else []
    rec = Recorder([s.name for s in sources])
    started = clock()
    deadline = started + int(seconds * 1000)

    async def run(source):
        try:
            await source.check()
        except SourceUnavailable as error:
            rec.unavailable(source.name, error)
            return
        if source.kind == "stream":
            await _stream(source, symbols, rec, deadline, clock)
        else:
            await _poll(source, symbols, rec, deadline, clock, sleep)

    chain_jobs = [(symbol, cs) for symbol in symbols for cs in chain_sources]
    results = await asyncio.gather(*(run(s) for s in sources), *(_chain(cs, sym, clock) for sym, cs in chain_jobs))
    ended = clock()
    chains = defaultdict(dict)
    for (symbol, cs), result in zip(chain_jobs, results[len(sources):]):
        chains[symbol][cs.name] = result
    return build_result(symbols, rec, started, ended, chains if options else None,
                        started_iso=(wall or datetime.now(UTC)).isoformat(timespec="seconds"))


# --------------------------------------------------------------------------- pure aggregation

def percentile(values, q: float):
    """Nearest-rank percentile; None when there is no data."""
    data = sorted(v for v in values if v is not None)
    if not data:
        return None
    rank = max(1, ceil(q / 100 * len(data)))
    return data[min(rank, len(data)) - 1]


def median(values):
    data = [v for v in values if v is not None]
    return statistics.median(data) if data else None


def _pct(part, whole):
    return round(100.0 * part / whole, 1) if whole else None


def _round(value, digits=1):
    return None if value is None else round(float(value), digits)


_IDENTITY = ("bid", "ask", "bid_size", "ask_size", "last", "quote_time_ms")


def updates_of(samples: list[dict]) -> list[dict]:
    """Samples whose L1 content differs from the previous sample (a REST poll repeating a quote is not an update)."""
    out, previous = [], None
    for sample in sorted(samples, key=lambda s: s["recv_ts_ms"]):
        key = tuple(sample.get(k) for k in _IDENTITY)
        if key != previous:
            out.append(sample)
            previous = key
    return out


def summarize_samples(samples: list[dict], window_s: float) -> dict:
    return summarize_groups([samples], window_s)


def summarize_groups(groups: list[list[dict]], window_s: float) -> dict:
    """Metrics for one symbol (one group) or pooled over symbols (one group each, so arrivals never interleave).

    update_rate_hz is per symbol (averaged over groups)."""
    ordered_groups = [sorted(g, key=lambda s: s["recv_ts_ms"]) for g in groups]
    ordered = [s for g in ordered_groups for s in g]
    n = len(ordered)
    if not n:
        return {"samples": 0}
    update_groups = [updates_of(g) for g in ordered_groups]
    updates = [u for g in update_groups for u in g]
    arrivals = [b["recv_ts_ms"] - a["recv_ts_ms"] for g in update_groups for a, b in zip(g, g[1:])]
    latency = [u["recv_ts_ms"] - u["quote_time_ms"] for u in updates if u.get("quote_time_ms")]
    age = [s["recv_ts_ms"] - s["quote_time_ms"] for s in ordered if s.get("quote_time_ms")]
    both = [s for s in ordered if s.get("bid") is not None and s.get("ask") is not None]
    crossed = sum(1 for s in both if s["bid"] > s["ask"])
    locked = sum(1 for s in both if s["bid"] == s["ask"])
    return {
        "samples": n,
        "updates": len(updates),
        "update_rate_hz": round(len(updates) / window_s / len(groups), 3) if window_s > 0 else None,
        "inter_arrival_ms": {"median": _round(median(arrivals)), "p95": _round(percentile(arrivals, 95))},
        "latency_ms": {"median": _round(median(latency)), "p95": _round(percentile(latency, 95)),
                       "n": len(latency)},
        "staleness_ms": {"median": _round(median(age)), "p95": _round(percentile(age, 95)), "n": len(age)},
        "completeness_pct": {f: _pct(sum(1 for s in ordered if s.get(f) is not None), n) for f in L1_FIELDS},
        "complete_l1_pct": _pct(sum(1 for s in ordered if all(s.get(f) is not None for f in L1_FIELDS)), n),
        "crossed_pct": _pct(crossed, len(both)), "locked_pct": _pct(locked, len(both)),
        "crossed": crossed, "locked": locked,
    }


def _mid(sample):
    bid, ask = sample.get("bid"), sample.get("ask")
    if bid is None or ask is None or bid <= 0 or ask <= 0 or bid > ask:
        return None
    return (bid + ask) / 2


def agreement(per_source: dict[str, list[dict]], start_ms: int, end_ms: int, *, step_ms: int = 1000,
              max_age_ms: int = 5000) -> dict:
    """Per second, compare each source's latest valid mid with the median mid across sources (in bps)."""
    series = {name: sorted(samples, key=lambda s: s["recv_ts_ms"]) for name, samples in per_source.items() if samples}
    if len(series) < 2:
        return {"status": "no cross-source reference (fewer than two sources returned quotes)",
                "sources": sorted(series)}
    diffs = defaultdict(list)
    cursors = dict.fromkeys(series, 0)
    latest = dict.fromkeys(series)
    points = 0
    for t in range(start_ms + step_ms, end_ms + 1, step_ms):
        mids = {}
        for name, samples in series.items():
            i = cursors[name]
            while i < len(samples) and samples[i]["recv_ts_ms"] <= t:
                latest[name] = samples[i]
                i += 1
            cursors[name] = i
            sample = latest[name]
            if sample is not None and t - sample["recv_ts_ms"] <= max_age_ms and (mid := _mid(sample)) is not None:
                mids[name] = mid
        if len(mids) < 2:
            continue
        points += 1
        reference = statistics.median(mids.values())
        for name, mid in mids.items():
            diffs[name].append(abs(mid - reference) / reference * 10_000)
    if not points:
        return {"status": "no overlapping valid quotes", "sources": sorted(series)}
    return {
        "status": "ok", "reference": "median mid of %d sources, sampled each second" % len(series), "points": points,
        "sources": {name: {"points": len(v), "abs_bps_median": _round(median(v), 2),
                           "abs_bps_p95": _round(percentile(v, 95), 2), "abs_bps_max": _round(max(v), 2)}
                    for name, v in sorted(diffs.items())},
    }


def option_coverage(contracts: list[dict]) -> dict:
    n = len(contracts)
    ages = [c["recv_ts_ms"] - c["quote_time_ms"] for c in contracts if c.get("quote_time_ms") and c.get("recv_ts_ms")]
    return {
        "contracts": n,
        "coverage_pct": {f: _pct(sum(1 for c in contracts if c.get(f) is not None), n) for f in OPTION_FIELDS},
        "quote_age_ms_median": _round(median(ages)),
        "delayed": any(bool(c.get("delayed")) or (c.get("delay") or 0) > 0 for c in contracts) if n else None,
    }


def build_result(symbols, rec: Recorder, started: int, ended: int, chains=None, *, started_iso=None) -> dict:
    window_s = max(0.001, (ended - started) / 1000)
    sources = {}
    for name, status in rec.status.items():
        per_symbol = {sym: summarize_samples(rec.samples[name].get(sym, []), window_s) for sym in symbols}
        groups = [rec.samples[name].get(sym, []) for sym in symbols]
        has_data = any(groups)
        overall = summarize_groups(groups, window_s)
        if status == "ok" and not has_data:
            status = "error" if rec.errors[name] else "no data"
        sources[name] = {
            "label": SOURCE_LABELS.get(name, name), "status": status, "detail": rec.detail[name],
            "attempts": rec.attempts[name], "successes": rec.successes[name],
            "errors": sum(rec.errors[name].values()), "error_kinds": dict(rec.errors[name]),
            "availability_pct": _pct(rec.successes[name], rec.attempts[name]),
            "symbols": per_symbol if has_data else {}, "overall": overall,
        }
    agree = {sym: agreement({n: rec.samples[n].get(sym, []) for n in rec.status}, started, ended) for sym in symbols}
    result = {
        "symbols": list(symbols), "seconds": round(window_s, 3), "started_at": started_iso,
        "sources": sources, "agreement": agree,
    }
    if chains is not None:
        result["options"] = {sym: dict(chains.get(sym, {})) for sym in symbols}
    result["verdicts"] = verdicts(result)
    return result


# --------------------------------------------------------------------------- verdicts and markdown

def _label(name):
    return SOURCE_LABELS.get(name, name)


def _fmt(value, unit=""):
    if value is None:
        return "n/a"
    if isinstance(value, float) and value.is_integer() and unit not in ("%", " bps", " Hz"):
        value = int(value)
    return f"{value}{unit}"


def _unavailable_note(sources: dict) -> str:
    missing = [f"{_label(n)}: {s['status']}" for n, s in sources.items() if s["status"] != "ok"]
    return (" Not compared: " + "; ".join(missing) + ".") if missing else ""


def _rank(sources, getter, unit, higher_better, phrase):
    measured = [(n, getter(s)) for n, s in sources.items() if s["status"] == "ok" and getter(s) is not None]
    if not measured:
        return "No source produced data for this criterion." + _unavailable_note(sources)
    ordered = sorted(measured, key=lambda x: x[1], reverse=higher_better)
    values = "; ".join(f"{_label(n)} {_fmt(v, unit)}" for n, v in ordered)
    if len(ordered) == 1:
        head = f"Only {_label(ordered[0][0])} measured ({_fmt(ordered[0][1], unit)}{phrase})."
    elif ordered[0][1] == ordered[1][1]:
        head = f"Tie between {_label(ordered[0][0])} and {_label(ordered[1][0])} ({values})."
    else:
        head = f"{_label(ordered[0][0])} is best ({values})."
    return head + _unavailable_note(sources)


def verdicts(result: dict) -> list[dict]:
    sources = result["sources"]
    o = lambda key, sub=None: (lambda s: (s["overall"].get(key) or {}).get(sub) if sub else s["overall"].get(key))
    out = [
        {"criterion": "Availability",
         "verdict": _rank(sources, lambda s: s["availability_pct"] if s["attempts"] else None, "%", True,
                          " of requests/connects succeeded")},
        {"criterion": "L1 completeness",
         "verdict": _rank(sources, o("complete_l1_pct"), "%", True, " of samples with all six L1 fields")},
        {"criterion": "Update rate", "verdict": _rank(sources, o("update_rate_hz"), " Hz", True, " per symbol")},
        {"criterion": "Inter-arrival (median)",
         "verdict": _rank(sources, o("inter_arrival_ms", "median"), " ms", False, "")},
        {"criterion": "Latency (median recv - quote time)",
         "verdict": _rank(sources, o("latency_ms", "median"), " ms", False, "; includes local/venue clock skew")},
        {"criterion": "Staleness (median quote age at sample)",
         "verdict": _rank(sources, o("staleness_ms", "median"), " ms", False, "")},
        {"criterion": "Crossed/locked quotes",
         "verdict": _rank(sources, lambda s: (None if s["overall"].get("crossed_pct") is None else
                                              round(s["overall"]["crossed_pct"] + s["overall"]["locked_pct"], 1)),
                          "%", False, " of two-sided samples")},
    ]
    agree_lines = []
    for symbol, agree in result["agreement"].items():
        if agree.get("status") != "ok":
            agree_lines.append(f"{symbol}: {agree['status']}")
            continue
        worst = max(agree["sources"].items(), key=lambda kv: kv[1]["abs_bps_median"] or 0)
        agree_lines.append(f"{symbol}: largest median deviation {_label(worst[0])} {worst[1]['abs_bps_median']} bps "
                           f"over {agree['points']} seconds")
    out.append({"criterion": "Price agreement", "verdict": "; ".join(agree_lines) + "."})
    if "options" in result:
        lines = []
        for symbol, chains in result["options"].items():
            for name, chain in chains.items():
                if chain.get("status") != "ok":
                    lines.append(f"{symbol} {_label(name)}: {chain.get('status')}")
                    continue
                cov = chain["coverage_pct"]
                greeks = [f for f in ("delta", "gamma", "theta", "vega") if (cov.get(f) or 0) > 0]
                lines.append(f"{symbol} {_label(name)}: {chain['contracts']} contracts, Greeks "
                             f"{'/'.join(greeks) if greeks else 'none'}, IV {_fmt(cov.get('imp_vol'), '%')}, "
                             f"OI {_fmt(cov.get('open_interest'), '%')}")
        out.append({"criterion": "Options data coverage", "verdict": "; ".join(lines) + "." if lines else "No chains."})
    return out


def _cell(pair):
    return f"{_fmt(pair.get('median'))} / {_fmt(pair.get('p95'))}" if pair else "n/a"


def render_markdown(result: dict) -> str:
    lines = [f"# Feed comparison: {', '.join(result['symbols'])}", "",
             f"Window {result['seconds']} s, started {result.get('started_at') or 'n/a'}. "
             "Latency and staleness compare the local receive clock with the venue quote clock, so clock skew is "
             "included. n/a means the source produced no data for that metric.", "",
             "## Sources", "", "| Source | Status | Requests/connects | OK | Errors | Availability | Detail |",
             "|---|---|---|---|---|---|---|"]
    for name, s in result["sources"].items():
        errors = ", ".join(f"{k}x{v}" for k, v in s["error_kinds"].items()) or "0"
        lines.append(f"| {s['label']} | {s['status']} | {s['attempts']} | {s['successes']} | {errors} | "
                     f"{_fmt(s['availability_pct'], '%')} | {s['detail'] or ''} |")
    lines += ["", "## Level 1 metrics", "",
              "| Symbol | Source | Samples | Updates | Updates/s | Inter-arrival ms med/p95 | Latency ms med/p95 | "
              "Staleness ms med/p95 | All L1 % | Missing fields | Crossed/locked |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    for symbol in result["symbols"]:
        for name, s in result["sources"].items():
            m = s["symbols"].get(symbol)
            if not m or not m.get("samples"):
                lines.append(f"| {symbol} | {s['label']} | 0 | n/a | n/a | n/a | n/a | n/a | n/a | n/a | "
                             f"n/a ({s['status']}) |")
                continue
            missing = ", ".join(f"{f} {100 - v:.0f}%" for f, v in m["completeness_pct"].items() if v < 100) or "none"
            lines.append(f"| {symbol} | {s['label']} | {m['samples']} | {m['updates']} | {_fmt(m['update_rate_hz'])} | "
                         f"{_cell(m['inter_arrival_ms'])} | {_cell(m['latency_ms'])} | {_cell(m['staleness_ms'])} | "
                         f"{_fmt(m['complete_l1_pct'], '%')} | {missing} | {m['crossed']}/{m['locked']} |")
    lines += ["", "## Price agreement (|mid - median mid| in bps)", "",
              "| Symbol | Source | Seconds compared | Median | p95 | Max |", "|---|---|---|---|---|---|"]
    for symbol, agree in result["agreement"].items():
        if agree.get("status") != "ok":
            lines.append(f"| {symbol} | n/a | 0 | n/a | n/a | {agree['status']} |")
            continue
        for name, a in agree["sources"].items():
            lines.append(f"| {symbol} | {_label(name)} | {a['points']} | {_fmt(a['abs_bps_median'])} | "
                         f"{_fmt(a['abs_bps_p95'])} | {_fmt(a['abs_bps_max'])} |")
    if "options" in result:
        fields = OPTION_FIELDS
        lines += ["", "## Option chain coverage (% of near-the-money contracts with the field)", "",
                  "| Symbol | Source | Status | Expiry | Contracts | " + " | ".join(fields) + " | Quote age ms (median) |",
                  "|---|---|---|---|---|" + "---|" * len(fields) + "---|"]
        for symbol, chains in result["options"].items():
            for name, c in chains.items():
                if c.get("status") != "ok":
                    lines.append(f"| {symbol} | {_label(name)} | {c.get('status')}: {c.get('detail', '')} | n/a | 0 | "
                                 + " | ".join("n/a" for _ in fields) + " | n/a |")
                    continue
                status = "ok" + (f" ({c['origin']})" if c.get("origin") else "")
                lines.append(f"| {symbol} | {_label(name)} | {status} | {c.get('expiry') or 'n/a'} | {c['contracts']} | "
                             + " | ".join(_fmt(c["coverage_pct"][f], "%") for f in fields)
                             + f" | {_fmt(c['quote_age_ms_median'])} |")
    lines += ["", "## Verdicts", ""]
    lines += [f"- **{v['criterion']}:** {v['verdict']}" for v in result["verdicts"]]
    return "\n".join(lines) + "\n"
