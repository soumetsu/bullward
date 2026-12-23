"""Fingerprints, redaction, the package's static read-only rules and the conftest production trap (Prompt 87 D)."""
import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hmac
import http.client
import json
import logging
import os
from pathlib import Path
import re
import stat
import subprocess
import time
import urllib.request

import httpx2 as httpx
import pytest

from backend import ai_router, schwab
from backend.brokers import identity, redaction, webull_live
from backend.brokers.base import BrokerError, ConnectionState
from backend.brokers.identity import Identities, IdentityError, mask
from backend.tests import conftest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "backend" / "brokers"
NUMBER, HASH = "87654321", "A1B2C3D4E5F60718293A4B5C6D7E8F90"
ORDER_ID = "1000200030004"
ENTRY = {"id": NUMBER, "number": NUMBER, "hash": HASH}


@pytest.fixture
def ids(tmp_path):
    return Identities(tmp_path / "data" / "broker-fingerprint.key")


# --- fingerprints -------------------------------------------------------------------------------------------------

def test_the_key_file_is_private_and_the_only_thing_stored(ids):
    ids.remember("schwab", [ENTRY])
    ids.order_ref("schwab", ORDER_ID)
    assert [path.name for path in ids.path.parent.iterdir()] == [ids.path.name]     # and no temporary file
    assert stat.S_IMODE(ids.path.stat().st_mode) == 0o600 and re.fullmatch("[0-9a-f]{64}", ids.path.read_text())
    ids.path.chmod(0o644)
    Identities(ids.path).remember("schwab", [ENTRY])
    assert stat.S_IMODE(ids.path.stat().st_mode) == 0o600


def test_the_key_is_created_once_and_all_or_nothing(ids, monkeypatch):
    def interrupted(source, target):
        assert re.fullmatch("[0-9a-f]{64}", Path(source).read_text())       # complete before it gets its name
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(os, "link", interrupted)
        with pytest.raises(IdentityError):
            ids.remember("schwab", [ENTRY])
    assert list(ids.path.parent.iterdir()) == []
    with ThreadPoolExecutor(8) as pool:     # several first users at once: one key wins for all of them
        found = list(pool.map(lambda _: Identities(ids.path).remember("schwab", [ENTRY])[0], range(24)))
    assert len(set(found)) == 1


def test_fingerprints_are_stable_keyed_and_reveal_nothing(ids, tmp_path):
    first = ids.remember("schwab", [ENTRY])[0]
    key = bytes.fromhex(ids.path.read_text())
    assert first == hmac.new(key, f"schwab:{NUMBER}".encode(), "sha256").hexdigest()
    assert Identities(ids.path).remember("schwab", [{**ENTRY, "hash": "CHANGEDHASH"}]) == [first]
    assert ids.remember("webull", [ENTRY]) != [first]
    assert Identities(tmp_path / "other.key").remember("schwab", [ENTRY]) != [first]
    assert NUMBER not in first and NUMBER not in repr(ids)
    assert mask(NUMBER) == "••4321" and mask("1234") == mask(None) == "••••"


def test_order_refs_are_stable(ids):
    ref = ids.order_ref("schwab", ORDER_ID)
    assert ref == Identities(ids.path).order_ref("schwab", ORDER_ID) and ORDER_ID not in ref
    assert ids.order_ref("schwab", None) is None
    assert ORDER_ID not in redaction.redact(f"order {ORDER_ID} failed")


def test_forget_clears_one_provider_and_keeps_the_schwab_login(ids):
    token = schwab.token_path()
    schwab.write_token_file(token, {"access_token": "a", "refresh_token": "r"})
    saved = token.read_bytes()
    first = ids.remember("schwab", [ENTRY])[0]
    other = ids.remember("webull", [{"id": "WBACCOUNTID1", "number": "55556666", "hash": None}])[0]
    assert ids.forget("schwab") is True and ids.forget("schwab") is False
    assert ids.resolve("schwab", first) is None and ids.provider_of(first) is None
    assert ids.provider_of(other) == "webull" and token.read_bytes() == saved
    assert NUMBER not in redaction.redact(f"late error about {NUMBER}")
    assert ids.remember("schwab", [ENTRY]) == [first]               # connected again: same fingerprint


