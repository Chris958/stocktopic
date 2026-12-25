"""Read CCW source descriptors as data. Never execute examples or forward credentials."""
from __future__ import annotations

import json
import math
import re
import time
import urllib.error
import urllib.request
from datetime import datetime
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

from ..market_clock import SHANGHAI, MarketClock
from ..market_scope import is_mainboard
from .ccw import CCWError, code_of, opener, request_slot

DOMAINS = {"thszt": ("10jqka.com.cn",), "kplzt": ("kaipanla.com", "longhuvip.com", "xuangubao.cn")}


def source(cfg, page, url, deadline, ua="Mozilla/5.0"):
    if not isinstance(url, str) or len(url) > 8192 or re.search(r"[\x00-\x20\\]", url):
        raise CCWError("unsafe_source")
    p = urlsplit(url)
    if (p.scheme != "https" or p.username is not None or p.fragment or p.port not in (None, 443)
            or not re.fullmatch(r"[a-z0-9.-]+", p.hostname or "")
            or not any(p.hostname == d or p.hostname.endswith("."+d) for d in DOMAINS[page])
            or not p.path.startswith("/") or p.path.startswith("//")
            or (cfg.ccw_api_key and cfg.ccw_api_key in unquote(url))):
        raise CCWError("unsafe_source")
    if (not isinstance(ua, str) or not re.fullmatch(r"[ -~]{1,256}", ua)
            or (cfg.ccw_api_key and cfg.ccw_api_key in ua)):
        raise CCWError("unsafe_headers")
    req = urllib.request.Request(url, headers={"User-Agent": ua,
                                               "Accept": "application/json"})
    with request_slot(cfg):
        left = deadline - time.monotonic()
        if left <= 0:
            raise CCWError("timeout")
        try:
            with opener().open(req, timeout=min(5, left)) as res:
                raw = res.read(4_000_001)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise CCWError(f"source_http_{exc.code}") from None
    if len(raw) > 4_000_000:
        raise CCWError("oversize")
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise CCWError("source_format")
    if len(cfg.ccw_api_key) >= 6 and cfg.ccw_api_key in json.dumps(body, ensure_ascii=False):
        raise CCWError("credential_echo")
    return body


def text(value, size=150):
    if value is None or not isinstance(value, (int, float, str)):
        return ""
    s = " ".join(str(value).split())[:size]
    if s.lower() in {"--", "-", "暂无", "暂无原因", "无", "未知", "null", "none", "无明确原因"}:
        return ""
    return s


def number(value):
    if value in (None, "", "--", "-"):
        return None
    m = re.fullmatch(r"([-+]?\d+(?:\.\d+)?)(万|亿)?(?:元|股|%)?", str(value).replace(",", ""))
    if m:
        n = float(m[1]) * {"万": 1e4, "亿": 1e8, None: 1}[m[2]]
        if math.isfinite(n):
            return n
    return None


def check_day(value, day):
    value = str(value).replace("-", "").replace("/", "")
    if value != day:
        raise CCWError("wrong_date")


def seal_time(value, day, now):
    if value in (None, "", "-", "--", "0", 0):
        return ""
    raw = str(value).strip()
    if re.fullmatch(r"\d{10}(?:\d{3})?", raw):
        stamp = datetime.fromtimestamp(int(raw[:10]), SHANGHAI)
        check_day(stamp.strftime("%Y%m%d"), day)
    elif re.fullmatch(r"\d{1,2}:?\d{2}:?\d{2}", raw):
        stamp = MarketClock.normalize(datetime.strptime(
            day + raw.replace(":", "").zfill(6), "%Y%m%d%H%M%S"))
    else:
        raise CCWError("bad_timestamp")
    if stamp > now or MarketClock.session_name(stamp) not in {
        "morning", "afternoon", "opening_auction"
    }:
        raise CCWError("bad_timestamp")
    return stamp.strftime("%H:%M:%S")


def stock_code(raw):
    code = code_of(re.sub(r"^([0-9]{6})[.]SS$", r"\1.SH", str(raw)))
    return code if is_mainboard(code) else ""


