import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from dashboard.app import create_app
from dashboard.catalog import CatalogUnavailable, ContractCatalog
from dashboard.market import Quote
from dashboard.market_routing import FOUNDER_SOURCE, NANHUA_SOURCE, MarketRouter, PositionInstruments


class Replay:
    def __init__(self, quotes=None):
        # 准备测试用报价字典以及空的初始订阅集合。
        self.instruments = set()
        self.quotes = quotes if quotes is not None else {
            "ag2701C9700": Quote("20261126", "20261127", "18:03:28", 99, 104, 106),
            "ag2701": Quote("20261126", "20261127", "18:03:28", 11000, 10999, 11001),
        }

    def start(self):
        # 满足行情适配器的启动约定，测试报价由内存提供。
        pass

    def close(self):
        # 满足行情适配器的关闭约定，无后台资源需要释放。
        pass

    def subscribe(self, instruments):
        # 记录当前订阅集合，使测试报价随持仓变化。
        self.instruments = instruments

    def snapshot(self):
        # 返回已连接状态和已订阅代码的测试报价。
        return "connected", {code: self.quotes[code] for code in self.instruments}


class EtfRoutingTest(unittest.TestCase):
    def test_etf_prefers_fresh_primary_then_backup_and_uses_sina_after_close(self):
        option = "10011428"
        underlying = "510050"
        quote = Quote("20261130", "20261130", "10:00:00", 0.05, 0.049, 0.051)
        spot = Quote("20261130", "20261130", "10:00:00", 2.96, 2.95, 2.97)
        sina = Replay({option: replace(quote, delta=0.55), underlying: spot})
        nanhua = Replay({option: quote, underlying: spot})
        founder = Replay({option: replace(quote, bid=0.048), underlying: spot})
        router = MarketRouter(
            Replay(), etf=sina, mode="latest", etf_live={NANHUA_SOURCE: nanhua, FOUNDER_SOURCE: founder},
        )
        positions = [PositionInstruments("SSE", option, underlying)]
        router.replace_subscriptions(positions)
        self.assertEqual(nanhua.instruments, {option, underlying})
        self.assertEqual(founder.instruments, {option, underlying})

        with patch("dashboard.market_routing.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 30, 10, 0, 3, tzinfo=ZoneInfo("Asia/Shanghai"))
            state = router.snapshot(positions)
            self.assertEqual((state.feeds[1].source, state.feeds[1].mode), (NANHUA_SOURCE, "live"))
            self.assertEqual(state.positions[0].quote.delta, 0.55)

            nanhua.quotes[option] = replace(quote, time="09:59:32")
            state = router.snapshot(positions)
            self.assertEqual(state.positions[0].source, FOUNDER_SOURCE)
            self.assertEqual(state.positions[0].quote.bid, 0.048)

            nanhua.quotes[option] = quote
            with patch.object(nanhua, "snapshot", return_value=("disconnected", nanhua.quotes)):
                self.assertEqual(router.snapshot(positions).positions[0].source, FOUNDER_SOURCE)
            self.assertEqual(router.snapshot(positions).positions[0].source, NANHUA_SOURCE)

            clock.now.return_value = datetime(2026, 11, 30, 10, 1, tzinfo=ZoneInfo("Asia/Shanghai"))
            self.assertEqual(router.snapshot(positions).positions[0].source, "新浪财经")

            clock.now.return_value = datetime(2026, 11, 30, 15, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
            nanhua.quotes[option] = replace(quote, time="14:59:59")
            state = router.snapshot(positions)
            self.assertEqual((state.feeds[1].source, state.feeds[1].mode), ("新浪财经", "latest"))
            self.assertEqual((state.positions[0].source, state.positions[0].quote), ("新浪财经", sina.quotes[option]))


class DashboardTest(unittest.TestCase):
    def test_total_leverage_sums_absolute_delta_exposure_and_uses_estimated_equity(self):
        # 验证同一合约的多空敞口取绝对值后相加，并以估算账户权益为分母。
        quotes = {
            "ag2701C9700": Quote("20261127", "20261127", "15:00:00", 105, 104, 106, delta=0.5),
            "ag2701": Quote("20261127", "20261127", "15:00:00", 11000, 10999, 11001),
        }
        with TemporaryDirectory() as directory:
            app = create_app(Path(directory) / "account.sqlite3", Replay(quotes))
            with TestClient(app) as client:
                position = {"exchange": "SHFE", "instrument": "ag2701C9700",
                            "side": "long", "quantity": 2, "entry_price": "100"}
                self.assertEqual(client.post("/api/positions", json=position).status_code, 201)
                self.assertEqual(client.post("/api/positions", json={
                    **position, "side": "short", "quantity": 1, "entry_price": "105",
                }).status_code, 201)
                self.assertIsNone(client.get("/api/dashboard").json()["summary"]["gross_leverage"])
                self.assertEqual(client.put("/api/capital", json={"capital": "99850"}).status_code, 204)
                with client.websocket_connect("/ws") as stream:
                    summary = stream.receive_json()["summary"]
                    self.assertEqual(summary["gross_exposure"], "247500")
                    self.assertEqual(summary["estimated_equity"], "100000")
                    self.assertEqual(summary["gross_leverage"], "2.475")

    def test_latest_quote_uses_last_trade_if_bid_or_ask_is_missing(self):
        # 验证快照缺少一侧盘口时仍能按最近成交价估值，且响应标明价格来源。
        quotes = {
            "ag2701C9700": Quote("20261128", "", "02:30:00", 1077, None, 1158),
            "ag2701": Quote("20261128", "", "02:30:00", 10333, 10310, 10345),
        }
        with TemporaryDirectory() as directory:
            app = create_app(Path(directory) / "account.sqlite3", Replay(quotes), quote_mode="latest")
            with TestClient(app) as client:
                response = client.post("/api/positions", json={
                    "exchange": "SHFE", "instrument": "ag2701C9700",
                    "side": "long", "quantity": 1, "entry_price": "1000",
                })
                self.assertEqual(response.status_code, 201)
                state = client.get("/api/dashboard").json()
                self.assertEqual(state["market"]["mode"], "latest")
                holding = state["positions"][0]
                self.assertEqual(holding["quote_source"], "新浪财经")
                self.assertEqual(holding["mark_source"], "last")
                self.assertEqual(holding["mark"], "1077")
                self.assertEqual(holding["pnl"], "1155")

    def test_partial_replay_valuation_tracks_pnl_and_exposure_coverage_separately(self):
        # 验证回放部分缺价时，浮盈和敞口的覆盖情况可以不同。
        def fetch(endpoint, params):
            # 提供用于验证期货持仓敞口的白银期货资料。
            return [{
                "ExchangeID": "SHFE", "ProductID": "ag", "InstrumentID": "ag2701",
                "InstrumentName": "ag2701", "ProductClass": "1",
                "DeliveryYear": 2027, "DeliveryMonth": 1, "ExpireDate": "2027-01-15",
                "VolumeMultiple": 15, "OptionsType": "", "StrikePrice": None,
            }]

        quotes = {
            "ag2701C9700": Quote("20261127", "20261127", "15:00:00", 107, None, 108, delta=0.5),
            "ag2701": Quote("20261127", "20261127", "15:00:00", 11000, 10999, 11001),
        }
        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            app = create_app(database, Replay(quotes), catalog=ContractCatalog(database, fetch))
            with TestClient(app) as client:
                self.assertEqual(client.put("/api/capital", json={"capital": "10000"}).status_code, 204)
                option = {"exchange": "SHFE", "instrument": "ag2701C9700",
                          "side": "long", "quantity": 1, "entry_price": "100"}
                self.assertEqual(client.post("/api/positions", json=option).status_code, 201)
                self.assertEqual(client.post("/api/positions", json={
                    **option, "instrument": "ag2701", "side": "short", "entry_price": "11001",
                }).status_code, 201)

                state = client.get("/api/dashboard").json()
                self.assertEqual([row["mark_source"] for row in state["positions"]], [None, "mid"])
                self.assertEqual([row["pnl"] for row in state["positions"]], [None, "15"])
                self.assertEqual(state["summary"], {
                    "pnl": "15", "return_rate": "0.0015", "count": 2, "valued_count": 1,
                    "estimated_equity": None, "gross_exposure": "247500", "gross_leverage": None,
                    "leverage_covered_count": 2,
                })

    def test_futures_option_groups_by_underlying_contract_month(self):
        # 验证商品期权按标的合约月份分组，即使期权在前一个月到期。
        def fetch(endpoint, params):
            # 构造与样例合约月份相同、行权价不同的一条期权记录。
            return [{
                "ExchangeID": "SHFE", "ProductID": "ag_o", "InstrumentID": "ag2701C9800",
                "InstrumentName": "ag2701C9800", "ProductClass": "2",
                "DeliveryYear": 2026, "DeliveryMonth": 12, "ExpireDate": "2026-12-25",
                "UnderlyingInstrID": "ag2701", "VolumeMultiple": 15,
                "OptionsType": "1", "StrikePrice": 9800,
            }]

        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            with TestClient(create_app(database, Replay(), catalog=ContractCatalog(database, fetch))) as client:
                response = client.get("/api/contracts?exchange=SHFE&product=ag_o").json()
                months = {item["instrument"]: item["month"] for item in response["items"]}
                self.assertEqual(months, {"ag2701C9700": "2027-01", "ag2701C9800": "2027-01"})

    def test_index_underlying_quote_is_available_only_in_latest_mode(self):
        # 验证股指期权的数字代码标的只在快照模式订阅，两个模式都能读到期权报价。
        def fetch(endpoint, params):
            # 提供一条以沪深 300 指数为标的的中金所期权资料。
            return [{
                "ExchangeID": "CFFEX", "ProductID": "IO", "InstrumentID": "IO2612-C-3900",
                "InstrumentName": "IO2612-C-3900", "ProductClass": "2",
                "DeliveryYear": 2026, "DeliveryMonth": 12, "ExpireDate": "2026-12-18",
                "UnderlyingInstrID": "000300", "VolumeMultiple": 100, "OptionsType": "1", "StrikePrice": 3900,
            }]

        quotes = {
            "IO2612-C-3900": Quote("20261127", "20261127", "15:00:00", 100, 99, 101),
            "000300": Quote("20261127", "20261127", "15:00:00", 4000, None, None),
        }
        for mode, source, underlying_last in (("replay", "SimNow", None), ("latest", "新浪财经", 4000)):
            with self.subTest(mode=mode), TemporaryDirectory() as directory:
                database = Path(directory) / "account.sqlite3"
                app = create_app(database, Replay(quotes), catalog=ContractCatalog(database, fetch), quote_mode=mode)
                with TestClient(app) as client:
                    self.assertEqual(client.post("/api/positions", json={
                        "exchange": "CFFEX", "instrument": "IO2612-C-3900",
                        "side": "long", "quantity": 1, "entry_price": "90",
                    }).status_code, 201)
                    state = client.get("/api/dashboard").json()
                    self.assertEqual(state["market"]["feeds"], [{
                        "source": source, "market": "期货／股指", "mode": mode, "status": "connected",
                    }])
                    holding = state["positions"][0]
                    self.assertEqual(holding["quote_source"], source)
                    self.assertEqual(holding["quote"]["last"], 100)
                    underlying = holding["underlying_quote"]
                    self.assertEqual(underlying["last"] if underlying else None, underlying_last)

    def test_imported_catalog_can_list_and_save_unheld_contracts_without_openctp_after_restart(self):
        # 验证重启只请求缺失的交易所，且断网后仍能读取并录入从未持有的已导入合约。
        def fetch(endpoint, params):
            # 模拟上交所返回两个 ETF 品种的有效合约，以及一条行权价格式错误的记录。
            if params["markets"] != "SSE":
                return []
            self.assertEqual(endpoint, "instruments")
            self.assertEqual(params, {"markets": "SSE", "products": "ETF_O"})
            etf_50 = {
                "ExchangeID": "SSE", "ProductID": "ETF_O", "InstrumentID": "10011428",
                "InstrumentName": "50ETF购12月2950 ", "ProductClass": "2",
                "DeliveryYear": 2026, "DeliveryMonth": 12, "ExpireDate": "2026-12-23",
                "UnderlyingInstrID": "510050", "VolumeMultiple": 10000,
                "OptionsType": "1", "StrikePrice": 2.95,
            }
            return [
                etf_50,
                {**etf_50, "InstrumentID": "10011490", "InstrumentName": "500ETF购12月7500",
                 "UnderlyingInstrID": "510500", "StrikePrice": 7.5},
                {**etf_50, "InstrumentID": "10011491", "StrikePrice": []},
            ]

        attempted = []

        def unavailable(endpoint, params):
            # 模拟重启时 OpenCTP 不可用，记录请求并检查上交所是否被重复请求。
            self.assertNotEqual(params["markets"], "SSE", "An imported exchange must not be fetched again")
            attempted.append(params["markets"])
            raise CatalogUnavailable

        etf_quotes = {
            "10011428": Quote(
                "20261127", "20261127", "10:42:00", 0.025, 0.024, 0.026,
                delta=0.5, gamma=1.2, theta=-0.05, vega=0.18,
            ),
            "510050": Quote("20261127", "20261127", "10:42:00", 2.95, 2.949, 2.951),
        }
        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            with TestClient(create_app(
                database, Replay(), catalog=ContractCatalog(database, fetch), etf_market=Replay(etf_quotes),
            )) as client:
                self.assertIn("SSE", [item["code"] for item in client.get("/api/contracts/exchanges").json()])
                products = client.get("/api/contracts/products?exchange=SSE").json()
                names = {item["code"]: item["name"] for item in products["items"]}
                self.assertEqual(names["510050"], "上证50ETF期权")
                self.assertEqual(names["510500"], "中证500ETF期权")
                self.assertNotIn("ETF_O", names)
                contracts = client.get("/api/contracts?exchange=SSE&product=510050").json()
                self.assertEqual([item["instrument"] for item in contracts["items"]], ["10011428"])
                self.assertEqual(contracts["items"][0]["month"], "2026-12")
                self.assertEqual(contracts["items"][0]["multiplier"], 10000)
                contracts = client.get("/api/contracts?exchange=SSE&product=510500").json()
                self.assertEqual([item["instrument"] for item in contracts["items"]], ["10011490"])
                position = {"exchange": "SSE", "instrument": "10011428", "side": "long", "quantity": 1, "entry_price": "0.02"}
                response = client.post("/api/positions", json=position)
                self.assertEqual(response.status_code, 201)
                position_id = response.json()["id"]
                response = client.post("/api/positions", json={
                    "exchange": "SHFE", "instrument": "ag2701C9700",
                    "side": "long", "quantity": 1, "entry_price": "100",
                })
                self.assertEqual(response.status_code, 201)
                with client.websocket_connect("/ws") as stream:
                    snapshot = stream.receive_json()
                    self.assertEqual(
                        [item["source"] for item in snapshot["market"]["feeds"]], ["SimNow", "OpenCTP TTS"],
                    )
                    self.assertEqual(snapshot["summary"]["pnl"], "125")
                    self.assertEqual([row["quote_source"] for row in snapshot["positions"]], ["OpenCTP TTS", "SimNow"])
                    self.assertEqual(snapshot["summary"]["leverage_covered_count"], 1)
                    self.assertIsNone(snapshot["summary"]["gross_exposure"])
                    self.assertIsNone(snapshot["summary"]["gross_leverage"])

            with TestClient(create_app(
                database, Replay(), catalog=ContractCatalog(database, unavailable), etf_market=Replay(etf_quotes),
            )) as client:
                self.assertIn("SZSE", attempted)
                startup_requests = attempted.copy()
                restored = client.get("/api/dashboard").json()["positions"][0]
                self.assertEqual((restored["product"], restored["month"]), ("510050", "2026-12"))
                self.assertEqual(restored["underlying_quote"]["last"], 2.95)
                self.assertEqual(
                    {key: restored["quote"][key] for key in ("delta", "gamma", "theta", "vega")},
                    {"delta": 0.5, "gamma": 1.2, "theta": -0.05, "vega": 0.18},
                )
                self.assertEqual(restored["strike"], 2.95)
                self.assertEqual(restored["mark"], "0.025")
                self.assertEqual(restored["pnl"], "50")
                fixed = client.get("/api/contracts/products?exchange=SZSE").json()["items"]
                self.assertIn({"code": "159922", "name": "中证500ETF期权"}, fixed)
                contracts = client.get("/api/contracts?exchange=SSE&product=510050").json()
                self.assertFalse(contracts["unavailable"])
                self.assertEqual(contracts["items"][0]["instrument"], "10011428")
                self.assertTrue(client.get("/api/contracts?exchange=SZSE&product=159922").json()["unavailable"])
                position["quantity"] = 2
                self.assertEqual(client.put(f"/api/positions/{position_id}", json=position).status_code, 204)
                unheld = client.get("/api/contracts?exchange=SSE&product=510500").json()
                self.assertEqual([item["instrument"] for item in unheld["items"]], ["10011490"])
                self.assertEqual(client.post("/api/positions", json={
                    **position, "instrument": "10011490",
                }).status_code, 201)
                self.assertEqual(attempted, startup_requests)

    def test_invalid_contract_and_missing_quote(self):
        # 验证未知合约被拒绝，而已知合约在暂无报价时显示未估值。
        class NoQuoteReplay(Replay):
            def snapshot(self):
                # 模拟行情尚在连接且没有任何报价。
                return "connecting", {}

        with TemporaryDirectory() as directory:
            with TestClient(create_app(Path(directory) / "account.sqlite3", NoQuoteReplay())) as client:
                position = {"exchange": "SHFE", "instrument": "unknown", "side": "long", "quantity": 1, "entry_price": "100"}
                self.assertEqual(client.post("/api/positions", json=position).status_code, 422)
                self.assertEqual(client.get("/api/dashboard").json()["positions"], [])
                position["instrument"] = "ag2701C9700"
                self.assertEqual(client.post("/api/positions", json=position).status_code, 201)
                state = client.get("/api/dashboard").json()
                self.assertIsNone(state["positions"][0]["mark"])
                self.assertIsNone(state["summary"]["pnl"])
                self.assertEqual(state["summary"]["valued_count"], 0)
                self.assertEqual(client.delete("/api/positions/9223372036854775808").status_code, 422)

    def test_position_lifecycle_and_replay_valuation_survive_restart(self):
        # 验证新增、编辑、删除后的估值结果，以及重启后本金和持仓是否恢复。
        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            with TestClient(create_app(database, Replay())) as client:
                self.assertEqual(client.get("/api/dashboard").json()["positions"], [])
                self.assertEqual(client.put("/api/capital", json={"capital": "10000"}).status_code, 204)
                position = {"exchange": "SHFE", "instrument": "ag2701C9700", "side": "long", "quantity": 2, "entry_price": "100"}
                response = client.post("/api/positions", json=position)
                self.assertEqual(response.status_code, 201)
                position_id = response.json()["id"]
                with client.websocket_connect("/ws") as websocket:
                    snapshot = websocket.receive_json()
                    self.assertEqual(snapshot["market"]["mode"], "replay")
                    self.assertEqual(snapshot["summary"]["pnl"], "150")
                    self.assertEqual(snapshot["summary"]["return_rate"], "0.015")
                    holding = snapshot["positions"][0]
                    self.assertEqual(holding["mark"], "105")
                    self.assertEqual(holding["underlying_quote"]["last"], 11000)
                    self.assertEqual(holding["strike"], 9700)
                    self.assertEqual(holding["quote"]["time"], "18:03:28")
                    position["side"] = "short"
                    self.assertEqual(client.put(f"/api/positions/{position_id}", json=position).status_code, 204)
                    self.assertEqual(websocket.receive_json()["summary"]["pnl"], "-150")

            with TestClient(create_app(database, Replay())) as client:
                restored = client.get("/api/dashboard").json()
                self.assertEqual(restored["capital"], "10000")
                self.assertEqual(restored["summary"]["pnl"], "-150")
                self.assertEqual(restored["positions"][0]["id"], position_id)
                self.assertEqual(client.delete(f"/api/positions/{position_id}").status_code, 204)
                self.assertEqual(client.put("/api/capital", json={"capital": None}).status_code, 204)
                cleared = client.get("/api/dashboard").json()
                self.assertEqual(cleared["positions"], [])
                self.assertIsNone(cleared["capital"])
