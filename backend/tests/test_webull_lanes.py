"""Order traffic has its own Webull lane, and protective work goes first inside a lane (G11)."""

from threading import Event, Thread
import time

import pytest

from backend import webull


@pytest.fixture
def lanes(monkeypatch):
    monkeypatch.setenv("WEBULL_API_KEY", "k")
    monkeypatch.setenv("WEBULL_API_SECRET", "s")
    monkeypatch.setenv("WEBULL_PAPER_API_KEY", "k")
    monkeypatch.setenv("WEBULL_PAPER_API_SECRET", "s")
    webull.close_http_client()
    seen, started, release = [], Event(), Event()

    async def handler(request):
        name = request.url.params.get("name") or request.url.path
        seen.append(name)
        if name == "slow":
            started.set()
            while not release.is_set():
                await webull.asyncio.sleep(0.005)
        return webull.httpx.Response(200, json=[{"ok": True}])

    webull.install_http_transport(webull.httpx.MockTransport(handler))
    yield seen, started, release
    release.set()
    webull.install_http_transport(None)
    webull.close_http_client()


def call(path, name, paper=True, level=None):
    def run():
        if level is None:
            webull._market_request(path, {"name": name}, paper=paper)
        else:
            with webull.priority(level):
                webull._market_request(path, {"name": name}, paper=paper)
    thread = Thread(target=run)
    thread.start()
    return thread


@pytest.mark.thread
def test_an_order_does_not_wait_behind_a_slow_market_data_call(lanes):
    seen, started, release = lanes
    slow = call(webull.SNAPSHOTS, "slow", paper=False)
    assert started.wait(5)
    order = call("/trading/orders/cancel", "cancel")
    order.join(2)
    assert not order.is_alive() and seen == ["slow", "cancel"]
    release.set()
    slow.join(5)


@pytest.mark.thread
def test_protective_requests_go_before_queued_routine_requests(lanes):
    seen, started, release = lanes
    threads = [call("/trading/orders/get", "slow")]
    assert started.wait(5)
    threads += [call("/trading/orders/get", f"poll{n}") for n in range(3)]
    while webull._order_pool._jobs.qsize() < 3:
        time.sleep(0.005)
    threads.append(call("/trading/orders/place", "protect", level=webull.PROTECTIVE))
    while webull._order_pool._jobs.qsize() < 4:
        time.sleep(0.005)
    release.set()
    for thread in threads:
        thread.join(5)
    assert seen[:2] == ["slow", "protect"] and len(seen) == 5


@pytest.mark.thread
def test_a_routine_request_is_overtaken_only_a_few_times(lanes):
    seen, started, release = lanes
    threads = [call("/trading/orders/get", "slow")]
    assert started.wait(5)
    threads.append(call("/trading/orders/cancel", "expiry"))
    waiting(1)
    for n in range(8):
        threads.append(call("/trading/orders/get", f"protect{n}", level=webull.PROTECTIVE))
        waiting(2 + n)
    release.set()
    for thread in threads:
        thread.join(5)
    assert seen.index("expiry") == 1 + webull.MAX_JUMPS and len(seen) == 10


def waiting(count):
    while webull._order_pool._jobs.qsize() < count:
        time.sleep(0.005)


def background(name):
    """Start one request; returns (thread, list that receives its result or error)."""
    out = []

    def run():
        try:
            out.append(webull._market_request("/trading/orders/place", {"name": name}, paper=True))
        except webull.WebullError as error:
            out.append(error)

    thread = Thread(target=run)
    thread.start()
    return thread, out


@pytest.mark.thread
def test_a_request_that_waited_too_long_is_withdrawn_unsent(lanes, monkeypatch):
    seen, started, release = lanes
    slow, running = background("slow")
    assert started.wait(5)
    monkeypatch.setattr(webull._order_pool, "queue_seconds", 0.05)
    place, expired = background("place")
    place.join(5)
    assert expired[0].sent is False
    release.set()
    slow.join(5)
    assert running == [[{"ok": True}]]
    webull._market_request("/trading/orders/get", {"name": "after"}, paper=True)
    assert seen == ["slow", "after"]


@pytest.mark.thread
def test_closing_a_lane_resolves_every_request_once(lanes):
    seen, started, release = lanes
    slow, running = background("slow")
    assert started.wait(5)
    queued = [background(f"queued{n}") for n in range(3)]
    waiting(3)
    closer = Thread(target=webull.close_http_client)
    closer.start()
    for thread, out in queued:
        thread.join(5)
        assert not thread.is_alive() and out[0].sent is False
    with pytest.raises(webull.WebullError) as refused:               # still closing: no new work, no reopened client
        webull._market_request("/trading/orders/place", {"name": "new"}, paper=True)
    assert refused.value.sent is False
    release.set()
    slow.join(5)
    closer.join(5)
    assert running == [[{"ok": True}]] and seen == ["slow"] and webull._order_pool._current is None


def test_a_connection_that_never_opened_counts_as_unsent(lanes):
    def refuse(request):
        raise webull.httpx.ConnectError("no route")

    def drop(request):
        raise webull.httpx.ReadTimeout("no reply")

    for handler, sent in ((refuse, False), (drop, True)):
        webull.install_http_transport(webull.httpx.MockTransport(handler))
        with pytest.raises(webull.WebullError) as caught:
            webull._market_request("/trading/orders/place", {}, paper=True)
        assert (caught.value.status, caught.value.sent) == ("unavailable", sent)


@pytest.mark.thread
def test_closing_the_lanes_respects_one_shared_time_limit(lanes):
    seen, started, release = lanes
    slow, _ = background("slow")
    assert started.wait(5)
    begun = time.monotonic()
    assert webull.close_http_client(timeout=0.1) is False      # a request is still running
    assert time.monotonic() - begun < 1
    release.set()
    slow.join(5)
    assert webull.close_http_client(timeout=5) is True
