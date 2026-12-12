import unittest
from dataclasses import replace
from datetime import date, datetime, time
from fastapi.testclient import TestClient
from math import erf, sqrt
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import Mock, patch

from dashboard.app import create_app
from dashboard.catalog import CHINA, Contract, ContractCatalog
from dashboard.database import connection
from dashboard.greeks import PricingInputs, american_futures_greeks, european_greeks, pricing_inputs
from dashboard.market import Quote
from dashboard.market_routing import NANHUA_SOURCE, MarketRouter, PositionInstruments
from dashboard.snapshots import INDEX_QUOTE_MARKET, OpenCTPSnapshots, SnapshotBatch
from test_dashboard import Replay

DAY = date(2026, 11, 30)
OPTION = "10011428"
SPOT = "510050"
CONTRACT = {
    "ExchangeID": "SSE", "InstrumentID": OPTION, "InstrumentName": "50ETF购12月2950",
    "ProductID": "ETF_O", "ProductClass": "2", "VolumeMultiple": 10000, "PriceTick": 0.0001,
    "OptionsType": "1", "StrikePrice": 2.95, "ExpireDate": "2026-12-23",
    "UnderlyingInstrID": SPOT, "DeliveryYear": 2026, "DeliveryMonth": 12, "InstLifePhase": "1",
}


