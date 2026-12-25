from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import pytest

from stocktopic import board_quotes as board
from stocktopic.board_pipeline import five_minute_history, usable
from stocktopic.config import Settings
from stocktopic.market_clock import SHANGHAI
from stocktopic.providers.ccw import CCWError, Client
from stocktopic.service import StockTopicService

NOW = datetime(2026, 12, 22, 10, 1, 15, tzinfo=SHANGHAI)
DAY = "20261222"


@pytest.fixture
def market(tmp_path):
    cfg = Settings("offline", tmp_path / "app.db", tmp_path / "a",
                   board_quotes_enabled=True, board_source="dcag_tcp")
    app = StockTopicService(cfg)
    db = app.database
    db.initialize()
    stocks = [{"ts_code": f"{i:06}.SH", "name": f"测试{i}", "market": "主板",
               "industry": "机器人"} for i in range(600000, 602000)]
    db.upsert_stocks(stocks)
    db.upsert_daily_limits("2026-12-22", [
        dict(s, up_limit=11, down_limit=9, pre_close=10) for s in stocks
    ])
    with db.connect() as con:
        con.execute("INSERT INTO trading_calendar VALUES(?,1,'20261221','')", (DAY,))
    app.provider = Mock()
    app.notifier = Mock(enabled=True)
    rows = [{"f12": s["ts_code"][:6], "f13": 1, "f14": s["name"], "f2": 10,
             "f3": 0, "f5": 100, "f6": 100000, "f15": 10, "f16": 10, "f17": 10,
             "f18": 10, "f124": None} for s in stocks]
    for row in rows[:4]:
        row.update(f2=11, f3=10, f15=11)
    return app, rows


def scan(app, rows, now):
    with (patch.object(board, "tcp_pages", return_value=[rows]),
          patch.object(app.clock, "china_now", return_value=now)):
        board.tick(app.database, app.settings, now)
        return app.consume_board(now)


def test_tcp_to_formal_pool_no_realtime_subscription(market):
    app, rows = market
    db = app.database
    assert scan(app, rows, NOW)["reason"] == "baseline"
    with (patch.object(app.leaders, "observe", wraps=app.leaders.observe) as leaders,
          patch.object(app.scorer, "score_confirmed", wraps=app.scorer.score_confirmed) as score,
          patch.object(app, "_evaluate_theme_alerts", wraps=app._evaluate_theme_alerts) as alerts,
          patch.object(app.test_pool, "update_realtime") as paper):
        for i in (1, 2):
            rows[0]["f6"] += 100
            when = NOW + timedelta(minutes=i)
            result = scan(app, rows, when)
            assert result["status"] == "success", result
            assert result["discovery_trade_date"] == DAY
            assert result["mainboard_touch_signals"] == 4
            assert app.consume_board(when)["status"] == "duplicate_skipped"
            assert leaders.call_count == score.call_count == alerts.call_count == i
            assert alerts.call_args.kwargs["stale"] is False
            assert when.strftime("%H:%M") in db.get_metadata("leader_pool:v1:state")
        paper.assert_not_called()
        events = db.limit_touch_events(DAY)
        assert all(e["signal_source"] == "local_board_limit" for e in events)
        assert len(events) == 4
        assert not five_minute_history(db, when)
        assert len(five_minute_history(db, when + timedelta(minutes=5))) == 2000
        with db.connect() as con:
            assert con.execute("SELECT COUNT(*) FROM quote_snapshots").fetchone()[0] == 4000
        for i, reason in [(3, "unchanged"), (4, "frozen")]:
            assert scan(app, rows, NOW+timedelta(minutes=i))["reason"] == reason
        assert alerts.call_count == 2
    app.provider.realtime_quotes.assert_not_called()
    app.provider.kpl_list.assert_not_called()
    assert app.collect_once(NOW)["reason"] == "board_worker_only"


def test_https_restarts_from_page_one_after_partial_tcp(market):
    app, rows = market

    def partial(*args, **kwargs):
        yield rows[:10]
        raise CCWError("tcp_timeout")

    fallback = [dict(r, f124=NOW.timestamp()) for r in rows]
    with (patch.object(board, "tcp_pages", partial),
          patch.object(board, "pages", return_value=[fallback]) as fetch,
          patch.object(app.clock, "china_now", return_value=NOW)):
        board.tick(app.database, app.settings, NOW)
        assert fetch.call_args.args == ("eastmoney_https",)
        result = app.consume_board(NOW)
        assert result["status"] == "success"
        status = app.health()["market"]["board_pipeline"]
        assert status["fallback_reason"] == "tcp_timeout"
        assert status["date_verified"]
        assert result["quotes"] == 2000
        assert app.consume_board(NOW+timedelta(seconds=121))["reason"] == "expired"


