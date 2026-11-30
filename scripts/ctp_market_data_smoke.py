"""订阅单个合约并接收首条报价，验证 CTP 行情连接。"""

import argparse
from getpass import getpass
import json
import math
import os
import sys
from tempfile import TemporaryDirectory
from threading import Event
from typing import Any


class MarketDataSmokeTest:
    def __init__(self, api: Any, login: Any, instrument: str, source: str) -> None:
        # 保存连接参数，并准备由 SDK 回调通知主线程的完成事件。
        super().__init__()
        self.api = api
        self.login = login
        self.instrument = instrument
        self.source = source
        self.stage = "连接行情前置"
        self.done = Event()
        self.error: str | None = None
        self.quote: dict[str, str | float | int | None] | None = None

    def fail(self, message: str) -> None:
        # 首次失败时记录所在阶段和错误原因，并通知主线程结束等待。
        if not self.done.is_set():
            self.error = f"{self.stage}：{message}"
            self.done.set()

    def response_failed(self, info: Any) -> bool:
        # 处理 SDK 回报中的错误，同时检查本次冒烟测试是否已经结束。
        if info is not None and info.ErrorID:
            self.fail(f"CTP {info.ErrorID} {info.ErrorMsg}")
            return True
        return self.done.is_set()

    def OnFrontConnected(self) -> None:
        # 在行情前置连通后发送登录请求。
        if self.done.is_set():
            return
        print("已连接行情前置", flush=True)
        self.stage = "行情登录"
        result = self.api.ReqUserLogin(self.login, 1)
        if result:
            self.fail(f"请求返回 {result}")

    def OnFrontDisconnected(self, reason: int) -> None:
        # 若测试仍在进行，将断开原因记录为本次失败信息。
        self.fail(f"连接断开（0x{reason:04x}）")

    def OnRspUserLogin(self, login: Any, info: Any, request_id: int, is_last: bool) -> None:
        # 登录成功后按所用 SDK 的参数格式提交单合约订阅。
        if self.response_failed(info) or not is_last:
            return
        if login is None:
            self.fail("柜台返回空登录结果")
            return
        print(f"行情登录成功，交易日 {login.TradingDay}", flush=True)
        self.stage = "订阅合约"
        if self.source == "ctp":
            result = self.api.SubscribeMarketData([self.instrument])
        else:
            result = self.api.SubscribeMarketData([self.instrument.encode("utf-8")], 1)
        if result:
            self.fail(f"请求返回 {result}")

    def OnRspSubMarketData(self, instrument: Any, info: Any, request_id: int, is_last: bool) -> None:
        # 确认目标合约订阅成功，并切换到等待首条报价的阶段。
        if self.response_failed(info) or instrument is None:
            return
        if instrument.InstrumentID == self.instrument:
            self.stage = "等待首条行情（请核对合约和交易时段）"
            print(f"订阅已确认 {self.instrument}", flush=True)

    def OnRspError(self, info: Any, request_id: int, is_last: bool) -> None:
        # 将 SDK 的通用错误回报交给统一的状态处理。
        self.response_failed(info)

    def OnRtnDepthMarketData(self, tick: Any) -> None:
        # 提取目标合约的第一条报价，把无效价格占位换成空值，然后结束等待。
        if self.done.is_set() or tick is None or tick.InstrumentID != self.instrument:
            return
        quote = {
            field: getattr(tick, field)
            for field in (
                "InstrumentID", "TradingDay", "ActionDay", "UpdateTime",
                "UpdateMillisec", "LastPrice", "BidPrice1", "BidVolume1",
                "AskPrice1", "AskVolume1",
            )
        }
        for field in ("LastPrice", "BidPrice1", "AskPrice1"):
            if not math.isfinite(quote[field]) or abs(quote[field]) == sys.float_info.max:
                quote[field] = None
        self.quote = quote
        self.done.set()


def main() -> int:
    # 读取命令行参数，启动指定 SDK 并等待一条报价。由返回值报告结果，退出时释放 SDK。
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=("ctp", "tts", "sopt"), default="ctp", help="行情 SDK")
    parser.add_argument("--front", required=True, help="行情前置，格式 tcp://HOST:PORT")
    parser.add_argument("--broker", required=True, help="行情前置对应的 BrokerID")
    parser.add_argument("--instrument", required=True, help="有效的 CTP 合约代码")
    parser.add_argument("--user", default="", help="行情用户名，如前置支持匿名可省略")
    parser.add_argument("--timeout", type=float, default=15, help="总等待时间，单位秒")
    args = parser.parse_args()
    if not args.front.startswith("tcp://"):
        parser.error("--front 必须以 tcp:// 开头")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout 必须为有限正数")

    if args.source == "ctp":
        import ctp as mdapi
    elif args.source == "tts":
        from openctp_tts import thostmduserapi as mdapi
    else:
        from openctp_ctpopt import soptthostmduserapi as mdapi

    class MarketDataSpi(MarketDataSmokeTest, mdapi.CThostFtdcMdSpi):
        pass

    login = mdapi.CThostFtdcReqUserLoginField()
    login.BrokerID = args.broker
    login.UserID = args.user
    if args.user:
        login.Password = os.environ.get("CTP_MD_PASSWORD") or getpass("行情密码：")

    with TemporaryDirectory(prefix="ctp-md-") as directory:
        api = mdapi.CThostFtdcMdApi.CreateFtdcMdApi(directory + "/")
        test = MarketDataSpi(api, login, args.instrument, args.source)
        try:
            api.RegisterSpi(test)
            api.RegisterFront(args.front)
            api.Init()
            if not test.done.wait(args.timeout):
                print(f"超时：{test.stage}（{args.timeout:g} 秒）", file=sys.stderr)
                return 1
            if test.error:
                print(test.error, file=sys.stderr)
                return 1
            print(json.dumps(test.quote, ensure_ascii=False, allow_nan=False))
            return 0
        finally:
            api.Release()


if __name__ == "__main__":
    raise SystemExit(main())
