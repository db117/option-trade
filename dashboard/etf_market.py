from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING

from dashboard.catalog import CHINA
from dashboard.market import Quote, valid_price

if TYPE_CHECKING:
    from dashboard.market_routing import MarketAdapter, PositionInstruments

Key = tuple[str, str]


@dataclass(frozen=True)
class SelectedQuote:
    source: str | None
    quote: Quote | None
    mode: str

    @property
    def live(self) -> bool:
        return self.mode == "live"


@dataclass(frozen=True)
class EtfSelectionResult:
    quotes: Mapping[Key, SelectedQuote]
    sources: tuple[str, ...]
    mode: str
    status: str


@dataclass(frozen=True)
class EtfSelection:
    _priority: tuple[str, ...]
    _live: Mapping[Key, SelectedQuote]
    requests: Mapping[Key, datetime | None]
    _fallback: str
    _mode: str

    @classmethod
    def choose(cls, positions: Sequence[PositionInstruments], now: datetime,
               closed: Mapping[str, datetime], adapters: Mapping[str, MarketAdapter],
               local_greeks: bool, fallback: str, mode: str = "latest") -> EtfSelection:
        # 按交易所和报价代码去重。行情源按配置顺序填补仍缺失的报价。
        underlyings = {(p.exchange, p.underlying) for p in positions if p.underlying}
        keys = underlyings | {(p.exchange, p.instrument) for p in positions}
        missing = {key: closed.get(key[0]) for key in keys}
        live: dict[Key, SelectedQuote] = {}
        for source, adapter in adapters.items():
            if not any(end is None for end in missing.values()):
                break
            status, quotes = adapter.snapshot()
            if status not in {"connected", "subscription_error"}:
                continue
            for key, end in list(missing.items()):
                quote = quotes.get(key[1])
                if end is not None or quote is None or not _has_price(quote):
                    continue
                if not local_greeks and key in underlyings and quote.last is None:
                    continue
                if quote.received_at is not None:
                    if quote.action_day != quote.received_at.strftime("%Y%m%d"):
                        continue
                    quote = replace(quote, time=quote.received_at.strftime("%H:%M:%S"))
                if fresh_etf_quote(quote, now):
                    live[key] = SelectedQuote(source, quote, "live")
                    del missing[key]
        return cls(tuple(adapters), MappingProxyType(live), MappingProxyType(missing), fallback, mode)

    def resolve(
        self, snapshots: Mapping[Key, Quote], initial: frozenset[Key] = frozenset(),
    ) -> EtfSelectionResult:
        selected = dict(self._live)
        for key in self.requests:
            quote = snapshots.get(key)
            if quote is not None and _has_price(quote):
                selected[key] = SelectedQuote(self._fallback, quote, self._mode)
            else:
                selected[key] = SelectedQuote(None, None, self._mode)

        used = {item.source for item in selected.values() if item.source is not None}
        sources = tuple(source for source in (*self._priority, self._fallback) if source in used)
        if not selected:
            status = "idle"
        elif not used:
            status = "connecting" if not initial.isdisjoint(self.requests) else "no_quotes"
        elif any(item.quote is None for item in selected.values()):
            status = "partial"
        else:
            status = "connected"
        mode = "live" if self._live else self._mode
        return EtfSelectionResult(MappingProxyType(selected), sources, mode, status)


def _has_price(quote: Quote) -> bool:
    if quote.last is not None and valid_price(quote.last) is not None:
        return True
    return (quote.bid is not None and quote.ask is not None and quote.bid <= quote.ask
            and valid_price(quote.bid) is not None and valid_price(quote.ask) is not None)


def fresh_etf_quote(quote: Quote, now: datetime) -> bool:
    if quote.action_day != now.strftime("%Y%m%d") or all(
        price is None for price in (quote.last, quote.bid, quote.ask)
    ):
        return False
    try:
        stamp = datetime.combine(now.date(), time.fromisoformat(quote.time), tzinfo=CHINA)
    except ValueError:
        return False
    return -timedelta(seconds=1) <= now - stamp <= timedelta(seconds=30)


def with_external_greeks(quote: Quote, greeks: Quote) -> Quote:
    return replace(quote, delta=greeks.delta, gamma=greeks.gamma, theta=greeks.theta, vega=greeks.vega)
