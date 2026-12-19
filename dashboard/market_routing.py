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
    feeds: tuple[FeedStatus, ...]
    positions: list[PositionQuotes]


def _split_positions(
    positions: Iterable[PositionInstruments],
) -> tuple[list[PositionInstruments], list[PositionInstruments]]:
    futures, etf = [], []
    for position in positions:
        if position.exchange in SECURITIES_EXCHANGES:
            etf.append(position)
        else:
            futures.append(position)
    return futures, etf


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
        self._openctp = openctp_snapshots if mode == "latest" else None
        self._futures = _FuturesMarket(futures, mode, self._openctp is not None, futures_sessions)
        replay = etf_replay if mode == "replay" else None
        live = dict(etf_live or {}) if mode == "latest" else {}
        self._etf = None
        if replay is not None or live or self._openctp is not None:
            self._etf = _EtfMarket(replay, live, etf_sessions)
        self._adapters = [futures, *live.values()]
        if replay is not None:
            self._adapters.append(replay)

    def replace_subscriptions(self, positions: Iterable[PositionInstruments]) -> None:
        """按当前持仓重建各路订阅，合约与标的在同一路行情中去重。"""
        futures, etf = _split_positions(positions)
        self._futures.subscribe(futures)
        if self._etf is not None:
            self._etf.subscribe(etf)

    @contextmanager
    def running(self) -> Iterator[None]:
        # 启动已配置的行情适配器，并在退出时按启动的逆序关闭。
        with ExitStack() as shutdown:
            for adapter in self._adapters:
                adapter.start()
                shutdown.callback(adapter.close)
            if self._openctp is not None:
                self._openctp.start()
                shutdown.callback(self._openctp.close)
            yield

    def snapshot(self, positions: Iterable[PositionInstruments]) -> MarketSnapshot:
        """合并各市场的 OpenCTP 报价需求，按输入顺序返回报价和定价配对。"""
        positions = list(positions)
        futures_positions, etf_positions = _split_positions(positions)
        now = datetime.now(CHINA)
        futures = self._futures.prepare(futures_positions, now)
        etf = self._etf.prepare(etf_positions, now) if self._etf is not None else None

        needed = futures.openctp_keys()
        if self._openctp is not None and etf is not None:
            needed.update(etf.selection.requests)
        batch = self._openctp.get(needed) if self._openctp is not None and needed else SnapshotBatch("idle", {})
        primary, quotes = futures.resolve(batch)
        feeds = [primary]
        if etf is not None:
            status, etf_quotes = etf.resolve(batch)
            feeds.append(status)
            quotes.update(etf_quotes)
        unavailable = PositionQuotes(None, None, None)
        return MarketSnapshot(tuple(feeds), [quotes.get(position, unavailable) for position in positions])


@dataclass(frozen=True)
class _FuturesMarket:
    adapter: MarketAdapter
    mode: str
    use_openctp: bool
    trading_sessions: Callable[[str, str], Sequence[tuple[time, time]]] | None

    def subscribe(self, positions: Sequence[PositionInstruments]) -> None:
        codes = {position.instrument for position in positions}
        # SimNow 回放前置没有数字代码的指数现货行情。
        codes.update(position.underlying for position in positions if position.underlying and (
            self.mode == "latest" or not position.underlying.isdecimal()
        ))
        self.adapter.subscribe(codes)

    def prepare(self, positions: Sequence[PositionInstruments], now: datetime) -> _FuturesSnapshot:
        status, quotes = self.adapter.snapshot()
        feed = FeedStatus(_SNAPSHOT_SOURCE if self.mode == "latest" else FUTURES_SOURCE, "期货／股指", self.mode, status)

        pricing = {}
        closing_keys = {}
        hours_by_product = {}
        for position in positions:
            is_index = position.underlying.isdecimal()
            # 旧目录中的中金所期权系列代码不能当成期货标的参与定价。
            has_underlying = bool(position.underlying) and (position.exchange != "CFFEX" or is_index)
            product_key = position.exchange, position.product
            if product_key not in hours_by_product:
                hours = self.trading_sessions(*product_key) if self.trading_sessions else ()
                hours = hours or (_DEFAULT_CASH_SESSIONS if position.exchange == "CFFEX" else _DEFAULT_FUTURES_SESSIONS)
                closed_since = _closed_since(now, hours) if self.use_openctp else None
                hours_by_product[product_key] = hours, closed_since
            hours, closed_since = hours_by_product[product_key]
            if has_underlying:
                pricing[position] = (SPOT_MODEL if is_index else FUTURES_MODEL, _day_close(hours))
            if closed_since is not None:
                underlying_market = INDEX_QUOTE_MARKET if is_index else position.exchange
                underlying_key = (underlying_market, position.underlying) if has_underlying else None
                closing_keys[position] = ((position.exchange, position.instrument), underlying_key, closed_since)
        return _FuturesSnapshot(feed, quotes, positions, now, pricing, closing_keys)


