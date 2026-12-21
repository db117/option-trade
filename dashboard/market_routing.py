from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence, Set
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from typing import Protocol

from dashboard.catalog import CHINA, SECURITIES_EXCHANGES
from dashboard.etf_market import EtfSelection, EtfSelectionResult
from dashboard.greeks import FUTURES_MODEL, SPOT_MODEL, PricingInputs, PricingModel, etf_pricing_inputs, pricing_inputs
from dashboard.market import Quote
from dashboard.snapshots import INDEX_QUOTE_MARKET, SnapshotBatch

FUTURES_SOURCE = "SimNow"
ETF_SOURCE = "OpenCTP TTS"
NANHUA_SOURCE = "南华期货"
FOUNDER_SOURCE = "方正中期"
_SNAPSHOT_SOURCE = "新浪财经"
_OPENCTP = "OpenCTP"
_DEFAULT_CASH_SESSIONS = ((time(9, 15), time(9, 25)), (time(9, 30), time(11, 30)), (time(13), time(15)))
# 尚未同步到时段的商品期权，保守地按常规日盘和最长夜盘判断是否休市。
_DEFAULT_FUTURES_SESSIONS = (
    (time(9), time(10, 15)), (time(10, 30), time(11, 30)), (time(13, 30), time(15)),
    (time(21), time(2, 30)),
)

_QuoteKey = tuple[str, str]


class MarketAdapter(Protocol):
    # 启动行情采集任务。
    def start(self) -> None: ...

    # 停止采集任务并释放它使用的资源。
    def close(self) -> None: ...

    # 用完整代码集合替换订阅，空集合表示清空。
    def subscribe(self, instruments: Set[str]) -> None: ...

    # 读取当前连接状态以及以合约代码为键的报价副本。
    def snapshot(self) -> tuple[str, Mapping[str, Quote]]: ...


class SnapshotAdapter(Protocol):
    def start(self) -> None: ...
    def close(self) -> None: ...

    def get(self, instruments: Mapping[_QuoteKey, datetime | None]) -> SnapshotBatch: ...


@dataclass(frozen=True)
class PositionInstruments:
    exchange: str
    instrument: str
    underlying: str
    product: str = ""

    @property
    def is_etf(self) -> bool:
        return self.exchange in SECURITIES_EXCHANGES


@dataclass(frozen=True)
class PositionQuotes:
    source: str | None
    quote: Quote | None
    underlying_quote: Quote | None
    mode: str | None = None
    underlying_source: str | None = None
    # 行情路由只在期权和标的通过配对检查后交付估值时刻和两边价格。
    greeks_inputs: PricingInputs | None = None
    pricing_model: PricingModel | None = None
    close_time: time | None = None


@dataclass(frozen=True)
class FeedStatus:
    source: str
    market: str
    mode: str
    status: str


@dataclass(frozen=True)
class MarketSnapshot:
    as_of: datetime
    feeds: tuple[FeedStatus, ...]
    positions: list[PositionQuotes]


def _day_close(hours: Sequence[tuple[time, time]]) -> time:
    # 日盘最终收盘时刻用于 ACT/365F，跨午夜的夜盘结束时刻不参与选择。
    return max((end for start, end in hours if time(8) <= start < end <= time(18)), default=time(15))


