"""Bounded, read-only access to documented CCW page responses."""
from __future__ import annotations

import http.client
import json
import re
import sqlite3
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime

from ..http import TLS_CONTEXT
from ..market_clock import MarketClock

PAGES = {"trade_days", "trade_day", "rx", "m5", "thszt", "kplzt", "fplztyy", "scqx",
         "jcgsyd", "dcag", "ag", "thsag", "ggdd", "ggwt", "ggjj", "tck"}


VENDOR_HTTP = "http://api.codingchangeworld.com/api/v1/page"
VENDOR_HTTPS = VENDOR_HTTP.replace("http:", "https:")


class CCWError(ValueError):
    """Only fixed error identifiers can leave this boundary."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise CCWError("redirect_blocked")


def transport(cfg):
    base = cfg.ccw_base_url
    if cfg.ccw_allow_http and base == VENDOR_HTTP:
        return "http"
    try:
        url = urllib.parse.urlsplit(base)
        if (url.scheme == "https" and url.hostname and url.username is None
                and url.password is None and not url.query and not url.fragment
                and not any(c in base for c in ("\\", " ", "\r", "\n", "\t"))
                and url.port != 0):
            return "https"
    except ValueError:
        pass
    raise CCWError("https_required")


def opener():
    # Never inherit a proxy or forward the API header to another URL.
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirect(),
        urllib.request.HTTPSHandler(context=TLS_CONTEXT),
    )


REQUESTS_PER_SECOND = 9


@contextmanager
def request_slot(cfg):
    """Share nine slots across processes, including credential-free checks.

    Keep a slot until one second after open returns or fails. This also covers
    delayed connects. No database lock is held during sleep or network I/O.
    """
    path = cfg.db_path.resolve()
    gate = path.with_name(path.name + ".ccw-rate.sqlite3")
    try:
        gate.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(gate, timeout=10)) as con:
            con.execute("CREATE TABLE IF NOT EXISTS slots ("
                        "id INTEGER PRIMARY KEY AUTOINCREMENT, started REAL, finished REAL)")
            while True:
                with con:
                    con.execute("BEGIN IMMEDIATE")
                    now = time.monotonic()
                    # Recover abandoned slots after a crash or system reboot.
                    con.execute("DELETE FROM slots WHERE finished <= ? OR started > ? "
                                "OR (finished IS NULL AND started <= ?)",
                                (now - 1, now, now - 60))
                    count, first = con.execute(
                        "SELECT count(*), min(finished) FROM slots"
                    ).fetchone()
                    if count < REQUESTS_PER_SECOND:
                        ticket = con.execute(
                            "INSERT INTO slots(started) VALUES(?)", (now,)
                        ).lastrowid
                        break
                time.sleep(max(0.001, first + 1 - now) if first is not None else 0.05)
            try:
                yield
            finally:
                with con:
                    con.execute("UPDATE slots SET finished=? WHERE id=?",
                                (time.monotonic(), ticket))
    except sqlite3.Error:
        raise CCWError("rate_store_unavailable") from None


def preflight(cfg):
    """Probe a public endpoint without credentials, including on initial setup."""
    transport(cfg)
    url = cfg.ccw_base_url + "/scqx/?mode=realtime"
    try:
        with request_slot(cfg):
            handle = opener().open(urllib.request.Request(url), timeout=6)
        with handle as response:
            body = json.loads(response.read(65536))
        if not isinstance(body, dict) or "status_msg" not in body:
            raise CCWError("not_api")
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code not in (401, 403):
            raise CCWError(f"http_{exc.code}") from None
    except (OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeError) as exc:
        raise CCWError(network_error(exc)) from None


def network_error(exc):
    cause = getattr(exc, "reason", exc)
    if isinstance(cause, ssl.SSLCertVerificationError):
        return "invalid_certificate"
    if isinstance(cause, ssl.SSLError):
        return "tls_error"
    if isinstance(cause, TimeoutError):
        return "timeout"
    if isinstance(cause, (json.JSONDecodeError, UnicodeError)):
        return "not_json"
    return "connection_failed"


def retry_time(value):
    now = int(time.time())
    try:
        delay = int(value)
    except (ValueError, TypeError):
        try:
            delay = int(parsedate_to_datetime(value).timestamp()) - now
        except (ValueError, TypeError, OverflowError, AttributeError):
            delay = 300
    return now + max(30, min(86400, delay))


def code_of(value):
    raw = str(value).strip().upper()
    match = re.fullmatch(r"(SH|SZ|BJ)?(\d{1,6})(?:\.(SH|SZ|BJ))?", raw)
    if not match:
        return ""
    code = match[2].zfill(6)
    market = match[1] or match[3] or ("SH" if code.startswith("6") else "SZ")
    return code + "." + market


def table_rows(data):
    tables = data.get("tables") or []
    if isinstance(tables, dict):
        tables = tables.values()
    rows = []
    for table in [data, *tables]:
        if not isinstance(table, dict):
            continue
        columns = table.get("columns") or data.get("columns") or []
        for row in table.get("rows") or []:
            if isinstance(row, dict):
                rows.append(row)
            elif isinstance(row, list) and columns and len(row) == len(columns):
                rows.append(dict(zip(columns, row, strict=True)))
            else:
                raise CCWError("bad_columns")
    if not rows:
        if any(k in data for k in ("source_url", "source_urls", "python_example",
                                   "tcp", "connection", "method", "source_config")):
            raise CCWError("adapter_required")
        raise CCWError("empty_unverified")
    return rows


def checked(body, key, day=None, now=None):
    if not isinstance(body, dict) or body.get("status_msg") != "success":
        raise CCWError("provider_error")
    data = body.get("data")
    if not isinstance(data, dict):
        raise CCWError("bad_payload")
    page = data.get("page")
    if isinstance(page, dict) and page.get("key", key) != key:
        raise CCWError("wrong_page")
    if data.get("stale") not in (False, None, 0, "false", "0"):
        raise CCWError("stale")
    if day:
        dates = [str(data[k]).replace("-", "") for k in ("source_date", "date") if data.get(k)]
        if any(d != day for d in dates) or (not dates and key not in {"rx", "m5", "tck", "scqx"}):
            raise CCWError("wrong_date")
    if now:
        if data.get("mode", "realtime") != "realtime":
            raise CCWError("wrong_mode")
        stamp = data.get("updated_at") or data.get("fetched_at")
        if stamp:
            try:
                ts = MarketClock.normalize(datetime.fromisoformat(str(stamp)))
            except ValueError:
                raise CCWError("bad_timestamp") from None
            if not -60 <= (MarketClock.normalize(now) - ts).total_seconds() <= 600:
                raise CCWError("stale")
    return data


class Client:
    def __init__(self, settings, db):
        self.settings = settings
        self.db = db

    def reserve(self, day, scope, validating=False):
        with self.db.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            pause = con.execute(
                "SELECT reason FROM ccw_pauses WHERE scope IN ('*', ?) AND resume_at>? "
                "ORDER BY resume_at DESC LIMIT 1", (scope, int(time.time())),
            ).fetchone()
            if pause and not (validating and pause[0] in ("http_401", "http_403")):
                raise CCWError(pause[0])
            con.execute(
                "INSERT INTO ccw_usage(day,calls) VALUES(?,1) "
                "ON CONFLICT(day) DO UPDATE SET calls=calls+1", (day,)
            )

    def get(self, key, params, *, day=None, now=None, validating=False):
        cfg = self.settings
        if not cfg.ccw_api_key or key not in PAGES:
            raise CCWError("not_configured")
        transport(cfg)
        path = f"{cfg.ccw_base_url}/{key}/?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(path, headers={"Accept": "application/json"})
        req.add_unredirected_header("X-API-Key", cfg.ccw_api_key)
        scope = key + "/" + str(params.get("mode", ""))
        try:
            with request_slot(cfg):
                now_cn = MarketClock.china_now()
                self.reserve(now_cn.date().isoformat(), scope, validating)
                handle = opener().open(req, timeout=12)
            with handle as response:
                raw = response.read(16_000_001)
            if len(raw) > 16_000_000:
                raise CCWError("oversize")
            body = json.loads(raw)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 429 or (not validating and exc.code in (401, 403)):
                tomorrow = (now_cn + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                until = (retry_time((exc.headers or {}).get("Retry-After"))
                         if exc.code == 429 else int(tomorrow.timestamp()))
                with self.db.connect() as con:
                    con.execute(
                        "INSERT OR REPLACE INTO ccw_pauses VALUES(?,?,?)",
                        (scope if exc.code == 403 else "*", until, f"http_{exc.code}"),
                    )
            raise CCWError(f"http_{exc.code}") from None
        except (OSError, http.client.HTTPException, UnicodeError, json.JSONDecodeError) as exc:
            raise CCWError(network_error(exc)) from None
        # An upstream echo must not reach snapshots, diagnostics or the web UI.
        if len(cfg.ccw_api_key) >= 6 and cfg.ccw_api_key in json.dumps(body, ensure_ascii=False):
            raise CCWError("credential_echo")
        data = checked(body, key, day, now)
        if (key == "tck" and not data.get("date") and not data.get("source_date")
                and not data.get("updated_at") and not data.get("fetched_at")):
            if not all(row.get("updated_at") for row in table_rows(data)):
                raise CCWError("wrong_date")
        return data

    def pool(self, day, now=None, key="fplztyy", *, close_today=False):
        # Today's closing report is published in realtime mode, but its timestamp
        # is a publication time, not an intraday quote subject to the 10-minute TTL.
        args = {"mode": "realtime"} if now or close_today else {
            "mode": "history", "date": date.fromisoformat(day).isoformat()
        }
        data = self.get(key, args, day=day, now=now)
        if close_today and data.get("mode", "realtime") != "realtime":
            raise CCWError("wrong_mode")
        return table_rows(data), data.get("updated_at") or data.get("fetched_at")

    def daily(self, day, limits):
        args = {"date": date.fromisoformat(day).isoformat(), "page": 1, "page_size": 10000}
        data = self.get("rx", args, day=day)
        rows = []
        for item in table_rows(data):
            code = code_of(item["stock_code"])
            pre = limits.get(code, {}).get("pre_close")
            rows.append({"ts_code": code, "trade_date": item["trade_date"],
                         "close": item["close_price"], "high": item["high_price"],
                         "pre_close": pre, "vol": float(item["volume"]) / 100})
        return rows

    def calendar(self, end, depth):
        dates = self.get("trade_days", {}).get("dates", [])
        days = sorted({date.fromisoformat(str(d)) for d in dates})
        days = [d for d in days if d <= end]
        if (len(days) < depth or (end - days[-1]).days > 12
                or (end - days[-depth]).days >= 560
                or any(d.weekday() >= 5 for d in days[-depth:])
                or any((b - a).days > 12 for a, b in
                       zip(days[-depth:-1], days[1-depth:], strict=True))):
            raise CCWError("incomplete_calendar")
        return [d.strftime("%Y%m%d") for d in days[-depth:]]
