import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from dashboard.app import create_app
from dashboard.catalog import CatalogUnavailable, ContractCatalog
from dashboard.market import Quote


class Replay:
    def __init__(self, quotes=None):
        self.instruments = set()
        self.quotes = quotes if quotes is not None else {
            "ag2701C9700": Quote("20261126", "20261127", "18:03:28", 99, 104, 106),
            "ag2701": Quote("20261126", "20261127", "18:03:28", 11000, 10999, 11001),
        }

    def start(self):
        pass

    def close(self):
        pass

    def subscribe(self, instruments):
        self.instruments = instruments

    def snapshot(self):
        return "connected", {code: self.quotes[code] for code in self.instruments}


class DashboardTest(unittest.TestCase):
    def test_total_leverage_sums_absolute_delta_exposure_and_uses_estimated_equity(self):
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
        def fetch(endpoint, params):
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
            app = create_app(Path(directory) / "account.sqlite3", Replay(quotes), catalog=ContractCatalog(fetch))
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
        def fetch(endpoint, params):
            return [{
                "ExchangeID": "SHFE", "ProductID": "ag_o", "InstrumentID": "ag2701C9800",
                "InstrumentName": "ag2701C9800", "ProductClass": "2",
                "DeliveryYear": 2026, "DeliveryMonth": 12, "ExpireDate": "2026-12-25",
                "UnderlyingInstrID": "ag2701", "VolumeMultiple": 15,
                "OptionsType": "1", "StrikePrice": 9800,
            }]

        with TemporaryDirectory() as directory:
            database = Path(directory) / "account.sqlite3"
            with TestClient(create_app(database, Replay(), catalog=ContractCatalog(fetch))) as client:
                response = client.get("/api/contracts?exchange=SHFE&product=ag_o").json()
                months = {item["instrument"]: item["month"] for item in response["items"]}
                self.assertEqual(months, {"ag2701C9700": "2027-01", "ag2701C9800": "2027-01"})

    def test_index_underlying_quote_is_available_only_in_latest_mode(self):
        def fetch(endpoint, params):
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
                app = create_app(Path(directory) / "account.sqlite3", Replay(quotes),
                                 catalog=ContractCatalog(fetch), quote_mode=mode)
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

    def test_catalog_selection_and_saved_contract_work_without_openctp_after_restart(self):
        def fetch(endpoint, params):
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
            ]

        def unavailable(endpoint, params):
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
                database, Replay(), catalog=ContractCatalog(fetch), etf_market=Replay(etf_quotes),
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
                database, Replay(), catalog=ContractCatalog(unavailable), etf_market=Replay(etf_quotes),
            )) as client:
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
                self.assertTrue(contracts["unavailable"])
                self.assertEqual(contracts["items"][0]["instrument"], "10011428")
                position["quantity"] = 2
                self.assertEqual(client.put(f"/api/positions/{position_id}", json=position).status_code, 204)

    def test_invalid_contract_and_missing_quote(self):
        class NoQuoteReplay(Replay):
            def snapshot(self):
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
