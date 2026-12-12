import json
import logging
import math
import re
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time
from http.client import HTTPException
from pathlib import Path
from sqlite3 import Connection, Row
from threading import Lock
from time import monotonic, time as timestamp
from typing import Any, NamedTuple, cast
from urllib.parse import urlencode
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from typing_extensions import TypedDict

from dashboard.database import connection
from dashboard.products import ETF_SPOT_PRODUCTS, PRODUCTS

logger = logging.getLogger(__name__)

EXCHANGES = {
    "SHFE": "上海期货交易所",
    "INE": "上海国际能源交易中心",
    "DCE": "大连商品交易所",
    "CZCE": "郑州商品交易所",
    "CFFEX": "中国金融期货交易所",
    "GFEX": "广州期货交易所",
    "SSE": "上海证券交易所",
    "SZSE": "深圳证券交易所",
}
SECURITIES_EXCHANGES = {"SSE", "SZSE"}
ETF_OPTION_PRODUCT = "ETF_O"
SUPPORTED_CLASSES = ("1", "2")
CHINA = ZoneInfo("Asia/Shanghai")
WEEK = 7 * 24 * 60 * 60
RETRY_DELAY = 60
_request_lock = Lock()
_request_times: deque[float] = deque()
FUTURES_CODE = re.compile(r"^([A-Za-z]+)([0-9]{1,2})([0-9]{2})$")
_CONTRACT_FIELDS = "exchange, instrument, product, name, month, expiry, underlying, multiplier, option_type, strike"
_INSERT_CONTRACT = f"""INSERT INTO contracts ({_CONTRACT_FIELDS}, catalog_imported, listed, price_tick)
    VALUES (:exchange, :instrument, :product, :name, :month, :expiry,
            :underlying, :multiplier, :option_type, :strike, :catalog_imported, :listed, :price_tick)"""


@dataclass(frozen=True)
class Contract:
    exchange: str
    product: str
    instrument: str
    name: str
    month: str
    expiry: str
    underlying: str
    multiplier: int
    option_type: str
    strike: float | None
    listed: bool = True
    price_tick: float | None = None


@dataclass(frozen=True)
class GreeksUnderlying:
    exchange: str
    code: str
    name: str


class CatalogItem(TypedDict):
    exchange: str
    instrument: str
    product: str
    name: str
    month: str
    expiry: str
    underlying: str
    multiplier: int
    option_type: str
    strike: float | None
    price_tick: float | None


class CatalogRefresh(NamedTuple):
    pending: bool
    failed: bool


class ContractListing(NamedTuple):
    items: list[CatalogItem]
    unavailable: bool
    refreshing: bool
    refresh_failed: bool


class ContractLookup(NamedTuple):
    contract: Contract | None
    unavailable: bool


PublicFetcher = Callable[[str, Mapping[str, str]], Sequence[object]]


SILVER_REPLAY = Contract(
    "SHFE", "ag_o", "ag2701C9700", "ag2701C9700", "2027-01", "2026-12-25",
    "ag2701", 15, "1", 9700,
)


class CatalogUnavailable(Exception):
    pass


class InvalidContractSelection(ValueError):
    pass


def _require_exchange(exchange: str) -> None:
    if exchange not in EXCHANGES:
        raise InvalidContractSelection("无法识别此交易所")


def fetch_public(endpoint: str, params: Mapping[str, str]) -> list[object]:
    # 请求 OpenCTP 公共目录并返回原始记录。网络异常和无效响应统一视为目录不可用。
    with _request_lock:
        now = monotonic()
        while _request_times and now - _request_times[0] >= 60:
            _request_times.popleft()
        if len(_request_times) >= 15:
            raise CatalogUnavailable
        _request_times.append(now)
    url = f"http://dict.openctp.cn/{endpoint}?{urlencode(params)}"
    try:
        with urlopen(url, timeout=20 if endpoint == "instruments" else 6) as response:
            payload = json.load(response)
        if payload["rsp_code"] == 0 and isinstance(payload["data"], list):
            return payload["data"]
    except (HTTPException, OSError, ValueError, TypeError, KeyError) as error:
        raise CatalogUnavailable from error
    raise CatalogUnavailable


