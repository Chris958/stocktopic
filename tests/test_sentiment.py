import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from stocktopic.api import create_app
from stocktopic.config import Settings
from stocktopic.db import Database
from stocktopic.sentiment import classify, measure, percentile
from stocktopic.sentiment_sync import (
    DEPTH,
    Incomplete,
    audit,
    clean,
    cutoff,
    load_inputs,
    read_overview,
    read_report,
    rebuild,
    status,
    sync,
    trading_days,
)


class CycleTests(unittest.TestCase):
    def test_different_cohorts(self):
        daily = [
            [0, 0, 0, 0, 0],
            [1, 1, 1, 0, 1],
            [1, 1, 1, 0, 0],
            [1, 0, 1, 1, 1],
            [-1, 0, 1, 1, 1],
        ]
        prior, broken, history = {}, {}, []
        for i, flags in enumerate(daily):
            rows = {c: [flag * 10, flag, flag == 1] for c, flag in enumerate(flags)}
            if i == 4:
                rows[1] = [2, 0, True]
            stats, details, prior, broken = measure(i, rows, prior, broken, history)
            history.append(stats)
        self.assertEqual(stats["highest"], 4)
        self.assertEqual(stats["all_promotion"], 75)
        self.assertEqual(stats["promotion"], 50)
        self.assertEqual(stats["first"], 100)
        self.assertIsNone(stats["second"])
        self.assertEqual(stats["breaks"], 1)
        self.assertEqual(stats["broken_pct"], 2)
        self.assertEqual(stats["severe_rate"], 50)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(details["broken"][0]["code"], 1)
        self.assertEqual(prior[4], 2)  # Three boards in four days only has a two-day run.

    def test_unknown_and_unavailable(self):
        stats, _, prior, _ = measure("t", {"a": [10, 1, True]}, {"b": 3}, {}, [])
        self.assertIsNone(stats["highest"])
        self.assertIsNone(prior["a"])
        self.assertEqual(stats["prior_unavailable"], 1)
        self.assertIsNone(stats["promotion"])
        self.assertIsNone(stats["r"])
        next_day, *_ = measure("t+1", {"a": [10, 1, True]}, prior, {}, [])
        self.assertEqual(next_day["all_promotion"], 100)
        self.assertEqual(next_day["prior_unknown"], 1)
        self.assertIsNone(next_day["promotion"])

    def test_score_and_turn(self):
        self.assertEqual(percentile(1, [1] * 20), 50)
        self.assertIsNone(percentile(0, [3] * 19 + [None]))
        self.assertEqual(classify(40, 10, -9), ("修复", "向上拐点"))
        self.assertEqual(classify(40, -10, 9), ("退潮", "向下拐点"))
        rows = {"a": [10, 1, True], "b": [3, 0, False]}
        baseline = dict(advance_rate=10, median_pct=1, down_limit_rate=1,
                        relay_pct=1, promotion=10, severe_rate=10, broken_pct=1)
        stats, *_ = measure(0, rows, {"a": 3, "b": 0}, {"b": 2}, [baseline] * 60)
        self.assertEqual((stats["b"], stats["r"], stats["composite"]), (100, 100, 100))
        stats, *_ = measure(0, rows, {}, {}, [baseline] * 60)
        self.assertEqual(stats["b"], 100)
        self.assertIsNone(stats["composite"])

    def test_legacy_config_does_not_opt_in(self):
        with patch.dict(os.environ, {"TUSHARE_RT_K_ENABLED": "true"}, clear=True), \
                patch("stocktopic.config.load_dotenv"):
            self.assertFalse(Settings.from_env(False).tushare_rt_k_enabled)
            os.environ["STOCKTOPIC_RT_K_OPT_IN"] = "true"
            self.assertTrue(Settings.from_env(False).tushare_rt_k_enabled)

    def test_cutoff_and_missing_calendar(self):
        self.assertEqual(cutoff(datetime(2026, 12, 21, 16, 9)), date(2026, 12, 20))
        self.assertEqual(cutoff(datetime(2026, 12, 21, 16, 10)), date(2026, 12, 21))
        with self.assertRaises(Incomplete):
            trading_days(FakeProvider(short=True), date(2026, 12, 21))


