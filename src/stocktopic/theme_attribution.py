"""One primary path per sealed stock, using only evidence in the current snapshot."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict

from .theme_directions import DIRECTION_ALIASES
from .theme_graph import is_broad_parent_tag
from .tracking_policy import MINIMUM_FORMAL_LIMIT_UPS

VERSION = "exclusive-v1"
DIRECT = "涨停原因"
UNSPECIFIED = "未细分"
# Only merge equivalent spellings. A parent direction is not a synonym of every child.
SYNONYMS = {
    "人形机器人": ("人型机器人", "仿人机器人"),
    "光模块": ("光收发模块",),
    "CPO": ("共封装光学", "光电共封装"),
    "飞行汽车": ("飞行汽车(eVTOL)", "eVTOL"),
    "低空经济": ("低空",),
    "新能源汽车": ("新能源车",),
    "绿色电力": ("绿电",),
    "硅光": ("硅光子",),
    "数据中心": ("IDC", "互联网数据中心"),
    "AI短剧": ("人工智能短剧",),
    "AI视频": ("人工智能视频",),
    "PCB": ("印制电路板", "印刷电路板"),
}
SKIP = {"其他", "其它", "未知", "涨停", "公告", "超跌", "个股异动", "新股", "次新股",
        "暂无", "无明确原因", "主板", "NONE", "NULL", "暂无原因", "其他原因", "无明确题材",
        "未细分", "无明显原因", "个股", "超跌反弹", "非ST", "--"}


def _key(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).upper()


_PATHS = {_key(alias): (parent, alias)
          for parent, aliases in DIRECTION_ALIASES.items() for alias in sorted(aliases)}
for _canonical, _aliases in SYNONYMS.items():
    for _alias in _aliases:
        _PATHS[_key(_alias)] = _PATHS[_key(_canonical)]


def paths(raw):
    """Return (direction, segment, original label) in source order. No substring matching."""
    for token in re.split(r"[+＋，,、；;|｜\n]", str(raw or "")):
        normalized = _key(token)
        if re.sub(r"(?:概念股|概念|板块)$", "", normalized) in _PATHS:
            parts = [token]
        else:
            parts = re.split("[/／]", token)
        for part in parts:
            key = re.sub(r"(?:概念股|概念|板块)$", "", _key(part))
            if (not 2 <= len(key) <= 22 or key in SKIP or is_broad_parent_tag(key)
                    or re.search(r"无关|不涉及|未涉及|不属于|暂无|澄清|辟谣|[。!?！？<>]", key)
                    or (key.startswith("非") and key[1:] in _PATHS)):
                continue
            parent, segment = _PATHS.get(key, (key, key))
            yield parent, segment if segment != parent else UNSPECIFIED, part.strip()


def _choices(values):
    result = {}
    for raw in values:
        for parent, segment, tag in paths(raw):
            result.setdefault(parent, {}).setdefault(segment, []).append(tag)
    for segments in result.values():
        if len(segments) > 1:
            segments.pop(UNSPECIFIED, None)
    return result


def evidence(item, raw_reasons, local, industry):
    detail = item.get("detail") or {}
    if detail.get("reason_source") == "thszt" and detail.get("reason"):
        return DIRECT, _choices([detail["reason"]])
    if raw_reasons:
        return DIRECT, _choices(sorted(raw_reasons))
    # KPL board labels are hints. Never parse the attached XGB narrative as tags.
    if detail.get("board_name"):
        return "开盘啦板块", _choices([detail["board_name"]])
    known = _choices(sorted(local))
    if known:
        return "历史关联", known
    return "行业", _choices([industry])


def _order(stock):
    opens = stock["opens"]
    return (-(stock["height"] or 0), -int(stock["verified"]),
            opens if isinstance(opens, (int, float)) else 999,
            stock["time"] or "99", stock["rank"] or 9999,
            -len(stock["sources"]), stock["code"])


def _core(members):
    return next((m["code"] for m in members if m["evidence"] == DIRECT and m["verified"]
                 and not m["conflict"] and m["height"]), None)


def _segments(members):
    buckets = defaultdict(list)
    for member in members:
        buckets[member["segment"]].append(member)
    result = [{"name": name, "count": len(group), "height": group[0]["height"],
               "direct": sum(m["evidence"] == DIRECT for m in group),
               "core": _core(group), "codes": [m["code"] for m in group]}
              for name, group in buckets.items()]
    return sorted(result, key=lambda g: (-g["count"], -(g["height"] or 0), g["name"]))


def aggregate(pool, candidates):
    """Count distinct direct peers before assigning any code. Do not iterate on winners."""
    support, leaves = Counter(), Counter()
    for kind, choices in candidates.values():
        if kind == DIRECT:
            support.update(choices.keys())
            leaves.update((p, s) for p, segments in choices.items() for s in segments)

    groups = defaultdict(list)
    related = Counter()
    outside = []
    multiple = direct = missing = 0
    for code, item in pool.items():
        kind, choices = candidates[code]
        if not choices:
            missing += 1
            outside.append(dict(item, evidence=kind, basis="未匹配有效标签", direction=None))
            continue
        own = int(kind == DIRECT)
        direct += own
        peers = {key: support[key] - own for key in choices}
        best = max(peers.values())
        winners = [key for key in choices if peers[key] == best]
        if len(choices) > 1:
            multiple += 1
        # Unordered historical tags have no meaningful tie-breaker.
        if len(winners) > 1 and kind == "历史关联":
            missing += 1
            outside.append(dict(item, evidence=kind, direction=None, peers=peers,
                                related=list(choices), basis="历史关联并列，等待当日原因"))
            continue
        name = winners[0]
        segments = choices[name]
        segment = max(segments, key=lambda s: leaves[name, s])
        secondary = [key for key in choices if key != name]
        related.update(secondary)
        basis = ("单一方向" if not secondary else "同向家数并列，按标签顺序"
                 if len(winners) > 1 else "其他涨停股直接支持最多")
        groups[name].append(dict(
            item, evidence=kind, direction=name, segment=segment, peers=peers, basis=basis,
            related=secondary, other_segments=[s for s in segments if s != segment],
            matched_tags=list(dict.fromkeys(segments[segment])),
        ))

    themes = []
    for name, members in groups.items():
        if len(members) == 1:
            outside.extend(members)
            continue
        members.sort(key=_order)
        hits = sum(m["evidence"] == DIRECT for m in members)
        phase = ("早期观察" if len(members) < MINIMUM_FORMAL_LIMIT_UPS else
                 "待验证" if hits >= MINIMUM_FORMAL_LIMIT_UPS else "关联待核实")
        themes.append(dict(name=name, count=len(members), direct=hits, phase=phase,
                           height=members[0]["height"], members=members, core=_core(members),
                           related_count=related[name], segments=_segments(members)))
    themes.sort(key=lambda t: (-t["count"], -(t["height"] or 0), -t["direct"], t["name"]))
    return {"themes": themes, "attribution": {
        "version": VERSION, "direct": direct, "multiple": multiple, "missing": missing,
        "grouped": len(pool)-len(outside), "single": len(outside)-missing,
        "outside": sorted(outside, key=_order),
    }}
