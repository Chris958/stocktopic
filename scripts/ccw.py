"""Local setup and credential-safe diagnostics. Never print URLs or response bodies."""
import argparse
import getpass
import json
import os
from datetime import date

from configure_integrations import APP_DIR, read_values, write_updates

from stocktopic.config import Settings
from stocktopic.db import Database
from stocktopic.market_clock import MarketClock
from stocktopic.providers.ccw import CCWError, Client, table_rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["configure", "probe", "disable"])
    parser.add_argument("--page", choices=["clszt", "dcag", "scqx", "rx", "fplztyy", "m5",
                                           "ag", "thsag", "clsag", "trade_days"], default="clszt")
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--backup", action="store_true")
    args = parser.parse_args()
    os.chdir(APP_DIR)
    values = read_values()
    if args.action == "disable":
        write_updates({"CCW_RADAR_ENABLED": "false", "CCW_BACKUP_ENABLED": "false"})
        return
    if args.action == "configure":
        key = getpass.getpass("CCW API Key（回车保留原值） ").strip() or values.get("CCW_API_KEY")
        if not key or not key.isascii() or not key.isprintable() or any(c in key for c in "'\" "):
            raise SystemExit("密钥为空或含无效字符")
        write_updates({"CCW_API_KEY": key, "CCW_RADAR_ENABLED": "true",
                       "CCW_BACKUP_ENABLED": str(args.backup).lower(),
                       "STOCKTOPIC_RT_K_OPT_IN": "false", "TUSHARE_RT_K_ENABLED": "false"})
        return
    cfg = Settings.from_env(require_secrets=False)
    db = Database(cfg.db_path, cfg.archive_dir)
    if not db.path.is_file():
        raise SystemExit("请先完成 V0.16 升级")
    client = Client(cfg, db)
    params = {}
    if args.page in {"rx", "m5"}:
        if not args.date:
            parser.error("日线及五分钟线需要 --date YYYY-MM-DD")
        params = {"date": str(args.date), "page_size": 100, "page": 1}
    elif args.page != "trade_days":
        params = {"mode": "realtime"} if not args.date else {
            "mode": "history", "date": str(args.date),
        }
    try:
        now = MarketClock.china_now()
        data = client.get(args.page, params)
        rows = data.get("dates", []) if args.page == "trade_days" else table_rows(data)
        print(json.dumps({"page": args.page, "rows": len(rows),
                          "dated_today": data.get("date") == str(now.date()),
                          "has_timestamp": bool(data.get("updated_at") or data.get("fetched_at")),
                          "stock_code": any(isinstance(r, dict) and
                                             ("代码" in r or "stock_code" in r or "code" in r)
                                             for r in rows)}))
    except CCWError as exc:
        raise SystemExit(str(exc)) from None
    except Exception:
        raise SystemExit("请求或解析失败，请检查版本和配置") from None


if __name__ == "__main__":
    main()
