import asyncio
import os
from collections.abc import AsyncIterator, Mapping
from contextlib import ExitStack, asynccontextmanager
from decimal import Decimal
from fastapi import FastAPI, HTTPException, Path, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from hashlib import sha256
from pathlib import Path as FilePath
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware
from typing import Annotated, Literal, NotRequired

from typing_extensions import TypedDict

from dashboard.catalog import (
    SILVER_REPLAY, CatalogItem, CatalogUnavailable, Contract, ContractCatalog, InvalidContractSelection, fetch_public,
)
from dashboard.dashboard_snapshot import DashboardResponse, DashboardSnapshot, amount
from dashboard.database import connection
from dashboard.market import CtpReplay
from dashboard.market_routing import (
    ETF_SOURCE, FOUNDER_SOURCE, FUTURES_SOURCE, NANHUA_SOURCE, MarketAdapter, MarketRouter, SnapshotAdapter,
)
from dashboard.position_subscriptions import PositionSubscriptions
from dashboard.snapshots import OpenCTPSnapshots, SinaSnapshots

PositionID = Annotated[int, Path(gt=0, le=2**63 - 1)]
Symbol = Annotated[str, Query(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_+-]+$")]


class CapitalInput(BaseModel):
    capital: Decimal | None = Field(gt=0, max_digits=16, decimal_places=2)
    annual_rate_percent: Decimal | None = Field(default=None, ge=-100, le=100, decimal_places=4)


class PositionInput(BaseModel):
    exchange: str = Field(max_length=8)
    instrument: str = Field(max_length=80)
    side: Literal["long", "short"]
    quantity: int = Field(strict=True, gt=0, le=1_000_000_000)
    entry_price: Decimal = Field(ge=0, max_digits=14, decimal_places=4)


class CodeName(TypedDict):
    code: str
    name: str


class ProductList(TypedDict):
    items: list[CodeName]


class MetadataSync(TypedDict):
    failed: list[str]


class ExchangeRefresh(TypedDict):
    failed: bool


class ContractList(TypedDict):
    items: list[CatalogItem]
    unavailable: bool
    refreshing: NotRequired[bool]
    refresh_failed: NotRequired[bool]


class PositionCreated(TypedDict):
    id: int


def create_app(
    database_path: FilePath,
    market: MarketAdapter,
    static_path: FilePath | None = None,
    catalog: ContractCatalog | None = None,
    *,
    etf_market: MarketAdapter | None = None,
    etf_live: Mapping[str, MarketAdapter] | None = None,
    openctp_snapshots: SnapshotAdapter | None = None,
    local_greeks: bool = False,
    quote_mode: str = "replay",
) -> FastAPI:
    # 组装看板的 HTTP 和 WebSocket 入口。行情与合约目录可以替换，便于使用可控数据测试。
    contract_catalog = catalog if catalog is not None else ContractCatalog(database_path)
    market_router = MarketRouter(
        market, etf=etf_market, etf_live=etf_live, etf_sessions=contract_catalog.etf_sessions,
        openctp_snapshots=openctp_snapshots, mode=quote_mode, local_greeks=local_greeks,
        futures_sessions=contract_catalog.trading_sessions,
    )

    subscriptions = PositionSubscriptions(database_path, market_router)
    snapshot = DashboardSnapshot(
        database_path, contract_catalog, market_router, quote_mode=quote_mode,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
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
            if "annual_rate_percent" not in {row["name"] for row in database.execute("PRAGMA table_info(account)")}:
                database.execute("ALTER TABLE account ADD COLUMN annual_rate_percent TEXT")
            has_replay_position = database.execute(
                "SELECT 1 FROM positions WHERE exchange = ? AND instrument = ? LIMIT 1",
                (SILVER_REPLAY.exchange, SILVER_REPLAY.instrument),
            ).fetchone() is not None
        await run_in_threadpool(
            contract_catalog.initialize, has_replay_position=has_replay_position,
            repair_legacy_index_underlyings=local_greeks,
            on_contracts_changed=subscriptions.synchronize,
        )
        subscriptions.synchronize()
        with ExitStack() as market_shutdown:
            try:
                market_shutdown.enter_context(market_router.running())
                yield
            finally:
                await run_in_threadpool(contract_catalog.close)

    app = FastAPI(lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    @app.exception_handler(InvalidContractSelection)
    async def invalid_contract_selection(_request: Request, error: InvalidContractSelection) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=422)

    @app.exception_handler(CatalogUnavailable)
    async def catalog_unavailable(_request: Request, _error: CatalogUnavailable) -> JSONResponse:
        return JSONResponse({"detail": "OpenCTP 合约目录暂不可用，请稍后重试"}, status_code=503)

    @app.get("/api/dashboard")
    async def get_dashboard() -> DashboardResponse:
        # 返回一次完整快照，供 HTTP 客户端主动查询。
        return snapshot.build()

    @app.get("/api/contracts/exchanges")
    def exchanges() -> list[CodeName]:
        return [{"code": code, "name": name} for code, name in contract_catalog.exchange_names().items()]

    @app.get("/api/contracts/products")
    def products(exchange: str) -> ProductList:
        return {"items": [{"code": code, "name": name} for code, name in contract_catalog.product_names(exchange).items()]}

    @app.post("/api/market-metadata/sync")
    def sync_metadata() -> MetadataSync:
        return {"failed": contract_catalog.sync_metadata(force=True)}

    @app.post("/api/contracts/refresh")
    def refresh_exchange(exchange: str) -> ExchangeRefresh:
        return {"failed": not contract_catalog.refresh_exchange(exchange)}

    @app.get("/api/contracts")
    @app.post("/api/contracts")
    def contracts(exchange: str, product: Symbol, request: Request, wait: bool = False) -> ContractList:
        listing = contract_catalog.contracts(exchange, product, force=request.method == "POST", wait=wait)
        result: ContractList = {"items": listing.items, "unavailable": listing.unavailable}
        if listing.refreshing:
            result["refreshing"] = True
        if listing.refresh_failed:
            result["refresh_failed"] = True
        return result

    @app.put("/api/capital", status_code=204)
    async def set_capital(body: CapitalInput) -> None:
        # 写入单账户的手录本金。传入空值时清除本金。
        with connection(database_path) as database:
            database.execute(
                """INSERT INTO account (id, capital, annual_rate_percent) VALUES (1, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET capital = excluded.capital,
                   annual_rate_percent = COALESCE(excluded.annual_rate_percent, account.annual_rate_percent)""",
                (amount(body.capital), amount(body.annual_rate_percent)),
            )

    def position_values(body: PositionInput, contract: Contract) -> tuple[str, str, str, int, str | None]:
        # 用目录中的标准代码和用户录入的方向、手数及均价生成持仓写入参数。
        return contract.exchange, contract.instrument, body.side, body.quantity, amount(body.entry_price)

    @app.post("/api/positions", status_code=201)
    async def add_position(body: PositionInput) -> PositionCreated:
        # 新增一笔持仓，提交数据库后重算订阅并返回持仓 ID。
        contract = await run_in_threadpool(contract_catalog.resolve_contract, body.exchange, body.instrument)
        with connection(database_path) as database:
            position_id = database.execute(
                "INSERT INTO positions (exchange, instrument, side, quantity, entry_price) VALUES (?, ?, ?, ?, ?)",
                position_values(body, contract),
            ).lastrowid
            if position_id is None:
                raise RuntimeError("持仓写入未返回 ID")
        subscriptions.synchronize()
        return {"id": position_id}

    @app.put("/api/positions/{position_id}", status_code=204)
    async def edit_position(position_id: PositionID, body: PositionInput) -> None:
        # 按 ID 替换持仓资料。合约变更后会重新计算合约和标的的订阅。
        with connection(database_path) as database:
            original = database.execute(
                "SELECT exchange, instrument FROM positions WHERE id = ?", (position_id,),
            ).fetchone()
        if not original:
            raise HTTPException(404, "持仓已移除")
        contract = await run_in_threadpool(
            contract_catalog.resolve_contract, body.exchange, body.instrument,
            original=(original["exchange"], original["instrument"]),
        )
        with connection(database_path) as database:
            updated = database.execute(
                "UPDATE positions SET exchange = ?, instrument = ?, side = ?, quantity = ?, entry_price = ? WHERE id = ?",
                (*position_values(body, contract), position_id),
            ).rowcount
            if not updated:
                raise HTTPException(404, "持仓已移除")
        subscriptions.synchronize()

    @app.delete("/api/positions/{position_id}", status_code=204)
    async def delete_position(position_id: PositionID) -> None:
        # 移除指定持仓，再根据剩余持仓重算订阅。
        with connection(database_path) as database:
            deleted = database.execute("DELETE FROM positions WHERE id = ?", (position_id,)).rowcount
        if not deleted:
            raise HTTPException(404, "持仓已移除")
        subscriptions.synchronize()

    @app.websocket("/ws")
    async def stream(websocket: WebSocket) -> None:
        # 校验 WebSocket 来源后每秒推送一次完整看板快照，客户端断开时结束推送。
        origin = websocket.headers.get("origin")
        if origin and origin != f"http://{websocket.headers.get('host')}":
            await websocket.close(code=1008)
            return
        await websocket.accept()
        try:
            while True:
                await websocket.send_json(snapshot.build())
                await asyncio.sleep(1)
        except WebSocketDisconnect:
            pass

    if static_path is not None:
        @app.get("/", include_in_schema=False)
        def index() -> HTMLResponse:
            # 模板与脚本需要同时更新，避免浏览器用缓存的旧脚本渲染新页面。
            version = sha256((static_path / "app.js").read_bytes()).hexdigest()[:16]
            html = (static_path / "index.html").read_text(encoding="utf-8")
            html = html.replace('src="/assets/app.js"', f'src="/assets/app.js?v={version}"')
            return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

        app.mount("/assets", StaticFiles(directory=static_path, check_dir=False), name="assets")

    return app


configured_mode = os.environ.get("DASHBOARD_QUOTE_MODE", "latest")
futures_feed: MarketAdapter
etf_feed: MarketAdapter
etf_live: dict[str, MarketAdapter] | None = None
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
    ContractCatalog(
        database_path, fetch_public, metadata_fetch=fetch_public, seed_replay=configured_mode == "replay",
    ),
    etf_market=etf_feed,
    etf_live=etf_live,
    openctp_snapshots=OpenCTPSnapshots() if configured_mode == "latest" else None,
    local_greeks=True,
    quote_mode=configured_mode,
)
