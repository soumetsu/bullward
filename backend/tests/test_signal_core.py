"""signal_core and bar_reads: the decision rules and bar reads PAPER and LIVE share. Frozen digests prove that moving
them out of the paper modules changed nothing. They were recorded on the code before it; a deliberate rule change
records new ones."""
import ast
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import hashlib
import json
import math
from pathlib import Path
import random
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from backend import automation_engine, bar_reads, costs, exits, indicators, paper_automation as pa, recommend, risk, signal_core, sweep
from backend.database import OBSERVATION_SCHEMA
from backend.tests.test_recommend import DbCase, sweep_result
from backend.tests.test_strategy_selection import card
from backend.timeframes import INTERVAL_MINUTES, session_bounds

STAMP = "%Y-%m-%dT%H:%M:%SZ"
# 2026-11-27 closes early (13:00 ET).
SESSIONS = [bounds for day in range(16, 31) if (bounds := session_bounds(datetime(2026, 11, day).date()))]
VARIANTS = (("ema", {"short": 3, "long": 6}), ("sma", {"short": 2, "long": 5}), ("macd", None), ("rsi", {"period": 5}),
            ("vwap", None), ("orb", {"opening_bars": 3}), ("adx", None), ("MACD+RSI", None), ("RSI+EMA+VWAP", None))


def starts(interval):
    """Every aligned candle start of the interval over SESSIONS."""
    if interval == "1d":
        return [opened for opened, _ in SESSIONS]
    step, out = timedelta(minutes=INTERVAL_MINUTES[interval]), []
    for opened, closed in SESSIONS:
        while opened < closed:
            out.append(opened)
            opened += step
    return out


STARTS = {interval: starts(interval) for interval in ("1m", "5m", "15m", "1h", "1d")}


def walk(rng, moments, price=100.0):
    """Bars with a drift that turns a few times, so strategies cross in both directions."""
    out, drift = [], rng.choice((-0.2, 0.0, 0.2))
    for moment in moments:
        if rng.random() < 0.1:
            drift = rng.choice((-0.3, -0.1, 0.1, 0.3))
        close = max(1.0, price + drift + rng.uniform(-0.25, 0.25))
        out.append({"timestamp": moment.strftime(STAMP), "open": price, "high": max(price, close) + rng.uniform(0, 0.2),
                    "low": min(price, close) - rng.uniform(0, 0.2), "close": close, "volume": float(rng.randint(100, 9000))})
        price = close
    return out


def signal_cases(count, seed=87):
    """Chains of candles through _enrich_auto: each record is the next candle's previous state."""
    rng, out = random.Random(seed), []

    def scripted(spec, bars):
        if rng.random() < 0.03:
            raise RuntimeError("broken strategy")
        return {"signal": rng.choice((-1, -1, 0, 1, 1)), "ready": rng.random() > 0.05, "votes": {}, "score": 0.0,
                "regime": rng.choice(("trend", "range", "unknown")), "reasons": ["a", "b", "c", "d"]}

    while len(out) < count:
        interval = rng.choice(("1m", "1m", "5m", "15m", "1h", "1d"))
        moments = STARTS[interval]
        last = rng.randrange(6, len(moments))
        bars = walk(rng, moments[max(0, last - rng.choice((8, 40, 90))):last + 1])
        chosen = rng.sample(VARIANTS, rng.choice((0, 1, 1, 2, 3)))
        active = [{"strategy": name, "params": params, "entry_rule": rng.choice(("state", "edge")),
                   "policy": rng.choice((None, {"interval": interval}, {"interval": "2h"}))} for name, params in chosen]
        selection = rng.choice((None, {"status": "awaiting_confirmation", "active": active})) if rng.random() < 0.06 else {
            "status": "active", "id": "s", "source": "ai", "horizon": None, "interval": interval, "active": active}
        level, options = rng.choice((None, "conservative", "balanced", "aggressive")), rng.random() < 0.4
        mixed, reviewed, real = options and rng.random() < 0.5, rng.random() < 0.3, rng.random() < 0.4
        previous = None
        for index in range(max(0, len(bars) - rng.randint(1, 5)), len(bars)):
            moment = datetime.fromisoformat(bars[index]["timestamp"])
            held = [{"id": f"p{n}", "strategy": rng.choice((None, *(name for name, _ in VARIANTS[:4]))),
                     "params": rng.choice((None, {"short": 3, "long": 6})), "profile": rng.random() < 0.4,
                     "direction": rng.choice(("long", "long", "short")), "code": "AAPL", "instrument": "stock",
                     "status": rng.choice(("open", "open", "open", "exiting")), "quantity": 5}
                    for n in range(rng.choice((0, 0, 0, 1, 2)))]
            held = [dict(p, params=p["params"] if p["strategy"] == "ema" else None) for p in held]
            if previous and rng.random() < 0.08:
                previous = dict(previous, reseed=True)
            if previous and rng.random() < 0.08:
                previous = dict(previous, interval="2h")
            facts = {"candle_timestamp": bars[index]["timestamp"], "interval": rng.choice((interval, interval, None)),
                     "account": {"shares": rng.choice((0, 0, 0, 7))}, "mixed": mixed, "signal": {"explanation": "old"}}
            snapshot = {"facts": facts, "candles": bars, "missing": ["old", "kept"]}
            stored = {}
            with patch.object(pa, "_finish_enrich", side_effect=lambda db, snap, cfg, record, crossover, **kwargs:
                              stored.update(cfg=cfg, crossover=crossover, exit_position=kwargs["exit_position"])), \
                    patch.object(indicators, "evaluate_strategy", indicators.evaluate_strategy if real else scripted):
                record, crossover, decision = pa._enrich_auto(
                    None, snapshot, {"horizon_mode": "auto", "allow_overnight": False}, selection=selection, held=held,
                    previous=previous, options=options, level=level, live=True, reviewed=reviewed, exited_at=rng.choice(
                        (None, moment - timedelta(minutes=rng.randint(-2, 6)))))
            out.append([record, crossover, decision, snapshot, stored])
            previous = json.loads(json.dumps(record))
    return out[:count]


