"""Opt-in live provider check using synthesized Windows speech and a fictional account."""
import asyncio
import base64
import json
import subprocess
from websockets.asyncio.client import connect


def speech(question):
    script = """
Add-Type -AssemblyName System.Speech
$voice = New-Object System.Speech.Synthesis.SpeechSynthesizer
$buffer = New-Object System.IO.MemoryStream
$format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000,16,1)
$voice.SetOutputToAudioStream($buffer,$format)
$voice.Speak([Console]::ReadLine())
$voice.Dispose()
[Convert]::ToBase64String($buffer.ToArray())
"""
    return base64.b64decode(subprocess.check_output(
        ["powershell.exe","-NoProfile","-Command",script],input=(question+"\n").encode()))


async def main():
    questions = [speech(q) for q in ("How many shares were bought?", "How much cash remained?")]
    async with connect("ws://127.0.0.1:5175/api/chat/voice",origin="http://127.0.0.1:5175") as ws:
        await ws.send(json.dumps({"fixture":"Simulated purchase of two SPY shares. Cash after fill was 700 dollars."}))
        assert json.loads(await asyncio.wait_for(ws.recv(),30))["ready"]
        for pcm in questions:
            audio = 0
            heard = answer = ""
            data = bytes(8000)+pcm+bytes(48000)
            for start in range(0,len(data),3200):
                await ws.send(data[start:start+3200])
                await asyncio.sleep(.1)
            async with asyncio.timeout(40):
                async for message in ws:
                    if isinstance(message,bytes):
                        audio += len(message)
                        continue
                    event = json.loads(message)
                    heard += event.get("inputTranscription",{}).get("text","")
                    answer += event.get("outputTranscription",{}).get("text","")
                    if event.get("turnComplete"):
                        break
            print(heard,answer,audio,"PCM bytes")
            assert heard and answer and audio


if __name__ == "__main__":
    asyncio.run(main())
