import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from dashboard.app import create_app
from dashboard.market import Quote


class Replay:
    def __init__(self):
        self.instruments = set()

    def start(self):
        pass

    def close(self):
        pass

    def subscribe(self, instruments):
        self.instruments = instruments

    def snapshot(self):
        quotes = {
            "ag2701C9700": Quote("20261126", "20261127", "18:03:28", 99, 104, 106),
            "ag2701": Quote("20261126", "20261127", "18:03:28", 11000, 10999, 11001),
        }
        return "connected", {code: quotes[code] for code in self.instruments}


class DashboardTest(unittest.TestCase):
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
