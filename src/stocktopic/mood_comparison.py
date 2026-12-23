"""Compare existing main-board pulses with the original CCW scqx field, without network I/O."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from statistics import mean

from .board_quotes import cache_path
from .market_clock import MarketClock
from .minute_clock import minute_slot, previous_slot
from .minute_research import PULSE_MODEL

logger = logging.getLogger(__name__)
VALUE = re.compile(r"([+-]?(?:[0-9]{1,12}(?:[.][0-9]{1,12})?|[.][0-9]{1,12}))\s*(分|%|％)?")


def parse_mood(raw):
    """Preserve zero, units and labels. Never infer a scale from observed extrema."""
    text = str(raw).strip() if raw is not None else ""
    if text.lower() in {"", "-", "--", "—", "null", "none", "nan", "n/a"}:
        return None, "missing"
    match = VALUE.fullmatch(text)
    if not match:
        return None, "label"
    return float(match[1]), {"分": "points", "%": "percent", "％": "percent"}.get(
        match[2], "number"
    )


def at_slot(value, day, slot):
    try:
        dt = MarketClock.normalize(datetime.fromisoformat(value))
        return dt.strftime("%Y%m%d") == day and minute_slot(dt) == slot
    except (TypeError, ValueError):
        return False


def observation(day, slot, board, ccw):
    raw = ccw.get("mood")
    value, kind = parse_mood(raw)
    stamp = ccw.get("timestamp")
    local = board.get("pulse")
    reason = None
    if board.get("state") != "ok" or local is None:
        reason = "local"
    elif kind == "missing" or ccw.get("error"):
        reason = "vendor"
    elif not all(at_slot(t, day, slot) for t in (
            board.get("started"), board.get("finished"), ccw.get("captured"),
            ccw.get("received_at") or ccw.get("captured"))):
        reason = "late"
    elif stamp and not at_slot(stamp, day, slot):
        reason = "source_lag"
    return {"day": day, "slot": slot, "local": local, "raw": raw, "value": value,
            "kind": kind, "reason": reason, "stamp": stamp, "time_field": ccw.get("time_field"),
            "source": board.get("source"), "finished": board.get("finished"),
            "date_verified": bool(board.get("date_verified")), "started": board.get("started"),
            "captured": ccw.get("captured"), "vendor_error": ccw.get("error"),
            "received_at": ccw.get("received_at"), "count": board.get("accepted"),
            "advance_rate": board.get("advance_rate"), "failed_rate": board.get("failed_rate"),
            "limit_up": board.get("limit_up"), "limit_down": board.get("limit_down"),
            "ccw_up": ccw.get("up"), "ccw_down": ccw.get("down"),
            "ccw_limit_up": ccw.get("limit_up"), "ccw_limit_down": ccw.get("limit_down"),
            "direction": None}


def summarize(rows):
    """Only compare adjacent, non-flat changes within the same session and unit."""
    totals = Counter()
    daily = defaultdict(Counter)
    labels = defaultdict(list)
    latest = previous = None
    for row in rows:
        day, slot = row["day"], row["slot"]
        counts = daily[day]
        counts["observed"] += 1
        row["direction"] = None
        if row["reason"]:
            counts[row["reason"]] += 1
            previous = None
            continue
        counts["paired"] += 1
        latest = row
        if not row["stamp"]:
            counts["no_stamp"] += 1
        if row["kind"] == "label":
            labels[row["raw"]].append(row["local"])
            counts["labels"] += 1
            previous = None
            continue
        counts["numeric"] += 1
        if (previous and previous["day"] == day and previous["slot"] == previous_slot(day, slot)
                and previous["kind"] == row["kind"] and previous["source"] == row["source"]):
            a = row["local"] - previous["local"]
            b = row["value"] - previous["value"]
            direction = "flat" if not a or not b else "same" if a*b > 0 else "opposite"
            counts[direction] += 1
            if row["stamp"] and previous["stamp"]:
                counts["stamped_" + direction] += 1
            row.update(direction=direction, local_delta=round(a, 2), vendor_delta=round(b, 12))
        previous = row

    def metrics(counts):
        moves = counts["same"] + counts["opposite"]
        result = {k: counts[k] for k in (
            "observed", "paired", "numeric", "labels", "no_stamp", "same", "opposite", "flat",
            "local", "vendor", "late", "source_lag",
        )}
        stamped = counts["stamped_same"] + counts["stamped_opposite"]
        return dict(result, moves=moves, stamped_moves=stamped,
                    stamped_agreement=round(100*counts["stamped_same"]/stamped, 1)
                    if stamped else None,
                    agreement=round(100*counts["same"]/moves, 1) if moves else None)

    for counts in daily.values():
        totals.update(counts)
    return {"days": sum(c["paired"] > 0 for c in daily.values()), "latest": latest,
            "daily": [dict(day=d, **metrics(c)) for d, c in reversed(daily.items())],
            "by_label": [{"label": key, "count": len(v), "local_mean": round(mean(v), 1)}
                         for key, v in sorted(labels.items(), key=lambda t: -len(t[1]))],
            **metrics(totals)}


def read_comparison(db, cfg, days=20, *, detail=False, now=None):
    now = MarketClock.normalize(now or MarketClock.china_now())
    result = {"model": PULSE_MODEL, "window": days, "state": "waiting"}
    if not (cfg.board_quotes_enabled and cfg.radar_enabled and cfg.ccw_api_key
            and cfg.ccw_radar_enabled and cfg.ccw_overview_enabled):
        return dict(result, state="disabled")
    path = cache_path(db, cfg)
    if not path.is_file():
        return result
    try:
        with db.connect() as main:
            dates = [r[0] for r in main.execute(
                "SELECT cal_date FROM trading_calendar WHERE is_open=1 AND cal_date<=? "
                "ORDER BY cal_date DESC LIMIT ?", (now.strftime("%Y%m%d"), days))]
            if not dates:
                return result
            bounds = dates[-1], dates[0]
            vendor = {(d, s): json.loads(raw) for d, s, raw in main.execute(
                "SELECT day,slot,payload FROM ccw_observations WHERE page='scqx' "
                "AND day BETWEEN ? AND ?", bounds)}
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True,
                                     timeout=1)) as con:
            scans = con.execute("SELECT day,slot,summary FROM scans WHERE day BETWEEN ? AND ? "
                                "ORDER BY day,slot", bounds).fetchall()
        rows = []
        for day, slot, raw in scans:
            board = json.loads(raw)
            if (day not in dates or board.get("pulse_model", "breadth-50-30-20-v1") != PULSE_MODEL
                    or "pulse" not in board or board.get("state") != "ok"):
                continue
            rows.append(observation(day, slot, board, vendor.get((day, slot), {})))
        report = summarize(rows)
        if rows:
            result["state"] = "tracking"
        result.update(report)
        if detail:
            result["rows"] = rows
        else:
            result["recent"] = rows[-12:][::-1]
            result["by_label"] = result["by_label"][:10]
        return result
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        logger.warning("Minute comparison unavailable")
        return dict(result, state="unavailable")
