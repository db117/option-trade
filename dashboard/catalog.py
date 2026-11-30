import json
import logging
import math
import re
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, time
from http.client import HTTPException
from threading import Lock
from time import monotonic, time as timestamp
from urllib.parse import urlencode
from urllib.request import urlopen
from zoneinfo import ZoneInfo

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
_request_times = deque()
FUTURES_CODE = re.compile(r"^[A-Za-z]+([0-9]{1,2})([0-9]{2})$")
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


SILVER_REPLAY = Contract(
    "SHFE", "ag_o", "ag2701C9700", "ag2701C9700", "2027-01", "2026-12-25",
    "ag2701", 15, "1", 9700,
)


class CatalogUnavailable(Exception):
    pass


def fetch_public(endpoint, params):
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


def contract_month(year, month, expiry, underlying):
    # 商品期权可能在标的合约月份之前到期。下拉分组优先使用标的合约的年月。
    # 标的代码中的年份可能缩写为一位或两位，用交割年选出最接近的完整年份。
    match = FUTURES_CODE.fullmatch(underlying)
    if match and year >= 1900:
        year_digits, month_digits = match.groups()
        underlying_month = int(month_digits)
        if 1 <= underlying_month <= 12:
            period = 10 ** len(year_digits)
            matching_year = year - year % period + int(year_digits)
            year = min((matching_year - period, matching_year, matching_year + period),
                       key=lambda candidate: abs(candidate - year))
            month = underlying_month
    return f"{year:04d}-{month:02d}" if year >= 1900 and 1 <= month <= 12 else expiry[:7]


def picker_product(row):
    # OpenCTP 将同一交易所的 ETF 期权归入 ETF_O。录入下拉用标的代码细分品种。
    return row["underlying"] if row["product"] == ETF_OPTION_PRODUCT else row["product"]


