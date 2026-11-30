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

## 4. 运行与测试

```bash
pip install -r requirements.txt

# 启动服务（数据库路径可用环境变量 RECORDING_DB 指定）
uvicorn app.main:app --reload

# 测试
pytest -q
```

测试共 22 个，覆盖：插入/删除语义、同缝受理顺序、邻居删除后缝存活、
幂等重送与换内容拒绝、旧版请求不误删新内容、复核失效与自动恢复、
重插同音源失效、发布门控、快照不可变、并发合稿/发布、
3 亿采样不展开以及重启持久化。

## 5. 代码结构

```
app/
  intervals.py   # 半开区间的合并、相减、覆盖缺口计算
  engine.py      # 锚点树渲染、坐标→锚点/实例目标解析、插入与墓碑
  reviews.py     # 复核目标解析与当前稿有效性判定
  store.py       # SQLite 持久化、幂等受理、串行化发布事务
  main.py        # FastAPI 路由与视图组装
tests/           # pytest 接口级测试
```
