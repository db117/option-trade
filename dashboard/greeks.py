from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from functools import lru_cache
from math import erfc, exp, isfinite, log, pi, sqrt
from typing import Final, Literal

from dashboard.catalog import CHINA
from dashboard.market import Quote, valid_price

PricingModel = Literal["Black-Scholes", "美式二叉树估算"]
SPOT_MODEL: Final = "Black-Scholes"
FUTURES_MODEL: Final = "美式二叉树估算"


@dataclass(frozen=True, slots=True)
class Greeks:
    """合约单位的定价结果。IV 为小数，Theta 按日，Vega 按波动率百分点。"""

    iv: float
    delta: float
    gamma: float
    theta: float
    vega: float


@dataclass(frozen=True, slots=True)
class PricingInputs:
    """已通过日期和报价时效检查的期权与标的价格。"""

    valued_at: datetime
    option_price: float
    underlying_price: float
    quality: Literal["live", "snapshot", "estimated", "replay"] = "snapshot"


@dataclass(frozen=True, slots=True)
class _FuturesTree:
    """根节点价格及用于差分的前两层节点。"""

    price: float
    up: float
    step_years: float
    first_level: tuple[float, float]
    second_level: tuple[float, float, float]



def european_greeks(
    spot: float, strike: float, years: float, rate: float, option_price: float, option_type: str,
) -> Greeks | None:
    """按零分红的欧式 Black-Scholes 模型反解波动率，返回每单位 ETF 或指数的敏感度。"""
    if option_type not in {"1", "2"} or not all(
        isfinite(value) and value > 0 for value in (spot, strike, years, option_price)
    ) or not isfinite(rate):
        return None
    direction = 1 if option_type == "1" else -1
    # 报价须落在模型的无套利价格区间内。恰在边界时，没有可用于 Greeks 的正有限 IV。
    discounted_strike = strike * exp(-rate * years)
    floor = max(0, direction * (spot - discounted_strike))
    ceiling = spot if direction == 1 else discounted_strike
    if not floor < option_price < ceiling:
        return None
    root_time = sqrt(years)
    log_moneyness = log(spot / strike) + rate * years

    def normal(value: float) -> float:
        return erfc(-value / sqrt(2)) / 2

    def terms(volatility: float) -> tuple[float, float, float]:
        width = volatility * root_time
        d1 = log_moneyness / width + width / 2
        d2 = d1 - width
        price = direction * (spot * normal(direction * d1) - discounted_strike * normal(direction * d2))
        return price, d1, d2

    # 欧式期权理论价随波动率上升。先扩展搜索上界，再二分到与市场价相符的 IV。
    low, high = 0.0, 1.0
    while terms(high)[0] < option_price:
        high *= 2
        if high > 16:
            return None
    for _ in range(55):
        mid = (low + high) / 2
        if terms(mid)[0] < option_price:
            low = mid
        else:
            high = mid
    iv = (low + high) / 2
    _, d1, d2 = terms(iv)
    # 模型导数以年和 1.0 波动率为单位，输出换成自然日和 1 个波动率百分点。
    density = exp(-d1 * d1 / 2) / sqrt(2 * pi)
    return Greeks(
        iv=iv,
        delta=direction * normal(direction * d1),
        gamma=density / (spot * iv * root_time),
        theta=(-spot * density * iv / (2 * root_time)
               - direction * rate * discounted_strike * normal(direction * d2)) / 365,
        vega=spot * density * root_time / 100,
    )


def _american_futures_tree(
    futures: float, strike: float, years: float, rate: float, volatility: float, direction: int, steps: int,
) -> _FuturesTree:
    dt = years / steps
    up = exp(volatility * sqrt(dt))
    # 风险中性下期货价格的单步期望等于当前价。代入互为倒数的涨跌因子，
    # 得到上涨概率 1 / (1 + up)，利率用于折现期权继续持有的价值。
    probability = 1 / (1 + up)
    discount = exp(-rate * dt)
    # 同一层从最低节点开始，相邻节点的期货价格相差一个 up² 倍数。
    ratio = up * up
    lowest = futures / up ** steps
    nodes = [max(0.0, direction * (lowest * ratio ** index - strike)) for index in range(steps + 1)]
    first_level = (0.0, 0.0)
    second_level = (0.0, 0.0, 0.0)
    for level in range(steps - 1, -1, -1):
        lowest *= up
        price = lowest
        for index in range(level + 1):
            continuation = discount * ((1 - probability) * nodes[index] + probability * nodes[index + 1])
            # 美式期权可以提前行权，每个节点取行权价值和继续持有价值中的较高者。
            nodes[index] = max(continuation, direction * (price - strike))
            price *= ratio
        # 保留前两层节点，后续用它们计算 Delta、Gamma 和 Theta。
        if level == 2:
            second_level = (nodes[0], nodes[1], nodes[2])
        if level == 1:
            first_level = (nodes[0], nodes[1])
    return _FuturesTree(nodes[0], up, dt, first_level, second_level)


