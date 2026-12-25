"""All fixtures are local. No brokerage, Tushare or vendor connections."""
import json
import tempfile
import unittest
import zlib
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from stocktopic import board_quotes as board
from stocktopic import radar_sync as radar
from stocktopic.config import Settings
from stocktopic.db import Database
from stocktopic.market_clock import SHANGHAI
from stocktopic.minute_clock import delay, minute_slot, previous_slot
from stocktopic.minute_research import candidate, movement, pulse
from stocktopic.providers.ccw import Client

NOW = datetime(2026, 12, 23, 10, 16, tzinfo=SHANGHAI)
DAY = "20261223"
CODES = ["600001.SH", "600002.SH", "000001.SZ"]


class MinuteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.db = Database(root / "stocks.db", root / "a")
        self.db.initialize()
        self.cfg = Settings("fake", self.db.path, self.db.archive_dir, ccw_api_key="offline",
                            ccw_radar_enabled=True, ccw_overview_enabled=True,
                            board_source="dcag_tcp", board_quotes_enabled=True)
        with self.db.connect() as con:
            con.execute("INSERT INTO trading_calendar VALUES(?,1,'20261222','')", (DAY,))
            for code in CODES:
                con.execute("INSERT INTO stocks(code,name,industry,updated_at) "
                            "VALUES(?, '测试', '机器人', '')",
                            (code,))
            bars = {c: [0, 0, False] for c in CODES}
            con.execute("INSERT INTO sentiment_inputs VALUES('20261222',?, '{}')",
                        (zlib.compress(json.dumps(bars).encode()),))
            for date, code in [("20261221", CODES[1]), ("20261223", CODES[0])]:
                data = {"ladder": [{"code": code, "height": 4}]}
                con.execute("INSERT INTO sentiment_reports VALUES(?, '{}', ?)",
                            (date, json.dumps(data)))
        self.db.upsert_daily_limits("2026-12-23", [
            {"ts_code": c, "up_limit": 11, "down_limit": 9} for c in CODES
        ])
        self.db.upsert_kpl_concept_members([{"trade_date": "20261222", "ts_code": "theme",
                                            "name": "机器人", "con_code": CODES[2]}])
        self.provider = Mock()
        self.provider.call.return_value = []
        self.rows = [{"f12": c[:6], "f13": int(c.endswith("SH")), "f2": 11, "f3": 10,
                      "f18": 10, "f8": 9, "f6": 500, "f21": 1e9, "f62": 1e6, "f22": 0}
                     for c in CODES]
        self.rows[2].update(f2=9, f3=-10)
        self.pool = [{"代码": c[:6], "涨停原因": "机器人"} for c in CODES[:2]]

    def test_session_and_alignment(self):
        start = NOW.replace(hour=0, minute=0)
        slots = [minute_slot(start+timedelta(minutes=i)) for i in range(1440)]
        self.assertEqual(len(set(slots) - {None}), 240)
        self.assertFalse(any(slots[690:780]))
        self.assertFalse(any(slots[900:]))
        self.assertIsNone(previous_slot(DAY, "13:00"))
        self.assertEqual(previous_slot(DAY, "10:16"), "10:15")
        self.assertEqual(delay(NOW, NOW+timedelta(seconds=41)), 19)
        self.assertLess(delay(NOW, NOW+timedelta(seconds=70)), 1)

    def test_two_workers_both_orders_and_minute_gaps(self):
        with (patch.object(Client, "pool", return_value=(self.pool, None)) as pool,
              patch.object(radar, "sample") as sample,
              patch.object(board, "MIN_COUNT", 3),
              patch.object(board, "tcp_pages", return_value=[self.rows]) as fetch):
            radar.tick(self.db, self.provider, self.cfg, NOW)
            board.tick(self.db, self.cfg, NOW)
            board.tick(self.db, self.cfg, NOW.replace(second=45))
            radar.tick(self.db, self.provider, self.cfg, NOW.replace(second=45))
            self.assertEqual((pool.call_count, fetch.call_count, sample.call_count), (0, 1, 1))
            first, pair = self.snap(NOW)
            self.assertEqual(first["state"], "unverified")
            self.assertEqual(first["snapshot"]["motion"]["state"], "baseline")
            self.assertEqual(pair["shared"], 2)
            self.assertEqual(pair["leaders"][0]["code"], CODES[1])
            self.assertIsNone(pair["leaders"][1]["gene"])
            self.assertEqual(pair["history_days"], 1)
            self.assertEqual(pair["themes"][0]["size"], 3)
            self.assertFalse(pair["date_verified"])
            next_time = NOW + timedelta(minutes=1)
            self.rows[2].update(f2=10.5, f3=5, f6=999)
            board.tick(self.db, self.cfg, next_time)
            radar.tick(self.db, self.provider, self.cfg, next_time)
            self.assertEqual((pool.call_count, fetch.call_count, sample.call_count), (0, 2, 2))
            self.assertEqual(self.provider.call.call_count, 2)
            second, pair = self.snap(next_time)
            self.assertEqual(pair["slot"], "10:17")
            self.assertEqual(pair["themes"][0]["spread"], 1)
            self.assertEqual(pair["themes"][0]["delta"], 0)
            self.assertEqual(second["snapshot"]["motion"]["amount_up"], 1)
            self.assertGreater(second["snapshot"]["pulse_delta"], 0)
            self.assertIsNone(self.snap(next_time + timedelta(seconds=121))[1])
            for i in [2, 3]:
                when = NOW+timedelta(minutes=i)
                radar.tick(self.db, self.provider, self.cfg, when)
                board.tick(self.db, self.cfg, when)
            frozen, pair = self.snap(when)
            self.assertEqual(frozen["state"], "suspect")
            self.assertIsNone(frozen["snapshot"]["pulse"])
            self.assertIsNone(pair)
            later = NOW+timedelta(minutes=5)
            board.tick(self.db, self.cfg, later)
            self.assertEqual(self.snap(later)[0]["snapshot"]["motion"]["state"], "baseline")
            for when in [NOW.replace(hour=12), NOW.replace(hour=15), NOW+timedelta(days=1)]:
                board.tick(self.db, self.cfg, when)
            self.assertEqual(fetch.call_count, 5)

    def snap(self, when):
        b = board.read(self.db, self.cfg, when)
        r = radar.read(self.db, self.cfg, now=when)
        return b, board.read_pair(self.db, self.cfg, b, r, when)

    def test_divergence_pauses_candidates(self):
        with (patch.object(Client, "pool", return_value=(self.pool[:1], None)),
              patch.object(radar, "sample"), patch.object(board, "MIN_COUNT", 3),
              patch.object(board, "tcp_pages", return_value=[self.rows])):
            board.tick(self.db, self.cfg, NOW)
            radar.tick(self.db, self.provider, self.cfg, NOW)
            with self.db.connect() as con:
                con.execute("UPDATE radar_snapshots SET payload=json_set(payload,"
                            "'$.pool_codes',json_array(?))", (CODES[0],))
            with board.closing(board.open_cache(self.db, self.cfg)) as cache, cache:
                cache.execute("DELETE FROM minute_pairs")
            board.pair_minute(self.db, self.cfg, DAY, "10:16")
            _, pair = self.snap(NOW)
            self.assertEqual(pair["paused"], "divergence")
            self.assertFalse(pair["leaders"])

    def test_missing_limits_and_regression(self):
        row = {"price": 1, "amount": 5, "change_percent": 3}
        self.assertEqual(movement({"a": row}, {"a": dict(row, amount=7)}, {})["state"],
                         "regressed")
        stats = dict(up=1, bounded=0, opened=None, touched=None, limit_up=None, limit_down=None)
        pulse({"a": row}, stats, {}, {})
        self.assertIsNone(stats["pulse"])
        self.assertIsNone(stats["failed_rate"])
        self.assertIsNone(candidate({"verified": True, "height": 1}, row, 4))
