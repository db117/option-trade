from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence, Set
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from dashboard.catalog import SECURITIES_EXCHANGES
from dashboard.greeks import FUTURES_MODEL, SPOT_MODEL, PricingInputs, PricingModel, pricing_inputs
from dashboard.market import Quote
from dashboard.snapshots import INDEX_QUOTE_MARKET

FUTURES_SOURCE = "SimNow"
ETF_SOURCE = "OpenCTP TTS"
NANHUA_SOURCE = "南华期货"
FOUNDER_SOURCE = "方正中期"
_SNAPSHOT_SOURCE = "新浪财经"
_OPENCTP = "OpenCTP"
_CHINA = ZoneInfo("Asia/Shanghai")
_DEFAULT_CASH_SESSIONS = ((time(9, 15), time(9, 25)), (time(9, 30), time(11, 30)), (time(13), time(15)))
_ETF_MAX_QUOTE_AGE = timedelta(seconds=30)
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

    def get(self, instruments: Mapping[_QuoteKey, datetime | None]) -> tuple[str, Mapping[_QuoteKey, Quote]]: ...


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
    primary: FeedStatus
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
        self, futures: MarketAdapter, *, etf: MarketAdapter | None = None, mode: str,
        etf_live: Mapping[str, MarketAdapter] | None = None,
        etf_sessions: Callable[[], Mapping[str, Sequence[tuple[time, time]]]] | None = None,
        openctp_snapshots: SnapshotAdapter | None = None,
        local_greeks: bool = False,
        futures_sessions: Callable[[str, str], Sequence[tuple[time, time]]] | None = None,
    ) -> None:
        self._openctp = openctp_snapshots if mode == "latest" else None
        use_openctp = self._openctp is not None
        live = dict(etf_live or {})
        self._futures = _FuturesMarket(futures, mode, local_greeks, use_openctp, futures_sessions)
        self._etf = _EtfMarket(etf, live, mode, local_greeks, use_openctp, etf_sessions) if etf is not None else None
        self._adapters = [futures]
        if etf is not None:
            self._adapters.append(etf)
        self._adapters.extend(live.values())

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
        now = datetime.now(_CHINA)
        futures = self._futures.prepare(futures_positions, now)
        etf = self._etf.prepare(etf_positions, now) if self._etf is not None else None

        needed = futures.openctp_keys()
        if etf is not None:
            needed.update(etf.openctp_keys())
        snapshot_status = "idle"
        openctp: Mapping[_QuoteKey, Quote] = {}
        if self._openctp is not None and needed:
            snapshot_status, openctp = self._openctp.get(needed)

        primary, quotes = futures.resolve(openctp, snapshot_status)
        feeds = [primary]
        if etf is not None:
            status, etf_quotes = etf.resolve(openctp, snapshot_status)
            feeds.append(status)
            quotes.update(etf_quotes)
        unavailable = PositionQuotes(None, None, None)
        return MarketSnapshot(primary, tuple(feeds), [quotes.get(position, unavailable) for position in positions])


