from dataclasses import asdict
from datetime import date, datetime, time
from decimal import Decimal
from math import ceil
from pathlib import Path
from sqlite3 import Row
from threading import Lock
from typing import Literal, NotRequired
from typing_extensions import TypedDict

from dashboard.catalog import SILVER_REPLAY, ContractCatalog, picker_product
from dashboard.database import connection
from dashboard.greeks import Greeks, PricingModel
from dashboard.market import Quote
from dashboard.market_routing import MarketRouter, PositionInstruments
from dashboard.valuation import PositionForValuation, UnderlyingMetric, value_account


class DashboardPosition(TypedDict):
    id: int
    exchange: str
    instrument: str
    side: Literal["long", "short"]
    quantity: int
    entry_price: str
    product: str
    name: str
    month: str
    expiry: str
    days_to_expiry: int | None
    minutes_to_expiry: int | None
    underlying: str
    multiplier: int
    option_type: str
    strike: float | None
    product_name: str | None
    replay_supported: bool
    quote_source: str | None
    underlying_source: str | None
    greeks_quality: str | None
    greeks_model: PricingModel | None
    quote_mode: str
    quote: dict[str, str | float | None] | None
    underlying_quote: dict[str, str | float | None] | None
    mark: NotRequired[str | None]
    mark_source: NotRequired[Literal["mid", "last"] | None]
    pnl: NotRequired[str | None]


class DashboardMarket(TypedDict):
    source: str
    mode: str
    status: str
    feeds: list[dict[str, str]]


class DashboardSummary(TypedDict):
    market_value: str | None
    pnl: str | None
    return_rate: str | None
    count: int
    valued_count: int
    estimated_equity: str | None
    assignment_notional: str | None
    assignment_count: int
    assignment_covered_count: int
    gross_exposure: str | None
    gross_leverage: str | None
    leverage_count: int
    leverage_covered_count: int
    has_estimates: bool


class DashboardGreekExposure(TypedDict):
    value: str | None
    covered_count: int


class DashboardGreeksGroup(TypedDict):
    exchange: str
    code: str
    name: str
    position_count: int
    has_estimates: bool
    metrics: dict[UnderlyingMetric, DashboardGreekExposure]


class DashboardUnderlyingGreeks(TypedDict):
    groups: list[DashboardGreeksGroup]
    unidentified_count: int


class DashboardResponse(TypedDict):
    contract: dict[str, str | int | float | bool | None]
    capital: str | None
    annual_rate_percent: str
    market: DashboardMarket
    summary: DashboardSummary
    underlying_greeks: DashboardUnderlyingGreeks
    positions: list[DashboardPosition]


def amount(value: Decimal | None) -> str | None:
    # 金额以十进制字符串返回，避免序列化成浮点数时引入舍入误差。
    return format(value.normalize(), "f") if value is not None else None


def _time_to_expiry(expires_at: datetime | None, now: datetime) -> tuple[int | None, int | None]:
    if expires_at is None:
        return None, None
    days = (expires_at.date() - now.date()).days
    if days != 0:
        return max(days, 0), None
    return 0, max(0, ceil((expires_at - now).total_seconds() / 60))


def _quote_fields(
    quote: Quote | None, greeks: Greeks | None = None,
) -> dict[str, str | float | None] | None:
    if quote is None:
        return None
    return {
        "action_day": quote.action_day,
        "trading_day": quote.trading_day,
        "time": quote.time,
        "last": quote.last,
        "bid": quote.bid,
        "ask": quote.ask,
        "delta": greeks.delta if greeks else None,
        "gamma": greeks.gamma if greeks else None,
        "theta": greeks.theta if greeks else None,
        "vega": greeks.vega if greeks else None,
        "close": quote.close,
        "iv": greeks.iv if greeks else None,
    }


def _position_instruments(row: Row) -> PositionInstruments:
    return PositionInstruments(row["exchange"], row["instrument"], row["underlying"], row["product"])


