"""Independent one-minute CCW radar and Tushare close reconciliation."""
from __future__ import annotations

import json
import zlib
from datetime import datetime, timedelta

from .ccw_market import read_market, sample
from .limit_reasons import close_check, history
from .market_clock import MarketClock
from .minute_clock import MAX_AGE, minute_slot, run_minutes
from .providers.ccw import REQUESTS_PER_SECOND, CCWError, Client, transport
from .radar import discover, heat_groups, hot_snapshot
from .theme_attribution import aggregate

STATUS = "radar_job_v2"
RETRYABLE_CLOSE = {
    "http_404", "http_429", "http_500", "http_502", "http_503", "http_504",
    "connection_failed", "timeout", "empty_unverified", "stale",
}


def target(db, now, live):
    day = now.strftime("%Y%m%d")
    opened = db.calendar_status(day)
    if opened and live and minute_slot(now):
        return day, minute_slot(now)
    if opened and live and "0930" <= now.strftime("%H%M") < "1645":
        return None, None  # Preserve the last intraday job through lunch and close.
    if opened and now.strftime("%H%M") >= "1645":
        return day, "close"
    previous = db.previous_trade_date(day)
    if not previous:
        previous = next(iter(db.open_trade_dates(
            (now.date() - timedelta(days=1)).strftime("%Y%m%d"), 1
        )), None)
    return previous, "close"


def rank_feed(provider, day):
    return provider.call(
        "ths_hot", {"trade_date": day, "market": "热股", "is_new": "N"},
        "trade_date,ts_code,rank,rank_time,concept",
    )


def heat_watch(db, provider, now, *, minute=False):
    day = now.strftime("%Y%m%d")
    if not minute_slot(now) or not db.calendar_status(day):
        return None
    cache = json.loads(db.get_metadata("radar_heat") or "{}")
    if cache.get("day") == day and (
        cache.get("slot") == minute_slot(now) if minute else
        0 <= now.timestamp() - cache["checked"] < 1200
    ):
        return cache
    result = {"day": day, "checked": now.timestamp(), "time": None, "ranks": {}, "groups": []}
    try:
        rows = [r for r in rank_feed(provider, day) if r.get("trade_date") == day]
        ranks, stamp = hot_snapshot(rows, day, now.strftime("%H:%M:%S"))
        if not ranks:
            raise ValueError
        groups = heat_groups(rows, db.active_stock_map(), ranks, stamp)
        result.update(time=stamp, ranks=ranks, groups=groups)
    except Exception:
        if cache.get("day") == day and cache.get("time"):
            result = {**cache, "checked": now.timestamp(), "delayed": True}
        else:
            result["unavailable"] = True
    result["slot"] = minute_slot(now)
    db.set_metadata("radar_heat", json.dumps(result))
    return result


def collect(db, provider, client, day, slot, now, watch=None, enrich=False):
    live = slot != "close"
    status, sources = {}, {}
    stamp = None
    until = now.strftime("%H:%M:%S") if day == now.strftime("%Y%m%d") else "23:59:59"
    if not live:
        try:
            bars = provider.call(
                "limit_list_d", {"trade_date": day, "limit_type": "U"},
                "trade_date,ts_code,name,industry,close,first_time,open_times,limit_times,limit",
            )
            if not bars or len(bars) >= 2500 or any(r["trade_date"] != day for r in bars):
                raise ValueError
            sources["limit_list_d"] = bars
            status["limit_list_d"] = "ok"
        except Exception:
            status["limit_list_d"] = "unavailable"
        with db.connect() as con:
            cached = con.execute(
                "SELECT payload FROM sentiment_inputs WHERE day=?", (day,)
            ).fetchone()
        if cached:
            inputs = json.loads(zlib.decompress(cached[0]))
            local = [{"ts_code": code} for code, bar in inputs.items() if bar[1] == 1]
            if local:
                sources = {"sentiment_inputs": local, **sources}
                status["sentiment_inputs"] = "ok"
    if client and not live and enrich:
        try:
            reasons, _ = client.pool(
                day, key="fplztyy", close_today=day == now.strftime("%Y%m%d")
            )
            sources["fplztyy"] = reasons
            status["fplztyy"] = "ok"
        except CCWError as exc:
            status["fplztyy"] = str(exc)
        except Exception:
            status["fplztyy"] = "unavailable"
    if not sources:
        return None, status
    try:
        if watch and watch["day"] == day:
            hot, hot_time = watch["ranks"], watch["time"]
            if watch.get("delayed"):
                hot, hot_time = {}, None
        else:
            hot, hot_time = hot_snapshot(rank_feed(provider, day), day, until)
        status["ths_hot"] = "ok" if hot else "unavailable"
    except Exception:
        hot, hot_time = {}, None
        status["ths_hot"] = "unavailable"
    try:
        data = discover(db, day, sources, hot, until)
    except (ValueError, KeyError, TypeError):
        status["filter"] = "unverified"
        return None, status
    for key in data["rejected"]:
        status[key] = "unverified"
    data.update(day=day, slot=slot, captured=now.isoformat(timespec="seconds"),
                timestamp=stamp, hot_time=hot_time, sources=status)
    if "fplztyy" in sources and status.get("fplztyy") == "ok":
        close_check(db, data, sources["fplztyy"], now)
    return data, status


