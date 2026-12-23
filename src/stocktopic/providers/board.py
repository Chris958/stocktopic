"""Read-only mainland quotes. Never interpret or forward vendor code or credentials."""
from __future__ import annotations

import http.client
import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from ..market_clock import SHANGHAI
from ..market_scope import is_mainboard
from .ccw import CCWError, network_error, opener

ENDPOINT = "https://push2.eastmoney.com/api/qt/clist/get"
FIELDS = {
    "price": "f2", "change_percent": "f3", "change_amount": "f4", "total_hands": "f5",
    "amount": "f6", "amplitude_percent": "f7", "turnover_percent": "f8", "pe": "f9",
    "volume_ratio": "f10", "high": "f15", "low": "f16", "open": "f17",
    "previous_close": "f18", "total_market_value": "f20", "float_market_value": "f21",
    "speed_percent": "f22", "pb": "f23", "net_inflow": "f62",
}
TCP_EXTRA = ("current_hands", "net_inflow_speed", "rising_days", "month_change_percent",
             "year_change_percent", "one_month_change_percent", "one_year_change_percent")
SIZE = 100
MAX_PAGES = 80
RETRY_DELAYS = (2, 5)
MAX_EXTRA_REQUESTS = 4
TRANSIENT = {"http_502", "http_503", "http_504", "timeout", "connection_failed"}


class SourceWait(CCWError):
    """A server-provided Retry-After takes precedence over local retries."""


def describe(data):
    """Only return fixed labels, even for an untrusted plaintext CCW response."""
    kinds = [key for key in ("source_url", "source_urls", "source_config", "tcp",
                             "connection", "method", "python_example", "tables") if key in data]
    if data.get("rows"):
        return {"form": "rows", "keys": kinds}
    raw = json.dumps(data, ensure_ascii=False)[:500_000]
    if re.search(r"https?://(?:[0-9]+\.)?push2\.eastmoney\.com/api/qt/clist/get\b", raw):
        form = "eastmoney_clist"
    elif "tcp" in kinds or "socket." in raw:
        form = "tcp"
    elif kinds:
        form = "source_config"
    else:
        form = "unknown"
    return {"form": form, "keys": kinds}


def profile(client, key="dcag"):
    params = {"mode": "realtime"}
    if key == "dcag":
        params.update(page=1, page_size=SIZE, sort="code", order="asc")
    try:
        return describe(client.get(key, params))
    except CCWError as exc:
        return {"form": "unavailable", "error": str(exc)}


def route(descriptor):
    """Map a recognized Eastmoney recipe onto a local, fixed host and fields."""
    return ("dcag_clist_https" if descriptor.get("form") == "eastmoney_clist"
            else "eastmoney_https")


def read_page(page, source="eastmoney_https"):
    # The gateway may only return a TCP recipe. The separate HTTPS connector
    # constructs every parameter locally and never receives an API key.
    if source not in ("dcag_clist_https", "eastmoney_https"):
        raise CCWError("unsupported_source")
    # For a matching CCW all-A recipe fetch the complete board range before
    # filtering locally. Standalone mode narrows the source to the two main boards.
    markets = "m:0 t:6,m:1 t:2"
    if source == "dcag_clist_https":
        markets += ",m:0 t:80,m:1 t:23,m:0 t:81 s:2048"
    params = {
        "pn": page, "pz": SIZE, "po": 0, "np": 1, "fltt": 2, "invt": 2, "fid": "f12",
        "fs": markets, "fields": ",".join(["f12", "f13", "f14", "f124", *FIELDS.values()]),
    }
    req = urllib.request.Request(ENDPOINT + "?" + urllib.parse.urlencode(params),
                                 headers={"Accept": "application/json",
                                          "Referer": "https://quote.eastmoney.com/"})
    try:
        with opener().open(req, timeout=7) as response:
            raw = response.read(1_000_001)
        if len(raw) > 1_000_000:
            raise CCWError("oversize")
        body = json.loads(raw)
    except urllib.error.HTTPError as exc:
        error = SourceWait if (exc.headers or {}).get("Retry-After") else CCWError
        exc.close()
        raise error(f"http_{exc.code}") from None
    except CCWError:
        raise
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise CCWError(network_error(exc)) from None
    data = body.get("data") if isinstance(body, dict) and body.get("rc") == 0 else None
    if not isinstance(data, dict) or type(data.get("total")) is not int:
        raise CCWError("bad_payload")
    rows = data.get("diff")
    if isinstance(rows, dict):
        rows = list(rows.values())
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
        raise CCWError("empty_page")
    return data["total"], rows


