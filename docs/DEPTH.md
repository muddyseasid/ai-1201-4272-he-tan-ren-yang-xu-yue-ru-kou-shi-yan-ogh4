# 规则和回归索引

## 功能模块

| 模块 | 使用者动作 | 入口 | 核心文件 | 回归测试 |
|---|---|---|---|---|
| M1 shore_terms | 组合词条按业务域和有效期解析，再沿别名展开。 | `shore_terms.service` | `src/shoreadopt/shore_terms/rewrite.py` `src/shoreadopt/shore_terms/contracts.py` | `tests/test_shore_terms.py` |
| M2 renewal_intakes | 维护倒排索引，并把业务域的独立召回与词语召回做秩融合。 | `renewal_intakes.service` | `src/shoreadopt/renewal_intakes/retrieval.py` `src/shoreadopt/renewal_intakes/contracts.py` | `tests/test_renewal_intakes.py` |
| M3 renewal_windows | 认养合同续约只能在窗口内进入线上申报 | `renewal_windows.service` | `src/shoreadopt/renewal_windows/decisions.py` `src/shoreadopt/renewal_windows/contracts.py` | `tests/test_renewal_windows.py` |
| M4 intake_allocator | 稳定分槽并保留一部分原线下入口流量 | `intake_allocator.service` | `src/shoreadopt/intake_allocator/decisions.py` `src/shoreadopt/intake_allocator/contracts.py` | `tests/test_intake_allocator.py` |
| M5 campaign_occupancy | 组织占用其他试验档位时回到常规续约 | `campaign_occupancy.service` | `src/shoreadopt/campaign_occupancy/decisions.py` `src/shoreadopt/campaign_occupancy/contracts.py` | `tests/test_campaign_occupancy.py` |
| M6 review_saturation | 从续约回执约定时间计算审件拥塞熔断 | `review_saturation.service` | `src/shoreadopt/review_saturation/decisions.py` `src/shoreadopt/review_saturation/contracts.py` | `tests/test_review_saturation.py` |
| M7 renewal_entry | 按交付门槛生成业务动作，附参考数据和诊断。 | `renewal_entry.service` | `src/shoreadopt/renewal_entry/publication.py` `src/shoreadopt/renewal_entry/contracts.py` | `tests/test_renewal_entry.py` |

## 边界回归

| 编号 | 业务边界 | 处理位置 | 测试 |
|---|---|---|---|
| TRAP-54 | 更新词条后下一次检索使用新展开。 | `src/shoreadopt/shore_terms/rewrite.py` | `tests/test_shore_terms.py::TestBusinessRules::test_replacement_drops_previous_expansion` |
| TRAP-50 | 两个召回通道用名次合并，重复候选未重复占位。 | `src/shoreadopt/renewal_intakes/retrieval.py` | `tests/test_renewal_intakes.py::TestBusinessRules::test_reciprocal_ranking` |
| TRAP-42 | 未来版本及撤回记录被排除。 | `src/shoreadopt/renewal_intakes/retrieval.py` | `tests/test_renewal_intakes.py::TestBusinessRules::test_visibility_clock` |
| TRAP-43 | 没有可交付候选时给出空动作和原因。 | `src/shoreadopt/renewal_entry/publication.py` | `tests/test_renewal_entry.py::TestBusinessRules::test_empty_decision` |
| TRAP-53 | 同条业务记录重放时其他写请求不会改写结果；重排在预期版本中确定。 | `src/shoreadopt/desk.py` | `tests/test_release_lifecycle.py::TestReleaseLifecycle::test_request_does_not_inherit_previous_candidates` |
| TRAP-26 | 两个调用方不能用同一旧版本各自推进发布。 | `src/shoreadopt/desk.py` | `tests/test_release_lifecycle.py::TestReleaseLifecycle::test_stale_revision_does_not_publish` |
| TRAP-14 | 同一批内重复业务键被一并隔离。 | `src/shoreadopt/shore_terms/service.py` | `tests/test_shore_terms.py::TestBusinessRules::test_reject_duplicate_references` |
| TRAP-23 | 档期结束端点不能排入新任务。 | `src/shoreadopt/renewal_windows/decisions.py` | `tests/test_renewal_windows.py::TestBusinessRules::test_exclusive_end` |

## 新一轮规则回归（续约期分桶 / 分域熔断 / 邻区回执 / 跨域占用）

| 业务边界 | 处理位置 | 回归测试 |
|---|---|---|
| 轮换熔断轮次（`epoch`）后，同一续约期组织仍落在原分桶；`period` 或 `renew_at` 是稳定坐标。 | `src/shoreadopt/intake_allocator/decisions.py::subject` `renewal_period` | `tests/test_frontier_rules.py::TestRenewalPeriodBucketStability` |
| 邻区回执只补 `minimum` 样本底限；失败率与耗时仍只按本区窗口判定，邻区拥塞不串入。 | `src/shoreadopt/review_saturation/decisions.py::FeedbackBoard` `evaluate_health` | `tests/test_frontier_rules.py::TestNeighborReceiptBorrowing` |
| 业务域失败率超限只熔断该域试验；健康域查询照常分入 `variant` 并保留试点渠道；`domain_circuits` 输出分域摘要。 | `src/shoreadopt/review_saturation/decisions.py::domain_health_summary` | `tests/test_frontier_rules.py::TestBusinessDomainCircuitIsolation` |
| 跨业务域的并发活动占用同一组织时同样拦住试点；只改 `arm`，`experiment.bucket` 原分桶值保留。 | `src/shoreadopt/campaign_occupancy/decisions.py::evaluate_mutex` | `tests/test_frontier_rules.py::TestCrossDomainOrganizationOccupancy` |
| 台账端到端：片区/业务域维度回执落库（`lookups.location`、`journal.measured` 多维键），并串联借样、分域熔断、新一轮桶稳定与跨域占用。 | `src/shoreadopt/journal.py` `src/shoreadopt/schema.py` | `tests/test_frontier_rules.py::TestFrontierJournalLifecycle` |

新维度的输入约定：请求可选顶层 `location` 或 `facts.location_code`；回执窗口键兼容 `(experiment, arm, epoch)`、`(..., domain)` 与 `(..., domain, location)` 三种元组形状，旧三键帧与既有重放脚本保持不变。