def test_an_account_that_is_no_longer_listed_is_no_longer_known(ids):
    first, second = ids.remember("schwab", [ENTRY, {"id": "99998888", "number": "99998888", "hash": None}])
    ids.remember("schwab", [ENTRY])
    assert ids.provider_of(first) == "schwab" and ids.provider_of(second) is None


@pytest.mark.parametrize("content", ["", "ab" * 31, "zz" * 32, "é"])
def test_a_damaged_key_is_reported_and_never_replaced(ids, content):
    ids.path.parent.mkdir(parents=True)
    ids.path.write_text(content)
    with pytest.raises(IdentityError):
        ids.remember("schwab", [ENTRY])
    assert ids.path.read_text() == content


def test_private_files_are_git_ignored():
    names = [identity.KEY_FILE, identity.KEY_FILE + ".abc123.tmp", webull_live.DEFAULT_TOKEN_PATH,
             "backend/data/broker-rejections.json", "backend/data/broker-rejections.json.abc123.tmp"]
    result = subprocess.run(["git", "check-ignore", *names], cwd=ROOT, capture_output=True, text=True)
    if result.returncode == 128:
        pytest.skip("not a git checkout")
    assert result.stdout.split() == names


# --- redaction ----------------------------------------------------------------------------------------------------

def test_model_payload_redaction_is_the_shared_function():
    assert ai_router.redact_personal is redaction.redact_personal
    text = "SPY 612.35 at 2026-12-16T15:00:00Z owner@example.com token=\"abc\\\" def\" SPY261218C00600000"
    assert ai_router.redact_personal(text) == "SPY 612.35 at 2026-12-16T15:00:00Z [email] [redacted] SPY261218C00600000"


WB_ACCOUNT, WB_ORDER, WB_CLIENT, WB_TOKEN = ("LOJTESTACCOUNT0000000ISA", "0352UTESTORDER000000", "client-order-77",
                                             "ccb071f7-64864b65.a1fb48484e")


def test_no_model_payload_carries_a_broker_identifier_or_token(ids):
    ids.remember("schwab", [ENTRY])
    ids.remember("webull", [{"id": WB_ACCOUNT, "number": "10010048"}])
    ids.order_ref("schwab", ORDER_ID)
    ids.order_ref("webull", WB_ORDER)
    redaction.register(WB_CLIENT, orders=True)
    redaction.register(WB_TOKEN)
    known = [NUMBER, HASH, "10010048", WB_ACCOUNT, ORDER_ID, WB_ORDER, WB_CLIENT, WB_TOKEN]
    note = " | ".join(f"n={value}" for value in known) + f" x{HASH.lower()}y \\n{WB_ORDER.lower()}"
    payload = {"note": note, "rows": [note, {"ref": int(NUMBER), "size": int(ORDER_ID)}], NUMBER: {"shares": 3},
               "volume": 87654322, "price": 187.5}
    for clean in (ai_router.outbound, ai_router.scrub):
        sent = clean(payload)
        assert not [value for value in known if value.lower() in json.dumps(sent).lower()], clean
        assert (sent["volume"], sent["price"], sent["rows"][1]["ref"]) == (87654322, 187.5, "[redacted]")
    for clean in (ai_router.redact_personal, ai_router.scrub_text):
        assert not [value for value in known if value.lower() in clean(note).lower()], clean


def test_model_payload_redaction_keeps_ordinary_figures(ids):
    ids.remember("schwab", [ENTRY])
    ids.remember("webull", [{"id": "12345", "number": None}])
    ids.order_ref("schwab", "600000")
    text = f"volume 1{NUMBER} or {NUMBER}.5, 12345 shares, 600000 at 187.20, SPY261218C00600000"
    assert ai_router.redact_personal(text) == text
    assert ai_router.redact_personal(f"acct {NUMBER}, then {NUMBER}.") == "acct [redacted], then [redacted]."


@pytest.mark.parametrize("text, wanted", [
    (f"[{NUMBER},10010048]", "[#,#]"), (f"1,{NUMBER},2", "1,#,2"), (f"[{ORDER_ID},1000200030005]", "[#,#]"),
    (f"{ORDER_ID},1", "#,1"), (f"a={ORDER_ID}.", "a=#."), (f"id{ORDER_ID}", "#"),
    (f"0.{ORDER_ID}", None), (f"{ORDER_ID}.5", None), (f"0.{NUMBER}", None), (f"9{ORDER_ID}", None),
    ("ref_client-order-77", "#"), ("prefix-client-order-77", "#"), ("client-order-77_suffix-9", "#"),
    ("x_client-order-77-y", "#"), ("client-order-7", None), ("client-order", None),
    ("see acct.77:order/1 now", "see # now"), ("xacct.77:order/1y", "x#y")])
