"""Live paper verification tool (backend/live_verify.py): offline tests with fixture feeds and replay ledgers.

No network: fixture feeds drive the product's LiveFeed / WebullStreamAdapter path; replay ledgers come from the
deterministic replay harness. The conftest socket and real-data guards stay on.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

import pytest

from backend import live_verify as lv
from backend import order_hours, paper, paper_automation, replay_soak, risk, schwab, settings, venues
from backend.brokers import schwab_orders, webull_orders
from backend.observations import initialize_database, record_observation


def test_order_attempt_guard_covers_both_live_write_transports(tmp_path):
    guards = lv.Guards(tmp_path / "verify.sqlite3")
    with guards.stack():
        for writer in (schwab_orders.SchwabOrders, webull_orders.WebullOrders):
            transport = object.__new__(writer)
            with pytest.raises(PermissionError, match="blocked during verification"):
                asyncio.run(transport._send())
    assert guards.order_attempts == ["Schwab order transport", "Webull order transport"]
    assert {"WEBULL_LIVE_APP_KEY", "WEBULL_LIVE_APP_SECRET", "DEEPSEEK_API_KEY"} <= set(lv.SECRET_NAMES)


# --- helpers ------------------------------------------------------------------------------------------------

def _fixture(path: Path, *, age_ms: int, seconds: float = 12.0, step: float = 0.25, symbols=("SPY", "QQQ")) -> Path:
    quotes = []
    for index in range(int(seconds / step)):
        for symbol, base in (("SPY", 600.0), ("QQQ", 520.0)):
            if symbol in symbols:
                quotes.append({"at_s": round(index * step, 3), "symbol": symbol, "last": base + 0.01 * (index % 5),
                               "bid": base - 0.01, "ask": base + 0.01, "bid_size": 100, "ask_size": 200,
                               "age_ms": age_ms, "volume": 1_000 + index})
    path.write_text(json.dumps({"quotes": quotes, "history": {},
                                "rest": {"SPY": {"last": 600.0, "bid": 599.99, "ask": 600.01, "age_ms": age_ms}}}),
                    encoding="utf-8")
    return path


def _closed_market(monkeypatch):
    monkeypatch.setattr(lv, "market_open", lambda now: False)
    monkeypatch.setattr(lv, "session_today", lambda now: None)


def _config(tmp_path: Path, fixture: Path, **changes) -> lv.VerifyConfig:
    values = dict(symbols=("SPY", "QQQ"), minutes=0.1, allow_closed=True, fixture=fixture,
                  out=tmp_path / "out" / "report.json", pass_seconds=0.5, rest_compare_seconds=1.0, grace_seconds=20,
                  flatten_wait_seconds=6.0, tmp_root=tmp_path / "scratch", app_check=False)
    values.update(changes)
    return lv.VerifyConfig(**values)


def _replay_ledger(tmp_path: Path) -> tuple[Path, datetime]:
    db = tmp_path / "replay.sqlite3"
    result = replay_soak.run_replay(replay_soak.build_scenario("normal_trend", 1, "SPY", "scalp"), db_path=db)
    assert result.passed, result.failures
    with closing(sqlite3.connect(db)) as connection:
        last = connection.execute("SELECT max(received_at_utc) FROM observations").fetchone()[0]
    return db, datetime.fromisoformat(last) + timedelta(seconds=1)


def _audit(db: Path, now: datetime, **options) -> set[str]:
    audit = lv.LiveAudit(db, Decimal("100000"), **options)
    audit.check(replay_soak.PassContext(now, "audit", (), (), None, False))
    return {failure.name for failure in audit.failures}


def _insert_order(connection, *, request_id, side, quantity, submitted, status, symbol="SPY"):
    after = connection.execute("SELECT max(id) FROM observations").fetchone()[0]
    return connection.execute(
        """INSERT INTO paper_orders (account_id, request_id, symbol, action, side, requested_quantity, quantity,
                                     submitted_at, after_id, status)
           VALUES ('live', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (request_id, symbol, side, side, repr(quantity), quantity, submitted.isoformat(timespec="microseconds"),
         after, status)).lastrowid


# --- invariants on real engine ledgers ------------------------------------------------------------------------

def test_replay_ledger_baseline_is_clean(tmp_path):
    db, now = _replay_ledger(tmp_path)
    audit = lv.LiveAudit(db, Decimal("100000"))
    audit.final = True
    audit.check(replay_soak.PassContext(now, "audit", (), (), None, False))
    assert audit.failures == []
    # The stock entry gate (risk.STOCK_LIMITS on the newest Level 1 observation) now blocks buys on stale prints
    # before they are submitted, so the replay no longer contains buys the venue rejected as expired.
    assert audit.stale_rejected == []
    assert all(entry["sizing_ok"] for entry in audit.entries if entry["status"] == "filled")
    assert audit.passes["sizing_formula"] == 1 and audit.passes["no_entry_on_stale_quote"] == 1


def test_planted_double_sell_is_detected(tmp_path):
    db, now = _replay_ledger(tmp_path)
    baseline = _audit(db, now)
    with closing(sqlite3.connect(db)) as connection, connection:
        pid, qty = connection.execute(
            "SELECT id, quantity FROM automation_positions WHERE status='closed' AND exit_reason IS NOT NULL "
            "ORDER BY created_at LIMIT 1").fetchone()
        sold = connection.execute("SELECT quantity FROM paper_orders WHERE request_id LIKE ?",
                                  (f"exit-{pid}-%",)).fetchone()[0]
        _insert_order(connection, request_id=f"exit-{pid}-99", side="sell", quantity=sold, submitted=now,
                      status="pending")
    planted = _audit(db, now)
    assert "no_double_sell" not in baseline
    assert "no_double_sell" in planted


