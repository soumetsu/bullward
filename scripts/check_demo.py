"""Readiness only. No model generation, microphone, paper action or brokerage request."""

import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from backend import chat, decisions, voice
from backend.settings import setting


def main():
    key = setting("OPENAI_API_KEY", "OPEN_API_KEY")
    if not key:
        print("Missing backend OpenAI key.")
        return 1
    try:
        request = Request("https://api.openai.com/v1/models", headers={"Authorization": "Bearer " + key})
        with urlopen(request, timeout=15) as response:
            available = {row["id"] for row in json.load(response)["data"]}
    except HTTPError as error:
        print("Model catalog returned HTTP", error.code)
        return 1
    except (OSError, ValueError, KeyError, TypeError):
        print("Could not read the OpenAI model catalog.")
        return 1
    models = (decisions.MODEL, chat.MODEL, voice.MODEL)
    for model in models:
        print(model, "listed" if model in available else "missing")
    print("Catalog only. Billing, model answers, live audio and device access remain untested.")
    return int(not set(models).issubset(available))


if __name__ == "__main__":
    raise SystemExit(main())