class GreeksTest(unittest.TestCase):
    def test_known_black_scholes_call_and_put(self):
        call = european_greeks(100, 100, 1, 0.05, 10.450583572185565, "1")
        put = european_greeks(100, 100, 1, 0.05, 5.573526022256971, "2")
        self.assertAlmostEqual(call.iv, 0.2)
        self.assertAlmostEqual(put.iv, 0.2)
        self.assertAlmostEqual(call.delta, 0.6368306511756191)
        self.assertAlmostEqual(put.delta, -0.3631693488243809)
        self.assertAlmostEqual(call.gamma, 0.0187620173458469)
        self.assertAlmostEqual(call.theta, -6.414027546438197 / 365)
        self.assertAlmostEqual(call.vega, 37.52403469169379 / 100)
        self.assertIsNone(european_greeks(100, 100, 1, 0.05, 101, "1"))
        self.assertIsNone(european_greeks(100, 100, 0, 0.05, 1, "2"))

    def test_american_futures_tree_matches_black_76_when_early_exercise_has_no_advantage(self):
        years, volatility = 0.5, 0.3
        # 利率为零时提前行权没有额外收益，可用 Black-76 的平值价格交叉验算。
        black_76 = 100 * erf(volatility * sqrt(years) / (2 * sqrt(2)))
        for kind, delta_sign in (("1", 1), ("2", -1)):
            result = american_futures_greeks(100, 100, years, 0, black_76, kind)
            self.assertAlmostEqual(result.iv, volatility, delta=0.001)
            self.assertGreater(result.delta * delta_sign, 0)
            self.assertGreater(result.gamma, 0)
            self.assertGreater(result.vega, 0)
            self.assertLess(result.theta, 0)
        self.assertIsNone(american_futures_greeks(110, 100, 0.5, 0.012, 10, "1"))

    def test_silver_uses_corresponding_futures_close_and_drops_stale_greeks_at_night(self):
        option, future = "ag2701C9700", "ag2701"

        def fetch_prices(endpoint, params):
            return [
                {"ExchangeID": "SHFE", "InstrumentID": code, "TradingDay": "2026-11-30",
                 "UpdateTime": "15:19:04", "LastPrice": close, "ClosePrice": close}
                for code, close in ((option, 1177), (future, 10532))
                if code in params["instruments"].split(",")
            ]

        old = Quote("20261130", "20261130", "15:00:00", 1100, None, None)
        futures = Replay({option: old, future: replace(old, last=10500)})
        with TemporaryDirectory() as directory, patch("dashboard.market_routing.datetime", wraps=datetime) as clock:
            day_end = datetime.combine(DAY, time(17), CHINA)
            clock.now.return_value = day_end
            reference = self.enterContext(patch("dashboard.catalog.datetime", wraps=datetime))
            reference.now.return_value = day_end
            database = Path(directory) / "account.sqlite3"
            app = create_app(database, futures, quote_mode="latest",
                             openctp_snapshots=OpenCTPSnapshots(fetch_prices),
                             local_greeks=True)
            with TestClient(app) as client:
                self.assertEqual(client.post("/api/positions", json={
                    "exchange": "SHFE", "instrument": option, "side": "long", "quantity": 1, "entry_price": "1100",
                }).status_code, 201)
                deadline = monotonic() + 3
                while True:
                    state = client.get("/api/dashboard").json()
                    row, = state["positions"]
                    if row["greeks_quality"] or monotonic() >= deadline:
                        break
                    sleep(0.01)
                self.assertEqual(row["quote_source"], "OpenCTP")
                self.assertEqual(row["underlying_quote"]["last"], 10532)
                self.assertAlmostEqual(row["quote"]["iv"], 0.6481, delta=0.001)
                expected_exposure = row["quote"]["delta"] * 10532 * 15
                self.assertAlmostEqual(float(state["summary"]["gross_exposure"]), expected_exposure)
                # 开启夜盘后，白银的收盘 Greeks 不应出现在缺实时报价的盘中页面。
                clock.now.return_value = datetime.combine(DAY, time(21, 30), CHINA)
                during_night, = client.get("/api/dashboard").json()["positions"]
                self.assertIsNone(during_night["quote"]["delta"])

    def test_new_futures_product_uses_local_trading_hours_without_a_product_rule(self):
        now = datetime(2026, 11, 30, 14, 56, tzinfo=CHINA)
        option = PositionInstruments("DCE", "test-call", "test-future", "test_option")
        quotes = {
            ("DCE", option.instrument): Quote("20261130", "20261130", "15:00:00", 2, None, None, close=2),
            ("DCE", option.underlying): Quote("20261130", "20261130", "15:00:00", 100, None, None, close=100),
        }

        class Snapshots:
            def get(self, requested):
                return SnapshotBatch("connected", {key: quotes[key] for key in requested})

        router = MarketRouter(Replay({}), mode="latest", openctp_snapshots=Snapshots(), local_greeks=True,
                              futures_sessions=lambda *_: [(time(9), time(14, 55))])
        with patch("dashboard.market_routing.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            result, = router.snapshot([option]).positions
            self.assertEqual(result.source, "OpenCTP")
            self.assertEqual(result.greeks_inputs, PricingInputs(now.replace(minute=55), 2, 100))
            self.assertEqual(result.pricing_model, "美式二叉树估算")

    def test_mixed_markets_share_one_openctp_request_and_route_each_position_in_order(self):
        now = datetime(2026, 11, 30, 14, 56, tzinfo=CHINA)
        index = PositionInstruments("CFFEX", "IO2612-C-4000", "000300", "IO")
        silver = PositionInstruments("SHFE", "ag2701C9700", "ag2701", "ag_o")
        live = PositionInstruments("SSE", OPTION, SPOT)
        missing = replace(live, instrument="10011429")
        trading_future = PositionInstruments("SHFE", "cu2701", "", "cu")
        closed_future = PositionInstruments("SHFE", "ag2701", "", "ag")
        positions = [index, missing, silver, live, missing, trading_future, closed_future]

        close = Quote("20261130", "20261130", "14:55:00", 100, None, None, close=100)
        sina_option = replace(close, last=98, close=None)
        sina_index = replace(close, last=4000, close=None)
        futures = Replay({
            index.instrument: sina_option, index.underlying: sina_index,
            trading_future.instrument: sina_option, closed_future.instrument: sina_option,
        })
        option_tick = Quote("20261130", "20261130", "14:56:00", 0.04, 0.03, 0.05)
        spot_tick = replace(option_tick, last=None, bid=2.95, ask=2.97)
        etf_live = Replay({live.instrument: option_tick, live.underlying: spot_tick})
        etf_sina = Replay()
        snapshot_quotes = {
            (index.exchange, index.instrument): close,
            (silver.exchange, silver.instrument): close,
            (silver.exchange, silver.underlying): replace(close, last=10000, close=10000),
            (missing.exchange, missing.instrument): replace(close, last=0.03, close=0.03),
        }
        snapshots = Mock()
        snapshots.get.side_effect = lambda keys: SnapshotBatch(
            "connected", {key: snapshot_quotes[key] for key in keys if key in snapshot_quotes},
        )
        router = MarketRouter(
            futures, etf=etf_sina, etf_live={NANHUA_SOURCE: etf_live}, mode="latest",
            openctp_snapshots=snapshots, local_greeks=True,
            futures_sessions=lambda _, product: [(time(9), time(15) if product == "cu" else time(14, 55))],
        )
        router.replace_subscriptions(iter(positions))
        self.assertEqual(etf_sina.instruments, set())
        with patch("dashboard.market_routing.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            result = router.snapshot(iter(positions))

        closed_at = now.replace(minute=55)
        requested = {
            key: None if key[0] == "SSE" else closed_at
            for key in snapshot_quotes.keys() | {(INDEX_QUOTE_MARKET, index.underlying)}
        }
        snapshots.get.assert_called_once_with(requested)
        self.assertEqual([feed.source for feed in result.feeds], ["新浪财经 / OpenCTP", f"{NANHUA_SOURCE} / OpenCTP"])
        self.assertEqual(result.primary, result.feeds[0])
        index_row, missing_row, silver_row, live_row, duplicate, trading_row, closed_row = result.positions
        self.assertEqual(duplicate, missing_row)
        self.assertEqual((index_row.source, index_row.quote, index_row.underlying_quote),
                         ("OpenCTP", close, None))
        self.assertIsNone(index_row.greeks_inputs)
        self.assertEqual((trading_row.source, trading_row.quote), ("新浪财经", sina_option))
        self.assertEqual((closed_row.source, closed_row.quote.last), ("OpenCTP", 10000))
        self.assertEqual((missing_row.source, missing_row.underlying_source), ("OpenCTP", NANHUA_SOURCE))
        self.assertEqual(missing_row.greeks_inputs, PricingInputs(now, 0.03, 2.96, "estimated"))
        self.assertEqual((silver_row.source, silver_row.underlying_source), ("OpenCTP", "OpenCTP"))
        self.assertEqual(silver_row.greeks_inputs, PricingInputs(now.replace(minute=55), 100, 10000))
        self.assertEqual(live_row.greeks_inputs, PricingInputs(now, 0.04, 2.96, "live"))

    def test_old_index_series_resolves_to_the_index_from_the_catalog(self):
        calls = []

        def fetch(endpoint, params):
            calls.append((endpoint, params))
            return [{"ExchangeID": "CSI", "ProductClass": "i", "InstrumentID": "000300",
                     "InstrumentName": "沪深300指数"}]

        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            catalog = ContractCatalog(database, fetch)
            catalog.initialize()
            try:
                catalog._import_exchange("CFFEX", [
                    Contract("CFFEX", "IO", "IO2612-C-4000", "沪深300认购", "2026-12", "2026-12-18",
                             "IO2612", 100, "1", 4000),
                ])
            finally:
                catalog.close()
            market = Replay({})
            app = create_app(database, market, catalog=catalog, local_greeks=True,
                             quote_mode="latest")
            reference = self.enterContext(patch("dashboard.catalog.datetime", wraps=datetime))
            reference.now.return_value = datetime(2026, 11, 30, 10, tzinfo=CHINA)
            with TestClient(app) as client:
                result = client.post("/api/positions", json={
                    "exchange": "CFFEX", "instrument": "IO2612-C-4000", "side": "long",
                    "quantity": 1, "entry_price": "100",
                })
                self.assertEqual(result.status_code, 201)
                self.assertEqual(market.instruments, {"IO2612-C-4000", "000300"})
                self.assertEqual(calls, [("instruments", {"types": "index", "areas": "cn"})])

            with connection(database) as db:
                db.execute("UPDATE contracts SET underlying = 'IO2612' WHERE instrument = 'IO2612-C-4000'")
            with TestClient(app) as client:
                holding, = client.get("/api/dashboard").json()["positions"]
                self.assertEqual(holding["underlying"], "000300")
                self.assertEqual(market.instruments, {"IO2612-C-4000", "000300"})
                self.assertEqual(calls, [("instruments", {"types": "index", "areas": "cn"})] * 2)

    def test_index_option_and_index_close_can_come_from_different_exchanges(self):
        option = "IO2612-C-4000"
        code = "000300"
        requests = []
        now = datetime(2026, 11, 30, 17, tzinfo=CHINA)

        def fetch(endpoint, params):
            requests.append(params)
            return [
                {"ExchangeID": exchange, "ProductClass": kind, "InstrumentID": instrument,
                 "TradingDay": "2026-11-30", "UpdateTime": "15:00:00", "ClosePrice": close}
                for exchange, kind, instrument, close in (
                    ("CFFEX", "2", option, 98), ("CSI", "i", code, 4062.65), ("SZSE", "8", code, 100),
                )
            ]

        snapshots = OpenCTPSnapshots(fetch)
        router = MarketRouter(Replay({}), mode="latest", openctp_snapshots=snapshots, local_greeks=True)
        positions = [PositionInstruments("CFFEX", option, code, "IO")]
        with patch("dashboard.market_routing.datetime", wraps=datetime) as clock, router.running():
            clock.now.return_value = now
            deadline = monotonic() + 3
            while True:
                result, = router.snapshot(positions).positions
                if result.greeks_inputs or monotonic() >= deadline:
                    break
                sleep(0.01)
            self.assertEqual(requests, [{"instruments": f"{code},{option}"}])
            self.assertEqual(result.source, "OpenCTP")
            self.assertEqual(result.greeks_inputs, PricingInputs(now.replace(hour=15), 98, 4062.65))
            self.assertEqual(result.pricing_model, "Black-Scholes")

    def test_replay_requires_timed_quotes_from_the_same_replay_period(self):
        now = datetime(2026, 11, 30, 16, tzinfo=CHINA)
        option = Quote("20261127", "20261127", "10:10:00", 0.455, None, None)
        spot = Quote("20261127", "20261127", "10:10:02", 6.595, None, None)
        settings = {"same_live_session": False, "closing_snapshot": False}
        prices = pricing_inputs(option, spot, "replay", now, **settings)
        self.assertEqual(prices, PricingInputs(datetime(2026, 11, 27, 10, 10, 2, tzinfo=CHINA), 0.455, 6.595, "replay"))
        for invalid in (replace(option, time="00:00:00"), replace(option, time="10:09:00")):
            self.assertIsNone(pricing_inputs(invalid, spot, "replay", now, **settings))

    def test_etf_uses_unlimited_snapshot_age_only_for_the_missing_side(self):
        now = datetime(2026, 11, 30, 10, 0, 2, tzinfo=CHINA)
        position = PositionInstruments("SSE", OPTION, SPOT)
        old = Quote("20261001", "20261001", "", 0.045, None, None)
        tick = Quote("20261130", "20261130", "10:00:00", 2.97, None, None)
        feed = Replay({SPOT: tick})
        snapshots = Mock()
        snapshots.get.return_value = SnapshotBatch("connected", {("SSE", OPTION): old})
        router = MarketRouter(Replay(), etf=Replay(), etf_live={NANHUA_SOURCE: feed},
                              mode="latest", local_greeks=True, openctp_snapshots=snapshots)
        with patch("dashboard.market_routing.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            router.replace_subscriptions([position, position])
            result = router.snapshot([position, position])
            snapshots.get.assert_called_once_with({("SSE", OPTION): None})
            self.assertEqual(result.feeds[1].source, f"{NANHUA_SOURCE} / OpenCTP")
            expected = PricingInputs(now.replace(second=0), 0.045, 2.97, "estimated")
            self.assertEqual([row.greeks_inputs for row in result.positions], [expected, expected])
            feed.quotes = {OPTION: replace(tick, last=0.045)}
            snapshots.get.return_value = SnapshotBatch("connected", {("SSE", SPOT): replace(old, last=2.97)})
            self.assertEqual(router.snapshot([position]).positions[0].greeks_inputs, expected)
            feed.quotes.clear()
            prices = {("SSE", OPTION): old, ("SSE", SPOT): tick}
            snapshots.get.return_value = SnapshotBatch("connected", prices)
            self.assertIsNone(router.snapshot([position]).positions[0].greeks_inputs)
            prices["SSE", SPOT] = replace(old, last=2.97)
            self.assertEqual(router.snapshot([position]).positions[0].greeks_inputs.quality, "snapshot")

    def test_manual_rate_survives_migration_restart_and_capital_updates(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            with connection(database) as db:
                db.execute("CREATE TABLE account(id INTEGER PRIMARY KEY, capital TEXT)")
                db.execute("INSERT INTO account VALUES (1, '5000')")
            app = create_app(database, Replay())
            with TestClient(app) as client:
                state = client.get("/api/dashboard").json()
                self.assertEqual((state["capital"], state["annual_rate_percent"]), ("5000", "1.5"))
                for rate in ("NaN", "101", "0.00001"):
                    self.assertEqual(client.put("/api/capital", json={
                        "capital": None, "annual_rate_percent": rate,
                    }).status_code, 422)
                self.assertEqual(client.put("/api/capital", json={
                    "capital": None, "annual_rate_percent": 0,
                }).status_code, 204)
                client.put("/api/capital", json={"capital": "10000"})
            with TestClient(app) as client:
                state = client.get("/api/dashboard").json()
                self.assertEqual((state["capital"], state["annual_rate_percent"]), ("10000", "0"))

    def test_dashboard_uses_local_realtime_and_closing_greeks(self):
        sina = Replay()
        futures = Replay()
        option = Quote("20261130", "20261130", "14:40:00", 0.04, 0.044, 0.046,
                       received_at=datetime(2026, 11, 30, 14, 41, 20, tzinfo=CHINA))
        spot = Quote("20261130", "20261130", "14:41:21", None, 2.96, 2.98)
        market = Replay({OPTION: option, SPOT: spot})
        price_requests = []
        closing_prices = False

        def fetch_prices(endpoint, params):
            price_requests.append(params["instruments"])
            return [
                {"InstrumentID": code, "ExchangeID": "SSE", "TradingDay": "2026-11-30",
                 "UpdateTime": "15:50:02" if closing_prices else "14:41:00",
                 "LastPrice": last, "ClosePrice": close if closing_prices else 0}
                for code, last, close in ((OPTION, 0.04, 0.0445), (SPOT, 2.96, 2.971))
                if code in params["instruments"].split(",")
            ]

        instant = datetime(2026, 11, 30, 14, 41, 22, tzinfo=CHINA)
        reference = self.enterContext(patch("dashboard.catalog.datetime", wraps=datetime))
        reference.now.return_value = instant
        with TemporaryDirectory() as directory, patch("dashboard.market_routing.datetime", wraps=datetime) as clock:
            clock.now.return_value = instant
            database = Path(directory) / "account.sqlite3"
            app = create_app(
                database, futures, catalog=ContractCatalog(database, lambda *_: [CONTRACT]),
                etf_market=sina, etf_live={NANHUA_SOURCE: market}, quote_mode="latest",
                openctp_snapshots=OpenCTPSnapshots(fetch_prices), local_greeks=True,
            )
            with TestClient(app) as client:
                self.assertEqual(client.put("/api/capital", json={
                    "capital": "100000", "annual_rate_percent": "1.2",
                }).status_code, 204)
                result = client.post("/api/positions", json={
                    "exchange": "SSE", "instrument": OPTION, "side": "short", "quantity": 1, "entry_price": "0.4",
                })
                self.assertEqual(result.status_code, 201)
                self.assertEqual(sina.instruments, set())
                self.assertEqual(market.instruments, {OPTION, SPOT})

                deadline = monotonic() + 3
                while True:
                    state = client.get("/api/dashboard").json()
                    row, = state["positions"]
                    if row["greeks_quality"] or monotonic() >= deadline:
                        break
                    sleep(0.01)
                self.assertEqual(row["quote_source"], NANHUA_SOURCE)
                self.assertEqual(row["quote"]["time"], "14:41:20")
                self.assertEqual(row["greeks_quality"], "live")
                years = (datetime(2026, 12, 23, 15, tzinfo=CHINA) - datetime(2026, 11, 30, 14, 41, 21, tzinfo=CHINA)).total_seconds() / (365 * 86400)
                expected = european_greeks(2.97, 2.95, years, 0.012, 0.045, "1")
                self.assertAlmostEqual(row["quote"]["iv"], expected.iv)
                group, = state["underlying_greeks"]["groups"]
                self.assertEqual((group["exchange"], group["code"]), ("SSE", SPOT))
                expected_exposures = {
                    "delta": -expected.delta,
                    "gamma": -expected.gamma,
                    "theta": -10000 * expected.theta,
                    "vega": -10000 * expected.vega,
                    "strike_delta": -2.95 * expected.delta * 10000,
                }
                for field, value in expected_exposures.items():
                    exposure = group["metrics"][field]
                    self.assertEqual(exposure["covered_count"], 1)
                    self.assertAlmostEqual(float(exposure["value"]), value)
                self.assertAlmostEqual(float(state["summary"]["gross_exposure"]), abs(expected.delta) * 2.97 * 10000)

                client.put("/api/capital", json={"capital": "100000", "annual_rate_percent": 0})
                updated = client.get("/api/dashboard").json()["positions"][0]
                self.assertAlmostEqual(updated["quote"]["iv"], european_greeks(2.97, 2.95, years, 0, 0.045, "1").iv)
                client.put("/api/capital", json={"capital": "100000", "annual_rate_percent": "1.2"})
                market.quotes[SPOT] = replace(spot, received_at=datetime(2026, 11, 30, 14, 40, tzinfo=CHINA))
                deadline = monotonic() + 3
                while True:
                    row, = client.get("/api/dashboard").json()["positions"]
                    if row["underlying_source"] == "OpenCTP" or monotonic() >= deadline:
                        break
                    sleep(0.01)
                self.assertEqual(row["underlying_source"], "OpenCTP")
                self.assertIsNone(row["underlying_quote"]["close"])
                self.assertEqual(row["greeks_quality"], "estimated")
                self.assertIsNotNone(row["quote"]["delta"])
                state = client.get("/api/dashboard").json()
                self.assertTrue(state["summary"]["has_estimates"])
                self.assertIsNotNone(state["summary"]["gross_leverage"])
                self.assertTrue(state["underlying_greeks"]["groups"][0]["has_estimates"])
                self.assertEqual(state["market"]["feeds"][1]["source"], f"{NANHUA_SOURCE} / OpenCTP")
                self.assertEqual(price_requests, [SPOT])

                closing_prices = True
                clock.now.return_value = datetime(2026, 11, 30, 16, 0, tzinfo=CHINA)
                deadline = monotonic() + 3
                while True:
                    row, = client.get("/api/dashboard").json()["positions"]
                    if (row["quote"] and row["quote"]["close"]) or monotonic() >= deadline:
                        break
                    sleep(0.01)
                self.assertEqual(row["quote_source"], "OpenCTP")
                self.assertEqual(price_requests, [SPOT, f"{OPTION},{SPOT}"])
                close = european_greeks(2.971, 2.95, 23 / 365, 0.012, 0.0445, "1")
                self.assertAlmostEqual(row["quote"]["iv"], close.iv)