def sizing_cases(count, seed=88):
    rng, out = random.Random(seed), []
    profiles = [profile.to_dict() for horizon in exits.HORIZONS for profile in exits.profile_grid(horizon)]
    for _ in range(count):
        bars = walk(rng, STARTS["1m"][:rng.choice((4, 15, 30, 60))], rng.choice((3.0, 40.0, 600.0)))
        price = bars[-1]["close"]
        cfg = {"risk_overrides": {key: value for key, value in {
            "risk_pct": 0.02, "max_position_pct": rng.uniform(0.05, 1), "stock_stop_atr_mult": rng.choice((0.5, 3.0, 9.0)),
            "stock_stop_pct": 0.03, "stock_slippage": 0.05, "stock_trail_atr_mult": 0.0, "atr_period": 5}.items()
            if rng.random() < 0.3}, "exit_profile": rng.choice((None, rng.choice(profiles)))}
        level = rng.choice((None, "conservative", "balanced", "aggressive"))
        facts = {"symbol": "AAPL", "close": price, "candle_timestamp": bars[rng.choice((-1, -1, -3))]["timestamp"],
                 "account": {"cash": rng.choice(("0", "150", "25000.55")), "shares": rng.choice((0, 0, 12)),
                             "value": rng.choice((None, "30000"))}, "interval": "1m"}
        if rng.random() < 0.5:
            facts["sizing_basis"] = {"equity": rng.choice((None, "9000.10", "120000")), "cash": "8000", "source": "Marks",
                                     "held": rng.choice(({}, {"AAPL": "1200.5"}))}
        if rng.random() < 0.3:
            cfg = pa._cap_live_position(cfg, level)
        snapshot = {"facts": facts, "candles": bars}
        with patch.object(costs, "fill_friction", lambda symbol, price: round(0.01 + price * 0.0002, 6)):
            quantity, entry = pa._stock_entry(snapshot, dict(cfg, allow_overnight=True), level)
            out.append([pa._stock_sizing(snapshot, cfg, level), quantity, entry if isinstance(entry, str) else
                        dict(entry, plan=entry["plan"].to_dict())])
        if quantity and "exit_state" in entry:
            filled = pa._rebase_state(entry["exit_state"], price + rng.choice((0, 0.07, -0.5)))
            out[-1].append(pa._requantify(filled, rng.randint(1, quantity)))
    return out