def test_planted_entry_after_flatten_is_detected(tmp_path):
    db, now = _replay_ledger(tmp_path)
    baseline = _audit(db, now)
    late = datetime(2026, 12, 15, 15, 57, tzinfo=lv.ET).astimezone(UTC)    # after the 15:50 ET entry cutoff
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.row_factory = sqlite3.Row
        template = dict(connection.execute("SELECT * FROM automation_positions ORDER BY created_at LIMIT 1").fetchone())
        order_id = _insert_order(connection, request_id="planted-late-entry", side="buy", quantity=1, submitted=late,
                                 status="rejected")
        template.update(id="f" * 32, entry_order=order_id, status="cancelled", quantity=0, exit_order=None,
                        exit_reason=None, opened_at=None, closed_at=None)
        columns = ", ".join(template)
        connection.execute(f"INSERT INTO automation_positions ({columns}) VALUES ({', '.join('?' * len(template))})",
                           tuple(template.values()))
    planted = _audit(db, now)
    assert "no_entry_after_flatten" not in baseline
    assert "no_entry_after_flatten" in planted


def test_planted_entry_on_stale_quote_is_detected(tmp_path):
    db, now = _replay_ledger(tmp_path)
    baseline = _audit(db, now)
    with closing(sqlite3.connect(db)) as connection, connection:
        stamps = [datetime.fromisoformat(r[0]) for r in connection.execute(
            "SELECT received_at_utc FROM observations ORDER BY received_at_utc")]
        gap_start = next(a for a, b in zip(stamps, stamps[1:]) if b - a > timedelta(minutes=6))
        _insert_order(connection, request_id="planted-stale-entry", side="buy", quantity=1,
                      submitted=gap_start + timedelta(minutes=3), status="pending")
    audit = lv.LiveAudit(db, Decimal("100000"))
    audit.check(replay_soak.PassContext(now, "audit", (), (), None, False))
    assert "no_entry_on_stale_quote" not in {f.name for f in audit.failures}    # still pending: not judged yet
    audit.final = True
    audit.check(replay_soak.PassContext(now, "final", (), (), None, False))
    assert "no_entry_on_stale_quote" not in baseline
    assert any(f.name == "no_entry_on_stale_quote" and "stale quote" in f.detail for f in audit.failures)


def test_planted_sizing_violation_and_order_attempt_are_detected(tmp_path):
    db, now = _replay_ledger(tmp_path)
    with closing(sqlite3.connect(db)) as connection, connection:
        pid, sizing = connection.execute(
            "SELECT id, sizing FROM automation_positions WHERE entry_order=1").fetchone()
        data = json.loads(sizing)
        data["risk_quantity"] += 7
        connection.execute("UPDATE automation_positions SET sizing=? WHERE id=?", (json.dumps(data), pid))
    names = _audit(db, now, order_attempts=["SchwabClient.request POST"])
    assert {"sizing_formula", "no_real_orders"} <= names


def test_sizing_formula_restatement():
    sizing = risk.size_entry(Decimal("10000"), 0.0025, 1.2, price=600, cash=Decimal("10000"), slippage=0.01,
                             max_position_pct=0.25)
    assert lv.LiveAudit.sizing_problem(sizing, sizing["quantity"]) is None
    assert sizing["risk_quantity"] == 20                     # floor(10000*0.0025 / (1.2+0.01))
    assert "order quantity" in lv.LiveAudit.sizing_problem(sizing, sizing["quantity"] + 1)


# --- candle fidelity ------------------------------------------------------------------------------------------

def _bars(start: datetime, closes, volume=1_000):
    out = []
    for index, close in enumerate(closes):
        when = start + timedelta(minutes=index)
        out.append({"datetime": int(when.timestamp() * 1000), "open": close - 0.05, "high": close + 0.10,
                    "low": close - 0.10, "close": close, "volume": volume})
    return out


