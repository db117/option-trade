from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from dashboard.market import Quote

UnderlyingMetric = Literal["delta", "gamma", "theta", "vega", "strike_delta"]


@dataclass(frozen=True)
class PositionForValuation:
    side: Literal["long", "short"]
    quantity: int
    multiplier: int
    entry_price: Decimal
    is_option: bool
    quote: Quote | None
    underlying_quote: Quote | None
    underlying_mark: float | None = None
    strike: float | None = None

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


def sum_position_greeks(positions: Sequence[PositionForValuation]) -> dict[UnderlyingMetric, GreekExposure]:
    values: dict[UnderlyingMetric, list[Decimal]] = {
        "delta": [], "gamma": [], "theta": [], "vega": [], "strike_delta": [],
    }
    for position in positions:
        quote = position.quote
        if quote is None:
            continue
        if quote.delta is not None:
            delta = Decimal(str(quote.delta)) * position.signed_quantity
            values["delta"].append(delta)
            if position.strike is not None:
                values["strike_delta"].append(Decimal(str(position.strike)) * delta * position.multiplier)
        for field, scale in (
            ("gamma", position.signed_quantity),
            ("theta", position.signed_units),
            ("vega", position.signed_units),
        ):
            greek = getattr(quote, field)
            if greek is not None:
                values[field].append(Decimal(str(greek)) * scale)
    return {
        field: GreekExposure(sum(legs, Decimal(0)) if len(legs) == len(positions) else None, len(legs))
        for field, legs in values.items()
    }


@dataclass(frozen=True)
class PositionValuation:
    mark: Decimal | None
    mark_source: Literal["mid", "last"] | None
    pnl: Decimal | None


@dataclass(frozen=True)
class AccountValuation:
    positions: list[PositionValuation]
    pnl: Decimal | None
    return_rate: Decimal | None
    valued_count: int
    estimated_equity: Decimal | None
    gross_exposure: Decimal | None
    gross_leverage: Decimal | None
    leverage_covered_count: int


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
    position: PositionForValuation, mark: Decimal | None, units: int,
) -> Decimal | None:
    # 计算单笔持仓敞口的绝对值。期权需要同一报价日的 Delta 和标的价格。
    if not position.is_option:
        return abs(mark * units) if mark is not None else None
    quote = position.quote
    underlying = position.underlying_quote
    if quote is None or quote.delta is None:
        return None
    # 优先沿用本地模型计算 Delta 时的标的价。仅有外部 Delta 时，核对报价自然日后使用标的最近价。
    underlying_mark = position.underlying_mark
    if underlying_mark is None:
        if underlying is None or underlying.last is None or quote.action_day != underlying.action_day:
            return None
        underlying_mark = underlying.last
    # 总敞口按持仓取绝对值后汇总，多空仓位不抵消。
    return abs(Decimal(str(quote.delta)) * Decimal(str(underlying_mark)) * units)


def value_account(
    capital: Decimal | None, positions: Iterable[PositionForValuation], *, quote_mode: str,
) -> AccountValuation:
    """返回账户汇总及与输入顺序一致的逐笔估值。"""
    valued_positions = []
    pnl_values = []
    exposures = []
    for position in positions:
        mark, mark_source = _mark(position.quote, quote_mode)
        # 模型和报价使用合约标的单位，手数乘合约乘数后才得到持仓对应的实际单位数。
        units = position.signed_units
        pnl = None
        if mark is not None:
            pnl = units * (mark - position.entry_price)
            pnl_values.append(pnl)
        valued_positions.append(PositionValuation(mark, mark_source, pnl))

        exposure = _gross_position_exposure(position, mark, abs(units))
        if exposure is not None:
            exposures.append(exposure)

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
        pnl=total,
        return_rate=total / capital if capital and total is not None else None,
        valued_count=len(pnl_values),
        estimated_equity=estimated_equity,
        gross_exposure=gross_exposure,
        gross_leverage=gross_leverage,
        leverage_covered_count=len(exposures),
    )