class FakeProvider:
    def __init__(self, short=False):
        self.short = short
        self.calls = []

    def trade_calendar(self, start, end):
        days = [date.fromisoformat(start) + timedelta(days=i) for i in range(560)]
        return [{"cal_date": d.strftime("%Y%m%d"), "is_open": int(d.weekday() < 5)}
                for d in days[int(self.short):]]

    def sentiment_retiring(self, start, end):
        return [{"ts_code": "600003.SH", "name": "测试退", "start_date": start}]

    def call(self, api, params, fields):
        self.calls.append(api)
        day = params["trade_date"]
        if api == "stock_st":
            return [dict(ts_code="600001.SH", trade_date=day)]
        if api == "suspend_d":
            return [dict(ts_code="600002.SH", trade_date=day, suspend_type="S")]
        raise AssertionError(api)

    def sentiment_daily(self, day):
        return [dict(ts_code=f"{600000 + i}.SH", trade_date=day, close=11, high=11,
                     pre_close=10, vol=1) for i in range(1000)] + [
            dict(ts_code=f"{i:06d}.SZ", trade_date=day, close=10, high=10,
                 pre_close=10, vol=1) for i in range(1, 1100)
        ] + [dict(ts_code="300001.SZ", trade_date=day)]

    def sentiment_limits(self, day):
        return [dict(ts_code=b["ts_code"], trade_date=day, up_limit=11, down_limit=9)
                for b in self.sentiment_daily(day)]


class SyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = Database(self.root / "db", self.root / "archive")
        self.db.initialize()
        self.provider = FakeProvider()
        self.now = datetime(2026, 12, 21, 17)

    def test_scope(self):
        day = "20261221"
        rows, quality = load_inputs(
            self.db, self.provider, day, self.provider.sentiment_retiring(day, day)
        )
        self.assertEqual(len(rows), 2096)
        for code in ("600001.SH", "600002.SH", "600003.SH", "300001.SZ"):
            self.assertNotIn(code, rows)
        self.assertEqual(quality["coverage"], 100)
        with self.assertRaises(Incomplete):
            clean({}, {}, set())

    def test_resume_gap_and_atomic_history(self):
        db, p = self.db, self.provider
        days = trading_days(p, self.now.date())
        gap = days[-2]
        seen = []

        def load(db, provider, day, names):
            seen.append(day)
            if day == gap and seen.count(day) == 1:
                raise Incomplete("缺数")
            flag = int(day >= gap)
            return {"600001.SH": [flag * 10, flag, bool(flag)]}, {}

        with patch("stocktopic.sentiment_sync.load_inputs", load):
            self.assertFalse(sync(db, p, self.now, delay=0))
            data = read_report(db)
            self.assertEqual(len(data["history"]), 250)
            home = read_overview(db)
            self.assertEqual(home["selected"], data["selected"])
            self.assertEqual(len(home["trend"]), 20)
            self.assertEqual(home["trend"][-2], {"day": gap, "r": None})
            self.assertNotIn("detail", home)
            self.assertEqual(data["history"][-2], {"day": gap})
            self.assertIsNone(data["selected"]["highest"])
            self.assertTrue(sync(db, p, self.now, delay=0))
            self.assertTrue(sync(db, p, self.now, delay=0))
        self.assertEqual(len(seen), DEPTH + 1)
        self.assertEqual(read_report(db)["selected"]["highest"], 2)
        self.assertEqual(audit(db)["sentiment_inputs"]["days"], DEPTH)
        self.assertEqual(status(db)["done"], DEPTH)
        self.assertEqual(audit(db)["stock_daily_bars"]["days"], 0)
        rebuild(db, days)
        self.assertEqual(read_report(db, gap)["selected"]["highest"], 1)

    def test_provider_failure_does_not_leak_or_starve_older_days(self):
        from stocktopic.providers.tushare import TushareError

        seen = []

        def fail(db, provider, day, names):
            seen.append(day)
            raise TushareError(401, "private-message")

        with patch("stocktopic.sentiment_sync.load_inputs", fail):
            for _ in range(2):
                self.assertFalse(sync(self.db, self.provider, self.now, delay=0))
        self.assertEqual(len(set(seen)), 6)
        self.assertNotIn("private-message", str(read_report(self.db)))

    def test_private_read_only_api(self):
        app = create_app(Settings(tushare_token="test", db_path=self.db.path,
                                  archive_dir=self.db.archive_dir, app_api_token="secret"))
        client = TestClient(app)
        url = "/api/v1/sentiment"
        self.assertEqual(client.get(url).status_code, 401)
        self.assertEqual(client.get(url + "/overview").status_code, 401)
        page = client.get("/sentiment")
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="sentimentOverview"', page.text)
        self.assertIn("no-store", page.headers["cache-control"])
        client.headers.update({"Authorization": "Bearer secret"})
        self.assertEqual(client.get(url).json()["history"], [])
        self.assertIsNone(client.get(url + "/overview").json()["selected"])
        self.assertEqual(client.get(url + "?day=abc").status_code, 422)
        self.assertEqual(status(self.db), {})
