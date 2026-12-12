import logging
import math
import re
import sys
from collections.abc import Callable, Mapping, Sequence, Set
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from threading import Condition, Lock, Thread
from time import monotonic
from typing_extensions import TypedDict
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from dashboard.catalog import CatalogUnavailable, PublicFetcher, fetch_public
from dashboard.market import Quote, valid_price

logger = logging.getLogger(__name__)
CHINA = ZoneInfo("Asia/Shanghai")
QUOTE_LINE = re.compile(r'var hq_str_([A-Za-z0-9_]+)="([^"]*)";')
FUTURES_SYMBOL = re.compile(r"([A-Za-z]+)([0-9]{3,4})(?:-?([CPcp])-?([0-9]+))?")


class SinaGreeks(TypedDict, total=False):
    delta: float | None
    gamma: float | None
    theta: float | None
    vega: float | None


def sina_symbol(code: str, securities: bool) -> str | None:
    # 把交易所合约代码转为新浪查询代码，未识别的格式返回 None。
    if re.fullmatch(r"[0-9]{8}", code) and securities:
        return f"CON_OP_{code}"
    if re.fullmatch(r"[0-9]{6}", code):
        prefix = "sz" if code.startswith(("15", "159", "399")) else "sh"
        return prefix + code
    match = FUTURES_SYMBOL.fullmatch(code)
    if not match or securities:
        return None
    product, month, side, strike = match.groups()
    if len(month) == 3:
        # 郑商所代码只有一位年份。新浪代码需要两位，按离当前年份最近的十年补齐。
        year = datetime.now(CHINA).year
        matching_year = year - year % 10 + int(month[0])
        nearest_year = min((matching_year - 10, matching_year, matching_year + 10),
                           key=lambda candidate: abs(candidate - year))
        month = f"{nearest_year % 100:02d}{month[1:]}"
    if side:
        return f"P_OP_{product.lower()}{month}{side.upper()}{strike}"
    return f"nf_{product.upper()}{month}"


def price(raw: str) -> float | None:
    # 将行情文本转成有效的正数价格，无法解析或价格无效时返回 None。
    try:
        return valid_price(float(raw))
    except ValueError:
        return None


def parse_quote(symbol: str, fields: Sequence[str]) -> Quote | None:
    # 新浪的证券、期权、金融期货和商品期货各有自己的字段顺序。
    # 校验报价日期、时间和价格后生成统一报价。至少需要成交价或一侧盘口有效。
    is_option = symbol.startswith(("CON_OP_", "P_OP_"))
    try:
        if is_option:
            stamp = datetime.fromisoformat(fields[32])
            day, time = stamp.strftime("%Y%m%d"), stamp.strftime("%H:%M:%S")
            last, bid, ask = map(price, (fields[2], fields[1], fields[3]))
            # 新浪部分股票期权快照只提供日期，并把时间填成零点。
            if symbol.startswith("CON_OP_") and time == "00:00:00":
                time = ""
        elif symbol.startswith(("sh", "sz")):
            day, time = fields[30].replace("-", ""), fields[31]
            last, bid, ask = map(price, (fields[3], fields[6], fields[7]))
        elif len(fields) >= 38 and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", fields[36]):
            day, time = fields[36].replace("-", ""), fields[37]
            last, bid, ask = map(price, (fields[3], fields[16], fields[26]))
        else:
            day, clock = fields[17].replace("-", ""), fields[1]
            time = f"{clock[:2]}:{clock[2:4]}:{clock[4:6]}"
            last, bid, ask = map(price, (fields[8], fields[6], fields[7]))
        datetime.strptime(day, "%Y%m%d")
        if time:
            datetime.strptime(time, "%H:%M:%S")
    except (IndexError, ValueError):
        return None
    if last is None and bid is None and ask is None:
        return None
    trading_day = day if symbol.startswith(("CON_OP_", "sh", "sz")) else ""
    return Quote(day, trading_day, time, last, bid, ask)


def finite_number(raw: str) -> float | None:
    # 解析允许为零或负数的 Greeks 数值，并滤除无效文本和非有限值。
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def sina_etf_greeks(fields: Sequence[str]) -> SinaGreeks:
    # 同一合约的 Greeks 和行情独立更新，成交价可以不同。
    try:
        volatility = price(fields[9])
        greeks_last = price(fields[14])
    except IndexError:
        return {}
    if greeks_last is None or volatility is None:
        return {}
    delta, gamma, theta, vega = map(finite_number, fields[5:9])
    return {
        "delta": delta if delta is not None and -1 <= delta <= 1 else None,
        "gamma": gamma,
        "theta": theta,
        "vega": vega,
    }


