import unittest
from dataclasses import replace
from datetime import datetime
from fastapi.testclient import TestClient
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import time
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from dashboard.app import create_app
from dashboard.catalog import WEEK, CatalogUnavailable, Contract, ContractCatalog
from dashboard.database import connection
from dashboard.greeks import FUTURES_MODEL, PRICING_MODELS, Greeks
from dashboard.market import Quote
from dashboard.market_routing import FOUNDER_SOURCE, NANHUA_SOURCE, MarketRouter, PositionInstruments
from dashboard.snapshots import OpenCTPSnapshots, SnapshotBatch, fetch_sina, sina_symbol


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
        return "connected", {code: self.quotes[code] for code in self.instruments if code in self.quotes}


def fixed_futures_greeks(futures, strike, years, rate, option_price, kind):
    # 固定单腿结果，独立验证多空汇总和部分指标缺值。
    if kind == "1":
        return Greeks(0.2, 0.5, 0.02, -2, 0.1)
    return Greeks(0.2, -0.25, 0.02, None, 0.3)


class MarketRoutingTest(unittest.TestCase):
    def test_sina_fetches_futures_option_and_index_quotes(self):
        option = sina_symbol("IO2612-C-4000")
        index = sina_symbol("000300")
        self.assertEqual((option, index), ("P_OP_io2612C4000", "sh000300"))
        self.assertIsNone(sina_symbol("10011428"))
        fields = [""] * 33
        fields[1:4] = ["99", "100", "101"]
        fields[32] = "2026-11-30 14:41:18"
        spot = [""] * 32
        spot[3] = "4050"
        spot[30:32] = ["2026-11-30", "14:41:19"]
        payload = f'var hq_str_{option}="{",".join(fields)}";\nvar hq_str_{index}="{",".join(spot)}";'
        with patch("dashboard.snapshots.urlopen", return_value=BytesIO(payload.encode())):
            quotes = fetch_sina([option, index])
        self.assertEqual(quotes[option], Quote("20261130", "", "14:41:18", 100, 99, 101))
        self.assertEqual(quotes[index], Quote("20261130", "20261130", "14:41:19", 4050, None, None))

    def test_etf_prefers_fresh_primary_then_backup_and_uses_openctp_after_close(self):
        option = "10011428"
        underlying = "510050"
        quote = Quote("20261130", "20261130", "10:00:00", 0.05, 0.049, 0.051)
        spot = Quote("20261130", "20261130", "10:00:00", 2.96, 2.95, 2.97)
        snapshots = Mock()
        close = replace(quote, last=0.04, time="15:00:00")
        snapshots.get.return_value = SnapshotBatch("connected", {("SSE", option): close, ("SSE", underlying): spot})
        nanhua = Replay({option: quote, underlying: spot})
        founder = Replay({option: replace(quote, bid=0.048), underlying: spot})
        router = MarketRouter(
            Replay(), mode="latest", openctp_snapshots=snapshots,
            etf_live={NANHUA_SOURCE: nanhua, FOUNDER_SOURCE: founder},
        )
        positions = [PositionInstruments("SSE", option, underlying)]
        router.replace_subscriptions(positions)
        self.assertEqual(nanhua.instruments, {option, underlying})
        self.assertEqual(founder.instruments, {option, underlying})

        with patch("dashboard.market_routing.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 30, 10, 0, 3, tzinfo=ZoneInfo("Asia/Shanghai"))
            state = router.snapshot(positions)
            self.assertEqual((state.feeds[1].source, state.feeds[1].mode), (NANHUA_SOURCE, "live"))
            self.assertEqual(state.positions[0].quote, quote)
            snapshots.get.assert_not_called()

            nanhua.quotes[option] = replace(quote, time="09:59:32")
            state = router.snapshot(positions)
            self.assertEqual(state.positions[0].source, FOUNDER_SOURCE)
            self.assertEqual(state.positions[0].quote.bid, 0.048)

            nanhua.quotes[option] = quote
            with patch.object(nanhua, "snapshot", return_value=("disconnected", nanhua.quotes)):
                self.assertEqual(router.snapshot(positions).positions[0].source, FOUNDER_SOURCE)
            self.assertEqual(router.snapshot(positions).positions[0].source, NANHUA_SOURCE)

            clock.now.return_value = datetime(2026, 11, 30, 10, 1, tzinfo=ZoneInfo("Asia/Shanghai"))
            self.assertEqual(router.snapshot(positions).positions[0].source, "OpenCTP")

            clock.now.return_value = datetime(2026, 11, 30, 15, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
            nanhua.quotes[option] = replace(quote, time="14:59:59")
            state = router.snapshot(positions)
            self.assertEqual((state.feeds[1].source, state.feeds[1].mode), ("OpenCTP", "latest"))
            self.assertEqual((state.positions[0].source, state.positions[0].quote), ("OpenCTP", close))


class DashboardTest(unittest.TestCase):
    def setUp(self):
        trading_date = datetime(2026, 11, 30, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
        self.catalog_clock = self.enterContext(patch("dashboard.catalog.datetime", wraps=datetime))
        self.catalog_clock.now.return_value = trading_date
        self.market_clock = self.enterContext(patch("dashboard.market_routing.datetime", wraps=datetime))
        self.market_clock.now.return_value = trading_date

    def test_etf_spot_can_be_saved_and_valued_in_shares_without_an_option_catalog(self):
        etf_market = Replay({"510050": Quote("20261127", "20261127", "10:42:00", 3, 2.99, 3.01)})
        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            catalog = ContractCatalog(database, lambda *_: [])
            app = create_app(database, Replay(), catalog=catalog, etf_replay=etf_market)
            with TestClient(app) as client:
                feed = client.get("/api/dashboard").json()["market"]["feeds"][1]
                self.assertEqual((feed["source"], feed["status"]), ("", "idle"))
                products = client.get("/api/contracts/products", params={"exchange": "SSE"}).json()["items"]
                self.assertIn({"code": "510050_spot", "name": "上证50ETF现货"}, products)
                contracts = client.get("/api/contracts", params={"exchange": "SSE", "product": "510050_spot"}).json()
                self.assertFalse(contracts["unavailable"])
                contract, = contracts["items"]
                self.assertEqual((contract["instrument"], contract["month"], contract["multiplier"]), ("510050", "", 1))
                response = client.post("/api/positions", json={
                    "exchange": "SSE", "instrument": contract["instrument"], "side": "long",
                    "quantity": 100, "entry_price": "2.9",
                })
                self.assertEqual(response.status_code, 201)
                self.assertEqual(etf_market.instruments, {"510050"})
                position, = client.get("/api/dashboard").json()["positions"]
                self.assertIsNone(position["days_to_expiry"])
                self.assertIsNone(position["minutes_to_expiry"])
                self.assertEqual((position["product"], position["quantity"], position["pnl"]),
                                 ("510050_spot", 100, "10"))
                self.assertEqual(client.get("/api/dashboard").json()["underlying_greeks"],
                                 {"groups": [], "unidentified_count": 0})
                etf_market.quotes.clear()
                state = client.get("/api/dashboard").json()
                feed = state["market"]["feeds"][1]
                self.assertEqual((feed["source"], feed["status"]), ("", "no_quotes"))
                missing, = state["positions"]
                self.assertTrue(missing["replay_supported"])
                self.assertIsNone(missing["quote_source"])
                self.assertIsNone(missing["mark"])

    def test_index_uses_a_new_script_url_when_app_js_changes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "index.html").write_text('<script type="module" src="/assets/app.js"></script>')
            script = root / "app.js"
            script.write_text("export const version = 1;")
            database = root / "account.sqlite3"
            app = create_app(database, Replay(), root, ContractCatalog(database, lambda *_: []))
            with TestClient(app) as client:
                index = client.get("/")
                self.assertEqual(index.headers.get("cache-control"), "no-cache")
                first_url = index.text.split('src="')[1].split('"')[0]
                self.assertEqual(client.get(first_url).text, "export const version = 1;")

                script.write_text("export const version = 2;")
                second_url = client.get("/").text.split('src="')[1].split('"')[0]
                self.assertNotEqual(second_url, first_url)
                self.assertEqual(client.get(second_url).text, "export const version = 2;")

    @patch.dict(PRICING_MODELS, {FUTURES_MODEL: fixed_futures_greeks})
    def test_total_leverage_sums_absolute_delta_exposure_and_uses_estimated_equity(self):
        # 验证同一合约的多空敞口取绝对值后相加，并以估算账户权益为分母。
        quotes = {
            "ag2701C9700": Quote("20261127", "20261127", "15:00:00", 105, 104, 106),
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
                    state = stream.receive_json()
                    summary = state["summary"]
                    group, = state["underlying_greeks"]["groups"]
                    self.assertEqual(group["metrics"]["net_delta_exposure"], {"value": "82500", "covered_count": 2})
                    self.assertEqual(summary["assignment_notional"], "145500")
                    self.assertEqual((summary["assignment_covered_count"], summary["assignment_count"]), (1, 1))
                    self.assertEqual(summary["gross_exposure"], "247500")
                    self.assertEqual(summary["estimated_equity"], "100000")
                    self.assertEqual(summary["gross_leverage"], "2.475")

    @patch.dict(PRICING_MODELS, {FUTURES_MODEL: fixed_futures_greeks})
    def test_expiry_removes_risk_but_preserves_positions_and_pnl_even_with_older_quotes(self):
        option = Quote("20261127", "20261127", "15:00:00", 105, 104, 106)
        future = Quote("20261127", "20261127", "15:00:00", 11000, 10999, 11001)
        market = Replay({"ag2701C9700": option, "ag2701": future, "ag2702C9700": option, "ag2702": future})
        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            catalog = ContractCatalog(database)
            with TestClient(create_app(database, market, catalog=catalog)) as client:
                catalog._import_exchange("SHFE", [
                    Contract("SHFE", "ag_o", "ag2702C9700", "ag2702C9700", "2027-02", "2027-01-20",
                             "ag2702", 15, "1", 9700),
                    Contract("SHFE", "ag", "ag2702", "ag2702", "2027-02", "2027-02-18", "", 15, "", None),
                ])
                self.assertEqual(client.put("/api/capital", json={"capital": "99700"}).status_code, 204)
                for code in ("ag2701C9700", "ag2702C9700") * 2:
                    result = client.post("/api/positions", json={
                        "exchange": "SHFE", "instrument": code, "side": "long", "quantity": 1, "entry_price": "100",
                    })
                    self.assertEqual(result.status_code, 201)

                close = datetime(2026, 12, 25, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
                self.market_clock.now.return_value = close.replace(hour=14, minute=59, second=59)
                before = client.get("/api/dashboard").json()
                self.assertEqual(before["summary"]["gross_exposure"], "330000")
                self.market_clock.now.return_value = close
                state = client.get("/api/dashboard").json()
                self.assertEqual(len(state["positions"]), 4)
                summary = state["summary"]
                self.assertEqual((summary["count"], summary["valued_count"], summary["pnl"]), (4, 4, "300"))
                self.assertEqual(summary["gross_exposure"], "165000")
                self.assertEqual(summary["gross_leverage"], "1.65")
                self.assertEqual((summary["leverage_covered_count"], summary["leverage_count"]), (2, 2))
                group, = state["underlying_greeks"]["groups"]
                self.assertEqual(group["position_count"], 2)
                self.assertEqual(group["metrics"]["delta"], {"value": "1", "covered_count": 2})
                self.assertEqual(group["metrics"]["average_delta"], {"value": "0.5", "covered_count": 2})

                del market.quotes["ag2702"]
                partial = client.get("/api/dashboard").json()
                self.assertEqual(partial["summary"]["leverage_covered_count"], 0)
                self.assertEqual(partial["summary"]["leverage_count"], 2)
                self.assertIsNone(partial["summary"]["gross_leverage"])

                self.market_clock.now.return_value = datetime(2027, 1, 21, 10, tzinfo=close.tzinfo)
                expired = client.get("/api/dashboard").json()
                self.assertEqual(expired["underlying_greeks"], {"groups": [], "unidentified_count": 0})
                self.assertEqual(expired["summary"]["leverage_count"], 0)
                self.assertEqual(expired["summary"]["gross_leverage"], "0")

    @patch.dict(PRICING_MODELS, {FUTURES_MODEL: fixed_futures_greeks})
    def test_commodity_greeks_net_across_underlying_months_with_per_metric_coverage(self):
        quote = Quote("20261127", "20261127", "15:00:00", 105, 104, 106)
        market = Replay({
            "ag2701C9700": quote,
            "ag2701": replace(quote, last=11000, bid=10999, ask=11001),
            "ag2702P9800": quote,
            "ag2702": replace(quote, last=12000, bid=11999, ask=12001),
            "ag2703C9800": quote,
            "AG2702": quote,
        })
        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            catalog = ContractCatalog(database)
            with TestClient(create_app(database, market, catalog=catalog)) as client:
                catalog._import_exchange("SHFE", [
                    Contract("SHFE", "ag_o", "ag2702P9800", "ag2702P9800", "2027-02", "2027-01-20",
                             "ag2702", 10, "2", 9800),
                    Contract("SHFE", "ag_o", "ag2703C9800", "ag2703C9800", "2027-03", "2027-02-20",
                             "unknown2703", 15, "1", 9800),
                    Contract("SHFE", "ag", "AG2702", "AG2702", "2027-02", "2027-02-18",
                             "", 15, "", None),
                    Contract("SHFE", "ag", "ag2701", "ag2701", "2027-01", "2027-01-15",
                             "", 15, "", None),
                    Contract("SHFE", "au", "AG2701", "AG2701", "2027-01", "2027-01-15",
                             "", 15, "", None),
                ])
                position = {"exchange": "SHFE", "instrument": "ag2701C9700",
                            "side": "long", "quantity": 2, "entry_price": "100"}
                for holding in (
                    position,
                    {**position, "instrument": "ag2702P9800", "side": "short", "quantity": 3},
                    {**position, "instrument": "ag2703C9800", "side": "short"},
                    {**position, "instrument": "AG2702"},
                ):
                    response = client.post("/api/positions", json=holding)
                    self.assertEqual(response.status_code, 201)
                    if holding["instrument"] == "ag2702P9800":
                        second_leg = response.json()["id"]

                state = client.get("/api/dashboard").json()
                self.assertEqual(len(state["positions"]), 4)
                # 已归组的卖出认沽和未归组的卖出认购各 294000 元。
                self.assertEqual(state["summary"]["assignment_notional"], "588000")
                self.assertEqual(state["summary"]["assignment_count"], 2)
                aggregates = state["underlying_greeks"]
                self.assertEqual(aggregates, {
                    "unidentified_count": 1,
                    "groups": [{
                        "exchange": "SHFE", "code": "AG", "name": "白银", "position_count": 2, "has_estimates": False,
                        "metrics": {
                            "delta": {"value": "1.75", "covered_count": 2},
                            "average_delta": {"value": "0.35", "covered_count": 2},
                            "gamma": {"value": "-0.02", "covered_count": 2},
                            "theta": {"value": None, "covered_count": 1},
                            "vega": {"value": "-6", "covered_count": 2},
                            "net_delta_exposure": {"value": "255000", "covered_count": 2},
                            "assignment_notional": {"value": "294000", "covered_count": 2},
                        },
                    }],
                })
                with client.websocket_connect("/ws") as stream:
                    self.assertEqual(stream.receive_json()["underlying_greeks"], aggregates)
                    self.assertEqual(client.delete(f"/api/positions/{second_leg}").status_code, 204)
                    group, = stream.receive_json()["underlying_greeks"]["groups"]
                    self.assertEqual(group["position_count"], 1)
                    self.assertEqual(group["metrics"]["gamma"], {"value": "0.04", "covered_count": 1})
                    self.assertEqual(group["metrics"]["theta"], {"value": "-60", "covered_count": 1})
                    self.assertEqual(group["metrics"]["net_delta_exposure"], {"value": "165000", "covered_count": 1})
                    self.assertEqual(group["metrics"]["assignment_notional"], {"value": "0", "covered_count": 1})
                with connection(database) as stored:
                    stored.execute("UPDATE contracts SET strike = NULL WHERE instrument = ?", (position["instrument"],))
                group, = client.get("/api/dashboard").json()["underlying_greeks"]["groups"]
                self.assertEqual(group["metrics"]["delta"], {"value": None, "covered_count": 0})
                self.assertEqual(group["metrics"]["average_delta"], {"value": None, "covered_count": 0})
                self.assertEqual(group["metrics"]["net_delta_exposure"], {"value": None, "covered_count": 0})

    def test_legacy_replay_position_without_catalog_remains_in_latest_dashboard(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            with connection(database) as stored:
                stored.executescript("""
                    CREATE TABLE positions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, exchange TEXT NOT NULL, instrument TEXT NOT NULL,
                        side TEXT NOT NULL, quantity INTEGER NOT NULL, entry_price TEXT NOT NULL
                    );
                    INSERT INTO positions VALUES (1, 'SHFE', 'ag2701C9700', 'long', 1, '100');
                """)
            catalog = ContractCatalog(database, seed_replay=False)
            app = create_app(database, Replay({}), catalog=catalog, quote_mode="latest")
            with TestClient(app) as client:
                state = client.get("/api/dashboard").json()
                holding, = state["positions"]
                group, = state["underlying_greeks"]["groups"]
                self.assertEqual(holding["instrument"], "ag2701C9700")
                self.assertEqual(group["code"], "AG")
                self.assertEqual(group["metrics"]["delta"], {"value": None, "covered_count": 0})
                listing = client.get("/api/contracts?exchange=SHFE&product=ag_o").json()
                self.assertEqual(listing["items"], [])
                position = {"exchange": "SHFE", "instrument": holding["instrument"], "side": "long",
                            "quantity": 2, "entry_price": "100"}
                self.assertEqual(client.post("/api/positions", json=position).status_code, 422)
                self.assertEqual(client.put("/api/positions/1", json=position).status_code, 204)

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

    @patch.dict(PRICING_MODELS, {FUTURES_MODEL: fixed_futures_greeks})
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
            "ag2701C9700": Quote("20261127", "20261127", "15:00:00", 107, None, 108),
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
                    "market_value": None, "pnl": None, "return_rate": None, "count": 2, "valued_count": 1,
                    "estimated_equity": None, "gross_exposure": "247500", "gross_leverage": None,
                    "assignment_notional": "0", "assignment_count": 0, "assignment_covered_count": 0,
                    "leverage_count": 2, "leverage_covered_count": 2, "has_estimates": False,
                })

                quotes["ag2701C9700"] = replace(quotes["ag2701C9700"], bid=106)
                self.assertEqual(client.get("/api/dashboard").json()["summary"]["market_value"], "-163395")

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
                    group, = state["underlying_greeks"]["groups"]
                    self.assertEqual((group["exchange"], group["code"]), ("CFFEX", "000300"))
                    self.assertEqual(holding["quote_source"], source)
                    self.assertEqual(holding["quote"]["last"], 100)
                    underlying = holding["underlying_quote"]
                    self.assertEqual(underlying["last"] if underlying else None, underlying_last)

    def test_imported_catalog_can_list_and_save_unheld_contracts_without_openctp_after_restart(self):
        # 验证重启不主动刷新合约，且断网后仍能读取和录入已导入的合约。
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
            # 模拟 OpenCTP 不可用，且已同步的上交所不应重复请求。
            self.assertNotEqual(params["markets"], "SSE", "An imported exchange must not be fetched again")
            attempted.append(params["markets"])
            raise CatalogUnavailable

        etf_quotes = {
            "10011428": Quote(
                "20261127", "20261127", "10:42:00", 0.025, 0.024, 0.026,
            ),
            "510050": Quote("20261127", "20261127", "10:42:00", 2.95, 2.949, 2.951),
        }
        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            with TestClient(create_app(
                database, Replay(), catalog=ContractCatalog(database, fetch), etf_replay=Replay(etf_quotes),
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
                    self.assertEqual(snapshot["positions"][0]["product_name"], "上证50ETF期权")
                    self.assertEqual(snapshot["summary"]["leverage_covered_count"], 1)
                    self.assertIsNone(snapshot["summary"]["gross_exposure"])
                    self.assertIsNone(snapshot["summary"]["gross_leverage"])

            with TestClient(create_app(
                database, Replay(), catalog=ContractCatalog(database, unavailable), etf_replay=Replay(etf_quotes),
            )) as client:
                self.assertEqual(attempted, [])
                restored = client.get("/api/dashboard").json()["positions"][0]
                self.assertEqual((restored["product"], restored["month"]), ("510050", "2026-12"))
                self.assertEqual(restored["underlying_quote"]["last"], 2.95)
                self.assertEqual(restored["greeks_quality"], "replay")
                self.assertGreater(restored["quote"]["iv"], 0)
                self.assertEqual(restored["quote"], snapshot["positions"][0]["quote"])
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
                self.assertEqual(attempted, ["SZSE"])

    def test_reload_imports_missing_contracts_for_selected_exchange(self):
        attempted = []
        available = False

        def fetch(endpoint, params):
            exchange = params["markets"]
            attempted.append(exchange)
            if exchange != "SSE" or not available:
                raise CatalogUnavailable
            return [{
                "ExchangeID": "SSE", "ProductID": "ETF_O", "InstrumentID": "10011490",
                "InstrumentName": "500ETF购12月7500", "ProductClass": "2",
                "DeliveryYear": 2026, "DeliveryMonth": 12, "ExpireDate": "2026-12-23",
                "UnderlyingInstrID": "510500", "VolumeMultiple": 10000,
                "OptionsType": "1", "StrikePrice": 7.5,
            }]

        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            with TestClient(create_app(database, Replay(), catalog=ContractCatalog(database, fetch))) as client:
                attempted.clear()
                path = "/api/contracts?exchange=SSE&product=510500"
                empty = {"items": [], "unavailable": True}
                self.assertEqual(client.get(path).json(), empty)
                self.assertEqual(attempted, ["SSE"])
                self.assertEqual(client.get(path).json(), empty)
                self.assertEqual(client.post("/api/contracts?exchange=SSE&product=unknown").status_code, 422)
                position = {"exchange": "SSE", "instrument": "10011490", "side": "long",
                            "quantity": 1, "entry_price": "0.1"}
                result = client.post("/api/positions", json=position)
                self.assertEqual(result.status_code, 503)
                self.assertEqual(result.json(), {"detail": "OpenCTP 合约目录暂不可用，请稍后重试"})
                self.assertEqual(attempted, ["SSE"])
                self.assertEqual(client.post(path).json(), empty)

                available = True
                response = client.post(path)
                self.assertEqual(response.status_code, 200)
                result = response.json()
                self.assertFalse(result["unavailable"])
                self.assertEqual(
                    [(item["month"], item["instrument"]) for item in result["items"]],
                    [("2026-12", "10011490")],
                )
                self.assertEqual(client.get(path).json(), result)
                self.assertEqual(client.post(path).json(), result)
                self.assertEqual(client.post("/api/contracts/refresh?exchange=SSE").json(), {"failed": False})
                available = False
                self.assertEqual(client.post(path).json(), {**result, "refresh_failed": True})
                self.assertEqual(attempted, ["SSE"] * 6)

    def test_stale_catalog_refreshes_once_and_preserves_an_existing_holding(self):
        stale_started = Event()
        release = Event()
        calls = []
        old = {
            "ExchangeID": "SHFE", "ProductID": "ag", "InstrumentID": "ag3001",
            "InstrumentName": "ag3001", "ProductClass": "1", "InstLifePhase": "1",
            "DeliveryYear": 2030, "DeliveryMonth": 1, "ExpireDate": "2030-01-15",
            "VolumeMultiple": 15, "PriceTick": 1, "OptionsType": "", "StrikePrice": None,
        }

        def fetch(endpoint, params):
            calls.append(params["markets"])
            if len(calls) == 1:
                return [old]
            stale_started.set()
            if not release.wait(5):
                raise CatalogUnavailable
            return [{**old, "InstrumentID": "ag3002"}, {**old, "InstrumentID": "ag3003", "InstLifePhase": "3"},
                    {**old, "InstrumentID": "ag2501", "ExpireDate": "2025-01-15"}]

        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            with TestClient(create_app(database, Replay(), catalog=ContractCatalog(database, fetch))) as client:
                self.assertEqual(calls, [])
                path = "/api/contracts?exchange=SHFE&product=ag"
                self.assertEqual(client.get(path).json()["items"][0]["price_tick"], 1)
                position = {"exchange": "SHFE", "instrument": "ag3001", "side": "long",
                            "quantity": 1, "entry_price": "100"}
                holding_id = client.post("/api/positions", json=position).json()["id"]
                with connection(database) as db:
                    db.execute("UPDATE contract_sync SET succeeded_at = ?", (time() - WEEK - 1,))
                self.assertEqual(client.get("/api/dashboard").json()["positions"][0]["instrument"], "ag3001")
                self.assertEqual(calls, ["SHFE"])
                try:
                    result = client.get(path).json()
                    self.assertTrue(result["refreshing"])
                    self.assertEqual([item["instrument"] for item in result["items"]], ["ag3001"])
                    self.assertTrue(stale_started.wait(2))
                    self.assertTrue(client.get(path).json()["refreshing"])
                    self.assertEqual(calls, ["SHFE", "SHFE"])
                finally:
                    release.set()
                fresh = client.get(path + "&wait=true").json()
                self.assertEqual([item["instrument"] for item in fresh["items"]], ["ag3002"])
                self.assertEqual(client.post("/api/positions", json=position).status_code, 422)
                self.assertEqual(client.put(f"/api/positions/{holding_id}", json=position).status_code, 204)

    def test_catalog_refresh_updates_subscriptions_without_a_dashboard_connection(self):
        contract = {
            "ExchangeID": "SHFE", "ProductID": "ag", "InstrumentID": "ag3012C9700",
            "InstrumentName": "ag3012C9700", "ProductClass": "2", "InstLifePhase": "1",
            "DeliveryYear": 2030, "DeliveryMonth": 12, "ExpireDate": "2030-12-15",
            "VolumeMultiple": 15, "PriceTick": 1, "OptionsType": "1", "StrikePrice": 9700,
            "UnderlyingInstrID": "ag3012",
        }
        background_subscription = Event()
        final_fetch_started = Event()
        release_final_fetch = Event()

        class ObservedReplay(Replay):
            def subscribe(self, instruments):
                super().subscribe(instruments)
                if "ag3010" in instruments:
                    background_subscription.set()

        def fetch(_endpoint, _params):
            if contract["UnderlyingInstrID"] == "ag3009":
                final_fetch_started.set()
                if not release_final_fetch.wait(5):
                    raise CatalogUnavailable
            return [contract.copy()]

        replay = ObservedReplay({
            "ag3011": Quote("20261130", "20261130", "14:45:00", 10900, 10899, 10901),
        })
        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            catalog = ContractCatalog(database, fetch)
            with TestClient(create_app(database, replay, catalog=catalog)) as client:
                position = {"exchange": "SHFE", "instrument": contract["InstrumentID"], "side": "long",
                            "quantity": 1, "entry_price": "100"}
                saved = client.post("/api/positions", json=position)
                self.assertEqual(saved.status_code, 201)
                self.assertEqual(replay.instruments, {contract["InstrumentID"], "ag3012"})

                contract["UnderlyingInstrID"] = "ag3011"
                refresh = client.post("/api/contracts/refresh?exchange=SHFE")
                self.assertEqual(refresh.json(), {"failed": False})
                self.assertEqual(replay.instruments, {contract["InstrumentID"], "ag3011"})
                holding = client.get("/api/dashboard").json()["positions"][0]
                self.assertEqual(holding["underlying_quote"]["last"], 10900)

                path = "/api/contracts?exchange=SHFE&product=ag"
                contract["UnderlyingInstrID"] = "ag3010"
                with connection(database) as db:
                    db.execute("UPDATE contract_sync SET succeeded_at = ? WHERE exchange = 'SHFE'", (time() - WEEK - 1,))
                self.assertTrue(client.get(path).json()["refreshing"])
                self.assertTrue(background_subscription.wait(5))
                self.assertEqual(replay.instruments, {contract["InstrumentID"], "ag3010"})

                # 等上一轮刷新完成，再让下一轮目录抓取与最后一笔持仓的删除交错。
                self.assertEqual(client.get(path + "&wait=true").status_code, 200)
                contract["UnderlyingInstrID"] = "ag3009"
                with connection(database) as db:
                    db.execute("UPDATE contract_sync SET succeeded_at = ? WHERE exchange = 'SHFE'", (time() - WEEK - 1,))
                self.assertTrue(client.get(path).json()["refreshing"])
                try:
                    self.assertTrue(final_fetch_started.wait(5))
                    holding_id = saved.json()["id"]
                    self.assertEqual(client.delete(f"/api/positions/{holding_id}").status_code, 204)
                    self.assertEqual(replay.instruments, set())
                finally:
                    release_final_fetch.set()
                result = client.get(path + "&wait=true").json()
                self.assertEqual(result["items"][0]["underlying"], "ag3009")
                self.assertEqual(replay.instruments, set())

    def test_assignment_notional_without_quotes_needs_contract_terms_and_excludes_expired_options(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            with TestClient(create_app(database, Replay({}))) as client:
                added = client.post("/api/positions", json={
                    "exchange": "SHFE", "instrument": "ag2701C9700", "side": "short",
                    "quantity": 2, "entry_price": "100",
                })
                self.assertEqual(added.status_code, 201)
                state = client.get("/api/dashboard").json()
                self.assertEqual(state["summary"]["assignment_notional"], "291000")
                self.assertIsNone(state["summary"]["gross_exposure"])
                group, = state["underlying_greeks"]["groups"]
                self.assertIsNone(group["metrics"]["delta"]["value"])
                self.assertEqual(group["metrics"]["assignment_notional"], {"value": "291000", "covered_count": 1})

                with connection(database) as stored:
                    stored.execute("UPDATE contracts SET strike = NULL WHERE instrument = 'ag2701C9700'")
                state = client.get("/api/dashboard").json()
                self.assertIsNone(state["summary"]["assignment_notional"])
                self.assertEqual(state["summary"]["assignment_covered_count"], 0)
                group, = state["underlying_greeks"]["groups"]
                self.assertEqual(group["metrics"]["assignment_notional"], {"value": None, "covered_count": 0})

                self.market_clock.now.return_value = datetime(2026, 12, 25, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
                state = client.get("/api/dashboard").json()
                self.assertEqual(state["underlying_greeks"]["groups"], [])
                self.assertEqual(state["summary"]["assignment_notional"], "0")
                self.assertEqual(state["summary"]["assignment_count"], 0)

    def test_expiry_switches_to_minutes_on_last_day_without_quotes(self):
        with TemporaryDirectory() as directory:
            with TestClient(create_app(Path(directory) / "account.sqlite3", Replay({}))) as client:
                added = client.post("/api/positions", json={
                    "exchange": "SHFE", "instrument": "ag2701C9700", "side": "long",
                    "quantity": 1, "entry_price": "100",
                })
                self.assertEqual(added.status_code, 201)
                for instant, expected in [
                    ("2026-12-24T23:59:59", (1, None)),
                    ("2026-12-25T00:00:00", (0, 900)),
                    ("2026-12-25T14:59:01", (0, 1)),
                    ("2026-12-25T15:00:00", (0, 0)),
                    ("2026-12-26T10:00:00", (0, None)),
                ]:
                    with self.subTest(instant=instant):
                        self.market_clock.now.return_value = datetime.fromisoformat(instant).replace(
                            tzinfo=ZoneInfo("Asia/Shanghai"))
                        row, = client.get("/api/dashboard").json()["positions"]
                        self.assertEqual((row["days_to_expiry"], row["minutes_to_expiry"]), expected)

    def test_expired_contract_can_only_be_kept_on_its_existing_position(self):
        expiring = {
            "ExchangeID": "SHFE", "ProductID": "ag", "InstrumentID": "ag2611",
            "InstrumentName": "ag2611", "ProductClass": "1", "DeliveryYear": 2026, "DeliveryMonth": 11,
            "ExpireDate": "2026-11-30", "VolumeMultiple": 15, "OptionsType": "", "StrikePrice": None,
        }
        next_month = {**expiring, "InstrumentID": "ag2612", "DeliveryMonth": 12, "ExpireDate": "2026-12-15"}
        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            catalog = ContractCatalog(database, lambda *_: [expiring, next_month])
            with TestClient(create_app(database, Replay(), catalog=catalog)) as client:
                path = "/api/contracts?exchange=SHFE&product=ag"
                self.assertEqual([item["instrument"] for item in client.get(path).json()["items"]], ["ag2611", "ag2612"])
                position = {"exchange": "SHFE", "instrument": " AG2611 ", "side": "long",
                            "quantity": 1, "entry_price": "100"}
                added = client.post("/api/positions", json=position)
                self.assertEqual(added.status_code, 201)
                holding = f"/api/positions/{added.json()['id']}"

                self.catalog_clock.now.return_value = datetime(2026, 12, 1, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
                self.assertEqual([item["instrument"] for item in client.get(path).json()["items"]], ["ag2612"])
                rejected = client.post("/api/positions", json=position)
                self.assertEqual(rejected.status_code, 422)
                self.assertEqual(rejected.json(), {"detail": "合约不存在或已停止交易"})
                self.assertEqual(client.put(holding, json={**position, "quantity": 2}).status_code, 204)
                self.assertEqual(client.put(holding, json={**position, "instrument": "ag2612"}).status_code, 204)
                self.assertEqual(client.put(holding, json=position).status_code, 422)
                current, = client.get("/api/dashboard").json()["positions"]
                self.assertEqual(current["instrument"], "ag2612")

    def test_base_metadata_imports_once_and_failed_manual_refresh_keeps_local_data(self):
        calls = []
        fail_times = False

        def metadata(endpoint, params):
            calls.append(endpoint)
            if endpoint == "markets":
                return [{"ExchangeID": "SHFE", "ExchangeName": "上期所"}]
            if endpoint == "products":
                return [{"ExchangeID": "SHFE", "ProductID": "new", "ProductName": "新品种", "ProductClass": "1"}]
            if fail_times:
                raise CatalogUnavailable
            return [{"ExchangeID": "SSE", "ProductID": "ETF_O", "TimeBegin": "09:30:00", "TimeEnd": "11:30:00"}]

        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            catalog = ContractCatalog(database, metadata_fetch=metadata)
            app = create_app(database, Replay(), catalog=catalog)
            with TestClient(app) as client:
                self.assertEqual(calls, ["markets", "products", "times"])
                self.assertIn({"code": "SHFE", "name": "上期所"}, client.get("/api/contracts/exchanges").json())
                self.assertEqual(client.get("/api/contracts/products?exchange=SHFE").json(),
                                 {"items": [{"code": "new", "name": "新品种"}]})
            calls.clear()
            fail_times = True
            with TestClient(app) as client:
                self.assertEqual(calls, [])
                self.assertEqual(client.post("/api/market-metadata/sync").json(), {"failed": ["times"]})
                self.assertEqual(calls, ["markets", "products", "times"])
                self.assertIn("SSE", catalog.etf_sessions())

    def test_openctp_requests_only_missing_quotes_and_reuses_the_latest_snapshot(self):
        requests = []
        finished = Event()
        now = datetime(2026, 11, 30, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
        spot = Quote("20261130", "20261130", "09:59:59", 2.97, 2.96, 2.98)
        option = Quote("20261130", "20261130", "09:59:58", 0.04, 0.03, 0.05)
        etf = Replay({"510050": spot, "10011428": option})

        def fetch(endpoint, params):
            requests.append((endpoint, params))
            finished.set()
            return [{"ExchangeID": "SSE", "InstrumentID": "10011428", "TradingDay": "2026-11-27",
                     "UpdateTime": "15:00:00", "LastPrice": 0, "ClosePrice": 0.03, "SettlementPrice": 0.02}]

        snapshots = OpenCTPSnapshots(fetch)
        router = MarketRouter(Replay(), etf_live={NANHUA_SOURCE: etf},
                              mode="latest", openctp_snapshots=snapshots)
        positions = [PositionInstruments("SSE", "10011428", "510050")]
        router.replace_subscriptions(positions)
        with patch("dashboard.market_routing.datetime", wraps=datetime) as clock, router.running():
            clock.now.return_value = now
            self.assertEqual(router.snapshot(positions).positions[0].quote, option)
            self.assertEqual(requests, [])
            del etf.quotes["10011428"]
            first = router.snapshot(positions).positions[0]
            self.assertIsNone(first.quote)
            self.assertEqual(first.underlying_quote, spot)
            self.assertTrue(finished.wait(2))
            snapshots.close()  # 等后台请求完成并写入报价缓存。
            result = router.snapshot(positions).positions[0]
            self.assertEqual(result.source, "OpenCTP")
            self.assertEqual((result.quote.last, result.quote.trading_day), (0.03, "20261127"))
            self.assertEqual(result.underlying_source, NANHUA_SOURCE)
            self.assertEqual(requests, [("prices", {"markets": "SSE", "instruments": "10011428"})])
            etf.quotes["10011428"] = option
            self.assertEqual(router.snapshot(positions).positions[0].source, NANHUA_SOURCE)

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

    def test_http_and_websocket_share_the_public_snapshot_for_repeated_contracts(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            with TestClient(create_app(database, Replay())) as client:
                self.assertEqual(client.put("/api/capital", json={"capital": "10000"}).status_code, 204)
                contract = {"exchange": "SHFE", "instrument": "ag2701C9700"}
                long_position = client.post("/api/positions", json={
                    **contract, "side": "long", "quantity": 2, "entry_price": "100",
                })
                short_position = client.post("/api/positions", json={
                    **contract, "side": "short", "quantity": 3, "entry_price": "103",
                })
                self.assertEqual(long_position.status_code, 201)
                self.assertEqual(short_position.status_code, 201)
                with connection(database) as db:
                    db.execute("ALTER TABLE positions ADD COLUMN internal_note TEXT DEFAULT 'private'")

                response = client.get("/api/dashboard")
                self.assertEqual(response.status_code, 200)
                snapshot = response.json()
                with client.websocket_connect("/ws") as websocket:
                    pushed = websocket.receive_json()

                for payload in (snapshot, pushed):
                    for position in payload["positions"]:
                        self.assertNotIn("internal_note", position)
                    self.assertEqual(
                        [(position["id"], position["pnl"]) for position in payload["positions"]],
                        [(long_position.json()["id"], "150"), (short_position.json()["id"], "-90")],
                    )
                    self.assertEqual(payload["summary"]["pnl"], "60")
                    self.assertEqual(payload["summary"]["market_value"], "-1575")
                self.assertEqual(snapshot, pushed)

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
                self.assertEqual(cleared["summary"]["market_value"], "0")
                self.assertIsNone(cleared["capital"])