def exit_cases(count, seed=89):
    rng, out = random.Random(seed), []
    memory = sqlite3.connect(":memory:")
    memory.row_factory = sqlite3.Row
    memory.execute("CREATE TABLE automation_signals (run, symbol, candle, signal, signal_json)")
    params = {"short": 3, "long": 6}
    name, serialized = "ema", '{"long":6,"short":3}'
    for _ in range(count):
        horizon = rng.choice(exits.HORIZONS)
        interval = rng.choice(exits.HORIZON_INTERVALS[horizon])
        profile = replace(rng.choice(exits.profile_grid(horizon)), signal_reversal=rng.random() < 0.5,
                          regime_exit=rng.random() < 0.3, event_exit=rng.choice(exits.EVENT_MODES),
                          flatten=rng.choice(exits.FLATTEN_MODES), max_hold_bars=rng.choice((None, 1, 3, 40)),
                          scale_out=rng.choice(((), ((0.5, 0.3), (1.0, 0.3)), ((0.4, 0.5), (0.8, 0.5)))))
        opened, closed = rng.choice(SESSIONS)
        entered = opened + timedelta(minutes=rng.choice((0, 30, 170, 205, 378)), seconds=rng.choice((0, 0, 23)))
        moments = [entered.replace(second=0) + timedelta(minutes=n) for n in range(rng.choice((0, 1, 3, 12)))]
        atr, quantity = rng.choice((0.1, 0.3, 0.8)), rng.choice((1, 3, 10, 101))
        bars = [(bar, rng.random() < 0.08) for bar in walk(rng, moments)]
        state = exits.open_state(profile, "long", 100.0, quantity, atr)
        now = (moments[-1] if moments else entered) + timedelta(minutes=1, seconds=rng.choice((0, 20)),
                                                                days=rng.choice((0, 0, 0, 0, 1)))
        data = {"profile": profile.to_dict(), "state": state.to_dict(), "atr": rng.choice((atr, atr, None)),
                "interval": rng.choice((interval, interval, None)), "entry_candle": moments[0].strftime(STAMP) if moments
                else "", "cost_allowance": 0.02, "scale_out_partial": rng.choice((0, 0, 1)),
                "allow_overnight": rng.choice((True, False))}
        signal = rng.choice((-1, 0, 1))
        record = {"candle": (entered + timedelta(minutes=rng.choice((-5, 5)))).strftime(STAMP), "signal": signal,
                  "regime": rng.choice(("trend", "range")), "interval": rng.choice((interval, "2h", ""))}
        shape = rng.randrange(4)
        if shape == 1:
            record.update(states={name: signal}, regimes={name: "range"})
        elif shape > 1:
            key = signal_core.variant_state_key(record["interval"], name, serialized) if shape == 2 else json.dumps(
                (name, serialized), separators=(",", ":"))
            record.update(variant_states={key: signal}, variant_regimes={key: "range"})
        if rng.random() < 0.1:
            record["reseeded"] = True
        if rng.random() < 0.2:
            record["news_material"] = True
        memory.execute("DELETE FROM automation_signals")
        if rng.random() < 0.8:
            memory.execute("INSERT INTO automation_signals VALUES ('r','AAPL','',0,?)", (json.dumps(record),))
        row = {"run": "r", "symbol": "AAPL", "code": "AAPL", "entry_strategy": rng.choice((name, name, None)),
               "entry_params": json.dumps(params), "quantity": rng.randint(1, quantity), "high_water": 100.0,
               "last_bar": rng.choice((None, "2026-11-16T14:30:00Z")), "opened_at": entered.isoformat(),
               "exit_state": json.dumps(data), "instrument": "stock"}
        price = (bars[-1][0]["close"] if bars else 100.0) + rng.choice((0, 0, 0.6, -0.9))
        calendar = [{"symbol": "*", "start": now - timedelta(hours=1), "end": now}] if rng.random() < 0.1 else []
        with patch.object(pa, "_reader", lambda _: nullcontext(memory)), patch.object(pa, "_event_calendar", lambda: calendar), \
                patch.object(pa, "_new_bars", lambda *_: (rng.choice((None, {"price": str(price)})), bars)), \
                patch.dict("os.environ", {"INVEST_ALLOW_OVERNIGHT": "", "INVEST_DISABLE_OVERNIGHT": ""}):
            decision, *rest = pa._evaluate_profile(None, row, now)
            out.append([decision and vars(decision), *rest, pa._mandatory_exit(None, row, now)])
    memory.close()
    return out


