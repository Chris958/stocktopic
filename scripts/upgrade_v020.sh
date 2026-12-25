#!/usr/bin/env bash
# Upgrade an existing editable Mac installation with unchanged Python dependencies.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
python_bin="$PWD/.venv/bin/python"
service="gui/$(id -u)/com.chris958.stocktopic"
plist="$HOME/Library/LaunchAgents/com.chris958.stocktopic.plist"
if [[ "$(uname -s)" != Darwin || ! -x "$python_bin" || ! -f .env || ! -f "$plist" ]]; then
  echo "未找到原 Mac 安装所需的 .venv、.env 或 LaunchAgent，请核对目录。" >&2
  exit 1
fi
installed_dir="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$plist")"
if [[ ! "$installed_dir" -ef "$PWD" ]]; then
  echo "当前目录与 LaunchAgent 使用的目录不同，已停止。" >&2
  exit 1
fi
mode="${1:-enable}"
if [[ "$mode" != enable && "$mode" != disable && "$mode" != tcp ]]; then
  echo '用法 bash scripts/upgrade_v020.sh [enable|disable|tcp]' >&2
  exit 1
fi
"$python_bin" - "$mode" <<'PY'
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import stocktopic
from stocktopic.api import create_app
from stocktopic.config import Settings
from stocktopic.upgrade_backup import backup_database

sys.path.insert(0, str(Path('scripts').resolve()))
from configure_integrations import write_updates

if (stocktopic.__version__ != "0.20.2" or
        not Path(stocktopic.__file__).resolve().is_relative_to(Path("src").resolve())):
    raise SystemExit("虚拟环境未指向当前目录的 V0.20.2 源码。")
cfg = Settings.from_env()
if sys.argv[1] != "disable":
    if cfg.board_source == "dcag_tcp" and sys.argv[1] != "tcp":
        import json
        from stocktopic.providers.dcag_codec import Plan
        try:
            Plan(**json.loads(cfg.dcag_plan))
        except (TypeError, ValueError, OverflowError):
            raise SystemExit("TCP 参数未就绪，请先核对原安装。") from None
if cfg.tushare_rt_k_enabled:
    raise SystemExit("请关闭 STOCKTOPIC_RT_K_OPT_IN 后再升级。")
if not cfg.db_path.is_file():
    raise SystemExit("原数据库不存在，停止升级。")
with closing(sqlite3.connect(cfg.db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
    db.execute("SELECT day FROM radar_snapshots LIMIT 1")
create_app(cfg)
enable = sys.argv[1] != "disable"
if enable and shutil.disk_usage(cfg.db_path.parent).free < 1024**3:
    raise SystemExit("可用空间低于 1 GiB，未启用新采集器。")
root = Path("data/backups")
root.mkdir(parents=True, exist_ok=True)
folder = Path(tempfile.mkdtemp(prefix="v0202-", dir=root))
shutil.copyfile(".env", folder / ".env")
os.chmod(folder / ".env", 0o600)
if enable:
    backup_database(cfg.db_path, folder / "stocktopic.sqlite3")
print("本地备份", folder)
if sys.argv[1] != "tcp" and cfg.board_quotes_enabled != enable:
    write_updates({"STOCKTOPIC_BOARD_QUOTES": str(enable).lower()})

PY
if [[ "$mode" == tcp ]]; then
  "$python_bin" scripts/ccw.py activate-tcp
fi
if launchctl print "$service" >/dev/null 2>&1; then
  launchctl kickstart -k "$service"
else
  launchctl bootstrap "gui/$(id -u)" "$plist"
fi
"$python_bin" - "$mode" <<'PY'
import http.client
import json
import sys
import time
from stocktopic.config import Settings

cfg = Settings.from_env()
for attempt in range(60):
    conn = http.client.HTTPConnection("127.0.0.1", cfg.port, timeout=3)
    try:
        conn.request("GET", "/health")
        health = json.load(conn.getresponse())
        if (health.get("version") == "0.20.2" and health.get("database") == "reachable"
                and health.get("integrations", {}).get("tushare_rt_k_enabled") is False
                and health.get("integrations", {}).get("board_quotes_enabled") == (sys.argv[1] != "disable")):
            conn.request("GET", "/api/v1/board-quotes?size=1",
                         headers={"Authorization": "Bearer " + cfg.app_api_token})
            r = conn.getresponse()
            board = json.load(r)
            state = board.get("state")
            source = (board.get("job") or {}).get("source") or board.get("source")
            if (sys.argv[1] != "disable" and cfg.board_source == "dcag_tcp"
                    and source != "dcag_tcp" and not (board.get("job") or {}).get("fallback_reason")):
                time.sleep(2)
                continue
            if r.status == 200 and state and (state == "disabled") == (sys.argv[1] == "disable"):
                print("V0.20.2 服务正常，rt_k 已关闭，主板采集状态", state,
                      "数据源", source or "—", "盘中采集间隔 60 秒")
                print("盘中涨停原因开关", health["integrations"]["ccw_limit_pool_enabled"])
                if sys.argv[1] != "disable" and not health["integrations"]["ccw_limit_pool_enabled"]:
                    print("请检查 CCW 密钥、雷达和 CCW_LIMIT_POOL_ENABLED 配置。")
                print("正式扫描", health.get("market", {}).get("board_pipeline"))
                break
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    time.sleep(2)
else:
    raise SystemExit("服务或开关状态未确认，请查看 logs/stocktopic.err.log。")
PY
"$python_bin" scripts/ccw.py status
