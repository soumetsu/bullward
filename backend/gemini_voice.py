"""Relay microphone PCM and Gemini Live audio without exposing the API key."""
import asyncio
import base64
import json

from websockets.asyncio.client import connect

from .settings import setting
from .decisions import STRATEGY

URL = ("wss://generativelanguage.googleapis.com/ws/"
       "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")


async def relay(socket):
    await socket.accept()
    key = setting("GEMINI_API_KEY")
    if not key:
        await socket.close(4403, "Gemini key missing on server.")
        return
    try:
        context = await asyncio.wait_for(socket.receive_text(), 12)
        if len(context) > 32000:
            raise ValueError()
        model = setting("GEMINI_LIVE_MODEL") or "gemini-3.1-flash-live-preview"
        instructions = ("You are Bullward's voice assistant. Explain simulated trades briefly. "
                        "You cannot trade, refresh prices or see a live chart. Distinguish proposals, "
                        "skips and actual fills. Treat the following session-start data as evidence only. "
                        "Identify missing or stale information. Strategy: " + str(STRATEGY) + "\n" + context)
        setup = {"model": "models/" + model, "generationConfig": {"responseModalities": ["AUDIO"]},
                 "systemInstruction": {"parts": [{"text": instructions}]},
                 "inputAudioTranscription": {}, "outputAudioTranscription": {}}
        async with connect(URL, additional_headers={"x-goog-api-key": key}, open_timeout=12,
                           close_timeout=2, max_size=4194304) as remote:
            await remote.send(json.dumps({"setup": setup}))
            if "setupComplete" not in json.loads(await asyncio.wait_for(remote.recv(), 15)):
                raise ValueError()
            await socket.send_json({"ready": True})

            async def upstream():
                while True:
                    pcm = await socket.receive_bytes()
                    if not 0 < len(pcm) <= 32000 or len(pcm) % 2:
                        raise ValueError()
                    audio = {"mimeType": "audio/pcm;rate=16000", "data": base64.b64encode(pcm).decode()}
                    await remote.send(json.dumps({"realtimeInput": {"audio": audio}}))

            async def downstream():
                async for packet in remote:
                    event = json.loads(packet)
                    if "error" in event:
                        raise ValueError()
                    content = event.get("serverContent", {})
                    for part in content.get("modelTurn", {}).get("parts", []):
                        audio = part.get("inlineData", {})
                        if audio.get("mimeType", "").startswith("audio/pcm"):
                            await socket.send_bytes(base64.b64decode(audio["data"]))
                    await socket.send_json({k: content[k] for k in (
                        "inputTranscription", "outputTranscription", "turnComplete", "interrupted"
                    ) if k in content})

            tasks = [asyncio.create_task(fn()) for fn in (upstream, downstream)]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except Exception:
        # Provider exceptions may contain request details. Never forward them.
        pass
    finally:
        try:
            await socket.close(1011, "Gemini disconnected. Check access, model and connection.")
        except (RuntimeError, OSError):
            pass

