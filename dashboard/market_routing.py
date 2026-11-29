from collections.abc import Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Protocol

from dashboard.catalog import SECURITIES_EXCHANGES
from dashboard.market import Quote


FUTURES_SOURCE = "SimNow"
ETF_SOURCE = "OpenCTP TTS"
_SNAPSHOT_SOURCE = "新浪财经"
_FUTURES = "futures"
_ETF = "etf"


class _MarketAdapter(Protocol):
    # 启动行情采集任务。
    def start(self) -> None: ...

    # 停止采集任务并释放它使用的资源。
    def close(self) -> None: ...

    # 用完整代码集合替换订阅，空集合表示清空。
    def subscribe(self, instruments: set[str]) -> None: ...

    # 读取当前连接状态以及以合约代码为键的报价副本。
    def snapshot(self) -> tuple[str, Mapping[str, Quote]]: ...


@dataclass(frozen=True)
class PositionInstruments:
    exchange: str
    instrument: str
    underlying: str


@dataclass(frozen=True)
class PositionQuotes:
    source: str | None
    quote: Quote | None
    underlying_quote: Quote | None


@dataclass(frozen=True)
class FeedStatus:
    source: str
    market: str
    mode: str
    status: str


@dataclass(frozen=True)
class MarketSnapshot:
    primary: FeedStatus
    feeds: tuple[FeedStatus, ...]
    positions: list[PositionQuotes]


@dataclass(frozen=True)
class _Feed:
    adapter: _MarketAdapter
    source: str
    market: str
    supports_numeric_underlyings: bool


def _market_for(exchange: str) -> str:
    # 按交易所把沪深证券行情和期货、股指行情送往各自的适配器。
    return _ETF if exchange in SECURITIES_EXCHANGES else _FUTURES


class MarketRouter:
    def __init__(self, futures: _MarketAdapter, *, etf: _MarketAdapter | None = None, mode: str):
        # 登记各路行情适配器、来源名称和数字代码标的的订阅能力。
        self._mode = mode
        latest = mode == "latest"
        self._feeds = {
            _FUTURES: _Feed(futures, _SNAPSHOT_SOURCE if latest else FUTURES_SOURCE, "期货／股指", latest),
        }
        if etf is not None:
            self._feeds[_ETF] = _Feed(etf, _SNAPSHOT_SOURCE if latest else ETF_SOURCE, "ETF 期权", True)

    def replace_subscriptions(self, positions: Iterable[PositionInstruments]) -> None:
        """按当前持仓重建各路订阅，合约与标的在同一路行情中去重。"""
        instruments = {key: set() for key in self._feeds}
        for position in positions:
            key = _market_for(position.exchange)
            feed = self._feeds.get(key)
            if feed is None:
                continue
            instruments[key].add(position.instrument)
            underlying = position.underlying
            # 期货回放前置无法提供数字代码的指数现货行情。
            if underlying and (feed.supports_numeric_underlyings or not underlying.isdecimal()):
                instruments[key].add(underlying)
        for key, feed in self._feeds.items():
            feed.adapter.subscribe(instruments[key])

    @contextmanager
    def running(self) -> Iterator[None]:
        # 启动已配置的行情适配器，并在退出时按启动的逆序关闭。
        with ExitStack() as shutdown:
            for feed in self._feeds.values():
                feed.adapter.start()
                shutdown.callback(feed.adapter.close)
            yield

    def snapshot(self, positions: Iterable[PositionInstruments]) -> MarketSnapshot:
        """每路行情只读取一次，按输入顺序返回合约及标的报价。"""
        snapshots = {}
        statuses = {}
        for key, feed in self._feeds.items():
            status, quotes = feed.adapter.snapshot()
            snapshots[key] = quotes
            statuses[key] = FeedStatus(feed.source, feed.market, self._mode, status)

        routed_quotes = []
        for position in positions:
            key = _market_for(position.exchange)
            feed_status = statuses.get(key)
            if feed_status is None:
                routed_quotes.append(PositionQuotes(None, None, None))
                continue
            quotes = snapshots[key]
            routed_quotes.append(PositionQuotes(
                feed_status.source, quotes.get(position.instrument), quotes.get(position.underlying),
            ))
        return MarketSnapshot(statuses[_FUTURES], tuple(statuses.values()), routed_quotes)
