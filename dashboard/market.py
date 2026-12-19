import logging
import math
import sys
from collections.abc import Callable, Set
from dataclasses import dataclass
from datetime import datetime
from importlib import import_module
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from typing import Any
from zoneinfo import ZoneInfo


logger = logging.getLogger(__name__)
_CHINA = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class Quote:
    action_day: str
    trading_day: str
    time: str
    last: float | None
    bid: float | None
    ask: float | None
    close: float | None = None
    received_at: datetime | None = None

    @property
    def mid_or_last(self) -> float | None:
        # ETF 选源和本地定价共用同一口径，优先取有效中间价，再取最近成交价。
        bid, ask = self.bid, self.ask
        if bid is not None and ask is not None and valid_price(bid) and valid_price(ask) and bid <= ask:
            return bid / 2 + ask / 2
        return valid_price(self.last) if self.last is not None else None


def valid_price(value: float) -> float | None:
    # 将非正数、非有限值和 SDK 的最大浮点数占位视为缺价。
    return value if math.isfinite(value) and 0 < value < sys.float_info.max else None


class CtpReplay:
    def __init__(
        self, source: str, front: str, sdk_module: str, *, encode_symbols: bool = False, broker_id: str = "9999",
    ) -> None:
        # 保存行情前置与 SDK 配置，准备订阅状态和采集线程。
        self._source = source
        self._front = front
        self._sdk_module = sdk_module
        self._encode_symbols = encode_symbols
        self._broker_id = broker_id
        self._lock = Lock()
        self._stop = Event()
        self._desired: set[str] = set()
        self._rejected: set[str] = set()
        self._quotes: dict[str, Quote] = {}
        self._status = "connecting"
        self._session = 0
        self._worker = Thread(target=self._run, name=f"{source}-replay", daemon=True)

    def start(self) -> None:
        # 启动后台线程，由它加载 SDK 并连接行情前置。
        self._worker.start()

    def close(self) -> None:
        # 通知后台线程退出并等待它释放 CTP 行情连接。
        self._stop.set()
        self._worker.join()

    def subscribe(self, instruments: Set[str]) -> None:
        # 更新目标订阅集合并移除已取消订阅的报价。后台线程负责向行情前置提交变化。
        with self._lock:
            self._desired = set(instruments)
            self._rejected.intersection_update(instruments)
            self._quotes = {code: quote for code, quote in self._quotes.items() if code in instruments}

    def snapshot(self) -> tuple[str, dict[str, Quote]]:
        # 在锁内复制报价。已连接但部分合约被拒绝订阅时，返回订阅异常状态。
        with self._lock:
            status = "subscription_error" if self._status == "connected" and self._rejected else self._status
            return status, self._quotes.copy()

    def _connection(self, status: str) -> None:
        # 切换连接状态并更新会话编号，让订阅同步循环识别出重连。
        with self._lock:
            self._status = status
            self._session += 1
            self._rejected.clear()

    def _run(self) -> None:
        # 初始化 CTP 行情接口、注册回调并维护订阅，后台线程退出时释放接口。
        try:
            sdk = import_module(self._sdk_module)

            with TemporaryDirectory(prefix="dashboard-ctp-") as directory:
                api = sdk.CThostFtdcMdApi.CreateFtdcMdApi(directory + "/")
                replay = self

                # SWIG 根据运行时导入的模块提供回调基类，类型检查器无法静态解析它。
                class Spi(sdk.CThostFtdcMdSpi):  # type: ignore[name-defined, misc]
                    def OnFrontConnected(self) -> None:
                        # 行情前置连通后，提交只读行情登录请求。
                        login = sdk.CThostFtdcReqUserLoginField()
                        login.BrokerID = replay._broker_id
                        replay._connection("connecting")
                        if api.ReqUserLogin(login, 1):
                            replay._connection("error")

                    def OnRspUserLogin(self, login: Any, info: Any, request_id: int, is_last: bool) -> None:
                        # 处理登录回报。收到最后一条且登录有效时，允许后台线程发送订阅。
                        if info is not None and info.ErrorID:
                            replay._connection("error")
                        elif is_last:
                            replay._connection("connected" if login is not None else "error")

                    def OnFrontDisconnected(self, reason: int) -> None:
                        # 把连接标记为已断开，继续保留最后收到的有效报价。
                        replay._connection("disconnected")

                    def OnRspSubMarketData(self, instrument: Any, info: Any, request_id: int, is_last: bool) -> None:
                        # 记录仍在目标订阅集合内、且被前置拒绝的合约代码。
                        if instrument is None or info is None or not info.ErrorID:
                            return
                        code = instrument.InstrumentID
                        logger.warning("%s rejected %s: %s %s", replay._source, code, info.ErrorID, info.ErrorMsg)
                        with replay._lock:
                            if code in replay._desired:
                                replay._rejected.add(code)

                    def OnRtnDepthMarketData(self, tick: Any) -> None:
                        # 把 SDK 报价转为统一字段，只缓存仍需订阅的合约，并清除它之前的订阅拒绝记录。
                        if tick is None:
                            return
                        code = tick.InstrumentID
                        quote = Quote(
                            tick.ActionDay, tick.TradingDay, tick.UpdateTime,
                            valid_price(tick.LastPrice),
                            valid_price(tick.BidPrice1) if tick.BidVolume1 > 0 else None,
                            valid_price(tick.AskPrice1) if tick.AskVolume1 > 0 else None,
                            received_at=datetime.now(_CHINA),
                        )
                        with replay._lock:
                            if code in replay._desired:
                                replay._rejected.discard(code)
                                replay._quotes[code] = quote

                spi = Spi()
                try:
                    api.RegisterSpi(spi)
                    api.RegisterFront(self._front)
                    api.Init()
                    self._sync_subscriptions(api)
                finally:
                    api.Release()
        except Exception:
            logger.exception("%s replay stopped", self._source)
            self._connection("error")

    def _change_subscription(self, operation: Callable[..., int], instruments: Set[str]) -> int:
        # OpenCTP TTS 的封装接收字节串和数量，期货 CTP 封装直接接收字符串列表。
        codes = sorted(instruments)
        if self._encode_symbols:
            return operation([code.encode("utf-8") for code in codes], len(codes))
        return operation(codes)

    def _sync_subscriptions(self, api: Any) -> None:
        # 比较目标集合与当前会话已订阅的代码，分别提交新增和取消订阅。
        session = None
        subscribed: set[str] = set()
        while not self._stop.wait(0.2):
            with self._lock:
                if self._status != "connected":
                    continue
                current_session = self._session
                desired = self._desired.copy()
            if current_session != session:
                # 前置重连后要重新提交当前持仓的订阅集合。
                session = current_session
                subscribed.clear()
            added, removed = desired - subscribed, subscribed - desired
            if added and self._change_subscription(api.SubscribeMarketData, added) == 0:
                subscribed.update(added)
            if removed and self._change_subscription(api.UnSubscribeMarketData, removed) == 0:
                subscribed.difference_update(removed)