def _live_from(history):
    return [{"timestamp": datetime.fromtimestamp(bar["datetime"] / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "open": bar["open"], "high": bar["high"], "low": bar["low"], "close": bar["close"],
             "volume": bar["volume"]} for bar in history]


def test_candle_fidelity_matches_within_tolerance():
    start = datetime(2026, 12, 15, 14, 31, tzinfo=UTC)
    history = _bars(start, [600 + i * 0.1 for i in range(10)])
    live = _live_from(history)
    live[3] = dict(live[3], close=live[3]["close"] + 0.02, high=live[3]["high"] - 0.03)    # inside 3 bp / 3 cents
    result = lv.compare_candles(live, history, tol_bp=3, tol_abs=0.03)
    assert result["within_tolerance"] and result["compared"] == 10
    assert result["mismatch_count"] == 0 and result["missing_count"] == 0


def test_candle_fidelity_reports_mismatches_and_missing_bars():
    start = datetime(2026, 12, 15, 14, 31, tzinfo=UTC)
    history = _bars(start, [600 + i * 0.1 for i in range(10)])
    live = _live_from(history)
    live[2] = dict(live[2], close=live[2]["close"] + 0.50)                  # beyond tolerance
    live[5] = dict(live[5], low=live[5]["low"] - 5.0)                       # gross error
    del live[8]                                                             # missing minute
    live[0] = dict(live[0], volume=5_000)                                   # volume: reported, never failed
    result = lv.compare_candles(live, history, tol_bp=3, tol_abs=0.03)
    assert not result["within_tolerance"]
    assert result["mismatch_count"] == 2 and result["gross_mismatches"] == ["2026-12-15T14:36:00Z"]
    assert result["missing_live"] == ["2026-12-15T14:39:00Z"]
    assert result["volume_outside_tolerance"][0]["minute"] == "2026-12-15T14:31:00Z"
    assert {m["minute"] for m in result["mismatches"]} == {"2026-12-15T14:33:00Z", "2026-12-15T14:36:00Z"}


def test_live_minutes_use_the_engine_candle_builder_and_day_volume(tmp_path):
    db = tmp_path / "candles.sqlite3"
    initialize_database(db)
    start = datetime(2026, 12, 15, 14, 31, tzinfo=UTC)
    prints = [(0, 600.00, 1_000), (20, 600.40, 1_100), (40, 599.90, 1_250), (59, 600.20, 1_300),
              (61, 600.20, 1_350), (90, 600.60, 1_500), (119, 600.50, 1_700)]
    for second, price, volume in prints:
        moment = start + timedelta(seconds=second)
        record_observation(db, {"id": "SPY", "price": price, "time": int(moment.timestamp() * 1000),
                                "kind": "stock_snapshot", "day_volume": volume}, moment)
    candles = lv.live_minutes(db, "SPY", start, start + timedelta(minutes=2))
    assert [(c["open"], c["high"], c["low"], c["close"]) for c in candles] == [
        (600.0, 600.4, 599.9, 600.2), (600.2, 600.6, 600.2, 600.5)]
    assert candles[0]["volume"] is None and candles[1]["volume"] == 400     # 1700 - 1300
    history = [{"datetime": int(start.timestamp() * 1000), "open": 600.0, "high": 600.4, "low": 599.9,
                "close": 600.2, "volume": 300},
               {"datetime": int((start + timedelta(minutes=1)).timestamp() * 1000), "open": 600.2, "high": 600.6,
                "low": 600.2, "close": 600.5, "volume": 400}]
    assert lv.compare_candles(candles, history, tol_bp=3, tol_abs=0.03)["within_tolerance"]


# --- end to end with a fixture feed ---------------------------------------------------------------------------

def test_allow_closed_rehearsal_report_schema(tmp_path, monkeypatch):
    _closed_market(monkeypatch)
    fixture = _fixture(tmp_path / "fixture.json", age_ms=600_000, seconds=6)
    out = tmp_path / "out" / "report.json"
    code = lv.main(["--symbols", "SPY,QQQ", "--minutes", "0.1", "--allow-closed", "--fixture", str(fixture),
                    "--out", str(out), "--pass-seconds", "0.5", "--rest-compare-seconds", "1",
                    "--tmp-dir", str(tmp_path / "scratch")])
    report = json.loads(out.read_text(encoding="utf-8"))
    assert code == 0 and report["exit_code"] == 0
    assert report["verdict"] in ("pass", "pass_with_notes")
    assert set(report) >= {"tool", "version", "verdict", "exit_code", "findings", "window", "config", "metrics"}
    assert set(report["metrics"]) >= {"quotes", "stream", "candles", "engine", "latency_ms", "invariants",
                                      "failure_handling", "safety"}
    assert all(set(f) == {"severity", "code", "message"} and f["severity"] in lv.SEVERITIES
               for f in report["findings"])
    config = report["config"]
    assert config["symbols"] == ["SPY", "QQQ"] and config["interval"] == "1m" and config["horizon"] == "scalp"
    assert config["minutes"] == 0.1 and config["engine_versions"]["tool"] == lv.VERSION
    assert config["engine_versions"]["modules"]["automation_engine"]
    # Closed market: no entries and the age gate rejected the stale quotes.
    assert report["window"]["closed_market_mode"] is True
    engine = report["metrics"]["engine"]
    assert engine["buy_orders"] == 0 and engine["final"]["equity"] == "10000"
    for symbol in ("SPY", "QQQ"):
        quotes = report["metrics"]["quotes"][symbol]
        assert quotes["stored"]["count"] > 0 and quotes["stored"]["providers"] == {"fixture": quotes["stored"]["count"]}
        assert quotes["gate"]["stale_rejections"] > 0
        assert quotes["stored"]["recv_minus_quote_time_ms"]["p50"] == pytest.approx(600_000, abs=50)
    assert report["metrics"]["quotes"]["SPY"]["rest"]["samples"] >= 1
    assert "closed_market_rehearsal" in {f["code"] for f in report["findings"]}
    assert not report["metrics"]["invariants"]["failures"]
    assert report["metrics"]["safety"]["real_order_attempts"] == []
    assert out.with_suffix(".md").read_text(encoding="utf-8").startswith("### Live paper verification")
    assert list((tmp_path / "scratch").iterdir()) == []                     # temporary ledger removed


@pytest.mark.parametrize("name, place", [("SCHWAB_LIVE_ORDERS", "process"), ("BULLWARD_LIVE_EXECUTION", "process"),
                                         ("BULLWARD_LIVE_EXECUTION", "file"), ("BULLWARD_LIVE_EXECUTION", "hidden file")])
def test_refuses_to_start_when_a_live_orders_flag_is_set(tmp_path, monkeypatch, capsys, name, place):
    """The isolated .env of the tests. An empty process value does not hide what the file says."""
    if place == "process":
        monkeypatch.setenv(name, "1")
    else:
        monkeypatch.setattr(settings, "ENV_FILE", tmp_path / "flags.env")
        settings.ENV_FILE.write_text(f"{name}=1\n", encoding="utf-8")
        monkeypatch.setenv(name, "") if place == "hidden file" else monkeypatch.delenv(name, raising=False)
    fixture = _fixture(tmp_path / "fixture.json", age_ms=0, seconds=1)
    out = tmp_path / "report.json"
    code = lv.main(["--allow-closed", "--fixture", str(fixture), "--out", str(out), "--minutes", "0.05"])
    assert code == lv.EXIT_USAGE == 2
    assert f"{name} is set" in capsys.readouterr().out
    assert not out.exists()


def test_exit_codes_for_usage_and_environment_errors(tmp_path, monkeypatch):
    fixture = _fixture(tmp_path / "fixture.json", age_ms=0, seconds=1)
    out = tmp_path / "report.json"
    sunday = datetime(2026, 12, 20, 15, 0, tzinfo=UTC)
    monkeypatch.setattr(lv, "_now", lambda: sunday)
    base = ["--fixture", str(fixture), "--out", str(out), "--minutes", "0.05"]
    assert lv.main(base) == 2                                               # market closed, no flag
    assert lv.main(base + ["--wait-for-open"]) == 2                         # closed day: nothing to wait for
    assert lv.main(base + ["--allow-closed", "--horizon", "intraday"]) == 2  # intraday profile needs 15m or 1h
    assert lv.main(["--allow-closed", "--fixture", str(tmp_path / "missing.json"), "--out", str(out)]) == 2
    monkeypatch.delenv("SCHWAB_CLIENT_ID", raising=False)
    assert lv.main(["--allow-closed", "--out", str(out), "--minutes", "0.05"]) == 2   # no Schwab authorization
    with pytest.raises(SystemExit) as error:
        lv.main(["--interval", "2m"])
    assert error.value.code == 2
    assert not out.exists()


def test_plan_start_waits_for_the_open_on_a_trading_day():
    config = lv.VerifyConfig(symbols=("SPY",), wait_for_open=True)
    before = datetime(2026, 12, 17, 13, 0, tzinfo=UTC)                     # Thursday 08:00 ET
    start, expected_open = lv.plan_start(config, before)
    assert expected_open and start == datetime(2026, 12, 17, 14, 31, tzinfo=UTC)
    during = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)
    assert lv.plan_start(config, during) == (during, True)
    with pytest.raises(lv.EnvironmentProblem):
        lv.plan_start(config, datetime(2026, 12, 25, 15, 0, tzinfo=UTC))   # Christmas: closed


