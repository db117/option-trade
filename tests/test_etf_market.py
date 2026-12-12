import unittest
from dataclasses import replace
from datetime import datetime
from unittest.mock import patch

from dashboard.catalog import CHINA
from dashboard.etf_market import EtfSelection
from dashboard.market import Quote
from dashboard.market_routing import FOUNDER_SOURCE, NANHUA_SOURCE, MarketRouter, PositionInstruments
from dashboard.snapshots import OpenCTPSnapshots, SnapshotBatch
from test_dashboard import Replay

NOW = datetime(2026, 11, 30, 10, 0, 0, tzinfo=CHINA)
TICK = Quote("20261130", "20261130", "09:59:58", 2.95, None, None)
OPTION = PositionInstruments("SSE", "10011428", "510050")
SPOT = PositionInstruments("SSE", "510050", "")
KEY = ("SSE", OPTION.instrument)
UNDERLYING = ("SSE", SPOT.instrument)


class EtfMarketTest(unittest.TestCase):
    def test_shared_spot_and_three_sources_follow_priority(self):
        second = replace(OPTION, instrument="10011429")
        primary = Replay({SPOT.instrument: replace(TICK, last=None, bid=2.94, ask=2.96),
                          OPTION.instrument: replace(TICK, time="09:59:29")})
        backup = Replay({SPOT.instrument: TICK, OPTION.instrument: TICK})
        for feed in (primary, backup):
            feed.subscribe(set(feed.quotes))
        selection = EtfSelection.choose(
            [second, OPTION, SPOT, OPTION], NOW, {}, {NANHUA_SOURCE: primary, FOUNDER_SOURCE: backup},
            True, "OpenCTP",
        )
        key = ("SSE", second.instrument)
        self.assertEqual(selection.requests, {key: None})
        prices = {key: TICK}
        result = selection.resolve(prices)
        prices.clear()
        self.assertEqual(result.sources, (NANHUA_SOURCE, FOUNDER_SOURCE, "OpenCTP"))
        self.assertEqual(result.status, "connected")
        self.assertEqual(result.mode, "live")
        self.assertEqual(result.quotes[UNDERLYING].source, NANHUA_SOURCE)
        self.assertEqual(result.quotes[KEY].source, FOUNDER_SOURCE)
        self.assertTrue(result.quotes[KEY].live)
        self.assertFalse(result.quotes[key].live)
        self.assertEqual(result.quotes[key].quote, TICK)
        with self.assertRaises(TypeError):
            result.quotes[key] = result.quotes[KEY]

    def test_coverage_is_independent_of_other_markets_and_greeks(self):
        selection = EtfSelection.choose([OPTION], NOW, {}, {}, True, "OpenCTP")
        other = ("SHFE", "ag2701")
        for quotes, pending, expected in [
            ({other: TICK}, {KEY}, "connecting"),
            ({}, {other}, "no_quotes"),
            ({KEY: replace(TICK, last=None)}, set(), "no_quotes"),
            ({KEY: TICK}, {UNDERLYING}, "partial"),
            ({KEY: TICK, UNDERLYING: replace(TICK, trading_day="20261127")}, set(), "connected"),
        ]:
            with self.subTest(status=expected):
                result = selection.resolve(quotes, frozenset(pending))
                self.assertEqual(result.status, expected)
                self.assertEqual(result.sources, ("OpenCTP",) if expected in {"partial", "connected"} else ())
        empty = EtfSelection.choose([], NOW, {}, {}, True, "OpenCTP").resolve({})
        self.assertEqual((empty.status, empty.sources), ("idle", ()))

    def test_first_fetch_is_per_code_and_retry_is_not_first_fetch(self):
        other = ("SHFE", "ag2701")

        def fetch(endpoint, params):
            if params["instruments"] == "ag2701":
                return [{"ExchangeID": "SHFE", "InstrumentID": "ag2701",
                         "TradingDay": "2026-11-30", "LastPrice": 100}]
            return []

        cache = OpenCTPSnapshots(fetch)

        def request(keys):
            cache.start()
            try:
                return cache.get(dict.fromkeys(keys))
            finally:
                cache.close()

        with patch("dashboard.snapshots.monotonic", return_value=100) as clock:
            self.assertEqual(request([other]).initial, {other})
            mixed = request([other, KEY])
            self.assertIn(other, mixed.quotes)
            self.assertEqual(mixed.initial, {KEY})
            clock.return_value = 161
            self.assertEqual(request([KEY]).initial, set())

    def test_router_keeps_missing_source_empty_and_rejects_mismatched_greeks_dates(self):
        class Snapshots:
            batch = SnapshotBatch("connected", {}, frozenset({KEY}))

            def get(self, requested):
                return self.batch

        cache = Snapshots()
        router = MarketRouter(Replay(), etf=Replay(), mode="latest", openctp_snapshots=cache, local_greeks=True)
        with patch("dashboard.market_routing.datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            state = router.snapshot([OPTION])
            self.assertEqual((state.feeds[1].source, state.feeds[1].status), ("", "connecting"))
            self.assertIsNone(state.positions[0].source)
            cache.batch = SnapshotBatch("connected", {UNDERLYING: TICK}, frozenset({KEY}))
            state = router.snapshot([OPTION, SPOT])
            self.assertEqual((state.feeds[1].source, state.feeds[1].status), ("OpenCTP", "partial"))
            self.assertIsNone(state.positions[0].source)
            self.assertEqual(state.positions[0].underlying_source, state.positions[1].source)
            cache.batch = SnapshotBatch("connected", {KEY: TICK, UNDERLYING: replace(TICK, trading_day="20261127")})
            state = router.snapshot([OPTION])
            self.assertEqual(state.feeds[1].status, "connected")
            self.assertIsNone(state.positions[0].greeks_inputs)
