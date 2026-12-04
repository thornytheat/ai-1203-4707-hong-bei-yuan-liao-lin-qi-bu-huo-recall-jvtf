# 深度工程与模块架构登记

- 项目名称：`bakery_ingredient_recall`（烘焙原料临期补货召回）
- 业务领域：AI/ML - 搜索与推荐
- 交付形态：纯后端
- 视觉流派：CLI/API
- 架构特征：8 个物理隔离业务子包（严格 DAG，无跨模块循环依赖、无私有文件穿透）+ SQLite WAL 状态与台账持久化 + 原子 JSON 快照 + 并发占用强一致与回执裁定状态机

## 功能模块

| 模块编号 | 子包名称 | 职责摘要 | 核心源码 | 对应测试 |
|---|---|---|---|---|
| M1 | `bakery_demand_norm` | 门店缺口单解析、质量/体积单位混用归一、量纲冲突拦截与 Decimal 精确累加 | `src/bakery_ingredient_recall/bakery_demand_norm/dto.py` `src/bakery_ingredient_recall/bakery_demand_norm/unit_normalizer.py` | `tests/test_bakery_demand_norm.py` |
| M2 | `ingredient_bm25` | 烘焙原料词项/别称/工艺标签加权 BM25 检索、空命中安全返回与失衡评测指标 | `src/bakery_ingredient_recall/ingredient_bm25/dto.py` `src/bakery_ingredient_recall/ingredient_bm25/bm25_engine.py` | `tests/test_ingredient_bm25.py` |
| M3 | `recipe_vector_recall` | 配方营养工艺向量召回、抗极值在线 LogSumExp/Softmax 与动态 Padding 批推理一致 | `src/bakery_ingredient_recall/recipe_vector_recall/dto.py` `src/bakery_ingredient_recall/recipe_vector_recall/softmax_ranker.py` | `tests/test_recipe_vector_recall.py` |
| M4 | `basket_cooccur_net` | 主辅料连带共购图谱 1-2 跳召回、推导图拓扑环检测与配置/上游摘要缓存失效 | `src/bakery_ingredient_recall/basket_cooccur_net/dto.py` `src/bakery_ingredient_recall/basket_cooccur_net/cooccur_graph.py` | `tests/test_basket_cooccur_net.py` |
| M5 | `coldchain_ban_gate` | 冷链超温/临期安全底线/黑名单强过滤与版本号乐观锁防陈旧写入覆盖 | `src/bakery_ingredient_recall/coldchain_ban_gate/dto.py` `src/bakery_ingredient_recall/coldchain_ban_gate/lock_guard.py` | `tests/test_coldchain_ban_gate.py` |
| M6 | `shelf_life_fusion` | 三路异构分数 RRF+分位数无尺度融合、IPS 位置去偏与安全窗口 FEFO 排序 | `src/bakery_ingredient_recall/shelf_life_fusion/dto.py` `src/bakery_ingredient_recall/shelf_life_fusion/rrf_calibrator.py` | `tests/test_shelf_life_fusion.py` |
| M7 | `restock_ledger` | 绑定黑名单版本与批次效期摘要的 SQLite WAL 台账持久化与 SHA-256 原子快照 | `src/bakery_ingredient_recall/restock_ledger/dto.py` `src/bakery_ingredient_recall/restock_ledger/wal_journal.py` | `tests/test_restock_ledger.py` |
| M8 | `transfer_allocation` | 把三路融合排序结果落成库房照单拣货的调拨清单；批次占用 `BEGIN IMMEDIATE` 强一致不超实存；缺口单 `(order_id,demand_digest)` 超时重试幂等；拣货开始即冻结批次数量；并发抢批时裁定原回执 `KEEP_ORIGINAL`/`SWITCH_BATCH` 并原子作废旧回执、拦截失效回执拣货 | `src/bakery_ingredient_recall/transfer_allocation/dto.py` `src/bakery_ingredient_recall/transfer_allocation/allocation_store.py` `src/bakery_ingredient_recall/transfer_allocation/allocation_service.py` | `tests/test_transfer_allocation.py` |

## 深度登记表（TRAP 矩阵）