def contract_month(year: int, month: int, expiry: str, underlying: str) -> str:
    # 商品期权可能在标的合约月份之前到期。下拉分组优先使用标的合约的年月。
    # 标的代码中的年份可能缩写为一位或两位，用交割年选出最接近的完整年份。
    match = FUTURES_CODE.fullmatch(underlying)
    if match and year >= 1900:
        _, year_digits, month_digits = match.groups()
        underlying_month = int(month_digits)
        if 1 <= underlying_month <= 12:
            period = 10 ** len(year_digits)
            matching_year = year - year % period + int(year_digits)
            year = min((matching_year - period, matching_year, matching_year + period),
                       key=lambda candidate: abs(candidate - year))
            month = underlying_month
    return f"{year:04d}-{month:02d}" if year >= 1900 and 1 <= month <= 12 else expiry[:7]


def picker_product(row: Row | Mapping[str, str]) -> str:
    # OpenCTP 将同一交易所的 ETF 期权归入 ETF_O。录入下拉用标的代码细分品种。
    value = row["underlying"] if row["product"] == ETF_OPTION_PRODUCT else row["product"]
    return cast(str, value)


def parse_contract(row: Mapping[str, Any]) -> Contract | None:
    # 将 OpenCTP 原始字段转为本地合约资料。格式无效或必填字段缺失的记录会被跳过。
    try:
        year, month = int(row["DeliveryYear"]), int(row["DeliveryMonth"])
        expiry = row["ExpireDate"] or ""
        product, instrument = row["ProductID"], row["InstrumentID"]
        option_type = row["OptionsType"] or ""
        if not all(isinstance(value, str) for value in (expiry, product, instrument, option_type)):
            return None
        underlying = (row["UnderlyingInstrID"] or "").strip() if row["ProductClass"] == "2" else ""
        delivery_month = contract_month(year, month, expiry, underlying)
        multiplier = int(row["VolumeMultiple"])
        raw_strike = row["StrikePrice"]
        strike = None if raw_strike in (None, "") else float(raw_strike)
        if len(delivery_month) != 7 or not 0 < multiplier < 2**63 or not product or not instrument:
            return None
        if strike is not None and not math.isfinite(strike):
            return None
        price_tick = float(row["PriceTick"]) if row.get("PriceTick") is not None else None
        if price_tick is not None and (not math.isfinite(price_tick) or price_tick <= 0):
            price_tick = None
        if expiry:
            expiry = datetime.fromisoformat(expiry).date().isoformat()
        return Contract(
            row["ExchangeID"], product, instrument, (row["InstrumentName"] or "").strip() or instrument,
            delivery_month, expiry, underlying, multiplier, option_type, strike,
            row.get("InstLifePhase", "1") == "1", price_tick,
        )
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        return None


