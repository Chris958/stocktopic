"""Minute-aligned reason observations. Never promote a stock on a provider row alone."""
from __future__ import annotations

from datetime import datetime

from .market_clock import MarketClock
from .minute_clock import minute_slot
from .providers.ccw import code_of
from .providers.limit_pool import text
from .radar import labels


def history(db, day, code=None, until="close"):
    with db.connect() as con:
        rows = con.execute(
            "SELECT code,slot,source,reason,seen_at FROM limit_reason_history "
            "WHERE day=? AND (? IS NULL OR code=?) AND slot<=? ORDER BY slot,code",
            (day, code, code, until),
        ).fetchall()
    return [dict(row) for row in rows]


def _record(db, day, slot, items):
    """Atomically save transitions only, not repeated reasons or outages."""
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        for code, row in items.items():
            new = (row["reason_source"], row["reason"])
            previous = con.execute(
                "SELECT source,reason FROM limit_reason_history WHERE day=? AND code=? "
                "AND slot<=? ORDER BY slot DESC LIMIT 1", (day, code, slot),
            ).fetchone()
            if new[1] and (not previous or tuple(previous) != new):
                con.execute(
                    "INSERT OR IGNORE INTO limit_reason_history VALUES (?,?,?,?,?,?)",
                    (day, code, slot, row["reason_at"], *new),
                )


def _current(item, day, slot, end):
    if not item:
        return False
    observed = MarketClock.normalize(datetime.fromisoformat(item["seen_at"]))
    return (observed.strftime("%Y%m%d") == day and minute_slot(observed) == slot
            and observed <= end)


def reconcile(db, stats, rows, feed):
    day, slot = stats["day"], stats["slot"]
    end = datetime.fromisoformat(stats["finished"])
    sealed = {c for c, r in rows.items() if r["limit"] == 1}
    ths, kpl = feed["thszt"], feed["kplzt"]
    matched, conflicts, filled = {}, 0, 0
    for code in sorted(sealed):
        main, backup = ths.get(code), kpl.get(code)
        if not _current(main, day, slot, end):
            main = None
        if not _current(backup, day, slot, end):
            backup = None
        if main and (not main["price"] or round(main["price"]*100) !=
                     round(rows[code]["price"]*100)):
            conflicts += 1
            continue
        if not main and not backup:
            continue
        item = dict(main or backup)
        reason = item.get("reason") or ""
        origin = "thszt" if reason else ""
        stamp = item["seen_at"]
        if backup and not reason:
            item.update(board_name=backup.get("board_name"), analysis=backup.get("analysis"))
            if backup.get("analysis"):
                reason, origin = backup["analysis"], "kplzt_xgb"
                stamp = backup["seen_at"]
                filled += 1
        # A sector label is a grouping hint, never a fabricated news explanation.
        tags = labels(reason if origin == "thszt" else item.get("board_name") or "")
        item.update(reason=reason, reason_source=origin, reason_at=stamp if reason else None,
                    tags=sorted(tags)[:12], name=rows[code]["name"])
        matched[code] = item
    audit = dict(status=feed["status"], ths_count=len(ths), kpl_count=len(kpl),
                 ths_only=len(ths.keys()-sealed), board_only=len(sealed-ths.keys()),
                 price_conflicts=conflicts, matched=len(matched), sealed=len(sealed),
                 with_reason=sum(bool(r["reason"]) for r in matched.values()), filled=filled)
    _record(db, day, slot, matched)
    changes = history(db, day, until=slot)
    first = {}
    for change in changes:
        first.setdefault(change["code"], change["seen_at"])
    for code, item in matched.items():
        item["first_seen"] = first.get(code)
        rows[code]["limit_detail"] = item
    stats["reason_audit"] = audit


def close_check(db, data, reasons, now):
    latest = {}
    for change in history(db, data["day"], until="15:00"):
        latest[change["code"]] = change
    pool = set(data["pool_codes"])
    review = []
    for row in reasons:
        code = code_of(row.get("代码") or row.get("ts_code") or row.get("stock_code"))
        reason = text(row.get("涨停原因"), 600)
        if not reason or code not in pool:
            continue
        prior = latest.get(code, {})
        before = prior.get("reason")
        review.append(dict(code=code, before=before, after=reason, origin=prior.get("source"),
                           state="missing" if not before else "same" if before == reason
                           else "different"))
    data["reason_review"] = review
    data["checked_at"] = now.isoformat(timespec="seconds")
