from pathlib import Path
from sqlite3 import Row
from threading import Lock

from dashboard.database import connection
from dashboard.market_routing import MarketRouter, PositionInstruments


def position_instruments(row: Row) -> PositionInstruments:
    return PositionInstruments(row["exchange"], row["instrument"], row["underlying"], row["product"])


class PositionSubscriptions:
    def __init__(self, database_path: Path, market_router: MarketRouter) -> None:
        self._database_path = database_path
        self._market_router = market_router
        self._lock = Lock()

    def synchronize(self) -> None:
        # 持仓写入和目录后台任务均在提交后调用。串行读取和交接，避免旧集合覆盖新集合。
        with self._lock:
            with connection(self._database_path) as database:
                holdings = database.execute("""
                    SELECT DISTINCT p.exchange, p.instrument, c.underlying, c.product
                    FROM positions AS p JOIN contracts AS c USING (exchange, instrument)
                """).fetchall()
            self._market_router.replace_subscriptions(position_instruments(holding) for holding in holdings)
