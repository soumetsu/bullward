"""Offline daily replay. This router owns only ephemeral demo portfolios."""
import asyncio
import csv
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .risk import atr_stop_distance, average_true_range, size_entry

Symbol = Literal["SPY", "AAPL", "MSFT", "AMZN", "GOOGL", "META", "NVDA", "TSLA"]
SYMBOLS = ("SPY", "AAPL", "MSFT", "AMZN", "GOOGL", "META", "NVDA", "TSLA")
FIRST_CURSOR = 29
STARTING_CASH = 100_000
TICK_SECONDS = 1.25
IDLE_SECONDS = 30 * 60
MAX_SESSIONS = 256
IMPACT = 0.0005
SOURCE_URL = "https://www.kaggle.com/datasets/borismarjanovic/price-volume-data-for-all-us-stocks-etfs"
Token = Annotated[str, Header(alias="X-Demo-Session", min_length=43, max_length=43)]


@dataclass(frozen=True)
class Bar:
    timestamp: str
    open: float
    high: float
    low: float
    close: float
    volume: int


@lru_cache(maxsize=1)
def bars():
    data = {symbol: [] for symbol in SYMBOLS}
    with Path(__file__).with_name("demo_data").joinpath("bars.csv").open(newline="", encoding="utf-8") as source:
        for row in csv.DictReader(source):
            data[row["symbol"]].append(Bar(
                row["date"] + "T00:00:00Z", float(row["open"]), float(row["high"]),
                float(row["low"]), float(row["close"]), int(row["volume"]),
            ))
    calendars = {tuple(bar.timestamp for bar in rows) for rows in data.values()}
    if len(calendars) != 1 or len(calendars.pop()) <= FIRST_CURSOR:
        raise RuntimeError("Demo bars must share a complete replay calendar.")
    return {symbol: tuple(rows) for symbol, rows in data.items()}


@dataclass
class Position:
    shares: int
    entry: float
    stop: float = 0
    target: float = 0
    opened_at: int = 0


@dataclass
class Replay:
    cursor: int = FIRST_CURSOR
    cash: float = STARTING_CASH
    manual: dict = field(default_factory=dict)
    automated: dict = field(default_factory=dict)
    automation_symbols: tuple = ()
    automation_since: int = FIRST_CURSOR
    fills: list = field(default_factory=list)
    task: asyncio.Task | None = None
    touched: float = field(default_factory=monotonic)

    @property
    def finished(self):
        return self.cursor == len(bars()["SPY"]) - 1

    @property
    def equity(self):
        return self.cash + sum(
            position.shares * bars()[symbol][self.cursor].close
            for positions in (self.manual, self.automated)
            for symbol, position in positions.items()
        )

    def fill(self, symbol, side, quantity, reference, reason, *, stop_distance=0):
        positions = self.manual if reason == "Manual" else self.automated
        position = positions.get(symbol)
        price = round(reference * (1 + IMPACT if side == "buy" else 1 - IMPACT), 4)
        amount = round(price * quantity, 2)
        if side == "buy":
            if amount > self.cash:
                raise HTTPException(409, "Insufficient demo buying power.")
            self.cash = round(self.cash - amount, 2)
            positions[symbol] = Position(quantity, price, price - stop_distance, price + 2 * stop_distance, self.cursor)
            if position:
                shares = position.shares + quantity
                positions[symbol].shares = shares
                positions[symbol].entry = (position.entry * position.shares + price * quantity) / shares
        else:
            if not position or position.shares < quantity:
                raise HTTPException(409, "Insufficient demo shares.")
            self.cash = round(self.cash + amount, 2)
            position.shares -= quantity
            if position.shares == 0:
                del positions[symbol]
        self.fills.append(dict(
            id=len(self.fills) + 1, symbol=symbol, side=side, shares=quantity, price=price,
            date=bars()[symbol][self.cursor].timestamp[:10], reason=reason,
        ))

    def advance(self):
        if self.finished:
            return
        previous = self.cursor
        prior_equity = self.equity
        self.cursor += 1
        for symbol in SYMBOLS:
            history = bars()[symbol]
            bar = history[self.cursor]
            position = self.automated.get(symbol)
            prior = history[previous]
            window = history[previous - 20:previous + 1]
            closes = [item.close for item in window]
            above = sum(closes[-5:]) / 5 > sum(closes[-20:]) / 20
            was_above = sum(closes[-6:-1]) / 5 > sum(closes[:-1]) / 20
            if position is None and symbol in self.automation_symbols and above and (
                not was_above or self.automation_since == previous
            ) and prior.volume >= 100_000:
                distance = atr_stop_distance(average_true_range(
                    [item.high for item in window], [item.low for item in window], closes,
                ))
                if distance and bar.open > distance:
                    modeled_cost = round(bar.open * (1 + IMPACT), 4)
                    shares = size_entry(
                        prior_equity, 0.005, distance, price=modeled_cost,
                        cash=self.cash, slippage=bar.open * IMPACT,
                    )["quantity"]
                    if shares:
                        self.fill(symbol, "buy", shares, bar.open, "SMA entry", stop_distance=distance)
                        position = self.automated[symbol]
            if position is None:
                continue
            reason = None
            if bar.open <= position.stop:
                reference, reason = bar.open, "Stop"
            elif bar.open >= position.target:
                reference, reason = bar.open, "Target"
            elif symbol in self.automation_symbols and not above:
                reference, reason = bar.open, "SMA exit"
            elif self.cursor - position.opened_at >= 15:
                reference, reason = bar.open, "Time exit"
            elif bar.low <= position.stop:
                reference, reason = position.stop, "Stop"
            elif bar.high >= position.target:
                reference, reason = position.target, "Target"
            elif self.finished:
                reference, reason = bar.close, "End of replay"
            if reason:
                self.fill(symbol, "sell", position.shares, reference, reason)

    async def run(self):
        try:
            while not self.finished:
                await asyncio.sleep(TICK_SECONDS)
                if monotonic() - self.touched >= IDLE_SECONDS:
                    break
                self.advance()
        finally:
            if self.task is asyncio.current_task():
                self.task = None

    def pause(self):
        if self.task:
            self.task.cancel()
            self.task = None

    def snapshot(self, symbol):
        series = bars()[symbol]
        return dict(
            symbol=symbol, symbols=SYMBOLS, bars=[asdict(bar) for bar in series[:self.cursor + 1]],
            first_date=series[0].timestamp[:10], date=series[self.cursor].timestamp[:10],
            last_date=series[-1].timestamp[:10], finished=self.finished, playing=self.task is not None,
            cash=self.cash, equity=round(self.equity, 2), starting_cash=STARTING_CASH,
            automation_symbols=self.automation_symbols, fills=self.fills[-30:][::-1],
            positions=[
                dict(symbol=ticker, source=source, shares=position.shares, entry=position.entry,
                     market_value=round(position.shares * bars()[ticker][self.cursor].close, 2))
                for source, positions in (("Manual", self.manual), ("Automation", self.automated))
                for ticker, position in sorted(positions.items())
            ],
            provenance=dict(name="Huge Stock Market Dataset", url=SOURCE_URL, interval="1d", adjustment="Split and dividend adjusted"),
        )


