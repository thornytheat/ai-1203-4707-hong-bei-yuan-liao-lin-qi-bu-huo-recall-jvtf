# 数据契约、持久化规范与不变量说明

## 1. 核心数据契约

### 1.1 原料批次主数据（`ingredient_master.json`）

| 字段名 | 类型 | 说明 |
|---|---|---|
| `sku_id` | `string` | 烘焙原料标准编码，如 `ING-BUTTER-84A` |
| `batch_id` | `string` | 中央工厂冷链批次号，全局唯一主键，如 `LOT-20261203-B01` |
| `name` | `string` | 原料标准名称 |
| `aliases` | `list[string]` | 门店常用俗称与品牌别称 |
| `category` | `string` | 原料大类（乳脂黄油、液态乳品、面粉谷物等） |
| `craft_tags` | `list[string]` | 烘焙工艺标签（可颂开酥、裱花打发、巴斯克乳酪等） |
| `storage_zone` | `string` | 温区代码：`CHILLED_2_6C` / `FROZEN_M18C` / `COOL_DRY_15_20C` |
| `base_unit` | `string` | 基准计量单位：`g` 或 `mL` |
| `available_qty` | `string(Decimal)` | 当前可调拨库存，固定三位小数 |
| `remaining_shelf_hours` | `int` | 批次剩余保质小时数 |
| `max_excursion_minutes` | `int` | 历史冷链累计超温分钟数 |
| `exposure_position` | `int` | 历史列表平均曝光位次（`>= 1`，用于 IPS 去偏） |
| `recipe_vector` | `list[float]` | 8 维配方营养与工艺属性特征向量 |

### 1.2 门店缺口单行项（`store_shortage_orders.json`）

| 字段名 | 类型 | 约束 |
|---|---|---|
| `line_no` | `int` | 行号，正整数 |
| `query_text` | `string` | 门店原始原料诉求文本，归一化后不可为空 |
| `quantity` | `string` | 正数十进制字符串，禁止负数、零与非有限值 |
| `unit` | `string` | 质量（`mg`/`g`/`kg`/`斤`）、体积（`mL`/`L`）或计数（`pcs`/`片`/`块`/`盒`） |
| `anchor_sku` | `string` | 可选锚点原料编码，用于引导共购召回与分组汇总 |
| `target_vector` | `list[float]` | 可选配方工艺目标特征向量 |

### 1.3 冷链禁配黑名单（`coldchain_blacklist.json`）

| 字段名 | 类型 | 约束 |
|---|---|---|
| `revision` | `int` | 单调递增乐观锁版本号，更新必须提供匹配的 `expected_revision` |
| `updated_by` | `string` | 修订提交人标识 |
| `updated_at` | `string` | UTC ISO-8601 时间戳 |
| `entries` | `list[BanEntry]` | 含 `batch_id`、`sku_id`、`reason_code`、`detail`、`severity`、`effective_until` |

## 2. SQLite WAL 持久化表结构

数据库启用 `PRAGMA journal_mode=WAL`、`PRAGMA synchronous=NORMAL`、`PRAGMA foreign_keys=ON`，召回台账部分包含 6 张表：

1. `ingredient_batches`：持久化原料批次主数据、温区、剩余效期与累计超温时长。
2. `blacklist_state`：单行表（`singleton_id = 1`），保存当前生效黑名单 `revision` 与条目 JSON，在 `BEGIN IMMEDIATE` 事务中执行 `WHERE singleton_id = 1 AND revision = ?` 条件更新。
3. `cooccur_dataset`：持久化共购篮子与推导边集合。
4. `restock_dispatches`：补货调度台账主表，记录 `dispatch_id`、`order_id`、`demand_digest`、`blacklist_revision`、`blacklist_digest`、`batch_expiry_digest`、`fusion_policy_hash` 与完整回执 JSON。
5. `restock_blocked_log`：外键关联 `restock_dispatches`，留存每次调度拦截的禁配批次与原因码。
6. `blacklist_audit_snapshots`：按 `revision` 主键保留历次黑名单版本快照用于审计追溯。

### 2.1 M8 调拨清单与占用裁定表（`transfer_allocation`，与上表同库）

7. `transfer_receipts`：调拨拣货回执主表，`receipt_id` 主键，含 `order_id`、`demand_digest`、`receipt_version`（换批加 1）、`status`（`ISSUED/PICKING/PICKED/SUPERSEDED/CANCELLED`）、`supersedes_receipt_id`、`superseded_by_receipt_id`、`adjudication_json` 与完整信封 `payload_json`（回执 + 原始请求快照）；`idempotency_key` 上有部分唯一索引。
8. `transfer_allocations`：回执下的批次分配行（库房拣货行），记录 `allocation_id`、`receipt_id`、`line_no`、`pick_seq`（FEFO 拣货序）、`batch_id`、`unit`、`qty_decimal`（三位小数字符串，Decimal 求和）、排序位次/得分/效期与行状态（`RESERVED/PICK_LOCKED/PICKED/SUPERSEDED/RELEASED`），外键级联删除。
9. `transfer_order_pointer`：`(order_id, demand_digest)` 主键，指向该缺口单当前生效回执；换批切刀在同一事务内更新。
10. `transfer_order_guard`：`(order_id, demand_digest)` 首写守卫表，主键冲突即说明同一缺口单已有首版回执，并发/超时重试据此回放，绝不二次占货。
11. `transfer_events`：回执生命周期与裁定审计事件（`TRANSFER_ISSUED`、`PICK_STARTED`、`PICK_CONFIRMED`、`RECEIPT_SUPERSEDED`、`ADJUDICATION_SWITCH`、`RECEIPT_CANCELLED`）。

## 3. 核心业务不变量与对账规则

