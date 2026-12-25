"""Offline examples for point-in-time primary ownership and segment membership."""

import json
import unittest
from unittest.mock import Mock, patch

from stocktopic.minute_research import membership_changes
from stocktopic.radar import discover, labels
from stocktopic.theme_attribution import aggregate

DAY = "20261225"


def code(n):
    return f"{600001+n}.SH"


def rows(*reasons):
    return [{"ts_code": code(i), "涨停原因": r} for i, r in enumerate(reasons)]


def scan(stocks, tags=None, heights=None, more=None):
    db = Mock()
    db.daily_limit_map.return_value = {}
    db.active_stock_map.return_value = {
        code(i): {"name": f"示例{i}", "industry": "化工"} for i in range(12)
    }
    db.tags_for_codes.return_value = tags or {}
    with patch("stocktopic.radar.heights", return_value=heights or {}):
        data = discover(db, DAY, {"board": stocks, **(more or {})}, {}, "10:05:00")
    return dict(data, day=DAY)


class AttributionTests(unittest.TestCase):
    def test_parent_merged_but_segments_preserved(self):
        stocks = rows("机器人＋人形机器人+人型机器人", "人形机器人概念", "工业机器人", "机器人")
        result = scan(stocks + stocks, heights={code(0): 3, code(1): 1, code(2): 2})
        theme, = result["themes"]
        self.assertEqual((theme["count"], theme["direct"], theme["phase"]), (4, 4, "待验证"))
        self.assertEqual(theme["core"], code(0))
        self.assertEqual([(s["name"], s["count"]) for s in theme["segments"]],
                         [("人形机器人", 2), ("工业机器人", 1), ("未细分", 1)])
        self.assertEqual(theme["segments"][0]["codes"], [code(0), code(1)])
        self.assertEqual(theme["members"][0]["matched_tags"], ["人形机器人", "人型机器人"])
        json.dumps(result, allow_nan=False)

    def test_distinct_peers_ignore_own_aliases_and_row_order(self):
        stocks = rows("机器人+机器人+ＣＰＯ概念+共封装光学", "人形机器人", "工业机器人",
                      "光模块", "硅光子", "CPO")
        result = scan(stocks)
        self.assertEqual(scan(list(reversed(stocks))), result)
        light, robot = result["themes"]
        self.assertEqual((light["name"], light["count"], robot["count"]), ("光通信", 4, 2))
        stock = light["members"][0]
        self.assertEqual(stock["peers"], {"机器人": 2, "光通信": 3})
        self.assertEqual(stock["related"], ["机器人"])
        self.assertEqual(robot["related_count"], 1)
        self.assertEqual(result["attribution"]["multiple"], 1)
        self.assertEqual(stock["segment"], "CPO")

    def test_tie_and_weak_peers_do_not_outvote_direct(self):
        stocks = rows("算力+机器人", "液冷", "具身智能", "")
        stocks[3]["limit_detail"] = dict(source="kplzt", reason_source="kplzt_xgb",
                                         reason="AI短剧+液冷+芯片", board_name="机器人")
        compute, robot = sorted(scan(stocks)["themes"], key=lambda x: -x["direct"])
        self.assertEqual((compute["name"], compute["direct"]), ("算力", 2))
        self.assertEqual((robot["name"], robot["direct"]), ("机器人", 1))
        self.assertEqual(compute["members"][0]["peers"], {"算力": 1, "机器人": 1})
        self.assertIn("标签顺序", compute["members"][0]["basis"])
        by_code = {m["code"]: m["evidence"] for m in robot["members"]}
        self.assertEqual(by_code[code(3)], "开盘啦板块")

    def test_original_reason_beats_collapsed_tags_and_history(self):
        stocks = rows("", "工业机器人")
        stocks[0]["limit_detail"] = dict(source="thszt", reason_source="thszt",
                                         reason="人型机器人", tags=["机器人"])
        tag = dict(tag="存储芯片", tag_type="theme", confidence=1)
        theme, = scan(stocks, {code(0): [tag]})["themes"]
        self.assertEqual(theme["members"][0]["segment"], "人形机器人")
        self.assertEqual(theme["members"][0]["related"], [])

    def test_weak_or_negated_causes_remain_outside(self):
        tags = {code(i): [dict(tag=t, tag_type="theme", confidence=1)
                          for t in ("机器人", "商业航天")] for i in range(3)}
        data = scan(rows("", "与机器人无关", "国企+AI应用", "卫星导航", "AI短剧"),
                    tags)
        # One weak tie resolves to commercial aerospace on a direct peer.
        self.assertEqual(data["themes"][0]["direct"], 1)
        self.assertEqual(data["attribution"]["missing"], 2)
        self.assertEqual(data["attribution"]["single"], 1)
        ambiguous = scan(rows(""), tags)["attribution"]
        self.assertEqual(ambiguous["missing"], 1)
        self.assertIsNone(ambiguous["outside"][0]["direction"])

    def test_multiple_segments_use_peer_support_and_keep_secondary(self):
        group, = scan(rows("工业机器人+人形机器人", "人形机器人"))["themes"]
        self.assertEqual(group["segments"][0]["count"], 2)
        self.assertEqual(group["members"][0]["other_segments"], ["工业机器人"])
        self.assertEqual(len(group["segments"]), 1)

    def test_conflicts_and_unverified_heights_cannot_claim_core(self):
        data = rows("AI短剧", "人工智能短剧", "AI视频")
        data[0].update(limit_times=6)
        data[1].update(limit_times="4天3板")
        data[2].update(limit_times=5)
        theme, = scan(data, heights={code(0): 4, code(1): 2})["themes"]
        self.assertEqual(theme["core"], code(1))
        self.assertEqual(theme["segments"][0]["core"], code(1))
        self.assertIsNone(theme["segments"][1]["core"])

    def test_close_only_enriches_eligible_codes_and_keeps_order(self):
        closed = rows("光模块", "光收发模块", "芯片")
        current = rows("", "")
        result = scan(current, more={"fplztyy": closed})
        self.assertEqual(result["pool_size"], 2)
        self.assertEqual(result["themes"][0]["segments"][0]["name"], "光模块")
        self.assertEqual(result["attribution"]["direct"], 2)

    def test_exact_paths_and_unknown_topics(self):
        self.assertEqual(labels("光伏/绿色电力"), {"光伏/绿色电力"})
        self.assertEqual(labels("aI 短剧＋芯片/自动驾驶"), {"AI内容", "半导体", "智能驾驶"})
        self.assertEqual(labels("国企改革+减速器"), {"国企改革", "减速器"})
        self.assertEqual(labels("AI概念+非机器人+超跌+<img>"), set())
        self.assertEqual(labels("eVTOL概念＋飞行汽车"), {"低空经济"})

    def test_snapshot_partitions_and_reassignment(self):
        earlier = scan(rows("算力", "液冷", "机器人", "AI应用"))
        later = scan(rows("人形机器人", "液冷", "机器人", "AI应用", "算力"))
        changes = membership_changes(earlier, later)
        self.assertEqual(changes["机器人"], dict(delta=1, entered=0, exited=0,
                                              reassigned_in=1, reassigned_out=0))
        self.assertEqual(changes["算力"], dict(delta=0, entered=1, exited=0,
                                            reassigned_in=0, reassigned_out=1))
        self.assertEqual(membership_changes({}, later), {})
        self.assertEqual(membership_changes(dict(earlier, day="20261224"), later), {})
        self.assertEqual(earlier["themes"][0]["name"], "算力")
        for data in (earlier, later):
            a = data["attribution"]
            self.assertEqual(a["grouped"]+a["single"]+a["missing"], data["pool_size"])
            ids = [m["code"] for m in a["outside"]]
            for group in data["themes"]:
                ids.extend(c for seg in group["segments"] for c in seg["codes"])
            self.assertEqual(sorted(ids), data["pool_codes"])

    def test_zero_and_singleton(self):
        data = aggregate({}, {})
        self.assertEqual(data["attribution"]["grouped"], 0)
        data = scan(rows("机器人+光模块"))
        self.assertEqual(data["themes"], [])
        self.assertEqual(data["attribution"]["single"], 1)
