"""Use local summaries only. Never contact a market data provider."""
import json
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from stocktopic.api import create_app
from stocktopic.board_quotes import open_cache, trim_cache
from stocktopic.config import Settings
from stocktopic.db import Database
from stocktopic.market_clock import SHANGHAI
from stocktopic.mood_comparison import observation, parse_mood, read_comparison, summarize

NOW = datetime(2026, 12, 23, 10, 20, tzinfo=SHANGHAI)
DAY = "20261223"


def fixture(slot, local, raw, day=DAY):
    at = datetime.fromisoformat(day + "T" + slot).replace(tzinfo=SHANGHAI)
    board = dict(started=at.isoformat(), finished=(at+timedelta(seconds=42)).isoformat(),
                 pulse=local, state="ok", source="dcag_tcp", accepted=3048)
    ccw = dict(captured=at.isoformat(), timestamp=at.isoformat(), mood=raw)
    return board, ccw


def point(slot, local, raw, day=DAY):
    return observation(day, slot, *fixture(slot, local, raw, day))


class MoodTests(unittest.TestCase):
    def test_values(self):
        for value, expected in [(0, (0, "number")), ("-12.50分", (-12.5, "points")),
                                ("43 ％", (43, "percent")), ("--", (None, "missing")),
                                ("分歧 40", (None, "label")), ("NaN", (None, "missing"))]:
            self.assertEqual(parse_mood(value), expected)

    def test_no_gap_or_spurious_direction(self):
        rows = [point("10:00", 0, "0"), point("10:01", 20, "10"),
                point("10:02", 22, "8"), point("10:03", 22, "0"),
                point("10:04", 10, "0%"), point("10:05", 50, "修复"),
                point("10:06", 60, "修复"), point("10:07", 10, "5"),
                point("10:08", None, "8"), point("10:09", 5, "4"),
                point("11:29", 70, "40"), point("13:00", 75, "43"),
                point("13:01", 78, "45", "20261224")]
        r = summarize(rows)
        self.assertEqual((r["same"], r["opposite"], r["flat"], r["moves"]), (1, 1, 1, 2))
        self.assertEqual(r["agreement"], 50)
        self.assertEqual(r["by_label"], [{"label": "修复", "count": 2, "local_mean": 55}])
        self.assertEqual(r["days"], 2)
        self.assertEqual(r["local"], 1)
        self.assertEqual(r["paired"], len(rows) - 1)
        self.assertIsNone(summarize([point("10:00", 50, "冰点")])["agreement"])

    def test_time_basis(self):
        b, v = fixture("10:03", 42, "15")
        v["timestamp"] = "2026-12-23T02:02:55Z"
        self.assertEqual(observation(DAY, "10:03", b, v)["reason"], "source_lag")
        v["timestamp"] = "2026-12-23T02:03:55Z"
        self.assertIsNone(observation(DAY, "10:03", b, v)["reason"])
        v["timestamp"] = None
        self.assertEqual(summarize([observation(DAY, "10:03", b, v)])["no_stamp"], 1)
        late = "2026-12-23T10:04:00+08:00"
        self.assertEqual(observation(DAY, "10:03", b, dict(v, received_at=late))["reason"], "late")
        self.assertEqual(observation(DAY, "10:03", dict(b, finished=late), v)["reason"], "late")

    def test_backfill_retention_and_authenticated_api(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            db = Database(path/"test.sqlite3", path/"archive")
            db.initialize()
            cfg = Settings("test", db.path, db.archive_dir, app_api_token="secret",
                           ccw_api_key="private-test", board_quotes_enabled=True,
                           ccw_radar_enabled=True, ccw_overview_enabled=True,
                           board_source="dcag_tcp")
            with closing(open_cache(db, cfg)) as cache, cache, db.connect() as con:
                for offset in range(62):
                    day = (NOW - timedelta(days=offset)).strftime("%Y%m%d")
                    con.execute("INSERT INTO trading_calendar VALUES(?,1,'','')", (day,))
                    b, v = fixture("10:00", 42, "0", day)
                    cache.execute("INSERT INTO scans VALUES(?,?,?,?)",
                                  (day, "10:00", json.dumps(b), b"not read"))
                    con.execute("INSERT INTO ccw_observations VALUES(?,?,?,?)",
                                (day, "10:00", "scqx", json.dumps(v)))
                trim_cache(cache)
                counts = cache.execute("SELECT count(*),count(payload) FROM scans").fetchone()
                self.assertEqual(tuple(counts), (60, 3))
            r = read_comparison(db, cfg, now=NOW)
            self.assertEqual((r["days"], r["paired"]), (20, 20))
            self.assertNotIn("rows", r)
            client = TestClient(create_app(cfg))
            url = "/api/v1/sentiment/comparison"
            self.assertEqual(client.get(url).status_code, 401)
            client.headers.update({"Authorization": "Bearer secret"})
            with patch("stocktopic.market_clock.MarketClock.china_now", return_value=NOW):
                self.assertEqual(client.get(url+"?days=61").status_code, 422)
                result = client.get(url+"?days=60")
                self.assertEqual(len(result.json()["rows"]), 60)
                self.assertNotIn("private-test", result.text)
                report = client.get("/api/v1/sentiment").json()
                self.assertEqual(report["comparison"]["latest"]["raw"], "0")
                self.assertNotIn("comparison", client.get("/api/v1/sentiment?day="+DAY).json())
