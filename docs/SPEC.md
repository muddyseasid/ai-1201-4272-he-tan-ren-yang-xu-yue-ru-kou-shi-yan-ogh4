# 河滩认养续约入口实验接口与数据契约

组织续约入口版本 → 到期窗口 → 互斥档位及拥塞回执 → 切回人工收件。同一查询固定读一个 SQLite 版本。配置表不变时，发布复用之前的模块版本；倒排只复制原有效切片并替换受影响的键。

## 业务请求

- `POST /api/route-renewal` 接受 `query`、`scope`、`limit`、`facts` 及可选 `thread`、`location`。`query` 最长 480 个字符，结果量上限 20。样本业务字段为 `agreement`, `renew_at`, `campaigns`, `maximum_notice_age`, `left_until_renewal`, `max_pilot_ratio`；`facts.location_code`（或顶层 `location`）标识申请所属片区，取值与入库渠道的 `location_code` 同构。
- `POST /api/releases` 接受 `command`、`expected`、`reason`、按模块传递的 `operations`、`withdrawals` 或独立 `restore`。每项变更全量替换同键记录，`{"ref":"物料标识","delete":true}` 删除原记录。相同命令重试返回原回执；以同一标识提交不同内容返回 409。
- `GET /api/status` 返回已提交的版本号、当前模块摘要和最近 15 次发布。每条查询也记录版本、请求者和结果数量。有效期及窗口为 `[starts, ends)`，时间字段按 UTC 秒处理，样本用独立重放时钟。
- 结果信用度与候选筛选属于业务规则。主要文本通道以标题、别名和原文的命中权重结合当前可见集合的逆文档频率打分；另一条按业务字段独立召回。秩融合对每路第 r 位累加 `权重 / (常数 + r)`，同分按记录号。窗口、权限、禁用和版本条件仍能淘汰命中项。

## 新一轮分桶、分域熔断与邻区回执

- 分桶只锚定**续约期**而不锚定熔断轮次：`intake_allocator` 的 `period`（可选；别名 `renewal_period`）显式给出续约期坐标，缺省时用 `facts.renew_at`，再缺省用 `thread`/`actor`。`epoch` 只标识回执轮次并用于隔离上一轮失败；熔断进入新一轮（轮换 `epoch`）后，同一续约期内同一组织的 `experiment.bucket` 保持不变，`period` 写入应答上下文。
- 审件回执按 `(experiment, arm, epoch)` 汇总的同时，台账另建业务域键 `(..., scope)` 与片区键 `(..., scope, location)`。`review_saturation` 策略可带 `neighbors`（邻片区 `location_code` 列表，别名 `neighbor_locations` 等）：本区样本不足 `minimum` 时，邻区回执的**条数**计入观察底限（`review_evidence.borrowed_measured`），但熔断判定只用本区窗口的失败率与耗时（`degraded`），邻区拥塞不会被并入。本区窗口缺失时不做熔断判断。
- 熔断按业务域（请求 `scope` 与策略 `lane`）隔离：某域失败率/耗时超限只把该次查询的试验臂切回 `control` 并登记 `review_circuit_open`；应答 `context.domain_circuits` 给出各已配置域的 `open`/`healthy` 摘要，健康域的查询照常分到 `variant` 并交付试点渠道。
- `campaign_occupancy` 的互斥范围跨域：除本域（含 `global`）的活动标签与预留操作者外，任一有效期内、任意 `lane` 的租约若在 `reserved` 中登记了请求组织（`facts.agreement`），或其 `namespace`/`flag` 命中该组织的 `campaigns`，即拦住试点（`conflicting_campaign`，跨域另记 `cross_domain_occupancy` 与 `context.cross_domain_occupancy`）。拦截只改 `experiment.arm`/`reason`，`experiment.bucket` 原分桶值保留。

## 发布表字段

| 模块表 | 职责 | 字段 |
|---|---|---|
| `shore_terms` | 组合词条按业务域和有效期解析，再沿别名展开。 | `form`, `expansions`, `scope`, `priority` |
| `renewal_intakes` | 维护倒排索引，并把业务域的独立召回与词语召回做秩融合。 | `label`, `group`, `field`, `keywords`, `location_code`, `quality`, `filing_from`, `filing_until`, `organization`, `arm`, `notice_age`, `service_seats`, `bank_reach`, `active_days`, `permit_years`, `absent_signatures`, `survey_hold`, `contact_volume`, `pilot_ratio`, `review_weight`, `available_forms`, `overlapping_campaigns`, `consent_hold`, `completed_clearance`, `shared_sessions`, `median_review`, `queue_spare`, `reviewer_count`, `attachment_errors` |
| `renewal_windows` | 认养合同续约只能在窗口内进入线上申报 | `start_field`, `end_field`, `span`, `cutoff` |
| `intake_allocator` | 稳定分槽并保留一部分原线下入口流量 | `experiment`, `salt`, `epoch`, `traffic`, `variant`, `control` |
| `campaign_occupancy` | 组织占用其他试验档位时回到常规续约；跨业务域的同组织并发活动同样拦截 | `namespace`, `reserved`, `flag` |
| `review_saturation` | 从续约回执约定时间计算审件拥塞熔断；邻区只补样本底限、不串拥塞 | `minimum`, `error_cap`, `max_elapsed`, `neighbors` |
| `renewal_entry` | 按交付门槛生成业务动作，附参考数据和诊断。 | `group_cap`, `min_score` |

`intake_allocator` 行字段在 `experiment`, `salt`, `epoch`, `traffic`, `variant`, `control` 之外可选 `period`（续约期坐标；分桶哈希为 `(salt, period, scope, agreement)`，不含轮换的 `epoch`）。策略行通用包络为 `ref`, `lane`（缺省 `global`，与请求 `scope` 同域时优先）, `weight`, `starts`, `ends`。

## 异常与恢复

单行时间区间倒置、重复业务键、已删除记录重复删或同一作用域内规则重叠时，发布回执登记原因码，保留同批其他有效变更。
通过 `restore` 指向已提交版本，系统提交一个新的发布号。撤回登记及当前的权限或禁用表继续生效，可由发布者单独调整。
查询降级统一由相同业务路径输出。无匹配时 `result` 为空，`context.decision` 返回带 `no_action` 的结论。
