"""Minute observations for display only. No writes to trading or signal tables."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from statistics import median

from .market_clock import MarketClock
from .minute_clock import MAX_AGE
from .radar import labels

PULSE_MODEL = "breadth-50-30-20-v1"


def pct(n, d):
    return round(100*n/d, 2) if d else None


def movement(rows, prior, previous):
    common = rows.keys() & prior.keys()
    changed = sum(rows[c]["price"] != prior[c]["price"] for c in common)
    amounts = [(prior[c]["amount"], rows[c]["amount"]) for c in common
               if prior[c]["amount"] is not None and rows[c]["amount"] is not None]
    rising = sum(b > a for a, b in amounts)
    declining = sum(b < a for a, b in amounts)
    streak = 0
    if len(common) < len(rows)*0.95 or len(amounts) < len(rows)*0.9:
        state = "baseline"
    elif declining > len(amounts)*0.05:
        state = "regressed"
    elif not changed and not rising:
        streak = previous.get("unchanged", 0) + 1
        state = "frozen" if streak >= 2 else "unchanged"
    else:
        state = "moving"
    return {"state": state, "changed": changed, "amount_up": rising,
            "amount_down": declining, "common": len(common), "unchanged": streak}


def pulse(rows, stats, prior, old):
    motion = movement(rows, prior, old.get("motion", {}))
    up = pct(stats["up"], len(rows))
    failed = pct(stats["opened"], stats["touched"])
    bulls, bears = stats["limit_up"], stats["limit_down"]
    typical = round(median(r["change_percent"] for r in rows.values()), 2)
    score = delta = None
    if (motion["state"] not in {"regressed", "frozen", "unchanged"}
            and stats["bounded"] >= len(rows)*0.98 and failed is not None and bulls + bears):
        score = round(0.5*up + 0.3*(100-failed) + 0.2*pct(bulls, bulls+bears), 1)
        if old.get("pulse") is not None:
            delta = round(score - old["pulse"], 1)
    stats.update(pulse_model=PULSE_MODEL, motion=motion, advance_rate=up,
                 median_pct=typical, failed_rate=failed,
                 pulse=score, pulse_delta=delta)


def history(db, day, names):
    """Use only preceding completed reports and a single dated concept membership."""
    genes, groups = {}, defaultdict(set)
    with db.connect() as con:
        reports = con.execute("SELECT day,detail FROM sentiment_reports WHERE day<? "
                              "ORDER BY day DESC LIMIT 250", (day,)).fetchall()
        for _, detail in reports:
            for m in json.loads(detail).get("ladder", []):
                height = m.get("height") or 0
                if height >= 4:
                    genes[m["code"]] = max(height, genes.get(m["code"], 0))
        date = con.execute("SELECT max(trade_date) FROM kpl_concept_memberships "
                           "WHERE trade_date<? AND length(trade_date)=8", (day,)).fetchone()[0]
        if date:
            for name, code in con.execute("SELECT concept_name,code FROM kpl_concept_memberships "
                                          "WHERE trade_date=?", (date,)):
                for tag in labels(name) & names:
                    groups[tag].add(code)
    return genes, len(reports), date, groups


def clamp(value):
    return min(1.0, max(0.0, value))


def candidate(member, row, gene):
    # Fixed contribution caps. Never redistribute a missing factor or infer a height.
    cap = row.get("float_market_value")
    height = member.get("height") if member.get("verified") else None
    speed = row.get("speed_percent")
    turnover = row.get("turnover_percent")
    flow = row.get("net_inflow")
    if (not height or member.get("conflict") or not cap or cap <= 0
            or speed is None or turnover is None or flow is None):
        return None
    parts = {
        "height": 7*min(height, 4), "gene": 12 if gene else 0,
        "inflow": round(20*clamp(flow/cap*100), 1),
        "speed": round(10*clamp(speed/2), 1),
        "turnover": round(10*clamp(turnover/15), 1),
        "size": round(10*clamp(1-cap/50e9), 1),
        "direct": 10 if member["evidence"] == "涨停原因" else 0,
    }
    return {"code": member["code"], "name": member["name"], "height": height, "gene": gene,
            "speed": speed, "turnover": turnover, "net": flow, "float_cap": cap,
            "score": round(sum(parts.values()), 1), "parts": parts, "themes": []}


def membership_changes(previous, current):
    """Separate pool entry/exit from reassignment of stocks that stayed sealed."""
    version = current.get("attribution", {}).get("version")
    if (not version or previous.get("attribution", {}).get("version") != version
            or previous.get("day") != current.get("day")):
        return {}
    prior = {t["name"]: {m["code"] for m in t["members"]} for t in previous["themes"]}
    for m in previous["attribution"]["outside"]:
        if m["direction"]:
            prior.setdefault(m["direction"], set()).add(m["code"])
    before = set(previous["pool_codes"])
    now = set(current["pool_codes"])
    changes = {}
    for t in current["themes"]:
        old = prior.get(t["name"], set())
        new = {m["code"] for m in t["members"]}
        changes[t["name"]] = dict(delta=len(new)-len(old), entered=len(new-before),
                                  exited=len(old-now), reassigned_in=len((new-old) & before),
                                  reassigned_out=len((old-new) & now))
    return changes


def research(db, stats, rows, radar, prior, previous):
    if (radar.get("primary") != "board" or not radar.get("pool_codes")
            or (stats["day"], stats["slot"]) != (radar["day"], radar["slot"])):
        return None
    captured = MarketClock.normalize(datetime.fromisoformat(radar["captured"]))
    stamp = radar.get("timestamp")
    if stamp:
        source = MarketClock.normalize(datetime.fromisoformat(stamp))
        if not -60 <= (captured-source).total_seconds() <= MAX_AGE:
            return None
    pool = set(radar["pool_codes"])
    sealed = {c for c, row in rows.items() if row.get("limit") == 1}
    common = sealed & pool
    state = stats["motion"]["state"]
    result = {"slot": stats["slot"], "day": stats["day"], "finished": stats["finished"],
              "captured": radar["captured"], "source_time": stamp, "shared": len(common),
              "board": len(sealed), "themes": [], "leaders": [],
              "date_verified": bool(stamp and stats["date_verified"])}
    if state in {"regressed", "frozen", "unchanged"}:
        return dict(result, paused=state)
    if stats["bounded"] < 0.98*len(rows):
        return dict(result, paused="limits")
    if pool != sealed:
        return dict(result, paused="divergence")
    names = {t["name"] for t in radar["themes"]}
    genes, days, date, groups = history(db, stats["day"], names)
    result.update(history_days=days, concept_day=date)
    leaders = {}
    prev_stamp = previous.get("timestamp")
    if prev_stamp:
        seen = MarketClock.normalize(datetime.fromisoformat(previous["captured"]))
        origin = MarketClock.normalize(datetime.fromisoformat(prev_stamp))
        if not -60 <= (seen-origin).total_seconds() <= MAX_AGE:
            previous = {}
    changes = membership_changes(previous, radar)
    for theme in radar["themes"]:
        name = theme["name"]
        members = {m["code"] for m in theme["members"]}
        codes = (groups[name] | members) & rows.keys()
        matched = codes & prior.keys()
        spread = None
        if matched and len(matched) >= 0.95*len(codes):
            spread = sum(int(rows[c]["change_percent"] > 0)
                         - int(prior[c]["change_percent"] > 0) for c in matched)
        net = [rows[c]["net_inflow"] for c in codes if rows[c]["net_inflow"] is not None]
        change = changes.get(name, {})
        data = {"name": name, "count": theme["count"], "height": theme["height"],
                "delta": change.get("delta"), "change": change,
                "shared": len(members & common), "size": len(codes),
                "advance": sum(rows[c]["change_percent"] > 0 for c in codes),
                "spread": spread, "net": sum(net) if len(net) == len(codes) and net else None,
                "mean": round(sum(rows[c]["change_percent"] for c in codes)/len(codes), 2)
                if codes else None}
        result["themes"].append(data)
        if data["shared"] < 2:
            continue
        for m in theme["members"]:
            code = m["code"]
            if code not in common:
                continue
            item = candidate(m, rows[code], genes.get(code))
            if item:
                best = leaders.get(code)
                if not best or best["score"] < item["score"]:
                    item["themes"] = best["themes"] if best else []
                    leaders[code] = item
                leaders[code]["themes"].append(name)
    result["leaders"] = sorted(leaders.values(),
                               key=lambda s: (-s["score"], -s["height"], s["code"]))[:5]
    result["themes"] = result["themes"][:5]
    return result
