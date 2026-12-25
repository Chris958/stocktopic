"""Local CCW setup. Credentials are never arguments, URL components or console output."""
import argparse
import getpass
import http.client
import json
import os
import shutil
import sys
import tempfile
import time
from collections import Counter
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path

from configure_integrations import APP_DIR, read_values, write_updates

from stocktopic.board_quotes import MIN_COUNT, MIN_COVERAGE
from stocktopic.config import Settings
from stocktopic.db import Database
from stocktopic.market_clock import MarketClock
from stocktopic.providers.board import (
    identity,
    inspect_quote,
    number,
    pages,
    profile,
    route,
)
from stocktopic.providers.ccw import (
    VENDOR_HTTP,
    VENDOR_HTTPS,
    CCWError,
    Client,
    preflight,
    table_rows,
    transport,
)
from stocktopic.providers.dcag_codec import extract

HINTS = {
    "tcp_unknown_schema": "dcag 协议说明无法识别，未切换数据源",
    "tcp_column_mismatch": "dcag 字段顺序变化，未切换数据源",
    "tcp_invalid_parameters": "dcag 连接参数或字段格式异常，未切换数据源",
    "http_400": "请求参数不被接受，当天复盘啦请用实时模式且不传日期",
    "http_401": "密钥无效、过期或出口 IP 不在白名单内",
    "http_403": "请核对本接口或查询模式的套餐权限",
    "http_404": "当日尚无可用数据，可在开盘后再试",
    "http_429": "上游限流或额度不足，请稍后再试",
    "not_json": "没有收到 JSON，请核对服务地址",
    "rate_store_unavailable": "无法读写限流记录，请检查数据目录权限和磁盘空间",
    "invalid_certificate": "证书校验失败，请检查网络与系统时间，未关闭证书校验",
    "adapter_required": "接口只返回源站配置，尚未获取实际行情",
    "not_configured": "请先完成密钥配置",
}


def choose_endpoint(cfg, use_http):
    if not use_http:
        url = cfg.ccw_base_url if cfg.ccw_base_url.startswith("https://") else VENDOR_HTTPS
        secure = replace(cfg, ccw_api_key="", ccw_base_url=url, ccw_allow_http=False)
        if url != VENDOR_HTTPS:
            raise SystemExit("已配置自定义网关。激活脚本仅向官方地址发送密钥，未更改配置。")
        try:
            preflight(secure)
            print("HTTPS 检测通过，后续请求将校验证书。")
            return secure
        except CCWError as exc:
            print("HTTPS 无密钥探测结果", str(exc))
            if str(exc) not in {"connection_failed", "tls_error", "timeout", "not_api"}:
                raise
    print("供应商文档列出 HTTP。启用后密钥和数据将明文传输，可能被截获或篡改。")
    print("仅向 api.codingchangeworld.com 发送，禁用重定向、系统代理和收盘日线备源。")
    if input("输入 HTTP 接受此风险，直接回车取消 ").strip() != "HTTP":
        raise SystemExit("已取消，未发送密钥。")
    plain = replace(cfg, ccw_api_key="", ccw_base_url=VENDOR_HTTP, ccw_allow_http=True)
    preflight(plain)
    return plain


def configure(cfg, db, args, values):
    if not sys.stdin.isatty():
        raise SystemExit("请在 Mac 终端内运行，密钥不能通过命令行参数或管道提供。")
    chosen = choose_endpoint(cfg, args.http)
    plain = transport(chosen) == "http"
    if args.backup and plain:
        raise SystemExit("明文模式禁用收盘备源。请移除 --backup 后再配置。")
    key = getpass.getpass("输入 CCW Token，回车保留原值 ").strip() or values.get("CCW_API_KEY")
    if not key or not key.isascii() or not key.isprintable() or any(c in key for c in "'\" "):
        raise SystemExit("密钥为空或含无效字符")
    client = Client(replace(chosen, ccw_api_key=key), db)
    today = MarketClock.china_now().strftime("%Y%m%d")
    prior = db.previous_trade_date(today)
    params = {"mode": "history", "date": date.fromisoformat(prior).isoformat()} if prior else {
        "mode": "realtime"
    }
    data = client.get("fplztyy", params, day=prior or None, validating=True)
    rows = table_rows(data)
    if not any(("代码" in r or "stock_code" in r) and "涨停原因" in r for r in rows):
        raise CCWError("missing_pool_fields")
    print("复盘啦涨停样本校验通过", params["mode"], "记录数", len(rows))
    write_updates({
        "CCW_API_KEY": key, "CCW_BASE_URL": chosen.ccw_base_url,
        "CCW_ALLOW_HTTP": str(plain).lower(), "CCW_RADAR_ENABLED": "true",
        "CCW_OVERVIEW_ENABLED": "true", "STOCKTOPIC_RADAR_ENABLED": "true",
        "CCW_BACKUP_ENABLED": str(args.backup).lower(),
        "STOCKTOPIC_RT_K_OPT_IN": "false", "TUSHARE_RT_K_ENABLED": "false",
    })
    with db.connect() as con:
        con.execute("DELETE FROM ccw_pauses WHERE reason IN ('http_401','http_403')")
        con.execute("UPDATE ccw_usage SET blocked=0 WHERE day=?",
                    (date.fromisoformat(today).isoformat(),))
        con.execute("DELETE FROM metadata WHERE key='radar_job_v2'")


