import asyncio

from httpx2 import ASGITransport, AsyncClient

from backend import demo, main


async def create(client):
    response = await client.post("/api/demo/session")
    assert response.status_code == 201
    data = response.json()
    return {"X-Demo-Session": data.pop("token")}, data


async def operate(client, headers, action, **fields):
    response = await client.post("/api/demo/command", headers=headers, json={"action": action, **fields})
    assert response.status_code == 200, response.text
    return response.json()


async def test_demo_replay_source_and_session_isolation(tmp_path, monkeypatch):
    path = tmp_path / "isolated.sqlite3"
    monkeypatch.setenv("INVEST_OBSERVATIONS_DB", str(path))
    main.migrate_database(path)
    async with (
        demo.lifespan(main.app),
        AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client,
    ):
        def database_files():
            return {item.name: item.read_bytes() for item in tmp_path.iterdir() if item.is_file()}

        before = database_files()
        first, initial = await create(client)
        second, independent = await create(client)
        assert first != second
        assert initial == independent
        assert initial["date"] == "2017-02-14"
        assert initial["symbols"] == list(demo.SYMBOLS)
        assert initial["first_date"] == "2017-01-03"
        assert initial["last_date"] == "2017-11-10"
        assert initial["bars"][0] == dict(
            timestamp="2017-01-03T00:00:00Z", open=221.88, high=222.66,
            low=220.74, close=222.07, volume=92392034,
        )
        for symbol in demo.SYMBOLS:
            current = (await client.get("/api/demo/session", headers=first, params={"symbol": symbol})).json()
            assert current["symbol"] == symbol
            assert len(current["bars"]) == 30
            assert current["bars"][-1]["timestamp"][:10] == current["date"]
        assert (await client.get("/api/demo/session", headers=first, params={"symbol": "QQQ"})).status_code == 422
        assert (await client.get("/api/demo/session")).status_code == 422
        assert (await client.get("/api/demo/session", headers={"X-Demo-Session": "a" * 43})).status_code == 404
        buy = await operate(client, first, "buy", shares=2)
        assert buy["fills"][0]["reason"] == "Manual"
        assert buy["positions"][0]["shares"] == 2
        assert (await client.get("/api/demo/session", headers=second)).json() == independent
        assert (await client.post("/api/demo/command", headers=second, json={"action": "sell"})).status_code == 409
        sell = await operate(client, first, "sell", shares=2)
        assert not sell["positions"]
        assert sell["cash"] < demo.STARTING_CASH

        async def replay():
            await operate(client, first, "reset")
            await operate(client, first, "start_automation", symbols=list(demo.SYMBOLS))
            fills = (await operate(client, first, "step"))["fills"]
            assert any(fill["symbol"] == "SPY" and fill["date"] == "2017-02-15" and fill["reason"] == "SMA entry" for fill in fills)
            for _ in range(18):
                snapshot = await operate(client, first, "step")
            return snapshot

        assert await replay() == await replay()
        assert (await client.delete("/api/demo/session", headers=first)).status_code == 204
        assert (await client.get("/api/demo/session", headers=first)).status_code == 404
        assert (await client.get("/api/demo/session", headers=second)).json() == independent
        assert database_files() == before


async def test_replay_runs_on_backend_and_pause_freezes(monkeypatch):
    monkeypatch.setattr(demo, "TICK_SECONDS", 0.001)
    replay = demo.Replay(automation_symbols=("SPY",))
    replay.task = asyncio.create_task(replay.run())
    try:
        async with asyncio.timeout(1):
            while replay.cursor == demo.FIRST_CURSOR:
                await asyncio.sleep(0.001)
        replay.pause()
        cursor = replay.cursor
        await asyncio.sleep(0.010)
        assert replay.cursor == cursor
        assert replay.fills[0]["reason"] == "SMA entry"
    finally:
        replay.pause()
