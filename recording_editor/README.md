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

## 5. 跨版本续播

节目上线后可能重剪或重录。运营用已有正式发布创建节目、指定首版（节目
版号从 v1 起）；以后每次切到另一个正式发布都会生成新的节目版号。播放
坐标就是该发布快照的稿件坐标 `[0, total_samples)`。

### 5.1 规则

| 需求 | 实现 |
| --- | --- |
| 用已有正式发布创建节目、指定首版 | `POST /api/programs` 绑 `publication_id`，生成版号 v1（`playback_store.create_program`） |
| 每次切版生成新的节目版号 | `POST /api/programs/{id}/revisions` 写入 `program_revisions`，版号自增 |
| 切版须带所见版号，过期时拒绝 | `switch_revision` 比对 `seen_revision` 与当前版，不等即 `409` |
| 每组对应由两版各一等长半开区间组成，组内从头到尾对应 | `Correspondence` 逐位平移；`validate_correspondence` 强制两段等长 |
| 同一版内各组不能重叠 | 分别校验旧版/新版各组区间不重叠 |
| 允许调换组的顺序 | 组的排列不影响语义，落库时规范化为按起点排序 |
| 改动内容按发布校验 | 旧/新版总长取自节目版号与目标发布快照，区间越界即拒绝 |
| 只有标明对应的内容能继承，没对应的新版内容视为未听 | `map_ranges` / `map_through_revisions` 逐层裁掉无对应部分 |
| 听众开听时拿到绑定当前版的会话 | `POST .../sessions` 记录 `base_revision`（`open_listening_session`） |
| 离线后用原会话与上报编号补报 | `POST .../sessions/{sid}/reports` 存储上报区间 |
| 上报按会话所见版本解释，沿历次切版映射 | `_chain` 取逐次对应关系；`map_through_revisions` 逐级映射 |
| 只有沿历次切版都有对应的内容才算入当前版 | 任一层无对应即在映射中掉失 |
| 不同会话的已听范围取并集 | `effective_listened` 把每个会话映射后取并集 |
| 同会话同编号原样重送只生效一次，换内容拒绝 | `listening_reports` 唯一键 + payload 比对；换内容 `409` |
| 查询返回当前版、已听区间、最早未听位置、完成标志 | `GET /api/programs/{id}/listeners/{listener_id}` |
| 标记待重听须带所见版号，过期拒绝 | `mark_relisten` 比对 `seen_revision`，不等即 `409` |
| 待重听立即清除已听；此前已开的会话补报也消不掉 | 每次开会话/标记分配单调 `seq`；`effective_listened` 只认 `seq >= 标记 seq` 的会话 |
| 标记之后开启的会话可重新听完 | 同上；多个标记重叠时取最大标记序号 |
| 切版后待重听影响与仍可补报范围按同一对应传到新版 | 标记与会话区间都经 `map_through_revisions` 映射 |
| 同一次操作只影响指定听众 | 标记与会话都按 `listener_id` 归属，查询按听众过滤 |
| 切版/开会话/上报/标记并发须有一致先后结果 | 共用 `RLock` + `BEGIN IMMEDIATE`；`seq` 在写事务内单调分配 |
| 重启后仍接受合法旧会话上报 | 全部状态在 SQLite；`playback_clock` 持久化序号 |
| 数亿采样不逐采样处理 | 映射与判定都只在区间端点运算（扫描线维护每段最大序号） |

### 5.2 接口

* `POST /api/programs`
  ```json
  {"request_id": "prog-1", "publication_id": 1, "name": "节目 A"}
  ```
* `GET /api/programs`、`GET /api/programs/{program_id}` —— 版号与切版链
* `POST /api/programs/{program_id}/revisions` —— 切版
  ```json
  {"request_id": "sw-1", "seen_revision": 1, "target_publication_id": 2,
   "groups": [{"source_start": 0, "source_end": 50,
               "target_start": 0, "target_end": 50},
              {"source_start": 50, "source_end": 100,
               "target_start": 70, "target_end": 120}]}
  ```
  每组两段区间等长、组内逐位对应；同一版内各组不重叠；组顺序可调换。
* `POST /api/programs/{program_id}/sessions`
  ```json
  {"listener_id": "L1"}
  ```
  返回绑定当前节目版号的 `session_id`。
* `GET /api/programs/{program_id}/sessions/{session_id}`
* `POST /api/programs/{program_id}/sessions/{session_id}/reports`
  ```json
  {"report_no": "r1", "ranges": [[0, 40], [60, 100]]}
  ```
  按会话所见版本解释；同号同内容重送 `duplicated: true`，换内容 `409`。