1. **计量守恒与量纲隔离**：同组原料聚合后总和必与逐行 `Decimal` 换算后总和在 `0.001` 精度内完全一致；质量与体积混加必须触发 `UNIT_DIMENSION_MISMATCH`。
2. **禁配强联动不变量**：任何命中显式黑名单、温区超温上限或剩余效期低于安全红线的批次，在融合输出 `top_candidates` 中出现次数恒为 `0`，且必须在 `blocked_decisions` 中记录原因码与当前 `blacklist_revision`。
3. **版本乐观锁单调性**：黑名单版本号仅在 `expected_revision == current_revision` 时严格加 1；任何旧版本提交返回 `CONFLICT_STALE_REVISION`（HTTP 409 / CLI 退出码 3）且不改变库内状态。
4. **融合尺度不变性**：将任一召回通道原始得分同乘任意正常数 `C > 0`，校准后的候选排序顺序与得分严格保持不变。
5. **批推理一致性**：对同一查询向量执行单条推理与混长动态 Padding 拼批推理，余弦相似度、对数配分函数与 Softmax 概率差值均 `< 1e-6`。
6. **快照原子性与完整性**：导出快照先写入同目录临时文件并执行 `fsync`，再通过 `os.replace` 原子切换，读取校验时重算 `body` 的 SHA-256 与 `snapshot_sha256` 比对一致。
7. **批次占用不超实存（并发强一致）**：任一时刻，批次 `batch_id` 上状态属于 `RESERVED/PICK_LOCKED/PICKED` 的分配行 `qty_decimal` 用 `Decimal` 精确求和记为 `occupied`；签发/换批事务在 `BEGIN IMMEDIATE` 内重算占用并校验 `occupied + 本事务新增 <= available_qty`，超限抛 `INSUFFICIENT_STOCK` 并整体回滚。多线程/多进程并发抢同一批时由 SQLite 写锁串行化，成功占用合计恒不超过实存（测试含 2 线程 800+800 抢 1000 与 8 线程 300 抢 1000 两组）。
8. **缺口单重试幂等**：幂等作用域为 `(order_id, demand_digest)`（需求摘要由归一化行的数量/单位/候选批次规范化哈希得到）。同一缺口单超时重试直接回放 `transfer_order_pointer` 指向的当前回执（含换批后的新版本），不新增分配行、不增加占用；并发相同重试由 `transfer_order_guard` 主键兜底，仅一个事务首写成功，其余回放同一回执。
9. **拣货冻结**：回执 `ISSUED -> PICKING`（库房开始拣货）后，其分配行全部转为 `PICK_LOCKED`，批次与数量不可再转给其他缺口单；`PICKING/PICKED` 回执上的换批/取消/转批请求一律抛 `PICK_ALREADY_STARTED`（HTTP 409 / CLI 退出码 3）。重复 `pick-start`/`pick-confirm` 幂等且不重复写事件。
10. **保留/换批裁定与失效回执拦截**：争抢同一争议批时，服务按“持有方状态 + 替代可行性 + 竞争单是否依赖该批”裁定：持有方已拣货则 `KEEP_ORIGINAL`（原因 `HOLDER_PICK_LOCKED`）；持有方 `ISSUED` 且存在等量可行替代批、而竞争单脱离该批无法满足时裁定 `SWITCH_BATCH`，在单事务内完成旧回执 `SUPERSEDED`（旧行置 `SUPERSEDED` 释放占用）、新回执版本签发（替代批新占用）、指针切换与双侧审计事件。旧回执一旦作废，库房对其调用 `pick-start` 必返回 `RECEIPT_SUPERSEDED`（HTTP 409）并在 `details.current_receipt_id` 给出新回执号，杜绝照失效回执拣错货。

## 4. 错误码约定

| 错误码 | 触发场景 | HTTP 状态码 |
|---|---|---|
| `UNKNOWN_UNIT` | 缺口单出现未登记计量单位 | 400 |
| `INVALID_QUANTITY` / `NEGATIVE_OR_ZERO_QUANTITY` | 非法数值或非正数量 | 400 |
| `UNIT_DIMENSION_MISMATCH` | 同一物料混用质量与体积单位 | 400 |
| `EMPTY_QUERY_TEXT` | 归一化后查询词为空 | 400 |
| `COOCCUR_GRAPH_CYCLE` | 原料推导图存在环路依赖 | 400 |
| `STALE_CACHE_REJECTED` | 尝试加载与当前摘要不匹配的过期缓存 | 400 |
| `CONFLICT_STALE_REVISION` | 黑名单更新携带陈旧版本号 | 409 |
| `INSUFFICIENT_STOCK` | 批次 active 占用 + 本单数量超过实存 | 409 |
| `BATCH_CONTENTION` | 两单争抢同一批次且裁定无法安全换批（含持有方无替代/已拣货） | 409 |
| `RECEIPT_SUPERSEDED` | 对已被换批作废的旧回执发起拣货等操作，响应带 `current_receipt_id` | 409 |
| `PICK_ALREADY_STARTED` | 回执已开始拣货，仍尝试换批/取消/转批 | 409 |
| `TRANSFER_RECEIPT_NOT_FOUND` | 调拨回执不存在 | 404 |
| `UNKNOWN_BATCH` | 排序候选批次不在当前实存目录 | 400 |
| `ALLOCATION_UNIT_MISMATCH` | 候选/库存单位量纲契约不一致 | 400 |
| `INVALID_ALLOCATION_QUANTITY` | 调拨数量缺失、非有限值、零或负 | 400 |
| `ADJUDICATION_BLOCKED` | 裁定多轮仍未收敛或请求快照缺失 | 409 |
| `ROUTE_NOT_FOUND` | 请求未定义路径 | 404 |