def status(cfg):
    """Inspect the running local service without sending a provider request."""
    if not cfg.app_api_token:
        raise SystemExit("缺少本机 APP_API_TOKEN")
    conn = http.client.HTTPConnection("127.0.0.1", cfg.port, timeout=10)
    try:
        conn.request("GET", "/api/v1/radar",
                     headers={"Authorization": "Bearer " + cfg.app_api_token})
        response = conn.getresponse()
        if response.status != 200:
            raise SystemExit(f"本机雷达 HTTP {response.status}")
        info = json.load(response)
    except OSError:
        raise SystemExit("暂未连上本机雷达，若刚重启请稍后再查。") from None
    finally:
        conn.close()
    job = info.get("job") or {}
    snap = info.get("snapshot") or {}
    print("雷达", info["state"], "传输", info["transport"],
          "本机今日请求", info["calls"], "次", end=" ")
    if info.get("requests_per_second"):
        print("无每日上限，每秒最多", info["requests_per_second"], "次")
    else:
        print("旧版每日上限", info.get("budget", "—"))
    print("最近任务", job.get("at"), "复盘啦模式", job.get("fplztyy_mode") or "—",
          job.get("sources", {}))
    if job.get("kept_close"):
        print("补采未通过，保留原收盘快照。")
    print("已存快照", snap.get("day"), snap.get("slot"), "主池来源", snap.get("primary"),
          "主池数量", snap.get("pool_size"), "题材数", len(snap.get("themes", [])),
          "复盘啦", snap.get("sources", {}).get("fplztyy", "—"))
    if snap.get("reason_audit"):
        audit = snap["reason_audit"]
        print("涨停原因", audit.get("with_reason", "—"), "/", audit.get("sealed", "—"),
              "备用解析", audit.get("filled", "—"), "价格冲突", audit.get("price_conflicts", "—"),
              "来源状态", audit.get("status", {}))
    if "reason_review" in snap:
        review = snap["reason_review"]
        print("盘后核对", len(review), "条，原文不同", sum(
            item["state"] == "different" for item in review))
    board = info.get("board") or {}
    job = board.get("job") or {}
    if board:
        print("沪深主板", board["state"], "最近尝试", job.get("slot", "—"),
              "数据源", job.get("source", board.get("source", "—")),
              "dcag", job.get("dcag", {}),
              "页数", job.get("pages", 0), "名单匹配", job.get("matched", 0),
              "有效", job.get("accepted", 0), "/", job.get("expected", "—"),
              "错误", job.get("error", "无"))
        if job.get("retries") or (job.get("error") and job.get("page")):
            print("最后请求页", job["page"], "本页尝试", job["attempt"],
                  "整批重试", job.get("retries", 0))
        if job.get("rejected"):
            print("名单内未通过", job["rejected"])
        if board.get("snapshot"):
            snap = board["snapshot"]
            print("本机采集完成", snap["finished"],
                  "源时间未核实，仅供观察" if snap.get("date_verified") is False else "")
            motion = snap.get("motion")
            if motion:
                print("主板分钟观察", snap["slot"], "耗时", snap["elapsed"], "秒",
                      "行情变化", motion["state"], "价格变化", motion["changed"],
                      "成交额增加", motion["amount_up"], "盘中分", snap.get("pulse"))
    comparison = info.get("minute")
    if comparison:
        print("同分钟对照", comparison["slot"], "双源封板", comparison["shared"],
              "龙头候选", len(comparison["leaders"]), "暂停原因", comparison.get("paused", "无"))
    for page, feed in info.get("market", {}).items():
        print(page, feed.get("state"), feed.get("slot") or "—", feed.get("error") or "")


