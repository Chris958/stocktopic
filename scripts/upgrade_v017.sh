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
"$python_bin" - <<'PY'
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

import stocktopic
from stocktopic.api import create_app
from stocktopic.config import Settings

if (stocktopic.__version__ != "0.17.0"
        or not Path(stocktopic.__file__).resolve().is_relative_to(Path("src").resolve())):
    raise SystemExit("虚拟环境未指向本目录的 V0.17 源码，请检查安装路径。")
settings = Settings.from_env()
if settings.tushare_rt_k_enabled:
    raise SystemExit("检测到主动启用了实时采集，请先设置 STOCKTOPIC_RT_K_OPT_IN=false。")
if not settings.db_path.is_file():
    raise SystemExit("原数据库不存在，请先核对 STOCKTOPIC_DB_PATH。")
create_app(settings)
root = Path("data/backups")
root.mkdir(parents=True, exist_ok=True)
backup = Path(tempfile.mkdtemp(prefix="before-v017-", dir=root))
print("备份目录", backup.resolve(), flush=True)
shutil.copyfile(".env", backup / ".env")
uri = settings.db_path.resolve().as_uri() + "?mode=ro"
with closing(sqlite3.connect(uri, uri=True)) as source:
    with closing(sqlite3.connect(backup / "stocktopic.sqlite3")) as target:
        source.backup(target, pages=2048)
        if target.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise SystemExit("备份验证失败，未重启服务。")
print("配置及数据库已备份，校验通过。")
PY

if launchctl print "$service" >/dev/null 2>&1; then
  launchctl kickstart -k "$service"
else
  launchctl bootstrap "gui/$(id -u)" "$plist"
fi

"$python_bin" - <<'PY'
import json
import time
from urllib.request import urlopen

from stocktopic.config import Settings

cfg = Settings.from_env()
base = f"http://127.0.0.1:{cfg.port}"
deadline = time.monotonic() + 120
while time.monotonic() < deadline:
    try:
        with urlopen(base + "/health", timeout=3) as response:
            health = json.load(response)
        if health.get("version") == "0.17.0" and health.get("database") == "reachable":
            if health.get("integrations", {}).get("tushare_rt_k_enabled") is not False:
                raise SystemExit("实时采集未关闭，请检查启动环境。")
            with urlopen(base + "/sentiment", timeout=3) as page:
                if b'id="marketRadar"' in page.read():
                    print("V0.17 服务及题材雷达页面正常，rt_k 已关闭。")
                    if health.get("status") != "ok":
                        print("部分数据源状态降级，请查看 /health 中的警告。")
                    print("题材雷达", base + "/")
                    print("稍后执行 bash scripts/activate_ccw.sh 配置 Token。")
                    break
    except (OSError, ValueError):
        pass
    time.sleep(2)
else:
    raise SystemExit("尚未确认升级成功，请检查 logs/stocktopic.err.log。")
PY
