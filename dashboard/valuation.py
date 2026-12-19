from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from dashboard.catalog import CHINA, GreeksUnderlying
from dashboard.greeks import PRICING_MODELS, Greeks, PricingModel
from dashboard.market import Quote
from dashboard.market_routing import PositionQuotes

UnderlyingMetric = Literal["delta", "gamma", "theta", "vega", "strike_delta"]


@dataclass(frozen=True)
class PositionForValuation:
    side: Literal["long", "short"]
    quantity: int
    multiplier: int
    entry_price: Decimal
    quotes: PositionQuotes
    option_type: str
    strike: float | None
    expiry: str
    greeks_underlying: GreeksUnderlying | None

    @property
    def signed_quantity(self) -> int:
        return self.quantity if self.side == "long" else -self.quantity

    @property
    def signed_units(self) -> int:
        return self.signed_quantity * self.multiplier


@dataclass(frozen=True)
class GreekExposure:
    value: Decimal | None
    covered_count: int


@dataclass(frozen=True)
class PositionValuation:
    mark: Decimal | None
    mark_source: Literal["mid", "last"] | None
    pnl: Decimal | None
    greeks: Greeks | None
    greeks_model: PricingModel | None
    greeks_quality: str | None


@dataclass(frozen=True)
class UnderlyingGreeks:
    exchange: str
    code: str
    name: str
    position_count: int
    metrics: dict[UnderlyingMetric, GreekExposure]
    has_estimates: bool


@dataclass(frozen=True)
class AccountValuation:
    positions: list[PositionValuation]
    market_value: Decimal | None
    pnl: Decimal | None
    return_rate: Decimal | None
    valued_count: int
    estimated_equity: Decimal | None
    gross_exposure: Decimal | None
    gross_leverage: Decimal | None
    leverage_covered_count: int
    underlying_greeks: list[UnderlyingGreeks]
    unidentified_count: int


def _calculate_greeks(position: PositionForValuation, annual_rate: float) -> Greeks | None:
    pricing = position.quotes.greeks_inputs
    model = position.quotes.pricing_model
    close_time = position.quotes.close_time
    if pricing is None or model is None or close_time is None or not position.strike or not position.expiry:
        return None

    # 期限按实际自然日除以 365，定价终点采用到期日收盘时刻。
    at = pricing.valued_at
    expiration = datetime.combine(date.fromisoformat(position.expiry), close_time, tzinfo=CHINA)
    years = (expiration - at).total_seconds() / (365 * 86400)
    if years <= 0:
        return None
    return PRICING_MODELS[model](
        pricing.underlying_price, position.strike, years, annual_rate,
        pricing.option_price, position.option_type,
    )


def _sum_position_greeks(
    positions: Sequence[tuple[PositionForValuation, PositionValuation]],
) -> dict[UnderlyingMetric, GreekExposure]:
    values: dict[UnderlyingMetric, list[Decimal]] = {
        "delta": [], "gamma": [], "theta": [], "vega": [], "strike_delta": [],
    }
    for position, valued in positions:
        greeks = valued.greeks
        if greeks is None:
            continue
        if greeks.delta is not None:
            delta = Decimal(str(greeks.delta)) * position.signed_quantity
            values["delta"].append(delta)
            if position.strike is not None:
                values["strike_delta"].append(Decimal(str(position.strike)) * delta * position.multiplier)
        for field, scale in (
            ("gamma", position.signed_quantity),
            ("theta", position.signed_units),
            ("vega", position.signed_units),
        ):
            greek = getattr(greeks, field)
            if greek is not None:
                values[field].append(Decimal(str(greek)) * scale)
    return {
        field: GreekExposure(sum(legs, Decimal(0)) if len(legs) == len(positions) else None, len(legs))
        for field, legs in values.items()
    }


