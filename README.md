# 社区光伏配额结算服务

按当地自然日把社区光伏发电量折算成整数 kWh 配额，记到住户名下。
月度签发为不可变的结单；读数或归属被追溯更正后，按"已签发基础 + 已签补差"
的净差再出补差单。**只结算配额，不处理电费付款。**

## 运行

```bash
python -m pip install -r requirements.txt
python -m app            # 默认 127.0.0.1:8000，数据库 data/settlement.sqlite3
# 或
SETTLEMENT_DB=/var/lib/settlement.sqlite3 uvicorn app.main:app
```

OpenAPI 文档在 `/docs`。

```bash
python -m pytest tests -q
```

## 核心规则与实现位置

| 规则 | 实现 |
| --- | --- |
| 每日整数发电量按份额比例摊给当日有用电的住户，超额部分重复分配至无未饱和户 | `app/allocation.py::allocate_day` |
| 连续值向下取整，余数单位每户至多一个，按小数余数降序、同余数按户号升序 | 同上 |
| 所有中间值用 `Fraction`，无浮点误差 | 同上 |
| 同户多计量点先合并当日用电 | `app/compute.py::load_day` |
| 一表一天至多归一户；迁移日归新户 | 半开区间 `[start, end)`，`app/db.py` 触发器 + `service.transfer_meter` |
| 缺读≠读零；有归属的表缺读则该日不可结，签发前报告缺口 | `GET /months/{m}/gaps`，签发返回 409 |
| 原结单不可改 | `documents*` 表的 UPDATE/DELETE 触发器 |
| 更正后按净差出补差单，两次更正归原不重复补 | `service._issue_adjustment` 以已签发合计为基线 |
| 已搬走住户保留自己的补差单 | 补差按 household 记账，不随表转移 |
| 签发可重试 | `Idempotency-Key`（或请求体 `idempotency_key`） |
| 修正与签发并发不丢 | 所有写事务 `BEGIN IMMEDIATE`，签发的读取在写锁内完成 |
| 可查补差来自哪些天、原结算值、当前归属 | `GET /documents/{id}`、`GET /households/{id}/adjustments` |

## 数据模型要点

* `readings(meter_id, day)` 无行 = 缺读，`usage = 0` = 读数为零。
* `generation(day)` 无行且当日有住户用电 = 缺口，该日不可结（零发电必须显式写入 0）。
  当日无任何住户用电时按 0 结算，并在 `warnings` 里给出提示。
* `ownerships` 为半开区间；同表区间不重叠由触发器保证。
* 份额不版本化：任何一次重算都用"当前份额"，份额变更会在下次签发时体现为补差。
* 补差单的 `delta_kwh = new_kwh - previous_kwh`，其中 `previous_kwh` 是该户该日
  最近一次已签发值（基础 + 历次补差之和），因此归原后净补差自然为 0。

## 并发语义

签发在一个 `BEGIN IMMEDIATE` 事务内完成"读取全部输入 → 计算 → 写入单据"。
SQLite 的写锁使并发的修正要么在快照之前提交（因此进入本次结单），要么在
提交之后才拿到锁（因此留在库里，由下一次签发以净差补出）。不存在被吞掉的更正，
也不存在同一更正补两次。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT | `/households/{id}` | 建住户（正整数份额） |
| PATCH | `/households/{id}` | 改份额/名称 |
| GET | `/households` | 列表 |
| POST | `/meters` | 建计量点（label 唯一） |
| GET | `/meters` | 列表 + 当前归属 |
| POST | `/meters/{id}/transfer` | 从指定日起迁转；该日归新户 |
| POST | `/meters/{id}/ownership-correction` | 追溯更正单日归属 |
| GET | `/meters/{id}/ownership` | 归属历史 |
| PUT | `/meters/{id}/readings/{day}` | 写/更正某日非负整数用电 |
| GET | `/meters/{id}/readings?start=&end=` | 区间读数 |
| PUT | `/generation/{day}` | 当日发电量 |
| GET | `/months/{m}/gaps` | 缺口报告（签发前必查） |
| GET | `/months/{m}/preview` | 按日配额预览 |
| POST | `/months/{m}/issue` | 签发基础单或补差单（可重试） |
| GET | `/months/{m}/documents` | 某月单据列表 |
| GET | `/documents/{id}` | 单据明细（补差含来源日、原值、当前归属） |
| GET | `/households/{id}/statements/{m}` | 住户月度：基础 + 补差 = 净额 |
| GET | `/households/{id}/adjustments` | 该户所有补差单及其来源日 |
| GET | `/audit?ref=` | 审计流水 |
