import logging
import math
import sys
from dataclasses import dataclass
from importlib import import_module
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Quote:
    action_day: str
    trading_day: str
    time: str
    last: float | None
    bid: float | None
    ask: float | None
    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None


def valid_price(value):
    return value if math.isfinite(value) and 0 < value < sys.float_info.max else None


class CtpReplay:
    def __init__(self, source, front, sdk_module, *, encode_symbols=False):
        self._source = source
        self._front = front
        self._sdk_module = sdk_module
        self._encode_symbols = encode_symbols
        self._lock = Lock()
        self._stop = Event()
        self._desired = set()
        self._rejected = set()
        self._quotes = {}
        self._status = "connecting"
        self._session = 0
        self._worker = Thread(target=self._run, name=f"{source}-replay", daemon=True)

    def start(self):
        self._worker.start()

    def close(self):
        self._stop.set()
        self._worker.join()

    def subscribe(self, instruments):
        with self._lock:
            self._desired = set(instruments)
            self._rejected.intersection_update(instruments)
            self._quotes = {code: quote for code, quote in self._quotes.items() if code in instruments}

    def snapshot(self):
        with self._lock:
            status = "subscription_error" if self._status == "connected" and self._rejected else self._status
            return status, self._quotes.copy()

    def _connection(self, status):
        with self._lock:
            self._status = status
            self._session += 1
            self._rejected.clear()

    def _run(self):
        try:
            sdk = import_module(self._sdk_module)

            with TemporaryDirectory(prefix="dashboard-ctp-") as directory:
                api = sdk.CThostFtdcMdApi.CreateFtdcMdApi(directory + "/")
                replay = self

                class Spi(sdk.CThostFtdcMdSpi):
                    def OnFrontConnected(self):
                        login = sdk.CThostFtdcReqUserLoginField()
                        login.BrokerID = "9999"
                        replay._connection("connecting")
                        if api.ReqUserLogin(login, 1):
                            replay._connection("error")

                    def OnRspUserLogin(self, login, info, request_id, is_last):
                        if info is not None and info.ErrorID:
                            replay._connection("error")
                        elif is_last:
                            replay._connection("connected" if login is not None else "error")

                    def OnFrontDisconnected(self, reason):
                        replay._connection("disconnected")

                    def OnRspSubMarketData(self, instrument, info, request_id, is_last):
                        if instrument is None or info is None or not info.ErrorID:
                            return
                        code = instrument.InstrumentID
                        logger.warning("%s rejected %s: %s %s", replay._source, code, info.ErrorID, info.ErrorMsg)
                        with replay._lock:
                            if code in replay._desired:
                                replay._rejected.add(code)

                    def OnRtnDepthMarketData(self, tick):
                        if tick is None:
                            return
                        code = tick.InstrumentID
                        quote = Quote(
                            tick.ActionDay, tick.TradingDay, tick.UpdateTime,
                            valid_price(tick.LastPrice),
                            valid_price(tick.BidPrice1) if tick.BidVolume1 > 0 else None,
                            valid_price(tick.AskPrice1) if tick.AskVolume1 > 0 else None,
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

    def _change_subscription(self, operation, instruments):
        # OpenCTP TTS 的封装接收字节串和数量，期货 CTP 封装直接接收字符串列表。
        codes = sorted(instruments)
        if self._encode_symbols:
            return operation([code.encode("utf-8") for code in codes], len(codes))
        return operation(codes)

    def _sync_subscriptions(self, api):
        session = None
        subscribed = set()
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