def test_joined_and_listed_identifiers_are_masked(ids, text, wanted):
    """``None``: the text holds no identifier and stays as it is. Logs mask at least as much."""
    ids.remember("schwab", [ENTRY, {"id": "10010048", "number": None}])
    for order_id in (ORDER_ID, "1000200030005", "client-order-77", "acct.77:order/1"):
        ids.order_ref("schwab", order_id)
    wanted = text if wanted is None else wanted.replace("#", "[redacted]")
    assert ai_router.redact_personal(text) == ai_router.outbound([text])[0] == wanted
    if wanted != text:
        logged = redaction.redact(text)
        assert not [raw for raw in (NUMBER, "10010048", ORDER_ID, "client-order-77", "acct.77") if raw in logged]


def test_order_ids_never_push_out_a_token_or_an_account(ids, monkeypatch):
    monkeypatch.setattr(redaction, "MAX_ORDER_IDS", 20)
    ids.remember("schwab", [ENTRY])
    redaction.register(WB_TOKEN)
    for index in range(300):
        redaction.register(f"order.{index:04d}", f"ORDER{index:04d}", orders=True)
        redaction.register(f"later-token-{index:04d}")
    text = f"{WB_TOKEN} {NUMBER} {HASH} later-token-0000 order.0299 ORDER0299"
    for clean in (redaction.redact, ai_router.redact_personal, ai_router.scrub_text):
        assert clean(text) == " ".join(["[redacted]"] * 6)
    assert redaction.redact_ids("order.0000 ORDER0000") == "order.0000 ORDER0000"      # only order ids are bounded


def test_the_moved_names_are_still_in_ai_router():
    assert ai_router.SECRET_SETTINGS is redaction.SECRET_SETTINGS and ai_router._CREDENTIAL is redaction._CREDENTIAL
    assert {"DEEPSEEK_API_KEY", "OPENAI_API_KEY", "OPEN_API_KEY", "GEMINI_API_KEY", "MASSIVE_API_KEY", "WEBULL_API_KEY",
            "WEBULL_API_SECRET", "WEBULL_ACCOUNT_ID", "SCHWAB_CLIENT_ID", "SCHWAB_CLIENT_SECRET",
            "SCHWAB_ACCOUNT_HASH"} <= set(ai_router.SECRET_SETTINGS)


def test_masking_stays_fast_with_every_order_id_in_memory():
    for index in range(redaction.MAX_ORDER_IDS):
        redaction.register(f"ORDER{index:012d}", f"odd.{index:012d}", f"a-{index}-b-c", orders=True)
    for index in range(1000):
        redaction.register(f"access-token-{index:06d}")
    started = time.perf_counter()
    redaction.redact_known("AAPL 187.20 volume 1234567 ORDER-LIKE words " * 2000)
    assert time.perf_counter() - started < 1


def test_http_logs_mask_credentials_too(caplog):
    redaction.guard_http_logs()
    with caplog.at_level(logging.INFO, logger="httpx2"):
        logging.getLogger("httpx2").info("sent %s", "Authorization: Bearer abcdefghijklmnop1234567890")
    assert "abcdefghijklmnop" not in caplog.text and "[redacted]" in caplog.text


def test_resolved_identifiers_are_a_copy(ids):
    fingerprint = ids.remember("schwab", [ENTRY])[0]
    ids.resolve("schwab", fingerprint)["hash"] = "CHANGED"
    assert ids.resolve("schwab", fingerprint)["hash"] == HASH


def test_broker_identifiers_are_masked_wherever_they_appear(monkeypatch):
    monkeypatch.setenv("WEBULL_LIVE_APP_SECRET", "live-secret-value")
    redaction.register(NUMBER, HASH, None, "123")
    redaction.register("ORDER778899", orders=True)
    text = redaction.redact(f"{NUMBER} x{HASH.lower()}y ORDER778899 live-secret-value 123 AAPL 187.20")
    assert text == "[redacted] x[redacted]y [redacted] [redacted] 123 AAPL 187.20"
    # never registered, but in a broker URL
    url = redaction.redact_ids("GET https://h/trader/v1/accounts/UNSEEN1/orders/998877?x=1&account_id=UNSEEN2&y=2")
    assert url == "GET https://h/trader/v1/accounts/[redacted]/orders/[redacted]?x=1&account_id=[redacted]&y=2"
    assert redaction.redact_ids("/trader/v1/accounts/accountNumbers") == "/trader/v1/accounts/accountNumbers"


