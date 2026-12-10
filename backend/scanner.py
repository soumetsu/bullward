"""Screen a frozen paper candidate before spending two chart calls."""
import json
from typing import Literal

from agents import Agent, OpenAIResponsesModel, Runner, RunConfig, ModelSettings
from openai import AsyncOpenAI
from pydantic import BaseModel

from .settings import setting


class Candidate(BaseModel):
    snapshot_id: str
    symbol: str
    signal: Literal["up", "down", "none"]


async def screen(snapshot):
    facts = snapshot["facts"]
    sma = facts["sma"]
    evidence = f'{facts["symbol"]} at {facts["decision_time"]}, SMA {sma["short"]}/{sma["long"]}'
    if snapshot["missing"]:
        return False, evidence + ". Incomplete snapshot."
    key = setting("OPENAI_API_KEY", "OPEN_API_KEY")
    if not key:
        return False, "Scanner requires an OpenAI key."
    async with AsyncOpenAI(api_key=key, timeout=15, max_retries=0) as client:
        agent = Agent(name="Paper scanner", output_type=Candidate,
                      model=OpenAIResponsesModel(model="gpt-4.1-mini", openai_client=client),
                      model_settings=ModelSettings(store=False),
                      instructions="Copy the snapshot ID and symbol. Select up or down only for the "
                                   "confirmed SMA crossover in this candle. Otherwise return none. "
                                   "A difference between averages alone is insufficient. Never place orders.")
        result = await Runner.run(agent, json.dumps(dict(snapshot_id=snapshot["id"], **facts)),
                                  max_turns=1, run_config=RunConfig(tracing_disabled=True))
    pick = result.final_output
    if (pick.snapshot_id, pick.symbol, pick.signal) != (
            snapshot["id"], facts["symbol"], sma["crossover"] or "none"):
        return False, evidence + ". Scanner mismatch. Rejected."
    if pick.signal == "none":
        return False, evidence + ". No candidate. Chart review skipped."
    return True, evidence + f". Confirmed {pick.signal} crossover. Selected for review."

