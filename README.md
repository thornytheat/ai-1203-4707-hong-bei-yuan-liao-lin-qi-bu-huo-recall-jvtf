> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 烘焙原料临期补货召回引擎（`bakery_ingredient_recall`）

面向烘焙中央工厂补货调度员的纯后端多路召回与冷链禁售联动引擎。输入门店临期烘焙原料缺口单与冷链效期禁配黑名单，输出融合词项 BM25、配方向量、共购网络三路召回且严格剔除禁配批次的补货调拨清单，并在 SQLite WAL 中留存版本绑定台账与原子 JSON 快照。M8 调拨占用裁定层进一步把排序结果落成库房可照单拣货的调拨拣货单：并发抢批时总占用不超过实存、同一缺口单超时重试不重复占货、库房开始拣货后批次数量冻结，并对“先拿回执未拣货、可换批”的订单与“只能用唯一临期批”的订单自动裁定原回执保留或换批，原子作废旧回执，杜绝照失效回执拣错货。

## 运行环境与依赖

- Python 3.11+ 纯标准库实现，无任何第三方 Python 包依赖。
- 本地状态持久化采用 SQLite WAL 模式，HTTP 接口基于标准库 `ThreadingHTTPServer`，容器默认监听 `8000` 并通过 `compose.yaml` 映射至宿主机 `18326`。

## 模块划分（7 个独立子包）

1. `bakery_demand_norm`：门店缺口单解析、质量/体积单位混用（`g`/`kg`、`mL`/`L`）归一与 `Decimal` 精确累加。
2. `ingredient_bm25`：原料名称、别称、品类与工艺标签加权 BM25 倒排检索，支持空命中安全返回及失衡/空正样本评测指标。
3. `recipe_vector_recall`：配方营养与工艺特征向量召回，采用数值稳定在线 `LogSumExp`/`Softmax` 与动态 Padding 掩码保持单条与拼批推理一致。
4. `basket_cooccur_net`：烘焙主辅料连带共购图谱召回，内建推导 DAG 环检测及基于代码/配置/上游摘要的缓存自动失效机制。
5. `coldchain_ban_gate`：冷链温控超限、临期安全红线与人工黑名单强联动过滤，使用版本号乐观锁拒绝陈旧覆盖。
6. `shelf_life_fusion`：三路异构得分的 RRF + 经验分位数无尺度融合、IPS 位置去偏及安全窗口内 FEFO 临期优先排序。
7. `restock_ledger`：绑定黑名单修订版本、批次效期摘要与融合策略哈希的 SQLite WAL 补货台账及带 SHA-256 封条的原子 JSON 快照。
8. `transfer_allocation`：多路召回排序结果 -> 库房调拨拣货清单；批次级占用在 `BEGIN IMMEDIATE` 事务内强一致校验（占用合计 ≤ 实存），`(order_id, demand_digest)` 幂等重试与并发首写守卫；回执状态机 `ISSUED → PICKING → PICKED / SUPERSEDED / CANCELLED`，拣货开始即冻结批次数量；争抢时裁定 `KEEP_ORIGINAL` 或 `SWITCH_BATCH`，换批原子切刀作废旧回执并拦截旧单拣货。

## 快速使用（CLI）

```bash
# 1. 初始化 SQLite WAL 状态库
PYTHONPATH=src python3 -m bakery_ingredient_recall --db /tmp/bakery.db seed

# 2. 按样例缺口单执行三路召回、冷链禁配过滤与台账写入
PYTHONPATH=src python3 -m bakery_ingredient_recall --db /tmp/bakery.db recall --order-index 0 --top-k 5

# 3. 执行单条临时查询
PYTHONPATH=src python3 -m bakery_ingredient_recall --db /tmp/bakery.db recall \
  --query "发酵片油 开酥黄油 84%" --quantity 12.5 --unit kg --anchor-sku ING-BUTTER-84A

# 4. 运行脏数据与陷阱自检（单位量纲冲突、1000行Decimal、±500 Softmax、环检测、乐观锁冲突、零命中）
PYTHONPATH=src python3 -m bakery_ingredient_recall --db /tmp/bakery.db dirty-check

# 5. 使用乐观锁更新冷链禁配黑名单（传入错误版本将返回 CONFLICT_STALE_REVISION）
PYTHONPATH=src python3 -m bakery_ingredient_recall --db /tmp/bakery.db ban-update \
  --expected-revision 3 --batch-id LOT-20261203-B01 --sku-id ING-BUTTER-84A \
  --reason MICROBIAL_HOLD --detail "留样待检"

# 6. 导出原子 JSON 快照并校验 SHA-256 封条
PYTHONPATH=src python3 -m bakery_ingredient_recall --db /tmp/bakery.db ledger-export \
  --snapshot-out /tmp/restock_snapshot.json

# 7. 启动 HTTP 服务
PYTHONPATH=src python3 -m bakery_ingredient_recall --db /tmp/bakery.db serve --host 0.0.0.0 --port 8000
```

