from decimal import Decimal
from pathlib import Path
from typing import Literal, NotRequired

from typing_extensions import TypedDict

from dashboard.catalog import SILVER_REPLAY, ContractCatalog, picker_product
from dashboard.database import connection
from dashboard.greeks import PricingModel
from dashboard.market import Quote
from dashboard.market_routing import MarketRouter
from dashboard.position_subscriptions import position_instruments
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
    gross_exposure: str | None
    gross_leverage: str | None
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


def _quote_fields(quote: Quote | None) -> dict[str, str | float | None] | None:
    if quote is None:
        return None
    return {
        "action_day": quote.action_day,
        "trading_day": quote.trading_day,
        "time": quote.time,
        "last": quote.last,
        "bid": quote.bid,
        "ask": quote.ask,
        "delta": quote.delta,
        "gamma": quote.gamma,
        "theta": quote.theta,
        "vega": quote.vega,
        "close": quote.close,
        "iv": quote.iv,
    }


class DashboardSnapshot:
    def __init__(
        self, database_path: Path, contract_catalog: ContractCatalog, market_router: MarketRouter, *,
        quote_mode: str,
    ) -> None:
        self._database_path = database_path
        self._contract_catalog = contract_catalog
        self._market_router = market_router
        self._quote_mode = quote_mode

    def build(self) -> DashboardResponse:
        with connection(self._database_path) as database:
            capital_row = database.execute("SELECT capital, annual_rate_percent FROM account WHERE id = 1").fetchone()
            positions = database.execute("""
                SELECT p.id, p.exchange, p.instrument, p.side, p.quantity, p.entry_price,
                       c.product, c.name, c.month, c.expiry, c.underlying, c.multiplier, c.option_type, c.strike,
                       (SELECT u.product FROM contracts AS u
                        WHERE u.exchange = c.exchange AND u.instrument = c.underlying COLLATE NOCASE
                          AND u.option_type = ''
                        ORDER BY (u.instrument = c.underlying) DESC, u.catalog_imported DESC, u.instrument
                        LIMIT 1) AS futures_product
                FROM positions AS p JOIN contracts AS c USING (exchange, instrument)
                ORDER BY p.id
            """).fetchall()
        capital = capital_row["capital"] if capital_row else None
        rate = (capital_row["annual_rate_percent"] if capital_row else None) or "1.5"
        market_snapshot = self._market_router.snapshot(position_instruments(position) for position in positions)
        positions_with_quotes = [
            (position, picker_product(position), quotes)
            for position, quotes in zip(positions, market_snapshot.positions, strict=True)
        ]
        valuation_positions = []
        for position, product, quotes in positions_with_quotes:
            group = None
            if position["option_type"]:
                group = self._contract_catalog.greeks_underlying(
                    position["exchange"], position["underlying"], product, position["futures_product"],
                )
            valuation_positions.append(PositionForValuation(
                side=position["side"],
                quantity=position["quantity"],
                multiplier=position["multiplier"],
                entry_price=Decimal(position["entry_price"]),
                quotes=quotes,
                exchange=position["exchange"],
                option_type=position["option_type"],
                strike=position["strike"],
                expiry=position["expiry"],
                greeks_underlying=group,
            ))
        valuation = value_account(
            Decimal(capital) if capital is not None else None, valuation_positions, quote_mode=self._quote_mode,
            annual_rate=float(Decimal(rate) / 100),
        )
        rows: list[DashboardPosition] = []
        for (position, product, quotes), valued in zip(positions_with_quotes, valuation.positions, strict=True):
            rows.append({
                "id": position["id"],
                "exchange": position["exchange"],
                "instrument": position["instrument"],
                "side": position["side"],
                "quantity": position["quantity"],
                "entry_price": position["entry_price"],
                "product": product,
                "name": position["name"],
                "month": position["month"],
                "expiry": position["expiry"],
                "underlying": position["underlying"],
                "multiplier": position["multiplier"],
                "option_type": position["option_type"],
                "strike": position["strike"],
                "product_name": self._contract_catalog.product_name(position["exchange"], product),
                # 仅未接入的市场没有报价模式，已接入但缺价时来源也可能为空。
                "replay_supported": quotes.mode is not None,
                "quote_source": quotes.source if valued.quote else None,
                "underlying_source": quotes.underlying_source,
                "greeks_quality": valued.greeks_quality,
                "greeks_model": valued.greeks_model,
                "quote_mode": quotes.mode or self._quote_mode,
                "quote": _quote_fields(valued.quote),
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
            "contract": {
                "exchange": SILVER_REPLAY.exchange,
                "product": SILVER_REPLAY.product,
                "instrument": SILVER_REPLAY.instrument,
                "name": SILVER_REPLAY.name,
                "month": SILVER_REPLAY.month,
                "expiry": SILVER_REPLAY.expiry,
                "underlying": SILVER_REPLAY.underlying,
                "multiplier": SILVER_REPLAY.multiplier,
                "option_type": SILVER_REPLAY.option_type,
                "strike": SILVER_REPLAY.strike,
                "listed": SILVER_REPLAY.listed,
                "price_tick": SILVER_REPLAY.price_tick,
            },
            "capital": capital,
            "annual_rate_percent": rate,
            "market": {
                "source": market_snapshot.primary.source,
                "mode": market_snapshot.primary.mode,
                "status": market_snapshot.primary.status,
                "feeds": [
                    {"source": feed.source, "market": feed.market, "mode": feed.mode, "status": feed.status}
                    for feed in market_snapshot.feeds
                ],
            },
            "summary": {
                "market_value": amount(valuation.market_value),
                "pnl": amount(valuation.pnl),
                "return_rate": amount(valuation.return_rate),
                "count": len(rows),
                "valued_count": valuation.valued_count,
                "estimated_equity": amount(valuation.estimated_equity),
                "gross_exposure": amount(valuation.gross_exposure),
                "has_estimates": any(row["greeks_quality"] == "estimated" for row in rows),
                "gross_leverage": amount(valuation.gross_leverage),
                "leverage_covered_count": valuation.leverage_covered_count,
            },
            "underlying_greeks": {
                "groups": greeks_by_underlying, "unidentified_count": valuation.unidentified_count,
            },
            "positions": rows,
        }