def ths(client, day, deadline):
    data = client.get("thszt", {"mode": "realtime"}, day=day, now=MarketClock.china_now())
    url = data.get("source_url")
    if not url or data.get("method") != "GET":
        raise CCWError("source_format")
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    if [v for k, v in query if k == "page"] != ["1"]:
        raise CCWError("unsupported_paging")
    out = {}
    seen = set()
    total = None
    for n in range(1, 21):
        if n > 1:
            params = [(k, str(n) if k == "page" else v) for k, v in query]
            url = parts._replace(query=urlencode(params)).geturl()
        response = source(client.settings, "thszt", url, deadline, agent(data))
        if str(response.get("status_code")) != "0":
            raise CCWError("source_error")
        table = response["data"]
        check_day(table["date"], day)
        rows, meta = table["info"], table["page"]
        limit, size = int(meta["limit"]), int(meta["total"])
        if (not 0 < limit <= 500 or not 0 <= size <= 5000 or int(meta["page"]) != n
                or total not in (None, size) or not isinstance(rows, list)
                or len(rows) != min(limit, size-len(seen))):
            raise CCWError("incomplete_page")
        total = size
        at = MarketClock.china_now()
        for r in rows:
            raw = str(r["code"])
            if raw in seen:
                raise CCWError("duplicate_code")
            seen.add(raw)
            code = stock_code(raw)
            if not code or code in out:
                continue
            try:
                first = seal_time(r.get("first_limit_up_time"), day, at)
                last = seal_time(r.get("last_limit_up_time"), day, at)
            except CCWError:
                continue
            if first and last and first > last:
                continue
            out[code] = dict(
                name=text(r.get("name")), reason=text(r.get("reason_type"), 300),
                price=number(r.get("latest")), change_rate=number(r.get("change_rate")),
                first=first, last=last, shape=text(r.get("limit_up_type")),
                opens=number(r.get("open_num")), high_days=text(r.get("high_days")),
                order_volume=number(r.get("order_volume")),
                order_amount=number(r.get("order_amount")),
                turnover=number(r.get("turnover_rate")), float_cap=number(r.get("currency_value")),
                seal_rate=number(r.get("limit_up_suc_rate")),
                source="thszt", seen_at=at.isoformat(timespec="seconds"),
            )
        if len(seen) == total:
            return out
    raise CCWError("incomplete_page")


def agent(data):
    return (data.get("headers") or {}).get("User-Agent", "Mozilla/5.0")


def kpl(client, day, deadline):
    """Only supplement named members of the dated KPL groups. Never infer board height."""
    data = client.get("kplzt", {"mode": "realtime"}, day=day, now=MarketClock.china_now())
    groups, extra, pts = {}, {}, set()
    for spec in data["source_urls"]:
        if spec.get("method") != "GET":
            raise CCWError("source_format")
        url = spec["url"]
        pid = spec.get("pid_type")
        if pid is None:
            if not (urlsplit(url).hostname or "").endswith(".xuangubao.cn"):
                continue
            try:
                body = source(client.settings, "kplzt", url, deadline, agent(data))
                if str(body.get("code")) != "20000":
                    continue
                now = MarketClock.china_now()
                for item in body["data"]:
                    code = stock_code(item["symbol"])
                    if not code:
                        continue
                    try:
                        first = seal_time(item.get("first_limit_up"), day, now)
                        last = seal_time(item.get("last_limit_up"), day, now)
                    except CCWError:
                        continue
                    if first and last and first <= last:
                        analysis = text((item.get("surge_reason") or {}).get("stock_reason"), 600)
                        extra[code] = dict(first=first, last=last, analysis=analysis)
            except (CCWError, KeyError, TypeError, ValueError, OSError, AttributeError):
                continue
        else:
            if pid not in range(1, 6) or pid in pts:
                raise CCWError("source_format")
            pts.add(pid)
            response = source(client.settings, "kplzt", url, deadline, agent(data))
            if str(response.get("errcode")) != "0" or not response.get("info"):
                raise CCWError("group_unavailable")
            entries, date = response["info"][:2]
            check_day(date, day)
            if not isinstance(entries, list):
                raise CCWError("source_format")
            for row in entries:
                if not isinstance(row, list) or len(row) < 21:
                    raise CCWError("bad_columns")
                code = stock_code(row[0])
                if not code:
                    continue
                groups[code] = dict(
                    source="kplzt", name=text(row[1]), board_name=text(row[5]),
                    order_amount=number(row[6]), max_order_amount=number(row[7]),
                    net=number(row[8]), amount=number(row[11]), actual_float=number(row[13]),
                    actual_turnover=number(row[14]), consecutive=text(row[15]),
                    board_count=number(row[20]),
                )
    if len(pts) != 5:
        raise CCWError("incomplete_groups")
    observed = MarketClock.china_now().isoformat(timespec="seconds")
    for code, row in groups.items():
        row.update(extra.get(code, {}))
        row["seen_at"] = observed
    return groups


def fetch_pool(client, day, primary=None):
    """Gateway and source failures affect enrichment only. No cached reasons as live data."""
    deadline = time.monotonic() + 22
    result = {"thszt": {}, "kplzt": {}, "status": {}}
    for page, loader in (("thszt", ths), ("kplzt", kpl)):
        try:
            rows = loader(client, day, deadline)
            result[page] = rows
            result["status"][page] = "ok" if rows else "empty_unverified"
            if page == "thszt" and rows:
                if primary is not None:
                    status = {**result["status"], "kplzt": "timeout"}
                    primary.set_result(dict(result, status=status))
                if all(row["reason"] for row in rows.values()):
                    break
        except CCWError as exc:
            result["status"][page] = str(exc)
            if str(exc) in {"http_401", "http_429", "credential_echo", "unsafe_source"}:
                break
        except Exception:
            result["status"][page] = "source_format"
        if time.monotonic() >= deadline:
            break
    return result