def test_real_order_attempt_fails_the_run_with_exit_code_1(tmp_path, monkeypatch):
    _closed_market(monkeypatch)
    fixture = _fixture(tmp_path / "fixture.json", age_ms=600_000, seconds=4)
    config = _config(tmp_path, fixture, minutes=0.05)

    def attempt(verifier, index):
        if index == 1:
            for call in (lambda: asyncio.run(schwab.SchwabClient.request(object(), "POST", "/trader/v1/x/orders")),
                         lambda: venues.submit(verifier.db_path, "live", "SPY", False, "BUY", 1, Decimal("1"), "x")):
                with pytest.raises(PermissionError):
                    call()

    code, report = asyncio.run(lv.run_verification(config, install_signals=False, after_pass=attempt))
    assert code == 1 and report["verdict"] == "fail"
    codes = {f["code"] for f in report["findings"]}
    assert "real_order_attempt" in codes and "invariant:no_real_orders" in codes
    attempts = report["metrics"]["safety"]["real_order_attempts"]
    assert any("venues.submit" in a for a in attempts) and any("SchwabClient.request POST" in a for a in attempts)


def test_clean_shutdown_flattens_open_paper_position_and_writes_report(tmp_path, monkeypatch):
    _closed_market(monkeypatch)
    # The run uses the real clock. Local stock orders fill in regular hours only (test_order_hours), so let this one
    # fill whenever the test runs.
    monkeypatch.setattr(order_hours, "may_fill", lambda *order: True)
    fixture = _fixture(tmp_path / "fixture.json", age_ms=100, seconds=25, step=0.2, symbols=("SPY",))
    config = _config(tmp_path, fixture, symbols=("SPY",), minutes=1.0, keep_db=True)
    state = {}

    def plant_then_stop(verifier, index):
        if index == 2:
            with paper.transaction(verifier.db_path) as connection:
                run = paper_automation._run(connection, verifier.run_id)
                order = paper.submit_order(connection, "live", "SPY", "buy", "planted-entry", 5, None)
                paper_automation._insert_position(
                    connection, run, {"id": None, "symbol": "SPY"}, code="SPY", instrument="stock", venue="local",
                    quantity=5, entry_price=600.0, plan=risk.build_exit_plan(600.0, stop_distance=5.0), sizing={},
                    gates={"ok": True}, order_id=order["id"])
        if index > 2 and "stopped" not in state:
            with closing(sqlite3.connect(verifier.db_path)) as reader:
                status = reader.execute("SELECT status FROM automation_positions").fetchone()
            if status and status[0] == "open":
                state["stopped"] = index
                verifier.request_stop("signal:SIGTERM")             # from a worker thread, like a signal

    verifier = lv.LiveVerifier(config, after_pass=plant_then_stop)
    report = asyncio.run(verifier.run())
    lv.write_report(report, config.out, [])
    assert "stopped" in state and report["window"]["stopped_by"] == "signal:SIGTERM"
    assert report["window"]["actual_seconds"] < 30
    flatten = report["metrics"]["failure_handling"]["flatten_on_shutdown"]
    assert [item["result"] for item in flatten["routed"]] == ["submitted"] and flatten["still_active"] == []
    positions = report["metrics"]["engine"]["positions"]
    assert [(p["status"], p["exit_reason"]) for p in positions] == [("closed", "time_cutoff")]
    sells = [o for o in report["metrics"]["engine"]["orders"] if o["side"] == "sell"]
    assert len(sells) == 1 and sells[0]["status"] == "filled" and sells[0]["request_id"].startswith("exit-")
    assert "flattened_on_shutdown" in {f["code"] for f in report["findings"]}
    assert verifier.feeds.tasks == [] and verifier.feeds.adapter.mode == "disconnected"
    with closing(sqlite3.connect(verifier.db_path)) as reader:
        assert reader.execute("SELECT enabled FROM paper_automation_runs").fetchone()[0] == 0
        assert reader.execute("SELECT shares FROM paper_positions WHERE symbol='SPY'").fetchone()[0] == 0
    invariants = report["metrics"]["invariants"]["failures"]
    assert not [f for f in invariants if f["name"] in ("no_double_sell", "position_reconciliation",
                                                       "cash_conservation", "single_exit_in_flight")]
    assert config.out.exists() and config.out.with_suffix(".md").exists()


