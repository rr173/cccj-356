# 录音合稿 · 复核 · 发布服务

后端只处理**音源编号**与**采样区间坐标**，不接收、不存储任何音频文件。
全部结构用区间表达，长录音（数亿采样）与几十采样的计算/存储成本同阶。

## 1. 领域模型

录音稿是有序的音源片段序列。系统中每个被插入的片段是一个有稳定身份的
**实例节点（node）**，带全局唯一 `node_id`；删除不物理移除节点，只在节点上
叠加半开区间 `[start, end)` 的**墓碑（tombstone）**。

插入位置用稳定的**缝隙锚点（anchor）**表示，而不是会随编辑漂移的坐标：

| 锚点 | 含义 |
| --- | --- |
| `["head"]` | 稿件开头的缝 |
| `["tail"]` | 稿件末尾的缝 |
| `["at", node_id, offset]` | 实例 `node_id` 内源采样 `offset` 处的缝 |

* 同一缝内多次插入按服务端受理序号 `seq` 升序排列；
* 锚点引用的节点即使整体被删也仍存在，所以“缝两侧录音后来都被删了”，
  该缝的身份与缝内已插入内容的相对次序不变；
* 客户端提交的仍是“所见版本上的稿件坐标”，服务端在**该版本**上把坐标
  解析成锚点（`resolve_gap`）或实例目标（`resolve_range`）后再落库。

## 2. 关键规则的实现位置

| 需求 | 实现 |
| --- | --- |
| 旧版删除只删当时选中的实例，碰不到后插入内容 | 删除坐标在 `base_version` 上解析为 `node_id + 源区间`（`engine.resolve_range`），之后只对这些实例叠墓碑 |
| 同缝插入按服务端受理顺序，邻居删除后次序不变 | RGA 风格锚点树 + 全局 `seq`（`engine._child_groups` / `render`） |
| 相同请求重送不重复生效，换内容拒绝 | `edit_requests` 表存规范化 payload；命中同号比对内容，冲突返回 409（`store.submit_edit`） |
| 删除后重插同一音源区间，旧复核不能沿用 | 重插产生新 `node_id`，复核目标按实例身份匹配（`reviews.evaluate`） |
| 插入隔开 → 失效；隔开物删除恢复连续 → 重新有效 | 命中片段在当前渲染序列中必须下标连续（`reviews.evaluate`） |
| 区段内部缺样 → 失效 | 目标源区间必须能被当前存活片段无缝拼回，墓碑造成缺口即失败 |
| 区段之前的编辑不作废确认 | 只匹配实例身份与源坐标，稿件坐标窗口随渲染重算 |
| 发布需每个采样被至少一份有效确认覆盖 | 区间并集求缺口（`intervals.covers_full_range`） |
| 发布保存当时稿件与依据，之后改稿不影响旧发布 | 发布事务内按发布版本渲染快照并随证据落 `publications` 表 |
| 合稿与发布并发不能跨版本取证 | 单连接 + 写锁串行化；发布在 `BEGIN IMMEDIATE` 事务内完成“评估+落快照” |
| 数亿采样不展开 | 节点/墓碑/确认/快照全部是区间，渲染复杂度只与节点数、区间数有关 |

## 3. HTTP 接口

### 合稿

* `POST /api/edits/insert`
  ```json
  {"request_id": "r1", "base_version": 1, "at_position": 50,
   "source_id": "SRC-7", "start": 0, "end": 30}
  ```
* `POST /api/edits/delete`
  ```json
  {"request_id": "r2", "base_version": 1,
   "range_start": 20, "range_end": 80}
  ```
  响应含 `applied_version` 与 `duplicated`（重送为 `true`，不重复生效）。
  同号换内容返回 `409`；`base_version` 新于当前稿返回 `409`。

### 查询

* `GET /api/draft` —— 当前稿；`GET /api/draft?version=3` —— 历史版本。
  返回 `pieces`（含实例 id、音源编号、源区间、稿件坐标区间）与 `gaps`。
* `GET /api/coverage` —— 当前稿覆盖窗口、未覆盖缺口、有效复核 id 列表。

### 复核

* `POST /api/reviews`
  ```json
  {"review_version": 2, "range_start": 10, "range_end": 90}
  ```
  服务端在复核员实听的版本上解析出有序实例目标并存储。
* `GET /api/reviews`、`GET /api/reviews/{id}/status`
  —— 每条确认在**当前稿**上的有效性、覆盖窗口与失效原因。

### 发布

* `POST /api/publications` —— 全覆盖则发布并返回快照与证据；否则 `409`
  并给出 `missing` 缺口。
* `GET /api/publications`、`GET /api/publications/{id}` —— 历史发布不可变。

## 4. 收益结算

节目上线后按**发布编号**打款。财务录入到账与银行回执，服务不连接银行。
金额一律为整数分。

### 4.1 规则