def read_cases(count, seed=90):
    """Entry minutes, due candles and one-minute exit bars read from random prints, revisions and stored bars."""
    rng, out = random.Random(seed), []
    memory = sqlite3.connect(":memory:")
    memory.row_factory = sqlite3.Row
    for statement in OBSERVATION_SCHEMA:
        memory.execute(statement)
    memory.execute("CREATE TABLE paper_automation_jobs (book, strategy, symbol, interval, candle)")

    def tick(symbol, moment, event=None, revises=None):
        lag = rng.choice((0.1, 0.1, 0.1, 0.1, 0.1, 2, 90, 600))
        price = rng.choice((*(round(rng.uniform(99, 101), 2) for _ in range(20)), "x", None, -1, "100.5"))
        ms, received = int(moment.timestamp() * 1000), (moment + timedelta(seconds=lag)).isoformat(timespec="microseconds")
        return memory.execute("INSERT INTO observations VALUES (NULL,'webull',?,?,?,?,?,?)", (
            symbol, ms, received, json.dumps({"price": price, "time": ms, "n": rng.random()}), event, revises)).lastrowid

    for index in range(math.ceil(count / 4)):
        symbol, (opened, closed) = f"S{index}", rng.choice(SESSIONS)
        interval = rng.choice(("1m", "1m", "5m", "15m", "1h"))
        base = rng.choice((opened, opened + timedelta(minutes=rng.randint(1, 180)), closed)) - timedelta(minutes=rng.choice((8, 20, 70)))
        length = 100 if interval == "1h" else 40
        latest = base
        for n in range(rng.choice((0, 30, 150))):
            moment = base + timedelta(seconds=rng.uniform(0, length * 60))
            latest = max(latest, moment)
            event = f"{symbol}-{n}" if rng.random() < 0.3 else None
            row = tick(symbol, moment, event)
            if event and rng.random() < 0.4:
                tick(symbol, moment + timedelta(seconds=rng.choice((0, 5, 300))), event, row)
        for n in range(0, length, rng.choice((1, 7, 100))):
            minute = (base + timedelta(minutes=n)).replace(second=0)
            memory.execute("INSERT INTO webull_bars VALUES (?,?,?,?,'x',100,101,99,?,500)", (
                symbol, minute.strftime(STAMP), rng.choice(("RTH", "RTH", "PRE")),
                (minute + timedelta(minutes=rng.choice((1, 1, 9)))).isoformat(timespec="microseconds"), 100 + n / 100))
        for _ in range(4):
            now = base + timedelta(minutes=rng.randint(0, length), seconds=rng.choice((0, 2, 31, 59.5)))
            if rng.random() < 0.4:
                now = latest + timedelta(seconds=rng.choice((1, 40, 59.9, 61)))
            started = now - timedelta(minutes=rng.choice((0, 3, 4000)))
            run = {"book": "b", "strategy": "s", "interval": interval, "started_at": started.isoformat(),
                   "resumed_at": rng.choice((None, None, (now - timedelta(minutes=2)).isoformat()))}
            due = automation_engine.due_candles(memory, run, symbol, now)
            if due and rng.random() < 0.5:
                memory.execute("INSERT INTO paper_automation_jobs VALUES ('b','s',?,?,?)",
                               (symbol, interval, rng.choice(due).strftime(STAMP)))
                due = [due, automation_engine.due_candles(memory, run, symbol, now)]
            entered = now - timedelta(minutes=rng.choice((0, 1, 12, 30, 1500)), seconds=rng.choice((0, 13.25)))
            last_bar = rng.choice((None, (max(entered, now - timedelta(minutes=9))).replace(second=0).strftime(STAMP)))
            with patch.object(pa, "_reader", lambda _: nullcontext(memory)):
                trade, bars = pa._new_bars(None, {"code": symbol}, now, entered, last_bar)
            out.append([due, automation_engine._completed_minutes(memory, symbol, now - timedelta(minutes=45), now),
                        trade and dict(trade), bars])
    memory.close()
    return out[:count]


def digest(cases):
    return hashlib.sha256(json.dumps(cases, sort_keys=True, default=str).encode()).hexdigest()[:16]


class ExtractionTests(unittest.TestCase):
    """780 seeded cases covering the shared rules and the Prompt 93A signal and exit changes."""

    def test_signals(self):
        self.assertEqual(digest(signal_cases(240)), "87e650bc28e62859")

    def test_reads(self):
        self.assertEqual(digest(read_cases(240)), "70fa68859d804a24")

    def test_sizing(self):
        self.assertEqual(digest(sizing_cases(120)), "caa507291e12dbbe")

    def test_exits(self):
        self.assertEqual(digest(exit_cases(180)), "88bb7190a1078b65")


class PurityTests(unittest.TestCase):
    def imports(self, module):
        tree, found = ast.parse(Path(module.__file__).read_text(encoding="utf-8")), set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                found.update([node.module] if node.module else [alias.name for alias in node.names])
        called = {node.func.attr for node in ast.walk(tree)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
        self.assertFalse(called & {"now", "utcnow", "today", "event_state", "load_event_calendar", "risk_level"})
        return found

    def test_only_these_modules_are_imported_and_no_clock_is_read(self):
        self.assertEqual(self.imports(signal_core), {"dataclasses", "datetime", "decimal", "json", "exits",
                                                     "indicators", "risk", "signal_params", "timeframes"})
        self.assertEqual(self.imports(bar_reads), {"datetime", "itertools", "json", "math", "observations",
                                                   "signal_core", "timeframes"})

    def test_importing_them_loads_no_paper_news_model_or_broker_module(self):
        code = ("import sys, backend.bar_reads, backend.signal_core\n"
                "print(sorted(m for m in sys.modules if m.startswith('backend.')))")
        found = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, check=True,
                               cwd=Path(signal_core.__file__).parents[1])
        self.assertEqual(ast.literal_eval(found.stdout), [f"backend.{name}" for name in (
            "bar_reads", "candles", "database", "exits", "indicators", "observations", "risk", "signal_core",
            "signal_params", "timeframes")])


