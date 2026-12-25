import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from stocktopic import board_quotes as b
from stocktopic.api import create_app
from stocktopic.config import Settings
from stocktopic.db import Database
from stocktopic.market_clock import SHANGHAI
from stocktopic.providers import board as em
from stocktopic.providers.ccw import CCWError

NOW = datetime(2026, 12, 22, 10, 0, 20, tzinfo=SHANGHAI)
DAY = "20261222"


def sample(index, now=NOW, **overrides):
    row = {"f12": f"{600000 + index:06}", "f13": 1, "f14": "示例",
           "f2": 11, "f3": 10, "f6": 123, "f8": 0, "f15": 11, "f18": 10,
           "f21": 1e9, "f124": int(now.timestamp())}
    return {**row, **overrides}


class BoardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "test.sqlite3", Path(tmp.name) / "archive")
        self.db.initialize()
        self.cfg = Settings("test", self.db.path, self.db.archive_dir, app_api_token="xyz",
                            board_quotes_enabled=True, ccw_api_key="dont-forward",
                            ccw_radar_enabled=True)
        with self.db.connect() as con:
            con.execute("INSERT INTO trading_calendar VALUES(?,1,'20261221','')", (DAY,))
            con.executemany("INSERT INTO stocks(code,name,updated_at) VALUES(?, '示例', '')",
                            [(f"{600000+i}.SH",) for i in range(4)])
        self.rows = [sample(i) for i in range(4)]
        self.rows[0].update(f2=9, f3=-10)
        self.rows[1].update(f2=10, f3=0)
        self.limits = {f"{600000+i}.SH": (11, 9) for i in range(4)}
        self.minimum = patch.object(b, "MIN_COUNT", 3)
        self.minimum.start()
        self.addCleanup(self.minimum.stop)

    def test_off_session_missing_calendar_and_disabled_do_nothing(self):
        with patch.object(b, "profile") as descriptor, patch.object(b, "pages") as fetch:
            for hour, minute in [(9, 16), (11, 31), (12, 30), (15, 1), (17, 0)]:
                b.tick(self.db, self.cfg, NOW.replace(hour=hour, minute=minute))
            b.tick(self.db, self.cfg, NOW + timedelta(days=1))
            b.tick(self.db, replace(self.cfg, board_quotes_enabled=False), NOW)
            fetch.assert_not_called()
            descriptor.assert_not_called()
            self.assertFalse(b.cache_path(self.db).exists())

    def test_mapping_checks(self):
        code = "600000.SH"
        q = em.quote(sample(0, f62="-", f22=0, f124=NOW.timestamp()*1000), code, "股票", NOW)
        self.assertEqual(q["speed_percent"], 0)
        self.assertIsNone(q["net_inflow"])
        self.assertEqual(q["float_market_value"], 1e9)
        self.assertEqual(em.identity(sample(0, f12="000001", f13=0)), "000001.SZ")
        for field in ({"f2": "-"}, {"f14": "*ST某"}, {"f3": 3}, {"f18": "NaN"},
                      {"f124": NOW.timestamp()-601}, {"f124": NOW.timestamp()+61},
                      {"f124": None}):
            self.assertIsNone(em.quote(sample(0, **field), code, "股票", NOW))
        self.assertIsNone(em.quote(sample(0), "300001.SZ", "股票", NOW))

    def test_only_pinned_https_and_no_vendor_code_or_secrets(self):
        config = {"source_url": "http://127.0.0.1/secret", "python_example": "raise Exception()"}
        self.assertEqual(em.route(em.describe(config)), "eastmoney_https")
        self.assertNotIn("secret", str(em.describe(config)))
        self.assertEqual(em.describe({"tcp": "hidden"})["form"], "tcp")
        plan = em.describe({"source_url": em.ENDPOINT + "?X-API-Key=dont-forward"})
        self.assertEqual(em.route(plan), "dcag_clist_https")
        with patch.object(em, "opener") as factory:
            call = factory.return_value.open
            body = {"rc": 0, "data": {"diff": self.rows, "total": 4}}
            call.return_value.__enter__.return_value.read.return_value = json.dumps(body).encode()
            self.assertEqual(em.read_page(1, em.route(plan)), (4, self.rows))
            req = call.call_args.args[0]
            self.assertEqual(req.full_url.split("?")[0], em.ENDPOINT)
            self.assertNotIn("dont-forward", req.full_url)
            self.assertNotIn("X-api-key", req.headers)
            params = parse_qs(urlsplit(req.full_url).query)
            self.assertEqual(params["fid"], ["f12"])
            self.assertEqual(params["pz"], ["100"])

    def test_pagination_rejects_truncation_and_changing_total(self):
        with patch.object(em, "SIZE", 3), patch.object(em.time, "sleep"), \
                patch.object(em, "read_page") as page:
            page.side_effect = [(4, self.rows[:3]), (4, self.rows[3:])]
            self.assertEqual(len(list(em.pages("eastmoney_https"))), 2)
            page.side_effect = [(4, self.rows[:3]), (5, self.rows[3:])]
            with self.assertRaisesRegex(CCWError, "total_changed"):
                list(em.pages("eastmoney_https"))
            page.side_effect = [(4, self.rows[:2])]
            with self.assertRaisesRegex(CCWError, "partial_page"):
                list(em.pages("eastmoney_https"))

    def test_gateway_failure_retries_only_affected_page(self):
        progress, retry = {}, Mock()
        with (patch.object(em, "SIZE", 2), patch.object(em.time, "sleep") as sleep,
              patch.object(em, "read_page") as page):
            page.side_effect = [CCWError("http_502"), (4, self.rows[:2]),
                                CCWError("http_503"), CCWError("timeout"), (4, self.rows[2:])]
            batches = list(em.pages("eastmoney_https", progress=progress, on_retry=retry))
            self.assertEqual(batches, [self.rows[:2], self.rows[2:]])
            self.assertEqual([c.args[0] for c in page.call_args_list], [1, 1, 2, 2, 2])
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [2, 1, 2, 5])
            self.assertEqual(progress["retries"], 3)
            self.assertEqual(retry.call_count, 3)

    def test_persistent_502_and_no_partial_snapshot(self):
        with (patch.object(em, "SIZE", 2), patch.object(em.time, "sleep"),
              patch.object(em, "read_page") as page, patch.object(b, "profile", return_value={})):
            page.side_effect = [(4, self.rows[:2])] + [CCWError("http_502")] * 3
            b.tick(self.db, self.cfg, NOW)
            result = b.read(self.db, self.cfg, NOW)
            self.assertEqual(result["state"], "failed")
            self.assertNotIn("snapshot", result)
            self.assertEqual(result["job"]["page"], 2)
            self.assertEqual(result["job"]["attempt"], 3)
            self.assertEqual(result["job"]["error"], "http_502")
            self.assertEqual(page.call_count, 4)

    def test_no_retries_for_refusal_or_invalid_data(self):
        for reason in ("http_403", "http_429", "invalid_certificate", "bad_payload", "tls_error"):
            with (patch.object(em, "read_page", side_effect=CCWError(reason)) as page,
                  patch.object(em.time, "sleep") as sleep):
                with self.assertRaisesRegex(CCWError, reason):
                    list(em.pages("eastmoney_https"))
                page.assert_called_once()
                sleep.assert_not_called()
        with patch.object(em, "opener") as factory:
            opened = factory.return_value.open
            opened.side_effect = HTTPError("unused", 503, "busy", {"Retry-After": "60"}, None)
            with self.assertRaisesRegex(CCWError, "http_503"):
                list(em.pages("eastmoney_https"))
            opened.assert_called_once()

    def test_retry_budget_and_scan_deadline(self):
        with (patch.object(em, "SIZE", 1), patch.object(em.time, "sleep") as sleep,
              patch.object(em, "read_page") as page):
            page.side_effect = [CCWError("http_502"), CCWError("http_502"), (4, [self.rows[0]]),
                                CCWError("http_504"), CCWError("timeout"), (4, [self.rows[1]]),
                                CCWError("http_502")]
            with self.assertRaisesRegex(CCWError, "http_502"):
                list(em.pages("eastmoney_https"))
            self.assertEqual(page.call_count, 7)
            sleep.reset_mock()
            page.side_effect = CCWError("http_502")
            with (patch.object(em.time, "monotonic", side_effect=[0, 1, 149]),
                  self.assertRaisesRegex(CCWError, "scan_timeout")):
                list(em.pages("eastmoney_https"))
            sleep.assert_not_called()

    def test_breadth_limits_and_bad_batches(self):
        stats = {}
        universe = self.db.active_stock_map()
        rows = b.summarize(universe, self.limits, [self.rows], NOW, stats)
        self.assertEqual((stats["up"], stats["down"], stats["flat"]), (2, 1, 1))
        self.assertEqual((stats["limit_up"], stats["limit_down"], stats["opened"]), (2, 1, 2))
        self.assertEqual(rows["600000.SH"]["limit"], -1)
        b.summarize(universe, {}, [self.rows], NOW, stats)
        self.assertIsNone(stats["limit_up"])
        with self.assertRaisesRegex(CCWError, "duplicate_code"):
            b.summarize(universe, {}, [self.rows, self.rows], NOW, {})
        with self.assertRaisesRegex(CCWError, "low_coverage"):
            b.summarize(universe, {}, [self.rows[:3]], NOW, {})

    def test_slot_idempotent_preserves_last_good_halts_on_rate_limit(self):
        with patch.object(b, "profile", return_value={"form": "tcp"}) as descriptor, \
                patch.object(b, "pages", side_effect=[[self.rows], CCWError("http_429")]) as fetch:
            b.tick(self.db, self.cfg, NOW)
            b.tick(self.db, self.cfg, NOW)
            self.assertEqual(b.read(self.db, self.cfg, NOW)["state"], "live")
            later = NOW + timedelta(minutes=5)
            b.tick(self.db, self.cfg, later)
            b.tick(self.db, self.cfg, later + timedelta(minutes=5))
            result = b.read(self.db, self.cfg, later, include_rows=True)
            self.assertEqual(result["state"], "stale")
            self.assertEqual(result["job"]["error"], "http_429")
            self.assertEqual(result["snapshot"]["slot"], "10:00")
            self.assertEqual(len(result["rows"]), 4)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(descriptor.call_count, 1)
        self.assertEqual(b.read(self.db, self.cfg, NOW+timedelta(days=1))["state"], "waiting")
        with self.db.connect() as con:
            for table in ("quote_snapshots", "radar_snapshots", "sentiment_inputs"):
                self.assertFalse(con.execute(f"SELECT 1 FROM {table}").fetchone())

    def test_tcp_mode_with_fallback_disabled(self):
        cfg = replace(self.cfg, board_source="dcag_tcp", board_fallback_enabled=False)
        rows = [dict(row, f124=None) for row in self.rows]
        with (patch.object(b, "profile") as descriptor, patch.object(b, "pages") as https,
              patch.object(b, "tcp_pages", side_effect=[[rows], CCWError("tcp_timeout")])):
            self.assertEqual(b.read(self.db, cfg, NOW)["source"], "dcag_tcp")
            b.tick(self.db, cfg, NOW)
            data = b.read(self.db, cfg, NOW, include_rows=True)
            self.assertEqual(data["state"], "unverified")
            self.assertFalse(data["snapshot"]["date_verified"])
            self.assertIsNone(data["rows"]["600000.SH"]["timestamp"])
            self.assertEqual(b.read(self.db, self.cfg, NOW)["state"], "waiting")
            self.assertEqual(b.read(self.db, cfg, NOW+timedelta(seconds=601))["state"], "stale")
            later = NOW + timedelta(minutes=5)
            b.tick(self.db, cfg, later)
            data = b.read(self.db, cfg, later)
            self.assertEqual(data["state"], "stale")
            self.assertEqual(data["job"]["error"], "tcp_timeout")
            self.assertEqual(data["snapshot"]["slot"], "10:00")
            descriptor.assert_not_called()
            https.assert_not_called()

    def test_auth_and_paging(self):
        with patch.object(b, "profile", return_value={}), patch.object(b, "pages",
                                                                    return_value=[self.rows]):
            b.tick(self.db, self.cfg, NOW)
        client = TestClient(create_app(self.cfg))
        url = "/api/v1/board-quotes"
        self.assertEqual(client.get(url).status_code, 401)
        client.headers.update({"Authorization": "Bearer xyz"})
        with patch.object(b.MarketClock, "china_now", return_value=NOW):
            data = client.get(url + "?page=2&size=2").json()
            self.assertEqual(data["total"], 4)
            self.assertEqual(data["rows"][0]["code"], "600002.SH")
            self.assertEqual(client.get(url + "?code=600001.SH").json()["rows"][0]["price"], 10)
            self.assertEqual(client.get(url + "?size=102").status_code, 422)
            self.assertNotIn("rows", client.get("/api/v1/radar").json()["board"])
            self.assertNotIn("dont-forward", str(data))

    def test_radar_only_enriches_same_live_slot(self):
        client = TestClient(create_app(self.cfg))
        client.headers.update({"Authorization": "Bearer xyz"})
        code = "600001.SH"
        with (patch("stocktopic.api.read_radar") as radar,
              patch("stocktopic.api.read_board") as feed):
            for slot, status, expected in (("10:00", "live", True), ("10:05", "live", False),
                                           ("10:00", "stale", False),
                                           ("10:00", "unverified", False)):
                radar.return_value = {"state": "live", "snapshot": {
                    "day": DAY, "slot": "10:00", "themes": [{"members": [{"code": code}]}]}}
                feed.return_value = {"state": status, "snapshot": {"day": DAY, "slot": slot},
                                     "rows": {code: {"price": 10}}}
                result = client.get("/api/v1/radar").json()
                member = result["snapshot"]["themes"][0]["members"][0]
                self.assertEqual("quote" in member, expected)
                self.assertNotIn("rows", result["board"])

    def test_long_scan_uses_completion_time_for_all_quotes(self):
        later = NOW + timedelta(seconds=85)
        batches = [self.rows[:2], [sample(2, later), sample(3, later)]]
        with (patch.object(b, "profile", return_value={"form": "tcp"}),
              patch.object(b, "pages", return_value=batches),
              patch.object(b.MarketClock, "china_now", side_effect=[NOW, later])):
            b.tick(self.db, self.cfg)
        result = b.read(self.db, self.cfg, later)
        self.assertEqual(result["state"], "live")
        self.assertEqual(result["snapshot"]["accepted"], 4)
        self.assertEqual(result["snapshot"]["newest"], int(later.timestamp()))
        self.assertEqual(result["snapshot"]["oldest"], int(NOW.timestamp()))

    def test_long_scan_still_rejects_old_quotes(self):
        later = NOW + timedelta(seconds=80)
        self.rows[0]["f124"] -= 550
        with (patch.object(b, "profile", return_value={}),
              patch.object(b, "pages", return_value=[self.rows]),
              patch.object(b.MarketClock, "china_now", side_effect=[NOW, later])):
            b.tick(self.db, self.cfg)
        result = b.read(self.db, self.cfg, later)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["job"]["rejected"], {"stale": 1})
        self.assertNotIn("snapshot", result)

    def test_after_close_audit_counts_missing_prices_separately_and_never_writes(self):
        folder = Path(__file__).resolve().parents[1] / "scripts"
        with patch.object(sys, "path", [str(folder), *sys.path]):
            import ccw as cli
        out = io.StringIO()
        rows = [*self.rows, sample(5, f2="-")]
        rows[0]["f2"] = "-"
        rows[1]["f124"] -= 86400
        readonly = Database(self.db.path, self.db.archive_dir, read_only=True)
        with (patch.object(cli, "pages", return_value=[rows]),
              patch.object(cli.MarketClock, "china_now", return_value=NOW.replace(hour=18)),
              redirect_stdout(out)):
            cli.board_audit(readonly)
        self.assertIn("缺价合计 2 名单外 1 名单内 1", out.getvalue())
        self.assertIn("当日字段合格 2 / 4 50.00%", out.getvalue())
        self.assertIn("wrong_day", out.getvalue())
        self.assertFalse(b.cache_path(self.db).exists())
        with (patch.object(cli, "pages") as fetch,
              patch.object(cli.MarketClock, "china_now", return_value=NOW),
              self.assertRaises(SystemExit)):
            cli.board_audit(readonly)
        fetch.assert_not_called()

    def test_profile_never_prints_received_config(self):
        client = Mock()
        client.get.return_value = {"python_example": "secret", "tcp": "secret"}
        self.assertNotIn("secret", str(em.profile(client)))
        client.get.side_effect = CCWError("http_403")
        self.assertEqual(em.profile(client)["error"], "http_403")