def test_report_redacts_secret_values(tmp_path):
    report = {"tool": "live_verify", "version": lv.VERSION, "verdict": "pass", "exit_code": 0,
              "findings": [{"severity": "info", "code": "x", "message": "token abc123secretvalue leaked"}],
              "window": {"started_at": None, "ended_at": None, "planned_minutes": 1, "actual_seconds": None,
                         "stopped_by": None, "market_open_at_start": None, "closed_market_mode": None},
              "config": {"symbols": ["SPY"], "interval": "1m", "horizon": "scalp", "strategy": "ema_cross", "short": 9,
                         "long": 21, "risk_pct": 0.0025, "mode": "fixture", "minutes": 1, "engine_versions": {}},
              "metrics": {"quotes": {}, "candles": {}, "engine": {}, "stream": None,
                          "latency_ms": {"candle_end_to_decision": {"count": 0}, "full_pass": {}},
                          "invariants": {}, "failure_handling": {}, "safety": {}}}
    json_path, md_path = lv.write_report(report, tmp_path / "r.json", ["abc123secretvalue"])
    for path in (json_path, md_path):
        text = path.read_text(encoding="utf-8")
        assert "abc123secretvalue" not in text and "[redacted]" in text


class _FakeSchwabClient:
    """Offline stand-in for schwab.SchwabClient: authorized, REST quotes and an empty minute history."""

    def __init__(self):
        self.kept = self.closed = False
        self.history_calls = []

    def state(self):
        return "ok"

    def _secrets(self):
        return ["fake-access-token-0123456789"]

    async def keep_fresh(self, stop, interval=60.0):
        self.kept = True
        await stop.wait()

    async def quotes(self, symbols):
        import time
        now = int(time.time() * 1000) - 600_000
        return {s: {"symbol": s, "last": 600.0, "bid": 599.99, "ask": 600.01, "quote_time_ms": now} for s in symbols}

    async def price_history(self, symbol, **options):
        self.history_calls.append((symbol, options))
        return []

    async def aclose(self):
        self.closed = True


def test_live_path_uses_the_product_schwab_wiring(tmp_path, monkeypatch):
    from backend import data_source, live_feed, webull
    _closed_market(monkeypatch)
    fake = _FakeSchwabClient()
    monkeypatch.setattr(schwab, "configured", lambda: True)
    monkeypatch.setattr(schwab, "get_client", lambda: fake)
    fixture = json.loads(_fixture(tmp_path / "fixture.json", age_ms=600_000, seconds=6).read_text(encoding="utf-8"))

    async def adapter(venue, **options):
        assert venue == "schwab"

        async def no_fallback(_symbols):
            return {}
        return webull.WebullStreamAdapter(live_feed.L1StreamShim(lv.FixtureTransport(fixture["quotes"])),
                                          fallback=no_fallback)

    monkeypatch.setattr(live_feed, "make_stream_adapter", adapter)
    config = lv.VerifyConfig(symbols=("SPY", "QQQ"), minutes=0.1, allow_closed=True, out=tmp_path / "live.json",
                             pass_seconds=0.5, rest_compare_seconds=1.0, grace_seconds=20, tmp_root=tmp_path / "s")
    code, report = asyncio.run(lv.run_verification(config, install_signals=False))
    assert code == 0, report["findings"]
    assert fake.kept and fake.closed and data_source.get_resolver()._loop is None
    for symbol in ("SPY", "QQQ"):
        stored = report["metrics"]["quotes"][symbol]["stored"]
        assert stored["count"] > 0 and set(stored["providers"]) == {"schwab"}
        assert report["metrics"]["quotes"][symbol]["rest"]["samples"] >= 1
    assert report["metrics"]["stream"]["venue"] == "schwab" and report["metrics"]["stream"]["connects"] == 1
    text = config.out.read_text(encoding="utf-8") + config.out.with_suffix(".md").read_text(encoding="utf-8")
    assert "fake-access-token-0123456789" not in text