def tick(db, provider, cfg, now):
    now = MarketClock.normalize(now)
    active = bool(cfg.ccw_radar_enabled and cfg.ccw_api_key)
    watch = heat_watch(db, provider, now, minute=active)
    day, slot = target(db, now, active or cfg.board_quotes_enabled)
    if not day or not slot:
        return
    if slot != "close":
        # The board worker publishes the pool. Never race it with a second producer.
        key = day + "-" + slot
        if active and cfg.ccw_overview_enabled and db.get_metadata("overview_slot") != key:
            db.set_metadata("overview_slot", key)
            sample(db, Client(cfg, db), day, slot, now)
        return
    state = json.loads(db.get_metadata(STATUS) or "{}")
    identity = [day, slot, active, cfg.ccw_overview_enabled]
    today = day == now.strftime("%Y%m%d")
    mode = None
    if slot == "close" and active and cfg.ccw_overview_enabled:
        mode = "realtime" if today else "history"
    previous = state.get("sources", {})
    # Revisit an old failed report once after upgrading or crossing midnight.
    failed_reason = previous.get("fplztyy")
    changed = (mode and state.get("fplztyy_mode") != mode
               and (failed_reason == "http_400" or failed_reason in RETRYABLE_CLOSE))
    if state.get("target") == identity and not changed:
        elapsed = (now - datetime.fromisoformat(state["at"])).total_seconds()
        retry = (today and now.hour < 19 and slot == "close" and active
                 and previous.get("fplztyy") in RETRYABLE_CLOSE)
        complete = state.get("ok") or state.get("kept_close")
        if (complete and not retry) or elapsed < (1800 if retry else 600):
            return
    existing_data = None
    if slot == "close":
        with db.connect() as con:
            existing = con.execute(
                "SELECT payload FROM radar_snapshots WHERE day=? AND slot='close'", (day,)
            ).fetchone()
        if existing:
            existing_data = json.loads(existing[0])
            sources = existing_data["sources"]
            if not active or not cfg.ccw_overview_enabled or sources.get("fplztyy") == "ok":
                return
    client = Client(cfg, db) if active else None
    data, health = collect(db, provider, client, day, slot, now, watch, cfg.ccw_overview_enabled)
    if data and existing_data and active:
        # A late enrichment request must not erase a previously usable close.
        old = existing_data["sources"]
        if any(old.get(k) == "ok" and health.get(k) != "ok"
               for k in (existing_data.get("primary"), "fplztyy")):
            data = None
    if data:
        with db.connect() as con:
            con.execute("INSERT OR REPLACE INTO radar_snapshots VALUES (?,?,?)",
                        (day, slot, json.dumps(data, ensure_ascii=False)))
            con.execute("DELETE FROM radar_snapshots WHERE slot!='close' AND day<?",
                        ((now - timedelta(days=30)).strftime("%Y%m%d"),))
    db.set_metadata(STATUS, json.dumps({
        "target": identity, "ok": bool(data), "at": now.isoformat(),
        "sources": health, "fplztyy_mode": mode, "kept_close": bool(existing_data and not data),
    }))