@asynccontextmanager
async def lifespan(app):
    app.state.demo_sessions = {}
    try:
        yield
    finally:
        tasks = [replay.task for replay in app.state.demo_sessions.values() if replay.task]
        for replay in app.state.demo_sessions.values():
            replay.pause()
        await asyncio.gather(*tasks, return_exceptions=True)
        app.state.demo_sessions.clear()


router = APIRouter(prefix="/api/demo", lifespan=lifespan)


def get_replay(request, token):
    sessions = request.app.state.demo_sessions
    replay = sessions.get(token)
    if replay is not None and monotonic() - replay.touched >= IDLE_SECONDS:
        sessions.pop(token).pause()
        replay = None
    if replay is None:
        raise HTTPException(404, "Demo session expired. Start a new demo.")
    replay.touched = monotonic()
    return replay


@router.post("/session", status_code=201)
async def create_session(request: Request, response: Response):
    sessions = request.app.state.demo_sessions
    for token, replay in list(sessions.items()):
        if monotonic() - replay.touched >= IDLE_SECONDS:
            sessions.pop(token).pause()
    if len(sessions) >= MAX_SESSIONS:
        raise HTTPException(503, "Demo is busy. Try again shortly.")
    replay = Replay()
    token = token_urlsafe(32)
    initial = replay.snapshot("SPY")
    sessions[token] = replay
    response.headers["Cache-Control"] = "no-store"
    return {"token": token, **initial}


@router.get("/session")
async def read_session(request: Request, response: Response, token: Token, symbol: Symbol = "SPY"):
    response.headers["Cache-Control"] = "no-store"
    return get_replay(request, token).snapshot(symbol)


class Command(BaseModel):
    action: Literal["play", "pause", "step", "reset", "start_automation", "stop_automation", "buy", "sell"]
    symbol: Symbol = "SPY"
    symbols: list[Symbol] = Field(default_factory=list, max_length=len(SYMBOLS))
    shares: int = Field(default=1, ge=1, le=10_000, strict=True)


@router.post("/command")
async def apply_command(command: Command, request: Request, response: Response, token: Token):
    response.headers["Cache-Control"] = "no-store"
    replay = get_replay(request, token)
    match command.action:
        case "play":
            if not replay.finished and not replay.task:
                replay.task = asyncio.create_task(replay.run())
        case "pause":
            replay.pause()
        case "step":
            if replay.task:
                raise HTTPException(409, "Pause replay to advance a single session.")
            replay.advance()
        case "reset":
            replay.pause()
            replay = request.app.state.demo_sessions[token] = Replay()
        case "start_automation":
            if replay.finished or not command.symbols:
                raise HTTPException(409, "Select tickers and start before the end of replay.")
            replay.automation_symbols = tuple(dict.fromkeys(command.symbols))
            replay.automation_since = replay.cursor
        case "stop_automation":
            replay.automation_symbols = ()
        case "buy" | "sell":
            if replay.task:
                raise HTTPException(409, "Pause replay to place a manual demo order.")
            bar = bars()[command.symbol][replay.cursor]
            replay.fill(command.symbol, command.action, command.shares, bar.close, "Manual")
    return replay.snapshot(command.symbol)


@router.delete("/session", status_code=204)
async def end_session(request: Request, token: Token):
    replay = request.app.state.demo_sessions.pop(token, None)
    if replay:
        replay.pause()
