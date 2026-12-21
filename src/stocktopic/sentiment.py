"""Close-to-close main-board statistics. No I/O and no theme or order dependencies."""

from __future__ import annotations

from statistics import median

WINDOW = 60
MIN_HISTORY = 20
BREADTH = {"advance_rate": 40, "median_pct": 30, "down_limit_rate": -30}
RELAY = {"relay_pct": 30, "promotion": 25, "severe_rate": -25, "broken_pct": 20}


def ratio(numerator, denominator):
    return round(100 * numerator / denominator, 5) if denominator else None


def middle(rows):
    return round(median(x["pct"] for x in rows), 4) if rows else None


def percentile(value, sample):
    values = [v for v in sample if v is not None]
    if value is None or len(values) < MIN_HISTORY:
        return None
    rank = sum((v < value) + 0.5 * (v == value) for v in values)
    return round(100 * rank / len(values), 2)


def score(stats, history, weights):
    parts = {}
    for key, weight in weights.items():
        rank = percentile(stats[key], [h.get(key) for h in history[-WINDOW:]])
        if rank is not None:
            parts[key] = round(rank if weight > 0 else 100 - rank, 2)
    # Never redistribute a missing cohort's contribution.
    if len(parts) != len(weights):
        return None, parts
    return round(sum(parts[k] * abs(w) for k, w in weights.items()) / 100, 1), parts


def classify(r, change, prior_change):
    if r is None:
        return "样本不足", None
    turn = None
    if change is not None and prior_change is not None:
        if change >= 5 and prior_change <= -5:
            turn = "向上拐点"
        elif change <= -5 and prior_change >= 5:
            turn = "向下拐点"
    if change is None:
        return "待比较", turn
    if r <= 15 and change < 5:
        return "冰点", turn
    if change <= -8:
        return ("退潮" if r < 45 else "分歧"), turn
    if r >= 85:
        return "高潮", turn
    if r >= 65 and change >= 0:
        return "主升", turn
    if change >= 5:
        return ("启动" if r >= 50 else "修复"), turn
    return "震荡", turn


def measure(day, rows, prior, broken, history):
    """Rows contain [return %, close limit flag, touched upper limit].

    A None height is left-censored (no verified preceding non-limit close).
    Only today's tradable members of each previously fixed cohort enter its rate.
    """
    heights = {}
    for code, (_, flag, _) in rows.items():
        previous = prior.get(code)
        heights[code] = 0 if flag != 1 else None if previous is None else previous + 1

    def member(code, height):
        pct, flag, _ = rows[code]
        return {"code": code, "height": height, "pct": pct, "flag": flag,
                "severe": flag == -1 or pct <= -7}

    ladder = [member(c, h) for c, h in heights.items() if h != 0]
    ladder.sort(key=lambda x: (-(x["height"] or 0), x["code"]))
    previous = [member(c, h) for c, h in prior.items() if h != 0 and c in rows]
    previous.sort(key=lambda x: (-(x["height"] or 0), x["pct"]))
    relay = [x for x in previous if (x["height"] or 0) >= 2]
    high = [x for x in relay if x["height"] >= 3]
    breaks = {x["code"]: x["height"] for x in relay if x["flag"] != 1}
    after = [member(c, h) for c, h in broken.items() if c in rows]
    after.sort(key=lambda x: x["pct"])
    pct = [v[0] for v in rows.values()]
    falling = sum(v[1] == -1 for v in rows.values())
    touches = sum(v[2] for v in rows.values())
    up = sum(v > 0 for v in pct)
    down = sum(v < 0 for v in pct)
    severe = sum(x["severe"] for x in high)
    unknown = sum(x["height"] is None for x in ladder)
    stats = {
        "day": day, "total": len(rows), "up": up, "down": down, "flat": len(rows) - up - down,
        "advance_rate": ratio(up, len(rows)), "median_pct": round(median(pct), 4),
        "up_limit": len(ladder), "down_limit": falling,
        "down_limit_rate": ratio(falling, len(rows)),
        "touches": touches, "failed": touches - len(ladder),
        "failed_rate": ratio(touches - len(ladder), touches),
        "highest": None if unknown else max(heights.values()), "unknown": unknown,
        "multi": sum((h or 0) >= 2 for h in heights.values()),
        "relay_pct": middle(relay), "breaks": len(breaks), "broken_pct": middle(after),
        "broken_n": len(after), "broken_base": len(broken), "severe": severe,
        "high_n": len(high), "severe_rate": ratio(severe, len(high)),
        "prior_unavailable": sum(h != 0 and c not in rows for c, h in prior.items()),
        "prior_unknown": sum(h is None and c in rows for c, h in prior.items()),
    }
    for key, cohort in (
        ("all_promotion", previous), ("promotion", relay), ("high_promotion", high),
        ("first", [x for x in previous if x["height"] == 1]),
        ("second", [x for x in previous if x["height"] == 2]),
    ):
        wins = sum(x["flag"] == 1 for x in cohort)
        stats.update({key: ratio(wins, len(cohort)), key + "_n": len(cohort),
                      key + "_wins": wins})
    b, bp = score(stats, history, BREADTH)
    r, rp = score(stats, history, RELAY)
    prior_stats = history[-1] if history else {}
    last_r = prior_stats.get("r")
    delta = round(r - last_r, 1) if r is not None and last_r is not None else None
    cycle, turn = classify(r, delta, prior_stats.get("delta"))
    total = round(0.3 * b + 0.7 * r, 1) if b is not None and r is not None else None
    stats.update(b=b, r=r, composite=total, delta=delta, cycle=cycle, turn=turn,
                 thin=len(high) < 3 or len(after) < 3 or len(relay) < 5)
    detail = {"ladder": ladder, "previous": previous, "broken": after, "ranks": bp | rp}
    return stats, detail, heights, breaks