class ContractCatalog:
    def __init__(
        self,
        database_path: Path,
        fetch: PublicFetcher | None = None,
        *,
        metadata_fetch: PublicFetcher | None = None,
        seed_replay: bool = True,
    ) -> None:
        # 绑定存放合约目录的 SQLite 文件。传入 fetch 后才启用远程导入。
        self._database_path = database_path
        self._fetch = fetch
        self._metadata_fetch = metadata_fetch
        self._seed_replay = seed_replay
        self._repair_legacy_index_underlyings = False
        self._on_contracts_changed: Callable[[], None] | None = None
        self._metadata_lock = Lock()
        self._metadata: dict[str, list[dict[str, Any]]] = {}
        self._jobs_lock = Lock()
        self._jobs: dict[str, Future[bool]] = {}
        self._retry_at: dict[str, float] = {}
        self._worker: ThreadPoolExecutor

    def initialize(
        self, *, has_replay_position: bool = False, repair_legacy_index_underlyings: bool = False,
        on_contracts_changed: Callable[[], None] | None = None,
    ) -> None:
        # 初始化本地目录。整所合约同步由实际查询触发。
        self._repair_legacy_index_underlyings = repair_legacy_index_underlyings
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="openctp-catalog")
        self._jobs.clear()
        self._retry_at.clear()
        with connection(self._database_path) as database:
            database.execute("BEGIN IMMEDIATE")
            database.execute("""
                CREATE TABLE IF NOT EXISTS contracts (
                    exchange TEXT NOT NULL, instrument TEXT NOT NULL, product TEXT NOT NULL,
                    name TEXT NOT NULL, month TEXT NOT NULL, expiry TEXT NOT NULL, underlying TEXT NOT NULL,
                    multiplier INTEGER NOT NULL, option_type TEXT NOT NULL, strike REAL,
                    catalog_imported INTEGER NOT NULL DEFAULT 0,
                    listed
                    INTEGER
                    NOT
                    NULL
                    DEFAULT
                    1,
                    price_tick
                    REAL,
                    PRIMARY KEY (exchange, instrument)
                )
            """)
            columns = {column["name"] for column in database.execute("PRAGMA table_info(contracts)")}
            for name, declaration in (
                    ("catalog_imported", "INTEGER NOT NULL DEFAULT 0"),
                    ("listed", "INTEGER NOT NULL DEFAULT 1"),
                    ("price_tick", "REAL"),
            ):
                if name not in columns:
                    database.execute(f"ALTER TABLE contracts ADD COLUMN {name} {declaration}")
            database.execute("""
                             CREATE TABLE IF NOT EXISTS contract_sync
                             (
                                 exchange
                                 TEXT
                                 PRIMARY
                                 KEY,
                                 succeeded_at
                                 REAL
                                 NOT
                                 NULL
                             )
                             """)
            database.execute("""
                             CREATE TABLE IF NOT EXISTS market_metadata
                             (
                                 endpoint
                                 TEXT
                                 PRIMARY
                                 KEY,
                                 payload
                                 TEXT
                                 NOT
                                 NULL
                             )
                             """)
            self._metadata = {
                row["endpoint"]: json.loads(row["payload"])
                for row in database.execute("SELECT endpoint, payload FROM market_metadata")
            }
            database.execute("""
                CREATE INDEX IF NOT EXISTS contracts_by_product ON contracts(exchange, product, month, instrument)
            """)
            database.execute("""
                CREATE INDEX IF NOT EXISTS contracts_by_code ON contracts(exchange, instrument COLLATE NOCASE)
            """)
            database.execute("""
                CREATE INDEX IF NOT EXISTS contracts_imported_by_exchange
                ON contracts(exchange) WHERE catalog_imported = 1
            """)
            if self._seed_replay:
                database.execute(_INSERT_CONTRACT + """
                    ON CONFLICT(exchange, instrument) DO UPDATE SET listed = 1
                    WHERE contracts.catalog_imported = 0
                """, {**asdict(SILVER_REPLAY), "catalog_imported": 0})
            else:
                database.execute("""
                                 UPDATE contracts
                                 SET listed = 0
                                 WHERE exchange = ?
                                   AND instrument = ?
                                   AND catalog_imported = 0
                                 """, (SILVER_REPLAY.exchange, SILVER_REPLAY.instrument))
                if has_replay_position:
                    database.execute(_INSERT_CONTRACT + " ON CONFLICT(exchange, instrument) DO NOTHING", {
                        **asdict(SILVER_REPLAY), "listed": 0, "catalog_imported": 0,
                    })
            database.executemany(_INSERT_CONTRACT + " ON CONFLICT(exchange, instrument) DO NOTHING", (
                {**asdict(Contract(exchange, product, product.removesuffix("_spot"), name, "", "", "", 1, "", None)),
                 "catalog_imported": 0}
                for exchange, products in ETF_SPOT_PRODUCTS.items()
                for product, name in products.items()
            ))

        self.sync_metadata()
        if self._repair_legacy_index_underlyings:
            self._repair_index_underlyings()
        self._on_contracts_changed = on_contracts_changed

    def close(self) -> None:
        self._worker.shutdown()
        self._on_contracts_changed = None

    def sync_metadata(self, *, force: bool = False) -> list[str]:
        if self._metadata_fetch is None:
            return []
        failed = []
        with self._metadata_lock:
            for endpoint in ("markets", "products", "times"):
                if not force and endpoint in self._metadata:
                    continue
                params = {"areas": "cn"} if endpoint == "markets" else {
                    "markets": ",".join(EXCHANGES), "types": "futures,option,fund",
                }
                try:
                    payload = self._metadata_fetch(endpoint, params)
                    rows = [row for row in payload if isinstance(row, dict) and row.get("ExchangeID") in EXCHANGES]
                    if not rows:
                        raise CatalogUnavailable
                except CatalogUnavailable:
                    failed.append(endpoint)
                    continue
                with connection(self._database_path) as database:
                    database.execute("""
                                     INSERT INTO market_metadata
                                     VALUES (?, ?) ON CONFLICT(endpoint) DO
                                     UPDATE SET payload = excluded.payload
                                     """, (endpoint, json.dumps(rows, ensure_ascii=False)))
                self._metadata[endpoint] = rows
        return failed

    def exchange_names(self) -> dict[str, str]:
        names = EXCHANGES.copy()
        for row in self._metadata.get("markets", ()):
            if row.get("ExchangeName"):
                names[row["ExchangeID"]] = row["ExchangeName"]
        return names

    def product_names(self, exchange: str) -> dict[str, str]:
        _require_exchange(exchange)
        if exchange in SECURITIES_EXCHANGES:
            names = PRODUCTS[exchange].copy()
            with connection(self._database_path) as database:
                for row in database.execute("""
                                            SELECT DISTINCT underlying
                                            FROM contracts
                                            WHERE exchange = ?
                                              AND product = ?
                                              AND listed = 1
                                              AND underlying != ''
                      AND (expiry = '' OR expiry >= ?)
                                            """,
                                            (exchange, ETF_OPTION_PRODUCT, datetime.now(CHINA).date().isoformat())):
                    code = row["underlying"]
                    names.setdefault(code, f"{code} ETF期权")
            return names
        return self._product_names(exchange, self._metadata.get("products", ()))

    @staticmethod
    def _product_names(exchange: str, products: Sequence[Mapping[str, Any]]) -> dict[str, str]:
        return {
            row["ProductID"]: row["ProductName"]
            for row in products
            if row["ExchangeID"] == exchange and row.get("ProductClass") in SUPPORTED_CLASSES
               and row.get("ProductID") and row.get("ProductName")
        } or PRODUCTS[exchange]

    def product_name(self, exchange: str, product: str) -> str | None:
        if exchange in SECURITIES_EXCHANGES:
            return PRODUCTS[exchange].get(product, f"{product} ETF期权")
        return self.product_names(exchange).get(product) or PRODUCTS[exchange].get(product)

    def greeks_underlyings(
        self, database: Connection, contracts: Sequence[Row | Mapping[str, str]],
    ) -> list[GreeksUnderlying | None]:
        """在调用方的读事务内批量识别标的，结果与输入逐笔对应，非期权或无法识别时为空。"""
        keys = [
            (row["exchange"], row["underlying"], row["product"]) if row["option_type"] else None
            for row in contracts
        ]
        options = {key for key in keys if key is not None}
        requested = {(exchange, code) for exchange, code, _ in options
                     if exchange not in SECURITIES_EXCHANGES and exchange != "CFFEX" and code}
        futures = self._futures_products(database, requested)
        # 品种资料也会在后台替换，分组名称和旧目录回退使用本次读事务中的版本。
        exchanges = {exchange for exchange, _, _ in options} - SECURITIES_EXCHANGES
        metadata: list[dict[str, Any]] = []
        if exchanges:
            row = database.execute("SELECT payload FROM market_metadata WHERE endpoint = 'products'").fetchone()
            if row:
                metadata = json.loads(row["payload"])
        names = {exchange: self._product_names(exchange, metadata) for exchange in exchanges}
        roots: dict[tuple[str, str], str] = {}
        for item in metadata:
            code = item.get("ProductID")
            if item.get("ProductClass") == "1" and isinstance(code, str):
                roots.setdefault((item["ExchangeID"], code.casefold()), code)

        groups = {
            (exchange, code, product): self._greeks_underlying(
                exchange, code, product, futures.get((exchange, code)), names.get(exchange, {}), roots,
            )
            for exchange, code, product in options
        }
        return [groups[key] if key is not None else None for key in keys]

    @staticmethod
    def _futures_products(database: Connection, requested: set[tuple[str, str]]) -> dict[tuple[str, str], str]:
        products: dict[tuple[str, str], str] = {}
        if requested:
            # 一个 JSON 参数承载去重后的标的，按交易所与代码走 contracts_by_code 索引。
            # 已下架的期货仍可识别存量持仓。保留原始大小写，以便同一批内区分 ag 和 AG。
            matches = database.execute("""
                WITH requested AS (
                    SELECT json_extract(value, '$[0]') AS exchange, json_extract(value, '$[1]') AS code
                    FROM json_each(?)
                )
                SELECT r.exchange, r.code, c.product
                FROM requested AS r JOIN contracts AS c
                  ON c.exchange = r.exchange AND c.instrument = r.code COLLATE NOCASE
                WHERE c.option_type = ''
                ORDER BY (c.instrument = r.code) DESC, c.catalog_imported DESC, c.instrument
            """, (json.dumps(sorted(requested)),))
            for row in matches:
                products.setdefault((row["exchange"], row["code"]), row["product"])
        return products

    def _greeks_underlying(
        self, exchange: str, underlying: str, option_product: str, futures_product: str | None,
        names: Mapping[str, str], roots: Mapping[tuple[str, str], str],
    ) -> GreeksUnderlying | None:
        if exchange in SECURITIES_EXCHANGES:
            if not underlying.isdecimal() or len(underlying) != 6:
                return None
            name = self.product_name(exchange, underlying) or underlying
            return GreeksUnderlying(exchange, underlying, name.removesuffix("期权").strip())
        if exchange == "CFFEX":
            if not underlying.isdecimal():
                return None
            name = names.get(option_product) or PRODUCTS[exchange].get(option_product) or underlying
            return GreeksUnderlying(exchange, underlying, name.removesuffix("股指期权").removesuffix("指数期权"))
        if not futures_product:
            # 回放和旧目录可能只有持仓期权，通过期货品种目录验证标的代码前缀。
            match = FUTURES_CODE.fullmatch(underlying)
            if not match or not 1 <= int(match[3]) <= 12:
                return None
            root = match[1].casefold()
            futures_product = roots.get((exchange, root))
            if not futures_product:
                futures_product = next((
                    code for code, name in PRODUCTS[exchange].items()
                    if code.casefold() == root and not name.endswith("期权")
                ), None)
            if not futures_product:
                return None
        name = names.get(futures_product) or PRODUCTS[exchange].get(futures_product) or futures_product.upper()
        return GreeksUnderlying(exchange, futures_product.upper(), name)

    def trading_sessions(self, exchange: str, product: str) -> list[tuple[time, time]]:
        # 只从本地基础资料读取交易时段，保留跨午夜的起止时间供行情路由判断。
        sessions = []
        for row in self._metadata.get("times", ()):
            if row["ExchangeID"] != exchange or row.get("ProductID") != product:
                continue
            try:
                sessions.append((time.fromisoformat(row["TimeBegin"]), time.fromisoformat(row["TimeEnd"])))
            except (KeyError, TypeError, ValueError):
                continue
        return sessions

    def etf_sessions(self) -> dict[str, list[tuple[time, time]]]:
        return {exchange: sessions for exchange in SECURITIES_EXCHANGES
                if (sessions := self.trading_sessions(exchange, ETF_OPTION_PRODUCT))}

    def refresh_exchange(self, exchange: str) -> bool:
        """手动刷新整个交易所的合约，等待完成后报告是否成功。"""
        _require_exchange(exchange)
        return not self._refresh(exchange, force=True).failed

    def _refresh(self, exchange: str, *, force: bool = False, wait: bool = False) -> CatalogRefresh:
        """返回刷新是否仍在进行、是否失败，调用方可以继续读取本地目录。"""
        if self._fetch is None:
            return CatalogRefresh(False, False)
        # 多个界面查询同一交易所时共用同步任务，失败后的冷却期内继续使用本地目录。
        with self._jobs_lock:
            job = self._jobs.get(exchange)
            if job is None or job.done():
                with connection(self._database_path) as database:
                    saved = database.execute(
                        "SELECT succeeded_at FROM contract_sync WHERE exchange = ?", (exchange,),
                    ).fetchone()
                    imported = self._is_imported(database, exchange)
                if not force and saved and timestamp() - saved["succeeded_at"] <= WEEK:
                    return CatalogRefresh(False, False)
                if not force and monotonic() < self._retry_at.get(exchange, 0):
                    return CatalogRefresh(False, True)
                job = self._worker.submit(self._sync_exchange, exchange)
                self._jobs[exchange] = job
            else:
                with connection(self._database_path) as database:
                    imported = self._is_imported(database, exchange)
        # 首次导入和手动刷新需要等结果。已有目录的自动周更由后台完成。
        if wait or force or not imported:
            return CatalogRefresh(False, not job.result())
        return CatalogRefresh(True, False)

    def _sync_exchange(self, exchange: str) -> bool:
        contracts = self._fetch_exchange(exchange)
        if contracts:
            self._import_exchange(exchange, contracts)
            return True
        with self._jobs_lock:
            self._retry_at[exchange] = monotonic() + RETRY_DELAY
        return False

    def _is_imported(self, database: Connection, exchange: str) -> bool:
        # 检查这个交易所是否已有成功导入的记录。旧库里的持仓资料和内置样例起初都未标为已导入。
        return database.execute(
            "SELECT 1 FROM contracts WHERE exchange = ? AND catalog_imported = 1 LIMIT 1", (exchange,),
        ).fetchone() is not None

    def _index_codes(self) -> dict[str, str]:
        if self._fetch is None:
            return {}
        try:
            rows = self._fetch("instruments", {"types": "index", "areas": "cn"})
        except CatalogUnavailable:
            return {}
        indices: dict[str, set[str]] = {}
        for row in rows:
            if not isinstance(row, dict) or row.get("ProductClass") != "i":
                continue
            name, code = row.get("InstrumentName"), row.get("InstrumentID")
            if isinstance(name, str) and isinstance(code, str) and code.isdecimal():
                indices.setdefault(name.strip().removesuffix("指数"), set()).add(code)
        result = {}
        for product, name in self.product_names("CFFEX").items():
            if name.endswith(("股指期权", "指数期权")):
                index_name = name.removesuffix("股指期权").removesuffix("指数期权").strip().removesuffix("指数")
                candidates = indices.get(index_name, ())
                if len(candidates) == 1:
                    result[product] = next(iter(candidates))
        return result

    def _repair_index_underlyings(self, product: str | None = None) -> None:
        # 老目录可能保存了中金所的期权系列代码。只为已有或即将录入的持仓修复实际指数代码。
        with connection(self._database_path) as database:
            if product is None:
                products = [row["product"] for row in database.execute("""
                    SELECT DISTINCT c.product FROM contracts AS c JOIN positions USING (exchange, instrument)
                    WHERE c.exchange = 'CFFEX' AND c.option_type != ''
                      AND (c.underlying = '' OR c.underlying GLOB '*[^0-9]*')
                """)]
            else:
                products = [product]
        if not products:
            return
        codes = self._index_codes()
        with connection(self._database_path) as database:
            updated = database.executemany("""
                UPDATE contracts SET underlying = ?
                WHERE exchange = 'CFFEX' AND product = ? AND option_type != ''
                  AND (underlying = '' OR underlying GLOB '*[^0-9]*')
            """, [(codes[p], p) for p in products if p in codes]).rowcount
        if updated and self._on_contracts_changed is not None:
            self._on_contracts_changed()

    def _fetch_exchange(self, exchange: str) -> list[Contract]:
        # 下载一个交易所的目录。证券交易所筛选 ETF 期权，期货交易所筛选期货及期权。
        params = {"markets": exchange}
        if exchange in SECURITIES_EXCHANGES:
            params["products"] = ETF_OPTION_PRODUCT
        else:
            params["types"] = "futures,option"
        fetch = self._fetch
        if fetch is None:
            return []
        try:
            rows = fetch("instruments", params)
        except CatalogUnavailable:
            logger.warning("OpenCTP contract catalog unavailable for %s", exchange)
            return []
        contracts = [
            contract for row in rows
            if isinstance(row, dict) and row.get("ExchangeID") == exchange and row.get("ProductClass") in SUPPORTED_CLASSES
               and (exchange not in SECURITIES_EXCHANGES or row.get("ProductID") == ETF_OPTION_PRODUCT)
            if (contract := parse_contract(row)) is not None
        ]
        if exchange == "CFFEX" and any(c.option_type and not c.underlying.isdecimal() for c in contracts):
            # 指数目录和品种名称共同确定标的，保留上游已提供的数字指数代码。
            codes = self._index_codes()
            contracts = [
                replace(contract, underlying=codes[contract.product])
                if contract.option_type and contract.product in codes and not contract.underlying.isdecimal()
                else contract
                for contract in contracts
            ]
        return contracts

    def _import_exchange(self, exchange: str, contracts: Sequence[Contract]) -> None:
        # 目录中已消失的合约退出下拉，但保留资料供已有持仓使用。
        with connection(self._database_path) as database:
            database.execute("BEGIN IMMEDIATE")
            database.execute("UPDATE contracts SET listed = 0 WHERE exchange = ? AND catalog_imported = 1", (exchange,))
            database.executemany(_INSERT_CONTRACT + """
                ON CONFLICT(exchange, instrument) DO UPDATE SET
                    product = excluded.product, name = excluded.name, month = excluded.month, expiry = excluded.expiry,
                    underlying = excluded.underlying, multiplier = excluded.multiplier,
                    option_type = excluded.option_type, strike = excluded.strike, catalog_imported = 1,
                    listed = excluded.listed, price_tick = excluded.price_tick
            """, ({**asdict(contract), "catalog_imported": 1} for contract in contracts))

            # 导入和成功时间在同一事务提交，失败时不会把旧目录误记为已刷新。
            database.execute("""
                             INSERT INTO contract_sync
                             VALUES (?, ?) ON CONFLICT(exchange) DO
                             UPDATE SET succeeded_at = excluded.succeeded_at
                             """, (exchange, timestamp()))
        # 等待刷新结果的请求在已提交目录交接订阅后才返回。
        if self._on_contracts_changed is not None:
            self._on_contracts_changed()

    def contracts(self, exchange: str, product: str, *, force: bool = False, wait: bool = False) -> ContractListing:
        """查询可选合约，并报告目录同步状态。"""
        if product not in self.product_names(exchange):
            raise InvalidContractSelection("无法识别此品种")
        refresh = CatalogRefresh(False, False)
        if force or not product.endswith("_spot"):
            refresh = self._refresh(exchange, force=force, wait=wait)

        # ETF 期权按标的代码过滤，ETF 现货由本地目录提供。
        filters = "exchange = ? AND product = ?"
        params: tuple[str, ...] = (exchange, product)
        is_spot = product in ETF_SPOT_PRODUCTS.get(exchange, {})
        if exchange in SECURITIES_EXCHANGES and not is_spot:
            filters += " AND underlying = ?"
            params = (exchange, ETF_OPTION_PRODUCT, product)
        with connection(self._database_path) as database:
            database.execute("BEGIN")
            rows = database.execute(
                f"""SELECT {_CONTRACT_FIELDS}, price_tick FROM contracts
                    WHERE {filters} AND listed = 1 AND (expiry = '' OR expiry >= ?)
                    ORDER BY month, instrument""",
                (*params, datetime.now(CHINA).date().isoformat()),
            ).fetchall()
            unavailable = not is_spot and self._fetch is not None and not self._is_imported(database, exchange)
        items = [cast(CatalogItem, {**row, "product": picker_product(row)}) for row in rows]
        return ContractListing(items, unavailable, refresh.pending, refresh.failed and not unavailable)

    def resolve_contract(
        self, exchange: str, instrument: str, *, original: tuple[str, str] | None = None,
    ) -> Contract:
        """解析可保存的合约。编辑持仓时可以继续使用原合约。"""
        _require_exchange(exchange)
        instrument = instrument.strip()
        contract, unavailable = self._find(exchange, instrument)
        if contract and (contract.exchange, contract.instrument) == original:
            return contract
        if contract is None or not contract.product.endswith("_spot"):
            self._refresh(exchange, wait=contract is None)
            contract, unavailable = self._find(exchange, instrument)
        if unavailable:
            raise CatalogUnavailable
        if (contract is None or not contract.listed
                or (contract.expiry and contract.expiry < datetime.now(CHINA).date().isoformat())):
            raise InvalidContractSelection("合约不存在或已停止交易")
        if (self._repair_legacy_index_underlyings and contract.exchange == "CFFEX" and contract.option_type
                and not contract.underlying.isdecimal()):
            self._repair_index_underlyings(contract.product)
            repaired, _ = self._find(exchange, instrument)
            if repaired is not None:
                return repaired
        return contract

    def _find(self, exchange: str, instrument: str) -> ContractLookup:
        # 按交易所和合约代码定位资料，优先匹配原始大小写，其次兼容大小写不同的输入。
        with connection(self._database_path) as database:
            row = database.execute(f"""
                SELECT {_CONTRACT_FIELDS}, listed, price_tick FROM contracts WHERE exchange = ? AND instrument = ? COLLATE NOCASE
                ORDER BY (instrument = ?) DESC, catalog_imported DESC, instrument LIMIT 1
            """, (exchange, instrument, instrument)).fetchone()
            if row is not None:
                return ContractLookup(Contract(**row), False)
            return ContractLookup(None, self._fetch is not None and not self._is_imported(database, exchange))
