# 无障碍整批联程与轮椅位（Batch Accessible Allocation）

两处售票柜台为一批无障碍旅客排联程。实现位于 `service/domain/batch.py`，
动作注册在 `service/domain/workflow.py`；仅依赖标准库与既有班表、动态电报、
换乘规则和成本模型。

## 业务规则与实现对应

1. **先尽量多人有船坐，再选总成本最低**：`plan-batch` 为每位旅客用
   `journeys.Recall` 召回当前有效（叠加最新船况、无障碍缓冲、风险上限放开为
   1）的直达与单次换乘，行程成本沿用
   `cost = 时长 + 75 * missed_risk` 与 `(cost, arrival, key)` 排序。
   随后 `batch.optimize_batch` 做精确的字典序分支限界：第一目标最大化已排
   旅客数（受每航段轮椅位容量约束），第二目标最小化总成本；随机小实例与
   暴力枚举一致（见 `tests/test_batch_allocation.py`）。
2. **同一航段轮椅位共用、出票即留位**：容量来源按优先级合并——请求内
   `capacities/segments` 等、`set-wheelchair-capacity` 写入的
   `wc_capacity`、`upload-schedule` 船次行上的 `wheelchair_capacity` 字段、
   码头默认容量；未配置容量视为不限。`issue-tickets` 在
   `BEGIN IMMEDIATE` 写事务内重算当时占用并做容量闸门，然后写
   `ticket`/`ticket_leg`，每条票腿按航段占用 `wheelchair_units`。
3. **晚到登船记录照认**：`record-boarding`（批量，逐行回执）按
   `record_id` 幂等；匹配到有效票腿后把该腿置为 `boarded`、票置为
   `boarded`；记录时间晚于开船或显式 `late` 时打 `late=true`，但绝不因晚到
   拒收。登船不重复占用——席位在出票时已留。
4. **原票仍可查**：换票不删除旧票。同意换票时旧票置 `changed`、未登船票腿
   置 `released`（已登船腿保留 `boarded` 消耗），新票以
   `replaces_ticket_id` 链接旧票。`ticket-history`/`get-ticket` 可按旅客、
   票号（`T1`/整数）、批次、状态查全部历史票，含原始 `itinerary`。
5. **受影响旅客从已到码头接着排**：`replan-affected` 扫描有效票，用最新
   班表+电报+码头规则重算每条衔接；撤班（`cancelled`）或衔接估计失败
   （`insufficient_layover`/`excessive_layover` 等）即判受影响。当前码头取
   最后一条 `boarded` 票腿的到达港；没有登船记录则取原出发港；已到终点的
   跳过。重排同样走容量约束的整批优化，生成 `change_proposal`（`P1`…），
   **不**改票、不释放旧位。
6. **旅客点头后才换票**：`consent-change` 以 `approved:true`（或
   `consent:true`/`decision=approve`）执行换票：同意时在同一事务内重新校验
   新方案船况、释放旧票未登船腿、按释放后当时空位做容量闸门、建新房票；
   `approved:false` 仅把提案置 `rejected`，原票与留位不动。重复同意返回
   `already_applied`，不产生第二张票。
7. **没撞上的留位照留**：重排只处理受影响票；同意换票只释放该旧票的未登船
   腿，其他票（含同批次其他旅客）的票与票腿原样保留。
8. **两处柜台并发出票、重试不重复占位**：所有动作经 `Application.dispatch`
   的 `BEGIN IMMEDIATE` 事务串行化；`ticket` 上有
   `(passenger_id) WHERE status IN ('issued','boarded')` 部分唯一索引与
   `ticket_ref` 唯一约束，领域层对每个旅客先查有效票并复用；`record_key`、
   `proposal_ref`、`batch_ref` 均唯一。带 `Idempotency-Key` 的重试由
   `service_receipt` 回放首次响应（本批写动作已列入 `workflow.REPLAY_ACTIONS`）。

## 动作一览（canonical + 别名）

| 用途 | 规范动作 | 常见别名 |
| --- | --- | --- |
| 整批排法（只算不占） | `plan-batch` | `batch-plan`、`arrange-batch`、`batch-journeys`、`find-batch-journeys`、`plan-accessible`、`allocate`、`plan`、`arrange`；`find-journeys` 收到 `passengers` 批量体也转入本接口 |
| 出票留位 | `issue-tickets` | `issue`、`book-batch`、`book-tickets`、`reserve-tickets`、`commit-batch`、`plan-and-issue` |
| 登船记录 | `record-boarding` | `ingest-boardings`、`boarding`、`board`、`boarding-records` |
| 原票/历史查询 | `ticket-history` | `list-tickets`、`tickets`、`get-ticket`、`ticket`、`passenger-tickets` |
| 受影响重排提案 | `replan-affected` | `propose-changes`、`replan`、`reroute`、`change-proposals`、`replan-from-dock` |
| 同意/拒绝换票 | `consent-change` | `approve-change`、`apply-change`、`change-ticket`、`consent`、`approve`、`rebook`、`passenger-consent` |
| 轮椅容量配置 | `set-wheelchair-capacity` | `set-capacity`、`set-wheelchair-slots`、`set-segment-capacity` |
| 容量/占用报告 | `capacity-report` | `wheelchair-capacity`、`segment-capacity` |
| 批次/提案查询 | `batch-report`、`list-change-proposals` | `list-batches`、`batch-status`、`list-proposals` |

领域模块别名：`service.domain.wheelchair`、`.tickets`、`.booking`、
`.allocation`、`.reservations`、`.boarding`、`.batch_planning` 均从
`service.domain.batch` 再导出公共 API。

## 最小完整演示

`fixtures/batch-demo.json` 覆盖：建班表（W01/P21/P22/W19）→ 码头无障碍规则
→ 发布 → 配置轮椅位（W01=2、P21=1、P22=2、W19=1）→ 4 名旅客整批排法
（3 人可排）→ 两次出票（第二次全部复用）→ P1 晚到登船 W01 → P21 撤班 →
从 Pier 重排到 P22 提案 → 旅客同意换票 → 原票仍可查、P2 留位不动。

```sh
python3 -m service --db state/batch.sqlite3 demo --scenario fixtures/batch-demo.json
python3 -m unittest tests.test_batch_allocation
pytest -q
```

手工示例：

```sh
python3 -m service --db state/batch.sqlite3 plan-batch --json '{
  "now": 420,
  "capacities": {"W01": 2, "P21": 1, "P22": 2, "W19": 1},
  "passengers": [
    {"passenger_id": "P1", "origin": "West", "destination": "Reef"},
    {"passenger_id": "P2", "origin": "West", "destination": "Reef"}
  ]}'
```
