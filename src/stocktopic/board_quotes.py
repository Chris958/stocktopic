"""Separate research snapshots. No writes to the formal quote, theme or order tables."""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sqlite3
import zlib
from contextlib import closing
from datetime import datetime

from .market_clock import MarketClock
from .providers.board import identity, pages, profile, quote, route
from .providers.ccw import CCWError, Client
from .providers.dcag_codec import tcp_pages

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
    return con


def active(now):
    return MarketClock.session_name(now) in ("morning", "afternoon")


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


def tick(db, cfg, now=None):
    started = MarketClock.normalize(now or MarketClock.china_now())
    if not cfg.board_quotes_enabled or not active(started):
        return
    day, slot = started.strftime("%Y%m%d"), MarketClock.five_minute_slot(started)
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
        con.execute("DELETE FROM scans WHERE day NOT IN "
                    "(SELECT DISTINCT day FROM scans ORDER BY day DESC LIMIT 3)")
    payload = None
    try:
        if shutil.disk_usage(db.path.parent).free < 1024**3:
            raise CCWError("low_disk")
        universe = db.active_stock_map()
        if len(universe) < MIN_COUNT:
            raise CCWError("universe_incomplete")
        if cfg.board_source == "dcag_tcp":
            stats.update(dcag={"form": "tcp"}, date_verified=False, retries=0)
            stream = tcp_pages(cfg.dcag_plan, progress=stats)
        else:
            if not stats.get("dcag") and cfg.ccw_radar_enabled and cfg.ccw_api_key:
                stats["dcag"] = profile(Client(cfg, db))
            stats["source"] = route(stats.get("dcag", {}))
            stream = pages(stats["source"], progress=stats)
        limits = db.daily_limit_map(started.date().isoformat())
        # A later page can legitimately be more than 60s newer than the first.
        # Evaluate the whole batch at arrival, still enforcing the 10-minute TTL.
        batches = []
        for batch in stream:
            batches.append(batch)
            stats["pages"] = len(batches)
        finished = MarketClock.normalize(now or MarketClock.china_now())
        rows = summarize(universe, limits, batches, finished, stats)
        if (not active(finished) or finished.date() != started.date()
                or (stats["date_verified"] and finished.timestamp() - stats["oldest"] > 600)
                or (finished - started).total_seconds() > 180):
            raise CCWError("expired")
        stats.update(state="ok", finished=finished.isoformat(timespec="seconds"))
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
        state = "collecting" if job["state"] == "collecting" else "stale"
        if active(now) and job["state"] == "ok":
            if data["source"] == "dcag_tcp":
                age = (now - datetime.fromisoformat(data["finished"])).total_seconds()
                if 0 <= age <= 600:
                    state = "unverified"
            elif (now.timestamp() - data["oldest"] <= 600
                  and data["newest"] <= now.timestamp() + 60):
                state = "live"
        result = {"state": state, "job": job, "snapshot": data}
        if include_rows:
            result["rows"] = json.loads(zlib.decompress(good[1]))
        return result
    except (sqlite3.Error, ValueError, KeyError, zlib.error):
        return {"state": "failed", "job": {"error": "cache_error"}}


async def run_board(service):
    if not service.settings.board_quotes_enabled:
        return
    stop = service._stop_event
    while not stop.is_set():
        try:
            await asyncio.to_thread(tick, service.database, service.settings)
        except Exception as exc:
            logger.warning("Board worker failed (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), 30)
        except TimeoutError:
            pass
