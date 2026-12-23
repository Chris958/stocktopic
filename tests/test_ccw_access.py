import importlib.util
import io
import json
import sys
import tempfile
import time
import unittest
import urllib.error
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from multiprocessing import get_context
from pathlib import Path
from threading import Thread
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
from stocktopic.radar_sync import STATUS, read, tick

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


def burst(cfg, endpoint):
    # Exercise independent CLI/service connections without using supplier credentials.
    with patch("stocktopic.providers.ccw.VENDOR_HTTP", endpoint):
        client = Client(cfg, Database(cfg.db_path, cfg.archive_dir))
        preflight(cfg)
        for _ in range(6):
            client.get("clszt", {})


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

    def test_shared_rolling_window_across_processes(self):
        arrivals = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                arrivals.append(time.monotonic())
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status_msg":"success","data":{}}')

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            endpoint = f"http://127.0.0.1:{server.server_port}/api/v1/page"
            cfg = replace(self.plain, ccw_base_url=endpoint)
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with ProcessPoolExecutor(3, mp_context=get_context("spawn")) as pool:
                    jobs = [pool.submit(burst, cfg, endpoint) for _ in range(3)]
                    for job in jobs:
                        job.result(timeout=30)
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual(len(arrivals), 21)
        for index in range(9, len(arrivals)):
            self.assertGreaterEqual(arrivals[index] - arrivals[index - 9], 1)
        with self.db.connect() as con:
            self.assertEqual(con.execute("SELECT sum(calls) FROM ccw_usage").fetchone()[0], 18)

    def test_failed_attempts_share_window_across_second_boundary(self):
        clock = [100.95]

        def wait(seconds):
            clock[0] += seconds

        with (
            patch("time.monotonic", side_effect=lambda: clock[0]),
            patch("time.sleep", side_effect=wait) as sleep,
            patch("urllib.request.build_opener") as factory,
        ):
            factory.return_value.open.side_effect = TimeoutError()
            for _ in range(9):
                with self.assertRaisesRegex(CCWError, "timeout"):
                    self.client.get("clszt", {})
            sleep.assert_not_called()
            clock[0] = 101.05
            with self.assertRaisesRegex(CCWError, "timeout"):
                preflight(self.cfg)
            self.assertAlmostEqual(clock[0], 101.95)
            self.assertEqual(factory.return_value.open.call_count, 10)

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

    def test_loopback_transport_does_not_follow_redirects(self):
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                calls.append((self.path, self.headers.get("X-API-Key")))
                if len(calls) == 1:
                    self.send_response(401)
                elif len(calls) == 2:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"status_msg":"success","data":{"rows":[{"code":1}]}}')
                    return
                else:
                    self.send_response(302)
                    self.send_header("Location", "/forbidden")
                self.end_headers()

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            url = f"http://127.0.0.1:{server.server_port}/api/v1/page"
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with patch("stocktopic.providers.ccw.VENDOR_HTTP", url):
                    cfg = replace(self.plain, ccw_base_url=url)
                    preflight(cfg)
                    api = Client(cfg, self.db)
                    self.assertEqual(api.get("clszt", {})["rows"][0]["code"], 1)
                    with self.assertRaisesRegex(CCWError, "redirect_blocked"):
                        api.get("scqx", {})
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual([c[1] for c in calls], [None, TOKEN, TOKEN])
        self.assertFalse(any(TOKEN in path for path, _ in calls))

    def test_close_delayed_pool_retries_once_per_half_hour(self):
        provider = self.close_fixture()
        cfg = replace(self.cfg, ccw_overview_enabled=False)
        now = NOW.replace(hour=17)
        with patch.object(Client, "pool", side_effect=CCWError("http_404")) as pool:
            for minutes in (0, 15, 30, 40, 120):
                tick(self.db, provider, cfg, now + timedelta(minutes=minutes))
            self.assertEqual(pool.call_count, 2)

    def close_fixture(self):
        with self.db.connect() as con:
            con.execute("INSERT INTO trading_calendar VALUES(?,1,'20261221','')", (DAY,))
            con.execute("INSERT INTO stocks(code,name,updated_at) VALUES('600001.SH','示例','')")
        provider = Mock()
        provider.call.side_effect = lambda k, *_: (
            [{"ts_code": "600001.SH", "trade_date": DAY}] if k == "limit_list_d" else []
        )
        return provider

    def test_close_repairs_legacy_400_once_and_uses_undated_realtime(self):
        provider = self.close_fixture()
        now = NOW.replace(hour=18)
        rows = [{"代码": "600001", "涨停原因": "机器人"}]
        with patch.object(Client, "get", side_effect=[{"rows": rows}, CCWError("http_400")]):
            tick(self.db, provider, self.cfg, now)
        job = json.loads(self.db.get_metadata(STATUS))
        job.pop("fplztyy_mode")
        self.db.set_metadata(STATUS, json.dumps(job))
        with patch("urllib.request.build_opener") as factory:
            opened = factory.return_value.open
            body = {"status_msg": "success", "data": {
                "date": "2026-12-22", "rows": rows, "updated_at": "2026-12-22 16:45:00",
            }}
            opened.return_value.__enter__.return_value.read.return_value = json.dumps(body).encode()
            for m in (1, 2, 35):
                tick(self.db, provider, self.cfg, now + timedelta(minutes=m))
            self.assertEqual(opened.call_count, 2)
            self.assertTrue(opened.call_args.args[0].full_url.endswith("/fplztyy/?mode=realtime"))
        result = read(self.db, self.cfg, now=now)
        self.assertEqual(result["snapshot"]["sources"]["fplztyy"], "ok")
        self.assertEqual(result["job"]["fplztyy_mode"], "realtime")

    def test_close_rejects_wrong_day_and_checks_history_date(self):
        provider = self.close_fixture()
        now = NOW.replace(hour=17)
        with patch("urllib.request.build_opener") as factory:
            opened = factory.return_value.open
            body = {"status_msg": "success", "data": {
                "date": "2026-12-21", "rows": [{"代码": "600001"}],
            }}
            opened.return_value.__enter__.return_value.read.return_value = json.dumps(body).encode()
            tick(self.db, provider, self.cfg, now)
            self.assertEqual(read(self.db, self.cfg, now=now)["job"]["sources"]["fplztyy"],
                             "wrong_date")
            tick(self.db, provider, self.cfg, now + timedelta(minutes=40))
            self.assertEqual(opened.call_count, 2)
            with self.assertRaisesRegex(CCWError, "wrong_date"):
                self.client.pool(DAY, key="fplztyy")
            url = opened.call_args.args[0].full_url
            self.assertTrue(url.endswith("/fplztyy/?mode=history&date=2026-12-22"))

    def test_close_failed_realtime_gets_one_history_attempt_after_midnight(self):
        provider = self.close_fixture()
        with self.db.connect() as con:
            con.execute("INSERT INTO trading_calendar VALUES('20261223',1,?,'')", (DAY,))
        rows = {"rows": [{"代码": "600001"}]}
        with patch.object(Client, "get") as get:
            get.side_effect = [rows, CCWError("http_400"), rows, rows]
            for hour in (17, 18, 23):
                tick(self.db, provider, self.cfg, NOW.replace(hour=hour))
            self.assertEqual(get.call_count, 2)
            for hour in (0, 2):
                tick(self.db, provider, self.cfg, NOW.replace(day=23, hour=hour))
            self.assertEqual(get.call_count, 4)
            self.assertEqual(get.call_args.args,
                             ("fplztyy", {"mode": "history", "date": "2026-12-22"}))

    def test_late_report_retry_preserves_previously_usable_sources(self):
        provider = self.close_fixture()
        now = NOW.replace(hour=17)
        rows = {"rows": [{"代码": "600001"}]}
        with patch.object(Client, "get") as get:
            get.side_effect = [rows, CCWError("http_404"), CCWError("timeout"), rows,
                               rows, rows]
            for m in (0, 15, 30):
                tick(self.db, provider, self.cfg, now + timedelta(minutes=m))
            self.assertEqual(get.call_count, 4)
            result = read(self.db, self.cfg, now=now)
            self.assertTrue(result["job"]["kept_close"])
            self.assertEqual(result["snapshot"]["sources"]["clszt"], "ok")
            tick(self.db, provider, self.cfg, now + timedelta(minutes=60))
            self.assertEqual(read(self.db, self.cfg, now=now)["snapshot"]["sources"]["fplztyy"],
                             "ok")

    def test_status_uses_local_service_only(self):
        cli = cli_module()
        cfg = replace(self.cfg, app_api_token="private-local")
        out = io.StringIO()
        with patch.object(cli.http.client, "HTTPConnection") as connect, redirect_stdout(out):
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps(read(self.db, cfg, now=NOW)).encode()
            cli.status(cfg)
            connect.assert_called_once_with("127.0.0.1", cfg.port, timeout=10)
        self.assertIn("waiting", out.getvalue())
        self.assertIn("每秒最多 9 次", out.getvalue())
        self.assertNotIn("private-local", out.getvalue())
        self.assertNotIn(TOKEN, out.getvalue())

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
            self.assertEqual((first["state"], first["slot"], first["up"]), ("stale", "10:01", 3030))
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
        args = SimpleNamespace(backup=False, http=True)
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