def _mark(quote: Quote | None, quote_mode: str) -> tuple[Decimal | None, Literal["mid", "last"] | None]:
    # 优先使用有效买卖中间价。快照模式下盘口不可用时可回退到最近成交价。
    if quote is None:
        return None, None
    if quote.bid is not None and quote.ask is not None and quote.bid <= quote.ask:
        return (Decimal(str(quote.bid)) + Decimal(str(quote.ask))) / 2, "mid"
    if quote_mode == "latest" and quote.last is not None:
        return Decimal(str(quote.last)), "last"
    return None, None


def _gross_position_exposure(
    position: PositionForValuation, mark: Decimal | None, greeks: Greeks | None,
) -> Decimal | None:
    units = abs(position.signed_units)
    if not position.option_type:
        return abs(mark * units) if mark is not None else None
    # 期权敞口沿用计算 Delta 的标的价，多空仓位不抵消。
    pricing = position.quotes.greeks_inputs
    if greeks is None or greeks.delta is None or pricing is None:
        return None
    return abs(Decimal(str(greeks.delta)) * Decimal(str(pricing.underlying_price)) * units)


def value_account(
    capital: Decimal | None, positions: Iterable[PositionForValuation], *, quote_mode: str,
    annual_rate: float,
) -> AccountValuation:
    """返回账户汇总、标的 Greeks 及与输入顺序一致的逐笔估值。"""
    valued_positions = []
    pnl_values = []
    market_value = Decimal(0)
    exposures = []
    groups: dict[tuple[str, str], tuple[str, list[tuple[PositionForValuation, PositionValuation]]]] = {}
    unidentified_count = 0
    for position in positions:
        greeks = _calculate_greeks(position, annual_rate)
        pricing = position.quotes.greeks_inputs
        mark, mark_source = _mark(position.quotes.quote, quote_mode)
        # 模型和报价使用合约标的单位，手数乘合约乘数后才得到持仓对应的实际单位数。
        units = position.signed_units
        pnl = None
        if mark is not None:
            market_value += units * mark
            pnl = units * (mark - position.entry_price)
            pnl_values.append(pnl)
        valued = PositionValuation(
            mark=mark,
            mark_source=mark_source,
            pnl=pnl,
            greeks=greeks,
            greeks_model=position.quotes.pricing_model if greeks else None,
            greeks_quality=pricing.quality if greeks and pricing else None,
        )
        valued_positions.append(valued)

        exposure = _gross_position_exposure(position, mark, greeks)
        if exposure is not None:
            exposures.append(exposure)
        if position.option_type:
            if position.greeks_underlying is None:
                unidentified_count += 1
            else:
                group = position.greeks_underlying
                _, legs = groups.setdefault((group.exchange, group.code), (group.name, []))
                legs.append((position, valued))

    count = len(valued_positions)
    # 账户汇总需要全部持仓的价格，单笔有价的持仓照常估值。
    total = sum(pnl_values, Decimal(0)) if len(pnl_values) == count else None
    estimated_equity = None
    if capital is not None and total is not None:
        estimated_equity = capital + total
    gross_exposure = sum(exposures, Decimal(0)) if len(exposures) == count else None
    gross_leverage = None
    if gross_exposure is not None and estimated_equity is not None and estimated_equity > 0:
        gross_leverage = gross_exposure / estimated_equity

    return AccountValuation(
        positions=valued_positions,
        market_value=market_value if total is not None else None,
        pnl=total,
        return_rate=total / capital if capital and total is not None else None,
        valued_count=len(pnl_values),
        estimated_equity=estimated_equity,
        gross_exposure=gross_exposure,
        gross_leverage=gross_leverage,
        leverage_covered_count=len(exposures),
        underlying_greeks=[
            UnderlyingGreeks(exchange, code, name, len(legs), _sum_position_greeks(legs),
                             any(row.greeks_quality == "estimated" for _, row in legs))
            for (exchange, code), (name, legs) in sorted(groups.items())
        ],
        unidentified_count=unidentified_count,
    )