class LiveUseTests(unittest.TestCase):
    """What a caller other than PAPER relies on."""

    UP = {"signal": 1, "ready": True, "votes": {}, "regime": "trend"}

    def setUp(self):
        self.bars = walk(random.Random(1), STARTS["1m"][:30])
        self.candle = self.bars[-1]["timestamp"]
        self.rules = dict(bars=self.bars, candle=self.candle, interval="1m",
                          active=[{"strategy": "ema", "params": None, "entry_rule": "state"}])
        self.size = dict(bars=self.bars, candle=self.candle, close=100, equity=50_000, cash=50_000,
                         settings={"risk_pct": 0.0025, "max_position_pct": 0.1})

    def lot(self, profile, **kwargs):
        opened = SESSIONS[0][0] + timedelta(hours=1)
        return {**dict(state=exits.open_state(profile, "long", 100.0, 10, 1.0).to_dict(), profile=profile.to_dict(),
                       interval="1m", bars=[], trade=None, now=opened + timedelta(minutes=30), opened=opened, last_bar=None,
                       session_close=SESSIONS[0][1]), **kwargs}

    def test_the_first_call_only_seeds_and_the_next_candle_can_enter(self):
        with patch.object(indicators, "evaluate_strategy", return_value=self.UP):
            seeded = signal_core.evaluate_strategies(**dict(self.rules, candle=self.bars[-2]["timestamp"]))
            self.assertEqual((seeded.decision["direction"], seeded.record["reseeded"]), (None, True))
            entered = signal_core.evaluate_strategies(**self.rules, previous=seeded.record)
            self.assertEqual((entered.decision["direction"], entered.from_state), ("up", {"ema"}))
            again = signal_core.evaluate_strategies(**self.rules, previous=seeded.record, reseed=True)
            self.assertIsNone(again.decision["direction"])
            paper = signal_core.evaluate_strategies(**self.rules, first_is_edge=True)
        self.assertEqual((paper.decision["direction"], paper.from_state), ("up", frozenset()))

    def test_a_missing_or_naive_time_raises_and_never_reads_the_clock(self):
        class Kind(type(datetime)):
            def __instancecheck__(cls, value):
                return isinstance(value, datetime)

        class Clockless(datetime, metaclass=Kind):
            @classmethod
            def now(cls, tz=None):
                raise AssertionError("The core read the clock.")

        lot, naive = self.lot(exits.default_profile("scalp")), datetime(2026, 11, 16, 15, 0)
        with patch.object(risk, "datetime", Clockless), patch.object(exits, "datetime", Clockless):
            with self.assertRaisesRegex(AssertionError, "read the clock"):
                risk.to_eastern(None)
            for moment in (None, naive):
                for call in (lambda: signal_core.exit_step(**dict(lot, now=moment)),
                             lambda: signal_core.exit_step(**dict(lot, opened=moment)),
                             lambda: signal_core.candle_bounds(moment, "1m"),
                             lambda: signal_core.session_flatten_time(moment, timedelta(minutes=15))):
                    with self.assertRaisesRegex(ValueError, "with a timezone"):
                        call()
            for call in (signal_core.evaluate_strategies, signal_core.stock_sizing):
                given = self.rules if call is signal_core.evaluate_strategies else self.size
                with self.assertRaisesRegex(ValueError, "with a timezone"):
                    call(**dict(given, candle=self.candle.rstrip("Z")))
            signal_core.exit_step(**lot)
            signal_core.evaluate_strategies(**self.rules, exited_at=None)

    def test_bars_must_be_in_order_and_hold_the_candle(self):
        bars = self.bars
        same = self.candle.replace("Z", "+00:00")
        self.assertEqual(signal_core.stock_sizing(**dict(self.size, candle=same)).atr,
                         signal_core.stock_sizing(**self.size).atr)
        for call, given in ((signal_core.evaluate_strategies, self.rules), (signal_core.stock_sizing, self.size)):
            for wrong in (bars[:-1], [], bars[::-1], [*bars, bars[-1]]):
                with self.subTest(call.__name__, bars=len(wrong)), self.assertRaises(ValueError):
                    call(**dict(given, bars=wrong))
        # PAPER still evaluates the earlier bars.
        self.assertEqual(signal_core.evaluate_strategies(**dict(self.rules, bars=bars[:-1]), may_lack_candle=True)
                         .record["candle"], self.candle)

    def test_exit_bars_must_be_new_ordered_and_complete(self):
        bars = [(bar, False) for bar in walk(random.Random(4), STARTS["1m"][60:63])]
        last = STARTS["1m"][62]
        lot = self.lot(replace(exits.default_profile("scalp"), stop_atr=9.0, target_atr=9.0), bars=bars,
                       last_bar=STARTS["1m"][59].strftime(STAMP), now=last + timedelta(minutes=1))
        self.assertEqual(signal_core.exit_step(**lot).last_bar, last.strftime(STAMP))
        for change in ({"now": last + timedelta(seconds=59)}, {"last_bar": bars[0][0]["timestamp"]}, {"bars": bars[::-1]},
                       {"bars": [bars[0], *bars]}):
            with self.subTest(list(change)), self.assertRaises(ValueError):
                signal_core.exit_step(**dict(lot, **change))

    def test_sizing_needs_the_risk_percent_and_the_position_cap_as_fractions(self):
        sized = signal_core.stock_sizing(**self.size)
        self.assertGreater(sized.quantity, 0)
        self.assertLessEqual(sized.dollars_at_risk, 125)
        self.assertLessEqual(sized.notional, 5_000)
        self.assertEqual(signal_core.stock_sizing(**self.size, held_notional=5_000).quantity, 0)
        for given in ({"risk_pct": 0.01}, {"max_position_pct": 0.1}):
            with self.assertRaises(KeyError):
                signal_core.stock_sizing(**dict(self.size, settings=given))
        for given in ({"risk_pct": 1}, {"risk_pct": 0.051}, {"risk_pct": 0}, {"max_position_pct": 10}, {"max_position_pct": 0}):
            with self.subTest(given), self.assertRaisesRegex(ValueError, "fraction of equity"):
                signal_core.stock_sizing(**dict(self.size, settings={**self.size["settings"], **given}))

    def test_an_unknown_interval_and_a_missing_entry_candle_are_refused(self):
        moment = STARTS["1m"][0]
        for call in (lambda: signal_core.candle_bounds(moment, "2h"),
                     lambda: signal_core.minute_profile(exits.default_profile("scalp"), "2h"),
                     lambda: signal_core.exit_step(**self.lot(exits.default_profile("scalp"), interval=None)),
                     lambda: signal_core.evaluate_strategies(**dict(self.rules, interval="2h"), exited_at=moment)):
            with self.assertRaisesRegex(ValueError, "Unknown interval"):
                call()
        with self.assertRaisesRegex(ValueError, "outside the regular session"):
            signal_core.evaluate_strategies(**dict(self.rules, candle="2026-11-16T09:00:00Z"), may_lack_candle=True,
                                            exited_at=moment)
        with self.assertRaisesRegex(ValueError, "entry candle"):
            signal_core.entry_signal({"candle": self.candle, "signal": -1}, None, None, entry_candle=None)

    def test_the_stored_profile_is_adapted_once(self):
        profile = replace(exits.default_profile("intraday"), max_hold_bars=2, stop_atr=9.0, target_atr=9.0)
        bars = [(dict(bar, open=100, high=100.1, low=99.9, close=100), False)
                for bar in walk(random.Random(5), STARTS["1m"][60:72])]
        lot = self.lot(profile, interval="5m", now=STARTS["1m"][72])
        self.assertIsNone(signal_core.exit_step(**dict(lot, bars=bars[:9])).decision)
        step = signal_core.exit_step(**dict(lot, bars=bars))
        self.assertEqual((step.decision.reason, step.last_bar), ("max_hold", bars[9][0]["timestamp"]))

    def test_a_live_lot_flattens_at_the_time_the_caller_gives_and_never_stays_overnight(self):
        opened, closed = session_bounds(datetime(2026, 11, 27).date())          # closes at 13:00 ET
        flatten = signal_core.session_flatten_time(opened, timedelta(minutes=15))
        self.assertEqual(flatten, closed - timedelta(minutes=15))
        for moment in (opened - timedelta(seconds=1), opened + timedelta(days=1)):
            self.assertIsNone(signal_core.session_flatten_time(moment, timedelta(minutes=15)))
        swing = replace(exits.default_profile("swing"), flatten="none")
        call = self.lot(swing, interval="1d", opened=opened + timedelta(hours=1), session_close=flatten)
        self.assertIsNone(signal_core.exit_step(**dict(call, now=flatten - timedelta(seconds=1))).decision)
        self.assertEqual(signal_core.exit_step(**dict(call, now=flatten)).decision.reason, "session_flatten")
        self.assertIsNone(signal_core.exit_step(**dict(call, now=flatten), overnight=True).decision)
        later = SESSIONS[SESSIONS.index((opened, closed)) + 1][0]
        self.assertEqual(signal_core.exit_step(**dict(call, now=later, session_close=None)).decision.reason, "session_flatten")

    def test_the_paper_context_keeps_the_cost_allowance_for_a_price_exit(self):
        row = {"run": "r", "symbol": "AAPL", "entry_strategy": None, "opened_at": SESSIONS[0][0].isoformat()}
        with sqlite3.connect(":memory:") as reader:
            context = pa._profile_context(reader, row, {"cost_allowance": 0.02}, SESSIONS[0][1])
        self.assertEqual(exits.ExitContext.of(context).cost_allowance_per_unit, 0.02)


