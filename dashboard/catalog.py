import json
import logging
import math
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import urlopen

from dashboard.database import connection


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
FUTURES_CODE = re.compile(r"^[A-Za-z]+([0-9]{1,2})([0-9]{2})$")
_CONTRACT_FIELDS = "exchange, instrument, product, name, month, expiry, underlying, multiplier, option_type, strike"
_INSERT_CONTRACT = f"""INSERT INTO contracts ({_CONTRACT_FIELDS}, catalog_imported)
    VALUES (:exchange, :instrument, :product, :name, :month, :expiry,
            :underlying, :multiplier, :option_type, :strike, :catalog_imported)"""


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


SILVER_REPLAY = Contract(
    "SHFE", "ag_o", "ag2701C9700", "ag2701C9700", "2027-01", "2026-12-25",
    "ag2701", 15, "1", 9700,
)


class CatalogUnavailable(Exception):
    pass


def fetch_public(endpoint, params):
    # 请求 OpenCTP 公共目录并返回原始记录。网络异常和无效响应统一视为目录不可用。
    url = f"http://dict.openctp.cn/{endpoint}?{urlencode(params)}"
    try:
        with urlopen(url, timeout=6) as response:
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
        return Contract(
            row["ExchangeID"], product, instrument, (row["InstrumentName"] or "").strip() or instrument,
            delivery_month, expiry, underlying, multiplier, option_type, strike,
        )
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        return None


class ContractCatalog:
    def __init__(self, database_path, fetch=None):
        # 绑定存放合约目录的 SQLite 文件。传入 fetch 后，启动时才会请求供应方。
        self._database_path = database_path
        self._fetch = fetch

    def initialize(self):
        # 创建或迁移合约表，补入回放样例，并从 OpenCTP 导入仍缺目录的交易所。
        with connection(self._database_path) as database:
            database.execute("BEGIN IMMEDIATE")
            database.execute("""
                CREATE TABLE IF NOT EXISTS contracts (
                    exchange TEXT NOT NULL, instrument TEXT NOT NULL, product TEXT NOT NULL,
                    name TEXT NOT NULL, month TEXT NOT NULL, expiry TEXT NOT NULL, underlying TEXT NOT NULL,
                    multiplier INTEGER NOT NULL, option_type TEXT NOT NULL, strike REAL,
                    catalog_imported INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (exchange, instrument)
                )
            """)
            if not any(column["name"] == "catalog_imported" for column in database.execute("PRAGMA table_info(contracts)")):
                database.execute("ALTER TABLE contracts ADD COLUMN catalog_imported INTEGER NOT NULL DEFAULT 0")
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
            database.execute(_INSERT_CONTRACT + " ON CONFLICT(exchange, instrument) DO NOTHING",
                             {**asdict(SILVER_REPLAY), "catalog_imported": 0})
            missing = [exchange for exchange in EXCHANGES if not self._is_imported(database, exchange)]

        if self._fetch is not None and missing:
            # 每个交易所独立导入，单次请求失败时，下次启动可以只补缺失的交易所。
            with ThreadPoolExecutor(max_workers=4) as pool:
                for exchange, contracts in zip(missing, pool.map(self._fetch_exchange, missing), strict=True):
                    if contracts:
                        self._import_exchange(exchange, contracts)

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
            if (contract := parse_contract(row)) is not None
        ]

    def _import_exchange(self, exchange, contracts):
        # 在同一事务内写入一个交易所的合约。拿到写锁后复查导入状态，以免并发启动时重复写入。
        with connection(self._database_path) as database:
            database.execute("BEGIN IMMEDIATE")
            if self._is_imported(database, exchange):
                return
            database.executemany(_INSERT_CONTRACT + """
                ON CONFLICT(exchange, instrument) DO UPDATE SET
                    product = excluded.product, name = excluded.name, month = excluded.month, expiry = excluded.expiry,
                    underlying = excluded.underlying, multiplier = excluded.multiplier,
                    option_type = excluded.option_type, strike = excluded.strike, catalog_imported = 1
            """, ({**asdict(contract), "catalog_imported": 1} for contract in contracts))

    def contracts(self, exchange, product):
        # 读取表单所选品种的合约，按月份和代码排序。ETF 期权按标的代码过滤。
        filters = "exchange = ? AND product = ?"
        params = (exchange, product)
        if exchange in SECURITIES_EXCHANGES:
            filters += " AND underlying = ?"
            params = (exchange, ETF_OPTION_PRODUCT, product)
        with connection(self._database_path) as database:
            rows = database.execute(
                f"SELECT {_CONTRACT_FIELDS} FROM contracts WHERE {filters} ORDER BY month, instrument", params,
            ).fetchall()
            unavailable = self._fetch is not None and not self._is_imported(database, exchange)
        return [{**row, "product": picker_product(row)} for row in rows], unavailable

    def find(self, exchange, instrument):
        # 按交易所和合约代码定位资料，优先匹配原始大小写，其次兼容大小写不同的输入。
        with connection(self._database_path) as database:
            row = database.execute(f"""
                SELECT {_CONTRACT_FIELDS} FROM contracts WHERE exchange = ? AND instrument = ? COLLATE NOCASE
                ORDER BY (instrument = ?) DESC, catalog_imported DESC, instrument LIMIT 1
            """, (exchange, instrument, instrument)).fetchone()
            if row is not None:
                return Contract(**row), False
            return None, self._fetch is not None and not self._is_imported(database, exchange)
