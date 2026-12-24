"""Resumable, independent close history. Running this module prints a read-only audit."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import zlib
from datetime import date, timedelta

from .config import Settings
from .db import Database
from .market_clock import MarketClock
from .market_scope import is_mainboard
from .providers.ccw import Client
from .providers.tushare import TushareError
from .sentiment import WINDOW, measure

DAYS = 250
DEPTH = DAYS + WINDOW + 15
STATUS = "sentiment_close_v1"
logger = logging.getLogger(__name__)


class Incomplete(ValueError):
    """Messages are static and safe to display. Never include upstream error text."""


def cutoff(now):
    now = MarketClock.normalize(now)
    return now.date() - timedelta(days=(now.hour, now.minute) < (16, 10))


def trading_days(provider, end):
    start = end - timedelta(days=559)
    data = provider.trade_calendar(start.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
    calendar = {str(v["cal_date"]): str(v["is_open"]) for v in data}
    days = []
    for i in range(560):
        day = (start + timedelta(days=i)).strftime("%Y%m%d")
        if calendar.get(day) not in ("0", "1"):
            raise Incomplete("交易日历不完整")
        if calendar[day] == "1":
            days.append(day)
    if len(days) < DEPTH:
        raise Incomplete("交易日不足")
    return days[-DEPTH:]


def audit(db):
    result = {}
    with db.connect() as con:
        for table, col in (
            ("trading_calendar", "cal_date"), ("stock_daily_bars", "trade_date"),
            ("daily_limits", "trade_date"), ("quote_snapshots", "trade_date"),
            ("sentiment_inputs", "day"), ("sentiment_reports", "day"),
        ):
            if not con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone():
                result[table] = None
                continue
            where = "WHERE is_open=1" if table == "trading_calendar" else ""
            # Group over the date-leading indexes, outside HTTP and startup paths.
            row = con.execute(
                f"SELECT min(d), max(d), count(*), min(n), max(n) FROM "
                f"(SELECT {col} AS d, count(*) AS n FROM {table} {where} GROUP BY {col})"
            ).fetchone()
            result[table] = dict(zip(("start", "end", "days", "min", "max"), row, strict=True))
    return result


def indexed(rows, day):
    result = {}
    for row in rows:
        code = row["ts_code"]
        if str(row["trade_date"]).replace("-", "") != day:
            raise Incomplete("行情日期不一致")
        if is_mainboard(code):
            if code in result:
                raise Incomplete("主板代码重复")
            result[code] = row
    return result


def cents(value):
    return round(float(value or 0) * 100)


def clean(bars, limits, exclude):
    eligible = bars.keys() - exclude
    expected = limits.keys() - exclude
    common = eligible & expected
    coverage = len(common) / max(len(eligible), len(expected), 1)
    if len(common) < 2000 or coverage < 0.99:
        raise Incomplete("日线与涨跌停价覆盖不足")
    rows = {}
    for code in sorted(common):
        bar, limit = bars[code], limits[code]
        upper, lower = cents(limit["up_limit"]), cents(limit["down_limit"])
        close, high = cents(bar["close"]), cents(bar["high"])
        pre = cents(bar["pre_close"])
        if not 0 < lower < pre < upper or upper > pre * 1.11 + 1:
            continue
        if not lower <= close <= high <= upper or not float(bar["vol"] or 0) > 0:
            continue
        pct = round((close / pre - 1) * 100, 4)
        rows[code] = [pct, int(close == upper) - int(close == lower), high == upper]
    if len(rows) < 2000 or len(rows) < 0.99 * len(common):
        raise Incomplete("有效主板行情不足")
    return rows, {"matched": len(common), "coverage": round(coverage * 100, 2),
                  "excluded": len(common) - len(rows), "eligible": len(rows)}


def load_inputs(db, provider, day, names, backup=None):
    st = provider.call("stock_st", {"trade_date": day}, "ts_code,trade_date,name")
    suspended = provider.call(
        "suspend_d", {"trade_date": day}, "ts_code,trade_date,suspend_type,suspend_timing"
    )
    risk = set(indexed(st, day))
    if not risk or len(st) >= 1000:
        raise Incomplete("ST 历史名单缺失或被截断")
    # One stock can have multiple intraday halts. Exclude only full-day suspensions.
    if any(str(r["trade_date"]).replace("-", "") != day for r in suspended):
        raise Incomplete("停复牌日期不一致")
    pauses = {s["ts_code"] for s in suspended if is_mainboard(s["ts_code"])
              and s["suspend_type"] == "S" and not s.get("suspend_timing")}
    retiring = {r["ts_code"] for r in names if str(r["start_date"]) <= day
                and day <= str(r.get("end_date") or "99991231")}
    exclude = risk | pauses | retiring
    local = db.daily_bars_for_date(day)
    bars = {b["code"]: {**b, "vol": b["volume"]} for b in local if is_mainboard(b["code"])}
    limits = {c: {"up_limit": u, "down_limit": d}
              for c, (u, d) in db.daily_limit_map(date.fromisoformat(day).isoformat()).items()
              if is_mainboard(c)}
    try:
        rows, quality = clean(bars, limits, exclude)
        source = "local"
    except Incomplete:
        limits = indexed(provider.sentiment_limits(day), day)
        try:
            bars = indexed(provider.sentiment_daily(day), day)
            rows, quality = clean(bars, limits, exclude)
            source = "tushare"
        except (TushareError, KeyError, TypeError, ValueError):
            if backup is None:
                raise
            bars = indexed(backup.daily(day, limits), day)
            rows, quality = clean(bars, limits, exclude)
            source = "ccw.rx+tushare.stk_limit"
    quality.update(st=len(risk), suspended=len(pauses), retiring=len(retiring), source=source)
    return rows, quality


def rebuild(db, days):
    history, reports = [], []
    prior, broken = {}, {}
    with db.connect() as con:
        for day in days:
            row = con.execute(
                "SELECT payload,quality FROM sentiment_inputs WHERE day=?", (day,)
            ).fetchone()
            if row is None:
                prior, broken = {}, {}
                history.append({})
                continue
            rows = json.loads(zlib.decompress(row[0]))
            stats, detail, prior, broken = measure(day, rows, prior, broken, history)
            history.append(stats)
            if day >= days[-min(DAYS, len(days))]:
                detail["quality"] = json.loads(row[1])
                reports.append((day, json.dumps(stats), json.dumps(detail)))
        # Publish the entire curve atomically, including explicit gaps in the calendar.
        con.execute("DELETE FROM sentiment_reports")
        con.executemany("INSERT INTO sentiment_reports VALUES(?,?,?)", reports)
        con.execute(
            "INSERT OR REPLACE INTO metadata VALUES(?,?,?)",
            ("sentiment_dates", json.dumps(days[-DAYS:]), MarketClock.china_now().isoformat()),
        )


def status(db):
    return json.loads(db.get_metadata(STATUS) or "{}")


def read_overview(db):
    """Read one close and a narrow 20-session curve without loading stock-level detail."""
    with db.connect() as con:
        con.execute("BEGIN")
        meta = dict(con.execute(
            "SELECT key,value FROM metadata WHERE key IN (?,?)", (STATUS, "sentiment_dates")
        ))
        job = json.loads(meta.get(STATUS, "{}"))
        dates = json.loads(meta.get("sentiment_dates", "[]"))
        row = con.execute(
            "SELECT day,stats FROM sentiment_reports ORDER BY day DESC LIMIT 1"
        ).fetchone()
        latest = json.loads(row[1]) if row else None
        days = [d for d in dates if row and d <= row[0]][-20:]
        scores = {}
        if days:
            scores = dict(con.execute(
                "SELECT day,json_extract(stats,'$.r') FROM sentiment_reports "
                "WHERE day BETWEEN ? AND ?", (days[0], days[-1])
            ))
    return {
        "status": {k: job.get(k) for k in ("latest", "state", "complete", "done", "target")},
        "selected": latest,
        "trend": [{"day": d, "r": scores.get(d)} for d in days],
    }


def read_report(db, day=None):
    with db.connect() as con:
        con.execute("BEGIN")
        dates = con.execute("SELECT value FROM metadata WHERE key='sentiment_dates'").fetchone()
        stats = {r[0]: json.loads(r[1]) for r in con.execute(
            "SELECT day,stats FROM sentiment_reports ORDER BY day"
        )}
        dates = json.loads(dates[0]) if dates else []
        selected = day or max(stats, default=None)
        row = con.execute(
            "SELECT detail FROM sentiment_reports WHERE day=?", (selected,)
        ).fetchone()
        detail = json.loads(row[0]) if row else {}
        if detail:
            names = dict(con.execute("SELECT code,name FROM stocks"))
            for group in ("previous", "broken", "ladder"):
                for item in detail[group]:
                    item["name"] = names.get(item["code"])
    return {"status": status(db), "history": [stats.get(d, {"day": d}) for d in dates],
            "selected": stats.get(selected), "detail": detail}


def sync(db, provider, now, stopped=lambda: False, delay=1.2, backup=None):
    """Fetch newest first. Checkpoint each validated day, retry gaps on the next run."""
    end = cutoff(now)
    info = status(db)
    if info.get("complete") and info.get("cutoff") == str(end):
        return True
    retry_last = info.get("gaps", {})
    info = {"cutoff": str(end), "target": DEPTH, "complete": False, "state": "检查存量",
            "started": now.isoformat(timespec="seconds"), "audit": info.get("audit")}

    def save():
        db.set_metadata(STATUS, json.dumps(info))

    save()
    if not info["audit"]:
        info["audit"] = audit(db)
        save()
    try:
        days = trading_days(provider, end)
        info["calendar_source"] = "tushare"
    except (TushareError, KeyError, TypeError, ValueError):
        if backup is None:
            raise
        days = backup.calendar(end, DEPTH)
        known = json.loads(db.get_metadata("sentiment_dates") or "[]")
        if any(d >= days[0] and d not in days for d in known):
            raise Incomplete("备用日历与已验证交易日冲突") from None
        with db.connect() as con:
            cached_days = con.execute(
                "SELECT cal_date,is_open FROM trading_calendar WHERE cal_date BETWEEN ? AND ?",
                (days[0], end.strftime("%Y%m%d")),
            ).fetchall()
        if any(bool(opened) != (d in days) for d, opened in cached_days):
            raise Incomplete("备用日历与本地日历冲突") from None
        info["calendar_source"] = "ccw.trade_days"
    with db.connect() as con:
        cached = {r[0] for r in con.execute("SELECT day FROM sentiment_inputs")}
    missing = [d for d in reversed(days) if d not in cached]
    # Keep several permanently missing dates from starving the rest of the window.
    missing.sort(key=retry_last.__contains__)
    gaps = {d: retry_last[d] for d in missing if d in retry_last}
    info.update(latest=days[-1], done=DEPTH - len(missing), state="回补中", gaps=gaps)
    save()
    names = provider.sentiment_retiring(days[0], days[-1]) if missing else []
    if missing and not names:
        raise Incomplete("历史更名记录缺失")
    names = [n for n in names if "退" in str(n.get("name"))]
    consecutive_errors = 0
    for i, day in enumerate(missing):
        if stopped():
            return False
        try:
            options = {"backup": backup} if backup is not None else {}
            rows, quality = load_inputs(db, provider, day, names, **options)
            payload = zlib.compress(json.dumps(rows, separators=(",", ":")).encode())
            with db.connect() as con:
                con.execute(
                    "INSERT OR REPLACE INTO sentiment_inputs VALUES(?,?,?)",
                    (day, payload, json.dumps(quality)),
                )
            info["done"] += 1
            gaps.pop(day, None)
            consecutive_errors = 0
        except (Incomplete, TushareError, KeyError, TypeError, ValueError) as exc:
            reason = "接口请求失败" if isinstance(exc, TushareError) else "行情字段异常"
            info["gaps"][day] = str(exc) if isinstance(exc, Incomplete) else reason
            consecutive_errors += 1
        if i in (4, 79) and info["done"]:
            rebuild(db, days)
        if i % 5 == 0:
            save()
        if consecutive_errors >= 3:
            break
        if delay and i + 1 < len(missing):
            time.sleep(delay)
    if info["done"]:
        rebuild(db, days)
    complete = info["done"] == DEPTH
    info.update(complete=complete, state="已完成" if complete else "缺数待重试",
                updated=MarketClock.china_now().isoformat(timespec="seconds"))
    save()
    return complete


async def run_worker(service):
    stop = service._stop_event
    timeout = 3
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout)
            return
        except TimeoutError:
            pass
        try:
            cfg = service.settings
            backup = Client(cfg, service.database) if (
                cfg.ccw_backup_enabled and cfg.ccw_api_key
                and cfg.ccw_base_url.startswith("https://")
            ) else None
            ok = await asyncio.to_thread(
                sync, service.database, service.provider, service.clock.china_now(), stop.is_set,
                backup=backup,
            )
            timeout = 60 if ok else 900
        except Exception as exc:
            timeout = 900
            logger.warning("Sentiment sync paused (%s)", type(exc).__name__)
            try:
                info = status(service.database)
                info["state"] = str(exc) if isinstance(exc, Incomplete) else "同步失败，稍后重试"
                service.database.set_metadata(STATUS, json.dumps(info))
            except Exception:
                logger.warning("Could not persist sentiment job status")


if __name__ == "__main__":
    settings = Settings.from_env(require_secrets=False)
    database = Database(settings.db_path, settings.archive_dir, read_only=True)
    print(json.dumps(audit(database), ensure_ascii=False, indent=2))
