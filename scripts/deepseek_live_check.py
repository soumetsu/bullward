"""Manual, synthetic DeepSeek acceptance check. Run with python -m scripts.deepseek_live_check."""

import argparse
import asyncio
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from time import perf_counter

import httpx2 as httpx
from pydantic import BaseModel, Field
import uvicorn

from backend import ai_router, database, news, quick_scanner, scanner, settings


class ChatAnswer(BaseModel):
    answer: str = Field(min_length=1, max_length=400)


class StrategyAnswer(BaseModel):
    strategy: str
    note: str = Field(max_length=150)


async def _health(path):
    os.environ["INVEST_OBSERVATIONS_DB"] = str(path)
    from backend.main import app
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(20):
                while not server.started and not task.done():
                    await asyncio.sleep(0.05)
                async with httpx.AsyncClient(timeout=15) as client:
                    response = await client.get(f"http://127.0.0.1:{port}/api/ai/providers/health")
                    response.raise_for_status()
            data = response.json()
            provider = data["deepseek"]
            balance = provider["balance"] or {}
            amounts = []
            for row in balance.get("balances", []):
                if row["currency"] in ("USD", "CNY"):
                    try:
                        amounts.append(f"{row['currency']} {Decimal(row['total_balance']):.2f}")
                    except InvalidOperation:
                        continue
            print(f"Health on isolated port {port}: HTTP {response.status_code}, "
                  f"DeepSeek configured={provider['configured']}, available={balance.get('is_available')}, "
                  f"balance={', '.join(amounts) or 'unknown'}, OpenAI configured={data['openai']['configured']}")
            return balance.get("is_available") is True
        finally:
            server.should_exit = True
            await task


async def run(root):
    accounting = root / "accounting.sqlite3"
    database.migrate_database(accounting)
    ai_router.configure(accounting)
    ai_router.update_settings(daily_cap_usd=0.05)
    requests = [
        ("scanner_screen", scanner.INSTRUCTIONS,
         {"symbol": "SPY", "interval": "5m", "close": 500, "signals": {"sma": "up"}}, scanner.Screen),
        ("news_relevance", news.NEWS_JUDGE_INSTRUCTIONS,
         {"symbol": "SPY", "headlines": "A fictional central bank holds rates steady."}, news.NewsVerdict),
        ("chat_agent", "Explain WAIT for a fictional paper chart. Return one short JSON answer.",
         {"question": "What does wait mean?", "symbol": "SPY"}, ChatAnswer),
        ("rapid_scan", quick_scanner.INSTRUCTIONS,
         {"tickers": [{"symbol": "SPY", "change_pct": 2.1, "trend": "up", "signals": "sma up", "score": 3}]},
         quick_scanner.Labels),
    ]
    if "strategy_check" in ai_router.TASKS:
        requests.append(("strategy_check", "Choose the fictional strategy 'sma' and give a short JSON note.",
                         {"symbol": "SPY", "interval": "5m", "signals": {"sma": "up"}}, StrategyAnswer))
    print("| Route | Latency ms | Input tokens | Output tokens | Est. USD | Valid | Fallback | Result |")
    print("| --- | ---: | ---: | ---: | ---: | --- | --- | --- |")
    all_valid = True
    for task, instructions, payload, schema in requests:
        ai_router.update_settings(task=task, provider=ai_router.DEEPSEEK, fallback=ai_router.NONE)
        start = perf_counter()
        result = await ai_router.ask_json(task, instructions=instructions, payload=payload, schema=schema)
        valid = result.output is not None
        all_valid &= valid
        print(f"| {task} | {(perf_counter() - start) * 1000:.0f} | {result.input_tokens} | {result.output_tokens} | "
              f"{result.est_cost_usd:.8f} | {valid} | {result.fallback} | {result.error or result.provider} |", flush=True)
    spent = ai_router.task_settings()["cap"]["spent_usd"]
    print(f"Accounted total: USD {spent:.6f} / 0.05")
    return (await _health(root / "health.sqlite3")) and all_valid and spent <= 0.05


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, help="Read the DeepSeek key from this local ignored settings file.")
    args = parser.parse_args()
    if args.env_file:
        settings.ENV_FILE = args.env_file
    if not ai_router.configured(ai_router.DEEPSEEK):
        parser.exit(2, "DeepSeek key missing. Set DEEPSEEK_API_KEY or pass --env-file.\n")
    for key in ai_router.KEY_NAMES[ai_router.OPENAI]:
        os.environ[key] = ""
    os.environ["INVEST_LIVE_FEED"] = "0"
    os.environ["BULLWARD_AI_PRICES"] = ""
    os.environ[ai_router.FAST_MODEL_SETTING] = ai_router.DEFAULT_FAST_MODEL
    folder = Path(".bullward-local")
    folder.mkdir(exist_ok=True)
    try:
        with TemporaryDirectory(prefix="deepseek-live-", dir=folder) as temp:
            return 0 if asyncio.run(run(Path(temp).resolve())) else 1
    except Exception as error:
        print(f"Live check stopped ({type(error).__name__}).")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