def parse_contract(row):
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
    def __init__(self, database_path, fetch=None, *, metadata_fetch=None, seed_replay=True):
        # 绑定存放合约目录的 SQLite 文件。传入 fetch 后才启用远程导入。
        self._database_path = database_path
        self._fetch = fetch
        self._metadata_fetch = metadata_fetch
        self._seed_replay = seed_replay
        self._metadata_lock = Lock()
        self._metadata = {}
        self._jobs_lock = Lock()
        self._jobs = {}
        self._retry_at = {}
        self._worker = None

    def initialize(self):
        # 仅初始化本地目录。远程合约同步由实际查询触发。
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
            database.executemany(_INSERT_CONTRACT + " ON CONFLICT(exchange, instrument) DO NOTHING", (
                {**asdict(Contract(exchange, product, product.removesuffix("_spot"), name, "", "", "", 1, "", None)),
                 "catalog_imported": 0}
                for exchange, products in ETF_SPOT_PRODUCTS.items()
                for product, name in products.items()
            ))

        self.sync_metadata()

    def close(self):
        self._worker.shutdown()

    def sync_metadata(self, *, force=False):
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
                    rows = self._metadata_fetch(endpoint, params)
                    rows = [row for row in rows if isinstance(row, dict) and row.get("ExchangeID") in EXCHANGES]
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

    def exchange_names(self):
        names = EXCHANGES.copy()
        for row in self._metadata.get("markets", ()):
            if row.get("ExchangeName"):
                names[row["ExchangeID"]] = row["ExchangeName"]
        return names

    def product_names(self, exchange):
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
        return {
            row["ProductID"]: row["ProductName"]
            for row in self._metadata.get("products", ())
            if row["ExchangeID"] == exchange and row.get("ProductClass") in SUPPORTED_CLASSES
               and row.get("ProductID") and row.get("ProductName")
        } or PRODUCTS[exchange]

    def product_name(self, exchange, product):
        if exchange in SECURITIES_EXCHANGES:
            return PRODUCTS[exchange].get(product, f"{product} ETF期权")
        return self.product_names(exchange).get(product) or PRODUCTS[exchange].get(product)

    def etf_sessions(self):
        sessions = {}
        for row in self._metadata.get("times", ()):
            exchange = row["ExchangeID"]
            if exchange not in SECURITIES_EXCHANGES or row.get("ProductID") != ETF_OPTION_PRODUCT:
                continue
            try:
                segment = time.fromisoformat(row["TimeBegin"]), time.fromisoformat(row["TimeEnd"])
            except (KeyError, TypeError, ValueError):
                continue
            sessions.setdefault(exchange, []).append(segment)
        return sessions

    def refresh(self, exchange, *, force=False, wait=False):
        """Return whether refresh is pending or has failed while keeping the local directory readable."""
        if self._fetch is None:
            return False, False
        with self._jobs_lock:
            job = self._jobs.get(exchange)
            if job is None or job.done():
                with connection(self._database_path) as database:
                    saved = database.execute(
                        "SELECT succeeded_at FROM contract_sync WHERE exchange = ?", (exchange,),
                    ).fetchone()
                    imported = self._is_imported(database, exchange)
                if not force and saved and timestamp() - saved["succeeded_at"] <= WEEK:
                    return False, False
                if not force and monotonic() < self._retry_at.get(exchange, 0):
                    return False, True
                job = self._worker.submit(self._refresh_exchange, exchange)
                self._jobs[exchange] = job
            else:
                with connection(self._database_path) as database:
                    imported = self._is_imported(database, exchange)
        if wait or force or not imported:
            return False, not job.result()
        return True, False

    def _refresh_exchange(self, exchange):
        contracts = self._fetch_exchange(exchange)
        if contracts:
            self._import_exchange(exchange, contracts)
            return True
        with self._jobs_lock:
            self._retry_at[exchange] = monotonic() + RETRY_DELAY
        return False

    def _is_imported(self, database, exchange):
        # 检查这个交易所是否已有成功导入的记录。旧库里的持仓资料和内置样例起初都未标为已导入。
        return database.execute(
            "SELECT 1 FROM contracts WHERE exchange = ? AND catalog_imported = 1 LIMIT 1", (exchange,),
        ).fetchone() is not None

    def _fetch_exchange(self, exchange):
        # 下载一个交易所的目录。证券交易所筛选 ETF 期权，期货交易所筛选期货及期权。
        params = {"markets": exchange}
        if exchange in SECURITIES_EXCHANGES:
            params["products"] = ETF_OPTION_PRODUCT
        else:
            params["types"] = "futures,option"
        try:
            rows = self._fetch("instruments", params)
        except CatalogUnavailable:
            logger.warning("OpenCTP contract catalog unavailable for %s", exchange)
            return []
        return [
            contract for row in rows
            if isinstance(row, dict) and row.get("ExchangeID") == exchange and row.get("ProductClass") in SUPPORTED_CLASSES
               and (exchange not in SECURITIES_EXCHANGES or row.get("ProductID") == ETF_OPTION_PRODUCT)
            if (contract := parse_contract(row)) is not None
        ]

    def _import_exchange(self, exchange, contracts):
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

            database.execute("""
                             INSERT INTO contract_sync
                             VALUES (?, ?) ON CONFLICT(exchange) DO
                             UPDATE SET succeeded_at = excluded.succeeded_at
                             """, (exchange, timestamp()))

    def contracts(self, exchange, product):
        # 读取表单所选品种的合约，按月份和代码排序。ETF 期权按标的代码过滤。
        filters = "exchange = ? AND product = ?"
        params = (exchange, product)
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
        return [{**row, "product": picker_product(row)} for row in rows], unavailable

    def find(self, exchange, instrument):
        # 按交易所和合约代码定位资料，优先匹配原始大小写，其次兼容大小写不同的输入。
        with connection(self._database_path) as database:
            row = database.execute(f"""
                SELECT {_CONTRACT_FIELDS}, listed, price_tick FROM contracts WHERE exchange = ? AND instrument = ? COLLATE NOCASE
                ORDER BY (instrument = ?) DESC, catalog_imported DESC, instrument LIMIT 1
            """, (exchange, instrument, instrument)).fetchone()
            if row is not None:
                return Contract(**row), False
            return None, self._fetch is not None and not self._is_imported(database, exchange)