## 调拨清单、并发占用与回执裁定（M8）

`allocate` 在召回之后把融合排序结果按秩贪心分配到批次（可跨批拆量、Decimal 精确），生成带 FEFO 拣货序与拣货指令的调拨拣货单并原子占用批次：

```bash
# 8. 对样例缺口单执行召回 + 签发调拨清单（默认开启争抢自动裁定）
PYTHONPATH=src python3 -m bakery_ingredient_recall --db /tmp/bakery.db allocate --order-index 0 --top-k 5

# 同一缺口单超时重试：返回同一回执（replayed=true），不重复占货
PYTHONPATH=src python3 -m bakery_ingredient_recall --db /tmp/bakery.db allocate --order-index 0

# 9. 库房凭回执开始拣货（批次与数量随即冻结），随后确认拣完
PYTHONPATH=src python3 -m bakery_ingredient_recall --db /tmp/bakery.db pick-start   --receipt-id TRF-XXXX --operator PDA-07
PYTHONPATH=src python3 -m bakery_ingredient_recall --db /tmp/bakery.db pick-confirm --receipt-id TRF-XXXX

# 10. 人工裁定某张未拣货回执保留还是换批（--dry-run 只出裁定建议）
PYTHONPATH=src python3 -m bakery_ingredient_recall --db /tmp/bakery.db adjudicate --receipt-id TRF-XXXX --batch-id LOT-...
PYTHONPATH=src python3 -m bakery_ingredient_recall --db /tmp/bakery.db transfer-list --limit 20
PYTHONPATH=src python3 -m bakery_ingredient_recall --db /tmp/bakery.db occupancy
```

争抢叙事的可复现演示（A 单持临期批回执未拣货且可换新到批、B 单只能用该临期批，服务裁定 A 换批、旧回执作废、库房旧单拣货被 `RECEIPT_SUPERSEDED` 拦截）：

```bash
python3 -I scripts/allocation_scenario_demo.py
```

对应夹具 `sample_data/allocation_contention_scenario.json` 与测试 `tests/test_transfer_allocation.py`（含双线程/八线程并发抢批、相同重试并发去重、拣货冻结、换批切刀与 HTTP 409/CLI 退出码 3）。

## HTTP 接口一览

- `GET /healthz`：健康检查与 WAL/黑名单版本号探活。
- `GET /routes`：返回已注册的路由清单。
- `GET /api/v1/state`：查询当前库存批次统计、黑名单修订号与台账摘要。
- `GET /api/v1/dispatches?limit=10`：查询最近补货调度回执。
- `POST /api/v1/recall`：提交门店缺口单并执行多路召回与禁配拦截。
- `POST /api/v1/blacklist/update`：携带 `expected_revision` 乐观锁更新冷链禁配清单（版本冲突返回 HTTP 409）。
- `POST /api/v1/dirty-check`：触发内置边界与异常防护自检。
- `POST /api/v1/allocations`：提交缺口单，召回后签发调拨拣货单并占用批次；支持 `idempotency_key` 与 `auto_adjudicate=false`（争抢直接报错不换批）。
- `GET /api/v1/allocations?limit=20&order_id=`：列出调拨回执；`?receipt_id=TRF-...` 查单张回执与审计事件。
- `POST /api/v1/allocations/pick-start` / `pick-confirm`：库房开始拣货（冻结）/确认拣完；对已作废旧回执开工返回 409 `RECEIPT_SUPERSEDED` 并带 `current_receipt_id`。
- `POST /api/v1/allocations/adjudicate`：裁定未拣货回执 `KEEP_ORIGINAL`/`SWITCH_BATCH`，支持 `dry_run`。
- `GET /api/v1/occupancy?batch_id=`：批次实存 vs 活跃占用对账。

## 单元测试与容器部署

```bash
# 本地运行全量单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 容器构建与启动
docker compose up --build -d
```