def _request_page(page, source, deadline, progress, on_retry):
    progress["page"] = page
    for attempt in range(len(RETRY_DELAYS) + 1):
        if time.monotonic() >= deadline:
            raise CCWError("scan_timeout")
        progress["attempt"] = attempt + 1
        try:
            result = read_page(page, source)
        except SourceWait:
            raise
        except CCWError as exc:
            reason = str(exc)
            if (reason not in TRANSIENT or attempt == len(RETRY_DELAYS)
                    or progress["retries"] >= MAX_EXTRA_REQUESTS):
                raise
            delay = RETRY_DELAYS[attempt]
            if time.monotonic() + delay >= deadline:
                raise CCWError("scan_timeout") from None
            if on_retry:
                on_retry(page, reason, delay)
            time.sleep(delay)
            progress["retries"] += 1
            continue
        if time.monotonic() >= deadline:
            raise CCWError("scan_timeout")
        return result


def pages(source, *, progress=None, on_retry=None):
    """Retry only a failed page, on the same endpoint and within the scan deadline."""
    progress = {} if progress is None else progress
    progress["retries"] = 0
    deadline = time.monotonic() + 150
    total, rows = _request_page(1, source, deadline, progress, on_retry)
    if not 0 < total <= SIZE * MAX_PAGES:
        raise CCWError("bad_total")
    progress["source_total"] = total
    for page in range(1, math.ceil(total / SIZE) + 1):
        if page > 1:
            time.sleep(1)
            count, rows = _request_page(page, source, deadline, progress, on_retry)
            if count != total:
                raise CCWError("total_changed")
        if len(rows) != min(SIZE, total - (page - 1) * SIZE):
            raise CCWError("partial_page")
        yield rows


def number(value):
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if math.isfinite(n) and abs(n) < 1e17 else None


def identity(raw):
    code, market = str(raw.get("f12", "")), str(raw.get("f13", ""))
    if not re.fullmatch(r"[0-9]{6}", code) or market not in ("0", "1"):
        raise CCWError("bad_code")
    return code + (".SH" if market == "1" else ".SZ")


def inspect_quote(raw, code, name, now, *, undated=False):
    """Check row structure and exchange date. Intraday freshness is enforced by quote."""
    if not is_mainboard(code):
        return None, "outside"
    if any("ST" in x.upper() or "退" in x for x in (name, str(raw.get("f14") or ""))):
        return None, "excluded"
    fields = {k: number(raw.get(v)) for k, v in FIELDS.items()}
    price, prev, pct = fields["price"], fields["previous_close"], fields["change_percent"]
    if not price or price <= 0:
        return None, "no_price"
    if not prev or prev <= 0 or pct is None:
        return None, "missing_reference"
    if abs((price / prev - 1) * 100 - pct) > 0.06:
        return None, "inconsistent"
    for key in ("amount", "total_hands", "turnover_percent", "volume_ratio",
                "total_market_value", "float_market_value"):
        if fields[key] is not None and fields[key] < 0:
            fields[key] = None
    stamp = number(raw.get("f124"))
    if undated and raw.get("f124") is None:
        fields.update({key: number(raw.get(key)) for key in TCP_EXTRA})
        return dict(fields, code=code, name=name, timestamp=None), None
    if stamp and stamp > 1e12:
        stamp /= 1000
    if not stamp or stamp <= 0:
        return None, "no_time"
    if stamp > now.timestamp() + 60:
        return None, "future"
    if datetime.fromtimestamp(stamp, SHANGHAI).date() != now.date():
        return None, "wrong_day"
    return dict(fields, code=code, name=name, timestamp=int(stamp)), None


def quote(raw, code, name, now, rejected=None, *, undated=False):
    row, reason = inspect_quote(raw, code, name, now, undated=undated)
    if row and row["timestamp"] is not None and now.timestamp() - row["timestamp"] > 600:
        row, reason = None, "stale"
    if reason and rejected is not None:
        rejected[reason] = rejected.get(reason, 0) + 1
    return row
