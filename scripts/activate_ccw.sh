#!/usr/bin/env bash
# Configure an existing installation, then restart its LaunchAgent and check local health.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
python_bin="$PWD/.venv/bin/python"
service="gui/$(id -u)/com.chris958.stocktopic"
plist="$HOME/Library/LaunchAgents/com.chris958.stocktopic.plist"
if [[ "$(uname -s)" != Darwin || ! -x "$python_bin" || ! -f .env || ! -f "$plist" ]]; then
  echo "请在 Mac mini 原安装目录完成 V0.17 升级。" >&2
  exit 1
fi
installed_dir="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$plist")"
if [[ ! "$installed_dir" -ef "$PWD" ]]; then
  echo "当前目录和 LaunchAgent 的工作目录不一致。" >&2
  exit 1
fi
action=configure
if [[ "${1:-}" == "disable" ]]; then action=disable; shift; fi
"$python_bin" scripts/ccw.py "$action" "$@"
if launchctl print "$service" >/dev/null 2>&1; then
  launchctl kickstart -k "$service"
else
  launchctl bootstrap "gui/$(id -u)" "$plist"
fi
"$python_bin" - "$action" <<'PY'
import json
import sys
import time
from urllib.request import ProxyHandler, build_opener

from stocktopic import __version__
from stocktopic.config import Settings

cfg = Settings.from_env()
url = f"http://127.0.0.1:{cfg.port}/health"
opener = build_opener(ProxyHandler({}))
for _ in range(60):
    try:
        with opener.open(url, timeout=2) as response:
            health = json.load(response)
        flags = health.get("integrations", {})
        if (health.get("version") == __version__ and health.get("database") == "reachable"
                and flags.get("ccw_radar") is (sys.argv[1] == "configure")
                and flags.get("tushare_rt_k_enabled") is False):
            print("服务已确认加载配置，rt_k 已关闭。")
            if flags["ccw_radar"]:
                print("请登录查看「发现」与「市场情绪」。盘中接口在交易时段自动采集。")
            break
    except (OSError, ValueError):
        pass
    time.sleep(2)
else:
    raise SystemExit("未确认配置生效，请核对 LaunchAgent 和 logs/stocktopic.err.log。")
PY
