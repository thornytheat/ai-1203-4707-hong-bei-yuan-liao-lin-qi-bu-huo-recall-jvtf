> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 烘焙原料临期补货召回引擎（`bakery_ingredient_recall`）

面向烘焙中央工厂补货调度员的纯后端多路召回与冷链禁售联动引擎。输入门店临期烘焙原料缺口单与冷链效期禁配黑名单，输出融合词项 BM25、配方向量、共购网络三路召回且严格剔除禁配批次的补货调拨清单，并在 SQLite WAL 中留存版本绑定台账与原子 JSON 快照。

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

## HTTP 接口一览

- `GET /healthz`：健康检查与 WAL/黑名单版本号探活。
- `GET /routes`：返回已注册的路由清单。
- `GET /api/v1/state`：查询当前库存批次统计、黑名单修订号与台账摘要。
- `GET /api/v1/dispatches?limit=10`：查询最近补货调度回执。
- `POST /api/v1/recall`：提交门店缺口单并执行多路召回与禁配拦截。
- `POST /api/v1/blacklist/update`：携带 `expected_revision` 乐观锁更新冷链禁配清单（版本冲突返回 HTTP 409）。
- `POST /api/v1/dirty-check`：触发内置边界与异常防护自检。

## 单元测试与容器部署

```bash
# 本地运行全量单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 容器构建与启动
docker compose up --build -d
```