| 需求 | 实现 |
| --- | --- |
| 权属按音源登记或整体更正一组互不重叠的半开区间 | `POST /api/ownership`，批次内同音源区间不得重叠（`settlement.validate_batch`） |
| 每个区间按整数基点分给多位权利人，合计 10000 | `validate_share_list`；同一区间内同一权利人不得重复 |
| 只按发布快照分账；一段音源出现两次计两次 | `settlement.split_payment` 逐快照片段累加，不看当前稿 |
| 每个采样等权，按所在源区间拆给权利人 | 区间交叠长度 × 基点，全程 `Fraction` 精确运算 |
| 未登记部分进入待认领款 | 内部分账编号 `__unclaimed__`，保留在 `payment_splits` 中 |
| 先汇总精确份额，再向下取整，余分按小数余量降序各补 1 分 | `split_payment` 的 floor + remainder 分配 |
| 同余量按权利人编号字典序，待认领款排最后 | 排序键：余量降序 → 待认领标记 → 编号 |
| 空发布不能登记到账 | 快照 0 采样或 0 片段时 `400` |
| 更正后重新分配已登记的受影响款项 | `_reallocate_payments` 重算全部到账，逐条写 `payment_split_history` |
| 旧发布记录始终可查 | 发布快照不可变；`/api/ownership/revisions/{id}` 与到账 `split_history` 保留历史 |
| 开单同时占用该权利人可付金额与全局可用现金 | `create_payout` 在同一写事务内校验两项余额 |
| 可付 = 当前应得 − 已实付 − 在途，最低为 0 | `_balances_locked` |
| 全局可用现金 = 累计到账 − 全部已实付 − 在途 | 同上 |
| 待认领款不能开单 | `create_payout` 拒绝 `__unclaimed__`（`400`） |
| 成功回执：在途转实付；失败回执：解除占用 | `receive_receipt` 更新打款单终态 |
| 更正不能取消在途单或改写实付，之后到达的成功回执仍入账 | 更正只改 `payment_splits`，不动 `payouts`/`payout_receipts` |
| 已实付超过当前应得显示超付，后续应得先抵扣 | `overpaid_cents`，`payable` 以扣除实付/在途后的余额计 |
| 到账、开单、回执可原样重送且只生效一次 | `settlement_idempotency` 表；同号换内容 `409` |
| 并发更正/开单/回执得到合法先后结果 | 单连接 + 共享 `RLock` + `BEGIN IMMEDIATE` 串行化 |
| 重启后仍按已落定结果处理 | 全部状态在 SQLite；启动时按最新权属重算分账 |

### 4.2 接口

* 权属
  * `POST /api/ownership` —— 登记/更正一批区间（原子生效）
    ```json
    {"request_id": "own-1",
     "spans": [{"source_id": "A", "start": 0, "end": 100,
                "shares": [{"holder_id": "H1", "basis_points": 6000},
                           {"holder_id": "H2", "basis_points": 4000}]}]}
    ```
    同 `request_id` 同内容重送返回 `duplicated: true`；换内容 `409`。
  * `GET /api/ownership` —— 当前权属
  * `GET /api/ownership/revisions`、`GET /api/ownership/revisions/{id}`
    —— 权属修订历史（不可变）
* 到账
  * `POST /api/payments`
    ```json
    {"transaction_no": "TX-1", "publication_id": 1, "amount_cents": 10000}
    ```
    返回当次分账 `split.allocations` 与 `split.unclaimed_cents`。
  * `GET /api/payments`、`GET /api/payments/{transaction_no}`
    —— 每笔到账当前分账与 `split_history`
  * `GET /api/payments/{transaction_no}/ownership`
    —— 该到账当前分账所依据的权属快照
* 打款单与回执
  * `POST /api/payouts`
    ```json
    {"payout_no": "PO-1", "holder_id": "H1", "amount_cents": 3000}
    ```
    余额不足 `409` 并返回 `payable_cents` / `available_cash_cents`。
  * `GET /api/payouts`（可按 `holder_id`、`status` 过滤）、`GET /api/payouts/{no}`
  * `POST /api/receipts`
    ```json
    {"payout_no": "PO-1", "receipt_no": "BR-1", "result": "success"}
    ```
    `result` 接受 `success`/`succeeded` 与 `failed`/`failure`。
* 汇总
  * `GET /api/balances` —— 各权利人应得/在途/实付/可付/超付、待认领款、全局现金
  * `GET /api/settlement` —— 以上余额 + 全部到账分账 + 打款单与原回执 + 当前权属

### 4.3 代码结构（新增部分）

```
app/
  settlement.py        # 纯领域运算：权属批次校验/替换、精确分账与余分分配
  settlement_store.py  # SQLite 持久化：权属修订、到账、分账历史、打款单、回执、幂等
tests/test_settlement.py
```

## 5. 运行与测试

```bash
pip install -r requirements.txt

# 启动服务（数据库路径可用环境变量 RECORDING_DB 指定）
uvicorn app.main:app --reload

# 测试
pytest -q
```

测试共 49 个。原有 22 个覆盖合稿/复核/发布：插入/删除语义、同缝受理顺序、
邻居删除后缝存活、幂等重送与换内容拒绝、旧版请求不误删新内容、复核失效与
自动恢复、重插同音源失效、发布门控、快照不可变、并发合稿/发布、
3 亿采样不展开以及重启持久化。

`tests/test_settlement.py` 的 27 个覆盖收益结算：精确分账与余分（含同余量按
编号、待认领款排最后）、同一音源重复出现计两次、区间拆分、待认领款、
空发布拒绝、权属更正重算与历史可查、开单占用双重余额、成功/失败回执、
超付抵扣、幂等重送与换内容冲突、并发开单不超支、并发更正/开单的合法先后、
重启后状态与幂等、3 亿采样区间分账。

## 6. 代码结构

```
app/
  intervals.py   # 半开区间的合并、相减、覆盖缺口计算
  engine.py      # 锚点树渲染、坐标→锚点/实例目标解析、插入与墓碑
  reviews.py     # 复核目标解析与当前稿有效性判定
  store.py       # SQLite 持久化、幂等受理、串行化发布事务
  settlement.py  # 收益结算领域运算：权属批次、精确分账与余分
  settlement_store.py  # 收益结算持久化：权属修订、到账、打款单、回执、幂等
  main.py        # FastAPI 路由与视图组装
tests/           # pytest 接口级测试
```