* `POST /api/programs/{program_id}/relisten`
  ```json
  {"request_id": "mark-1", "listener_id": "L1",
   "seen_revision": 2, "ranges": [[10, 30]]}
  ```
* `GET /api/programs/{program_id}/listeners/{listener_id}` —— 当前版、已听区间、
  `earliest_unlistened`、`completed`、`pending_relisten`、会话与标记明细。

### 5.3 代码结构（新增部分）

```
app/
  playback.py        # 纯领域运算：对应关系校验、逐级映射、已听/待重听扫描线判定
  playback_store.py  # SQLite 持久化：节目/版号/切版链、会话、上报、标记、幂等
tests/test_playback.py、tests/test_playback_domain.py
```

## 6. 渠道目录同步

节目在自家服务切版后，合作平台可能仍显示旧录音；接收超时又让运营无法判断
下架是否真的生效。本模块把“应展示目录”与“合作方实际确认目录”分开管理，
协议只交换目录元数据（节目编号、节目版号、正式发布编号）。

### 6.1 领域规则

| 需求 | 实现 |
| --- | --- |
| 每个渠道使用预先配置的合作方地址 | `POST /api/channels` 登记 `channel_id` 与 `base_url` |
| 许可指定正式发布与 UTC 半开生效区间（含开始、不含结束） | `licenses` 表存 `effective_start/end`；`License.valid_at` 判定 `start <= now < end`，且未撤销 |
| 一个节目在渠道上只显示一条目录项 | `desired_catalog` 按节目去重，条目为 (节目编号, 节目版号, 正式发布编号) |
| 仅当当前版所用发布与至少一条当时有效许可匹配，条目才存在 | 同时比较渠道、节目、发布编号与生效窗口 |
| 撤销一条许可只取消该条许可的作用 | 撤销只置 `revoked`，其他许可照常匹配；撤销按请求编号幂等 |
| 切到未经许可的发布即下架；切回后原许可再次生效 | 切版触发 `refresh_all` 重算；许可不绑定版号，重新选用该发布即恢复 |
| 失联期间仍可改许可、切版，且不阻塞其他渠道 | 网络请求在库锁之外；每渠道独立同步锁 + 有界并行；写操作只动 SQLite |
| 同一目录编号始终指向同一内容 | 内容变化才在事务内分配更大的新编号；`channel_generations` 永久保存编号→内容，旧编号永不修改 |
| 迟到请求不能恢复已被较新目录移除的节目 | 同步只推当前目标编号；渠道侧拒绝旧编号/同号异内容（409） |
| 迟到确认不能让本地进度倒退 | `_record_verified` 只接受不更旧的核实编号 |
| 超时可能未更新也可能已更新 | 每轮先 GET 核实合作方实际目录，再按需 PUT；PUT 同号同内容幂等可重放；传输异常后再核实一轮 |
| 各渠道分别保存目录进度，推送失败可恢复 | `channel_states` 按渠道持久化目标/核实编号与错误；重启后从 SQLite 继续 |
| 自动跟进许可开始、到期、撤销、切版 | 后台 worker 周期重算+同步并可被事件唤醒；也可手动 `POST .../sync` |

### 6.2 渠道协议（由 `app/partner.py` 本地模拟）

新渠道从**编号 0 的空目录**开始，提供两个 HTTP 操作：

* `GET /catalog` —— 返回渠道当前保存的 `{number, entries}`；
* `PUT /catalog` —— 发送带编号的完整目录做整体替换：
  * 编号大于已保存编号：原子接受，响应返回渠道保存的编号；
  * 同编号且同内容：可重复接受（幂等）；
  * 旧编号，或同编号不同内容：`409` 拒绝。

两端用同一规范化序列化（按节目编号排序、紧凑 JSON）判定同内容，条目传入
顺序不影响结果。模拟渠道另含 `/test-control/*` 故障注入（超时、5xx、重置）
与可选 SQLite 持久化，用于本地验证恢复与重启语义。

### 6.3 接口

* 渠道
  * `POST /api/channels` —— `{"channel_id": "ch-1", "base_url": "http://127.0.0.1:9100"}`
  * `GET /api/channels`、`GET /api/channels/status`
  * `GET /api/channels/{channel_id}/status` —— 状态区分：
    * `desired`：当前**应展示**的编号及条目；
    * `verified`：**最近一次核实**的合作方编号及条目；
    * `in_sync`：两者编号与内容是否一致；
    * 另有 `last_verified_at`、`last_sync_at`、`last_error`、`synchronizing`。
  * `POST /api/channels/{channel_id}/sync` —— 立即“先核实、再补推”一轮
    （`{"wait": false}` 只重算目标不发网络请求）。
  * `POST /api/channels/sync-all` —— 并行跟进所有渠道。
