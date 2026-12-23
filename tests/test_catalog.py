import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from dashboard.app import create_app
from dashboard.catalog import CHINA, ContractCatalog, GreeksUnderlying
from dashboard.database import connection
from test_dashboard import Replay


def option(underlying, exchange="SHFE", product="ag_o"):
    return {"exchange": exchange, "product": product, "underlying": underlying, "option_type": "1"}


def add_future(db, code, product, *, exchange="SHFE", imported=1, kind="", listed=1):
    db.execute("""
        INSERT INTO contracts (exchange, instrument, product, name, month, expiry, underlying,
                               multiplier, option_type, catalog_imported, listed)
        VALUES (?, ?, ?, '', '', '', '', 1, ?, ?, ?)
    """, (exchange, code, product, kind, imported, listed))


class CatalogGreeksTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "account.sqlite3"
        self.catalog = ContractCatalog(self.path)
        self.catalog.initialize()
        self.addCleanup(self.catalog.close)
        self.db = self.enterContext(connection(self.path))

    def test_exact_case_then_imported_then_code_within_same_exchange(self):
        # 使用未知前缀，避免品种前缀回退掩盖合约匹配错误。
        add_future(self.db, "xx2701", "ag", imported=0, listed=0)
        add_future(self.db, "XX2701", "au")
        add_future(self.db, "Xx2702", "cu", imported=0)
        add_future(self.db, "xX2702", "ag")
        add_future(self.db, "XX2703", "au")
        add_future(self.db, "xx2703", "cu")
        add_future(self.db, "xx2704", "au", kind="1")
        add_future(self.db, "xx2704", "cu", exchange="INE")
        rows = [option(code) for code in ("xx2701", "XX2701", "xx2702", "xX2703", "xx2704")]
        silver = GreeksUnderlying("SHFE", "AG", "白银")
        gold = GreeksUnderlying("SHFE", "AU", "黄金")
        self.assertEqual(self.catalog.greeks_underlyings(self.db, rows), [silver, gold, silver, gold, None])

    def test_fallback_validates_product_and_month_and_preserves_duplicate_order(self):
        rows = [option(code) for code in ("ag2701", "ag2713", "AG702", "unknown2703", "ag2701")]
        silver = GreeksUnderlying("SHFE", "AG", "白银")
        self.assertEqual(self.catalog.greeks_underlyings(self.db, rows), [silver, None, silver, None, silver])

    def test_old_catalog_uses_only_futures_metadata_from_the_same_exchange(self):
        products = [
            {"ExchangeID": exchange, "ProductID": code, "ProductClass": kind, "ProductName": "新品种"}
            for exchange, code, kind in (("SHFE", "New", "1"), ("INE", "zz", "1"), ("SHFE", "xy", "2"))
        ]
        self.db.execute("INSERT INTO market_metadata VALUES ('products', ?)", (json.dumps(products),))
        rows = [option("new2701"), option("zz2701"), option("xy2701")]
        self.assertEqual(self.catalog.greeks_underlyings(self.db, rows), [
            GreeksUnderlying("SHFE", "NEW", "新品种"), None, None,
        ])

    def test_stock_and_index_options_need_no_futures_lookup(self):
        rows = [option("510050", "SSE", "ETF_O"), option("000300", "CFFEX", "IO"),
                option("51005", "SSE", "ETF_O"), option("IF2701", "CFFEX", "IO"),
                {**option("ag2701"), "option_type": ""}]
        sql = []
        self.db.set_trace_callback(sql.append)
        self.assertEqual(self.catalog.greeks_underlyings(self.db, rows), [
            GreeksUnderlying("SSE", "510050", "上证50ETF"),
            GreeksUnderlying("CFFEX", "000300", "沪深300"), None, None, None,
        ])
        self.assertFalse(any("FROM contracts" in query or "JOIN contracts" in query for query in sql))

    def test_one_lookup_for_many_positions_and_unique_months(self):
        rows = [option("ag2701")] * 1000 + [option("ag2702")] * 1000
        sql = []
        self.db.set_trace_callback(sql.append)
        result = self.catalog.greeks_underlyings(self.db, rows)
        self.assertEqual(len(result), len(rows))
        self.assertEqual(set(result), {GreeksUnderlying("SHFE", "AG", "白银")})
        self.assertEqual(len(sql), 2)
        lookup, = [query for query in sql if "contracts" in query]
        self.assertEqual(lookup.count("ag2701"), 1)
        self.assertEqual(lookup.count("ag2702"), 1)


class CatalogReadConsistencyTest(unittest.TestCase):
    def test_refresh_between_position_read_and_identification_affects_only_next_snapshot(self):
        clock = self.enterContext(patch("dashboard.market_routing.datetime", wraps=datetime))
        clock.now.return_value = datetime(2026, 11, 30, 10, tzinfo=CHINA)
        directory = self.enterContext(TemporaryDirectory())
        path = Path(directory) / "account.sqlite3"
        # WAL 仅用于本测试，让第二个连接能在读事务中途提交目录更新。
        with connection(path) as db:
            db.execute("PRAGMA journal_mode=WAL")

        class RefreshingCatalog(ContractCatalog):
            refreshed = False

            def greeks_underlyings(self, database, contracts):
                if not self.refreshed:
                    with connection(path) as writer:
                        writer.execute("UPDATE contracts SET product = 'au' WHERE instrument = 'ag2701'")
                        products = [{"ExchangeID": "SHFE", "ProductID": code,
                                     "ProductClass": "1", "ProductName": "新版" + name}
                                    for code, name in (("ag", "白银"), ("au", "黄金"))]
                        writer.execute("INSERT INTO market_metadata VALUES ('products', ?)", (json.dumps(products),))
                    self.refreshed = True
                return super().greeks_underlyings(database, contracts)

        with TestClient(create_app(path, Replay(), catalog=RefreshingCatalog(path))) as client:
            with connection(path) as db:
                add_future(db, "ag2701", "ag")
                db.execute("""INSERT INTO positions (exchange, instrument, side, quantity, entry_price)
                              VALUES ('SHFE', 'ag2701C9700', 'long', 1, '100')""")
            for expected in (("AG", "白银"), ("AU", "新版黄金")):
                group, = client.get("/api/dashboard").json()["underlying_greeks"]["groups"]
                self.assertEqual((group["code"], group["name"]), expected)
