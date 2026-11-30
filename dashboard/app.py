import asyncio
import os
from contextlib import asynccontextmanager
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

from dashboard.catalog import EXCHANGES, SILVER_REPLAY, ContractCatalog, fetch_public, picker_product
from dashboard.database import connection
from dashboard.market import CtpReplay
from dashboard.market_routing import (
    ETF_SOURCE, FOUNDER_SOURCE, FUTURES_SOURCE, NANHUA_SOURCE, MarketRouter, PositionInstruments,
)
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


def amount(value):
    # 金额以十进制字符串返回，避免序列化成浮点数时引入舍入误差。
    return format(value.normalize(), "f") if value is not None else None


def validate_exchange(exchange):
    # 校验交易所代码，未知代码统一返回 HTTP 422。
    if exchange not in EXCHANGES:
        raise HTTPException(422, "无法识别此交易所")


def position_instruments(row):
    # 把持仓查询结果转成行情路由需要的交易所、合约代码和标的代码。
    return PositionInstruments(row["exchange"], row["instrument"], row["underlying"])


def create_app(database_path, market, static_path=None, catalog=None, *, etf_market=None, etf_live=None, quote_mode="replay"):
    # 组装看板的 HTTP 和 WebSocket 入口。行情与合约目录可以替换，便于使用可控数据测试。
    if catalog is None:
        catalog = ContractCatalog(database_path)
    market_router = MarketRouter(market, etf=etf_market, etf_live=etf_live, mode=quote_mode)

    def update_subscriptions():
        # 从数据库重建当前订阅集合，供启动和持仓增删改后调用。
        with connection(database_path) as database:
            holdings = database.execute("""
                SELECT DISTINCT p.exchange, p.instrument, c.underlying
                FROM positions AS p JOIN contracts AS c USING (exchange, instrument)
            """).fetchall()
        market_router.replace_subscriptions(position_instruments(holding) for holding in holdings)

    @asynccontextmanager
    async def lifespan(app):
        # 启动时初始化数据库和合约目录，根据已有持仓订阅行情。退出时关闭行情适配器。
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
        await run_in_threadpool(catalog.initialize)
        update_subscriptions()
        with market_router.running():
            yield

    app = FastAPI(lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    def dashboard_snapshot():
        # HTTP 查询和每秒 WebSocket 推送共用这套估值口径。
        # 读取账户、持仓和行情，再把估值结果组装成前端需要的快照。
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
                "quote_mode": quotes.mode or quote_mode,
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
        # 返回一次完整快照，供 HTTP 客户端主动查询。
        return dashboard_snapshot()

    @app.get("/api/contracts/exchanges")
    def exchanges():
        # 返回录入表单支持的交易所代码和中文名称。
        return [{"code": code, "name": name} for code, name in EXCHANGES.items()]

    @app.get("/api/contracts/products")
    async def products(exchange: str):
        # 根据交易所返回内置品种，ETF 期权按标的 ETF 代码列出。
        validate_exchange(exchange)
        return {"items": [{"code": code, "name": name} for code, name in PRODUCTS[exchange].items()]}

    @app.get("/api/contracts")
    def contracts(exchange: str, product: Symbol):
        # 校验交易所和品种后读取 SQLite 合约目录，并返回该交易所的导入状态。
        validate_exchange(exchange)
        if product not in PRODUCTS[exchange]:
            raise HTTPException(422, "无法识别此品种")
        items, unavailable = catalog.contracts(exchange, product)
        return {"items": items, "unavailable": unavailable}

    @app.put("/api/capital", status_code=204)
    async def set_capital(body: CapitalInput):
        # 写入单账户的手录本金。传入空值时清除本金。
        with connection(database_path) as database:
            database.execute(
                "INSERT INTO account VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET capital = excluded.capital",
                (amount(body.capital),),
            )

    def resolve_contract(body):
        # 按交易所和原始代码查找本地合约。目录尚未导入时返回 503，已导入但查无合约时返回 422。
        validate_exchange(body.exchange)
        contract, unavailable = catalog.find(body.exchange, body.instrument.strip())
        if contract:
            return contract
        if unavailable:
            raise HTTPException(503, "OpenCTP 合约目录暂不可用，请稍后重试")
        raise HTTPException(422, "无法识别此合约")

    def position_values(body, contract):
        # 用目录中的标准代码和用户录入的方向、手数及均价生成持仓写入参数。
        return contract.exchange, contract.instrument, body.side, body.quantity, amount(body.entry_price)

    @app.post("/api/positions", status_code=201)
    async def add_position(body: PositionInput):
        # 新增一笔持仓，提交数据库后重算订阅并返回持仓 ID。
        contract = resolve_contract(body)
        with connection(database_path) as database:
            position_id = database.execute(
                "INSERT INTO positions (exchange, instrument, side, quantity, entry_price) VALUES (?, ?, ?, ?, ?)",
                position_values(body, contract),
            ).lastrowid
        update_subscriptions()
        return {"id": position_id}

    @app.put("/api/positions/{position_id}", status_code=204)
    async def edit_position(position_id: PositionID, body: PositionInput):
        # 按 ID 替换持仓资料。合约变更后会重新计算合约和标的的订阅。
        contract = resolve_contract(body)
        with connection(database_path) as database:
            updated = database.execute(
                "UPDATE positions SET exchange = ?, instrument = ?, side = ?, quantity = ?, entry_price = ? WHERE id = ?",
                (*position_values(body, contract), position_id),
            ).rowcount
            if not updated:
                raise HTTPException(404, "持仓已移除")
        update_subscriptions()

    @app.delete("/api/positions/{position_id}", status_code=204)
    async def delete_position(position_id: PositionID):
        # 移除指定持仓，再根据剩余持仓重算订阅。
        with connection(database_path) as database:
            deleted = database.execute("DELETE FROM positions WHERE id = ?", (position_id,)).rowcount
        if not deleted:
            raise HTTPException(404, "持仓已移除")
        update_subscriptions()

    @app.websocket("/ws")
    async def stream(websocket: WebSocket):
        # 校验 WebSocket 来源后每秒推送一次完整看板快照，客户端断开时结束推送。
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
            # 返回 Vue 看板的 HTML 入口。静态资源由应用单独挂载。
            return FileResponse(static_path / "index.html")

        app.mount("/assets", StaticFiles(directory=static_path, check_dir=False), name="assets")

    return app


configured_mode = os.environ.get("DASHBOARD_QUOTE_MODE", "latest")
etf_live = None
if configured_mode == "latest":
    futures_feed = SinaSnapshots()
    etf_feed = SinaSnapshots(securities=True)
    sopt_sdk = "openctp_ctpopt.soptthostmduserapi"
    etf_live = {
        NANHUA_SOURCE: CtpReplay(NANHUA_SOURCE, "tcp://101.230.216.141:42313", sopt_sdk,
                                 encode_symbols=True, broker_id="8050"),
        FOUNDER_SOURCE: CtpReplay(FOUNDER_SOURCE, "tcp://101.230.84.189:61213", sopt_sdk,
                                  encode_symbols=True, broker_id=""),
    }
elif configured_mode == "replay":
    futures_feed = CtpReplay(FUTURES_SOURCE, "tcp://182.254.243.31:40011", "ctp")
    etf_feed = CtpReplay(ETF_SOURCE, "tcp://trading.openctp.cn:30011", "openctp_tts.thostmduserapi", encode_symbols=True)
else:
    raise ValueError("DASHBOARD_QUOTE_MODE must be latest or replay")

database_path = FilePath(os.environ.get("DASHBOARD_DB", "data/account.sqlite3"))
app = create_app(
    database_path,
    futures_feed,
    FilePath(__file__).with_name("static"),
    ContractCatalog(database_path, fetch_public),
    etf_market=etf_feed,
    etf_live=etf_live,
    quote_mode=configured_mode,
)