* 许可
  * `POST /api/channels/{channel_id}/licenses`
    ```json
    {"request_id": "lic-1", "program_id": 1, "publication_id": 2,
     "effective_start": "2026-01-01T00:00:00+00:00",
     "effective_end": "2026-02-01T00:00:00+00:00"}
    ```
    时间必须带时区（UTC），半开区间须 `start < end`；同请求编号同内容重送
    返回 `duplicated: true`，换内容 `409`。
  * `POST /api/channels/{channel_id}/licenses/{license_id}/revoke`
    —— `{"request_id": "rev-1"}`，幂等。
  * `GET /api/channels/{channel_id}/licenses`（可按 `program_id` 过滤、
    `include_revoked=false` 只看有效）、`GET /api/licenses` 跨渠道汇总。

### 6.4 代码结构（新增部分）

```
app/
  distribution.py        # 纯领域运算：许可生效判定、目标目录计算、内容规范化
  distribution_store.py  # 渠道/许可持久化、不可变目录编号、同步引擎与后台 worker
  partner.py             # 本地模拟合作方渠道（GET/PUT 协议 + 故障注入，可独立运行）
scripts/demo_distribution.py   # 单进程端到端演示
tests/test_partner_protocol.py # 渠道协议测试
tests/test_distribution.py     # 许可/切版/编号不变量/超时恢复/失联隔离/重启/worker
```

## 7. 运行与测试

```bash
pip install -r requirements.txt

# 启动录音服务（数据库路径可用环境变量 RECORDING_DB 指定；
# 设 DISTRIBUTION_WORKER=1 开启后台自动跟进，默认关闭，按需手动 sync）
uvicorn app.main:app --reload

# 另起终端启动本地模拟合作方渠道（默认 127.0.0.1:9100）
python3 -m app.partner --host 127.0.0.1 --port 9100
# 验证渠道侧重启持久化可加 --db /tmp/partner.db

# 单进程端到端演示（服务 + 模拟渠道都在内存，无需起两个进程）
python3 scripts/demo_distribution.py

# 测试
pytest -q
```

测试共 112 个。原有 78 个覆盖合稿/复核/发布（22）、收益结算（27）、
跨版本续播（29）。

`tests/test_partner_protocol.py` 的 9 个覆盖渠道协议：0 号空目录起点、
更大编号原子接受并返回保存编号、同号同内容幂等（含条目顺序无关）、
旧编号与同号异内容拒绝、整体替换而非合并、非法条目 400、重置回 0、
SQLite 持久化后重启仍拒绝旧编号。

`tests/test_distribution.py` 的 25 个覆盖：渠道登记与冲突、许可生效窗口
（含开始不含结束、未到期不生效、naive 时间与反向区间拒绝）、撤销只取消
该条许可与幂等、切版下架与切回恢复、许可指向其他发布不匹配、每节目一条、
编号内容不可变与无变化不分配新编号、超时（已更新/未更新两情形）后的 GET
核实与幂等补推、5xx 重试、迟到确认不倒退、迟到旧请求被渠道拒绝、外部重置
后的对账、同渠道并发不交错、失联渠道不阻塞其他渠道与许可修改、SQLite 重启
续传、后台 worker 自动跟进许可起止、许可登记幂等与换内容冲突。

## 8. 代码结构

```
app/
  intervals.py   # 半开区间的合并、相减、覆盖缺口计算
  engine.py      # 锚点树渲染、坐标→锚点/实例目标解析、插入与墓碑
  reviews.py     # 复核目标解析与当前稿有效性判定
  store.py       # SQLite 持久化、幂等受理、串行化发布事务
  settlement.py  # 收益结算领域运算：权属批次、精确分账与余分
  settlement_store.py  # 收益结算持久化：权属修订、到账、打款单、回执、幂等
  playback.py    # 跨版本续播领域运算：对应关系、逐级映射、已听/待重听判定
  playback_store.py    # 跨版本续播持久化：节目版号、会话、上报、标记、幂等
  distribution.py       # 渠道目录领域运算：许可窗口、目标目录、内容规范化
  distribution_store.py # 渠道/许可持久化、不可变编号、同步引擎、后台 worker
  partner.py     # 本地模拟合作方渠道（目录读取/原子替换协议 + 故障注入）
  main.py        # FastAPI 路由与视图组装
tests/           # pytest 接口级与领域级测试
scripts/         # 本地端到端演示
```
