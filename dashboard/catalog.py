import json
import re
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from urllib.parse import urlencode
from urllib.request import urlopen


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
SUPPORTED_CLASSES = {"1", "2"}
FUTURES_CODE = re.compile(r"^[A-Za-z]+([0-9]{1,2})([0-9]{2})$")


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
    url = f"http://dict.openctp.cn/{endpoint}?{urlencode(params)}"
    try:
        with urlopen(url, timeout=6) as response:
            payload = json.load(response)
        if payload["rsp_code"] == 0 and isinstance(payload["data"], list):
            return payload["data"]
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise CatalogUnavailable from error
    raise CatalogUnavailable


def contract_month(year, month, expiry, underlying):
    # 商品期权可能在标的合约月份之前到期。下拉分组优先使用标的合约的年月。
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


def parse_contract(row):
    try:
        year, month = int(row["DeliveryYear"]), int(row["DeliveryMonth"])
        expiry = row["ExpireDate"] or ""
        underlying = (row["UnderlyingInstrID"] or "").strip() if row["ProductClass"] == "2" else ""
        delivery_month = contract_month(year, month, expiry, underlying)
        if len(delivery_month) != 7 or int(row["VolumeMultiple"]) <= 0 or not row["InstrumentID"]:
            return None
        return Contract(
            row["ExchangeID"], row["ProductID"], row["InstrumentID"],
            (row["InstrumentName"] or "").strip() or row["InstrumentID"],
            delivery_month, expiry,
            underlying,
            int(row["VolumeMultiple"]), row["OptionsType"] or "", row["StrikePrice"],
        )
    except (KeyError, TypeError, ValueError):
        return None


class ContractCatalog:
    def __init__(self, fetch=None):
        self._fetch = fetch
        self._cache = {}
        self._by_code = {}
        self._lock = Lock()

    def _query(self, **params):
        key = tuple(params.items())
        now = monotonic()
        with self._lock:
            saved = self._cache.get(key)
        if saved and now < saved[0]:
            return saved[1], saved[2]
        try:
            rows = self._fetch("instruments", params) if self._fetch else []
            result = (now + 3600, rows, False)
        except CatalogUnavailable:
            # 查询失败时保留上次的目录，短暂退避后再允许重试。
            result = (now + 15, saved[1] if saved else [], True)
        with self._lock:
            self._cache[key] = result
        return result[1], result[2]

    def _contracts(self, exchange, **params):
        rows, unavailable = self._query(markets=exchange, **params)
        contracts = [
            contract for row in rows
            if row.get("ExchangeID") == exchange and row.get("ProductClass") in SUPPORTED_CLASSES
            if (contract := parse_contract(row)) is not None
        ]
        if not unavailable:
            with self._lock:
                self._by_code.update({
                    (exchange, contract.instrument.casefold()): contract for contract in contracts
                })
        return contracts, unavailable

    def contracts(self, exchange, provider_product):
        rows, unavailable = self._contracts(exchange, products=provider_product)
        return [row for row in rows if row.product == provider_product], unavailable

    def find(self, exchange, instrument):
        key = exchange, instrument.casefold()
        with self._lock:
            known = self._by_code.get(key)
        if known:
            return known, False
        rows, unavailable = self._contracts(exchange, instruments=instrument)
        return next((row for row in rows if row.instrument.casefold() == key[1]), None), unavailable