def show_retry(page, reason, delay):
    print(f"东方财富第 {page} 页 {reason}，{delay} 秒后重试本页。", flush=True)


def board_audit(db):
    """Read-only after-close dry run for the independent HTTPS route."""
    now = MarketClock.china_now()
    day = now.strftime("%Y%m%d")
    if now.hour < 15 or not db.calendar_status(day):
        raise SystemExit("请在当日交易收盘后运行，盘中用 status 查看自动采集。")
    universe = db.active_stock_map()
    if not universe:
        raise SystemExit("本地有效主板名单为空，停止检查。")
    seen, errors = set(), Counter()
    started = time.monotonic()
    matched = good = missing = outside_missing = 0
    print("盘后只读检查 · 东方财富 HTTPS · 当日", day, "本地主板", len(universe), flush=True)
    progress = {}
    try:
        batches = pages("eastmoney_https", progress=progress, on_retry=show_retry)
        for index, batch in enumerate(batches, 1):
            now = MarketClock.china_now()
            if now.strftime("%Y%m%d") != day:
                raise CCWError("date_changed")
            for raw in batch:
                code = identity(raw)
                if code in seen:
                    raise CCWError("duplicate_code")
                seen.add(code)
                no_price = (number(raw.get("f2")) or 0) <= 0
                missing += no_price
                if code not in universe:
                    outside_missing += no_price
                    continue
                matched += 1
                row, error = inspect_quote(raw, code, universe[code]["name"], now)
                if row:
                    good += 1
                else:
                    errors[error] += 1
            if index == 1 or index % 5 == 0:
                print("已检查", index, "页", len(seen), "条，名单内匹配", matched, flush=True)
    except CCWError as exc:
        page = progress.get("page", "—")
        attempt = progress.get("attempt", "—")
        raise SystemExit(
            f"东方财富 HTTPS 检查中止 {exc}，第 {page} 页，本页尝试 {attempt} 次，"
            f"已读取 {len(seen)} 条，不计算整批覆盖率。"
        ) from None
    expected = len(universe)
    print("源站", len(seen), "条，耗时", round(time.monotonic()-started, 1), "秒",
          "整批重试", progress.get("retries", 0), "次")
    print("缺价合计", missing, "名单外", outside_missing, "名单内", missing-outside_missing)
    print("本地未匹配", expected-matched, "名单内未通过", dict(errors))
    print("当日字段合格", good, "/", expected, f"{good/expected:.2%}",
          "达到数量门槛" if good >= max(MIN_COUNT, expected*MIN_COVERAGE) else "未达到数量门槛")
    print("盘后未校验盘中 10 分钟时效，未写入快照。")


