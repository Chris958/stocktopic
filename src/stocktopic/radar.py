"""Market-first watchlist. No calls to AI, formal admission, alerts or order routing."""
from __future__ import annotations

import json
import re
import zlib
from collections import defaultdict
from datetime import date, datetime

from .board_status import consecutive_boards
from .market_scope import is_mainboard
from .providers.ccw import code_of
from .theme_directions import label_direction
from .theme_graph import is_broad_parent_tag
from .tracking_policy import MINIMUM_FORMAL_LIMIT_UPS


def clock(value):
    raw = str(value or "").strip().split(" ")[-1].replace(":", "")
    if raw.isdigit() and len(raw) in (3, 4, 5, 6):
        raw = raw.zfill(4) + "00" if len(raw) <= 4 else raw.zfill(6)
        try:
            return datetime.strptime(raw, "%H%M%S").time().isoformat()
        except ValueError:
            pass
    return ""


def labels(raw):
    result = set()
    for tag in re.split(r"[+＋，,、；;|｜\n]", str(raw or "")):
        tag = tag.strip()
        if (2 <= len(tag) <= 22 and not is_broad_parent_tag(tag)
                and tag not in {"其他", "其它", "未知", "涨停", "公告", "超跌", "个股异动",
                                "新股", "次新股", "暂无", "无明确原因", "主板", "None"}):
            result.add(label_direction(tag) or tag)
    return result


def hot_snapshot(rows, day, until):
    valid = [(clock(r.get("rank_time")), r) for r in rows
             if r.get("trade_date") == day and is_mainboard(r.get("ts_code"))]
    latest = max((t for t, _ in valid if t and t <= until), default=None)
    if not latest:
        return {}, None
    hot = {r["ts_code"]: int(r["rank"]) for t, r in valid
           if t == latest and str(r.get("rank")).isdigit() and int(r["rank"]) > 0}
    return hot, latest


def heights(db, day, codes):
    """Count today plus consecutive verified prior closes. Never bridge a history gap."""
    pending = set(codes)
    found = {}
    verified = json.loads(db.get_metadata("sentiment_dates") or "[]")
    previous = {d: p for d, p in zip(verified[1:], verified[:-1], strict=True)}
    with db.connect() as con:
        for height in range(1, 251):
            if not pending:
                break
            row = con.execute(
                "SELECT pretrade_date FROM trading_calendar WHERE cal_date=?", (day,)
            ).fetchone()
            prev = (row[0] if row else None) or previous.get(day)
            if not prev or prev >= day or (previous.get(day) and previous[day] != prev):
                break
            payload = con.execute(
                "SELECT payload FROM sentiment_inputs WHERE day=?", (prev,)
            ).fetchone()
            if not payload:
                break
            bars = json.loads(zlib.decompress(payload[0]))
            pending.intersection_update(bars)
            for code in list(pending):
                if bars[code][1] != 1:
                    found[code] = height
                    pending.remove(code)
            day = prev
    return found


def pool_map(rows, day, universe, limits, until):
    pool = {}
    for row in rows:
        code = code_of(row.get("ts_code") or row.get("代码") or row.get("stock_code"))
        if not is_mainboard(code) or code not in universe:
            continue
        if not row.get("trade_date", day):
            raise ValueError("missing_date")
        if any(str(row[k]).replace("-", "") != day
               for k in ("trade_date", "日期") if row.get(k)):
            raise ValueError("mixed_dates")
        name = str(row.get("名称") or row.get("name") or universe[code]["name"])
        if "ST" in name.upper() or "退" in name or row.get("limit", "U") != "U":
            continue
        stamp = clock(row.get("涨停时间") or row.get("first_time"))
        if stamp and stamp > until:
            continue
        price = row.get("涨停价") or row.get("close")
        if price and code in limits and limits[code][0]:
            if round(float(price) * 100) != round(float(limits[code][0]) * 100):
                continue
        if code not in pool:
            pool[code] = {
                "code": code, "name": universe[code]["name"], "time": stamp,
                "reported": consecutive_boards(row.get("连板") or row.get("几板")
                                               or row.get("limit_times")),
                "reasons": set(), "industry": row.get("industry"),
                "opens": row.get("open_times"),
            }
        pool[code]["reasons"].update(labels(row.get("涨停原因")))
        if detail := row.get("limit_detail"):
            pool[code]["detail"] = detail
            pool[code]["reasons"].update(detail["tags"])
    return pool


