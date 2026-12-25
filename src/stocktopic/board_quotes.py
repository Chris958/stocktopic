"""Single board producer. Publish complete snapshots before downstream consumption."""
from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import zlib
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from datetime import datetime

from .limit_reasons import reconcile
from .market_clock import MarketClock
from .minute_clock import MAX_AGE, minute_slot, previous_slot, run_minutes
from .minute_research import pulse, research
from .providers.board import identity, pages, profile, quote, route
from .providers.ccw import CCWError, Client
from .providers.dcag_codec import tcp_pages
from .providers.limit_pool import fetch_pool
from .radar_sync import publish_board

logger = logging.getLogger(__name__)
MIN_COUNT = 2000
MIN_COVERAGE = 0.98


def cache_path(db, cfg=None):
    suffix = ".dcag.sqlite3" if cfg and cfg.board_source == "dcag_tcp" else ".board.sqlite3"
    return db.path.with_name(db.path.name + suffix)


def open_cache(db, cfg=None):
    con = sqlite3.connect(cache_path(db, cfg), timeout=5)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE IF NOT EXISTS scans(
        day TEXT, slot TEXT, summary TEXT NOT NULL, payload BLOB, PRIMARY KEY(day,slot))""")
    con.execute("""CREATE TABLE IF NOT EXISTS minute_pairs(
        day TEXT, slot TEXT, payload TEXT NOT NULL, PRIMARY KEY(day,slot))""")
    return con


def trim_cache(con):
    # The research history needs only the minute summary, never the large stock blob.
    oldest = "(SELECT DISTINCT day FROM scans ORDER BY day DESC LIMIT 3)"
    con.execute("DELETE FROM minute_pairs WHERE day NOT IN " + oldest)
    con.execute("UPDATE scans SET payload=NULL WHERE payload IS NOT NULL AND day NOT IN "
                + oldest)
    con.execute("DELETE FROM scans WHERE day NOT IN "
                "(SELECT DISTINCT day FROM scans ORDER BY day DESC LIMIT 60)")


def active(now):
    return minute_slot(now) is not None


def summarize(universe, limits, batches, now, stats):
    undated = stats.get("source") == "dcag_tcp"
    seen, valid = set(), {}
    stats.update(expected=len(universe), received=0, matched=0, accepted=0, pages=0, rejected={})
    for batch in batches:
        stats["pages"] += 1
        for raw in batch:
            code = identity(raw)
            if code in seen:
                raise CCWError("duplicate_code")
            seen.add(code)
            stats["received"] += 1
            if code not in universe:
                continue
            stats["matched"] += 1
            row = quote(raw, code, universe[code]["name"], now, stats["rejected"],
                        undated=undated)
            if row:
                valid[code] = row
                stats["accepted"] += 1
    stats["coverage"] = round(len(valid) / max(1, len(universe)) * 100, 2)
    if len(valid) < MIN_COUNT or len(valid) < len(universe) * MIN_COVERAGE:
        raise CCWError("low_coverage")
    up = down = touches = sealed = failed = falling = bounded = 0
    for code, row in valid.items():
        up += row["change_percent"] > 0
        down += row["change_percent"] < 0
        cap, floor = limits.get(code, (None, None))
        row["limit"] = None
        if not cap or not floor or not cap > floor > 0:
            continue
        last = round(row["price"] * 100)
        top, bottom = round(cap * 100), round(floor * 100)
        if not bottom <= last <= top:
            continue
        bounded += 1
        row["limit"] = int(last == top) - int(last == bottom)
        sealed += last == top
        falling += last == bottom
        touched = last == top or round((row["high"] or 0) * 100) == top
        touches += touched
        failed += touched and last != top
    newest = None if undated else max(row["timestamp"] for row in valid.values())
    oldest = None if undated else min(row["timestamp"] for row in valid.values())
    stats["date_verified"] = not undated
    stats.update(up=up, down=down, flat=len(valid)-up-down, bounded=bounded,
                 limit_up=sealed if bounded else None, limit_down=falling if bounded else None,
                 touched=touches if bounded else None, opened=failed if bounded else None,
                 oldest=oldest, newest=newest)
    return valid


def _previous(con, day, slot):
    row = con.execute("SELECT summary,payload FROM scans WHERE day=? AND slot=?",
                      (day, previous_slot(day, slot))).fetchone()
    if not row or not row[1]:
        return {}, {}
    return json.loads(row[0]), json.loads(zlib.decompress(row[1]))


def pair_minute(db, cfg, day, slot):
    """Called after each independent commit. The second finisher has both snapshots."""
    if not (cfg.radar_enabled and cfg.board_quotes_enabled
            and cache_path(db, cfg).is_file()):
        return
    try:
        with closing(open_cache(db, cfg)) as cache, cache:
            if cache.execute("SELECT 1 FROM minute_pairs WHERE day=? AND slot=?",
                             (day, slot)).fetchone():
                return
            current = cache.execute("SELECT summary,payload FROM scans WHERE day=? AND slot=?",
                                    (day, slot)).fetchone()
            if not current or not current[1]:
                return
            with db.connect() as con:
                radar = con.execute("SELECT payload FROM radar_snapshots WHERE day=? AND slot=?",
                                    (day, slot)).fetchone()
                if not radar:
                    return
                prev = con.execute("SELECT payload FROM radar_snapshots WHERE day=? AND slot=?",
                                   (day, previous_slot(day, slot))).fetchone()
            stats = json.loads(current[0])
            if "motion" not in stats:
                return
            last, prior = _previous(cache, day, slot)
            if last.get("source") != stats["source"]:
                prior, prev = {}, None
            data = research(db, stats, json.loads(zlib.decompress(current[1])),
                            json.loads(radar[0]), prior, json.loads(prev[0]) if prev else {})
            if data:
                cache.execute("INSERT OR IGNORE INTO minute_pairs VALUES(?,?,?)",
                              (day, slot, json.dumps(data, ensure_ascii=False)))
    except Exception as exc:
        logger.warning("Minute comparison unavailable (%s)", type(exc).__name__)


def read_pair(db, cfg, board, radar, now=None):
    """A scan may be in flight. Only return a complete matching pair with its own time."""
    snap = board.get("snapshot")
    pool = radar.get("snapshot")
    if (not snap or not pool or not snap.get("motion")
            or pool.get("primary") != "board" or snap["day"] != pool["day"]
            or radar["state"] not in ("live", "unverified")
            or board["state"] not in ("live", "unverified", "collecting")):
        return None
    now = MarketClock.normalize(now or MarketClock.china_now())
    if not active(now) or snap["day"] != now.strftime("%Y%m%d"):
        return None
    try:
        path = cache_path(db, cfg).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(path, uri=True, timeout=1)) as con:
            row = con.execute("SELECT payload FROM minute_pairs WHERE day=? AND slot=?",
                              (snap["day"], min(snap["slot"], pool["slot"]))).fetchone()
        if row:
            data = json.loads(row[0])
            times = [data["finished"], data["captured"]]
            if data.get("source_time"):
                times.append(data["source_time"])
            if all(-60 <= (now - MarketClock.normalize(datetime.fromisoformat(t))).total_seconds()
                   <= MAX_AGE for t in times):
                return data
    except (sqlite3.Error, KeyError, TypeError, ValueError):
        logger.warning("Minute snapshot unavailable")
    return None


def tick(db, cfg, now=None, *, executor=None):
    started = MarketClock.normalize(now or MarketClock.china_now())
    if not cfg.board_quotes_enabled or not active(started):
        return
    day, slot = started.strftime("%Y%m%d"), minute_slot(started)
    if not db.calendar_status(day):
        return
    stats = {"day": day, "slot": slot, "started": started.isoformat(timespec="seconds"),
             "state": "collecting", "source": cfg.board_source}
    with closing(open_cache(db, cfg)) as con, con:
        prev = con.execute("SELECT summary FROM scans WHERE day=? ORDER BY slot DESC LIMIT 1",
                           (day,)).fetchone()
        last = json.loads(prev[0]) if prev else {}
        if last.get("stop_day") or last.get("slot") == slot:
            return
        if last.get("dcag"):
            stats["dcag"] = last["dcag"]
        if not con.execute("INSERT OR IGNORE INTO scans VALUES(?,?,?,NULL)",
                           (day, slot, json.dumps(stats))).rowcount:
            return
        if not prev:
            trim_cache(con)
    payload = None
    try:
        if shutil.disk_usage(db.path.parent).free < 1024**3:
            raise CCWError("low_disk")
        universe = db.active_stock_map()
        if len(universe) < MIN_COUNT:
            raise CCWError("universe_incomplete")
        extra = None
        if (executor and cfg.ccw_limit_pool_enabled and cfg.ccw_radar_enabled
                and cfg.ccw_api_key and cfg.radar_enabled):
            primary = Future()
            extra = executor.submit(fetch_pool, Client(cfg, db), day, primary)
        limits = db.daily_limit_map(started.date().isoformat())

        def fetch():
            if stats["source"] == "dcag_tcp":
                stats.update(dcag={"form": "tcp"}, date_verified=False, retries=0)
                stream = tcp_pages(cfg.dcag_plan, progress=stats)
            else:
                if not stats.get("fallback_reason"):
                    if not stats.get("dcag") and cfg.ccw_radar_enabled and cfg.ccw_api_key:
                        stats["dcag"] = profile(Client(cfg, db))
                    stats["source"] = route(stats.get("dcag", {}))
                stream = pages(stats["source"], progress=stats)
            batches = list(stream)
            end = MarketClock.normalize(now or MarketClock.china_now())
            return end, summarize(universe, limits, batches, end, stats)

        try:
            finished, rows = fetch()
        except CCWError as exc:
            if not (cfg.board_fallback_enabled and stats["source"] == "dcag_tcp"
                    and str(exc) in {"tcp_timeout", "tcp_connection_failed", "tcp_short_frame",
                                     "partial_page", "total_changed", "low_coverage"}
                    and minute_slot(now or MarketClock.china_now()) == slot):
                raise
            # No credentials, no mixed pages, no retry on auth/rate/security failures.
            stats.update(source="eastmoney_https", fallback_reason=str(exc), retries=0)
            finished, rows = fetch()
        if (not active(finished) or finished.date() != started.date()
                or (stats["date_verified"] and finished.timestamp() - stats["oldest"] > 600)
                or (finished - started).total_seconds() > 180):
            raise CCWError("expired")
        with closing(open_cache(db, cfg)) as con:
            old, prior = _previous(con, day, slot)
        if old.get("source") != stats["source"]:
            old, prior = {}, {}
        pulse(rows, stats, prior, old)
        feed = None
        if extra is not None:
            try:
                wait = min(3.0, max(0.0, 57-finished.second))
                feed = extra.result(timeout=wait)
            except Exception:
                extra.cancel()
                if primary.done():
                    feed = primary.result()
                else:
                    stats["reason_audit"] = {"status": {"thszt": "unavailable"}}
            finished = MarketClock.normalize(now or MarketClock.china_now())
        stats.update(state="ok", finished=finished.isoformat(timespec="seconds"),
                     elapsed=round((finished-started).total_seconds(), 1))
        if (feed and finished.date() == started.date() and minute_slot(finished) == slot
                and stats["bounded"] >= len(rows)*0.98
                and stats["motion"]["state"] in {"baseline", "moving"}
                and (not stats["date_verified"]
                     or finished.timestamp()-stats["oldest"] <= MAX_AGE)):
            try:
                reconcile(db, stats, rows, feed)
            except Exception as exc:
                logger.warning("Reason enrichment skipped (%s)", type(exc).__name__)
                stats["reason_audit"] = {"status": {"thszt": "unavailable"}}
        payload = zlib.compress(json.dumps(rows, ensure_ascii=False).encode(), 3)
    except CCWError as exc:
        stats.update(state="failed", error=str(exc))
        if str(exc) in {"http_401", "http_403", "http_429", "redirect_blocked", "low_disk"}:
            stats["stop_day"] = True
    except Exception as exc:
        logger.warning("Board snapshot skipped (%s)", type(exc).__name__)
        stats.update(state="failed", error="collection_failed")
    with closing(open_cache(db, cfg)) as con, con:
        con.execute("UPDATE scans SET summary=?,payload=? WHERE day=? AND slot=?",
                    (json.dumps(stats), payload, day, slot))
    if payload:
        if cfg.radar_enabled:
            publish_board(db, stats, rows)
            pair_minute(db, cfg, day, slot)


def read(db, cfg, now=None, *, include_rows=False):
    if not cfg.board_quotes_enabled:
        return {"state": "disabled"}
    now = MarketClock.normalize(now or MarketClock.china_now())
    day = now.strftime("%Y%m%d")
    path = cache_path(db, cfg)
    if not path.is_file():
        return {"state": "waiting", "source": cfg.board_source}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=1)) as con:
            recent = con.execute("SELECT summary FROM scans WHERE day=? ORDER BY slot DESC LIMIT 1",
                                 (day,)).fetchone()
            columns = "summary,payload" if include_rows else "summary"
            good = con.execute(f"SELECT {columns} FROM scans WHERE day=? AND payload IS NOT NULL "
                               "ORDER BY slot DESC LIMIT 1", (day,)).fetchone()
        if not recent:
            return {"state": "waiting", "source": cfg.board_source}
        job = json.loads(recent[0])
        if not good:
            return {"state": job["state"], "job": job}
        data = json.loads(good[0])
        state = "stale"
        if (job["state"] == "collecting" and active(now)
                and (now - datetime.fromisoformat(job["started"])).total_seconds() <= 180):
            state = "collecting"
        if active(now) and job["state"] == "ok":
            if data["source"] == "dcag_tcp":
                age = (now - datetime.fromisoformat(data["started"])).total_seconds()
                if 0 <= age <= MAX_AGE:
                    state = "unverified"
            elif (now.timestamp() - data["oldest"] <= MAX_AGE
                  and data["newest"] <= now.timestamp() + 60):
                state = "live"
        if state in ("live", "unverified") and data.get("motion", {}).get("state") in (
                "regressed", "frozen"):
            state = "suspect"
        result = {"state": state, "job": job, "snapshot": data}
        if include_rows:
            result["rows"] = json.loads(zlib.decompress(good[1]))
        return result
    except (sqlite3.Error, ValueError, KeyError, zlib.error):
        return {"state": "failed", "job": {"error": "cache_error"}}


async def run_board(service):
    if not service.settings.board_quotes_enabled:
        return
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="limit-pool")
    try:
        def work():
            tick(service.database, service.settings, executor=executor)
        await run_minutes(service, work, "Board")
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
