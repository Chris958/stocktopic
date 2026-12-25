"""Convert a completed main-board batch for the existing discovery engine."""
from __future__ import annotations

from datetime import datetime, timedelta

from .domain import Quote
from .market_clock import MarketClock
from .minute_clock import MAX_AGE, minute_slot


def usable(stats, now):
    """Return a blocking reason, or an empty string. TCP has no exchange clock."""
    if stats.get("state") != "ok":
        return stats.get("error") or "waiting"
    start = MarketClock.normalize(datetime.fromisoformat(stats["started"]))
    end = MarketClock.normalize(datetime.fromisoformat(stats["finished"]))
    if (not minute_slot(now) or stats["day"] != now.strftime("%Y%m%d")
            or start.date() != now.date() or not start <= end <= now
            or minute_slot(start) != stats["slot"] or minute_slot(end) != stats["slot"]
            or MarketClock.session_name(start) != MarketClock.session_name(now)
            or (now - start).total_seconds() > MAX_AGE):
        return "expired"
    if not stats["accepted"] or stats["bounded"] < stats["accepted"] * 0.98:
        return "limits"
    motion = stats.get("motion", {}).get("state")
    if motion not in ("moving", "baseline"):
        return motion or "unknown_motion"
    if stats.get("date_verified"):
        if now.timestamp()-stats["oldest"] > MAX_AGE or stats["newest"] > now.timestamp()+20:
            return "source_stale"
    elif stats["source"] != "dcag_tcp" or motion != "moving":
        return "baseline"
    return ""


def convert(rows, captured, limits):
    quotes = []
    for code, row in rows.items():
        upper, lower = limits.get(code, (None, None))
        if not upper or not lower or row.get("limit") is None:
            continue
        o, h, low, price = (row[k] for k in ("open", "high", "low", "price"))
        amount, hands = row["amount"], row["total_hands"]
        if (not o or not h or not low or not lower <= low <= min(o, price)
                or not max(o, price) <= h <= upper or not amount or not hands):
            continue
        stamp = row["timestamp"]
        quotes.append(Quote(
            code=code, name=row["name"], pre_close=row["previous_close"],
            open=o, high=h, low=low, close=price, volume=int(hands * 100),
            amount=amount, trades=0, captured_at=captured,
            trade_time=datetime.fromtimestamp(stamp, captured.tzinfo).isoformat() if stamp else "",
        ))
    return quotes


def five_minute_history(db, now):
    """Exact earlier slots only. Missing 5m or lunch gaps never become 1m returns."""
    slots = [(now-timedelta(minutes=n)).strftime("%H:%M") for n in (5, 10)]
    result = {}
    with db.connect() as con:
        for row in con.execute(
            "SELECT code,slot,captured_at,close,high,amount,trades FROM quote_snapshots "
            "WHERE trade_date=? AND slot IN (?,?) ORDER BY slot DESC",
            (now.date().isoformat(), *slots),
        ):
            if row["slot"] == slots[0] or row["code"] in result:
                result.setdefault(row["code"], []).append(dict(row))
    return result
