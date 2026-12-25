# StockTopic V0.20.0 主板分钟行情接入正式跟踪

适用环境为已安装 V0.19.1、已配置 dcag TCP 的 Mac mini。沿用已有本机配置。新分支来自 `codex/v0.16-market-radar` 的 `4afc02b`。无新增 Python 依赖，无表结构迁移。不会自动下单。

## 升级

建议在收盘后执行。先用 `git status --short` 确认本地修改，不要覆盖未提交的文件。请保留主库大小加至少 1 GiB 的磁盘空间，并预留后续分钟数据的增长空间。

```bash
cd ~/stocktopic &&
git fetch origin codex/v0.20-ccw &&
git switch codex/v0.20-ccw &&
git pull --ff-only origin codex/v0.20-ccw &&
bash scripts/upgrade_v020.sh
```

脚本核对 LaunchAgent 和安装目录，备份配置及主库，校验 SQLite 副本，启用主板采集，重启并核对服务。备份目录含敏感配置，请勿上传。已启用 TCP 的机器不用重新输入 Token。原有 HTTP 网关配置仍会明文传输密钥，TCP 报价无加密且没有交易所时间，不应据此自动下单。升级不会发送测试消息，盘中有效信号仍会使用已配置的飞书与 AI 服务。

## 盘中核对

```bash
cd ~/stocktopic
.venv/bin/python scripts/ccw.py status
.venv/bin/python - <<'PY'
import json, urllib.request
from stocktopic.config import Settings
cfg = Settings.from_env()
with urllib.request.urlopen(f"http://127.0.0.1:{cfg.port}/health", timeout=10) as r:
    data = json.load(r)
print(data["version"], data["integrations"]["tushare_rt_k_enabled"])
print(data["market"]["board_pipeline"])
PY
```

- 预期版本为 0.20.0，rt_k 为 False。休市时可以没有新数据。开市日 09:30–11:29、13:00–14:59 每分钟尝试采一批。正式扫描读取完整缓存，不重复请求行情。发现任务仍有并发保护，慢任务、超时和缺批会跳过，无补发。
- 在发现页检查有效覆盖和来源。TCP 首批、午后首批、断档或换源后首批用于建立基准。相邻有效分钟发生变化后，检查 board_pipeline 的 status 为 success 且 slot 前进，源时间仍标记未核实。成功表示扫描已完成，不保证当分钟有候选或通知。
- 主板名单至少 2000 只，行情匹配至少 98%，当日限价覆盖有效行情至少 98%，正式扫描还要求有效 OHLC、成交额和成交量覆盖至少 95% 名单且至少 2000 只。超过 120 秒、跨分钟采集、整批不动、成交额明显回退及最新失败批次均暂停正式更新。五分钟异动只比对相隔五分钟的记录。
- 在发现页看涨停数和行业或历史题材关联。盘中取主板现价与官方限价，实际触板只记录采样证据。收盘优先本地已确认数据和 Tushare 涨停表，开启概览后可从 16:45 起用复盘啦补充原因。原来的存量快照不删除。
- `STOCKTOPIC_BOARD_FALLBACK` 默认 true。TCP 瞬时连接失败、短帧、分页不全或覆盖不足时，同分钟最多重新取一次完整东财 HTTPS 批次，无密钥，不拼页。下分钟重试 TCP。两条路径共用东财上游。认证、限流或不安全目标不会触发换源。备用失败只显示历史参考。可设 false 并重启关闭备援。
- 飞书继续仅发送正式题材和高价值机会，盘中发送前复核最新批次。2–3 只早期观察不通知。风险开关、全新板块规则和个股推送留待后续版本。未启用模拟成交和回测联动。

## 回退

需要暂时停止主板采集时运行 `bash scripts/upgrade_v020.sh disable`。停用后独立概览任务可继续运行。回到原安装版本用下列命令。旧版本保留旧的供应商调用逻辑，若要继续排除财联社，请先关闭 CCW 雷达。不要覆盖或删除当前主库，保留升级前备份供核对。

```bash
cd ~/stocktopic &&
git switch codex/v0.16-market-radar &&
bash scripts/upgrade_v019.sh
```