class QualifiedTests(DbCase):
    NOW = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)

    def card(self, strategy="ema_cross", *, net=250.0, **kwargs):
        built = card(strategy, **kwargs)
        built["exit_profile"] = exits.default_profile(built["horizon"]).to_dict()
        built["period"] = {"start": "2026-04-01T14:30:00Z", "end": "2026-12-15T20:59:00Z"}
        built["evidence_scope"] = {"folds": 2, "published_variant": {
            "folds": 2, "trade_folds": 2, "trades": 120, "largest_fold_share": 0.5, "net_pnl": net}}
        return built

    def ask(self, *cards, now=NOW, horizon="scalp", interval="1m", save=True, **kwargs):
        if save:
            recommend.save_sweep(self.db, sweep_result(list(cards), **kwargs))
        with recommend._connect(self.db) as connection:
            connection.row_factory = None
            self.reads = []
            connection.set_trace_callback(self.reads.append)
            return recommend.qualified(connection, "aapl", horizon, interval, now)

    def test_the_result_is_a_member_the_evaluation_takes(self):
        found = self.ask(self.card(params={"ema_cross": {"short": 8, "long": 30}}))
        self.assertTrue(found["qualified"], found["reason"])
        self.assertEqual((found["strategy"], found["params"], found["interval"], found["horizon"], found["entry_rule"],
                          found["side"]), ("ema", {"short": 8, "long": 30}, "1m", "scalp", "state", "long"))
        self.assertEqual(found["evidence_id"], "1:2026-12-15T21:00:00Z")
        self.assertEqual(found["exit_profile"], exits.default_profile("scalp").to_dict())
        numbers = found["numbers"]
        self.assertEqual((numbers["trades"], numbers["net_pnl"], numbers["age_days"]), (120, 900.0, 0.75))
        self.assertGreater(numbers["profit_factor"], 1)
        bars = walk(random.Random(3), STARTS["1m"][:40])
        result = signal_core.evaluate_strategies(bars=bars, candle=bars[-1]["timestamp"], interval="1m", active=[found])
        self.assertEqual(result.record["active"], ["ema"])
        self.assertEqual(sum("strategy_scorecards" in read for read in self.reads), 1)

    def test_published_trades_are_counted_once_and_cover_distinct_folds(self):
        for counts, eligible in (([1] * 10, False), ([50, 49], False), ([100], True),
                                 ([60, 40], True), ([70, 30, 1], True), ([101, 0, 0], False)):
            with self.subTest(counts=counts):
                tested = self.card()
                tested["evidence_scope"] = {"folds": len(counts), "published_variant": {
                    "folds": len(counts), "trades": sum(counts), "trade_folds": sum(count > 0 for count in counts),
                    "largest_fold_share": max(counts) / sum(counts), "net_pnl": 250.0}}
                result = self.ask(tested)
                self.assertEqual(result["qualified"], eligible, result.get("reasons"))
                if eligible:
                    self.assertEqual(result["numbers"]["published"]["trades"], sum(counts))
                    self.assertEqual(result["numbers"]["published"]["largest_fold_share"], max(counts) / sum(counts))
                elif sum(counts) < 100:
                    self.assertIn(f"made {sum(counts)} trades", result["reason"])
                else:
                    self.assertIn("distinct test periods", result["reason"])

    def test_each_rule_refuses_with_its_own_reason(self):
        good = self.card()
        cases = (("no scalp 5m test result", [good], {"interval": "5m"}),
                 ("Profit factor", [self.card(passed=False)], {}),
                 ("best expected from", [good], {"deflated": {0: -0.5}}),
                 ("does not beat SPY", [dict(good, spy_benchmark={"status": "ok", "beats": False})], {}),
                 ("older simulation rules", [dict(good, engine_rules=sweep.ENGINE_RULES - 1)], {}),
                 ("published settings made no money", [self.card(net=-12.5)], {}),
                 ("published settings made no money", [self.card(net=0.0)], {}),
                 ("does not say what its published settings", [dict(good, evidence_scope=None)], {}),
                 ("days old", [good], {"now": self.NOW + timedelta(days=7)}),
                 ("in the future", [good], {"now": self.NOW - timedelta(days=2)}),
                 ("tested prices end 8.0 days ago", [dict(good, period={"end": "2026-12-08T15:00:00Z"})], {}),
                 ("when its tested period ended", [dict(good, period={"end": None})], {}),
                 ("hold overnight", [self.card(horizon="swing", interval="1d")], {"horizon": "swing", "interval": "1d"}),
                 ("tested period ends in the future", [dict(good, period={"end": "2027-01-04T21:00:00Z"})], {}),
                 ("60 trades in 1 test periods", [dict(good, evidence_scope={"published_variant": {
                     "folds": 1, "trades": 60, "net_pnl": 250.0}})], {}),
                 ("selling in parts", [dict(good, exit_profile={**good["exit_profile"], "scale_out": [[0.5, 0.5]]})], {}),
                 ("cannot run live", [dict(good, exit_profile=None)], {}),
                 ("cannot run live", [dict(good, params={"short": 30, "long": 8})], {}))
        for expected, cards, kwargs in cases:
            with self.subTest(expected):
                found = self.ask(*cards, **kwargs)
                self.assertFalse(found["qualified"])
                self.assertIn(expected, " ".join(found["reasons"]))
                self.assertNotIn("strategy", found)

    def test_the_best_of_several_wins_and_a_refused_one_never_does(self):
        weaker, best = self.card("macd"), self.card("rsi")
        best["metrics"]["net_pnl"] = 5_000.0
        self.assertEqual(self.ask(weaker, best)["strategy"], "rsi")
        best["evidence_scope"]["published_variant"]["net_pnl"] = -1.0
        self.assertEqual(self.ask(weaker, best)["strategy"], "macd")

    def test_a_search_on_another_interval_raises_the_hurdle(self):
        good = self.card()
        self.assertTrue(self.ask(good)["qualified"])
        other = self.card("macd", interval="5m")
        result = sweep_result([other])
        next(iter(result["details"].values()))["searched"] = 10 ** 9
        recommend.save_sweep(self.db, result)
        self.assertIn("best expected from", self.ask(save=False)["reason"])

    def test_the_owners_bar_counts_only_where_it_is_stricter(self):
        thin = self.card()
        thin["metrics"]["trades"] = 40
        thin["evidence_scope"]["published_variant"]["folds"] = 3
        loose = {"min_trades": 10, "min_profit_factor": 1.0, "max_drawdown_pct": 50.0, "min_positive_fold_fraction": 0.0,
                 "require_net_after_tax_positive": False}
        recommend.set_gate(self.db, {"pass_bar": loose})
        found = self.ask(thin)
        self.assertEqual((found["qualified"], len(found["reasons"])), (False, 1), found["reasons"])
        self.assertIn("rades", found["reason"])
        self.assertEqual(recommend._live_gate(recommend.GateConfig(**loose)), recommend.DEFAULT_GATE)
        self.assertTrue(self.ask(self.card())["qualified"])
        recommend.set_gate(self.db, {"pass_bar": {"min_trades": 121}})
        self.assertFalse(self.ask(self.card())["qualified"])

    def test_an_unreadable_result_is_refused_and_a_readable_one_still_counts(self):
        self.ask(self.card(), self.card("macd"))
        for text, strategy, expected in (("{}", "ema_cross", "macd"), ("[]", "macd", None)):
            with recommend._connect(self.db, write=True) as connection, connection:
                connection.execute("UPDATE strategy_scorecards SET scorecard = ? WHERE strategy = ?", (text, strategy))
            found = self.ask(save=False)
            self.assertEqual(found.get("strategy"), expected)
        self.assertIn("This result cannot be read. Run a refresh.", found["reason"])

    def test_a_naive_now_is_refused(self):
        with self.assertRaisesRegex(ValueError, "timezone"):
            self.ask(self.card(), now=self.NOW.replace(tzinfo=None))