def fetch_sina(symbols: Sequence[str]) -> dict[str, Quote]:
    # 向新浪批量请求报价和 ETF 期权 Greeks，返回按新浪代码索引的统一报价。
    greeks = {symbol: "CON_SO_" + symbol.removeprefix("CON_OP_")
              for symbol in symbols if symbol.startswith("CON_OP_")}
    request = Request(
        "https://hq.sinajs.cn/list=" + quote(",".join([*symbols, *greeks.values()]), safe=",_"),
        headers={"Referer": "https://finance.sina.com.cn/", "Cache-Control": "no-cache"},
    )
    with urlopen(request, timeout=5) as response:
        payload = response.read().decode("gb18030", errors="replace")
    if not QUOTE_LINE.search(payload):
        raise OSError("Unexpected Sina quote response")
    records = {symbol: values.split(",") for symbol, values in QUOTE_LINE.findall(payload)}
    quotes = {}
    for symbol in symbols:
        parsed = parse_quote(symbol, records.get(symbol, []))
        if parsed is not None:
            if symbol in greeks:
                parsed = replace(parsed, **sina_etf_greeks(records.get(greeks[symbol], [])))
            quotes[symbol] = parsed
    return quotes


def at_least_as_recent(incoming: Quote, previous: Quote) -> bool:
    # 判断新报价能否覆盖缓存。先比较报价日期，同日且都有时刻时再比较时刻。
    if incoming.action_day != previous.action_day:
        return incoming.action_day > previous.action_day
    return not incoming.time or not previous.time or incoming.time >= previous.time


class SinaSnapshots:
    def __init__(
        self, *, securities: bool = False,
        fetch: Callable[[Sequence[str]], Mapping[str, Quote]] = fetch_sina, interval: float = 5,
    ) -> None:
        # 设置证券或期货快照模式、抓取函数和轮询间隔，准备后台线程。
        self._securities = securities
        self._fetch = fetch
        self._interval = interval
        self._changed = Condition()
        self._codes: set[str] = set()
        self._quotes: dict[str, Quote] = {}
        self._status = "idle"
        self._closed = False
        self._worker = Thread(target=self._run, name="sina-snapshots", daemon=True)

    def start(self) -> None:
        # 启动新浪快照轮询线程。
        self._worker.start()

    def close(self) -> None:
        # 唤醒等待中的线程，让它退出轮询后再完成关闭。
        with self._changed:
            self._closed = True
            self._changed.notify()
        self._worker.join()

    def subscribe(self, instruments: Set[str]) -> None:
        # 替换要轮询的合约集合，保留仍被订阅的报价，集合变化时唤醒线程。
        with self._changed:
            if instruments == self._codes:
                return
            self._codes = set(instruments)
            self._quotes = {code: tick for code, tick in self._quotes.items() if code in instruments}
            self._status = "connecting" if instruments else "idle"
            self._changed.notify()

    def snapshot(self) -> tuple[str, dict[str, Quote]]:
        # 读取当前轮询状态和报价副本，供看板汇总使用。
        with self._changed:
            return self._status, self._quotes.copy()

    def _run(self) -> None:
        # 等待有持仓后分批请求新浪报价。请求失败时保留仍在订阅中的最新有效报价。
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._closed or self._codes)
                if self._closed:
                    return
                requested = self._codes.copy()
            symbols = {code: sina_symbol(code, self._securities) for code in requested}
            provider_symbols = sorted({symbol for symbol in symbols.values() if symbol})
            quotes: dict[str, Quote] = {}
            failed = False
            for offset in range(0, len(provider_symbols), 40):
                try:
                    quotes.update(self._fetch(provider_symbols[offset:offset + 40]))
                except OSError as error:
                    failed = True
                    logger.debug("Sina snapshot request failed: %s", error)
            with self._changed:
                if self._closed:
                    return
                # 请求期间持仓可能已变化。只更新仍需订阅的代码，避免旧报价覆盖较新的快照。
                for code in requested & self._codes:
                    symbol = symbols[code]
                    incoming = quotes.get(symbol) if symbol is not None else None
                    previous = self._quotes.get(code)
                    if incoming and (previous is None or at_least_as_recent(incoming, previous)):
                        self._quotes[code] = incoming
                if requested == self._codes:
                    self._status = "error" if failed else "connected" if quotes else "no_quotes"
                    self._changed.wait(self._interval)


INDEX_QUOTE_MARKET = "index"