def test_candle_mismatch_against_history_fails_the_run(tmp_path):
    config = _config(tmp_path, None, symbols=("SPY",))
    verifier = lv.LiveVerifier(config)
    directory = tmp_path / "ledger"
    directory.mkdir()
    verifier.db_path = verifier._setup_db(directory)
    start = (datetime.now(UTC) - timedelta(minutes=6)).replace(second=0, microsecond=0)
    closes = (600.2, 600.5, 600.1)
    for minute, close in enumerate(closes):
        for second, price in ((0, close - 0.2), (20, close + 0.2), (40, close - 0.3), (59, close)):
            moment = start + timedelta(minutes=minute, seconds=second)
            record_observation(verifier.db_path, {"id": "SPY", "price": price, "time": int(moment.timestamp() * 1000),
                                                  "kind": "stock_snapshot"}, moment)
    early = start - timedelta(seconds=30)
    record_observation(verifier.db_path, {"id": "SPY", "price": 600.0, "time": int(early.timestamp() * 1000),
                                          "kind": "stock_snapshot"}, early)
    history = [{"datetime": int((start + timedelta(minutes=m)).timestamp() * 1000), "open": c - 0.2, "high": c + 0.2,
                "low": c - 0.3, "close": c + (1.0 if m == 2 else 0.0), "volume": 900} for m, c in enumerate(closes)]

    async def fetch(symbol, start_ms, end_ms):
        return [bar for bar in history if start_ms <= bar["datetime"] < end_ms]

    verifier.feeds = lv.FeedSet(verifier.db_path, ("SPY",), None, None, history=fetch)
    verifier.window_start, verifier.window_end = start - timedelta(seconds=40), start + timedelta(minutes=3, seconds=5)
    asyncio.run(verifier._candles(lambda: 30.0))
    result = verifier.candles["SPY"]
    assert result["compared"] == 3 and result["mismatch_count"] == 1 and not result["within_tolerance"]
    report = verifier._finish()
    assert report["verdict"] == "fail" and report["exit_code"] == 1
    assert "candle_mismatch" in {f["code"] for f in report["findings"]}


# --- review fixes: honest verdicts ------------------------------------------------------------------------------

def _open_market(monkeypatch):
    now = datetime.now(UTC)
    monkeypatch.setattr(lv, "market_open", lambda moment: True)
    monkeypatch.setattr(lv, "session_today", lambda moment: (now - timedelta(hours=1), now + timedelta(hours=5)))


class _DeadTransport:
    """A stream whose every connect fails (dead feed)."""

    def __init__(self):
        self.attempts = 0

    async def connect(self):
        self.attempts += 1
        raise ConnectionError("stream refused")

    async def disconnect(self):
        return None

    async def subscribe(self, symbols):
        return None

    async def unsubscribe(self, symbols):
        return None

    async def receive(self, timeout):
        raise ConnectionError("not connected")


async def _dead_feeds(db_path, symbols):
    from backend import live_feed, webull

    async def no_fallback(_symbols):
        return {}
    adapter = webull.WebullStreamAdapter(live_feed.L1StreamShim(_DeadTransport()), fallback=no_fallback,
                                         max_backoff=0.5)
    return lv.FeedSet(db_path, symbols, adapter, "schwab", stream_wanted=True)


def _severity(report, code):
    return {f["severity"] for f in report["findings"] if f["code"] == code}


def _codes(report):
    return {f["code"] for f in report["findings"]}


def test_dead_feed_fails_an_open_market_run(tmp_path, monkeypatch):
    _open_market(monkeypatch)
    _authorized_fake_schwab(monkeypatch)
    config = _config(tmp_path, None, minutes=0.05, allow_closed=False)
    code, report = asyncio.run(lv.run_verification(config, install_signals=False, feed_factory=_dead_feeds))
    assert code == 1 and report["verdict"] == "fail"
    assert {"no_quotes", "stream_never_connected"} <= _codes(report)
    assert _severity(report, "no_quotes") == _severity(report, "stream_never_connected") == {"fail"}
    assert report["metrics"]["stream"]["connects"] == 0 and report["metrics"]["stream"]["connect_failures"] >= 1


def test_dead_feed_closed_market_rehearsal_is_inconclusive(tmp_path, monkeypatch):
    _closed_market(monkeypatch)
    _authorized_fake_schwab(monkeypatch)
    config = _config(tmp_path, None, minutes=0.05)
    code, report = asyncio.run(lv.run_verification(config, install_signals=False, feed_factory=_dead_feeds))
    assert code == lv.EXIT_INCONCLUSIVE == 2 and report["verdict"] == "inconclusive"
    assert {"feed_never_connected", "no_quotes_at_all"} <= _codes(report)
    assert _severity(report, "feed_never_connected") == _severity(report, "no_quotes_at_all") == {"inconclusive"}
    markdown = config.out.with_suffix(".md").read_text(encoding="utf-8")
    assert "**inconclusive**" in markdown and "`inconclusive` (exit 2" in markdown


def test_silent_symbol_fails_an_open_market_run(tmp_path, monkeypatch):
    _open_market(monkeypatch)
    fixture = _fixture(tmp_path / "fixture.json", age_ms=100, seconds=6, symbols=("SPY",))
    config = _config(tmp_path, fixture, minutes=0.05, allow_closed=False)
    code, report = asyncio.run(lv.run_verification(config, install_signals=False))
    assert code == 1 and report["verdict"] == "fail"
    assert any(f["code"] == "no_quotes" and f["message"].startswith("QQQ") for f in report["findings"])
    assert "stream_never_connected" not in _codes(report) and report["metrics"]["stream"]["connects"] == 1


def test_healthy_fake_open_market_run_passes(tmp_path, monkeypatch):
    _open_market(monkeypatch)
    fixture = _fixture(tmp_path / "fixture.json", age_ms=100, seconds=8)
    config = _config(tmp_path, fixture, minutes=0.05, allow_closed=False)
    code, report = asyncio.run(lv.run_verification(config, install_signals=False))
    assert (code, report["verdict"]) == (0, "pass"), report["findings"]


