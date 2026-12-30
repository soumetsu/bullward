"""Tier-2 AI provider router: DeepSeek for cheap, frequent calls, OpenAI as fallback (Prompt 78).

Tier 2 only. Nothing here may run in the Tier-1 per-tick loop. Routed calls can only veto, rank or explain;
the decision step that can lead to an order, the strategy recommender and the Analyzer stay on OpenAI and do
not pass through here (``strategy_pick`` defaults to OpenAI for Task E).

``ask_json(task, ...)`` sends one structured request to the task's provider and, when that provider fails
(no balance, auth, rate limit, server error, timeout or invalid output), to its fallback. It never raises for
provider or network errors. ``route(task, attempt)`` is the same machinery for callers that drive their own
request, such as the chart agent's tool loop.

Safety rails:
- A circuit breaker per provider. 401/403 and 402 (insufficient balance) open it for ``LONG_OPEN`` seconds;
  429, 5xx, timeouts and network errors open it with a short backoff that doubles. While open, the provider is
  skipped without a call. After a DeepSeek 402 it is retried only after ``/user/balance`` shows ``is_available``.
- A daily spend cap (estimated from returned token usage). At the cap every routed call resolves to ``none``
  (the caller's deterministic path) and the event is logged.
- Payloads are scrubbed: keys naming accounts, profiles, books, emails, keys, secrets, tokens or passwords are
  dropped, email addresses and configured secret values are redacted, before anything leaves the process.
- Keys come from ``backend.settings.setting`` and never appear in results, errors, logs or the database.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Awaitable, Callable
from uuid import uuid4

import httpx2 as httpx  # declared in requirements.txt; same API as httpx
from pydantic import BaseModel, ValidationError

from .brokers.redaction import (  # noqa: F401 - shared with the brokerage adapters; the unused names stay importable here
    _CREDENTIAL, _EMAIL, _LABELED_ID, _UUID, SECRET_SETTINGS, _secret_values, redact_known, redact_number, redact_personal,
)
from .settings import setting

log = logging.getLogger(__name__)

DEEPSEEK = "deepseek"
OPENAI = "openai"
NONE = "none"
PROVIDERS = (DEEPSEEK, OPENAI)
FALLBACKS = (DEEPSEEK, OPENAI, NONE)
LABELS = {DEEPSEEK: "DeepSeek", OPENAI: "OpenAI", NONE: "None (deterministic)"}

DEEPSEEK_BASE_URL = "https://api.deepseek.com"
KEY_NAMES = {DEEPSEEK: ("DEEPSEEK_API_KEY",), OPENAI: ("OPENAI_API_KEY", "OPEN_API_KEY")}
FAST_MODEL_SETTING = "BULLWARD_DEEPSEEK_MODEL_FAST"
PRO_MODEL_SETTING = "BULLWARD_DEEPSEEK_MODEL_PRO"
DEFAULT_FAST_MODEL = "deepseek-flash"
DEFAULT_PRO_MODEL = "deepseek-v4-pro"

CAP_SETTING = "BULLWARD_AI_DAILY_CAP_USD"
DEFAULT_DAILY_CAP_USD = 5.0
MAX_DAILY_CAP_USD = 1000.0
PRICES_SETTING = "BULLWARD_AI_PRICES"
# ESTIMATES ONLY. USD per one million tokens as (input, output). These drive the daily spend cap, not billing.
# Caps reserve peak rates. Holiday discounts are charged conservatively at the weekday rate.
DEEPSEEK_OFF_PEAK = {
    "deepseek-flash": (0.15, 0.60),
    "deepseek-v4-pro": (0.66, 1.98),
}
DEFAULT_PRICES = {
    "deepseek-flash": (0.30, 1.20),
    "deepseek-v4-pro": (1.32, 3.96),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-6-luna": (2.50, 10.00),
}
UNKNOWN_MODEL_PRICE = (2.50, 10.00)  # deliberately conservative for any model missing from the table

LONG_OPEN = 1800.0          # seconds: auth failures and insufficient balance
SHORT_OPEN = 15.0           # first short backoff; doubles per consecutive failure
SHORT_OPEN_MAX = 600.0
HEALTH_TTL = 60.0
HEALTH_TIMEOUT = httpx.Timeout(6.0, connect=3.0)
GLOBAL_ROW = "*"

def _decision_model() -> str:
    from .decisions import MODEL
    return MODEL


def _reasoning_model() -> str:
    return setting("BULLWARD_REASONING_MODEL") or _decision_model()


def _picker_model() -> str:
    # Prompt 87 (AC-5): the model the Analyzer will actually call (explicit setting, else the recently discovered
    # one, else the default), so the spend reservation and ledger price the same model. Never touches the network.
    from .strategy_picker import current_model
    return current_model()


@dataclass(frozen=True)
class TaskSpec:
    name: str
    label: str
    provider: str                 # default primary provider
    fallback: str                 # default fallback: deepseek, openai or none (the caller's deterministic path)
    timeout: float                # seconds per provider attempt
    max_tokens: int               # output-token limit per request
    deepseek_tier: str            # "fast" or "pro"
    openai_model: str | Callable[[], str]   # what the task used on OpenAI before routing

    def model(self, provider: str) -> str | None:
        if provider == DEEPSEEK:
            if self.deepseek_tier == "pro":
                return setting(PRO_MODEL_SETTING) or DEFAULT_PRO_MODEL
            return setting(FAST_MODEL_SETTING) or DEFAULT_FAST_MODEL
        if provider == OPENAI:
            return self.openai_model() if callable(self.openai_model) else self.openai_model
        return None


TASKS: dict[str, TaskSpec] = {
    "scanner_screen": TaskSpec("scanner_screen", "Scanner pre-screen", DEEPSEEK, OPENAI, 15.0, 300, "fast",
                               "gpt-4.1-mini"),
    "news_relevance": TaskSpec("news_relevance", "News relevance check", DEEPSEEK, OPENAI, 15.0, 150, "fast",
                               _decision_model),
    "held_news": TaskSpec("held_news", "Held-position news watch", DEEPSEEK, OPENAI, 15.0, 150, "fast",
                          _decision_model),
    "chat_agent": TaskSpec("chat_agent", "Chat agent (typed)", DEEPSEEK, OPENAI, 25.0, 450, "fast",
                           "gpt-4.1-mini"),
    "strategy_check": TaskSpec("strategy_check", "Strategy check", DEEPSEEK, OPENAI, 30.0, 1800, "fast",
                               "gpt-4.1-mini"),
    "strategy_pick": TaskSpec("strategy_pick", "Strategy pick", OPENAI, DEEPSEEK, 90.0, 6000, "pro",
                              _reasoning_model),
    "rapid_scan": TaskSpec("rapid_scan", "Watchlist scanner", DEEPSEEK, NONE, 20.0, 2000, "fast",
                           "gpt-4.1-mini"),
    "profit_target": TaskSpec("profit_target", "Profit-target advisor", OPENAI, NONE, 15.0, 250, "fast",
                              "gpt-4.1-mini"),
    # Prompt 87 (H7): these keep their own OpenAI clients but reserve and record spend here, under the daily cap.
    "trade_review": TaskSpec("trade_review", "Trade reviewer (order path)", OPENAI, NONE, 25.0, 2000, "fast",
                             _decision_model),
    "analyzer": TaskSpec("analyzer", "Trade Analyzer review", OPENAI, NONE, 45.0, 4000, "fast", _picker_model),
    # Prompt 96 (owner decision 2026-12-20): OpenAI writes the daily review and lessons of a paper run, DeepSeek a
    # separate short UI summary. Out of band after the close; neither can change a setting or reach an order.
    "performance_review": TaskSpec("performance_review", "Daily automation review", OPENAI, NONE, 60.0, 1500, "fast",
                                   _decision_model),
    "performance_summary": TaskSpec("performance_summary", "Daily automation summary", DEEPSEEK, NONE, 20.0, 160,
                                    "fast", "gpt-4.1-mini"),
    # Prompt 98: Causal Automation Testing Lab (PAPER historical simulation only, never live).
    "sim_strategy_check": TaskSpec("sim_strategy_check", "Causal lab strategy triage", DEEPSEEK, NONE, 20.0, 400,
                                   "fast", "gpt-4.1-mini"),
    "sim_trade_review": TaskSpec("sim_trade_review", "Causal lab trade review", OPENAI, NONE, 25.0, 500, "fast",
                                 "gpt-4.1-mini"),
    # Prompt 100: Multi-Asset PAPER automation Tier-2 tasks (DeepSeek cheap triage, OpenAI order-path review).
    "ma_event_triage": TaskSpec("ma_event_triage", "Multi-asset event rule/news triage", DEEPSEEK, NONE, 20.0, 350,
                                "fast", "gpt-4.1-mini"),
    "ma_macro_regime": TaskSpec("ma_macro_regime", "Multi-asset macro/FX regime check", DEEPSEEK, NONE, 20.0, 350,
                                "fast", "gpt-4.1-mini"),
    "ma_trade_review": TaskSpec("ma_trade_review", "Multi-asset trade & odds review", OPENAI, NONE, 25.0, 600, "fast",
                                _decision_model),
    "ma_daily_review": TaskSpec("ma_daily_review", "Multi-asset daily review", OPENAI, NONE, 45.0, 1200, "fast",
                                _decision_model),
    "ma_daily_summary": TaskSpec("ma_daily_summary", "Multi-asset daily summary", DEEPSEEK, NONE, 20.0, 180, "fast",
                                 "gpt-4.1-mini"),
}
# Tasks whose provider and fallback are fixed by owner rule (AGENTS.md): the settings panel cannot move them.
LOCKED_TASKS = {
    "rapid_scan": (DEEPSEEK, NONE), "profit_target": (OPENAI, NONE),
    "trade_review": (OPENAI, NONE), "analyzer": (OPENAI, NONE),
    "performance_review": (OPENAI, NONE), "performance_summary": (DEEPSEEK, NONE),
    "sim_strategy_check": (DEEPSEEK, NONE), "sim_trade_review": (OPENAI, NONE),
    "ma_event_triage": (DEEPSEEK, NONE), "ma_macro_regime": (DEEPSEEK, NONE),
    "ma_trade_review": (OPENAI, NONE), "ma_daily_review": (OPENAI, NONE),
    "ma_daily_summary": (DEEPSEEK, NONE),
}


@dataclass(frozen=True)
class AIResult:
    output: BaseModel | None   # validated instance of `schema`; None when every route failed
    provider: str              # "deepseek" | "openai" | "none"
    model: str | None
    fallback: bool             # True when the primary route failed and another answered
    error: str | None          # short, secret-free reason when output is None
    est_cost_usd: float
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


class SpendCapReached(Exception):
    """A metered call was skipped: the daily AI spend cap is reached (or reserved by in-flight requests)."""


class ProviderError(Exception):
    """A classified, secret-free provider failure. ``kind`` decides the breaker action."""

    def __init__(self, kind: str, usage: Usage | None = None, retry_after: float | None = None):
        super().__init__(kind)
        self.kind = kind
        self.usage = usage
        self.retry_after = retry_after   # seconds the provider asked us to wait (429 Retry-After), when known


LONG_KINDS = ("auth", "balance")
SHORT_KINDS = ("rate_limit", "server", "timeout", "network", "bad_request")


# --------------------------------------------------------------------------- privacy

_SENSITIVE_EXACT = {
    "accountid", "accountnumber", "accountno", "accounthash", "brokeraccount", "profileid", "bookid", "email",
    "emailaddress", "login", "username", "apikey", "appkey", "secret", "token", "password", "authorization",
    "clientid", "clientsecret", "cookie", "sessionid",
}
_SENSITIVE_SUFFIX = ("accountid", "accountnumber", "accounthash", "profileid", "bookid", "email", "apikey",
                     "secret", "token", "password")
# Generic names that hold an identifier when their value is a scalar ({"book": "<uuid>"}); a nested object under
# them ({"account": {"shares": 3}}) is kept and scrubbed, minus its own "id".
_ID_HOLDERS = {"account", "profile", "book", "portfolio", "user", "broker"}
_OPAQUE = re.compile(
    r"\b(?:(?:sk|pk|api|token|acct|acc|session|bearer)[_-][a-z0-9_-]{4,}|"
    r"(?=[\w-]{8,}\b)[\w-]*\d[\w-]*|[A-Za-z0-9+/]{28,}={1,2})\b", re.IGNORECASE
)
def _flat(key) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _sensitive_key(key, value=None, parent: str = "") -> bool:
    flat = _flat(key)
    if flat in _SENSITIVE_EXACT or flat.endswith(_SENSITIVE_SUFFIX):
        return True
    if flat in _ID_HOLDERS and not isinstance(value, (dict, list, tuple)):
        return True
    return flat in ("id", "ids") or flat.endswith(("runid", "portfolioid", "decisionid", "snapshotid"))


def scrub_text(text: str, secrets: list[str] | None = None) -> str:
    for secret in secrets if secrets is not None else _secret_values():
        text = text.replace(secret, "[redacted]")
    text = redact_known(text)
    return _OPAQUE.sub("[redacted]", _LABELED_ID.sub("[redacted]", _UUID.sub("[redacted]", _EMAIL.sub("[email]", text))))


def outbound(value, secrets: list[str] | None = None, _parent: str = ""):
    """Prompt 87 (AC-4): copy of a payload for a custom provider transport (the trade reviewer, the Analyzer).
    Keys naming accounts, profiles, books, emails, IDs or secrets are dropped as in ``scrub``; free text keeps its
    numbers and times but loses emails, UUIDs and labeled identifiers."""
    secrets = _secret_values() if secrets is None else secrets
    if isinstance(value, dict):
        return {redact_known(key) if isinstance(key, str) else redact_number(key): outbound(item, secrets, _flat(key))
                for key, item in value.items()
                if not _sensitive_key(key, item, _parent)}
    if isinstance(value, (list, tuple)):
        return [outbound(item, secrets, _parent) for item in value]
    if isinstance(value, str):
        return redact_personal(value, secrets)
    return redact_number(value)


def scrub(value, secrets: list[str] | None = None, _parent: str = ""):
    """Copy of a JSON-like payload without account/profile/book IDs, emails or secrets."""
    secrets = _secret_values() if secrets is None else secrets
    if isinstance(value, dict):
        return {redact_known(key) if isinstance(key, str) else redact_number(key): scrub(item, secrets, _flat(key))
                for key, item in value.items()
                if not _sensitive_key(key, item, _parent)}
    if isinstance(value, (list, tuple)):
        return [scrub(item, secrets, _parent) for item in value]
    if isinstance(value, str):
        return scrub_text(value, secrets)
    return redact_number(value)


_DEEPSEEK_FIELDS = {
    "scanner_screen": {"symbol", "interval", "close", "signals", "risk_level", "position_shares", "news"},
    "news_relevance": {"symbol", "interval", "signal", "position", "headlines"},
    "held_news": {"symbol", "side", "horizon", "interval", "headlines"},
    "strategy_check": {"symbol", "interval", "horizon", "as_of", "features", "candidates", "pass_bar",
                       "tax_rate", "news", "scanner", "owner_focus", "category", "in_position", "horizon_summary"},
    "strategy_pick": {"symbol", "interval", "horizon", "regime", "catalyst", "max_strategies", "current_active",
                      "shortlist", "owner_focus", "category", "in_position"},
    "rapid_scan": {"tickers"},
    "profit_target": {"symbol", "horizon", "instrument", "side", "entry_price", "current_price", "current_target",
                      "initial_target", "stop_loss", "atr", "r_multiple_open", "regime", "bars_held",
                      "spread_pct", "minutes_to_cutoff", "adjustments_used", "max_adjustments"},
    "chat_agent": {"question", "symbol"},
    "performance_summary": {"strategy", "day", "results"},
    "sim_strategy_check": {"moment", "market"},
    "sim_trade_review": {"moment", "asset", "sector", "playbook", "side", "signal_strength", "features", "session_regime", "session_risk_tone"},
    "ma_event_triage": {"symbol", "venue", "category", "mark", "bid", "ask", "volume_24h", "close_time", "resolution_source", "resolution_rules"},
    "ma_macro_regime": {"spread_2s10s", "inverted", "macro"},
    "ma_trade_review": {"asset_class", "symbol", "strategy", "side", "reason", "mark", "stop_loss", "take_profit", "meta"},
    "ma_daily_review": {"asset_class", "account", "card"},
    "ma_daily_summary": {"asset_class", "day", "results"},
}
_SIM_MARKET_FIELDS = {"benchmark_recent_return_pct", "open_positions", "equity_vs_start_pct"}
_SIM_FEATURE_FIELDS = {"atr_pct", "recent_5bar_return_pct", "bar_range_vs_atr", "open_positions", "target_weight"}
# Prompt 96: the daily headline's nested facts, by name (rates, counts and percentages only).
_PERFORMANCE_FIELDS = {
    "day": {"session", "return_pct", "spy_return_pct", "closed_trades", "wins", "losses", "loss_limit_hit"},
    "results": {"win_rate", "profit_factor", "expectancy_r"},
}
_ROW_FIELDS = {"symbol", "change_pct", "gap_pct", "relative_volume", "atr_pct", "rsi", "trend", "signals",
               "breakout", "relative_strength_pct", "spread_pct", "score", "news"}
SCANNER_STATS = {"change_pct", "gap_pct", "relative_volume", "atr_pct", "rsi", "relative_strength_pct", "spread_pct"}
_SELECTION_FIELDS = {
    "features": {"bars", "sessions", "total_return_pct", "bar_return_std_pct", "return_autocorrelation_lag1",
                 "median_atr_pct", "mean_bar_range_pct", "trend_regime_share", "last_regime", "volume_coverage",
                 "session_returns_pct", "volatility_jump"},
    "scorecard": {"passed", "interval", "trades", "net_after_tax", "profit_factor", "max_drawdown_pct", "expectancy",
                  "folds_positive", "folds_total", "failing_checks", "generated_at", "auto_eligible", "evidence",
                  "evidence_warnings"},
    "news": {"material", "category", "summary"},
    "pass_bar": {"min_profit_factor", "max_drawdown_pct", "min_trades", "min_positive_fold_fraction",
                 "require_net_after_tax_positive"},
    "scanner": SCANNER_STATS,
    "horizon_summary": {"eligible", "passing", "total", "best_interval", "best_strategy", "best_expectancy",
                        "return_per_session_pct"},
}
_SUMMARY_HORIZONS = ("scalp", "intraday", "swing")


def _selection_fields(data, fields):
    return {key: value for key, value in data.items() if key in fields and (
        value is None or isinstance(value, (str, int, float, bool))
        or isinstance(value, list) and key in {"failing_checks", "session_returns_pct", "evidence_warnings"}
        and all(isinstance(item, (str, int, float)) for item in value)
    )}


def deepseek_payload(task, payload):
    clean = {}
    for key in _DEEPSEEK_FIELDS[task] & payload.keys():
        value = payload[key]
        if value is None or isinstance(value, (str, int, float, bool)):
            clean[key] = value
        elif key == "signals" and isinstance(value, dict):
            from .paper_automation import runnable_strategies
            names = set(runnable_strategies()) | {"indicator", "sma"}
            clean[key] = {name: signal for name, signal in value.items()
                          if name in names and signal in ("up", "down")}
        elif key == "tickers" and isinstance(value, list):
            clean[key] = [{field: item for field, item in row.items()
                           if field in _ROW_FIELDS and (item is None or isinstance(item, (str, int, float, bool)))}
                          for row in value[:15] if isinstance(row, dict)]
        elif task == "performance_summary" and key in _PERFORMANCE_FIELDS and isinstance(value, dict):
            clean[key] = {name: item for name, item in value.items() if name in _PERFORMANCE_FIELDS[key]
                          and (item is None or isinstance(item, (str, int, float, bool)))}
        elif task == "sim_strategy_check" and key == "market" and isinstance(value, dict):
            clean[key] = {name: item for name, item in value.items() if name in _SIM_MARKET_FIELDS
                          and (item is None or isinstance(item, (int, float, bool)))}
        elif task == "sim_trade_review" and key == "features" and isinstance(value, dict):
            clean[key] = {name: item for name, item in value.items() if name in _SIM_FEATURE_FIELDS
                          and (item is None or isinstance(item, (int, float, bool)))}
        elif task in ("ma_trade_review", "ma_daily_review", "ma_daily_summary") and key in ("meta", "account", "card", "day", "results") and isinstance(value, dict):
            clean[key] = {name: item for name, item in value.items()
                          if isinstance(name, str) and not _sensitive_key(name, item, key)
                          and (item is None or isinstance(item, (str, int, float, bool)))}
        elif task == "ma_macro_regime" and key == "macro" and isinstance(value, list):
            clean[key] = [{f: row[f] for f in ("series", "label", "value", "change", "unit") if f in row
                           and (row[f] is None or isinstance(row[f], (str, int, float, bool)))}
                          for row in value[:12] if isinstance(row, dict)]
        elif task in ("strategy_check", "strategy_pick"):
            if key == "horizon_summary" and isinstance(value, dict):
                clean[key] = {name: _selection_fields(value[name], _SELECTION_FIELDS[key])
                              for name in _SUMMARY_HORIZONS if isinstance(value.get(name), dict)}
            elif key in _SELECTION_FIELDS and isinstance(value, dict):
                clean[key] = _selection_fields(value, _SELECTION_FIELDS[key])
            elif key == "current_active" and isinstance(value, list):
                clean[key] = [item for item in value if isinstance(item, str)]
            elif key in ("candidates", "shortlist") and isinstance(value, list):
                clean[key] = []
                for item in value:
                    if not isinstance(item, dict):
                        continue
                    candidate = _selection_fields(item, {"strategy", "label", "kind", "group", "fit", "reason",
                                                         "scorecard"})
                    if isinstance(item.get("scorecard"), dict):
                        candidate["scorecard"] = _selection_fields(item["scorecard"], _SELECTION_FIELDS["scorecard"])
                    if isinstance(item.get("params"), dict):
                        candidate["params"] = {name: val for name, val in item["params"].items()
                                               if isinstance(val, (int, float, bool))}
                    if isinstance(item.get("live"), dict):
                        candidate["live"] = _selection_fields(item["live"], {"exits", "net", "stop_streak", "forced_out"})
                    clean[key].append(candidate)
    return clean


# --------------------------------------------------------------------------- prices and cost

def prices(*, at: datetime | None = None) -> dict[str, tuple[float, float]]:
    table = dict(DEFAULT_PRICES)
    if at is not None and (at.weekday() >= 5 or at.hour not in (1, 2, 3, 6, 7, 8, 9)):
        table.update(DEEPSEEK_OFF_PEAK)
    raw = setting(PRICES_SETTING)
    if raw:
        try:
            for model, pair in json.loads(raw).items():
                inp, out = (float(pair[0]), float(pair[1]))
                if inp >= 0 and out >= 0 and math.isfinite(inp) and math.isfinite(out):
                    table[str(model)] = (inp, out)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            log.warning("%s is not valid JSON {model: [input, output]}; using default price estimates.",
                        PRICES_SETTING)
    return table


def estimate_cost(model: str | None, usage: Usage, *, at: datetime | None = None) -> float:
    if not model:
        return 0.0
    inp, out = prices(at=at).get(model, UNKNOWN_MODEL_PRICE)
    return round((usage.input_tokens * inp + usage.output_tokens * out) / 1_000_000, 8)


def conservative_attempt_cost(task: str, *, payload_chars: int = 1600, at: datetime | None = None) -> float:
    """Upper-bound USD cost estimate for one routed attempt on ``task`` (used for pre-call budget gating)."""
    spec = TASKS.get(task)
    if spec is None:
        return 0.01
    in_tokens = max(256, int(payload_chars // 3) + 256)
    bound = Usage(in_tokens, spec.max_tokens)
    candidates = [estimate_cost(spec.model(p), bound, at=at) for p in (spec.provider, spec.fallback) if p and p != NONE]
    return max(candidates) if candidates else 0.005


def default_cap() -> float:
    raw = setting(CAP_SETTING)
    try:
        value = float(raw) if raw else DEFAULT_DAILY_CAP_USD
    except ValueError:
        value = DEFAULT_DAILY_CAP_USD
    return min(max(value, 0.0), MAX_DAILY_CAP_USD) if math.isfinite(value) else DEFAULT_DAILY_CAP_USD


# --------------------------------------------------------------------------- persistence (short transactions)

_db_path: list[Path | None] = [None]
_lock = threading.Lock()                 # guards in-memory dictionaries only; never held across I/O
_memory_mode = False
_memory_reservations: dict[str, tuple[str, float]] = {}
_memory_usage: dict[tuple, dict] = {}    # used when the database is missing or not migrated (tests, scripts)
_memory_settings: dict[str, dict] = {}
_cap_logged: set[str] = set()


def configure(db_path: Path | None, *, memory: bool = False) -> None:
    """Point the router at the primary database (main.py lifespan). None returns to the environment default."""
    global _memory_mode
    _memory_mode = memory
    _db_path[0] = Path(db_path) if db_path is not None else None


def database_path() -> Path:
    if _db_path[0] is not None:
        return _db_path[0]
    from .observations import DEFAULT_DB_PATH
    return Path(os.environ.get("INVEST_OBSERVATIONS_DB") or DEFAULT_DB_PATH)


def _connect():
    """Read-write connection to an existing, migrated database. Never creates a file or runs DDL."""
    if _memory_mode:
        raise sqlite3.OperationalError("Explicit in-memory accounting mode")
    from .database import BUSY_TIMEOUT_MS
    path = database_path()
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return connection


def today() -> str:
    return datetime.now(UTC).date().isoformat()


def _empty_usage():
    return {"calls": 0, "input_tokens": 0, "output_tokens": 0, "est_cost_usd": 0.0, "fallbacks": 0, "errors": 0}


def _read_settings() -> dict[str, dict]:
    try:
        with closing(_connect()) as connection:
            rows = connection.execute(
                "SELECT task, provider, fallback, daily_cap_usd FROM ai_provider_settings").fetchall()
        return {task: {"provider": provider, "fallback": fallback, "daily_cap_usd": cap}
                for task, provider, fallback, cap in rows}
    except sqlite3.Error:
        if not _memory_mode:
            raise
        with _lock:
            return {task: dict(row) for task, row in _memory_settings.items()}


def _write_setting(task: str, **values) -> None:
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    try:
        with closing(_connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT OR IGNORE INTO ai_provider_settings (task, updated_at) VALUES (?, ?)",
                               (task, stamp))
            for column, value in values.items():
                connection.execute(f"UPDATE ai_provider_settings SET {column} = ?, updated_at = ? WHERE task = ?",
                                   (value, stamp, task))
    except sqlite3.Error:
        if not _memory_mode:
            raise
        with _lock:
            row = _memory_settings.setdefault(task, {"provider": None, "fallback": None, "daily_cap_usd": None})
            row.update(values)


def _read_usage(day: str) -> list[dict]:
    try:
        with closing(_connect()) as connection:
            rows = connection.execute("""
                SELECT provider, task, calls, input_tokens, output_tokens, est_cost_usd, fallbacks, errors
                FROM ai_usage_daily WHERE day = ?""", (day,)).fetchall()
        return [dict(zip(("provider", "task", "calls", "input_tokens", "output_tokens", "est_cost_usd",
                          "fallbacks", "errors"), row)) for row in rows]
    except sqlite3.Error:
        if not _memory_mode:
            raise
        with _lock:
            return [dict(provider=provider, task=task, **values)
                    for (when, provider, task), values in _memory_usage.items() if when == day]


def _reserve(cost: float, share: float | None = None) -> tuple[str, str] | None:
    """Reserve ``cost`` under the daily cap, or under ``share`` of it for a task that must leave the rest free."""
    day, identifier = today(), uuid4().hex
    if _memory_mode:
        with _lock:
            cap = (_memory_settings.get(GLOBAL_ROW) or {}).get("daily_cap_usd")
            cap = default_cap() if cap is None else cap
            spent = sum(row["est_cost_usd"] for key, row in _memory_usage.items() if key[0] == day)
            pending = sum(amount for when, amount in _memory_reservations.values() if when == day)
            if cap == 0 or spent + pending + cost > cap * (1 if share is None else share):
                return None
            _memory_reservations[identifier] = (day, cost)
        return identifier, day
    with closing(_connect()) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT daily_cap_usd FROM ai_provider_settings WHERE task=?", (GLOBAL_ROW,)).fetchone()
        cap = row[0] if row and row[0] is not None else default_cap()
        spent = connection.execute("SELECT COALESCE(SUM(est_cost_usd), 0) FROM ai_usage_daily WHERE day=?",
                                   (day,)).fetchone()[0]
        pending = connection.execute("SELECT COALESCE(SUM(est_cost_usd), 0) FROM ai_spend_reservations WHERE day=?",
                                     (day,)).fetchone()[0]
        if cap == 0 or spent + pending + cost > cap * (1 if share is None else share):
            return None
        connection.execute("DELETE FROM ai_spend_reservations WHERE day < ?", (day,))
        connection.execute("INSERT INTO ai_spend_reservations VALUES (?, ?, ?)", (identifier, day, cost))
    return identifier, day


def committed_today() -> tuple[float, float]:
    """(daily cap, today's settled spend plus open reservations), the same figures ``_reserve`` checks."""
    day = today()
    if _memory_mode:
        with _lock:
            cap = (_memory_settings.get(GLOBAL_ROW) or {}).get("daily_cap_usd")
            spent = sum(row["est_cost_usd"] for key, row in _memory_usage.items() if key[0] == day)
            pending = sum(amount for when, amount in _memory_reservations.values() if when == day)
        return (default_cap() if cap is None else cap), spent + pending
    with closing(_connect()) as connection:          # one statement, one snapshot: a settling reservation is never missed
        cap, spent, pending = connection.execute("""
            SELECT (SELECT daily_cap_usd FROM ai_provider_settings WHERE task=?),
                   (SELECT COALESCE(SUM(est_cost_usd), 0) FROM ai_usage_daily WHERE day=?),
                   (SELECT COALESCE(SUM(est_cost_usd), 0) FROM ai_spend_reservations WHERE day=?)""",
            (GLOBAL_ROW, day, day)).fetchone()
    return (default_cap() if cap is None else cap), spent + pending


def settle_orphan_reservations() -> int:
    """Startup only (Prompt 87, R1 G22): reservations left by a previous process can never be reconciled. Move them
    into the usage ledger as one visible 'orphaned' error entry per day at their reserved bound, so the spend stays
    counted (the call may have been billed) but is explained in the panel instead of hiding as pending."""
    if _memory_mode:
        return 0
    try:
        with closing(_connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute("SELECT day, COUNT(*), COALESCE(SUM(est_cost_usd), 0) "
                                      "FROM ai_spend_reservations GROUP BY day").fetchall()
            for day, count, cost in rows:
                connection.execute("""
                    INSERT INTO ai_usage_daily (day, provider, task, calls, input_tokens, output_tokens,
                                                est_cost_usd, fallbacks, errors)
                    VALUES (?, ?, 'orphaned', 0, 0, 0, ?, 0, ?)
                    ON CONFLICT(day, provider, task) DO UPDATE SET
                        est_cost_usd = est_cost_usd + excluded.est_cost_usd, errors = errors + excluded.errors
                """, (day, NONE, max(0.0, cost), count))
            connection.execute("DELETE FROM ai_spend_reservations")
    except sqlite3.Error:
        log.error("AI accounting could not settle reservations left by the previous run.")
        return 0
    return sum(row[1] for row in rows)


async def _reserve_async(cost, share=None):
    pending = asyncio.create_task(asyncio.to_thread(_reserve, cost, share))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        # The SQLite worker may already hold the write lock. Release a reservation made for an unsent request.
        async def release():
            try:
                reservation = await pending
                if reservation:
                    await asyncio.to_thread(_record, NONE, GLOBAL_ROW, reservation=reservation, calls=0)
            except sqlite3.Error:
                log.error("AI accounting could not release a cancelled reservation.")
        asyncio.create_task(release())
        raise


def _record(provider: str, task: str, *, usage: Usage = Usage(), cost: float = 0.0, calls: int = 1,
            fallback: bool = False, error: bool = False, reservation=None) -> None:
    day = reservation[1] if reservation else today()
    row = (day, provider, task, calls, max(0, usage.input_tokens), max(0, usage.output_tokens),
           max(0.0, cost), int(fallback), int(error))
    try:
        with closing(_connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if reservation:
                deleted = connection.execute("DELETE FROM ai_spend_reservations WHERE id=?",
                                             (reservation[0],)).rowcount
                if not deleted:
                    return
            connection.execute("""
                INSERT INTO ai_usage_daily (day, provider, task, calls, input_tokens, output_tokens, est_cost_usd,
                                            fallbacks, errors)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(day, provider, task) DO UPDATE SET
                    calls = calls + excluded.calls,
                    input_tokens = input_tokens + excluded.input_tokens,
                    output_tokens = output_tokens + excluded.output_tokens,
                    est_cost_usd = est_cost_usd + excluded.est_cost_usd,
                    fallbacks = fallbacks + excluded.fallbacks,
                    errors = errors + excluded.errors
            """, row)
    except sqlite3.Error:
        if not _memory_mode:
            raise
        with _lock:
            if reservation and _memory_reservations.pop(reservation[0], None) is None:
                return
            bucket = _memory_usage.setdefault(row[:3], _empty_usage())
            for name, value in zip(("calls", "input_tokens", "output_tokens", "est_cost_usd", "fallbacks", "errors"),
                                   row[3:]):
                bucket[name] += value


def _state(task: str) -> tuple[str, str, float, float]:
    """(provider, fallback, cap, spent today) in one short read."""
    spec = TASKS[task]
    stored = _read_settings()
    row = stored.get(task) or {}
    provider = row.get("provider") if row.get("provider") in PROVIDERS else spec.provider
    fallback = row.get("fallback") if row.get("fallback") in FALLBACKS else spec.fallback
    provider, fallback = LOCKED_TASKS.get(task, (provider, fallback))
    cap_row = (stored.get(GLOBAL_ROW) or {}).get("daily_cap_usd")
    cap = float(cap_row) if cap_row is not None else default_cap()
    spent = sum(float(item["est_cost_usd"]) for item in _read_usage(today()))
    return provider, fallback, cap, spent


def task_settings() -> dict:
    """Everything the settings panel shows, from one read of each table."""
    stored = _read_settings()
    day = today()
    usage = _read_usage(day)
    cap_row = (stored.get(GLOBAL_ROW) or {}).get("daily_cap_usd")
    cap = float(cap_row) if cap_row is not None else default_cap()
    spent = round(sum(float(item["est_cost_usd"]) for item in usage), 6)
    tasks = []
    for name, spec in TASKS.items():
        row = stored.get(name) or {}
        provider = row.get("provider") if row.get("provider") in PROVIDERS else spec.provider
        fallback = row.get("fallback") if row.get("fallback") in FALLBACKS else spec.fallback
        provider, fallback = LOCKED_TASKS.get(name, (provider, fallback))
        totals = _empty_usage()
        for item in usage:
            if item["task"] == name:
                for key in totals:
                    totals[key] += item[key]
        totals["est_cost_usd"] = round(totals["est_cost_usd"], 6)
        tasks.append({
            "task": name, "label": spec.label, "provider": provider, "fallback": fallback,
            "default_provider": spec.provider, "default_fallback": spec.fallback,
            "models": {DEEPSEEK: spec.model(DEEPSEEK), OPENAI: spec.model(OPENAI)},
            "timeout_s": spec.timeout, "max_tokens": spec.max_tokens, "usage": totals,
            "locked": name in LOCKED_TASKS,
        })
    # AC-10: spend that counts toward the cap but belongs to no listed task (reservations settled after a restart).
    unlisted = round(sum(float(item["est_cost_usd"]) for item in usage if item["task"] not in TASKS), 6)
    return {
        "day": day,
        "tasks": tasks,
        "cap": {"daily_usd": cap, "spent_usd": spent, "reached": spent >= cap, "estimate": True,
                "settled_after_restart_usd": unlisted},
        "providers": {name: {"label": LABELS[name], "configured": configured(name), "breaker": breaker_state(name)}
                      for name in PROVIDERS},
        "usage": usage,
        "prices": {"estimate": True, "per_million_tokens": {model: {"input": pair[0], "output": pair[1]}
                                                            for model, pair in prices().items()},
                   "note": "Estimates only. Confirm on the DeepSeek and OpenAI pricing pages."},
    }


def update_settings(*, task: str | None = None, provider: str | None = None, fallback: str | None = None,
                    daily_cap_usd: float | None = None) -> None:
    """Validated settings write (the route guards origin). Raises ValueError for bad input."""
    if task is not None:
        if task not in TASKS:
            raise ValueError("Unknown AI task.")
        if task == "rapid_scan" and (provider not in (None, DEEPSEEK) or fallback not in (None, NONE)):
            raise ValueError("Watchlist scanning uses DeepSeek with a deterministic fallback.")
        if task == "profit_target" and (provider not in (None, OPENAI) or fallback not in (None, NONE)):
            raise ValueError("Profit-target adjustments stay on OpenAI with a deterministic fallback.")
        if task in ("trade_review", "analyzer") and (provider not in (None, OPENAI) or fallback not in (None, NONE)):
            raise ValueError("The trade reviewer and the Analyzer stay on OpenAI with a deterministic fallback.")
        if task in ("performance_review", "performance_summary") and (
                provider not in (None, LOCKED_TASKS[task][0]) or fallback not in (None, NONE)):
            raise ValueError("The daily automation review stays on OpenAI and its headline on DeepSeek, with no "
                             "fallback.")
        values = {}
        if provider is not None:
            if provider not in PROVIDERS:
                raise ValueError("Provider must be deepseek or openai.")
            values["provider"] = provider
        if fallback is not None:
            if fallback not in FALLBACKS:
                raise ValueError("Fallback must be deepseek, openai or none.")
            values["fallback"] = fallback
        if values:
            _write_setting(task, **values)
    elif provider is not None or fallback is not None:
        raise ValueError("Name the task to change its provider or fallback.")
    if daily_cap_usd is not None:
        if not 0 <= daily_cap_usd <= MAX_DAILY_CAP_USD:
            raise ValueError(f"The daily cap must be between 0 and {MAX_DAILY_CAP_USD:g} USD.")
        _write_setting(GLOBAL_ROW, daily_cap_usd=round(float(daily_cap_usd), 2))


# --------------------------------------------------------------------------- circuit breakers

_clock: Callable[[], float] = time.monotonic   # test hook


@dataclass
class Breaker:
    open_until: float = 0.0
    failures: int = 0
    reason: str | None = None
    needs_balance: bool = False
    generation: int = 0
    probing: bool = False


_breakers: dict[str, Breaker] = {name: Breaker() for name in PROVIDERS}


def configured(provider: str) -> bool:
    return bool(provider_key(provider))


def provider_key(provider: str) -> str:
    return setting(*KEY_NAMES[provider]).strip() if provider in KEY_NAMES else ""


def breaker_state(provider: str) -> dict:
    with _lock:
        breaker = _breakers[provider]
        remaining = max(0.0, breaker.open_until - _clock())
        return {"open": remaining > 0 or breaker.needs_balance, "reason": breaker.reason,
                "retry_in_s": round(remaining), "failures": breaker.failures,
                "needs_balance": breaker.needs_balance}


def trip(provider: str, kind: str, generation: int | None = None, retry_after: float | None = None) -> None:
    with _lock:
        breaker = _breakers[provider]
        if generation is not None and generation != breaker.generation:
            return
        if kind in LONG_KINDS:
            breaker.open_until = _clock() + LONG_OPEN
            breaker.failures += 1
            breaker.reason = kind
            breaker.needs_balance = provider == DEEPSEEK and kind == "balance"
        elif kind in SHORT_KINDS:
            breaker.failures += 1
            backoff = min(SHORT_OPEN_MAX, SHORT_OPEN * 2 ** (breaker.failures - 1))
            if kind == "rate_limit" and isinstance(retry_after, (int, float)) and math.isfinite(retry_after):
                backoff = min(SHORT_OPEN_MAX, max(1.0, float(retry_after)))   # the provider said how long to wait
            breaker.open_until = _clock() + backoff
            breaker.reason = kind
        if kind in LONG_KINDS or kind in SHORT_KINDS:
            breaker.generation += 1
            breaker.probing = False
    if kind in LONG_KINDS or kind in SHORT_KINDS:
        log.warning("AI provider %s breaker opened (%s).", provider, kind)


def reset_breaker(provider: str, generation: int | None = None) -> None:
    with _lock:
        breaker = _breakers[provider]
        if generation is None or generation == breaker.generation and not breaker.needs_balance:
            # Healthy concurrent requests may both complete. Only an incident fences earlier work.
            _breakers[provider] = Breaker(generation=breaker.generation + (generation is None))


async def _available(provider: str) -> tuple[int, str | None]:
    if not configured(provider):
        return 0, "unconfigured"
    with _lock:
        breaker = _breakers[provider]
        generation = breaker.generation
        if _clock() < breaker.open_until:
            return generation, f"breaker_open:{breaker.reason}"
        needs_balance = breaker.needs_balance
        if needs_balance:
            if breaker.probing:
                return generation, "breaker_open:balance"
            breaker.probing = True
    if needs_balance:
        try:
            headers = {"Authorization": f"Bearer {provider_key(DEEPSEEK)}"}
            async with httpx.AsyncClient(base_url=DEEPSEEK_BASE_URL, timeout=HEALTH_TIMEOUT,
                                         transport=_transport_override[0]) as http:
                response = await http.get("/user/balance", headers=headers)
                available = response.status_code == 200 and response.json().get("is_available") is True
        except (httpx.HTTPError, ValueError, AttributeError):
            available = False
        except asyncio.CancelledError:
            with _lock:
                current = _breakers[provider]
                if generation == current.generation:
                    current.probing = False
            raise
        with _lock:
            current = _breakers[provider]
            if generation == current.generation:
                current.probing = False
            if not available or current.generation != generation:
                if current.generation == generation:
                    current.generation += 1
                    current.open_until = _clock() + LONG_OPEN
                    current.failures += 1
                return generation, "breaker_open:balance"
            generation += 1
            _breakers[provider] = Breaker(generation=generation)
    return generation, None


# --------------------------------------------------------------------------- provider calls

_transport_override: list = [None]   # test hook: an httpx2 transport for every outbound provider request
_openai_adapters: dict[str, Callable[..., Awaitable[tuple[Any, Usage | None]]]] = {}


def install_transport(transport) -> None:
    """Test hook: route DeepSeek and OpenAI requests (SDK and health checks) through ``transport``."""
    _transport_override[0] = transport


def register_openai_adapter(task: str, adapter) -> None:
    """Keep a task's existing OpenAI request (for example the Decisions API news judge) as its OpenAI route.

    ``await adapter(instructions=, payload=, schema=, model=, timeout=)`` returns ``(raw, usage_or_None)``
    and raises ProviderError for classified failures.
    """
    if task not in TASKS:
        raise ValueError("Unknown AI task.")
    _openai_adapters[task] = adapter


def client(provider: str, timeout: float, *, meter=None):
    """A fresh AsyncOpenAI client for one routed call. Use as ``async with``; never logs the key."""
    from openai import AsyncOpenAI
    kwargs = {"api_key": provider_key(provider), "timeout": timeout, "max_retries": 0}
    if provider == DEEPSEEK:
        kwargs["base_url"] = DEEPSEEK_BASE_URL
    if _transport_override[0] is not None or meter is not None:
        hooks = {"request": [meter.request], "response": [meter.response]} if meter else None
        kwargs["http_client"] = httpx.AsyncClient(transport=_transport_override[0], event_hooks=hooks, timeout=timeout)
    return AsyncOpenAI(**kwargs)


def retry_after_seconds(value, now: datetime | None = None) -> float | None:
    """A Retry-After header as seconds from now: delta-seconds or an HTTP date (RFC 9110). None if unreadable."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        from email.utils import parsedate_to_datetime
        try:
            when = parsedate_to_datetime(str(value))
        except (TypeError, ValueError, IndexError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - (now or datetime.now(UTC))).total_seconds()
        return max(0.0, seconds)
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _retry_after_seconds(error) -> float | None:
    try:
        value = error.response.headers.get("retry-after")
    except AttributeError:
        return None
    return retry_after_seconds(value)


def classify(error: BaseException) -> ProviderError:
    if isinstance(error, ProviderError):
        return error
    import openai
    if isinstance(error, (openai.APITimeoutError, asyncio.TimeoutError, TimeoutError)):
        return ProviderError("timeout")
    if isinstance(error, openai.APIStatusError):
        status = error.status_code
        if status in (401, 403):
            return ProviderError("auth")
        if status == 402:
            return ProviderError("balance")
        if status == 429:
            return ProviderError("rate_limit", retry_after=_retry_after_seconds(error))
        if status >= 500:
            return ProviderError("server")
        return ProviderError("bad_request")
    if isinstance(error, openai.APIConnectionError):
        if isinstance(error.__cause__, ProviderError):
            return error.__cause__
        return ProviderError("network")
    if isinstance(error, (ValidationError, json.JSONDecodeError)):
        return ProviderError("invalid_output")
    try:
        from agents.exceptions import AgentsException
        if isinstance(error, AgentsException):
            cause = error.__cause__ or error.__context__
            return classify(cause) if cause is not None and cause is not error else ProviderError("agent_error")
    except ImportError:  # pragma: no cover - the Agents SDK is a declared dependency
        pass
    return ProviderError("unexpected")


def _json_instructions(instructions: str, schema: type[BaseModel]) -> str:
    return (instructions.rstrip() + "\n\nReply with exactly one JSON object and nothing else (no prose, no code "
            "fences). The JSON must match this JSON schema:\n"
            + json.dumps(schema.model_json_schema(), separators=(",", ":")))


async def _ask_deepseek(spec: TaskSpec, model: str, instructions: str, payload: dict, schema, timeout: float):
    async with client(DEEPSEEK, timeout) as api:
        response = await api.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": _json_instructions(instructions, schema)},
                      {"role": "user", "content": json.dumps(payload, separators=(",", ":"), default=str)}],
            response_format={"type": "json_object"},
            max_tokens=spec.max_tokens,
            extra_body={"thinking": {"type": "disabled"}},
            stream=False,
        )
    used = getattr(response, "usage", None)
    usage = Usage(int(used.prompt_tokens), int(used.completion_tokens)) if used is not None else None
    text = response.choices[0].message.content if response.choices else None
    if not text or response.choices[0].finish_reason == "length":
        raise ProviderError("invalid_output", usage)
    try:
        return schema.model_validate_json(text), usage
    except ValidationError:
        raise ProviderError("invalid_output", usage) from None


async def _ask_openai(spec: TaskSpec, model: str, instructions: str, payload: dict, schema, timeout: float):
    async with client(OPENAI, timeout) as api:
        from openai.lib._pydantic import to_strict_json_schema
        response = await api.responses.create(
            model=model, instructions=instructions,
            input=json.dumps(payload, separators=(",", ":"), default=str),
            text={"format": {"type": "json_schema", "name": schema.__name__, "strict": True,
                             "schema": to_strict_json_schema(schema)}},
            max_output_tokens=spec.max_tokens, store=False,
        )
    used = getattr(response, "usage", None)
    usage = Usage(int(used.input_tokens), int(used.output_tokens)) if used is not None else None
    output = response.output_text
    if not output or response.status == "incomplete":
        raise ProviderError("invalid_output", usage)
    try:
        return schema.model_validate_json(output), usage
    except ValidationError:
        raise ProviderError("invalid_output", usage) from None


# --------------------------------------------------------------------------- routing

def _spec(task: str) -> TaskSpec:
    try:
        return TASKS[task]
    except (KeyError, TypeError):
        raise ValueError(f"Unknown AI task: {task!r}.") from None


async def _reconcile(name, task, reservation, usage, cost, *, fallback=False, error=False, calls=1):
    for attempt in range(3):
        try:
            await asyncio.to_thread(_record, name, task, reservation=reservation, usage=usage,
                                    cost=cost, fallback=fallback, error=error, calls=calls)
            return True
        except sqlite3.Error:
            if attempt < 2:
                await asyncio.sleep(0.2 * (attempt + 1))
    # The durable reservation still counts against today's cap.
    log.error("AI usage reconciliation failed for %s on %s. The spend reservation remains held.", task, name)
    return False


class ChatMeter:
    """Reserve and reconcile each SDK turn, including turns completed before a tool or parser fails."""

    def begin(self, provider, model, fallback):
        self.provider, self.model, self.fallback = provider, model, fallback
        self.cost = 0.0
        self.usage = Usage()
        self.pending = None

    async def request(self, request):
        bound = Usage(len(request.content) + 1024, TASKS["chat_agent"].max_tokens)
        cost = estimate_cost(self.model, bound)
        try:
            reservation = await _reserve_async(cost)
        except sqlite3.Error:
            raise ProviderError("accounting_unavailable") from None
        if reservation is None:
            raise ProviderError("daily_cap")
        self.pending = (reservation, bound)

    async def response(self, response):
        raw = await response.aread()
        usage = None
        if response.is_success:
            try:
                used = json.loads(raw).get("usage")
                if isinstance(used, dict):
                    usage = Usage(int(used.get("input_tokens", used.get("prompt_tokens"))),
                                  int(used.get("output_tokens", used.get("completion_tokens"))))
            except (ValueError, TypeError, AttributeError):
                pass
        await asyncio.shield(self.finish(usage=usage if response.is_success else Usage(),
                                         error=not response.is_success))
        if response.is_success and self.provider == DEEPSEEK:
            try:
                truncated = json.loads(raw)["choices"][0]["finish_reason"] == "length"
            except (KeyError, ValueError, IndexError, TypeError):
                truncated = False
            if truncated:
                raise ProviderError("invalid_output")

    async def finish(self, *, usage=None, error=True):
        if self.pending is None:
            return
        reservation, bound = self.pending
        self.pending = None
        usage = bound if usage is None else usage
        cost = estimate_cost(self.model, usage, at=datetime.now(UTC))
        self.usage = Usage(self.usage.input_tokens + usage.input_tokens,
                           self.usage.output_tokens + usage.output_tokens)
        self.cost += cost
        if not await _reconcile(self.provider, "chat_agent", reservation, usage, cost,
                                fallback=self.fallback, error=error):
            raise ProviderError("accounting_unavailable")


ENVIRONMENTS = ("paper", "live")


async def route(task: str, attempt, *, timeout: float | None = None, input_bound=4096, meter=None,
                environment: str = "paper", spend_share: float | None = None) -> AIResult:
    """Route one supervised request with a single deadline per provider attempt. A `live` request never reaches
    DeepSeek, as primary or fallback, whatever the provider settings say (Prompt 87: live data stays off DeepSeek)."""
    if environment not in ENVIRONMENTS:
        raise ValueError("environment must be paper or live.")
    spec = _spec(task)
    limit = float(timeout) if timeout is not None else spec.timeout
    try:
        primary, fallback, cap, spent = await asyncio.to_thread(_state, task)
    except sqlite3.Error:
        return AIResult(None, NONE, None, False, "accounting_unavailable", 0.0)
    order = [primary] + ([fallback] if fallback not in (NONE, primary) else [])
    if environment == "live":
        order = [name for name in order if name != DEEPSEEK]
        if not order:
            return AIResult(None, NONE, None, False, "live_needs_openai", 0.0)
    reasons = []
    total_cost = 0.0
    total_input = total_output = 0
    capped = cap <= spent
    for name in order if not capped else ():
        model = spec.model(name)
        bound = Usage(input_bound, spec.max_tokens)
        reservation = None
        generation = None
        if meter is not None:
            meter.begin(name, model, name != primary)
        try:
            async with asyncio.timeout(limit):
                generation, unavailable = await _available(name)
                if unavailable:
                    reasons.append(f"{name}:{unavailable}")
                    continue
                if meter is None:
                    reservation = await _reserve_async(estimate_cost(model, bound), spend_share)
                    if reservation is None:
                        capped = True
                        continue
                output, usage = await attempt(name, model, limit)
                failure = None
        except asyncio.CancelledError:
            if meter is not None:
                try:
                    await asyncio.shield(meter.finish())
                except ProviderError:
                    pass
            if reservation:
                await asyncio.shield(_reconcile(name, task, reservation, bound, estimate_cost(model, bound),
                                                fallback=name != primary, error=True))
            raise
        except sqlite3.Error:
            reasons.append("accounting_unavailable")
            break
        except Exception as error:
            failure = classify(error)
            usage = failure.usage
            output = None
        if failure and failure.kind == "daily_cap":
            capped = True
        if meter is not None:
            try:
                await meter.finish()
            except ProviderError as error:
                failure = error
            usage, cost = meter.usage, meter.cost
        else:
            if usage is None:
                usage = bound if not failure or failure.kind in ("invalid_output", "timeout", "network") else Usage()
            cost = estimate_cost(model, usage, at=datetime.now(UTC))
            if reservation and not await _reconcile(name, task, reservation, usage, cost,
                                                    fallback=name != primary, error=failure is not None):
                failure = ProviderError("accounting_unavailable")
        total_cost += cost
        total_input += usage.input_tokens
        total_output += usage.output_tokens
        if failure:
            if generation is not None:
                trip(name, failure.kind, generation, getattr(failure, "retry_after", None))
            reasons.append(f"{name}:{failure.kind}")
            continue
        reset_breaker(name, generation)
        return AIResult(output, name, model, name != primary, None, total_cost, total_input, total_output)
    if capped:
        with _lock:
            day = today()
            first = day not in _cap_logged
            _cap_logged.add(day)
        if first:
            log.warning("AI daily spend cap reached or reserved for in-flight requests.")
        try:
            await asyncio.to_thread(_record, NONE, task, error=True)
        except sqlite3.Error:
            log.error("Could not record AI spend-cap skip.")
        error = "daily_cap"
    elif reasons and all(reason.endswith(":unconfigured") for reason in reasons):
        error = "unconfigured"
    else:
        error = "; ".join(reasons)[:200] or "no_route"
    return AIResult(None, NONE, None, False, error, total_cost, total_input, total_output)


async def ask_json(task: str, *, instructions: str, payload: dict, schema: type[BaseModel],
                   timeout: float | None = None, environment: str = "paper",
                   spend_share: float | None = None) -> AIResult:
    """One structured Tier-2 request on the task's route; see the module docstring. ``spend_share`` (0–1) lets a
    background task reserve only while today's committed spend stays within that share of the daily cap."""
    if spend_share is not None and not 0 < spend_share <= 1:
        raise ValueError("spend_share must be in (0, 1].")
    spec = _spec(task)
    if not (isinstance(schema, type) and issubclass(schema, BaseModel)):
        raise TypeError("schema must be a pydantic BaseModel subclass.")
    if not isinstance(payload, dict) or not isinstance(instructions, str):
        raise TypeError("payload must be a dict and instructions a string.")
    secrets = _secret_values()
    clean = scrub(payload, secrets)
    text = scrub_text(instructions, secrets)
    input_bound = 1024 + len(_json_instructions(text, schema).encode()) + len(json.dumps(clean, default=str).encode())
    if task in ("news_relevance", "held_news"):
        input_bound += 4096  # envelope and choice labels on the Decisions API adapter

    async def attempt(provider, model, limit):
        adapter = _openai_adapters.get(task) if provider == OPENAI else None
        outbound = deepseek_payload(task, clean) if provider == DEEPSEEK else clean
        if adapter is not None:
            raw, usage = await adapter(instructions=text, payload=outbound, schema=schema, model=model, timeout=limit)
            try:
                return (raw if isinstance(raw, schema) else schema.model_validate(raw)), usage
            except ValidationError:
                raise ProviderError("invalid_output", usage) from None
        call = _ask_deepseek if provider == DEEPSEEK else _ask_openai
        return await call(spec, model, text, outbound, schema, limit)

    return await route(task, attempt, timeout=timeout, input_bound=input_bound, environment=environment,
                       spend_share=spend_share)


# --------------------------------------------------------------------------- sync bridge

_loop_lock = threading.Lock()
_loop: list[asyncio.AbstractEventLoop | None] = [None]


def _background_loop() -> asyncio.AbstractEventLoop:
    with _loop_lock:
        loop = _loop[0]
        if loop is None or loop.is_closed():
            loop = asyncio.new_event_loop()
            threading.Thread(target=loop.run_forever, name="ai-router-loop", daemon=True).start()
            _loop[0] = loop
        return loop


def run_sync(coroutine, timeout: float | None = None):
    """Run a router coroutine from synchronous Tier-2 code on one long-lived background loop."""
    loop = _background_loop()
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is not None:
        coroutine.close()
        raise RuntimeError("run_sync cannot be called from an event-loop thread.")
    future = asyncio.run_coroutine_threadsafe(coroutine, loop)
    try:
        return future.result(timeout)
    except TimeoutError:
        future.cancel()
        raise


# --------------------------------------------------------------------------- health (no tokens)

_health_cache: dict = {"at": None, "value": None}


def _status_reason(response) -> str:
    return {401: "unauthorized", 402: "insufficient_balance", 403: "forbidden", 429: "rate_limited"}.get(
        response.status_code, f"http_{response.status_code}")


async def health(force: bool = False) -> dict:
    """DeepSeek /models and /user/balance plus OpenAI key presence, cached for HEALTH_TTL. No tokens, no keys."""
    cached_at = _health_cache["at"]
    if not force and cached_at is not None and _clock() - cached_at < HEALTH_TTL:
        return dict(_health_cache["value"], cached=True)
    key = provider_key(DEEPSEEK)
    deepseek = {"configured": bool(key), "models": [], "balance": None, "error": None}
    if key:
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        try:
            async with httpx.AsyncClient(base_url=DEEPSEEK_BASE_URL, timeout=HEALTH_TIMEOUT,
                                         transport=_transport_override[0]) as http:
                models = await http.get("/models", headers=headers)
                if models.status_code == 200:
                    deepseek["models"] = sorted(str(item.get("id")) for item in models.json().get("data", [])
                                                if isinstance(item, dict) and item.get("id"))
                else:
                    deepseek["error"] = _status_reason(models)
                balance = await http.get("/user/balance", headers=headers)
                if balance.status_code == 200:
                    body = balance.json()
                    deepseek["balance"] = {
                        "is_available": body.get("is_available") is True,
                        "balances": [{"currency": str(item.get("currency", "")),
                                      "total_balance": str(item.get("total_balance", ""))}
                                     for item in body.get("balance_infos", []) if isinstance(item, dict)][:4],
                    }
                else:
                    deepseek["error"] = deepseek["error"] or _status_reason(balance)
        except httpx.TimeoutException:
            deepseek["error"] = "timeout"
        except (httpx.HTTPError, ValueError, AttributeError, TypeError):
            deepseek["error"] = "unreachable"
    value = {
        "deepseek": deepseek,
        "openai": {"configured": configured(OPENAI)},
        "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    _health_cache.update(at=_clock(), value=value)
    return dict(value, cached=False)


def reset_state() -> None:
    try:
        from . import scanner
        scanner.clear_cache()
    except Exception:
        pass
    """Test hook: clear breakers, health cache, memory ledger and settings."""
    with _lock:
        for name in PROVIDERS:
            _breakers[name] = Breaker()
        _memory_usage.clear()
        _memory_reservations.clear()
        _memory_settings.clear()
        _cap_logged.clear()
    _health_cache.update(at=None, value=None)


def breaker_snapshot() -> dict:
    with _lock:
        return {name: asdict(breaker) for name, breaker in _breakers.items()}
