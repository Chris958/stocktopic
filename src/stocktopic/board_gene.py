"""Fixed mainboard cohort. Historical height never feeds admission or scoring."""

from __future__ import annotations

import csv
from datetime import datetime
from math import isfinite
from pathlib import Path

from .market_clock import MarketClock
from .market_feedback import PRICE_TOLERANCE, fresh_trade_sample
from .market_scope import is_mainboard

CATEGORY = "board_gene_limit_up"
AS_OF = "2026-12-18"


def _load() -> dict[str, dict]:
    result = {}
    with Path(__file__).with_name("board_gene.csv").open(encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            code = row["code"]
            peak = int(row["peak"])
            if code in result or not is_mainboard(code) or peak < 4:
                raise ValueError(f"Invalid board gene record: {code}")
            result[code] = {**row, "peak": peak}
    return result


WATCHLIST = _load()


def annotate(members):
    for member in members:
        record = WATCHLIST.get(member.get("code"))
        if record:
            member["board_gene_peak"] = record["peak"]


def prefix(day: str) -> str:
    return f"{CATEGORY}:{day}:"


def watch_panel(db, now: datetime):
    day = now.strftime("%Y%m%d")
    active = db.active_stock_map()
    key = prefix(day)
    with db.connect() as con:
        rows = con.execute(
            "SELECT code,created_at FROM alerts WHERE dedupe_key GLOB ?", (key + "*",)
        )
        hits = {
            row["code"]: MarketClock.normalize(
                datetime.fromisoformat(row["created_at"])
            ).isoformat(timespec="seconds")
            for row in rows
        }
    items = [
        {**entry, "name": active.get(code, {}).get("name") or entry["name"],
         "eligible": code in active, "alert_at": hits.get(code)}
        for code, entry in WATCHLIST.items()
    ]
    return {
        "as_of": AS_OF, "date": now.date().isoformat(), "items": items,
        "eligible_count": sum(item["eligible"] for item in items),
        "hit_count": len(hits), "universe_ready": bool(active),
    }


def sealed(price, upper, previous, volume, amount):
    return (
        all(v and isfinite(v) and v > 0 for v in (price, upper, previous, volume, amount))
        and upper > previous and abs(price - upper) < PRICE_TOLERANCE
    )


def realtime_hits(now, quotes, limits):
    if MarketClock.session_name(now) not in {"morning", "afternoon"}:
        return
    for q in quotes:
        if q.code not in WATCHLIST:
            continue
        upper = limits.get(q.code, (None, None))[0]
        if (sealed(q.close, upper, q.pre_close, q.volume, q.amount)
                and fresh_trade_sample(now, MarketClock.normalize(q.captured_at), q.trade_time)):
            yield q.code, q.name, q.close, q.pct_change


def closing_hits(db, day):
    active = db.active_stock_map()
    limits = db.daily_limit_map(datetime.strptime(day, "%Y%m%d").date().isoformat())
    with db.connect() as con:
        rows = con.execute(
            "SELECT code,close,pre_close,volume,amount FROM stock_daily_bars WHERE trade_date=?",
            (day,),
        ).fetchall()
    for row in rows:
        code = row["code"]
        if code not in WATCHLIST or code not in active:
            continue
        upper = limits.get(code, (None, None))[0]
        price, previous = row["close"], row["pre_close"]
        if sealed(price, upper, previous, row["volume"], row["amount"]):
            yield code, active[code]["name"], price, (price / previous - 1) * 100