class Dashboard:
    def __init__(
        self, database_path: Path, contract_catalog: ContractCatalog, market_router: MarketRouter,
    ) -> None:
        self._database_path = database_path
        self._contract_catalog = contract_catalog
        self._market_router = market_router
        self._subscription_lock = Lock()

    def synchronize_subscriptions(self) -> None:
        # 持仓写入和目录后台任务均在提交后调用。串行读取和交接，避免旧集合覆盖新集合。
        with self._subscription_lock:
            with connection(self._database_path) as database:
                holdings = database.execute("""
                    SELECT DISTINCT p.exchange, p.instrument, c.underlying, c.product
                    FROM positions AS p JOIN contracts AS c USING (exchange, instrument)
                """).fetchall()
            self._market_router.replace_subscriptions(_position_instruments(holding) for holding in holdings)

    def snapshot(self) -> DashboardResponse:
        with connection(self._database_path) as database:
            # 目录可能在后台刷新，持仓条款和标的品种必须来自同一个读事务。
            database.execute("BEGIN")
            capital_row = database.execute("SELECT capital, annual_rate_percent FROM account WHERE id = 1").fetchone()
            # 以下列直接进入看板响应，只查询公开字段。
            positions = database.execute("""
                SELECT p.id, p.exchange, p.instrument, p.side, p.quantity, p.entry_price,
                       c.product, c.name, c.month, c.expiry, c.underlying, c.multiplier, c.option_type, c.strike
                FROM positions AS p JOIN contracts AS c USING (exchange, instrument)
                ORDER BY p.id
            """).fetchall()
            groups = self._contract_catalog.greeks_underlyings(database, positions)
        capital = capital_row["capital"] if capital_row else None
        rate = (capital_row["annual_rate_percent"] if capital_row else None) or "1.5"
        market_snapshot = self._market_router.snapshot(_position_instruments(position) for position in positions)
        primary = market_snapshot.feeds[0]
        as_of = market_snapshot.as_of
        valuation_positions = []
        for position, quotes, group in zip(positions, market_snapshot.positions, groups, strict=True):
            expires_at = None
            if position["expiry"]:
                expires_at = datetime.combine(
                    date.fromisoformat(position["expiry"]), quotes.close_time or time(15), tzinfo=as_of.tzinfo,
                )
            valuation_positions.append(PositionForValuation(
                side=position["side"],
                quantity=position["quantity"],
                multiplier=position["multiplier"],
                entry_price=Decimal(position["entry_price"]),
                quotes=quotes,
                option_type=position["option_type"],
                strike=position["strike"],
                expires_at=expires_at,
                greeks_underlying=group,
            ))
        valuation = value_account(
            Decimal(capital) if capital is not None else None, valuation_positions, quote_mode=primary.mode,
            annual_rate=float(Decimal(rate) / 100), as_of=as_of,
        )
        rows: list[DashboardPosition] = []
        for position, inputs, valued in zip(positions, valuation_positions, valuation.positions, strict=True):
            quotes = inputs.quotes
            product = picker_product(position)
            days, minutes = _time_to_expiry(inputs.expires_at, as_of)
            rows.append({
                **position,
                "days_to_expiry": days,
                "minutes_to_expiry": minutes,
                "product": product,
                "product_name": self._contract_catalog.product_name(position["exchange"], product),
                # 仅未接入的市场没有报价模式，已接入但缺价时来源也可能为空。
                "replay_supported": quotes.mode is not None,
                "quote_source": quotes.source if quotes.quote else None,
                "underlying_source": quotes.underlying_source,
                "greeks_quality": valued.greeks_quality,
                "greeks_model": valued.greeks_model,
                "quote_mode": quotes.mode or primary.mode,
                "quote": _quote_fields(quotes.quote, valued.greeks),
                "underlying_quote": _quote_fields(quotes.underlying_quote),
                "mark": amount(valued.mark),
                "mark_source": valued.mark_source,
                "pnl": amount(valued.pnl),
            })
        greeks_by_underlying: list[DashboardGreeksGroup] = [
            {
                "exchange": group.exchange,
                "code": group.code,
                "name": group.name,
                "position_count": group.position_count,
                "has_estimates": group.has_estimates,
                "metrics": {
                    field: {"value": amount(exposure.value), "covered_count": exposure.covered_count}
                    for field, exposure in group.metrics.items()
                },
            }
            for group in valuation.underlying_greeks
        ]
        return {
            "contract": asdict(SILVER_REPLAY),
            "capital": capital,
            "annual_rate_percent": rate,
            "market": {
                "source": primary.source,
                "mode": primary.mode,
                "status": primary.status,
                "feeds": [asdict(feed) for feed in market_snapshot.feeds],
            },
            "summary": {
                "market_value": amount(valuation.market_value),
                "pnl": amount(valuation.pnl),
                "return_rate": amount(valuation.return_rate),
                "count": len(rows),
                "valued_count": valuation.valued_count,
                "estimated_equity": amount(valuation.estimated_equity),
                "assignment_notional": amount(valuation.assignment_notional),
                "assignment_count": valuation.assignment_count,
                "assignment_covered_count": valuation.assignment_covered_count,
                "gross_exposure": amount(valuation.gross_exposure),
                "has_estimates": any(row["greeks_quality"] == "estimated" for row in rows),
                "gross_leverage": amount(valuation.gross_leverage),
                "leverage_count": valuation.leverage_count,
                "leverage_covered_count": valuation.leverage_covered_count,
            },
            "underlying_greeks": {
                "groups": greeks_by_underlying, "unidentified_count": valuation.unidentified_count,
            },
            "positions": rows,
        }