class MarketRouter:
    def __init__(
        self, futures: MarketAdapter, *, mode: str, etf_replay: MarketAdapter | None = None,
        etf_live: Mapping[str, MarketAdapter] | None = None,
        etf_sessions: Callable[[], Mapping[str, Sequence[tuple[time, time]]]] | None = None,
        openctp_snapshots: SnapshotAdapter | None = None,
        futures_sessions: Callable[[str, str], Sequence[tuple[time, time]]] | None = None,
    ) -> None:
        self._mode = mode
        self._futures = futures
        self._futures_sessions = futures_sessions
        self._etf_sessions = etf_sessions
        self._openctp = openctp_snapshots if mode == "latest" else None
        self._live = dict(etf_live or {}) if mode == "latest" else {}
        self._replay = etf_replay if mode == "replay" else None
        self._etf_adapters = [self._replay] if self._replay is not None else list(self._live.values())

    def replace_subscriptions(self, positions: Iterable[PositionInstruments]) -> None:
        """按当前持仓重建各路订阅，合约与标的在同一路行情中去重。"""
        futures, etf = set(), set()
        for position in positions:
            codes = etf if position.is_etf else futures
            codes.add(position.instrument)
            # SimNow 回放前置没有数字代码的指数现货行情。
            if position.underlying and (
                position.is_etf or self._mode == "latest" or not position.underlying.isdecimal()
            ):
                codes.add(position.underlying)
        self._futures.subscribe(futures)
        for adapter in self._etf_adapters:
            adapter.subscribe(etf)

    @contextmanager
    def running(self) -> Iterator[None]:
        # 启动已配置的行情适配器，并在退出时按启动的逆序关闭。
        with ExitStack() as shutdown:
            for adapter in (self._futures, *self._etf_adapters, self._openctp):
                if adapter is not None:
                    adapter.start()
                    shutdown.callback(adapter.close)
            yield

    def snapshot(self, positions: Iterable[PositionInstruments]) -> MarketSnapshot:
        """合并各市场的 OpenCTP 报价需求，按输入顺序返回报价和定价配对。"""
        positions = list(positions)
        now = datetime.now(CHINA)
        unique = dict.fromkeys(positions)
        futures = [p for p in unique if not p.is_etf]
        markets: list[_FuturesSnapshot | _EtfSnapshot] = [
            _FuturesSnapshot(futures, now, self._futures, self._mode, self._futures_sessions,
                             use_openctp=self._openctp is not None),
        ]
        if self._etf_adapters or self._openctp is not None:
            etf = [p for p in unique if p.is_etf]
            sessions = self._etf_sessions() if self._etf_sessions else {}
            markets.append(_EtfSnapshot(etf, now, self._live, self._replay, sessions))

        batch = SnapshotBatch("idle", {})
        if self._openctp is not None:
            needed = {key: end for market in markets for key, end in market.requests.items()}
            if needed:
                batch = self._openctp.get(needed)
        feeds, quotes = [], {}
        for market in markets:
            feed, routed = market.resolve(batch)
            feeds.append(feed)
            quotes.update(routed)
        unavailable = PositionQuotes(None, None, None)
        return MarketSnapshot(now, tuple(feeds), [quotes.get(position, unavailable) for position in positions])


class _FuturesSnapshot:
    def __init__(
        self, positions: Sequence[PositionInstruments], now: datetime, adapter: MarketAdapter, mode: str,
        trading_sessions: Callable[[str, str], Sequence[tuple[time, time]]] | None, use_openctp: bool,
    ) -> None:
        self.positions = positions
        self.now = now
        status, self.quotes = adapter.snapshot()
        self.feed = FeedStatus(_SNAPSHOT_SOURCE if mode == "latest" else FUTURES_SOURCE, "期货／股指", mode, status)
        self.requests: dict[_QuoteKey, datetime] = {}
        self.pricing: dict[PositionInstruments, tuple[PricingModel | None, time]] = {}
        self.closing_keys: dict[PositionInstruments, tuple[_QuoteKey, _QuoteKey | None]] = {}
        hours_by_product = {}
        for position in positions:
            is_index = position.underlying.isdecimal()
            # 旧目录中的中金所期权系列代码不能当成期货标的参与定价。
            has_underlying = bool(position.underlying) and (position.exchange != "CFFEX" or is_index)
            product_key = position.exchange, position.product
            if product_key not in hours_by_product:
                hours = trading_sessions(*product_key) if trading_sessions else ()
                hours = hours or (_DEFAULT_CASH_SESSIONS if position.exchange == "CFFEX" else _DEFAULT_FUTURES_SESSIONS)
                closed_since = _closed_since(now, hours) if use_openctp else None
                hours_by_product[product_key] = _day_close(hours), closed_since
            close_time, closed_since = hours_by_product[product_key]
            model = SPOT_MODEL if is_index else FUTURES_MODEL
            self.pricing[position] = (model if has_underlying else None, close_time)
            if closed_since is not None:
                underlying_market = INDEX_QUOTE_MARKET if is_index else position.exchange
                underlying_key = (underlying_market, position.underlying) if has_underlying else None
                instrument_key = position.exchange, position.instrument
                self.closing_keys[position] = instrument_key, underlying_key
                for key in (instrument_key, underlying_key):
                    if key is not None:
                        self.requests[key] = max(self.requests.get(key, closed_since), closed_since)

    def resolve(self, batch: SnapshotBatch) -> tuple[FeedStatus, dict[PositionInstruments, PositionQuotes]]:
        routed = {position: self._resolve_position(position, batch.quotes) for position in self.positions}
        feed = self.feed
        if self.closing_keys:
            if len(self.closing_keys) == len(routed):
                feed = replace(feed, source=_OPENCTP, status=batch.status)
            else:
                status = "connected" if "connected" in (feed.status, batch.status) else feed.status
                feed = replace(feed, source=f"{feed.source} / {_OPENCTP}", status=status)
        return feed, routed

    def _resolve_position(self, position: PositionInstruments, openctp: Mapping[_QuoteKey, Quote]) -> PositionQuotes:
        mode = self.feed.mode
        model, close_time = self.pricing[position]
        closing = self.closing_keys.get(position)
        if closing is not None:
            instrument_key, underlying_key = closing
            quote = openctp.get(instrument_key)
            underlying = openctp.get(underlying_key) if underlying_key is not None else None
            inputs = pricing_inputs(
                quote, underlying, "snapshot", self.now, close_time=close_time,
            )
            return PositionQuotes(_OPENCTP, quote, underlying, mode,
                                  _OPENCTP if underlying is not None else None, inputs, model, close_time)

        quote = self.quotes.get(position.instrument)
        underlying = self.quotes.get(position.underlying)
        inputs = None
        if model is not None and mode == "replay":
            # 回放按 Tick 的实际时刻配对，商品期货夜盘允许真正的零点报价。
            inputs = pricing_inputs(
                quote, underlying, "replay", self.now, allow_midnight=model == FUTURES_MODEL,
            )
        return PositionQuotes(self.feed.source, quote, underlying, mode, greeks_inputs=inputs,
                              pricing_model=model, close_time=close_time)