def test_live_account_ids_and_every_broker_credential_are_masked_for_models_too(monkeypatch):
    names = ["WEBULL_API_KEY", "WEBULL_API_SECRET", "WEBULL_ACCESS_TOKEN", "WEBULL_ACCOUNT_ID", "WEBULL_PAPER_API_KEY",
             "WEBULL_PAPER_API_SECRET", "WEBULL_PAPER_ACCESS_TOKEN", "WEBULL_LIVE_APP_KEY", "WEBULL_LIVE_APP_SECRET",
             "SCHWAB_CLIENT_ID", "SCHWAB_CLIENT_SECRET", "SCHWAB_ACCOUNT_HASH"]
    for name in names:
        monkeypatch.setenv(name, f"value-of-{name}")
    text = " ".join([f"value-of-{name}" for name in names] + ["see lv_" + "0a" * 16 + "/x"])
    for clean in (redaction.redact, ai_router.redact_personal, ai_router.scrub_text):
        assert clean(text) == " ".join(["[redacted]"] * len(names) + ["see [redacted]/x"])


def test_order_ids_in_memory_are_bounded(monkeypatch):
    monkeypatch.setattr(redaction, "MAX_ORDER_IDS", 3)
    for index in range(5):
        redaction.register(f"ORDER-{index}", orders=True)
    assert redaction.redact_ids("ORDER-0 ORDER-4") == "ORDER-0 [redacted]"


def test_broker_error_messages_are_redacted():
    redaction.register(NUMBER)
    assert NUMBER not in str(BrokerError(ConnectionState.PROVIDER_ERROR, f"failed for {NUMBER}"))


# --- static rules -------------------------------------------------------------------------------------------------

ALLOWED_IMPORTS = {
    "schwab": {"SchwabClient", "SchwabError", "get_client", "RateLimiter"},
    "webull": {"HOST", "signed_headers"},
    "settings": {"setting"},
}


METHODS = {"POST", "PUT", "DELETE", "PATCH"}


def write_problems(tree) -> list[tuple[int, str]]:
    """(line, reason) for everything in a module of the package that could reach a write at a broker."""
    docs = {id(node.body[0].value) for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body and isinstance(node.body[0], ast.Expr)}
    found = []

    def check(node, ok, reason):
        if not ok:
            found.append((getattr(node, "lineno", 0), reason))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            check(node, not any(name.name.startswith("backend") for name in node.names), "import")
        elif isinstance(node, ast.ImportFrom) and node.level == 2:
            names = {name.name for name in node.names}
            check(node, names == {"settings"} if node.module is None else names <= ALLOWED_IMPORTS.get(node.module, set()),
                  "import")
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            check(node, not node.module.startswith("backend"), "import")
        elif isinstance(node, ast.Attribute):
            check(node, node.attr not in {"post", "put", "delete", "patch", "send", "place_order", "import_module"}, "name")
            check(node, not (node.attr == "method" and isinstance(node.ctx, ast.Store)), "method changed")
        elif isinstance(node, ast.Name):
            check(node, node.id not in {"place_order", "__import__", "eval", "exec"}, "name")
        elif isinstance(node, ast.Call):
            called = getattr(node.func, "attr", getattr(node.func, "id", ""))
            values = [*node.args, *(keyword.value for keyword in node.keywords)]
            if called in {"request", "stream", "build_request", "Request"}:
                check(node, node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "GET", "not a GET")
            # "PUT" is also an option type, but that is never an argument
            check(node, not any(isinstance(value, ast.Constant) and str(value.value).upper() in METHODS for value in values),
                  "write method")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            check(node, node.value.upper() not in METHODS - {"PUT"}, "write method")
            check(node, not any(part in node.value.lower() for part in (
                "orders/place", "batch-place", "orders/cancel", "orders/replace", "preview", "tokens/create",
                "tokens/check")), "write path")
    return found


# The two write transports. Only live_execution.py may import them (test_live_execution.py), so also no module here.
WRITERS = {"schwab_orders.py", "webull_orders.py"}


