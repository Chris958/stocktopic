"""Separate intraday vendor observations from verified main-board closes."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

from .market_clock import MarketClock
from .minute_clock import MAX_AGE, minute_slot
from .providers.ccw import CCWError, table_rows

PAGES = ("scqx", "tck")


def count(value):
    if value in (None, "", "--", "-"):
        return None
    raw = str(value).strip().removesuffix("家").removesuffix("只").replace(",", "").strip()
    if not re.fullmatch(r"\d{1,12}(?:\.0+)?", raw):
        raise CCWError("bad_count")
    return int(raw.partition(".")[0])


def breadth(rows, day):
    for row in rows:
        if str(row.get("日期", "")).replace("-", "").replace("/", "") != day:
            continue
        result = {k: count(row.get(v)) for k, v in (
            ("up", "上涨家数"), ("down", "下跌家数"),
            ("limit_up", "非ST涨停家数"), ("limit_down", "非ST跌停家数"),
        )}
        if (result["up"] is None or result["down"] is None
                or not 0 < result["up"] + result["down"] < 20000):
            raise CCWError("bad_count")
        mood = row.get("市场情绪")
        result["mood"] = str(mood).strip()[:128] if mood is not None else ""
        return result
    raise CCWError("wrong_date")


def themes(rows, now):
    result = {}
    for row in rows:
        name = str(row.get("name") or "").strip()[:40]
        if not name or name in result:
            continue
        value = row.get("updated_at")
        stamp = None
        if value:
            try:
                stamp = MarketClock.normalize(datetime.fromisoformat(str(value)))
            except ValueError:
                continue
            if stamp.date() != now.date() or (stamp - now).total_seconds() > 60:
                continue
        result[name] = {"name": name, "heat": count(row.get("heat")),
                        "limit_up": count(row.get("limit_up_count")),
                        "time": stamp.strftime("%H:%M:%S") if stamp else None}
        if len(result) >= 10:
            break
    if not result:
        raise CCWError("no_current_themes")
    return {"items": list(result.values())}


def observe(client, page, day, now):
    data = client.get(page, {"mode": "realtime"}, day=day, now=now)
    rows = table_rows(data)
    value = breadth(rows, day) if page == "scqx" else themes(rows, now)
    stamp = data.get("updated_at") or data.get("fetched_at")
    if page == "scqx":
        value["received_at"] = MarketClock.china_now().isoformat(timespec="seconds")
        value["time_field"] = ("updated_at" if data.get("updated_at")
                               else "fetched_at" if stamp else None)
    return dict(value, timestamp=stamp, captured=now.isoformat(timespec="seconds"))


def sample(db, client, day, slot, now):
    for page in PAGES:
        try:
            data = observe(client, page, day, now)
        except CCWError as exc:
            data = {"error": str(exc)}
        except Exception:
            data = {"error": "invalid_response"}
        with db.connect() as con:
            con.execute("INSERT OR REPLACE INTO ccw_observations VALUES(?,?,?,?)",
                        (day, slot, page, json.dumps(data, ensure_ascii=False)))
            if page == "scqx":
                con.execute("DELETE FROM ccw_observations WHERE page='scqx' AND day < "
                            "(SELECT DISTINCT day FROM ccw_observations WHERE page='scqx' "
                            "ORDER BY day DESC LIMIT 1 OFFSET 59)")
            else:
                con.execute("DELETE FROM ccw_observations WHERE page=? AND day<?",
                            (page, (now - timedelta(days=30)).strftime("%Y%m%d")))


def read_market(db, cfg, now, day=None):
    if not (cfg.radar_enabled and cfg.ccw_radar_enabled and cfg.ccw_api_key
            and cfg.ccw_overview_enabled):
        return {}
    today = now.strftime("%Y%m%d")
    day = day or today
    live = day == today and minute_slot(now) is not None
    result = {}
    with db.connect() as con:
        for page in PAGES:
            rows = con.execute(
                "SELECT slot,payload FROM ccw_observations WHERE day=? AND page=? "
                "ORDER BY slot DESC LIMIT 240", (day, page),
            ).fetchall()
            last_error = None
            for slot, raw in rows:
                data = json.loads(raw)
                if "error" in data:
                    last_error = last_error or data["error"]
                    continue
                ts = data.get("timestamp")
                times = [datetime.fromisoformat(data["captured"])]
                if ts:
                    times.append(MarketClock.normalize(datetime.fromisoformat(ts)))
                fresh = live and not last_error and all(
                    -60 <= (now - t).total_seconds() <= MAX_AGE for t in times
                )
                state = ("live" if ts else "unverified") if fresh else "stale"
                result[page] = dict(data, day=day, slot=slot, state=state, error=last_error)
                break
            if page not in result:
                result[page] = {"day": day, "error": last_error, "state": "waiting"}
    return result
