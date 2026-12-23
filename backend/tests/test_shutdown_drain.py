"""Prompt 87 H11 (R1 G10): shutdown drains in-flight worker threads before unbinding the resolver and closing
clients, and one failed background task never skips the remaining cleanup."""

import asyncio
import threading
from unittest.mock import patch

import pytest

from backend import data_source, main


def run_shutdown(make_tasks, *, release_after=None):
    order = []
    release = threading.Event()

    def worker():
        release.wait(5)
        order.append("thread_done")

    async def closer(name):
        order.append(name)

    async def scenario():
        tasks = make_tasks(worker)
        await asyncio.sleep(0.05)   # let the tasks start their threads
        if release_after is not None:
            threading.Timer(release_after, release.set).start()
        stop = asyncio.Event()
        resolver = data_source.get_resolver()
        with patch.object(main.news, "aclose", lambda: closer("news")), \
                patch.object(main.schwab.get_client(), "aclose", lambda: closer("schwab")), \
                patch.object(main.webull, "aclose_http_client", lambda: closer("webull")), \
                patch.object(main, "finish_exit_work", lambda timeout: order.append("exit_work") or True), \
                patch.object(main.webull, "close_http_client", lambda timeout: order.append("lanes") or True), \
                patch.object(resolver, "bind_loop", lambda loop: order.append(("unbind", loop))):
            await main._shutdown(tasks, stop)
        return stop.is_set()

    stopped = asyncio.run(scenario())
    return order, stopped


def test_clients_close_only_after_an_in_flight_thread_finishes():
    def tasks(worker):
        return [asyncio.ensure_future(asyncio.to_thread(worker))]

    order, stopped = run_shutdown(tasks, release_after=0.2)
    assert stopped
    assert order == ["thread_done", "exit_work", "lanes", ("unbind", None), "news", "schwab", "webull"]


def test_a_failed_task_does_not_skip_draining_or_closing():
    async def broken():
        raise RuntimeError("background task died earlier")

    def tasks(worker):
        return [asyncio.ensure_future(broken()), asyncio.ensure_future(asyncio.to_thread(worker))]

    order, _ = run_shutdown(tasks, release_after=0.1)
    assert order == ["thread_done", "exit_work", "lanes", ("unbind", None), "news", "schwab", "webull"]


def test_drain_is_bounded():
    def tasks(worker):
        return [asyncio.ensure_future(asyncio.to_thread(worker))]

    with patch.object(main, "SHUTDOWN_DRAIN_SECONDS", 0.2), pytest.warns(RuntimeWarning, match="joining"):
        order, _ = run_shutdown(tasks, release_after=None)   # the thread is never released in time
    assert order[:6] == ["exit_work", "lanes", ("unbind", None), "news", "schwab", "webull"]


def test_a_task_that_waits_for_its_thread_on_cancel_cannot_stretch_the_budget():
    """AC-6: the standing supervisor awaits its worker when cancelled; clients still close within the one budget."""
    import warnings

    def tasks(worker):
        async def supervisor():
            job = asyncio.ensure_future(asyncio.to_thread(worker))
            try:
                await asyncio.shield(job)
            except asyncio.CancelledError:
                await job          # the shape of standing's supervisor and the scanner's _run_thread
                raise
        return [asyncio.ensure_future(supervisor())]

    with patch.object(main, "SHUTDOWN_DRAIN_SECONDS", 0.2), warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        order, _ = run_shutdown(tasks, release_after=1.5)
    assert order.index("news") < order.index("thread_done")
    assert order[order.index(("unbind", None)):order.index(("unbind", None)) + 4] == \
        [("unbind", None), "news", "schwab", "webull"]


def test_a_slow_refresh_cancellation_cannot_stretch_the_budget():
    """AC2-4: the recommendation refresh shares the one shutdown budget, even if its own cancellation is slow."""
    import time
    import warnings

    async def slow_refresh_shutdown():
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            await asyncio.sleep(0.6)   # cleanup that outlives the budget
            raise

    started = time.monotonic()
    with patch.object(main, "SHUTDOWN_DRAIN_SECONDS", 0.1), \
            patch.object(main.recommend.REFRESH, "shutdown", slow_refresh_shutdown), warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        order, _ = run_shutdown(lambda worker: [], release_after=None)
    assert time.monotonic() - started < 0.5
    assert order == ["exit_work", "lanes", ("unbind", None), "news", "schwab", "webull"]


def test_a_running_webull_lane_is_not_waited_on_twice():
    """AE3-2: after the bounded lane close reports a running request, the final client close must not wait for that
    same lane again without the budget (aclose polls until the lane thread ends)."""
    import time

    from backend import webull

    release, started = threading.Event(), threading.Event()

    async def work():
        started.set()
        while not release.is_set():
            await asyncio.sleep(0.005)

    async def nothing():
        return None

    async def scenario():
        running = webull._order_pool.submit(work())
        assert started.wait(1)
        timer = threading.Timer(0.45, release.set)
        timer.start()
        try:
            with patch.object(main, "SHUTDOWN_DRAIN_SECONDS", 0.08), \
                    patch.object(main.recommend.REFRESH, "shutdown", nothing), \
                    patch.object(main.news, "aclose", nothing), \
                    patch.object(main.schwab.get_client(), "aclose", nothing):
                start = time.monotonic()
                await main._shutdown([], asyncio.Event())
                elapsed = time.monotonic() - start
            assert elapsed < 0.2, elapsed
        finally:
            release.set()
            timer.cancel()
            running.result(1)
            webull.close_http_client()

    asyncio.run(scenario())
