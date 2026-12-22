import json
import tempfile
import unittest
import zlib
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from stocktopic.api import create_app
from stocktopic.config import Settings
from stocktopic.db import Database
from stocktopic.providers.ccw import CCWError, Client, checked, table_rows
from stocktopic.radar import discover, hot_snapshot
from stocktopic.radar_sync import read, tick
from stocktopic.sentiment_sync import Incomplete, load_inputs

DAY = "20261222"
NOW = datetime(2026, 12, 22, 10, 1)
CODES = ["600001.SH", "600002.SH", "600003.SH", "000001.SZ"]
ROWS = [{"代码": c[:6], "名称": "测试", "涨停原因": "人形机器人＋机器人", "连板": "5天3板",
         "涨停时间": "09:4" + str(i)} for i, c in enumerate(CODES)]


class RadarTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = Database(root / "test.db", root / "archive")
        self.db.initialize()
        self.cfg = Settings("test", self.db.path, self.db.archive_dir, ccw_api_key="fake-only",
                            ccw_radar_enabled=True, app_api_token="auth")
        self.client = Client(self.cfg, self.db)
        self.provider = Mock()
        self.provider.call.return_value = []
        with self.db.connect() as con:
            con.executemany("INSERT INTO stocks(code,name,industry,updated_at) VALUES(?,?,?,?)",
                            [(c, "示例", "机器人", "") for c in CODES])
            con.executemany("INSERT INTO trading_calendar VALUES(?,1,?,'')", [
                (DAY, "20261221"), ("20261221", "20261218"), ("20261218", "20261217"),
            ])
            for day, n in [("20261221", 1), ("20261218", 0)]:
                bars = {code: [0, n if i == 1 else 0, False] for i, code in enumerate(CODES)}
                con.execute("INSERT INTO sentiment_inputs VALUES(?,?,'{}')",
                            (day, zlib.compress(json.dumps(bars).encode())))

    def test_envelope_and_source_only(self):
        body = {"status_msg": "success", "data": {"date": "2026-12-22",
                "columns": ["代码"], "rows": [["600001"]]}}
        self.assertEqual(table_rows(checked(body, "clszt", DAY, NOW)), [{"代码": "600001"}])
        self.assertEqual(table_rows({"tables": {"pool": {"rows": ROWS}}}), ROWS)
        with self.assertRaisesRegex(CCWError, "adapter_required"):
            table_rows({"rows": [], "source_url": "secret", "python_example": "ignored"})
        with self.assertRaisesRegex(CCWError, "provider_error"):
            checked({"status_msg": "fake-only", "status_code": 0}, "clszt")
        for invalid in [{"stale": True}, {"date": "2026-12-21"},
                        {"source_date": "2026-12-21"}, {"updated_at": "2026-12-22 09:25:00"}]:
            with self.assertRaises(CCWError):
                checked(dict(body, data={**body["data"], **invalid}), "clszt", DAY, NOW)

    def test_no_daily_cap_and_no_http(self):
        with self.assertRaisesRegex(CCWError, "https_required"):
            Client(replace(self.cfg, ccw_base_url="http://invalid"), self.db).get("rx", {})
        self.assertNotIn("fake-only", repr(self.cfg))
        with patch("urllib.request.build_opener") as factory:
            opener = factory.return_value
            opened = opener.open.return_value.__enter__.return_value
            body = {"status_msg": "success", "data": {"date": "2026-12-22", "rows": ROWS}}
            opened.read.return_value = json.dumps(body).encode()
            client = self.client
            with self.db.connect() as con:
                con.execute("INSERT INTO ccw_usage(day,calls) VALUES(?,180)", ("2026-12-22",))
            with patch("stocktopic.providers.ccw.MarketClock.china_now", return_value=NOW):
                self.assertEqual(client.pool(DAY, NOW)[0], ROWS)
                client.pool(DAY, NOW)
            req = opener.open.call_args.args[0]
            self.assertTrue(req.full_url.endswith("/clszt/?mode=realtime"))
            self.assertNotIn("fake-only", req.full_url)
            self.assertEqual(req.get_header("X-api-key"), "fake-only")
            self.assertEqual(opener.open.call_count, 2)
            self.assertEqual(read(self.db, self.cfg, now=NOW)["calls"], 182)

    def test_market_first(self):
        invalid = [{"代码": "300001"}, {"代码": "688001"}, {"代码": "600002", "名称": "*ST某"}]
        data = discover(self.db, DAY, {"clszt": ROWS + ROWS + invalid}, {}, "10:01:00")
        self.assertEqual(data["pool_size"], 4)
        theme, = data["themes"]
        self.assertEqual((theme["name"], theme["phase"], theme["count"]), ("机器人", "待验证", 4))
        self.assertEqual(theme["members"][0]["code"], CODES[1])
        self.assertEqual(theme["height"], 2)
        self.assertTrue(theme["members"][0]["verified"])
        with self.db.connect() as con:
            con.execute("DELETE FROM sentiment_inputs WHERE day='20261221'")
        info = discover(self.db, DAY, {"clszt": ROWS[:3]}, {}, "10:01:00")["themes"][0]
        self.assertIsNone(info["height"])
        self.assertEqual(info["phase"], "早期观察")

    def test_heat_no_future_or_stale_ranks(self):
        heat = [{"ts_code": c, "trade_date": DAY, "rank_time": t, "rank": i+1}
                for i, (c, t) in enumerate(zip(CODES, ["09:00", "10:00", "11:00", ""],
                                               strict=True))]
        self.assertEqual(hot_snapshot(heat, DAY, "10:01:00"), ({CODES[1]: 2}, "10:00:00"))

    def test_slot_idempotent_and_preserves_prior(self):
        with patch.object(Client, "pool", return_value=(ROWS, NOW.isoformat())) as pool:
            tick(self.db, self.provider, self.cfg, NOW)
            tick(self.db, self.provider, self.cfg, NOW)
            pool.assert_called_once()
            self.assertEqual(read(self.db, self.cfg, now=NOW)["state"], "live")
            pool.side_effect = CCWError("stale")
            later = NOW + timedelta(minutes=5)
            tick(self.db, self.provider, self.cfg, later)
            report = read(self.db, self.cfg, now=later)
            self.assertEqual(report["state"], "stale")
            self.assertFalse(report["job"]["ok"])
            self.assertEqual(report["snapshot"]["pool_size"], 4)
            tick(self.db, self.provider, self.cfg, NOW.replace(hour=12))
            self.assertEqual(pool.call_count, 2)

    def test_close_no_ccw_or_rt_k(self):
        cfg = replace(self.cfg, ccw_api_key="")
        self.provider.call.side_effect = [
            [{"ts_code": c, "trade_date": DAY} for c in CODES], RuntimeError("no heat"),
        ]
        with patch.object(Client, "pool") as pool:
            tick(self.db, self.provider, cfg, NOW.replace(hour=17))
            pool.assert_not_called()
        result = read(self.db, cfg, now=NOW.replace(hour=17))
        self.assertEqual(result["state"], "close")
        self.assertEqual(result["snapshot"]["themes"][0]["phase"], "关联待核实")
        self.assertEqual([c.args[0] for c in self.provider.call.call_args_list],
                         ["limit_list_d", "ths_hot"])

    def test_fallback_rx_keeps_original_checks(self):
        self.provider.call.side_effect = lambda api, *_: (
            [{"ts_code": "600000.SH", "trade_date": DAY}] if api == "stock_st" else []
        )
        self.provider.sentiment_daily.return_value = []
        codes = [*range(600000, 602000), *range(603000, 603100)]
        self.provider.sentiment_limits.return_value = [
            {"ts_code": f"{i}.SH", "trade_date": DAY, "up_limit": 11,
             "down_limit": 9, "pre_close": 10} for i in codes
        ]
        raw = [{"stock_code": str(i), "trade_date": "2026-12-22", "close_price": "11",
                "high_price": "11", "volume": 100} for i in codes]
        with patch.object(self.client, "get", return_value={"rows": raw}):
            bars, quality = load_inputs(self.db, self.provider, DAY, [], backup=self.client)
            self.assertEqual(quality["source"], "ccw.rx+tushare.stk_limit")
            self.assertEqual(len(bars), 2099)
            self.assertNotIn("600000.SH", bars)
            raw.pop()
            raw[0]["trade_date"] = "2026-12-21"
            with self.assertRaises(Incomplete):
                load_inputs(self.db, self.provider, DAY, [], backup=self.client)

    def test_without_key_heat_is_not_a_limit_pool(self):
        cfg = replace(self.cfg, ccw_api_key="")
        rows = [{"ts_code": c, "trade_date": DAY, "rank_time": "10:00", "rank": i+1,
                 "concept": '["机器人","人形机器人"]'} for i, c in enumerate(CODES)]
        self.provider.call.side_effect = [rows, [], []]
        tick(self.db, self.provider, cfg, NOW)
        tick(self.db, self.provider, cfg, NOW + timedelta(minutes=2))
        r = read(self.db, cfg, now=NOW)
        self.assertEqual(r["heat"]["groups"][0]["count"], 4)
        self.assertEqual(r["heat"]["time"], "10:00:00")
        self.assertNotIn("ranks", r["heat"])
        self.assertTrue(r["snapshot"] is None or r["snapshot"]["day"] != DAY)
        self.assertFalse(read(self.db, cfg, now=NOW + timedelta(days=1))["heat"])
        self.assertEqual(sum(c.args[1].get("trade_date") == DAY
                             for c in self.provider.call.call_args_list), 1)

    def test_invalid_secondary_does_not_discard_primary(self):
        data = discover(self.db, DAY, {
            "limit_list_d": [{"ts_code": c, "trade_date": DAY} for c in CODES],
            "clszt": [dict(ROWS[0], trade_date="20261221")],
        }, {}, "17:00:00")
        self.assertEqual(data["rejected"], ["clszt"])
        self.assertEqual(data["pool_size"], 4)
        self.assertEqual(data["matched"], 0)

    def test_trade_days_and_gaps(self):
        dates = ["2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23"]
        with patch.object(self.client, "get", return_value={"dates": dates}):
            self.assertEqual(self.client.calendar(NOW.date(), 3), ["20261218", "20261221", DAY])
            dates[0] = "2026-11-18"
            with self.assertRaisesRegex(CCWError, "incomplete_calendar"):
                self.client.calendar(NOW.date(), 3)

    def test_private(self):
        client = TestClient(create_app(self.cfg))
        self.assertEqual(client.get("/api/v1/radar").status_code, 401)
        client.headers.update({"Authorization": "Bearer auth"})
        response = client.get("/api/v1/radar")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("fake-only", response.text)
        self.assertEqual(response.json()["state"], "waiting")