@dataclass(frozen=True)
class SnapshotBatch:
    status: str
    quotes: Mapping[tuple[str, str], Quote]
    initial: frozenset[tuple[str, str]] = frozenset()


class OpenCTPSnapshots:
    """按估值缺口获取 OpenCTP 快照，后台更新内存中的最近有效报价。"""

    def __init__(self, fetch: PublicFetcher = fetch_public) -> None:
        self._fetch = fetch
        self._lock = Lock()
        self._quotes: dict[tuple[str, str], Quote] = {}
        self._retry_at: dict[tuple[str, str], tuple[float, datetime | None]] = {}
        self._job: Future[None] | None = None

    def start(self) -> None:
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="openctp-prices")
        self._job = None

    def close(self) -> None:
        self._worker.shutdown()

    def get(self, instruments: Mapping[tuple[str, str], datetime | None]) -> SnapshotBatch:
        """立即返回已缓存的报价，并为需要更新的合约安排一批远程请求。"""
        with self._lock:
            now = monotonic()
            due = {}
            for key, closed_since in instruments.items():
                retry_at, last_close = self._retry_at.get(key, (0, None))
                if now >= retry_at or (closed_since is not None and (last_close is None or closed_since > last_close)):
                    due[key] = closed_since
            # 多个看板请求共用工作线程，合约按批拉取，避免重复访问接口。
            if due and (self._job is None or self._job.done()):
                batch = {key: due[key] for key in sorted(due)[:40]}
                self._job = self._worker.submit(self._load, batch)
            status = "connecting" if self._job and not self._job.done() else "no_quotes"
            quotes = {key: self._quotes[key] for key in instruments if key in self._quotes}
            # 首次请求结束后，无论是否取到价格，_load 都会登记下一次刷新时间。
            # 等待前一批完成的代码也在首次获取中，重试和后台刷新不再计入。
            initial = frozenset(key for key in instruments if key not in self._retry_at)
            return SnapshotBatch("connected" if quotes else status, quotes, initial)

    def _load(self, keys: Mapping[tuple[str, str], datetime | None]) -> None:
        params = {"instruments": ",".join(sorted({code for _, code in keys}))}
        # 指数报价可能来自中证指数或证券交易所，按返回的商品类别识别，避免写死市场对应表。
        if all(exchange != INDEX_QUOTE_MARKET for exchange, _ in keys):
            params["markets"] = ",".join(sorted({exchange for exchange, _ in keys}))
        try:
            rows = self._fetch("prices", params)
        except CatalogUnavailable:
            rows = []
        quotes: dict[tuple[str, str], Quote] = {}
        allowed = set(keys)
        for row in rows:
            if not isinstance(row, dict):
                continue
            key = row.get("ExchangeID"), row.get("InstrumentID")
            if not all(isinstance(value, str) for value in key):
                continue
            if row.get("ProductClass") == "i" and (INDEX_QUOTE_MARKET, key[1]) in allowed:
                key = INDEX_QUOTE_MARKET, key[1]
            if key not in allowed:
                continue
            # 普通估值可回退到收盘或结算价，Greeks 需要另存收盘价以保证两边口径一致。
            price = None
            for field in ("LastPrice", "ClosePrice", "SettlementPrice"):
                value = row.get(field)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < sys.float_info.max:
                    price = valid_price(value)
                    if price is not None:
                        break
            if price is None:
                continue
            try:
                trading_day = datetime.fromisoformat(row["TradingDay"]).strftime("%Y%m%d")
                action_day = datetime.fromisoformat(row.get("UpdateDate") or row["TradingDay"]).strftime("%Y%m%d")
                update_time = row.get("UpdateTime") or ""
                if update_time:
                    datetime.strptime(update_time, "%H:%M:%S")
            except (KeyError, TypeError, ValueError):
                continue
            close = row.get("ClosePrice")
            if (not isinstance(close, (int, float)) or isinstance(close, bool)
                    or not 0 < close < sys.float_info.max):
                close = None
            incoming = Quote(action_day, trading_day, update_time, price, None, None, close=close)
            if key not in quotes or at_least_as_recent(incoming, quotes[key]):
                quotes[key] = incoming
        with self._lock:
            for key, closed_since in keys.items():
                candidate, previous = quotes.get(key), self._quotes.get(key)
                if candidate and (previous is None or at_least_as_recent(candidate, previous)):
                    self._quotes[key] = candidate
                # 收盘价晚于最后成交价发布时，按缺价间隔重试。
                complete = candidate is not None and (closed_since is None or candidate.close is not None)
                self._retry_at[key] = monotonic() + (300 if complete else 60), closed_since
