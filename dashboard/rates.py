import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Error as SQLiteError
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, timedelta
from html.parser import HTMLParser
from math import isfinite
from threading import Lock
from time import monotonic
from urllib.parse import urlencode
from urllib.request import urlopen

from dashboard.database import connection

logger = logging.getLogger(__name__)
HISTORY = "https://yield.chinabond.com.cn/cbweb-pbc-web/pbc/historyQuery"
# 覆盖周末和较长假期。超过回看窗口时回退到缺利率状态。
LOOKBACK = timedelta(days=14)


@dataclass(frozen=True, slots=True)
class TreasuryRate:
    """三个月国债曲线日期和用于折现的年化小数。"""

    curve_date: date
    annual_rate: float


class _RateTable(HTMLParser):
    """从中债历史查询页面读取国债曲线的三个月期限。"""

    def __init__(self) -> None:
        super().__init__()
        self.rows: dict[date, float] = {}
        self.cells: list[str] = []
        self.cell: list[str] | None = None
        self.three_month_column: int | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.cells = []
        elif tag == "td":
            self.cell = []

    def handle_data(self, text: str) -> None:
        if self.cell is not None:
            self.cell.append(text)

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self.cell is not None:
            self.cells.append("".join(self.cell).strip())
            self.cell = None
        if tag != "tr" or len(self.cells) < 3:
            return
        # 用表头定位三个月期限，列顺序变化时不会误用其他期限。
        if self.cells[:2] == ["曲线名称", "日期"]:
            self.three_month_column = self.cells.index("3月") if "3月" in self.cells else None
        column = self.three_month_column
        if column is not None and column < len(self.cells) and self.cells[0] == "中债国债收益率曲线":
            try:
                day = date.fromisoformat(self.cells[1])
                # 页面展示年化百分数，定价模型接收年化小数。
                rate = float(self.cells[column]) / 100
            except ValueError:
                return
            if isfinite(rate) and -0.1 < rate < 0.2:
                self.rows[day] = rate


def fetch_rates(start: date, end: date) -> dict[date, float]:
    # 查询窗口以估值日期推导，并再次过滤服务端返回的日期。
    params = urlencode({"startDate": start, "endDate": end, "gjqx": 0, "locale": "cn_ZH", "qxId": "ycqx"})
    with urlopen(f"{HISTORY}?{params}", timeout=8) as response:
        table = _RateTable()
        table.feed(response.read().decode("utf-8"))
    return {day: rate for day, rate in table.rows.items() if start <= day <= end}


class ChinaBondRates:
    """后台同步三个月国债收益率，为看板估值提供可追溯的 SQLite 缓存。"""

    def __init__(self, database_path: Path, fetch: Callable[[date, date], dict[date, float]] = fetch_rates) -> None:
        self._path = database_path
        self._fetch = fetch
        self._lock = Lock()

    def start(self) -> None:
        # 启动时先读本地记录，已有利率可以在远程刷新前用于估值。
        with connection(self._path) as database:
            database.execute("CREATE TABLE IF NOT EXISTS cgb_3m_rates (day TEXT PRIMARY KEY, rate REAL NOT NULL)")
            self._rates = {
                date.fromisoformat(row["day"]): row["rate"]
                for row in database.execute("SELECT day, rate FROM cgb_3m_rates")
            }
        self._retry_at: dict[date, float] = {}
        self._job: Future[None] | None = None
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chinabond")

    def close(self) -> None:
        self._pool.shutdown()

    def get(self, valuation_day: date) -> TreasuryRate | None:
        """返回截止日期之前最近一条利率，同时按需安排后台刷新。"""
        with self._lock:
            # HTTP 和 WebSocket 共用缓存，同一时间只发起一批远程查询。
            if (monotonic() >= self._retry_at.get(valuation_day, 0)
                    and (self._job is None or self._job.done())):
                self._job = self._pool.submit(self._refresh, valuation_day)
            # 截止日期不含当天，避免回放和日盘估值用到当时尚未公布的曲线。
            day = max((day for day in self._rates if valuation_day - LOOKBACK <= day < valuation_day), default=None)
            return TreasuryRate(day, self._rates[day]) if day is not None else None

    def _refresh(self, valuation_day: date) -> None:
        rates = {}
        try:
            rates = self._fetch(valuation_day - LOOKBACK, valuation_day - timedelta(days=1))
            if rates:
                with connection(self._path) as database:
                    database.executemany("INSERT OR REPLACE INTO cgb_3m_rates VALUES (?, ?)",
                                         [(day.isoformat(), rate) for day, rate in rates.items()])
        except (OSError, ValueError, SQLiteError) as error:
            logger.warning("ChinaBond 3M rate refresh failed: %s", error)
        with self._lock:
            self._rates.update(rates)
            # 成功后每小时最多查一次。查不到数据时缩短重试间隔，同时保留已有记录。
            self._retry_at[valuation_day] = monotonic() + (3600 if rates else 60)
