"""Isolated assistant checks. --live uses paid providers and Windows synthesized speech."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from backend.assistant_data import lookup
from backend.observations import initialize_database
from backend.workspace import DEFAULT_PROFILE_ID as PROFILE


class VoiceClient:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.events = asyncio.Queue()

    async def accept(self):
        pass

    async def receive_text(self):
        return json.dumps({"profile_id": PROFILE, "book": "live"})

    async def receive(self):
        return await self.incoming.get()

    async def send_json(self, event):
        await self.events.put(event)

    async def send_bytes(self, data):
        await self.events.put(data)

    async def close(self, *args):
        await self.events.put({"closed": True})


def test_image():
    script = """
Add-Type -AssemblyName System.Drawing
$b = New-Object Drawing.Bitmap 640,320
$g = [Drawing.Graphics]::FromImage($b)
$g.Clear([Drawing.Color]::White)
$g.DrawString('4729',(New-Object Drawing.Font Arial,90),[Drawing.Brushes]::Black,60,60)
$s = New-Object IO.MemoryStream
$b.Save($s,[Drawing.Imaging.ImageFormat]::Jpeg)
[Convert]::ToBase64String($s.ToArray())
"""
    return subprocess.check_output(["powershell.exe","-NoProfile","-Command",script]).decode().strip()


async def live(db):
    from backend.chart_agent import ChartAgentRequest, run_chart_agent
    from backend.gemini_voice import relay
    from scripts.check_gemini_live import speech

    result = await run_chart_agent(db, ChartAgentRequest(profile_id=PROFILE, book="live",
        question="Look up my selected paper cash and the latest Webull SPY price with trade time."))
    print(result["answer"], result["error"], flush=True)
    reads = result["tools"].get("read_workstation", [])
    assert any(r.get("cash") == "1000" for r in reads)
    assert any(r.get("price") and r.get("bars") for r in reads)
    client = VoiceClient()
    task = asyncio.create_task(relay(client, db))
    try:
        assert (await asyncio.wait_for(client.events.get(),35)).get("ready")
        for kind, question in [
            ("portfolios","Check my selected paper portfolio. How much cash is there?"),
            ("market","Look up ticker SPY on Webull. Tell me the latest price."),
            ("chart","Use the chart tool now. Read the four digit number printed in the chart image.")]:
            data = bytes(8000) + speech(question) + bytes(48000)
            for start in range(0,len(data),3200):
                await client.incoming.put({"bytes":data[start:start+3200]})
                await asyncio.sleep(.1)
            answer, audio, reads = "", 0, []
            async with asyncio.timeout(60):
                while True:
                    event = await client.events.get()
                    if isinstance(event,bytes):
                        audio += len(event)
                        continue
                    assert not event.get("closed")
                    if event.get("requestChart"):
                        frame = {"chart":{"symbol":"TEST"},"jpeg":test_image()}
                        await client.incoming.put({"text":json.dumps(frame)})
                    if event.get("lookup") and not event.get("failed"):
                        reads.append(event["lookup"])
                    answer += event.get("outputTranscription",{}).get("text","")
                    if event.get("turnComplete"):
                        break
            print(reads,answer,audio,"PCM bytes",flush=True)
            assert kind in reads and answer and audio
            if kind == "chart":
                assert "4729" in "".join(c for c in answer if c.isdigit())
    finally:
        await client.incoming.put({})
        await task


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        db = Path(folder)/"assistant.sqlite"
        initialize_database(db)
        def read(kind, query="", profile=PROFILE):
            return lookup(db, profile, "live", kind, query)
        assert read("portfolios","Default")["cash"] == "1000"
        assert read("portfolios",profile="other")["paper_portfolios"] == []
        assert all("error" in read(k) for k in ("chart","market","trade"))
        with patch("backend.webull.snapshot",return_value={"price":101,"time":1000}), \
             patch("backend.webull.stock_minutes",return_value=[{"time":1,"close":100}]):
            result = read("market","spy")
            assert result["price"] == 101 and result["bars"][0]["close"] == 100
        print("PASS profile isolation, unavailable chart, invalid calls and controlled quote")
        if "--live" in sys.argv:
            asyncio.run(live(db))
