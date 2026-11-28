import asyncio
import os
import sqlite3
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path as FilePath
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Path, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from dashboard.market import SimNowReplay


CONTRACT = {
    "exchange": "SHFE",
    "instrument": "ag2701C9700",
    "underlying": "ag2701",
    "multiplier": 15,
}
PositionID = Annotated[int, Path(gt=0, le=2**63 - 1)]


class CapitalInput(BaseModel):
    capital: Decimal | None = Field(gt=0, max_digits=16, decimal_places=2)


class PositionInput(BaseModel):
    exchange: str
    instrument: str
    side: Literal["long", "short"]
    quantity: int = Field(strict=True, gt=0, le=1_000_000_000)
    entry_price: Decimal = Field(ge=0, max_digits=14, decimal_places=4)


@contextmanager
def connection(path):
    with closing(sqlite3.connect(path)) as database, database:
        database.row_factory = sqlite3.Row
        yield database


def amount(value):
    return format(value.normalize(), "f") if value is not None else None


def create_app(database_path, market, static_path=None):
    def update_subscriptions():
        with connection(database_path) as database:
            exists = database.execute("SELECT 1 FROM positions LIMIT 1").fetchone()
        market.subscribe({CONTRACT["instrument"], CONTRACT["underlying"]} if exists else set())

    @asynccontextmanager
    async def lifespan(app):
        database_path.parent.mkdir(parents=True, exist_ok=True)
        with connection(database_path) as database:
            database.executescript("""
                CREATE TABLE IF NOT EXISTS account (
                    id INTEGER PRIMARY KEY CHECK (id = 1), capital TEXT
                );
                CREATE TABLE IF NOT EXISTS positions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, exchange TEXT NOT NULL, instrument TEXT NOT NULL,
                    side TEXT NOT NULL, quantity INTEGER NOT NULL, entry_price TEXT NOT NULL
                );
            """)
        update_subscriptions()
        market.start()
        try:
            yield
        finally:
            market.close()

    app = FastAPI(lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    def dashboard_snapshot():
        with connection(database_path) as database:
            capital_row = database.execute("SELECT capital FROM account WHERE id = 1").fetchone()
            positions = database.execute("SELECT * FROM positions ORDER BY id").fetchall()
        capital = capital_row["capital"] if capital_row else None
        status, quotes = market.snapshot()
        rows, pnl_values = [], []
        for position in positions:
            quote = quotes.get(position["instrument"])
            underlying_quote = quotes.get(CONTRACT["underlying"])
            mark = pnl = None
            if quote and quote.bid is not None and quote.ask is not None and quote.bid <= quote.ask:
                mark = (Decimal(str(quote.bid)) + Decimal(str(quote.ask))) / 2
                direction = 1 if position["side"] == "long" else -1
                pnl = direction * position["quantity"] * CONTRACT["multiplier"] * (
                    mark - Decimal(position["entry_price"])
                )
                pnl_values.append(pnl)
            rows.append({
                **dict(position),
                "underlying": CONTRACT["underlying"],
                "multiplier": CONTRACT["multiplier"],
                "quote": asdict(quote) if quote else None,
                "underlying_quote": asdict(underlying_quote) if underlying_quote else None,
                "mark": amount(mark),
                "mark_source": "mid" if mark is not None else None,
                "pnl": amount(pnl),
            })
        total = sum(pnl_values, Decimal(0)) if pnl_values or not rows else None
        return {
            "contract": CONTRACT,
            "capital": capital,
            "market": {"source": "SimNow", "mode": "replay", "status": status},
            "summary": {
                "pnl": amount(total),
                "return_rate": amount(total / Decimal(capital)) if capital and total is not None else None,
                "count": len(rows),
                "valued_count": len(pnl_values),
            },
            "positions": rows,
        }

    @app.get("/api/dashboard")
    async def get_dashboard():
        return dashboard_snapshot()

    @app.put("/api/capital", status_code=204)
    async def set_capital(body: CapitalInput):
        with connection(database_path) as database:
            database.execute(
                "INSERT INTO account VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET capital = excluded.capital",
                (amount(body.capital),),
            )

    def position_values(body):
        instrument = body.instrument.strip()
        if body.exchange != CONTRACT["exchange"] or instrument.casefold() != CONTRACT["instrument"].casefold():
            raise HTTPException(422, "无法识别此合约")
        return body.exchange, CONTRACT["instrument"], body.side, body.quantity, amount(body.entry_price)

    @app.post("/api/positions", status_code=201)
    async def add_position(body: PositionInput):
        with connection(database_path) as database:
            position_id = database.execute(
                "INSERT INTO positions (exchange, instrument, side, quantity, entry_price) VALUES (?, ?, ?, ?, ?)",
                position_values(body),
            ).lastrowid
        update_subscriptions()
        return {"id": position_id}

    @app.put("/api/positions/{position_id}", status_code=204)
    async def edit_position(position_id: PositionID, body: PositionInput):
        with connection(database_path) as database:
            updated = database.execute(
                "UPDATE positions SET exchange = ?, instrument = ?, side = ?, quantity = ?, entry_price = ? WHERE id = ?",
                (*position_values(body), position_id),
            ).rowcount
        if not updated:
            raise HTTPException(404, "持仓已移除")
        update_subscriptions()

    @app.delete("/api/positions/{position_id}", status_code=204)
    async def delete_position(position_id: PositionID):
        with connection(database_path) as database:
            deleted = database.execute("DELETE FROM positions WHERE id = ?", (position_id,)).rowcount
        if not deleted:
            raise HTTPException(404, "持仓已移除")
        update_subscriptions()

    @app.websocket("/ws")
    async def stream(websocket: WebSocket):
        origin = websocket.headers.get("origin")
        if origin and origin != f"http://{websocket.headers.get('host')}":
            await websocket.close(code=1008)
            return
        await websocket.accept()
        try:
            while True:
                await websocket.send_json(dashboard_snapshot())
                await asyncio.sleep(1)
        except WebSocketDisconnect:
            pass

    if static_path is not None:
        @app.get("/", include_in_schema=False)
        async def index():
            return FileResponse(static_path / "index.html")

        app.mount("/assets", StaticFiles(directory=static_path, check_dir=False), name="assets")

    return app


app = create_app(
    FilePath(os.environ.get("DASHBOARD_DB", "data/account.sqlite3")),
    SimNowReplay(),
    FilePath(__file__).with_name("static"),
)
