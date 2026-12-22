> 本页仅适用于 V0.16。当前版本请使用 [Mac mini V0.17 升级与激活指南](mac-mini-ccw-v017.md)。

# V0.16 热门题材与板块龙头候选

在「发现」打开热门题材，展开方向查看候选股。涨停池和热榜观察各有日期及时间，跨日不会沿用上一天的人气排名。全量主板行情与本页分开运行，保持 rt_k 关闭。任务只写入本地观察记录，不会写入正式题材、原龙头池或下单队列。

## Mac mini 升级

在原安装目录拉取包含 V0.16 的代码后运行以下命令。脚本检查安装路径，备份 .env 与 SQLite 并校验，再重启 LaunchAgent。此前回补的交易日会复用，无需清库。

```bash
bash scripts/upgrade_v016.sh
```

仅有 Tushare 时即可使用收盘雷达和热榜观察。盘中每 20 分钟检查一次是否出现新的热榜批次，实际批次以页面的榜单时间为准。盘后从上海时间 16:45 开始尝试生成当日涨停雷达。当天无可用数据时保留上次快照和日期。

## 取得试用密钥后

先让供应方确认 HTTPS 地址。默认尝试 `https://api.codingchangeworld.com/api/v1/page`，尚未使用真实密钥核验。若供应方分配了其他可信 HTTPS 地址，在本机 .env 设置 CCW_BASE_URL 到 page 层，不含接口名和查询参数。程序拒绝明文 HTTP 和重定向。请勿将密钥发到聊天、命令行参数、Git 或日志。

```bash
.venv/bin/python scripts/ccw.py configure
.venv/bin/python scripts/ccw.py probe --page clszt
.venv/bin/python scripts/ccw.py probe --page dcag
```

configure 通过隐藏输入写入权限为 600 的 .env。默认仅启用雷达。加 `--backup` 同时启用收盘情绪的日历和日线备源，重新运行时可回车保留原密钥。probe 每次单独使用一次预算，仅打印结构摘要。历史接口可用 `probe --page rx --date 2026-12-21`，选择已收盘的交易日。若返回 adapter_required，说明当前响应只提供源站配置，程序不会执行上游代码、转发密钥或跟随返回的地址。若返回 connection_or_json，先确认 HTTPS 服务及证书，再检查网络。

探测成功后运行以下命令让后台重读配置。若试用到期，先执行 `.venv/bin/python scripts/ccw.py disable` 再重启。单独关闭全部雷达采集可将 STOCKTOPIC_RADAR_ENABLED 设为 false。仅关闭情绪备源使用 CCW_BACKUP_ENABLED=false。

```bash
launchctl kickstart -k "gui/$(id -u)/com.chris958.stocktopic"
```

CCW_DAILY_BUDGET 默认 55，按上海自然日计，按实际套餐调整。雷达、备源与本机探测共用预算，失败请求也计入。HTTP 401、403、429 后当日暂停 CCW 请求，次日自动重新尝试。账户在其他设备上的调用不包含在此预算中。

## 数据路径与验证

| 用途 | 主路径 | 备用或降级 |
| --- | --- | --- |
| 情绪回补日历 | Tushare trade_cal | CCW trade_days，拒绝已知日期冲突、周末开市、异常长缺口或覆盖不足 |
| 情绪收盘输入 | V0.15 本地数据，缺失时用 Tushare daily | CCW rx 不复权日线，股转手，昨收及涨跌停价仍需 Tushare stk_limit |
| 盘中人气 | Tushare ths_hot 同日最近可用批次 | 仅列出有至少两只主板股上榜的概念。更新失败保留同日旧榜并标记延迟，不参与新快照排序 |
| 盘中涨停 | CCW clszt 每五分钟采样 | 故障时保留旧快照并标记过期。仅有榜单时不生成盘中涨停判断 |
| 收盘涨停 | 本地已核验情绪输入，缺失时用 Tushare limit_list_d | 可用 CCW clszt 历史池补充涨停原因或兜底。只补充主池已有股票的证据 |

原沪深主板名单、ST、停复牌、更名、昨收和涨跌停边界仍依赖 Tushare。收盘情绪沿用至少 2000 只且覆盖率不低于 99% 的校验。备源不修复 Tushare 整站故障。盘中池只代表采样时源站报告的涨停，无法还原采样间隔内的炸板、回封或逐笔成交。未提供可信时间的盘中数据标记为待核实。这里不计算全市场盘中情绪分数。

题材成员优先使用当日涨停原因，缺失时使用已有高置信主题或行业并标明关联推断。沿用项目方向别名，同一只股票在同一方向只算一次。2 到 3 只早期观察，4 只及以上区分直接证据和关联待核实。题材按涨停数、最高身位、直接证据数依次排序。股内比较连续板数、是否逐日核验、开板次数、涨停时间、热榜排名和来源匹配数。开板次数和时间缺失时排在已知数据之后。连板以此前连续交易日收盘记录核验，缺口不跨越。排名是观察顺序，无法推导收益概率。

登录后可访问 `/api/v1/radar` 或 `/api/v1/radar?day=20261221` 查看最近一份已存快照。job、调用预算为当前运行状态。盘中样本保留约 30 天，收盘快照长期保留。上线验证时核对日期、沪深主板范围、源站时间、涨停池内的样本、连续板数及收盘差异，勿将模拟测试结果当作实盘表现。

## 参考文档

- [CCW 页面接口](https://www.codingchangeworld.com/api-subscription/docs/#responses)
- [Tushare 涨跌停列表](https://tushare.pro/document/2?doc_id=298)
- [Tushare 热榜](https://tushare.pro/document/2?doc_id=320)
- [Tushare 每日涨跌停价格](https://tushare.pro/document/2?doc_id=183)