def discover(db, day, sources, hot, until):
    universe = db.active_stock_map()
    limits = db.daily_limit_map(date.fromisoformat(day).isoformat())
    pools, rejected = {}, []
    for key, rows in sources.items():
        try:
            result = pool_map(rows, day, universe, limits, until)
            if not result:
                raise ValueError("empty")
            pools[key] = result
        except (TypeError, ValueError, KeyError, OverflowError):
            rejected.append(key)
    # The first usable pool is authoritative. A secondary feed can only enrich members.
    primary = next((key for key in pools if pools[key]), None)
    if not primary:
        raise ValueError("no_eligible_rows")
    pool = pools[primary]
    confirmed = heights(db, day, pool)
    tags = db.tags_for_codes(list(pool))
    groups = defaultdict(list)
    for code, item in pool.items():
        reasons = item.pop("reasons")
        industry = item.pop("industry") or universe[code].get("industry")
        item["sources"] = [key for key, rows in pools.items() if code in rows]
        for key in item["sources"]:
            if key != primary:
                other = pools[key][code]
                reasons.update(other["reasons"])
                for field in ("time", "reported", "opens"):
                    if item[field] in ("", None) or (field == "reported" and not item[field]):
                        item[field] = other[field]
        detail = item.get("detail")
        if detail:
            for source in (detail["source"], detail["reason_source"]):
                if source and source not in item["sources"]:
                    item["sources"].append(source)
        item["rank"] = hot.get(code)
        item["verified"] = code in confirmed
        item["height"] = confirmed.get(code, item["reported"]) or None
        item["conflict"] = bool(code in confirmed and item["reported"]
                                and item["reported"] != confirmed[code])
        local = set()
        for tag in tags.get(code, []):
            if tag["tag_type"] == "theme" and tag["confidence"] >= 0.9:
                local.update(labels(tag["tag"]))
        for name in reasons or local or labels(industry):
            evidence = "涨停原因" if reasons else ("历史关联" if local else "行业")
            if detail and reasons and detail["reason_source"] != "thszt":
                evidence = "开盘啦板块"
            groups[name].append(dict(item, evidence=evidence))

    def order(stock):
        return (-(stock["height"] or 0), -int(stock["verified"]),
                stock["opens"] if isinstance(stock["opens"], int) else 999,
                stock["time"] or "99", stock["rank"] or 9999,
                -len(stock["sources"]), stock["code"])

    themes = []
    for name, members in groups.items():
        if len(members) < 2:
            continue
        members.sort(key=order)
        direct = sum(m["evidence"] == "涨停原因" for m in members)
        phase = ("早期观察" if len(members) < MINIMUM_FORMAL_LIMIT_UPS else
                 "待验证" if direct >= MINIMUM_FORMAL_LIMIT_UPS else "关联待核实")
        themes.append({"name": name, "count": len(members), "direct": direct,
                       "phase": phase, "height": members[0]["height"], "members": members})
    themes.sort(key=lambda t: (-t["count"], -(t["height"] or 0), -t["direct"], t["name"]))
    return {"themes": themes, "pool_size": len(pool), "pool_codes": sorted(pool),
            "primary": primary, "rejected": rejected,
            "matched": sum(len(item["sources"]) > 1 for item in pool.values())}


def heat_groups(rows, universe, ranks, stamp):
    """Group only the latest ranking. Never infer a limit hit from popularity."""
    groups = defaultdict(dict)
    for row in rows:
        code = row.get("ts_code")
        if code not in ranks or code not in universe or clock(row.get("rank_time")) != stamp:
            continue
        concept = row.get("concept") or []
        if isinstance(concept, str):
            concept = [concept.strip("[]").replace('"', "").replace("'", "")]
        if not isinstance(concept, list):
            continue
        for raw in concept:
            for name in labels(raw):
                groups[name][code] = {"code": code, "name": universe[code]["name"],
                                      "rank": ranks[code]}
    result = []
    for name, matched in groups.items():
        if len(matched) < 2:
            continue
        ordered = sorted(matched.values(), key=lambda x: (x["rank"], x["code"]))
        result.append({"name": name, "count": len(ordered), "stocks": ordered[:3]})
    return sorted(result, key=lambda x: (-x["count"], x["stocks"][0]["rank"], x["name"]))[:5]
