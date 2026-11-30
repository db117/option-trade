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
_FUTURES = "futures"
_ETF = "etf"
_CHINA = ZoneInfo("Asia/Shanghai")
_ETF_SESSIONS = ((time(9, 15), time(9, 25)), (time(9, 30), time(11, 30)), (time(13), time(15)))
_ETF_MAX_QUOTE_AGE = timedelta(seconds=30)
# 尚未同步到时段的商品期权，保守地按常规日盘和最长夜盘判断是否休市。
_DEFAULT_FUTURES_SESSIONS = ((time(9), time(15)), (time(21), time(2, 30)))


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
    def get(self, instruments: Set[tuple[str, str]]) -> tuple[str, Mapping[tuple[str, str], Quote]]: ...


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


@dataclass(frozen=True)
class _Feed:
    adapter: MarketAdapter
    source: str
    market: str
    supports_numeric_underlyings: bool


def _market_for(exchange: str) -> str:
    # 按交易所把沪深证券行情和期货、股指行情送往各自的适配器。
    return _ETF if exchange in SECURITIES_EXCHANGES else _FUTURES


def _underlying_quote_key(position: PositionInstruments) -> tuple[str, str]:
    if position.exchange not in SECURITIES_EXCHANGES and position.underlying.isdecimal():
        return INDEX_QUOTE_MARKET, position.underlying
    return position.exchange, position.underlying


def _fresh_etf_quote(quote: Quote, now: datetime) -> bool:
    # 用报价自身的日期和时刻检查新鲜度，避免重连时把缓存报价当作推送新价。
    if quote.action_day != now.strftime("%Y%m%d") or all(
        price is None for price in (quote.last, quote.bid, quote.ask)
    ):
        return False
    try:
        stamp = datetime.combine(now.date(), time.fromisoformat(quote.time), tzinfo=_CHINA)
    except ValueError:
        return False
    return -timedelta(seconds=1) <= now - stamp <= _ETF_MAX_QUOTE_AGE


def _in_futures_session(now: datetime, sessions: Sequence[tuple[time, time]]) -> bool:
    # 跨午夜的后半段属于前一晚开盘的夜盘，例如周六凌晨仍可能有周五夜盘。
    clock = now.time()
    for start, end in sessions:
        if start < end:
            if now.weekday() < 5 and start <= clock < end:
                return True
        elif ((now.weekday() < 5 and clock >= start)
              or ((now.weekday() - 1) % 7 < 5 and clock < end)):
            return True
    return False


def _has_price(quote: Quote) -> bool:
    return quote.last is not None or (quote.bid is not None and quote.ask is not None and quote.bid <= quote.ask)