def activate_tcp(cfg, db):
    if not cfg.ccw_radar_enabled or not cfg.ccw_api_key or cfg.tushare_rt_k_enabled:
        raise SystemExit("请先确认 CCW 已开启，rt_k 已关闭。")
    info = Client(cfg, db).get("dcag", {"mode": "realtime"})
    plan = extract(info)
    print("dcag TCP 目标", plan.host, plan.port, "每页 100 条")
    if transport(cfg) == "http":
        print("CCW 使用明文 HTTP，返回的地址可能被篡改。")
    if input("核对供应商地址和端口后输入 TCP 启用，回车取消 > ").strip() != "TCP":
        raise SystemExit("已取消，未更改配置。")
    root = Path("data/backups")
    root.mkdir(parents=True, exist_ok=True)
    dest = Path(tempfile.mkdtemp(prefix="v018-tcp-", dir=root)) / ".env"
    shutil.copyfile(".env", dest)
    os.chmod(dest, 0o600)
    print("配置备份", dest)
    write_updates({"STOCKTOPIC_BOARD_SOURCE": "dcag_tcp", "STOCKTOPIC_BOARD_QUOTES": "true",
                   "STOCKTOPIC_DCAG_PLAN": json.dumps(asdict(plan), separators=(",", ":"))})
    print("已固定 dcag TCP 参数。HTTPS 备援由 STOCKTOPIC_BOARD_FALLBACK 控制。")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["configure", "probe", "disable", "check", "status",
                                            "board-check", "profiles", "board-audit",
                                            "activate-tcp"])
    parser.add_argument("--page", choices=["dcag", "scqx", "rx", "fplztyy", "m5",
                                           "ag", "thsag", "trade_days", "tck"],
                        default="fplztyy")
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--backup", action="store_true")
    parser.add_argument("--http", action="store_true", help="仅在本机确认明文风险后启用")
    args = parser.parse_args()
    os.chdir(APP_DIR)
    values = read_values()
    if args.action == "disable":
        write_updates({"CCW_RADAR_ENABLED": "false", "CCW_BACKUP_ENABLED": "false",
                       "CCW_OVERVIEW_ENABLED": "false", "CCW_ALLOW_HTTP": "false",
                       "CCW_BASE_URL": VENDOR_HTTPS})
        return
    cfg = Settings.from_env(require_secrets=False)
    if cfg.board_source == "dcag_tcp" and args.action in ("board-audit", "board-check"):
        print("已启用 dcag TCP，仅读取本机采集状态。")
        return status(cfg)
    if args.action == "board-audit":
        return board_audit(Database(cfg.db_path, cfg.archive_dir, read_only=True))
    if args.action == "status":
        return status(cfg)
    if args.action == "check":
        preflight(replace(cfg, ccw_base_url=VENDOR_HTTPS, ccw_api_key="", ccw_allow_http=False))
        print("供应商 HTTPS 端点可达。未使用密钥，权限待验证。")
        return
    db = Database(cfg.db_path, cfg.archive_dir)
    if not db.path.is_file():
        raise SystemExit("请先升级至 V0.17")
    with db.connect() as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='ccw_pauses'").fetchone():
            raise SystemExit("数据库尚未升级，请先启动 V0.17")
    if args.action == "activate-tcp":
        return activate_tcp(cfg, db)
    if args.action in ("board-check", "profiles"):
        client = Client(cfg, db)
        if args.action == "profiles":
            for index, key in enumerate(("dcag", "thsag", "ag")):
                if index:
                    time.sleep(3)
                result = profile(client, key)
                print(key, result, flush=True)
                if result.get("error") in ("http_401", "http_429"):
                    break
            return
        desc = profile(client) if cfg.ccw_radar_enabled and cfg.ccw_api_key else {}
        source = route(desc)
        print("dcag 结构", desc, "取数路径", source, flush=True)
        progress = {}
        rows = next(pages(source, progress=progress, on_retry=show_retry))
        total = progress["source_total"]
        stamps = sum(bool(number(r.get("f124"))) for r in rows)
        prices = sum(bool(number(r.get("f2"))) for r in rows)
        print("HTTPS 首页记录", len(rows), "源站总数", total, "有价格", prices,
              "有时间戳", stamps, "仅检查结构，盘中另验覆盖和时效")
        if not stamps or not prices:
            raise SystemExit("首屏缺少必要行情字段")
        return
    if args.action == "configure":
        return configure(cfg, db, args, values)
    params = {}
    if args.page in {"rx", "m5"}:
        if not args.date:
            parser.error("日线及五分钟线需要 --date YYYY-MM-DD")
        params = {"date": str(args.date), "page_size": 100, "page": 1}
    elif args.page != "trade_days":
        params = {"mode": "realtime"} if not args.date else {
            "mode": "history", "date": str(args.date),
        }
    data = Client(cfg, db).get(args.page, params)
    rows = data.get("dates", []) if args.page == "trade_days" else table_rows(data)
    print(json.dumps({"page": args.page, "rows": len(rows), "transport": transport(cfg),
                      "dated_today": data.get("date") == str(MarketClock.china_now().date()),
                      "has_timestamp": bool(data.get("updated_at") or data.get("fetched_at")),
                      "stock_code": any(isinstance(r, dict) and
                                         ("代码" in r or "stock_code" in r or "code" in r)
                                         for r in rows)}))


if __name__ == "__main__":
    try:
        main()
    except CCWError as exc:
        raise SystemExit(f"{exc} {HINTS.get(str(exc), '请核对服务地址、网络及权限')}") from None
    except Exception:
        raise SystemExit("配置或请求失败，请检查版本和本机配置。") from None
