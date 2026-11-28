import logging
import math
import sys
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread


REPLAY_FRONT = "tcp://182.254.243.31:40011"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Quote:
    action_day: str
    trading_day: str
    time: str
    last: float | None
    bid: float | None
    ask: float | None


def valid_price(value):
    return value if math.isfinite(value) and 0 < value < sys.float_info.max else None


class SimNowReplay:
    def __init__(self):
        self._lock = Lock()
        self._stop = Event()
        self._desired = set()
        self._rejected = set()
        self._quotes = {}
        self._status = "connecting"
        self._session = 0
        self._worker = Thread(target=self._run, name="simnow-replay", daemon=True)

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
            import ctp

            with TemporaryDirectory(prefix="dashboard-ctp-") as directory:
                api = ctp.CThostFtdcMdApi.CreateFtdcMdApi(directory + "/")
                replay = self

                class Spi(ctp.CThostFtdcMdSpi):
                    def OnFrontConnected(self):
                        login = ctp.CThostFtdcReqUserLoginField()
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
                        logger.warning("SimNow rejected %s: %s %s", code, info.ErrorID, info.ErrorMsg)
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
                    api.RegisterFront(REPLAY_FRONT)
                    api.Init()
                    self._sync_subscriptions(api)
                finally:
                    api.Release()
        except Exception:
            logger.exception("SimNow replay stopped")
            self._connection("error")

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
                session = current_session
                subscribed.clear()
            added, removed = desired - subscribed, subscribed - desired
            if added and api.SubscribeMarketData(sorted(added)) == 0:
                subscribed.update(added)
            if removed and api.UnSubscribeMarketData(sorted(removed)) == 0:
                subscribed.difference_update(removed)