@dataclass(frozen=True)
class _FuturesSnapshot:
    feed: FeedStatus
    quotes: Mapping[str, Quote]
    positions: Sequence[PositionInstruments]
    now: datetime
    pricing: Mapping[PositionInstruments, tuple[PricingModel, time]]
    closing_keys: Mapping[PositionInstruments, tuple[_QuoteKey, _QuoteKey | None, datetime]]

    def openctp_keys(self) -> dict[_QuoteKey, datetime | None]:
        needed: dict[_QuoteKey, datetime | None] = {}
        for instrument_key, underlying_key, closed_since in self.closing_keys.values():
            for key in (instrument_key, underlying_key):
                if key is None:
                    continue
                previous = needed.get(key)
                needed[key] = max(previous, closed_since) if previous is not None else closed_since
        return needed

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
        model, close_time = self.pricing.get(position, (None, None))
        closing = self.closing_keys.get(position)
        if closing is not None:
            instrument_key, underlying_key, _ = closing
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


@dataclass(frozen=True)
class _EtfMarket:
    replay: MarketAdapter | None
    live: Mapping[str, MarketAdapter]
    trading_sessions: Callable[[], Mapping[str, Sequence[tuple[time, time]]]] | None

    def subscribe(self, positions: Sequence[PositionInstruments]) -> None:
        codes = {position.instrument for position in positions}
        codes.update(position.underlying for position in positions if position.underlying)
        if self.replay is not None:
            self.replay.subscribe(codes)
        for adapter in self.live.values():
            adapter.subscribe(codes)

    def prepare(self, positions: Sequence[PositionInstruments], now: datetime) -> _EtfSnapshot:
        sessions = self.trading_sessions() if self.trading_sessions is not None else {}
        close_times = {}
        closed_exchanges = {}
        for exchange in SECURITIES_EXCHANGES:
            hours = sessions.get(exchange)
            # 交易时段来自本地目录，开盘集合竞价的时段单独保留。
            live_hours = (_DEFAULT_CASH_SESSIONS[0], *hours) if hours else _DEFAULT_CASH_SESSIONS
            closed_since = _closed_since(now, live_hours)
            if closed_since is not None:
                closed_exchanges[exchange] = closed_since
            close_times[exchange] = _day_close(hours or _DEFAULT_CASH_SESSIONS)
        fallback, mode = (ETF_SOURCE, "replay") if self.replay is not None else (_OPENCTP, "latest")
        selection = EtfSelection.choose(positions, now, closed_exchanges, self.live, fallback, mode)
        return _EtfSnapshot(positions, now, selection, closed_exchanges, close_times, self.replay)


@dataclass(frozen=True)
class _EtfSnapshot:
    positions: Sequence[PositionInstruments]
    now: datetime
    selection: EtfSelection
    closed_exchanges: Mapping[str, datetime]
    close_times: Mapping[str, time]
    replay: MarketAdapter | None

    def resolve(self, batch: SnapshotBatch) -> tuple[FeedStatus, dict[PositionInstruments, PositionQuotes]]:
        if self.replay is not None:
            status, quotes = self.replay.snapshot()
            requests = self.selection.requests
            prices = {key: quotes[key[1]] for key in requests if key[1] in quotes}
            initial = frozenset(requests) if status == "connecting" else frozenset()
            result = self.selection.resolve(prices, initial)
        else:
            result = self.selection.resolve(batch.quotes, batch.initial)
        routed = {position: self._resolve_position(position, result) for position in dict.fromkeys(self.positions)}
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