class MarketRouter:
    def __init__(
        self, futures: MarketAdapter, *, etf: MarketAdapter | None = None, mode: str,
        etf_live: Mapping[str, MarketAdapter] | None = None,
        etf_sessions: Callable[[], Mapping[str, Sequence[tuple[time, time]]]] | None = None,
        openctp_snapshots: SnapshotAdapter | None = None,
        local_greeks: bool = False,
        futures_sessions: Callable[[str, str], Sequence[tuple[time, time]]] | None = None,
    ) -> None:
        # 登记各路行情适配器、来源名称和数字代码标的的订阅能力。
        self._mode = mode
        self._local_greeks = local_greeks
        self._futures_sessions = futures_sessions
        self._etf_live = dict(etf_live or {})
        self._etf_sessions = etf_sessions
        self._openctp = openctp_snapshots if mode == "latest" else None
        latest = mode == "latest"
        self._feeds = {
            _FUTURES: _Feed(futures, _SNAPSHOT_SOURCE if latest else FUTURES_SOURCE, "期货／股指", latest),
        }
        if etf is not None:
            self._feeds[_ETF] = _Feed(etf, _SNAPSHOT_SOURCE if latest else ETF_SOURCE, "ETF 期权", True)

    def replace_subscriptions(self, positions: Iterable[PositionInstruments]) -> None:
        """按当前持仓重建各路订阅，合约与标的在同一路行情中去重。"""
        instruments: dict[str, set[str]] = {key: set() for key in self._feeds}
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
            codes = instruments[key]
            if key == _ETF and self._local_greeks and self._openctp is not None:
                # ETF 的价格走柜台和 OpenCTP，Greeks 由本地计算。
                codes = set()
            feed.adapter.subscribe(codes)
        for adapter in self._etf_live.values():
            adapter.subscribe(instruments[_ETF])

    @contextmanager
    def running(self) -> Iterator[None]:
        # 启动已配置的行情适配器，并在退出时按启动的逆序关闭。
        with ExitStack() as shutdown:
            for feed in self._feeds.values():
                feed.adapter.start()
                shutdown.callback(feed.adapter.close)
            for adapter in self._etf_live.values():
                adapter.start()
                shutdown.callback(adapter.close)
            if self._openctp is not None:
                self._openctp.start()
                shutdown.callback(self._openctp.close)
            yield

    def snapshot(self, positions: Iterable[PositionInstruments]) -> MarketSnapshot:
        """每路行情只读取一次，按输入顺序返回合约及标的报价。"""
        snapshots = {}
        statuses = {}
        for key, feed in self._feeds.items():
            status, quotes = feed.adapter.snapshot()
            snapshots[key] = quotes
            statuses[key] = FeedStatus(feed.source, feed.market, self._mode, status)

        now = datetime.now(_CHINA)
        positions = list(positions)
        exchange_by_instrument = {
            code: position.exchange for position in positions if position.exchange in SECURITIES_EXCHANGES
            for code in (position.instrument, position.underlying) if code
        }
        sessions = self._etf_sessions() if self._etf_sessions else {}
        # 交易时段来自本地目录。开盘集合竞价的时段单独保留。
        open_exchanges = {
            exchange for exchange in SECURITIES_EXCHANGES
            if now.weekday() < 5 and any(
                start <= now.time() < end
                for start, end in ((_ETF_SESSIONS[0], *sessions[exchange]) if sessions.get(exchange) else _ETF_SESSIONS)
            )
        }
        live_etf = self._live_etf_quotes(now, exchange_by_instrument, open_exchanges)
        openctp: Mapping[tuple[str, str], Quote] = {}
        snapshot_status = "idle"
        models: dict[PositionInstruments, PricingModel] = {}
        if self._local_greeks:
            for position in positions:
                # 合约目录只为期权保存标的代码。证券期权和数字代码的股指以现货为标的。
                # 中金所的股指期权系列代码不能当成期货标的参与定价。
                if position.exchange == "CFFEX" and not position.underlying.isdecimal():
                    continue
                if position.underlying:
                    models[position] = (SPOT_MODEL if position.exchange in SECURITIES_EXCHANGES
                                        or position.underlying.isdecimal() else FUTURES_MODEL)
        close_times = {}
        closing_positions = set()
        hours_by_product = {}
        for position, family in models.items():
            if position.exchange in SECURITIES_EXCHANGES:
                hours = sessions.get(position.exchange) or _ETF_SESSIONS
            else:
                product_key = position.exchange, position.product
                if product_key not in hours_by_product:
                    hours = self._futures_sessions(*product_key) if self._futures_sessions else ()
                    default = _DEFAULT_FUTURES_SESSIONS if family == FUTURES_MODEL else _ETF_SESSIONS
                    hours_by_product[product_key] = hours or default
                hours = hours_by_product[product_key]
                # 盘中没有可用的期货或股指实时推送时，收盘数据不参与 Greeks。
                if self._openctp is not None and not _in_futures_session(now, hours):
                    closing_positions.add(position)
            # 日盘的最终收盘时刻用于 ACT/365F，跨午夜的夜盘结束时刻不参与选择。
            close_times[position] = max((end for start, end in hours if time(8) <= start < end <= time(18)),
                                        default=time(15))
        if self._openctp is not None:
            # 只查询实时缺价的 ETF 或需要收盘计算的期货期权，标的代码随持仓去重。
            needed = {
                (position.exchange, position.instrument) for position in positions
                if position.exchange in SECURITIES_EXCHANGES and (
                        position.instrument not in live_etf or not _has_price(live_etf[position.instrument][1])
                )
            }
            needed.update(
                (position.exchange, position.underlying) for position in positions
                if position.exchange in SECURITIES_EXCHANGES and position.underlying and (
                    position.underlying not in live_etf or (
                        live_etf[position.underlying][1].last is None
                        and position not in models
                    )
                )
            )
            needed.update((position.exchange, position.instrument) for position in closing_positions)
            needed.update(_underlying_quote_key(position) for position in closing_positions)
            if needed:
                snapshot_status, openctp = self._openctp.get(needed)
        routed_quotes = []
        etf_sources = set()
        futures_sources = set()
        for position in positions:
            key = _market_for(position.exchange)
            feed_status = statuses.get(key)
            if feed_status is None:
                routed_quotes.append(PositionQuotes(None, None, None))
                continue
            quotes = snapshots[key]
            quote = quotes.get(position.instrument)
            underlying = quotes.get(position.underlying)
            source, mode = feed_status.source, self._mode
            underlying_source = None
            inputs = None
            model = models.get(position)
            close_time = close_times.get(position)
            if key == _ETF:
                local = model is not None
                greeks = None if local else quote
                if self._openctp is not None:
                    source = _OPENCTP
                    quote = openctp.get((position.exchange, position.instrument))
                    underlying = openctp.get((position.exchange, position.underlying))
                    underlying_source = _OPENCTP if underlying else None
                    # 离线快照的采集时间可能晚于收盘，Greeks 按报价所属交易日匹配。
                    if quote is not None and greeks is not None and quote.trading_day == greeks.trading_day:
                        quote = replace(quote, delta=greeks.delta, gamma=greeks.gamma,
                                        theta=greeks.theta, vega=greeks.vega)
                if position.instrument in live_etf and _has_price(live_etf[position.instrument][1]):
                    source, live_quote = live_etf[position.instrument]
                    mode = "live"
                    # Greeks 无独立时间戳，用同批新浪报价判断快照是否近期更新。
                    if greeks is not None and _fresh_etf_quote(greeks, now):
                        live_quote = replace(live_quote, delta=greeks.delta, gamma=greeks.gamma,
                                             theta=greeks.theta, vega=greeks.vega)
                    quote = live_quote
                if position.underlying in live_etf and (local or live_etf[position.underlying][1].last is not None):
                    underlying_source, underlying = live_etf[position.underlying]
                if quote is not None:
                    etf_sources.add(source)
                if local:
                    # 本地模型和新浪的 Delta 口径可能不同，本地计算失败时保持缺值。
                    if quote is not None:
                        quote = replace(quote, delta=None, gamma=None, theta=None, vega=None, iv=None)
                    inputs = pricing_inputs(
                        quote, underlying, mode, now,
                        same_live_session=mode == "live" and underlying_source in self._etf_live,
                        closing_snapshot=(source == underlying_source == _OPENCTP
                                          and position.exchange not in open_exchanges),
                        close_time=close_time,
                    )
            elif model is not None:
                if position in closing_positions:
                    option_close = openctp.get((position.exchange, position.instrument))
                    underlying_close = openctp.get(_underlying_quote_key(position))
                    inputs = pricing_inputs(
                        option_close, underlying_close, mode, now, same_live_session=False, closing_snapshot=True,
                        close_time=close_time,
                    )
                    # 期权与期货的收盘数据同时可用时再切换来源，避免拼出混合快照。
                    if inputs is not None:
                        source = underlying_source = _OPENCTP
                        quote, underlying = option_close, underlying_close
                elif mode == "replay":
                    # 回放按两条 Tick 的实际时刻配对，夜盘允许真正的零点报价。
                    inputs = pricing_inputs(
                        quote, underlying, mode, now, same_live_session=False, closing_snapshot=False,
                        allow_midnight=model == FUTURES_MODEL,
                    )
            if key == _FUTURES and quote is not None:
                futures_sources.add(source)
            routed_quotes.append(PositionQuotes(source, quote, underlying, mode, underlying_source, inputs, model, close_time))

        if etf_sources.intersection(self._etf_live):
            sources = [source for source in
                       (*self._etf_live, _OPENCTP if self._openctp is not None else _SNAPSHOT_SOURCE) if
                       source in etf_sources]
            statuses[_ETF] = replace(statuses[_ETF], source=" / ".join(sources), mode="live", status="connected")
        elif self._openctp is not None and _ETF in statuses:
            statuses[_ETF] = replace(statuses[_ETF], source=_OPENCTP, status=snapshot_status)
        if _OPENCTP in futures_sources:
            source = " / ".join(name for name in (_SNAPSHOT_SOURCE, _OPENCTP) if name in futures_sources)
            statuses[_FUTURES] = replace(statuses[_FUTURES], source=source, status="connected")
        return MarketSnapshot(statuses[_FUTURES], tuple(statuses.values()), routed_quotes)

    def _live_etf_quotes(
        self, now: datetime, exchanges: Mapping[str, str], open_exchanges: Set[str],
    ) -> dict[str, tuple[str, Quote]]:
        if not self._etf_live:
            return {}
        if not open_exchanges:
            return {}
        selected = {}
        # 逐个合约选择第一路合格报价，主线缺价时只让该合约切到备用线。
        for source, adapter in self._etf_live.items():
            status, quotes = adapter.snapshot()
            if status not in {"connected", "subscription_error"}:
                continue
            for code, quote in quotes.items():
                if (code not in selected and exchanges.get(code) in open_exchanges
                        and _has_price(quote) and _fresh_etf_quote(quote, now)):
                    selected[code] = (source, quote)
        return selected