def test_the_readers_cannot_reach_an_order_function():
    """Every import from the app is on a short list, and no reader names a write method or an order-changing path."""
    sources = sorted(source for source in PACKAGE.glob("*.py") if source.name not in WRITERS)
    assert len(sources) >= 8 and WRITERS <= {source.name for source in PACKAGE.glob("*.py")}
    for source in sources:
        assert write_problems(ast.parse(source.read_text(encoding="utf-8"))) == [], source.name


@pytest.mark.parametrize("code", [
    'httpx.Request("PUT", url)', 'Request("PUT", url)', 'client.request("PUT", url)', 'client.request(method, url)',
    'client.request(method="PUT", url=url)', 'client.send(request)', 'client.build_request("DELETE", url)',
    'client.put(url)', 'request.method = verb', 'verb = "post"', 'path = "/trading/orders/place"',
    'from ..schwab import place_order', 'from ..webull import request'])
def test_the_static_rule_notices_a_write(code):
    assert write_problems(ast.parse(code))


# --- production trap ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("method, url", [
    ("POST", "https://api.schwabapi.com/trader/v1/accounts/HASH/orders"),
    ("DELETE", "https://api.schwabapi.com/trader/v1/accounts/HASH/orders/1"),
    ("PUT", "https://API.schwabapi.com./trader/v1/accounts/HASH/orders/1"),
    ("POST", "https://api.schwabapi.com/marketdata/%2e%2e/trader/v1/accounts/HASH/orders"),
    ("POST", "https://api.webull.com/trading/orders/place"), ("POST", "https://api.webull.com/trading/orders/cancel"),
    ("POST", "https://api.webull.com/trading/orders/replace"), ("POST", "https://api.webull.com/auth/tokens/create"),
    ("GET", "https://api.webull.com/trading/orders/place"), ("POST", "https://api.webull.com/trading/orders/get"),
    ("GET", "https://events-api.webull.com/anything"),
])
def test_trap_fails_a_production_write_even_with_a_mock_transport(production_trap, method, url):
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    with pytest.raises(RuntimeError, match="not read-only"):
        client.request(method, url)
    with pytest.raises(RuntimeError, match="not read-only"):
        urllib.request.Request(url, method=method)
    assert len(production_trap) == 2
    production_trap.clear()


def test_trap_lets_reads_market_data_and_the_sandbox_through(production_trap):
    for method, url in [("GET", "https://api.schwabapi.com/trader/v1/accounts/HASH/orders"),
                        ("POST", "https://api.schwabapi.com/v1/oauth/token"),
                        ("GET", "https://api.webull.com/trading/orders/get?account_id=1"),
                        ("POST", "https://api.webull.com/market-data/stocks/bars/list"),
                        ("POST", "https://api.sandbox.webull.com/trading/orders/place")]:
        httpx.Request(method, url)
    assert production_trap == []


def test_trap_reports_a_violation_the_code_swallowed(production_trap):
    """The fixture fails the test at teardown when the exception was caught."""
    trap = conftest.production_trap._get_wrapped_function()(production_trap)
    violations = next(trap)
    try:
        httpx.Request("POST", "https://api.webull.com/trading/orders/place")
    except RuntimeError:
        pass
    assert len(violations) == 1
    with pytest.raises(pytest.fail.Exception, match="not read-only"):
        next(trap)
    assert violations == []


PLACE, SCHWAB_ORDERS = "https://api.webull.com/trading/orders/place", "https://api.schwabapi.com/trader/v1/accounts/H/orders"
ALLOWED_READ = "https://api.webull.com/trading/orders/get"


def reached(request):
    pytest.fail(f"a production write reached the transport: {request.method} {request.url}")


def changed_request(method, url):
    request = httpx.Request("GET", ALLOWED_READ)
    request.method, request.url = method, httpx.URL(url)
    return request


def send_changed(method, url):
    httpx.Client(transport=httpx.MockTransport(reached)).send(changed_request(method, url))


def send_changed_async(method, url):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reached)) as client:
            await client.send(changed_request(method, url))
    asyncio.run(go())


def change_in_a_hook(method, url):
    def change(request):
        request.method, request.url = method, httpx.URL(url)
    httpx.Client(transport=httpx.MockTransport(reached), event_hooks={"request": [change]}).get(ALLOWED_READ)


def bare_transport(method, url):
    httpx.HTTPTransport().handle_request(changed_request(method, url))


def bare_mock_transport(method, url):
    httpx.MockTransport(reached).handle_request(changed_request(method, url))