# 同一组报价可能被多个持仓或连续快照复用，缓存避免反复回溯二叉树。
@lru_cache(maxsize=256)
def american_futures_greeks(
    futures: float, strike: float, years: float, rate: float, option_price: float, option_type: str,
) -> Greeks | None:
    """用标的期货价格建立美式 CRR 二叉树，反解 IV 和每单位标的的 Greeks。"""
    if option_type not in {"1", "2"} or not all(
        isfinite(value) and value > 0 for value in (futures, strike, years, option_price)
    ) or not isfinite(rate):
        return None
    direction = 1 if option_type == "1" else -1
    # 低于内在价值的报价无法用于本模型。等于内在价值时，提前行权区间内可能无法唯一反解 IV。
    if option_price <= max(0, direction * (futures - strike)):
        return None
    # 固定树步数，以同一离散精度反解价格和计算敏感度。
    steps = 160

    def tree(volatility: float) -> _FuturesTree:
        return _american_futures_tree(futures, strike, years, rate, volatility, direction, steps)

    # 每次尝试新的波动率，都用包含提前行权的理论价与期权报价比较。
    low, high = 0.0, 1.0
    while tree(high).price < option_price:
        high *= 2
        if high > 8:
            return None
    for _ in range(30):
        mid = (low + high) / 2
        if tree(mid).price < option_price:
            low = mid
        else:
            high = mid
    iv = (low + high) / 2
    fitted = tree(iv)
    up = fitted.up
    first, second = fitted.first_level, fitted.second_level
    # 第二层中间节点的标的价与当前价相同，适合用来估算时间衰减。
    down_price = futures / (up * up)
    up_price = futures * up * up
    delta_down = (second[1] - second[0]) / (futures - down_price)
    delta_up = (second[2] - second[1]) / (up_price - futures)
    # Vega 用波动率上下扰动的中心差分。低波动率时缩小步长，保持两侧波动率为正。
    bump = min(0.001, iv / 2)
    return Greeks(
        iv=iv,
        delta=(first[1] - first[0]) / (futures * (up - 1 / up)),
        gamma=(delta_up - delta_down) / ((up_price - down_price) / 2),
        theta=(second[1] - fitted.price) / (2 * fitted.step_years * 365),
        vega=(tree(iv + bump).price - tree(iv - bump).price) / (2 * bump * 100),
    )


PRICING_MODELS: dict[PricingModel, Callable[[float, float, float, float, float, str], Greeks | None]] = {
    SPOT_MODEL: european_greeks,
    FUTURES_MODEL: american_futures_greeks,
}


def _price(quote: Quote) -> float | None:
    # 盘口两侧均有效且未倒挂时用中间价。盘口不完整时用该条行情的最近成交价。
    bid, ask = quote.bid, quote.ask
    if bid is not None and ask is not None and valid_price(bid) and valid_price(ask) and bid <= ask:
        return bid / 2 + ask / 2
    return valid_price(quote.last) if quote.last is not None else None


def _quote_datetime(quote: Quote) -> datetime:
    # 夜盘的自然日可能早于交易日，报价时刻按自然日拼接。
    return datetime.combine(datetime.strptime(quote.action_day, "%Y%m%d").date(),
                            time.fromisoformat(quote.time), tzinfo=CHINA)


def pricing_inputs(
    quote: Quote | None,
    underlying: Quote | None,
    mode: str,
    now: datetime,
    *,
    same_live_session: bool,
    closing_snapshot: bool,
    allow_midnight: bool = False,
    close_time: time | None = None,
) -> PricingInputs | None:
    """配对期权和标的报价，返回估值时刻及两边价格。条件不足时返回 None。"""
    # 先核对交易日，再按收盘或推送模式检查价格和时刻，避免混用跨日数据。
    if quote is None or underlying is None or not quote.trading_day or quote.trading_day != underlying.trading_day:
        return None
    if closing_snapshot:
        if close_time is None:
            return None
        try:
            day = datetime.strptime(quote.trading_day, "%Y%m%d").date()
        except ValueError:
            return None
        # 快照的采集时刻可能晚于交易收盘，估值使用合约交易时段的收盘时刻。
        at = datetime.combine(day, close_time, tzinfo=CHINA)
        if at <= now and quote.close is not None and underlying.close is not None:
            return PricingInputs(at, quote.close, underlying.close)
        return None
    if not (same_live_session or mode == "replay"):
        return None
    try:
        option_at, spot_at = _quote_datetime(quote), _quote_datetime(underlying)
    except ValueError:
        return None
    # ETF 回放中的零点时刻无法匹配盘中报价。期货夜盘可能确实在零点成交。
    if ((not allow_midnight and time.min in (option_at.time(), spot_at.time()))
            or abs(option_at - spot_at) > timedelta(seconds=30)):
        return None
    option_price, spot = _price(quote), _price(underlying)
    if option_price is None or spot is None:
        return None
    at = max(option_at, spot_at)
    if same_live_session:
        at = min(at, now)
    return PricingInputs(at, option_price, spot, "live" if same_live_session else "replay")


def etf_pricing_inputs(
    option: Quote | None, spot: Quote | None, now: datetime, close_time: time, *,
    option_live: bool, spot_live: bool, closed: bool,
) -> PricingInputs | None:
    """实时侧已通过选源时效检查。快照不设年龄上限，混合配对按实时侧定价。"""
    if option is None or spot is None:
        return None
    if option_live and spot_live:
        return pricing_inputs(option, spot, "live", now, same_live_session=True, closing_snapshot=False)
    mixed = option_live or spot_live
    if not mixed and (not option.trading_day or option.trading_day != spot.trading_day):
        return None
    if closed and not mixed and option.close is not None and spot.close is not None:
        closing = pricing_inputs(option, spot, "latest", now, same_live_session=False,
                                 closing_snapshot=True, close_time=close_time)
        if closing:
            return closing
    option_price, underlying_price = _price(option), _price(spot)
    if option_price is None or underlying_price is None:
        return None
    try:
        if mixed:
            at = _quote_datetime(option if option_live else spot)
        else:
            day = datetime.strptime(option.trading_day, "%Y%m%d").date()
            at = datetime.combine(day, close_time, tzinfo=CHINA)
    except ValueError:
        return None
    return PricingInputs(min(now, at), option_price, underlying_price, "estimated" if mixed else "snapshot")