def _closed_since(now: datetime, sessions: Sequence[tuple[time, time]]) -> datetime | None:
    """盘中返回 None，休市返回最近一个交易时段的结束时点。"""
    day = now.date()
    previous = day - timedelta(days=1)
    while previous.weekday() >= 5:
        previous -= timedelta(days=1)
    last_end = None
    for opening_day in (previous, day):
        if opening_day.weekday() >= 5:
            continue
        for start, end in sessions:
            start_at = datetime.combine(opening_day, start, tzinfo=CHINA)
            end_day = opening_day + timedelta(days=1) if end < start else opening_day
            end_at = datetime.combine(end_day, end, tzinfo=CHINA)
            if start_at <= now < end_at:
                return None
            if end_at <= now and (last_end is None or end_at > last_end):
                last_end = end_at
    return last_end


class _EtfSnapshot:
    def __init__(
        self, positions: Sequence[PositionInstruments], now: datetime, live: Mapping[str, MarketAdapter],
        replay: MarketAdapter | None, sessions: Mapping[str, Sequence[tuple[time, time]]],
    ) -> None:
        self.positions = positions
        self.now = now
        self.replay = replay
        self.close_times: dict[str, time] = {}
        self.closed_exchanges: dict[str, datetime] = {}
        for exchange in {p.exchange for p in positions}:
            hours = sessions.get(exchange)
            # 交易时段来自本地目录，开盘集合竞价的时段单独保留。
            live_hours = (_DEFAULT_CASH_SESSIONS[0], *hours) if hours else _DEFAULT_CASH_SESSIONS
            closed_since = _closed_since(now, live_hours)
            if closed_since is not None:
                self.closed_exchanges[exchange] = closed_since
            self.close_times[exchange] = _day_close(hours or _DEFAULT_CASH_SESSIONS)
        fallback, mode = (ETF_SOURCE, "replay") if self.replay is not None else (_OPENCTP, "latest")
        self.selection = EtfSelection.choose(positions, now, self.closed_exchanges, live, fallback, mode)
        self.requests = self.selection.requests

    def resolve(self, batch: SnapshotBatch) -> tuple[FeedStatus, dict[PositionInstruments, PositionQuotes]]:
        if self.replay is not None:
            status, quotes = self.replay.snapshot()
            prices = {key: quotes[key[1]] for key in self.requests if key[1] in quotes}
            initial = frozenset(self.requests) if status == "connecting" else frozenset()
            result = self.selection.resolve(prices, initial)
        else:
            result = self.selection.resolve(batch.quotes, batch.initial)
        routed = {position: self._resolve_position(position, result) for position in self.positions}
        feed = FeedStatus(" / ".join(result.sources), "ETF 期权", result.mode, result.status)
        return feed, routed

    def _resolve_position(self, position: PositionInstruments, result: EtfSelectionResult) -> PositionQuotes:
        contract = result.quotes[position.exchange, position.instrument]
        spot = result.quotes.get((position.exchange, position.underlying))
        source, quote, mode = contract.source, contract.quote, contract.mode
        underlying = spot.quote if spot else None
        underlying_source = spot.source if spot else None
        if not position.underlying:
            return PositionQuotes(source, quote, underlying, mode, underlying_source)
        close_time = self.close_times[position.exchange]
        if mode == "replay":
            inputs = pricing_inputs(quote, underlying, "replay", self.now)
        else:
            inputs = etf_pricing_inputs(
                quote, underlying, self.now, close_time, option_live=contract.live,
                spot_live=spot is not None and spot.live,
                closed=position.exchange in self.closed_exchanges,
            )
        return PositionQuotes(source, quote, underlying, mode, underlying_source, inputs, SPOT_MODEL, close_time)
