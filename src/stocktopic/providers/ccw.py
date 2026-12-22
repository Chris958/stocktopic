"""Bounded, read-only access to documented CCW page responses."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime

from ..http import TLS_CONTEXT
from ..market_clock import MarketClock

PAGES = {"trade_days", "trade_day", "rx", "m5", "clszt", "fplztyy", "scqx",
         "jcgsyd", "dcag", "ag", "thsag", "clsag", "ggdd", "ggwt", "ggjj"}


class CCWError(ValueError):
    """Only fixed error identifiers can leave this boundary."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise CCWError("redirect_blocked")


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
        if any(d != day for d in dates) or (not dates and key not in {"rx", "m5"}):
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

    def reserve(self, day):
        with self.db.connect() as con:
            con.execute("INSERT OR IGNORE INTO ccw_usage(day,calls) VALUES(?,0)", (day,))
            used = con.execute(
                "UPDATE ccw_usage SET calls=calls+1 WHERE day=? AND blocked=0 AND calls<?",
                (day, self.settings.ccw_daily_budget),
            )
            if not used.rowcount:
                raise CCWError("daily_budget")

    def get(self, key, params, *, day=None, now=None):
        cfg = self.settings
        if not cfg.ccw_api_key or key not in PAGES:
            raise CCWError("not_configured")
        url = urllib.parse.urlsplit(cfg.ccw_base_url)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.query or url.fragment):
            raise CCWError("https_required")
        path = f"{cfg.ccw_base_url}/{key}/?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(path, headers={"X-API-Key": cfg.ccw_api_key,
                                                   "Accept": "application/json"})
        opener = urllib.request.build_opener(
            NoRedirect(), urllib.request.HTTPSHandler(context=TLS_CONTEXT)
        )
        today = MarketClock.china_now().date().isoformat()
        self.reserve(today)
        try:
            with opener.open(req, timeout=12) as response:
                raw = response.read(16_000_001)
            if len(raw) > 16_000_000:
                raise CCWError("oversize")
            body = json.loads(raw)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403, 429):
                with self.db.connect() as con:
                    con.execute("UPDATE ccw_usage SET blocked=1 WHERE day=?", (today,))
            raise CCWError(f"http_{exc.code}") from None
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise CCWError("connection_or_json") from None
        return checked(body, key, day, now)

    def pool(self, day, now=None, key="clszt"):
        args = {"mode": "realtime"} if now else {
            "mode": "history", "date": date.fromisoformat(day).isoformat()
        }
        data = self.get(key, args, day=day, now=now)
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
