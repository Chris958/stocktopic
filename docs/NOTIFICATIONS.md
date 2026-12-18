# 飞书通知

## 触发范围

- 本地2–3股`early_observation`继续保存、显示和计数，不创建`local_observation`预警，不发送通知。
- 飞书推送 `formal_theme`（含重新入池）、`high_value_opportunity` 和 `board_gene_limit_up`。
- `early_watch_theme`、`high_risk`、数据故障及未知类别只保存系统预警，不请求飞书、不记发送失败；风险评分与网页提示继续保留。
- 自动正式入池须当日至少4只实际涨停；3只涨停加1只炸板不会正式入池。
- 通知统一由飞书自定义机器人发送；未配置飞书时仅保存业务预警，不回退企业微信。
- 不补发旧预警；原去重及送达历史保留。手动“测试飞书机器人”仍可发送连接测试消息。

## 重点观察 · 连板基因

- `board_gene.csv` 固定收录 2021-12-20 至 2026-12-18 期间连续收盘涨停至少 4 天的 870 个主板代码。历史高度、日期沿用 [KK 资本历史复盘](https://keiicapital.cn/days/) 的归档口径，可能与公告口径有差异。名单不会自动滚动扩充。
- 「发现」页可按代码或名称搜索，可查看今日预警及未在行情池的股票。预警时间以北京时间展示，实际送达状态在「预警」页查看。题材池、龙头候选的标志只表示命中名单，不参与准入或评分。
- 沿用系统主板行情池，剔除 ST、退市整理和非活跃股票。开启 `TUSHARE_RT_K_ENABLED` 后，每 5 分钟在上午、下午交易时段核对最新成交价和当日官方涨停价。仅最高价触板、无成交、无有效涨停价、陈旧行情均不触发。
- 股票无需进入题材池，首次采样封板即可单独提醒。两次采样间短暂封板后开板可能漏报。交易日 17:10 用当日收盘价补查，须有完整日行情及有效涨停价。启动回填不补历史提醒。
- 预警按交易日和代码持久去重，回封、服务重启及收盘补查都不会重复创建。每只股票一条消息，复用现有飞书配置及发送失败记录。网页的今日预警数包含未送达的记录。

## Mac配置

更新到最新main后运行：

```bash
./scripts/configure_integrations.sh --feishu-only
```

只会提示飞书Webhook及可选签名密钥，秘密输入不回显，原有行情、AI、账号及数据库配置保留。
配置以原子替换方式保存到权限为600的`.env`，脚本随后重启launchd服务。

```dotenv
FEISHU_BOT_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/REPLACE_WITH_LOCAL_SECRET
FEISHU_BOT_SECRET=
```

若飞书机器人开启了签名校验，填写对应签名密钥；否则留空。Webhook和签名密钥不能写入Git、
页面、日志或PR。示例地址仅为占位符，实际地址只在本机配置。

升级安装只补齐空配置项，不会将旧企业微信地址当作飞书地址。旧`WECOM_BOT_WEBHOOK`已停用。
网页“预警”页的“测试飞书机器人”调用受原有认证和CSRF保护的
`POST /api/v1/admin/feishu-test`。旧`wecom-test`路径仅保留兼容别名，也只发送飞书。

## 送达与排错

- `health.integrations.notification_channel=feishu`、`feishu_group_robot=true`表示已配置；`notification_policy=opportunities_and_board_gene_limit_up` 表示已启用重点观察股推送策略。
- `latest_feishu_error`保存最近发送失败及处理建议；`last_feishu_success_at`保存最近接口成功时间。
- 飞书业务`code=0`或旧协议`StatusCode=0`才标记成功，HTTP 200本身不算成功。
- 关键词不匹配`19024`、IP白名单拒绝`19022`、签名错误`19021`及失效地址不盲目重试。
- 网络错误、HTTP 429/5xx和限流最多共尝试3次；完整JSON请求（含签名和转义）不超过20KB。
- 现有预警去重键继续生效；接口成功只表示机器人接受，不证明用户已阅读。

页面显示具体发送通道。旧数据库列`pushed_wecom`作为兼容送达标志复用，API增加`pushed`和
`push_channel`，每条新预警通道记录在现有metadata，历史记录仍标记企业微信。无数据库迁移。

协议参考：[飞书自定义机器人官方指南](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot)。

抑制推送的原因保存在`metadata.alert_push_policy:<alert_id>`，API通过`push_policy`返回，页面标明“仅系统内提示”。筛选依据为业务类别，正式机会的`critical`优先级不会被误判为风险。