def _manual_verifier(tmp_path, *, start: datetime, end: datetime, fetch, minutes: int = 3):
    """A verifier with a ledger holding SPY prints over ``minutes`` minutes from ``start`` and a window [start-40 s,
    end), feeds without a stream (history only)."""
    config = _config(tmp_path, None, symbols=("SPY",))
    verifier = lv.LiveVerifier(config)
    directory = tmp_path / "ledger"
    directory.mkdir()
    verifier.db_path = verifier._setup_db(directory)
    for second in range(-30, minutes * 60, 10):
        moment = start + timedelta(seconds=second)
        record_observation(verifier.db_path, {"id": "SPY", "price": 600.0 + (second % 7) / 100,
                                              "time": int(moment.timestamp() * 1000), "kind": "stock_snapshot"}, moment)
    verifier.feeds = lv.FeedSet(verifier.db_path, ("SPY",), None, None, history=fetch)
    verifier.window_start, verifier.window_end = start - timedelta(seconds=40), end
    return verifier


def test_history_error_fails_the_run(tmp_path):
    start = (datetime.now(UTC) - timedelta(minutes=6)).replace(second=0, microsecond=0)

    async def broken(symbol, start_ms, end_ms):
        raise RuntimeError("history endpoint down")

    verifier = _manual_verifier(tmp_path, start=start, end=start + timedelta(minutes=3, seconds=5), fetch=broken)
    asyncio.run(verifier._candles(lambda: 30.0))
    report = verifier._finish()
    assert report["verdict"] == "fail" and report["exit_code"] == 1
    assert "history_error" in _codes(report) and _severity(report, "history_error") == {"fail"}


def test_no_compared_bars_over_a_full_minute_fails(tmp_path):
    start = (datetime.now(UTC) - timedelta(minutes=6)).replace(second=0, microsecond=0)

    async def empty(symbol, start_ms, end_ms):
        return []

    verifier = _manual_verifier(tmp_path, start=start, end=start + timedelta(minutes=3, seconds=5), fetch=empty)
    asyncio.run(verifier._candles(lambda: 30.0))
    assert verifier.candles["SPY"]["compared"] == 0 and not verifier.candles["SPY"]["within_tolerance"]
    report = verifier._finish()
    assert report["verdict"] == "fail" and "candles_not_compared" in _codes(report)
    assert not lv.compare_candles([], [], tol_bp=3, tol_abs=0.03)["within_tolerance"]


def test_partial_minute_window_is_not_a_false_fail(tmp_path):
    base = (datetime.now(UTC) - timedelta(minutes=6)).replace(second=0, microsecond=0)
    calls = []

    async def fetch(symbol, start_ms, end_ms):
        calls.append(symbol)
        return []

    # 00:50 -> 01:40: crosses a minute boundary but holds no full completed minute after the start.
    verifier = _manual_verifier(tmp_path, start=base + timedelta(seconds=90), end=base + timedelta(seconds=100),
                                fetch=fetch, minutes=1)
    verifier.window_start, verifier.window_end = base + timedelta(seconds=50), base + timedelta(seconds=100)
    asyncio.run(verifier._candles(lambda: 30.0))
    report = verifier._finish()
    assert calls == [] and not verifier.window_full_minute
    assert report["verdict"] != "fail", report["findings"]
    assert "candles_not_compared" not in _codes(report)


# --- review fixes: running app backend ----------------------------------------------------------------------------

def _authorized_fake_schwab(monkeypatch):
    fake = _FakeSchwabClient()
    monkeypatch.setattr(schwab, "configured", lambda: True)
    monkeypatch.setattr(schwab, "get_client", lambda: fake)
    return fake


def test_refuses_when_the_app_backend_is_running(tmp_path, monkeypatch, capsys):
    _closed_market(monkeypatch)
    _authorized_fake_schwab(monkeypatch)
    probed = []

    def probe(url):
        probed.append(url)
        return url.endswith(":8000")

    out = tmp_path / "report.json"
    code = lv.main(["--allow-closed", "--minutes", "0.05", "--out", str(out)], app_probe=probe)
    text = capsys.readouterr().out
    assert code == 2 and not out.exists()
    assert probed == ["http://127.0.0.1:8001", "http://127.0.0.1:8000"]
    assert "http://127.0.0.1:8000" in text and "INVEST_SCHWAB_STREAM=0" in text and "--allow-app-running" in text
    probed.clear()
    code = lv.main(["--allow-closed", "--minutes", "0.05", "--out", str(out), "--app-url", "http://127.0.0.1:9123"],
                   app_probe=lambda url: probed.append(url) or True)
    assert code == 2 and not out.exists() and probed == ["http://127.0.0.1:9123"]
    assert "http://127.0.0.1:9123" in capsys.readouterr().out


def test_allow_app_running_warns_and_no_app_check_skips_the_probe(tmp_path, monkeypatch, capsys):
    _closed_market(monkeypatch)
    _authorized_fake_schwab(monkeypatch)
    fixture = json.loads(_fixture(tmp_path / "fixture.json", age_ms=600_000, seconds=6).read_text(encoding="utf-8"))

    async def feeds(db_path, symbols):
        return lv.fixture_feedset(db_path, symbols, fixture)

    out = tmp_path / "report.json"
    code = lv.main(["--allow-closed", "--minutes", "0.05", "--out", str(out), "--allow-app-running",
                    "--tmp-dir", str(tmp_path / "s")], app_probe=lambda url: True, feed_factory=feeds)
    text = capsys.readouterr().out
    report = json.loads(out.read_text(encoding="utf-8"))
    assert code == 0 and "WARNING: a Bullward backend is running at http://127.0.0.1:8001" in text
    assert "app_running" in _codes(report) and report["verdict"] == "pass_with_notes"

    def never(url):
        raise AssertionError("probe must not run with --no-app-check")

    assert lv.main(["--allow-closed", "--minutes", "0.05", "--out", str(out), "--no-app-check",
                    "--tmp-dir", str(tmp_path / "s")], app_probe=never, feed_factory=feeds) == 0
    assert "app_check" in lv.build_parser().format_help().replace("-", "_") or "--no-app-check" in \
        lv.build_parser().format_help()
    assert "INVEST_SCHWAB_STREAM=0" in lv.build_parser().format_help()


