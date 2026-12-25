import time
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import pytest

from stocktopic.config import Settings
from stocktopic.db import Database
from stocktopic.limit_reasons import close_check, history, reconcile
from stocktopic.market_clock import SHANGHAI
from stocktopic.providers import limit_pool as lp
from stocktopic.providers.ccw import CCWError

NOW = datetime(2026, 12, 22, 10, 1, 15, tzinfo=SHANGHAI)
DAY = "20261222"
URL = "https://q.10jqka.com.cn/pool?page=1&limit=1&filter=HS"


def table(code="600001", page=1, total=1):
    row = dict(code=code, name="示例", latest=11.0, change_rate=10, limit_up_type="换手板",
               reason_type="机器人+减速器", high_days="4天3板", open_num=0, order_amount=10000,
               first_limit_up_time=str(int(NOW.timestamp() - 600)),
               last_limit_up_time=str(int(NOW.timestamp() - 300)),
               order_volume=9000, currency_value=1e9, turnover_rate=5, limit_up_suc_rate=.75)
    return {"status_code": 0, "data": {"page": dict(page=page, limit=1, total=total),
                                       "info": [row], "date": DAY}}


def client():
    obj = Mock()
    obj.get.return_value = dict(source_url=URL, method="GET", rows=[])
    return obj


def test_ths_paging_and_fields():
    c = client()
    with (patch.object(lp.MarketClock, "china_now", return_value=NOW),
          patch.object(lp, "source", side_effect=[table(total=2), table("000001", 2, 2)]) as src):
        rows = lp.ths(c, DAY, 100)
    assert "page=2" in src.call_args.args[2]
    assert rows.keys() == {"600001.SH", "000001.SZ"}
    row = rows["600001.SH"]
    assert row["first"] == "09:51:15" and row["last"] == "09:56:15"
    assert row["opens"] == 0 and row["order_volume"] == 9000 and row["seal_rate"] == .75
    assert row["float_cap"] == 1e9 and row["shape"] == "换手板"
    assert row["high_days"] == "4天3板" and row["reason"] == "机器人+减速器"


@pytest.mark.parametrize("broken", ["day", "duplicate", "page", "partial"])
def test_bad_pages_rejected_as_a_batch(broken):
    second = table("000001", 2, 2)
    if broken == "day":
        second["data"]["date"] = "20261221"
    elif broken == "duplicate":
        second["data"]["info"][0]["code"] = "600001"
    elif broken == "page":
        second["data"]["page"]["page"] = 1
    else:
        second["data"]["info"] = []
    with (patch.object(lp, "source", side_effect=[table(total=2), second]),
          patch.object(lp.MarketClock, "china_now", return_value=NOW),
          pytest.raises(CCWError)):
        lp.ths(client(), DAY, 100)


def test_kpl_join_and_secondary_analysis():
    c = client()
    urls = [dict(method="GET", pid_type=i, url="https://a.longhuvip.com/quotes")
            for i in range(1, 6)]
    urls.append(dict(method="GET", url="https://a.xuangubao.cn/analysis"))
    c.get.return_value = {"source_urls": urls, "headers": {"User-Agent": "demo"}}
    row = ["600001", "示例", "", "", "", "机器人"] + [0]*15
    group = [{"errcode": 0, "info": [[row] if i == 0 else [], DAY]} for i in range(5)]
    analysis = dict(symbol="600001.SS", first_limit_up=int(NOW.timestamp()-500),
                    last_limit_up=int(NOW.timestamp()-10),
                    surge_reason={"stock_reason": "机器人新订单"})
    supplements = {"code": 20000, "data": [analysis, dict(analysis, symbol="000002.SZ")]}
    with (patch.object(lp.MarketClock, "china_now", return_value=NOW),
          patch.object(lp, "source", side_effect=group+[supplements]) as src):
        items = lp.kpl(c, DAY, 100)
    assert src.call_count == 6 and src.call_args.args[-1] == "demo"
    assert items.keys() == {"600001.SH"}
    assert items["600001.SH"]["board_name"] == "机器人"
    assert items["600001.SH"]["analysis"] == "机器人新订单"


def test_gateway_and_source_isolation(tmp_path):
    cfg = Settings("", tmp_path / "market.db", tmp_path, ccw_api_key="local-only")
    with patch.object(lp, "opener") as factory:
        for u in ("http://a.10jqka.com.cn/q", "https://10jqka.com.cn.example/q",
                  "https://127.0.0.1/q", "https://a.10jqka.com.cn/q?x=local-only",
                  "https://a.10jqka.com.cn@localhost/q", "https://a.10jqka.com.cn:8443/q"):
            with pytest.raises(CCWError, match="unsafe_source"):
                lp.source(cfg, "thszt", u, time.monotonic()+2)
        factory.assert_not_called()
        opened = factory.return_value.open
        opened.return_value.__enter__.return_value.read.return_value = b'{"data":[]}'
        lp.source(cfg, "thszt", URL, time.monotonic()+2)
        req = opened.call_args.args[0]
        assert "local-only" not in str(req.header_items()) and "local-only" not in req.full_url


def test_no_secret_or_retry_on_throttling():
    with (patch.object(lp, "ths", side_effect=CCWError("http_429")),
          patch.object(lp, "kpl") as backup):
        assert lp.fetch_pool(client(), DAY)["status"] == {"thszt": "http_429"}
        backup.assert_not_called()


def test_aligned_evidence_switch_history_and_close(tmp_path):
    db = Database(tmp_path / "test.db", tmp_path)
    db.initialize()
    code = "600001.SH"
    for i, reason in enumerate(("", "机器人", "机器人", "减速器", "", "")):
        at = NOW + timedelta(minutes=i)
        stamp = at.isoformat()
        stats = dict(day=DAY, slot=at.strftime("%H:%M"), finished=stamp)
        rows = {code: dict(limit=1, price=11, name="示例"),
                "000001.SZ": dict(limit=0, price=10, name="未封板"),
                "000002.SZ": dict(limit=1, price=11, name="价格冲突"),
                "000003.SZ": dict(limit=1, price=11, name="时间冲突")}
        main = dict(price=11, seen_at=stamp, reason=reason, source="thszt")
        backup = dict(analysis="新增订单" if i == 4 else "", board_name="机器人",
                      seen_at=stamp, source="kplzt")
        feed = dict(thszt={code: main, "000001.SZ": main, "000002.SZ": dict(main, price=12),
                           "000003.SZ": dict(main, seen_at=(at-timedelta(minutes=1)).isoformat())},
                    kplzt={code: backup}, status={})
        reconcile(db, stats, rows, feed)
        assert stats["reason_audit"]["matched"] == 1
        assert stats["reason_audit"]["price_conflicts"] == 1
        if i in (0, 5):
            assert not rows[code]["limit_detail"]["reason"]
        if i == 4:
            assert rows[code]["limit_detail"]["reason_source"] == "kplzt_xgb"
    records = history(db, DAY, code)
    assert [r["reason"] for r in records] == ["机器人", "减速器", "新增订单"]
    assert records[0]["slot"] == "10:02"
    assert len(history(db, DAY, until="10:03")) == 1
    report = dict(day=DAY, pool_codes=[code])
    close_check(db, report, [{"代码": "600001", "涨停原因": "盘后补充"}], NOW.replace(hour=17))
    assert report["reason_review"][0]["state"] == "different"
    assert history(db, DAY, code) == records