def test_no_fallback_on_unsafe_peer_or_bad_batch(market):
    app, rows = market
    with (patch.object(board, "tcp_pages", side_effect=CCWError("tcp_unsafe_peer")),
          patch.object(board, "pages") as fetch):
        board.tick(app.database, app.settings, NOW)
        assert app.consume_board(NOW)["reason"] == "tcp_unsafe_peer"
        fetch.assert_not_called()
    app.notifier.send_text.assert_not_called()


def test_block_excluded_endpoints_and_old_slots(market):
    app, rows = market
    for key in ("clszt", "clsag"):
        with pytest.raises(CCWError, match="not_configured"):
            Client(Settings("x", app.database.path, app.database.archive_dir,
                            ccw_api_key="dummy"), app.database).get(key, {})
    assert scan(app, rows, NOW)["reason"] == "baseline"
    stats = board.read(app.database, app.settings, NOW)["snapshot"]
    assert usable(dict(stats, bounded=100), NOW) == "limits"
    assert usable(dict(stats, motion={"state": "regressed"}), NOW) == "regressed"
    assert usable(stats, NOW+timedelta(days=1)) == "expired"
    assert usable(stats, NOW.replace(hour=12)) == "expired"
    assert usable(dict(stats, finished=(NOW+timedelta(minutes=1)).isoformat()),
                  NOW+timedelta(minutes=1)) == "expired"


def test_opportunity_uses_latest_good_batch_only(market):
    app, rows = market
    scan(app, rows, NOW)
    rows[0]["f6"] += 200
    when = NOW + timedelta(minutes=1)
    assert scan(app, rows, when)["status"] == "success"
    args = dict(category="high_value_opportunity", title="样本", body="离线验证", severity="high")
    with patch.object(app.clock, "china_now", return_value=when):
        app._send_alert(dedupe_key="good", **args)
        app._send_alert(dedupe_key="good", **args)
        app.notifier.send_text.assert_called_once()
        assert "源时间未核实" in app.notifier.send_text.call_args.args[1]
    later = when + timedelta(minutes=1)
    assert scan(app, rows, later)["reason"] == "unchanged"
    with patch.object(app.clock, "china_now", return_value=later):
        app._send_alert(dedupe_key="bad", **args)
        app.notifier.send_text.assert_called_once()


def test_board_setting_disables_legacy_rt_k(monkeypatch):
    monkeypatch.setenv("STOCKTOPIC_BOARD_QUOTES", "true")
    monkeypatch.setenv("TUSHARE_RT_K_ENABLED", "true")
    monkeypatch.setenv("STOCKTOPIC_RT_K_OPT_IN", "true")
    assert not Settings.from_env(require_secrets=False).tushare_rt_k_enabled


def test_confirmed_reason_enters_radar_and_formal_events(market):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    from stocktopic.radar_sync import read

    app, rows = market
    app.settings = replace(app.settings, ccw_radar_enabled=True, ccw_api_key="offline",
                           ccw_limit_pool_enabled=True)
    scan(app, rows, NOW)
    at = NOW + timedelta(minutes=1)
    rows[0]["f6"] += 2000
    feed = dict(thszt={r["f12"] + ".SH": dict(
        source="thszt", reason="减速器", price=11, first="09:37:25", last="09:50:18",
        high_days="4天3板", opens=1, seen_at=at.isoformat()) for r in rows[:4]},
        status={"thszt": "ok"}, kplzt={})
    with (patch.object(board, "fetch_pool", return_value=feed),
          patch.object(board, "tcp_pages", return_value=[rows]),
          patch.object(app.clock, "china_now", return_value=at),
          ThreadPoolExecutor(max_workers=1) as executor):
        board.tick(app.database, app.settings, at, executor=executor)
        assert app.consume_board(at)["status"] == "success"
    result = read(app.database, app.settings, now=at)["snapshot"]
    assert result["reason_audit"]["with_reason"] == 4
    assert result["themes"][0]["direct"] == 4
    assert result["themes"][0]["height"] is None
    event = app.database.limit_touch_events(DAY)[0]
    assert event["limit_reason"] == "减速器" and event["reason_source"] == "thszt"
    assert event["themes"] and event["limit_up_time"] == "093725"
    assert event["last_limit_time"] == "095018"
    app.provider.realtime_quotes.assert_not_called()