def publish_board(db, stats, rows):
    """One authoritative pool per complete board batch, including a real zero."""
    day, slot = stats["day"], stats["slot"]
    finished = datetime.fromisoformat(stats["finished"])
    source = stats["source"]
    valid = (stats["bounded"] >= len(rows)*0.98
             and stats["motion"]["state"] in {"baseline", "moving"}
             and minute_slot(finished) == slot
             and (not stats["date_verified"] or
                  finished.timestamp()-stats["oldest"] <= MAX_AGE))
    if not valid:
        db.set_metadata(STATUS, json.dumps({"ok": False, "at": stats["finished"],
                                           "sources": {"board": "stale"}}))
        return
    watch = json.loads(db.get_metadata("radar_heat") or "{}")
    hot = (watch.get("day"), watch.get("slot")) == (day, slot) and not watch.get("delayed")
    sealed = [{"ts_code": code, "close": row["price"], "trade_date": day}
              for code, row in rows.items() if row["limit"] == 1]
    details = {}
    for member in sealed:
        code = member["ts_code"]
        item = rows[code].get("limit_detail")
        if item:
            details[code] = item
            member.update(first_time=item.get("first"), open_times=item.get("opens"),
                          limit_times=item.get("high_days"), limit_detail=item)
    if sealed:
        data = discover(db, day, {"board": sealed}, watch.get("ranks", {}) if hot else {},
                        finished.strftime("%H:%M:%S"))
    else:
        data = dict(pool_size=0, pool_codes=[], primary="board", matched=0, rejected=[],
                    **aggregate({}, {}))
    stamp = (datetime.fromtimestamp(stats["oldest"], finished.tzinfo).isoformat()
             if stats["date_verified"] else None)
    data.update(day=day, slot=slot, captured=stats["finished"], timestamp=stamp,
                hot_time=watch.get("time") if hot else None, board_source=source,
                sources={"board": "ok" if stamp else "time_unverified"})
    if "reason_audit" in stats:
        for code in data["pool_codes"]:
            details.setdefault(code, {"name": rows[code]["name"], "source": "board"})
        data.update(reason_audit=stats["reason_audit"], limit_details=details)
        data["sources"].update(stats["reason_audit"]["status"])
    with db.connect() as con:
        con.execute("INSERT OR REPLACE INTO radar_snapshots VALUES (?,?,?)",
                    (day, slot, json.dumps(data, ensure_ascii=False)))
        con.execute("DELETE FROM radar_snapshots WHERE slot!='close' AND day<?",
                    ((finished - timedelta(days=30)).strftime("%Y%m%d"),))
    db.set_metadata(STATUS, json.dumps({"target": [day, slot], "ok": True,
                                       "at": stats["finished"], "sources": data["sources"]}))


def read(db, cfg, day=None, now=None):
    now = MarketClock.normalize(now or MarketClock.china_now())
    with db.connect() as con:
        row = con.execute(
            "SELECT payload FROM radar_snapshots WHERE (? IS NULL OR day=?) "
            "ORDER BY day DESC, slot DESC LIMIT 1", (day, day)
        ).fetchone()
        usage = con.execute("SELECT calls FROM ccw_usage WHERE day=?",
                            (now.date().isoformat(),)).fetchone()
        paused = con.execute(
            "SELECT 1 FROM ccw_pauses WHERE scope='*' AND resume_at>?",
            (int(now.timestamp()),),
        ).fetchone()
    data = json.loads(row[0]) if row else None
    if data and data.get("limit_details"):
        data["reason_changes"] = history(db, data["day"], until=data["slot"])
    job = json.loads(db.get_metadata(STATUS) or "{}")
    active = bool(cfg.radar_enabled and cfg.ccw_radar_enabled and cfg.ccw_api_key)
    if not data:
        state = "waiting"
    elif data["slot"] == "close":
        state = "close"
    else:
        age = (now - datetime.fromisoformat(data["captured"])).total_seconds()
        stamp = data.get("timestamp")
        if stamp:
            source_time = MarketClock.normalize(datetime.fromisoformat(stamp))
            source_age = (now - source_time).total_seconds()
            age = max(age, source_age)
        current = (cfg.board_quotes_enabled and data.get("primary") == "board"
                   and data["day"] == now.strftime("%Y%m%d") and 0 <= age <= MAX_AGE
                   and job.get("ok") and minute_slot(now) is not None)
        state = ("live" if data["timestamp"] else "unverified") if current else "stale"
    heat = json.loads(db.get_metadata("radar_heat") or "{}")
    if heat.get("day") != now.strftime("%Y%m%d") or day and day != heat.get("day"):
        heat = {}
    heat.pop("ranks", None)
    try:
        protocol = transport(cfg) if active else "off"
    except CCWError:
        protocol = "blocked"
    return {"state": state if cfg.radar_enabled else "disabled", "snapshot": data,
            "transport": protocol, "market": read_market(db, cfg, now, day),
            "heat": heat,
            "job": job, "ccw_active": active, "backup": bool(
                cfg.ccw_backup_enabled and cfg.ccw_api_key and protocol == "https"
            ), "requests_per_second": REQUESTS_PER_SECOND, "calls": usage[0] if usage else 0,
            "blocked": bool(paused)}


async def run_radar(service):
    if not service.settings.radar_enabled:
        return

    def work():
        tick(service.database, service.provider, service.settings, service.clock.china_now())

    await run_minutes(service, work, "Radar")
