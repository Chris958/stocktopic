# StockTopic V0.17 · Mac mini 部署与 CCW 激活

适用于已经运行 V0.15 或 V0.16 的 Mac mini。保留原 SQLite 数据和 Tushare 配置，继续关闭 rt_k。应用仍由原 LaunchAgent 启动。此次升级不增加 Python 依赖。

## 1. 无 Token 升级

在原项目目录操作。先检查 git status，确认没有需要保留的未提交修改。PR #37 在原 V0.16 分支上更新至 V0.17。合入 main 后可将下面的分支名改为 main。

```bash
git status --short
git fetch origin codex/v0.16-market-radar &&
git switch codex/v0.16-market-radar &&
git pull --ff-only origin codex/v0.16-market-radar &&
bash scripts/upgrade_v017.sh
```

脚本检查 Mac 安装目录、虚拟环境、配置和数据库，备份 .env 与 SQLite 到 data/backups/before-v017-*，执行 quick_check 后重启，检查 /health 和前端入口。备份含密钥，应只保存在受保护的本机目录。已有情绪回补记录继续复用，新增数据表自动创建。若检测到主动启用了 rt_k，脚本会停止，先将 .env 中的 STOCKTOPIC_RT_K_OPT_IN 设为 false。

尚未配置 CCW 时仍有 Tushare 分批热榜与盘后雷达。若希望提前检查网络，可运行以下无密钥探测。它验证 HTTPS 端点可达性，401 或 403 也说明服务有响应，并不代表账户已授权。

```bash
.venv/bin/python scripts/ccw.py check
```

## 2. 购买后激活

```bash
bash scripts/activate_ccw.sh
```

1. 默认对官方 API 地址进行无密钥 HTTPS 检测。浏览器始终只访问 StockTopic 自己的接口，不直接调用上游。
2. 若 HTTPS 不可达，脚本在部分连接错误下会询问是否启用 HTTP。按回车可取消。证书验证失败时默认中止。若供应商明确只能用 HTTP，可执行 `bash scripts/activate_ccw.sh --http`，仍必须手动输入 HTTP 确认。明文模式只允许官方固定地址，不使用代理或重定向。密钥和响应途经网络时仍可能被截取或篡改。此模式禁用收盘情绪备源，只作观察。尽量使用 HTTPS。
3. 在终端隐藏输入 Token，不要在命令参数、仓库或聊天中粘贴。脚本优先用前一个交易日的 clszt 校验日期及涨停字段，缺少日历时尝试实时池。验证通过后才原子更新 .env（权限 600），重新启动 LaunchAgent 并检查运行状态。若校验失败，不写入新密钥，不重启。验证历史池不等于验证实时权限。
4. 登录查看「发现」和「市场情绪」。登录后可访问 `/api/v1/radar` 查看聚合状态。未开市时，盘中卡片等待下次采集。Mac 须保持开机、登录和联网，休眠期间不会采集。

若已经确认供应商支持 HTTPS，且希望给情绪回补启用 CCW 日历与日线备源，可使用 `bash scripts/activate_ccw.sh --backup`。历史日线的昨收、涨跌停价和 ST 名单仍依赖 Tushare。每次激活按本次参数重新设置备源开关。

## 3. 数据范围

| 数据 | 时间与用途 |
| --- | --- |
| clszt 财联社涨停 | 开市上午、下午每 5 分钟一次，交叉核对主板名单和已有涨停价，按原因归类龙头候选 |
| scqx 市场情绪 | 同一采样周期独立记录上涨、下跌、非 ST 涨跌停及供应商情绪。选中历史复盘日时隐藏 |
| tck 题材库 | 显示各题材源时间、热度和涨停数，保留真实 0 和缺失值区别。仅供对照，不改变沪深主板排序 |
| fplztyy 复盘啦 | 16:45 后补充收盘涨停原因，和本地收盘、Tushare 及 clszt 对照 |
| Tushare | 股票池、风险名单、涨跌停价、交易日历、历史回补、分批热榜及收盘校验 |

供应商概览与主板收盘周期口径不同，二者分开保存。仅有源站地址、TCP 配置或示例代码时，程序不会执行远端脚本或继续转发密钥。全市场逐股行情和 L2 不在本次自动采集范围内。本版本不进行实盘下单，不触发新的交易提醒。

## 4. 自检与退出

运行 `.venv/bin/python scripts/ccw.py status` 可读取本机已保存的快照和最近一次任务结果，不发起供应商请求。收盘后才激活时，scqx 和 tck 等待下个交易时段。手动探测不会写入盘中快照。

复盘啦当日收盘使用 realtime 且不传日期，历史复盘使用 history 加日期。收盘报告按交易日校验，允许发布时间早于查询时间。升级后仍在处理同一收盘日的后台任务会自动重试旧版的复盘啦 400 记录。对尚未发布等临时错误，当日 19 点前每隔 30 分钟重试。补采若丢失已有主池或已成功的 CCW 数据源，将保留原收盘快照。

下列探测各发送一次请求。仅输出脱敏状态，建议在盘中运行。dcag 若提示 adapter_required，表示还需要根据签约后的实际返回格式开发源站适配。

```bash
.venv/bin/python scripts/ccw.py probe --page clszt
.venv/bin/python scripts/ccw.py probe --page scqx
.venv/bin/python scripts/ccw.py probe --page tck
.venv/bin/python scripts/ccw.py probe --page dcag
```

- 本机不再限制每天的 CCW 请求总数，旧的 `CCW_DAILY_BUDGET` 自动忽略。按上海日期统计带密钥的请求次数，包括失败、激活校验和手动探测。查看 status 不发起供应商请求。
- 共用同一数据库路径的后台、命令行和无密钥预检合计在任意连续 1 秒内最多发起 9 次请求。超出时自动等待，收到响应头或请求失败后各自再等待 1 秒才释放名额。限流状态保存在数据库旁的 `.ccw-rate.sqlite3` 文件中，不包含密钥。其他设备和独立数据库分别计数。
- 401 暂停调用，修正 Token 后重新激活。403 仅暂停对应接口及模式。429 遵循 Retry-After 等待，无有效指示时默认暂停 5 分钟。
- 过期、跨日或字段异常时显示失败原因，保留最近可用结果和时间。无上游时间的观测会显示待核实。不要据此自动交易。
- 暂停 CCW 时运行 `bash scripts/activate_ccw.sh disable`。关闭采集并重启，保留原密钥，继续使用 Tushare。若需彻底撤销应向供应商吊销密钥，并保护含旧配置的备份。
- 若需回到原代码，在原目录切回升级前记录的分支或提交，执行 `launchctl kickstart -k "gui/$(id -u)/com.chris958.stocktopic"`。本次升级只新增表，不需要默认恢复旧数据库，以免丢失后续数据。

[供应商文档](https://www.codingchangeworld.com/api-subscription/docs/) · [接口额度与频率](https://www.codingchangeworld.com/api-subscription/docs/#limits)
