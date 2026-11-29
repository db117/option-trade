import asyncio
import os
import sqlite3
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager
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
from dashboard.products import PRODUCTS
from dashboard.snapshots import SinaSnapshots


PositionID = Annotated[int, Path(gt=0, le=2**63 - 1)]
Symbol = Annotated[str, Query(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_+-]+$")]
FUTURES_SOURCE = "SimNow"
ETF_SOURCE = "OpenCTP TTS"
SNAPSHOT_SOURCE = "新浪财经"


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


def gross_position_exposure(position, mark, quote, underlying_quote):
    units = position["quantity"] * position["multiplier"]
    if not position["option_type"]:
        return abs(mark * units) if mark is not None else None
    if (quote is None or quote.delta is None or underlying_quote is None or underlying_quote.last is None
            or quote.action_day != underlying_quote.action_day):
        return None
    # 总敞口按持仓取绝对值后汇总，多空仓位不在这里抵消。
    return abs(Decimal(str(quote.delta)) * Decimal(str(underlying_quote.last)) * units)


def create_app(database_path, market, static_path=None, catalog=None, *, etf_market=None, quote_mode="replay"):
    if catalog is None:
        catalog = ContractCatalog()
    feeds = {FUTURES_SOURCE: market}
    if etf_market is not None:
        feeds[ETF_SOURCE] = etf_market

    def quote_source(source):
        return SNAPSHOT_SOURCE if quote_mode == "latest" else source

    def update_subscriptions():
        # 每次从当前持仓重算订阅集合。同一合约或标的被多笔持仓共用时只订阅一次。
        with connection(database_path) as database:
            holdings = database.execute("""
                SELECT DISTINCT p.exchange, p.instrument, c.underlying
                FROM positions AS p JOIN contracts AS c USING (exchange, instrument)
            """).fetchall()
        instruments = {source: set() for source in feeds}
        for holding in holdings:
            is_etf = holding["exchange"] in SECURITIES_EXCHANGES
            source = ETF_SOURCE if is_etf else FUTURES_SOURCE
            if source not in instruments:
                continue
            instruments[source].add(holding["instrument"])
            underlying = holding["underlying"]
            # 期货回放前置无法提供数字代码的指数现货行情。
            if underlying and (is_etf or not underlying.isdecimal() or quote_mode == "latest"):
                instruments[source].add(underlying)
        for source, feed in feeds.items():
            feed.subscribe(instruments[source])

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
        with ExitStack() as shutdown:
            for feed in feeds.values():
                feed.start()
                shutdown.callback(feed.close)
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
        snapshots = {source: feed.snapshot() for source, feed in feeds.items()}
        rows, pnl_values, exposures = [], [], []
        for position in positions:
            source = ETF_SOURCE if position["exchange"] in SECURITIES_EXCHANGES else FUTURES_SOURCE
            _, quotes = snapshots.get(source, (None, {}))
            quote = quotes.get(position["instrument"])
            underlying_quote = quotes.get(position["underlying"])
            mark = source_of_mark = pnl = None
            if quote and quote.bid is not None and quote.ask is not None and quote.bid <= quote.ask:
                mark = (Decimal(str(quote.bid)) + Decimal(str(quote.ask))) / 2
                source_of_mark = "mid"
            elif quote and quote.last is not None and quote_mode == "latest":
                mark = Decimal(str(quote.last))
                source_of_mark = "last"
            if mark is not None:
                # 报价和开仓均价都是单位价格，乘合约乘数和手数后得到人民币盈亏。
                direction = 1 if position["side"] == "long" else -1
                pnl = direction * position["quantity"] * position["multiplier"] * (
                    mark - Decimal(position["entry_price"])
                )
                pnl_values.append(pnl)
            exposure = gross_position_exposure(position, mark, quote, underlying_quote)
            if exposure is not None:
                exposures.append(exposure)
            rows.append({
                **dict(position),
                "product": picker_product(position),
                "replay_supported": source in snapshots,
                "quote_source": quote_source(source) if source in snapshots else None,
                "quote_mode": quote_mode,
                "quote": asdict(quote) if quote else None,
                "underlying_quote": asdict(underlying_quote) if underlying_quote else None,
                "mark": amount(mark),
                "mark_source": source_of_mark,
                "pnl": amount(pnl),
            })
        # 空仓的浮盈是零。有持仓但全部缺报价时，汇总显示为空。
        total = sum(pnl_values, Decimal(0)) if pnl_values or not rows else None
        estimated_equity = None
        if capital is not None and len(pnl_values) == len(rows):
            estimated_equity = Decimal(capital) + total
        gross_exposure = sum(exposures, Decimal(0)) if len(exposures) == len(rows) else None
        gross_leverage = None
        if gross_exposure is not None and estimated_equity is not None and estimated_equity > 0:
            gross_leverage = gross_exposure / estimated_equity
        return {
            "contract": asdict(SILVER_REPLAY),
            "capital": capital,
            "market": {
                "source": quote_source(FUTURES_SOURCE),
                "mode": quote_mode,
                "status": snapshots[FUTURES_SOURCE][0],
                "feeds": [
                    {
                        "source": quote_source(source),
                        "market": "ETF 期权" if source == ETF_SOURCE else "期货／股指",
                        "mode": quote_mode,
                        "status": snapshot[0],
                    }
                    for source, snapshot in snapshots.items()
                ],
            },
            "summary": {
                "pnl": amount(total),
                "return_rate": amount(total / Decimal(capital)) if capital and total is not None else None,
                "count": len(rows),
                "valued_count": len(pnl_values),
                "estimated_equity": amount(estimated_equity),
                "gross_exposure": amount(gross_exposure),
                "gross_leverage": amount(gross_leverage),
                "leverage_covered_count": len(exposures),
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
