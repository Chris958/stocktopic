import importlib.util
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from stocktopic.ccw_market import breadth, read_market, sample, themes
from stocktopic.config import Settings
from stocktopic.db import Database
from stocktopic.market_clock import MarketClock
from stocktopic.providers.ccw import (
    VENDOR_HTTP,
    VENDOR_HTTPS,
    CCWError,
    Client,
    NoRedirect,
    preflight,
    transport,
)
from stocktopic.radar_sync import tick

NOW = MarketClock.normalize(datetime(2026, 12, 22, 10, 1))
DAY = "20261222"
TOKEN = "dummy-secret-value"
BREADTH = {"日期": "2026-12-22", "市场情绪": 0, "上涨家数": "3,030家",
           "下跌家数": 1200, "非ST涨停家数": 0, "非ST跌停家数": None}
THEME = {"name": "机器人", "heat": 0, "limit_up_count": 0, "updated_at": NOW.isoformat()}


def cli_module():
    folder = Path(__file__).resolve().parents[1] / "scripts"
    spec = importlib.util.spec_from_file_location("ccw_setup", folder / "ccw.py")
    cli = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", [str(folder), *sys.path]):
        spec.loader.exec_module(cli)
    return cli


def http_error(code):
    return urllib.error.HTTPError("unused", code, "redacted", {"Retry-After": "90"}, io.BytesIO())


class CCWTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = Database(self.root / "db", self.root / "archive")
        self.db.initialize()
        self.cfg = Settings("fake", self.db.path, self.db.archive_dir,
                            ccw_api_key=TOKEN, ccw_radar_enabled=True, ccw_overview_enabled=True)
        self.client = Client(self.cfg, self.db)
        self.plain = replace(self.cfg, ccw_allow_http=True, ccw_base_url=VENDOR_HTTP)

    def test_exact_http_destination_and_no_redirect(self):
        for suffix in ("/", "?next=https://example.org", "#x", "/../page", "@example.org"):
            with self.assertRaises(CCWError):
                transport(replace(self.plain, ccw_base_url=VENDOR_HTTP + suffix))
        with self.assertRaises(CCWError):
            transport(replace(self.plain, ccw_allow_http=False))
        with self.assertRaisesRegex(CCWError, "redirect_blocked"):
            NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.org")
        with patch("urllib.request.build_opener") as factory:
            opened = factory.return_value.open
            opened.return_value.__enter__.return_value.read.return_value = json.dumps(
                {"status_msg": "success", "data": {"rows": [THEME]}}
            ).encode()
            Client(self.plain, self.db).get("tck", {})
            req = opened.call_args.args[0]
            self.assertTrue(req.full_url.startswith(VENDOR_HTTP + "/tck/"))
            self.assertEqual(req.get_header("X-api-key"), TOKEN)
            self.assertNotIn(TOKEN, req.full_url)
            self.assertNotIn(TOKEN, str(req.headers))
            self.assertFalse(factory.call_args.args[0].proxies)

    def test_preflight_sends_no_credentials_or_downgrade(self):
        with patch("urllib.request.build_opener") as factory:
            opened = factory.return_value.open
            opened.side_effect = http_error(401)
            preflight(self.cfg)
            req = opened.call_args.args[0]
            self.assertIsNone(req.get_header("X-api-key"))
            self.assertTrue(req.full_url.startswith(VENDOR_HTTPS))
            opened.side_effect = TimeoutError()
            with self.assertRaisesRegex(CCWError, "timeout"):
                self.client.get("clszt", {})
            self.assertEqual(opened.call_count, 2)
            self.assertTrue(opened.call_args.args[0].full_url.startswith(VENDOR_HTTPS))

    def test_scoped_forbidden(self):
        with patch("urllib.request.build_opener") as factory:
            opened = factory.return_value.open
            opened.side_effect = http_error(403)
            for _ in range(2):
                with self.assertRaisesRegex(CCWError, "http_403"):
                    self.client.get("scqx", {"mode": "realtime"})
            self.assertEqual(opened.call_count, 1)
            opened.side_effect = None
            opened.return_value.__enter__.return_value.read.return_value = (
                b'{"status_msg":"success","data":{"rows":[{}]}}'
            )
            self.client.get("clszt", {"mode": "realtime"})
            self.client.get("scqx", {"mode": "history"})
            self.assertEqual(opened.call_count, 3)

    def test_retry_after_and_echo(self):
        with patch("urllib.request.build_opener") as factory:
            opened = factory.return_value.open
            opened.side_effect = http_error(429)
            with patch("time.time", return_value=1000):
                for _ in range(2):
                    with self.assertRaisesRegex(CCWError, "http_429"):
                        self.client.get("scqx", {})
                self.assertEqual(opened.call_count, 1)
            with patch("time.time", return_value=1091):
                opened.side_effect = None
                opened.return_value.__enter__.return_value.read.return_value = json.dumps(
                    {"status_msg": "success", "data": {"debug": TOKEN}}
                ).encode()
                with self.assertRaisesRegex(CCWError, "credential_echo"):
                    self.client.get("clszt", {})
                self.assertEqual(opened.call_count, 2)

    def test_vendor_breadth_and_topics(self):
        self.assertEqual(breadth([BREADTH], DAY), {
            "up": 3030, "down": 1200, "limit_up": 0, "limit_down": None, "mood": "0",
        })
        with self.assertRaisesRegex(CCWError, "wrong_date"):
            breadth([BREADTH], "20261221")
        with self.assertRaisesRegex(CCWError, "bad_count"):
            breadth([dict(BREADTH, 上涨家数="错误")], DAY)
        info = themes([dict(THEME, name="昨天", updated_at="2026-12-21 14:00:00"), THEME], NOW)
        self.assertEqual(info["items"], [
            {"name": "机器人", "heat": 0, "limit_up": 0, "time": "10:01:00"},
        ])

    def test_auxiliary_feed_independent_of_failed_pool(self):
        with self.db.connect() as con:
            con.execute("INSERT INTO trading_calendar VALUES(?,1,'20261221','')", (DAY,))
        with patch.object(Client, "get") as get:
            get.side_effect = [CCWError("http_404"),
                               {"updated_at": NOW.isoformat(), "rows": [BREADTH]},
                               {"rows": [THEME]}]
            tick(self.db, Mock(), self.cfg, NOW)
            tick(self.db, Mock(), self.cfg, NOW)
            self.assertEqual([c.args[0] for c in get.call_args_list], ["clszt", "scqx", "tck"])
            result = read_market(self.db, self.cfg, NOW)
            self.assertEqual(result["scqx"]["state"], "live")
            self.assertEqual(result["tck"]["state"], "unverified")
            get.side_effect = CCWError("stale")
            later = NOW + timedelta(minutes=5)
            sample(self.db, self.client, DAY, "10:05", later)
            first = read_market(self.db, self.cfg, later)["scqx"]
            self.assertEqual((first["state"], first["slot"], first["up"]), ("stale", "10:00", 3030))
            self.assertFalse(read_market(self.db, replace(self.cfg, ccw_api_key=""), NOW))
        with self.db.connect() as con:
            for table in ("sentiment_inputs", "sentiment_reports", "quote_snapshots"):
                self.assertFalse(con.execute(f"SELECT 1 FROM {table}").fetchone())

    def test_configure_plain_requires_confirmation_and_valid_pool(self):
        cli = cli_module()
        with patch("builtins.input", return_value=""), patch.object(cli, "preflight") as check:
            with self.assertRaises(SystemExit), redirect_stdout(io.StringIO()):
                cli.choose_endpoint(self.cfg, True)
            check.assert_not_called()
        args = SimpleNamespace(backup=False, http=True, budget=180)
        output = io.StringIO()
        with (
            patch.object(cli.sys.stdin, "isatty", return_value=True),
            patch("builtins.input", return_value="HTTP"), patch.object(cli, "preflight"),
            patch.object(cli.getpass, "getpass", return_value=TOKEN),
            patch.object(Client, "get") as get, patch.object(cli, "write_updates") as save,
            redirect_stdout(output),
        ):
            get.return_value = {"rows": [{"foo": 10}]}
            with self.assertRaisesRegex(CCWError, "missing_pool_fields"):
                cli.configure(self.cfg, self.db, args, {})
            save.assert_not_called()
            get.return_value = {"rows": [{"代码": "600001", "涨停原因": "示例"}]}
            cli.configure(self.cfg, self.db, args, {})
            config = save.call_args.args[0]
            self.assertEqual(config["CCW_ALLOW_HTTP"], "true")
            self.assertEqual(config["CCW_BACKUP_ENABLED"], "false")
            self.assertEqual(config["STOCKTOPIC_RT_K_OPT_IN"], "false")
        self.assertNotIn(TOKEN, output.getvalue())