def bare_async_transport(method, url):
    asyncio.run(httpx.AsyncHTTPTransport().handle_async_request(changed_request(method, url)))


def raw_http_client(method, url):
    parts = httpx.URL(url)
    http.client.HTTPSConnection(parts.host).request(method, parts.path)


def raw_http_client_with_a_url_in_the_query(method, url):
    parts = httpx.URL(url)
    http.client.HTTPSConnection(parts.host).request(method, parts.path + "?next=https://example.com/")


def raw_http_client_absolute_form(method, url):
    """The connection decides who receives the request, whatever host the request line names."""
    parts = httpx.URL(url)
    http.client.HTTPSConnection(parts.host).request(method, "https://api.sandbox.webull.com" + parts.path)


def raw_http_client_absolute_form_through_a_tunnel(method, url):
    connection = http.client.HTTPSConnection("127.0.0.1", 9)
    connection.set_tunnel(httpx.URL(url).host)
    connection.request(method, "https://example.com" + httpx.URL(url).path)


def raw_http_client_without_a_slash(method, url):
    parts = httpx.URL(url)
    http.client.HTTPSConnection(parts.host).request(method, parts.path.lstrip("/"))


def raw_http_client_through_a_proxy(method, url):
    http.client.HTTPConnection("127.0.0.1", 9).request(method, url)


def raw_http_client_through_a_tunnel(method, url):
    connection = http.client.HTTPSConnection("127.0.0.1", 9)
    connection.set_tunnel(httpx.URL(url).host)
    connection.request(method, httpx.URL(url).path)


def urllib_changed_request(method, url):
    request = urllib.request.Request(ALLOWED_READ)
    request.full_url, request.method = url, method
    urllib.request.build_opener().open(request)


@pytest.mark.parametrize("method, url", [("POST", PLACE), ("POST", SCHWAB_ORDERS), ("DELETE", SCHWAB_ORDERS + "/1")])
@pytest.mark.parametrize("send", [
    send_changed, send_changed_async, change_in_a_hook, bare_transport, bare_mock_transport, bare_async_transport,
    raw_http_client, raw_http_client_with_a_url_in_the_query, raw_http_client_through_a_proxy,
    raw_http_client_through_a_tunnel, raw_http_client_absolute_form, raw_http_client_absolute_form_through_a_tunnel,
    raw_http_client_without_a_slash, urllib_changed_request])
def test_trap_checks_what_is_sent_not_only_what_was_built(production_trap, send, method, url):
    with pytest.raises(RuntimeError, match="not read-only"):
        send(method, url)
    assert production_trap
    production_trap.clear()


def test_trap_checks_data_added_when_a_url_is_opened(production_trap):
    with pytest.raises(RuntimeError, match="not read-only"):
        urllib.request.build_opener().open(SCHWAB_ORDERS, data=b"{}")
    production_trap.clear()


@pytest.mark.parametrize("url", [
    "https://not-sandbox.webull.com/trading/orders/place", "https://sandbox.webull.com.api.webull.com/trading/orders/place",
    "https://evil.sandbox.webull.com/trading/orders/place", "https://webull.com/trading/orders/place",
    "https://api.sandbox.webull.com@api.webull.com/trading/orders/place", "https://API.WEBULL.COM./trading/orders/place",
    "https://api.webull.com:8443/trading/orders/place", "https://api.webull.com/market-data/../trading/orders/place",
    "https://api.webull.com/market-data/stocks/bars/list/%2e%2e/%2e%2e/%2e%2e/%2e%2e/trading/orders/place"])
def test_trap_matches_the_exact_host_and_path(url):
    assert conftest.production_violation("POST", url)


def test_trap_knows_the_sandbox_hosts():
    for host in ("sandbox.webull.com", "api.sandbox.webull.com"):
        assert conftest.production_violation("POST", f"https://{host}/trading/orders/place") is None


@pytest.fixture(scope="module")
def module_level_attempt():
    """Runs before any function-scoped fixture."""
    try:
        httpx.Request("POST", PLACE)
    except RuntimeError as error:
        seen = [str(error), *conftest.VIOLATIONS]
        conftest.VIOLATIONS.clear()
        return seen
    return []


def test_trap_covers_module_and_session_fixtures(module_level_attempt):
    assert len(module_level_attempt) == 2 and "not read-only" in module_level_attempt[0]
