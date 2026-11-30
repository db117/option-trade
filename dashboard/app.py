import asyncio
import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from fastapi import FastAPI, HTTPException, Path, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from hashlib import sha256
from pathlib import Path as FilePath
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware
from sqlite3 import Row
from typing import Annotated, Literal, NotRequired, cast

from typing_extensions import TypedDict

from dashboard.catalog import CHINA, EXCHANGES, SILVER_REPLAY, CatalogItem, Contract, ContractCatalog, fetch_public, picker_product
from dashboard.database import connection
from dashboard.greeks import PRICING_MODELS, PricingModel
from dashboard.market import CtpReplay
from dashboard.market_routing import (
    ETF_SOURCE, FOUNDER_SOURCE, FUTURES_SOURCE, NANHUA_SOURCE, MarketAdapter, MarketRouter, PositionInstruments,
    SnapshotAdapter,
)
from dashboard.rates import ChinaBondRates
from dashboard.snapshots import OpenCTPSnapshots, SinaSnapshots
from dashboard.valuation import PositionForValuation, UnderlyingMetric, sum_position_greeks, value_account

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


class DashboardPosition(TypedDict):
    id: int
    exchange: str
    instrument: str
    side: Literal["long", "short"]
    quantity: int
    entry_price: str
    product: str
    name: str
    month: str
    expiry: str
    underlying: str
    multiplier: int
    option_type: str
    strike: float | None
    product_name: str | None
    replay_supported: bool
    quote_source: str | None
    underlying_source: str | None
    greeks_rate_date: str | None
    greeks_model: PricingModel | None
    quote_mode: str
    quote: dict[str, str | float | None] | None
    underlying_quote: dict[str, str | float | None] | None
    mark: NotRequired[str | None]
    mark_source: NotRequired[Literal["mid", "last"] | None]
    pnl: NotRequired[str | None]


class DashboardMarket(TypedDict):
    source: str
    mode: str
    status: str
    feeds: list[dict[str, str]]


class DashboardSummary(TypedDict):
    pnl: str | None
    return_rate: str | None
    count: int
    valued_count: int
    estimated_equity: str | None
    gross_exposure: str | None
    gross_leverage: str | None
    leverage_covered_count: int


class DashboardGreekExposure(TypedDict):
    value: str | None
    covered_count: int


class DashboardGreeksGroup(TypedDict):
    exchange: str
    code: str
    name: str
    position_count: int
    metrics: dict[UnderlyingMetric, DashboardGreekExposure]


class DashboardUnderlyingGreeks(TypedDict):
    groups: list[DashboardGreeksGroup]
    unidentified_count: int


class DashboardResponse(TypedDict):
    contract: dict[str, str | int | float | bool | None]
    capital: str | None
    market: DashboardMarket
    summary: DashboardSummary
    underlying_greeks: DashboardUnderlyingGreeks
    positions: list[DashboardPosition]


def amount(value: Decimal | None) -> str | None:
    # 金额以十进制字符串返回，避免序列化成浮点数时引入舍入误差。
    return format(value.normalize(), "f") if value is not None else None


def validate_exchange(exchange: str) -> None:
    # 校验交易所代码，未知代码统一返回 HTTP 422。
    if exchange not in EXCHANGES:
        raise HTTPException(422, "无法识别此交易所")


def position_instruments(row: Row) -> PositionInstruments:
    # 把持仓查询结果转成行情路由需要的交易所、合约代码和标的代码。
    return PositionInstruments(row["exchange"], row["instrument"], row["underlying"], row["product"])