def test_default_app_probe_never_raises():
    assert lv.app_health("http://127.0.0.1:9", timeout=0.2) is False


# --- review fixes: real database guard ----------------------------------------------------------------------------

def test_real_database_guard_resolves_relative_paths_and_uris(tmp_path, monkeypatch):
    guards = lv.Guards(tmp_path / "temp.sqlite3")
    real = lv.DEFAULT_DB_PATH
    monkeypatch.chdir(real.parent.parent)                                   # backend/
    with guards.stack({}):
        for attempt in (lambda: sqlite3.connect(f"data/{real.name}"),
                        lambda: sqlite3.connect(f"file:{real}?mode=ro", uri=True),
                        lambda: sqlite3.connect(f"file:data/{real.name}?mode=ro", uri=True),
                        lambda: sqlite3.connect(Path("data") / "other.sqlite3")):
            with pytest.raises(PermissionError):
                attempt()
        with closing(sqlite3.connect(tmp_path / "temp.sqlite3")) as safe:
            assert safe.execute("SELECT 1").fetchone() == (1,)
        with closing(sqlite3.connect(":memory:")) as memory:
            assert memory.execute("SELECT 2").fetchone() == (2,)
        with closing(sqlite3.connect("file:scratch?mode=memory", uri=True)) as memory:
            assert memory.execute("SELECT 3").fetchone() == (3,)
    assert len(guards.real_db_attempts) == 4
    assert lv.sqlite_target(f"file:{tmp_path}/x.sqlite3?mode=ro") == (tmp_path / "x.sqlite3").resolve()


# --- review fixes: redaction ---------------------------------------------------------------------------------------

def test_tokens_are_redacted_in_stdout_logs_and_reports(tmp_path, monkeypatch, capsys, caplog):
    import logging
    _closed_market(monkeypatch)
    monkeypatch.setenv("SCHWAB_CLIENT_SECRET", "ClientSecretValue42xyz")
    caplog.set_level(logging.WARNING)
    fixture = _fixture(tmp_path / "fixture.json", age_ms=600_000, seconds=6)
    leaks = ("AbCdEf0123456789xyzTOKEN", "ClientSecretValue42xyz", "Zz9Yy8Xx7Ww6Vv5",
             "I0.b2F1dGgyLmJkYy5zY2h3YWIuY29tLkFCQ2RlZjEyMzQ1Njc4OTA@")

    def explode(verifier, index):
        raise RuntimeError(f"Schwab said Authorization: Bearer {leaks[0]} with secret {leaks[1]} "
                           f"refresh_token={leaks[2]} raw {leaks[3]}")

    out = tmp_path / "out" / "report.json"
    code = lv.main(["--allow-closed", "--fixture", str(fixture), "--minutes", "0.05", "--out", str(out),
                    "--tmp-dir", str(tmp_path / "s")], after_pass=explode)
    captured = capsys.readouterr()
    texts = {"stdout": captured.out, "stderr": captured.err, "log": caplog.text,
             "json": out.read_text(encoding="utf-8"), "md": out.with_suffix(".md").read_text(encoding="utf-8")}
    assert code == 1 and "unhandled_exception" in captured.out
    assert "Traceback" in caplog.text and "[redacted]" in caplog.text
    for name, text in texts.items():
        for leak in leaks:
            assert leak not in text, (name, leak)


# --- review fixes: second signal ------------------------------------------------------------------------------------

@pytest.mark.timeout(60)
def test_second_signal_aborts_a_hung_finalization(tmp_path, monkeypatch):
    import threading
    import time as time_
    _closed_market(monkeypatch)
    _authorized_fake_schwab(monkeypatch)
    fixture = json.loads(_fixture(tmp_path / "fixture.json", age_ms=600_000, seconds=20).read_text(encoding="utf-8"))
    hung = []

    async def feeds(db_path, symbols):
        feed_set = lv.fixture_feedset(db_path, symbols, fixture)

        async def hang(symbol, start_ms, end_ms):
            hung.append(symbol)
            await asyncio.Event().wait()
        feed_set.history = hang
        return feed_set

    def signals(verifier, index):
        if index == 1:
            verifier.window_start -= timedelta(minutes=2)                   # a full minute: history is fetched
            verifier.request_stop("signal:SIGINT")
            threading.Timer(1.5, verifier.request_stop, args=("signal:SIGINT",)).start()

    config = _config(tmp_path, None, minutes=1.0, grace_seconds=40)
    started = time_.monotonic()
    code, report = asyncio.run(lv.run_verification(config, install_signals=False, feed_factory=feeds,
                                                   after_pass=signals))
    assert time_.monotonic() - started < 12
    assert hung and (code, report["verdict"]) == (2, "inconclusive")
    assert "aborted" in _codes(report) and report["window"]["stopped_by"] == "signal:SIGINT"
    assert config.out.exists()