@dataclass(frozen=True)
class _FuturesMarket:
    adapter: MarketAdapter
    mode: str
    local_greeks: bool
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
        if not (self.local_greeks or self.use_openctp):
            return _FuturesSnapshot(feed, quotes, positions, now, {}, {})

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
            if self.local_greeks and has_underlying:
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

    def resolve(
            self, openctp: Mapping[_QuoteKey, Quote], snapshot_status: str,
    ) -> tuple[FeedStatus, dict[PositionInstruments, PositionQuotes]]:
        routed = {position: self._resolve_position(position, openctp) for position in self.positions}
        feed = self.feed
        if self.closing_keys:
            if len(self.closing_keys) == len(routed):
                feed = replace(feed, source=_OPENCTP, status=snapshot_status)
            else:
                status = "connected" if "connected" in (feed.status, snapshot_status) else feed.status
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
                quote, underlying, mode, self.now, same_live_session=False, closing_snapshot=True,
                close_time=close_time,
            )
            return PositionQuotes(_OPENCTP, quote, underlying, mode,
                                  _OPENCTP if underlying is not None else None, inputs, model, close_time)

        quote = self.quotes.get(position.instrument)
        underlying = self.quotes.get(position.underlying)
        inputs = None
        if model is not None and mode == "replay":
            # 回放按 Tick 的实际时刻配对，商品期货夜盘允许真正的零点报价。
            inputs = pricing_inputs(
                quote, underlying, mode, self.now, same_live_session=False, closing_snapshot=False,
                allow_midnight=model == FUTURES_MODEL,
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
            start_at = datetime.combine(opening_day, start, tzinfo=_CHINA)
            end_day = opening_day + timedelta(days=1) if end < start else opening_day
            end_at = datetime.combine(end_day, end, tzinfo=_CHINA)
            if start_at <= now < end_at:
                return None
            if end_at <= now and (last_end is None or end_at > last_end):
                last_end = end_at
    return last_end


@dataclass(frozen=True)
class _EtfMarket:
    adapter: MarketAdapter
    live: Mapping[str, MarketAdapter]
    mode: str
    local_greeks: bool
    use_openctp: bool
    trading_sessions: Callable[[], Mapping[str, Sequence[tuple[time, time]]]] | None

    def subscribe(self, positions: Sequence[PositionInstruments]) -> None:
        codes = {position.instrument for position in positions}
        codes.update(position.underlying for position in positions if position.underlying)
        # ETF 的价格走柜台和 OpenCTP 且 Greeks 由本地计算时，无需订阅新浪。
        self.adapter.subscribe(set() if self.local_greeks and self.use_openctp else codes)
        for adapter in self.live.values():
            adapter.subscribe(codes)

    def prepare(self, positions: Sequence[PositionInstruments], now: datetime) -> _EtfSnapshot:
        status, quotes = self.adapter.snapshot()
        feed = FeedStatus(_SNAPSHOT_SOURCE if self.mode == "latest" else ETF_SOURCE, "ETF 期权", self.mode, status)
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
        live_quotes = self._live_quotes(positions, now, SECURITIES_EXCHANGES - closed_exchanges.keys())
        return _EtfSnapshot(feed, quotes, positions, now, tuple(self.live), live_quotes, closed_exchanges,
                            close_times, self.local_greeks, self.use_openctp)

    def _live_quotes(
        self, positions: Sequence[PositionInstruments], now: datetime, open_exchanges: Set[str],
    ) -> dict[str, tuple[str, Quote]]:
        if not self.live or not open_exchanges:
            return {}
        exchanges = {
            code: position.exchange for position in positions
            for code in (position.instrument, position.underlying) if code
        }
        selected = {}
        # 逐个合约选择第一路合格报价，主线缺价时只让该合约切到备用线。
        for source, adapter in self.live.items():
            status, quotes = adapter.snapshot()
            if status not in {"connected", "subscription_error"}:
                continue
            for code, quote in quotes.items():
                if code in selected or exchanges.get(code) not in open_exchanges or not _has_price(quote):
                    continue
                received = quote.received_at
                if received is not None:
                    if quote.action_day != received.strftime("%Y%m%d"):
                        continue
                    # 期权盘口变化时前置可能沿用旧成交时刻，盘中按实际收到推送的时间配对。
                    quote = replace(quote, time=received.strftime("%H:%M:%S"))
                if _fresh_etf_quote(quote, now):
                    selected[code] = (source, quote)
        return selected


@dataclass(frozen=True)
class _EtfSnapshot:
    feed: FeedStatus
    quotes: Mapping[str, Quote]
    positions: Sequence[PositionInstruments]
    now: datetime
    live_sources: tuple[str, ...]
    live_quotes: Mapping[str, tuple[str, Quote]]
    closed_exchanges: Mapping[str, datetime]
    close_times: Mapping[str, time]
    local_greeks: bool
    use_openctp: bool

    def _live_underlying(self, position: PositionInstruments) -> tuple[str, Quote] | None:
        spot = self.live_quotes.get(position.underlying)
        # 本地定价可以用有效盘口，沿用外部 Greeks 时标的实时价需要有最近价。
        return spot if spot is not None and (self.local_greeks or spot[1].last is not None) else None

    def openctp_keys(self) -> dict[_QuoteKey, datetime | None]:
        needed: dict[_QuoteKey, datetime | None] = {}
        if self.use_openctp:
            for position in self.positions:
                closed_since = self.closed_exchanges.get(position.exchange)
                if position.instrument not in self.live_quotes:
                    needed[position.exchange, position.instrument] = closed_since
                if position.underlying and self._live_underlying(position) is None:
                    needed[position.exchange, position.underlying] = closed_since
        return needed

    def resolve(
        self, openctp: Mapping[_QuoteKey, Quote], snapshot_status: str,
    ) -> tuple[FeedStatus, dict[PositionInstruments, PositionQuotes]]:
        routed = {position: self._resolve_position(position, openctp) for position in self.positions}
        sources = {row.source for row in routed.values() if row.quote is not None}
        feed = self.feed
        if sources.intersection(self.live_sources):
            fallback = _OPENCTP if self.use_openctp else _SNAPSHOT_SOURCE
            selected = " / ".join(source for source in (*self.live_sources, fallback) if source in sources)
            feed = replace(feed, source=selected, mode="live", status="connected")
        elif self.use_openctp:
            feed = replace(feed, source=_OPENCTP, status=snapshot_status)
        return feed, routed

    def _resolve_position(self, position: PositionInstruments, openctp: Mapping[_QuoteKey, Quote]) -> PositionQuotes:
        local = self.local_greeks and bool(position.underlying)
        quote = self.quotes.get(position.instrument)
        underlying = self.quotes.get(position.underlying)
        greeks = None if local else quote
        source, mode = self.feed.source, self.feed.mode
        underlying_source = None
        if self.use_openctp:
            source = _OPENCTP
            quote = openctp.get((position.exchange, position.instrument))
            underlying = openctp.get((position.exchange, position.underlying))
            underlying_source = _OPENCTP if underlying is not None else None
            # 离线快照的采集时间可能晚于收盘，Greeks 按报价所属交易日匹配。
            if quote is not None and greeks is not None and quote.trading_day == greeks.trading_day:
                quote = _with_external_greeks(quote, greeks)
        live = self.live_quotes.get(position.instrument)
        if live is not None:
            source, quote = live
            mode = "live"
            # Greeks 无独立时间戳，用同批新浪报价判断快照是否近期更新。
            if greeks is not None and _fresh_etf_quote(greeks, self.now):
                quote = _with_external_greeks(quote, greeks)
        spot = self._live_underlying(position)
        if spot is not None:
            underlying_source, underlying = spot

        if not local:
            return PositionQuotes(source, quote, underlying, mode, underlying_source)
        # 本地模型和新浪的 Delta 口径可能不同，本地计算失败时保持缺值。
        if quote is not None:
            quote = replace(quote, delta=None, gamma=None, theta=None, vega=None, iv=None)
        close_time = self.close_times[position.exchange]
        inputs = pricing_inputs(
            quote, underlying, mode, self.now,
            same_live_session=mode == "live" and underlying_source in self.live_sources,
            closing_snapshot=(source == underlying_source == _OPENCTP and position.exchange in self.closed_exchanges),
            close_time=close_time,
        )
        return PositionQuotes(source, quote, underlying, mode, underlying_source, inputs, SPOT_MODEL, close_time)


def _has_price(quote: Quote) -> bool:
    return quote.last is not None or (quote.bid is not None and quote.ask is not None and quote.bid <= quote.ask)


def _fresh_etf_quote(quote: Quote, now: datetime) -> bool:
    if quote.action_day != now.strftime("%Y%m%d") or all(
        price is None for price in (quote.last, quote.bid, quote.ask)
    ):
        return False
    try:
        stamp = datetime.combine(now.date(), time.fromisoformat(quote.time), tzinfo=_CHINA)
    except ValueError:
        return False
    return -timedelta(seconds=1) <= now - stamp <= _ETF_MAX_QUOTE_AGE


def _with_external_greeks(quote: Quote, greeks: Quote) -> Quote:
    return replace(quote, delta=greeks.delta, gamma=greeks.gamma, theta=greeks.theta, vega=greeks.vega)