def create_app(
    database_path: FilePath,
    market: MarketAdapter,
    static_path: FilePath | None = None,
    catalog: ContractCatalog | None = None,
    *,
    etf_market: MarketAdapter | None = None,
    etf_live: Mapping[str, MarketAdapter] | None = None,
    openctp_snapshots: SnapshotAdapter | None = None,
    rates: ChinaBondRates | None = None,
    quote_mode: str = "replay",
) -> FastAPI:
    # 组装看板的 HTTP 和 WebSocket 入口。行情与合约目录可以替换，便于使用可控数据测试。
    contract_catalog = catalog if catalog is not None else ContractCatalog(database_path)
    market_router = MarketRouter(
        market, etf=etf_market, etf_live=etf_live, etf_sessions=contract_catalog.etf_sessions,
        openctp_snapshots=openctp_snapshots, mode=quote_mode, local_greeks=rates is not None,
        futures_sessions=contract_catalog.trading_sessions,
    )

    def update_subscriptions() -> None:
        # 从数据库重建当前订阅集合，供启动和持仓增删改后调用。
        with connection(database_path) as database:
            holdings = database.execute("""
                SELECT DISTINCT p.exchange, p.instrument, c.underlying, c.product
                FROM positions AS p JOIN contracts AS c USING (exchange, instrument)
            """).fetchall()
        market_router.replace_subscriptions(position_instruments(holding) for holding in holdings)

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
            has_replay_position = database.execute(
                "SELECT 1 FROM positions WHERE exchange = ? AND instrument = ? LIMIT 1",
                (SILVER_REPLAY.exchange, SILVER_REPLAY.instrument),
            ).fetchone() is not None
        await run_in_threadpool(contract_catalog.initialize, has_replay_position=has_replay_position)
        if rates is not None:
            await run_in_threadpool(contract_catalog.repair_index_underlyings)
        update_subscriptions()
        if rates is not None:
            await run_in_threadpool(rates.start)
        try:
            with market_router.running():
                yield
        finally:
            if rates is not None:
                await run_in_threadpool(rates.close)
            await run_in_threadpool(contract_catalog.close)

    app = FastAPI(lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    def dashboard_snapshot() -> DashboardResponse:
        # HTTP 查询和每秒 WebSocket 推送共用这套估值口径。
        # 读取账户、持仓和行情，再把估值结果组装成前端需要的快照。
        with connection(database_path) as database:
            capital_row = database.execute("SELECT capital FROM account WHERE id = 1").fetchone()
            positions = database.execute("""
                SELECT p.*, c.product, c.name, c.month, c.expiry, c.underlying, c.multiplier,
                       c.option_type, c.strike,
                       (SELECT u.product FROM contracts AS u
                        WHERE u.exchange = c.exchange AND u.instrument = c.underlying COLLATE NOCASE
                          AND u.option_type = ''
                        ORDER BY (u.instrument = c.underlying) DESC, u.catalog_imported DESC, u.instrument
                        LIMIT 1) AS futures_product
                FROM positions AS p JOIN contracts AS c USING (exchange, instrument)
                ORDER BY p.id
            """).fetchall()
        capital = capital_row["capital"] if capital_row else None
        market_snapshot = market_router.snapshot(position_instruments(position) for position in positions)
        rows: list[DashboardPosition] = []
        valuation_positions = []
        greek_groups: dict[tuple[str, str], tuple[str, list[PositionForValuation]]] = {}
        unidentified_count = 0
        for position, quotes in zip(positions, market_snapshot.positions, strict=True):
            quote = quotes.quote
            underlying_quote = quotes.underlying_quote
            rate_day = None
            pricing_spot = None
            # 行情路由已经核验价格配对，这里再检查合约条款和利率，然后选择定价模型。
            model = quotes.pricing_model
            if (rates is not None and quote is not None and model is not None and quotes.close_time is not None
                    and quotes.greeks_inputs is not None and position["strike"] and position["expiry"]):
                pricing = quotes.greeks_inputs
                at = pricing.valued_at
                # 期限按实际自然日除以 365，定价终点采用到期日收盘时刻。
                expiration = datetime.combine(date.fromisoformat(position["expiry"]), quotes.close_time, tzinfo=CHINA)
                years = (expiration - at).total_seconds() / (365 * 86400)
                # 夜盘回放在 21:00 后可以使用当天已经公布的利率曲线。
                rate_cutoff = at.date() + timedelta(days=1) if at.time() >= time(21) else at.date()
                interest = rates.get(rate_cutoff) if years > 0 else None
                if interest:
                    calculated = PRICING_MODELS[model](
                        pricing.underlying_price, position["strike"], years, interest.annual_rate,
                        pricing.option_price, position["option_type"],
                    )
                    if calculated is not None:
                        quote = replace(quote, **asdict(calculated))
                        # 持仓敞口使用求 Delta 时的标的价格，利率日期用于页面追溯。
                        rate_day = interest.curve_date.isoformat()
                        pricing_spot = pricing.underlying_price
            valuation_position = PositionForValuation(
                side=position["side"],
                quantity=position["quantity"],
                multiplier=position["multiplier"],
                entry_price=Decimal(position["entry_price"]),
                is_option=bool(position["option_type"]),
                quote=quote,
                underlying_quote=underlying_quote,
                underlying_mark=pricing_spot,
                strike=position["strike"],
            )
            valuation_positions.append(valuation_position)
            position_data = dict(position)
            futures_product = position_data.pop("futures_product")
            product = picker_product(position)
            exchange = position["exchange"]
            if valuation_position.is_option:
                group = contract_catalog.greeks_underlying(exchange, position["underlying"], product, futures_product)
                if group is None:
                    unidentified_count += 1
                else:
                    code, name = group
                    _, legs = greek_groups.setdefault((exchange, code), (name, []))
                    legs.append(valuation_position)
            rows.append(cast(DashboardPosition, {
                **position_data,
                "product": product,
                "product_name": contract_catalog.product_name(exchange, product),
                "replay_supported": quotes.source is not None,
                "quote_source": quotes.source if quote else None,
                "underlying_source": quotes.underlying_source,
                "greeks_rate_date": rate_day,
                "greeks_model": model if rate_day else None,
                "quote_mode": quotes.mode or quote_mode,
                "quote": asdict(quote) if quote else None,
                "underlying_quote": asdict(underlying_quote) if underlying_quote else None,
            }))
        valuation = value_account(
            Decimal(capital) if capital is not None else None, valuation_positions, quote_mode=quote_mode,
        )
        for row, valued in zip(rows, valuation.positions, strict=True):
            row["mark"] = amount(valued.mark)
            row["mark_source"] = valued.mark_source
            row["pnl"] = amount(valued.pnl)
        greeks_by_underlying: list[DashboardGreeksGroup] = [
            {
                "exchange": exchange,
                "code": code,
                "name": name,
                "position_count": len(legs),
                "metrics": {
                    field: {"value": amount(exposure.value), "covered_count": exposure.covered_count}
                    for field, exposure in sum_position_greeks(legs).items()
                },
            }
            for (exchange, code), (name, legs) in sorted(greek_groups.items())
        ]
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
            "underlying_greeks": {"groups": greeks_by_underlying, "unidentified_count": unidentified_count},
            "positions": rows,
        }

    @app.get("/api/dashboard")
    async def get_dashboard() -> DashboardResponse:
        # 返回一次完整快照，供 HTTP 客户端主动查询。
        return dashboard_snapshot()

    @app.get("/api/contracts/exchanges")
    def exchanges() -> list[CodeName]:
        return [{"code": code, "name": name} for code, name in contract_catalog.exchange_names().items()]

    @app.get("/api/contracts/products")
    def products(exchange: str) -> ProductList:
        validate_exchange(exchange)
        return {"items": [{"code": code, "name": name} for code, name in contract_catalog.product_names(exchange).items()]}

    @app.post("/api/market-metadata/sync")
    def sync_metadata() -> MetadataSync:
        return {"failed": contract_catalog.sync_metadata(force=True)}

    @app.post("/api/contracts/refresh")
    def refresh_exchange(exchange: str) -> ExchangeRefresh:
        validate_exchange(exchange)
        _, failed = contract_catalog.refresh(exchange, force=True)
        return {"failed": failed}

    @app.get("/api/contracts")
    @app.post("/api/contracts")
    def contracts(exchange: str, product: Symbol, request: Request, wait: bool = False) -> ContractList:
        validate_exchange(exchange)
        if product not in contract_catalog.product_names(exchange):
            raise HTTPException(422, "无法识别此品种")
        force = request.method == "POST"
        pending, failed = (False, False)
        if force or not product.endswith("_spot"):
            pending, failed = contract_catalog.refresh(exchange, force=force, wait=wait)
        items, unavailable = contract_catalog.contracts(exchange, product)
        result: ContractList = {"items": items, "unavailable": unavailable}
        if pending:
            result["refreshing"] = True
        if failed and not unavailable:
            result["refresh_failed"] = True
        return result

    @app.put("/api/capital", status_code=204)
    async def set_capital(body: CapitalInput) -> None:
        # 写入单账户的手录本金。传入空值时清除本金。
        with connection(database_path) as database:
            database.execute(
                "INSERT INTO account VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET capital = excluded.capital",
                (amount(body.capital),),
            )

    def resolve_contract(body: PositionInput, original: Row | None = None) -> Contract:
        validate_exchange(body.exchange)
        instrument = body.instrument.strip()
        contract, unavailable = contract_catalog.find(body.exchange, instrument)
        if original and contract and (contract.exchange, contract.instrument) == tuple(original):
            return contract
        if contract is None or not contract.product.endswith("_spot"):
            contract_catalog.refresh(body.exchange, wait=contract is None)
            contract, unavailable = contract_catalog.find(body.exchange, instrument)
        if contract and contract.listed and (
                not contract.expiry or contract.expiry >= datetime.now(CHINA).date().isoformat()):
            if (rates is not None and contract.exchange == "CFFEX" and contract.option_type
                    and not contract.underlying.isdecimal()):
                contract_catalog.repair_index_underlyings(contract.product)
                repaired, _ = contract_catalog.find(body.exchange, instrument)
                if repaired is not None:
                    return repaired
            return contract
        if unavailable:
            raise HTTPException(503, "OpenCTP 合约目录暂不可用，请稍后重试")
        raise HTTPException(422, "合约不存在或已停止交易")

    def position_values(body: PositionInput, contract: Contract) -> tuple[str, str, str, int, str | None]:
        # 用目录中的标准代码和用户录入的方向、手数及均价生成持仓写入参数。
        return contract.exchange, contract.instrument, body.side, body.quantity, amount(body.entry_price)

    @app.post("/api/positions", status_code=201)
    async def add_position(body: PositionInput) -> PositionCreated:
        # 新增一笔持仓，提交数据库后重算订阅并返回持仓 ID。
        contract = await run_in_threadpool(resolve_contract, body)
        with connection(database_path) as database:
            position_id = database.execute(
                "INSERT INTO positions (exchange, instrument, side, quantity, entry_price) VALUES (?, ?, ?, ?, ?)",
                position_values(body, contract),
            ).lastrowid
            if position_id is None:
                raise RuntimeError("持仓写入未返回 ID")
        update_subscriptions()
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
        contract = await run_in_threadpool(resolve_contract, body, original)
        with connection(database_path) as database:
            updated = database.execute(
                "UPDATE positions SET exchange = ?, instrument = ?, side = ?, quantity = ?, entry_price = ? WHERE id = ?",
                (*position_values(body, contract), position_id),
            ).rowcount
            if not updated:
                raise HTTPException(404, "持仓已移除")
        update_subscriptions()

    @app.delete("/api/positions/{position_id}", status_code=204)
    async def delete_position(position_id: PositionID) -> None:
        # 移除指定持仓，再根据剩余持仓重算订阅。
        with connection(database_path) as database:
            deleted = database.execute("DELETE FROM positions WHERE id = ?", (position_id,)).rowcount
        if not deleted:
            raise HTTPException(404, "持仓已移除")
        update_subscriptions()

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
                await websocket.send_json(dashboard_snapshot())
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
    rates=ChinaBondRates(database_path),
    quote_mode=configured_mode,
)
