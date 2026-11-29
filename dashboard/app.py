import asyncio
import os
import sqlite3
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path as FilePath
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Path, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from dashboard.catalog import (
    ETF_OPTION_PRODUCT, EXCHANGES, SECURITIES_EXCHANGES, SILVER_REPLAY, Contract, ContractCatalog, fetch_public,
)
from dashboard.market import CtpReplay
from dashboard.market_routing import ETF_SOURCE, FUTURES_SOURCE, MarketRouter, PositionInstruments
from dashboard.products import PRODUCTS
from dashboard.snapshots import SinaSnapshots
from dashboard.valuation import PositionForValuation, value_account


PositionID = Annotated[int, Path(gt=0, le=2**63 - 1)]
Symbol = Annotated[str, Query(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_+-]+$")]


class CapitalInput(BaseModel):
    capital: Decimal | None = Field(gt=0, max_digits=16, decimal_places=2)


class PositionInput(BaseModel):
    exchange: str = Field(max_length=8)
    instrument: str = Field(max_length=80)
    side: Literal["long", "short"]
    quantity: int = Field(strict=True, gt=0, le=1_000_000_000)
    entry_price: Decimal = Field(ge=0, max_digits=14, decimal_places=4)


@contextmanager
def connection(path):
    with closing(sqlite3.connect(path)) as database, database:
        database.row_factory = sqlite3.Row
        yield database


def amount(value):
    # 金额以十进制字符串返回，避免序列化成浮点数时引入舍入误差。
    return format(value.normalize(), "f") if value is not None else None


def save_contract(database, contract):
    database.execute(
        """INSERT INTO contracts VALUES (:exchange, :instrument, :product, :name, :month, :expiry,
                                        :underlying, :multiplier, :option_type, :strike)
           ON CONFLICT(exchange, instrument) DO UPDATE SET
               product = excluded.product, name = excluded.name, month = excluded.month, expiry = excluded.expiry,
               underlying = excluded.underlying, multiplier = excluded.multiplier,
               option_type = excluded.option_type, strike = excluded.strike""",
        asdict(contract),
    )


def validate_exchange(exchange):
    if exchange not in EXCHANGES:
        raise HTTPException(422, "无法识别此交易所")


def picker_product(row):
    # OpenCTP 将同一交易所的 ETF 期权归入 ETF_O。录入下拉用标的代码细分品种。
    return row["underlying"] if row["product"] == ETF_OPTION_PRODUCT else row["product"]


def position_instruments(row):
    return PositionInstruments(row["exchange"], row["instrument"], row["underlying"])


def create_app(database_path, market, static_path=None, catalog=None, *, etf_market=None, quote_mode="replay"):
    if catalog is None:
        catalog = ContractCatalog()
    market_router = MarketRouter(market, etf=etf_market, mode=quote_mode)

    def update_subscriptions():
        with connection(database_path) as database:
            holdings = database.execute("""
                SELECT DISTINCT p.exchange, p.instrument, c.underlying
                FROM positions AS p JOIN contracts AS c USING (exchange, instrument)
            """).fetchall()
        market_router.replace_subscriptions(position_instruments(holding) for holding in holdings)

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
                CREATE TABLE IF NOT EXISTS contracts (
                    exchange TEXT NOT NULL, instrument TEXT NOT NULL, product TEXT NOT NULL,
                    name TEXT NOT NULL, month TEXT NOT NULL, expiry TEXT NOT NULL, underlying TEXT NOT NULL,
                    multiplier INTEGER NOT NULL, option_type TEXT NOT NULL, strike REAL,
                    PRIMARY KEY (exchange, instrument)
                );
            """)
            if not database.execute(
                "SELECT 1 FROM contracts WHERE exchange = ? AND instrument = ?",
                (SILVER_REPLAY.exchange, SILVER_REPLAY.instrument),
            ).fetchone():
                save_contract(database, SILVER_REPLAY)
        update_subscriptions()
        with market_router.running():
            yield

    app = FastAPI(lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    def dashboard_snapshot():
        # HTTP 查询和每秒 WebSocket 推送共用这套估值口径。
        with connection(database_path) as database:
            capital_row = database.execute("SELECT capital FROM account WHERE id = 1").fetchone()
            positions = database.execute("""
                SELECT p.*, c.product, c.name, c.month, c.expiry, c.underlying, c.multiplier,
                       c.option_type, c.strike
                FROM positions AS p JOIN contracts AS c USING (exchange, instrument)
                ORDER BY p.id
            """).fetchall()
        capital = capital_row["capital"] if capital_row else None
        market_snapshot = market_router.snapshot(position_instruments(position) for position in positions)
        rows = []
        valuation_positions = []
        for position, quotes in zip(positions, market_snapshot.positions, strict=True):
            quote = quotes.quote
            underlying_quote = quotes.underlying_quote
            valuation_positions.append(PositionForValuation(
                side=position["side"],
                quantity=position["quantity"],
                multiplier=position["multiplier"],
                entry_price=Decimal(position["entry_price"]),
                is_option=bool(position["option_type"]),
                quote=quote,
                underlying_quote=underlying_quote,
            ))
            rows.append({
                **dict(position),
                "product": picker_product(position),
                "replay_supported": quotes.source is not None,
                "quote_source": quotes.source,
                "quote_mode": quote_mode,
                "quote": asdict(quote) if quote else None,
                "underlying_quote": asdict(underlying_quote) if underlying_quote else None,
            })
        valuation = value_account(
            Decimal(capital) if capital is not None else None, valuation_positions, quote_mode=quote_mode,
        )
        for row, valued in zip(rows, valuation.positions, strict=True):
            row.update(mark=amount(valued.mark), mark_source=valued.mark_source, pnl=amount(valued.pnl))
        return {
            "contract": asdict(SILVER_REPLAY),
            "capital": capital,
            "market": {
                "source": market_snapshot.primary.source,
                "mode": market_snapshot.primary.mode,
                "status": market_snapshot.primary.status,
                "feeds": [asdict(feed) for feed in market_snapshot.feeds],
            },
            "summary": {
                "pnl": amount(valuation.pnl),
                "return_rate": amount(valuation.return_rate),
                "count": len(rows),
                "valued_count": valuation.valued_count,
                "estimated_equity": amount(valuation.estimated_equity),
                "gross_exposure": amount(valuation.gross_exposure),
                "gross_leverage": amount(valuation.gross_leverage),
                "leverage_covered_count": valuation.leverage_covered_count,
            },
            "positions": rows,
        }

    @app.get("/api/dashboard")
    async def get_dashboard():
        return dashboard_snapshot()

    @app.get("/api/contracts/exchanges")
    def exchanges():
        return [{"code": code, "name": name} for code, name in EXCHANGES.items()]

    @app.get("/api/contracts/products")
    async def products(exchange: str):
        validate_exchange(exchange)
        return {"items": [{"code": code, "name": name} for code, name in PRODUCTS[exchange].items()]}

    @app.get("/api/contracts")
    def contracts(exchange: str, product: Symbol):
        validate_exchange(exchange)
        if product not in PRODUCTS[exchange]:
            raise HTTPException(422, "无法识别此品种")
        provider_product = ETF_OPTION_PRODUCT if exchange in SECURITIES_EXCHANGES else product
        remote, unavailable = catalog.contracts(exchange, provider_product)
        with connection(database_path) as database:
            saved = database.execute(
                "SELECT * FROM contracts WHERE exchange = ? AND product = ?", (exchange, provider_product),
            ).fetchall()
        listed = {row["instrument"]: dict(row) for row in saved}
        listed.update({row.instrument: asdict(row) for row in remote})
        items = [{**row, "product": product} for row in listed.values() if picker_product(row) == product]
        return {"items": sorted(items, key=lambda row: (row["month"], row["instrument"])),
                "unavailable": unavailable}

    @app.put("/api/capital", status_code=204)
    async def set_capital(body: CapitalInput):
        with connection(database_path) as database:
            database.execute(
                "INSERT INTO account VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET capital = excluded.capital",
                (amount(body.capital),),
            )

    async def resolve_contract(body):
        validate_exchange(body.exchange)
        instrument = body.instrument.strip()
        # 本地保存的合约资料允许用户在 OpenCTP 暂不可用时仍编辑已录入持仓。
        with connection(database_path) as database:
            saved = database.execute(
                "SELECT * FROM contracts WHERE exchange = ? AND instrument = ? COLLATE NOCASE",
                (body.exchange, instrument),
            ).fetchone()
        if saved:
            return Contract(**saved)
        contract, unavailable = await run_in_threadpool(catalog.find, body.exchange, instrument)
        if contract:
            return contract
        if unavailable:
            raise HTTPException(503, "OpenCTP 合约目录暂不可用，请稍后重试")
        raise HTTPException(422, "无法识别此合约")

    def position_values(body, contract):
        return contract.exchange, contract.instrument, body.side, body.quantity, amount(body.entry_price)

    @app.post("/api/positions", status_code=201)
    async def add_position(body: PositionInput):
        contract = await resolve_contract(body)
        with connection(database_path) as database:
            save_contract(database, contract)
            position_id = database.execute(
                "INSERT INTO positions (exchange, instrument, side, quantity, entry_price) VALUES (?, ?, ?, ?, ?)",
                position_values(body, contract),
            ).lastrowid
        update_subscriptions()
        return {"id": position_id}

    @app.put("/api/positions/{position_id}", status_code=204)
    async def edit_position(position_id: PositionID, body: PositionInput):
        contract = await resolve_contract(body)
        with connection(database_path) as database:
            updated = database.execute(
                "UPDATE positions SET exchange = ?, instrument = ?, side = ?, quantity = ?, entry_price = ? WHERE id = ?",
                (*position_values(body, contract), position_id),
            ).rowcount
            if not updated:
                raise HTTPException(404, "持仓已移除")
            save_contract(database, contract)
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


configured_mode = os.environ.get("DASHBOARD_QUOTE_MODE", "latest")
if configured_mode == "latest":
    futures_feed = SinaSnapshots()
    etf_feed = SinaSnapshots(securities=True)
elif configured_mode == "replay":
    futures_feed = CtpReplay(FUTURES_SOURCE, "tcp://182.254.243.31:40011", "ctp")
    etf_feed = CtpReplay(ETF_SOURCE, "tcp://trading.openctp.cn:30011", "openctp_tts.thostmduserapi", encode_symbols=True)
else:
    raise ValueError("DASHBOARD_QUOTE_MODE must be latest or replay")

app = create_app(
    FilePath(os.environ.get("DASHBOARD_DB", "data/account.sqlite3")),
    futures_feed,
    FilePath(__file__).with_name("static"),
    ContractCatalog(fetch_public),
    etf_market=etf_feed,
    quote_mode=configured_mode,
)