| TRAP 编号 | 真实业务与算法风险 | 防护实现方案 | 代码位置 | 验证测试 |
|---|---|---|---|---|
| TRAP-10 | 门店高频拆单场景下浮点累加 1000 行产生精度漂移 | 全量采用字符串初始化 `Decimal` 并按 `0.001` 刻度 `ROUND_HALF_UP` 量化汇总 | `src/bakery_ingredient_recall/bakery_demand_norm/unit_normalizer.py` | `tests/test_bakery_demand_norm.py::TestBakeryDemandNorm::test_trap10_thousand_fractional_lines_decimal_precision` |
| TRAP-15 | 缺口单混用 `g`/`kg`、`mL`/`L` 或误把质量与体积相加 | 显式划分质量/体积/计数三类量纲，按精确换算表归一且展示必带单位，跨量纲直接抛 `UNIT_DIMENSION_MISMATCH` | `src/bakery_ingredient_recall/bakery_demand_norm/unit_normalizer.py` | `tests/test_bakery_demand_norm.py::TestBakeryDemandNorm::test_trap15_mixed_mass_and_volume_unit_normalization` |
| TRAP-43 | 零命中查询或全负样本评测桶导致 `NDCG/F1/PR-AUC` 除零崩溃或虚高 | 检索返回显式 `EMPTY_CANDIDATES`/`EMPTY_QUERY`/`EMPTY_INDEX`，评测区分空正样本策略并计算 PR-AUC、宏/微平均 F1 与空集计数 | `src/bakery_ingredient_recall/ingredient_bm25/bm25_engine.py` | `tests/test_ingredient_bm25.py::TestIngredientBm25::test_trap43_all_negative_bucket_metrics_no_zero_division` |
| TRAP-31 | 极值 Logits（`±500` 或 `-800`）直接求指数导致 `Inf`/`NaN` 或 `0/0` 下溢 | 单趟在线维护运行极值与重缩放和实现 `stable_logsumexp` 与 `online_softmax`，并与 50 位 `Decimal` 参考值误差 `<1e-6` | `src/bakery_ingredient_recall/recipe_vector_recall/softmax_ranker.py` | `tests/test_recipe_vector_recall.py::TestRecipeVectorRecall::test_trap31_extreme_logits_logsumexp_and_online_softmax` |
| TRAP-53 | 变长配方特征动态 Padding 拼批时哨兵填充值污染范数与相似度，致 `batch=1` 与 `batch=8` 结果漂移 | 在标准化与余弦计算中全程透传逐样本有效掩码，严格禁止跨样本统计，保障单条与混长拼批误差 `<1e-6` | `src/bakery_ingredient_recall/recipe_vector_recall/softmax_ranker.py` | `tests/test_recipe_vector_recall.py::TestRecipeVectorRecall::test_trap53_batch1_equals_mixed_length_batch8_with_padding` |
| TRAP-54 | 共购推导图出现环路依赖或修改超参/上游篮子后静默复用陈旧缓存 | Kahn 拓扑排序加 DFS 环路径回溯阻断 `COOCCUR_GRAPH_CYCLE`；缓存键绑定 `code_version + config_hash + upstream_digest`，变更即失效并拒收旧缓存 | `src/bakery_ingredient_recall/basket_cooccur_net/cooccur_graph.py` | `tests/test_basket_cooccur_net.py::TestBasketCooccurNet::test_trap54_config_change_invalidates_stale_cache_and_recomputes` |
| TRAP-26 | 多调度终端并发修改冷链禁配黑名单时旧提交覆盖新禁配条目 | 内存门禁与 SQLite `BEGIN IMMEDIATE` 更新均校验 `expected_revision == current_revision`，陈旧版本直接拒收 `CONFLICT_STALE_REVISION` | `src/bakery_ingredient_recall/coldchain_ban_gate/lock_guard.py` | `tests/test_coldchain_ban_gate.py::TestColdChainBanGate::test_trap26_optimistic_lock_rejects_stale_revision_update` |
| TRAP-50 | BM25（`0..30`）、向量（`0..1`）与共购（`0..10`）直接相加导致单路垄断，且首屏曝光偏置压制尾部优质批次 | 采用 RRF 秩融合加经验分位数校准确保乘以常数倍不改排序，叠加 IPS 逆倾向加权纠偏提升尾部高质原料召回 | `src/bakery_ingredient_recall/shelf_life_fusion/rrf_calibrator.py` | `tests/test_shelf_life_fusion.py::TestShelfLifeFusion::test_trap50_channel_scale_invariance_under_1000x_bm25_multiplier` |
| TRAP-71 | 两张单并发抢同一批货，先查后写产生超卖：占用合计超过实存，库房拣货时无货可拣 | 占用汇总用 Decimal 精确求和，容量校验与回执/分配行写入同在 `BEGIN IMMEDIATE` 事务，SQLite 写锁串行化；规划期还累计本单多行分段，存储层再做事务内聚合复核，超限整体回滚 | `src/bakery_ingredient_recall/transfer_allocation/allocation_store.py` `src/bakery_ingredient_recall/transfer_allocation/allocation_service.py` | `tests/test_transfer_allocation.py::TestOccupancyInvariantAndConcurrency::test_two_threads_race_same_batch_exactly_one_wins_no_oversell`、`test_eight_threads_300_against_1000_stock_exactly_three_occupy`、`test_multi_line_same_batch_accumulates_within_receipt` |
| TRAP-72 | 缺口单超时后门店/调度器重试，同一需求被重复占货，库存被同一单锁两遍 | 以 `(order_id, demand_digest)` 为幂等作用域：`transfer_order_pointer` 快路径回放当前回执，`transfer_order_guard` 首写守卫兜底并发首写；客户端 `idempotency_key` 部分唯一索引；换批后重试回放最新版本而非已作废 v1 | `src/bakery_ingredient_recall/transfer_allocation/allocation_store.py` `src/bakery_ingredient_recall/transfer_allocation/allocation_service.py` | `tests/test_transfer_allocation.py::TestIdempotentRetry::test_same_order_digest_retry_replays_without_double_occupation`、`test_concurrent_identical_retries_produce_one_receipt` |
| TRAP-73 | 可替代单持回执占死唯一临期货源，而只能用该批的单无法开工；换批后库房仍照失效旧回执拣错批次/数量 | 裁定器比较持有方切换可行性与竞争单不可替代性：持有方 `ISSUED` 且有等量替代批、竞争单无替代时执行 `SWITCH_BATCH` 单事务切刀（旧回执 `SUPERSEDED`+释放、新回执 v+1、指针切换、双侧事件）；已 `PICKING/PICKED` 一律 `KEEP_ORIGINAL` 并拒绝转批；旧回执 `pick-start` 返回 `RECEIPT_SUPERSEDED` 与新回执号 | `src/bakery_ingredient_recall/transfer_allocation/allocation_service.py` `src/bakery_ingredient_recall/transfer_allocation/allocation_store.py` | `tests/test_transfer_allocation.py::TestAdjudicationScenario::test_headline_switch_cutover_occupancy_and_audit_trail`、`TestPickLifecycleLock::test_picking_started_before_contention_forces_keep`、`TestOrchestratorAndApiIntegration::test_cli_pick_start_superseded_receipt_exit_3`；叙事复现 `scripts/allocation_scenario_demo.py` + `sample_data/allocation_contention_scenario.json` |

## 模块依赖拓扑（严格 DAG）

- 第 0 层：`bakery_demand_norm`
- 第 1 层：`ingredient_bm25`、`recipe_vector_recall`、`basket_cooccur_net`、`coldchain_ban_gate`（仅依赖第 0 层公共导出）
- 第 2 层：`shelf_life_fusion`（依赖第 1 层公共导出）
- 第 3 层：`restock_ledger`（依赖 `coldchain_ban_gate` 与 `shelf_life_fusion` 公共导出）
- 第 4 层：`transfer_allocation`（M8，物理隔离子包，仅依赖标准库与自身 DTO；由编排层消费第 2 层融合排序与第 0 层规范化量纲作为输入，不反向穿透任何兄弟包）
- 编排与接口层：`storage.py`、`orchestrator.py`、`web_api.py`、`commands.py`（串联 M1-M8 并暴露 CLI/HTTP）
