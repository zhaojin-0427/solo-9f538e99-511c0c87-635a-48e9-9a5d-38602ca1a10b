# 多馆巡展图录 · 展期核准与月度结算接口

几家分馆共用同一版线上图录连续展出。本服务基于 **FastAPI + SQLite** 实现两块业务：

1. **展期核准**：登记照片在各馆的许可起止日（首尾都算），编辑提交参展馆、
   各版位首选图/备图、可选开幕日范围与展期天数，系统按规则自动择优排期并落单；
   许可可作废，凭原单号可随时查询原排期与当前有效状态。
2. **月度结算（v1.1 新增）**：馆员按「馆 + 月 + 原核准单」登记该月**实展**的
   图号与日期段；同一分馆的多份图录（多张核准单）若在同一天展了同一张照片，
   供图方当天只收一笔，系统按当天实展该图的不同单号**均摊**，余数按单号升序
   各补一分；首结锁定整数单价，补报/撤回后整账重算，可开**差额单**或
   **冲掉本月已结余额再重开**；凭账单号可查原账与更正账，各核准单累计入账
   与更正后的实展始终一致。

## 一、展期核准业务规则

1. **许可闭区间**：一张照片在一个馆的许可 `[start_date, end_date]` 首尾两天都算有效；
   多段许可可以接续（前一段到期日的次日即下一段生效日，不算缺天）。
2. **每版位只选一张图**：从首选图、备图中二选一；入选图对所有参展馆、整个展期共用。
3. **一天不能缺**：每张入选图在每个馆的许可必须完整覆盖整个展期窗口。
4. **择优规则**：先取**换图版位最少**（未采用首选图的版位数最少）的方案；
   换图数相同再取**最早开幕日**。
5. **开幕日范围可选**：给了范围就在范围内逐日尝试；没给则从“今天”试到当前有效许可的最晚到期日。
6. **排不开**：任何一天都无法让各馆全期许可齐全时返回 `409 NO_AVAILABLE_SCHEDULE`，不落单。
7. **入账快照**：核准按入账时有效的许可办理，快照随单留存；查单时按**当前**有效许可复核。
8. **许可可作废**：误录许可可作废（不物理删除）；作废后原排期不变，状态重新评估：
   覆盖齐全原单仍 `valid`，缺许可则 `invalid` 并列出馆、版位、图和缺失日期；补录许可后可恢复有效。

## 二、月度结算业务规则

### 2.1 实展登记：按「馆 + 月 + 原单」，且受原单三重限定

`PUT/POST /settlements/reports` 的请求体为：

```json
{
  "gallery_id": "branch-sh",
  "month": "2026-12",
  "order_id": "ORD-20261206-A1B2C3",
  "items": [
    {"image_id": "photo-a", "segments": [
      {"start_date": "2026-12-10", "end_date": "2026-12-12"}
    ]}
  ]
}
```

服务端逐条核对，越界返回 `409` 并带稳定错误码：

- `gallery_id` 必须是原单 `request.gallery_ids` 之一 → 否则 `GALLERY_NOT_IN_ORDER`；
- 每个 `image_id` 必须是原单 `plan.choices` 中的**入选图** → 否则 `IMAGE_NOT_SELECTED`；
- 每段日期必须落在原单展期 `[opening_date, closing_date]` 内 → 否则 `SEGMENT_OUTSIDE_ORDER_PERIOD`；
- 每段日期还必须落在登记月份 `month` 内（跨月展期按月分段登记，见测试）→ 否则 `SEGMENT_OUTSIDE_MONTH`；
- 月份格式 `YYYY-MM`、日期段起止颠倒等由 Pydantic 返回 `422`。

**同馆、同单、同月重复提交时整份替换**：`items` 整体覆盖旧登记（响应 `replaced=true`），
不是追加。`items=[]` 表示清空该单本月实展；彻底删除登记用
`DELETE /settlements/reports?gallery_id=…&month=…&order_id=…`
或动作式 `POST /settlements/reports/withdraw`（请求体同样是这三元组）。

### 2.2 共摊算法：同馆同图同日只收一份

把所有登记的日期段展开到天，得到若干共摊格 `(gallery_id, image_id, date)`，
每格的在场者是**当天实展该图的不同核准单号集合**（同一单多段重叠只算一次）。

- 供图方对每格只收一笔：金额 = 该馆本月锁定的单价 `unit_price_fen`（整数分/图/天）。
- 设当天在场单号升序为 `ids[0..n-1]`，`q, r = divmod(单价, n)`：
  每单先摊 `q` 分；余下 `r` 分按**单号升序**给前 `r` 单各补 1 分。

例：单价 100 分、三单 `ORD-…-A`、`ORD-…-B`、`ORD-…-C` 同展一天 →
升序首单 `34`、其余两单各 `33`。两单时 100/2 整除 → 各 `50`。

一个核准单在某馆某月的应摊 = 它参与的全部格分摊之和；馆月供图方实收 = 格数 × 单价
（补报/撤回把新单加进一个**已存在的格**时，实收总额不变，但各单份额会变）。

### 2.3 首结填价，后续更正照此价

第一次 `POST /settlements/bills`（该馆本月尚无价格）必须带
`unit_price_fen`（非负整数）。首结生成 `kind=original` 原账，逐单写入全额行，
并把单价写入 `settlement_prices` 锁定。之后出账不传价即沿用；传了不同价返回
`409 PRICE_LOCKED`。

### 2.4 补报 / 撤回后重算：差额单 或 冲账重开

每次出账都基于**当前全部实展登记**重新计算目标应摊，并与账单行累计入账比较：

- `mode=difference`（默认）：生成 `kind=difference` **差额单**，每行金额 =
  `目标应摊 − 该单已累计入账`，带符号（正为补收、负为冲减）。即使馆月费用总额
  没变（净额为 0），只要各单之间的分摊变了，就会生成非零的各单校正行。
- `mode=reissue`：在**同一数据库事务**内生成两张配对账单——
  `kind=reversal` 红冲单（每行 = 该单此前累计入账的相反数，含历史差额单）与
  `kind=reissue` 重开单（按更正后实展全额逐单入账），两单 `paired_bill_id` 互指。
  效果是把本月已结余额冲掉后按最新实展重开。

### 2.5 账单链与核准单累计台账

- 账单号形如 `BILL-20261206-8F2A33`；同一 `(馆, 月)` 的账单共享 `chain_id`、
  按 `seq` 递增。`GET /settlements/bills/{bill_id}` 返回本账、**整条账链**
  （原账 + 历次差额单 + 红冲/重开单）以及当前馆月对账。
- `GET /settlements/orders/{order_id}/ledger` 汇总一个核准单**跨馆、跨月**的
  全部账单行，并按当前实展重算应摊；`consistent=true` 当且仅当
  `posted_total_fen == current_allocation_fen`。这正是验收口径：
  **各核准单累计入账金额必须和更正后的实展一致**。
- `GET /settlements/accounts/{gallery_id}/{month}` 返回馆月的锁定价、格数、
  供图方实收、各单目标/已入/差额与 `consistent`。

### 2.6 幂等与原子性

- **重复出账幂等**：出账前对“展开到天的在场集合 + 单价”取 SHA-256 状态哈希；
  若最后一张账单的哈希与当前一致（实展没变，仅日期段写法不同也算一致），
  直接返回上次账单（响应 `replayed=true, action="replayed"`），不新增任何账。
- **出账失败不留半笔账**：账单头、账单行、价格写入与状态判断在同一个 SQLite
  事务 / 进程写锁内完成；任何异常整体回滚。已有测试在账单头插入后注入故障，
  断言 `settlement_bills / settlement_bill_lines / settlement_prices` 三表均为 0。

## 三、启动方式

### Docker Compose（推荐，沿用 SQLite 命名卷）

```bash
docker compose up --build
# 服务监听 http://localhost:8000
# 交互式文档（Swagger UI，可直接 Try it out）： http://localhost:8000/docs
# SQLite 数据保存在命名卷 approval-data（容器内 /data/approvals.db）
```

镜像基于 `python:3.12-slim`，依赖固定在 `requirements.txt`
（fastapi 0.165.2 / uvicorn 0.55.0 / pydantic 2.14.4）；首次启动自动建表，
新版结算表 `CREATE TABLE IF NOT EXISTS`，旧卷升级无需迁移脚本。

### 本地直接运行

```bash
pip install -r requirements.txt
pip install pytest httpx          # 跑测试需要
export APP_DB_PATH=./data/approvals.db   # 可选，默认 /data/approvals.db
uvicorn app.main:app --reload --port 8000
```

启动后打开 <http://localhost:8000/docs>，在「月度结算」分组下即可演示全部新接口。

## 四、接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/licenses` | 登记一段许可（馆、图、起止日） |
| GET | `/licenses` | 许可列表（`include_voided=false` 只看有效） |
| POST | `/licenses/{id}/void` | 作废误录许可，返回受影响单号 |
| POST | `/approvals` | 提交核准申请并自动排期，回包单号/开幕日/选图 |
| GET | `/approvals` | 全部核准单（含当前状态） |
| GET | `/approvals/{order_id}` | 凭原单号查原排期与当前状态、缺许可明细 |
| **PUT/POST** | **`/settlements/reports`** | **按馆+月+原单登记实展，同键整份替换** |
| GET | `/settlements/reports` | 实展登记列表（`gallery_id/month/order_id` 过滤） |
| DELETE | `/settlements/reports` | 撤回一份登记（query 三元组） |
| POST | `/settlements/reports/withdraw` | 动作式撤回（JSON 三元组，与 DELETE 等价） |
| POST | `/settlements/bills` | 首结/更正出账（`unit_price_fen?`、`mode=difference|reissue`） |
| GET | `/settlements/bills` | 账单列表（`gallery_id/month/order_id` 过滤） |
| GET | `/settlements/bills/{bill_id}` | 凭账单号查本账 + 原账/更正账链 + 馆月对账 |
| GET | `/settlements/accounts/{gallery_id}/{month}` | 馆月账：锁价、目标应摊、累计入账、一致性 |
| GET | `/settlements/orders/{order_id}/ledger` | 核准单跨馆跨月累计台账 vs 更正后实展 |
| GET | `/health` | 健康检查 |

## 五、月度结算演示脚本（可直接跑）

仓库自带一个**仅用标准库、自带独立重算与断言**的端到端脚本
`scripts/settlement_demo.py`，它会在全新库上完整演一遍题面场景：

```bash
# 1) 起服务（Docker Compose 或本地 uvicorn 均可）
docker compose up --build        # 或：uvicorn app.main:app --port 8000

# 2) 另一个终端运行自检脚本（默认打 http://localhost:8000）
python3 scripts/settlement_demo.py http://localhost:8000
```

脚本流程：登记许可 → 建两份同馆同图的核准单 O1/O2 → 登记三天实展 →
**首结 100 分/图/天，两单各摊 150** → 重复出账返回同一账单 →
补报第三单 O3 仅 12-11 一天 → **差额单净额 0 但各单校正（-16/-17/+33 一类）** →
凭原账单号查账链 → 撤回 O2 再开差额（O2 累计归零）→ 补报后 **reissue 红冲+重开
（最终 102/99/99，余数升序补分）** → 五张账单链逐张可查 → 三张核准单台账全部一致
→ 错误码（`IMAGE_NOT_SELECTED` / `PRICE_LOCKED` / `NOT_FOUND`）。
任一断言失败脚本以非零码退出。

也可以在 `/docs` 里按接口顺序手工 Try it out；或参考脚本中的 curl/JSON 序列。

## 六、交付前实测结果

### 6.1 自动化测试：47 个用例全部通过

```bash
$ python -m pytest tests/ -q
...............................................                    [100%]
47 passed, 1 warning in 1.6s
```

分布：原有展期 API 端到端 8 个、排期纯函数 13 个（全部保持通过，无回归）；
新增共摊引擎 `tests/test_settlement_engine.py` 14 个（均分、余数升序补分、
单价小于单数、重叠段去重、混合共摊、状态哈希稳定/变化、差额汇总）；
新增结算 API `tests/test_settlement_api.py` 12 个（登记三重约束与整份替换、
跨月分段、空 items、首结必填价与锁价、重复出账幂等、三单余数升序、
补报+撤回两张差额单全流程、冲账重开含历史差额红冲、账链/过滤/404、
跨馆台账、别名接口、**出账中途故障三表回滚**）。

### 6.2 真实起服跑演示脚本：42/42 项断言通过

在本交付环境用与镜像一致的 Python 3.12 + `requirements.txt` 固定依赖启动
uvicorn（SQLite 落在临时卷文件），运行 `scripts/settlement_demo.py`，
退出码 0，`结果：42/42 项通过`。一次真实运行的关键输出（单号为服务端随机生成）：

```text
图录一 O1: ORD-20261206-A3AE69 展期 2026-12-10 ~ 2026-12-12 入选图 photo-a
图录二 O2: ORD-20261206-B6FFAE 展期 2026-12-10 ~ 2026-12-12 入选图 photo-a
原账账单号: BILL-20261206-1437AC（seq=1 kind=original）
原账行: {'ORD-20261206-A3AE69': 150, 'ORD-20261206-B6FFAE': 150}  账单合计 300 分
[PASS] 重复出账 replayed=true 且账单号不变 -> BILL-20261206-1437AC

补报 O3: ORD-20261206-F1A593（仅 12-11 实展）
12-11 三单分摊（单号升序 ...A3AE69, ...B6FFAE, ...F1A593）:
        {'...A3AE69': 34, '...B6FFAE': 33, '...F1A593': 33}
差额单 BILL-20261206-430DAA 行（带符号）:
        {'...A3AE69': -16, '...B6FFAE': -17, '...F1A593': 33}
[PASS] 总费用没变（差额单净额为 0）但各单金额已校正

撤回 O2 后第二张差额单: {'...A3AE69': 117, '...F1A593': 16, '...B6FFAE': -133}
[PASS] O2 台账：累计入账 = 更正后实展 0 — posted=0 entries=3

补报后 mode=reissue:
红冲单 BILL-20261206-B6AB31 行: {'...A3AE69': -250, '...F1A593': -50}
重开单 BILL-20261206-5E65D1 行: {'...A3AE69': 102, '...B6FFAE': 99, '...F1A593': 99}
账单链（按 seq）: [('1437AC','original'), ('430DAA','difference'),
                  ('D95E48','difference'), ('B6AB31','reversal'), ('5E65D1','reissue')]
核准单 ...A3AE69: 累计入账=102 分 更正后应摊=102 分 账单行数=5 -> 一致
核准单 ...B6FFAE: 累计入账=99 分 更正后应摊=99 分 账单行数=4 -> 一致
核准单 ...F1A593: 累计入账=99 分 更正后应摊=99 分 账单行数=4 -> 一致
馆月汇总: 单价=100 分/图/天, 共摊格=3, 供图方实收=300 分, 已入账合计=300 分, consistent=True
结果：42/42 项通过
```

另外实测：`GET /docs` 返回 200（Swagger UI 标题为
「多馆巡展图录展期核准与月度结算接口」）；`GET /openapi.json` 含 17 个操作、
6 条 `/settlements` 路径且 operationId 无重复；`docker-compose.yml` YAML 校验通过。

## 七、目录结构

```
app/
  main.py            # FastAPI 应用、原有许可/核准路由、统一错误处理、挂载结算路由
  scheduling.py      # 排期引擎：区间合并、缺口计算、择优排期、复核（纯函数）
  settlement.py      # 【新】共摊引擎：到天在场展开、均分+余数升序补分、状态哈希（纯函数）
  settlement_api.py  # 【新】月度结算路由 /settlements（登记、出账、账单链、台账）
  database.py        # SQLite 存储：许可/核准单 + 结算五表，事务化出账与回滚
  models.py          # Pydantic 请求/响应模型（含全部结算模型）
tests/
  test_scheduling.py          # 排期引擎单测（13）
  test_api.py                 # 展期核准 API 端到端（8）
  test_settlement_engine.py   # 【新】共摊规则单测（14）
  test_settlement_api.py      # 【新】结算端到端与故障原子性（12）
scripts/
  settlement_demo.py          # 【新】可执行的全流程演示+独立断言脚本（42 项检查）
Dockerfile
docker-compose.yml            # 沿用命名卷 approval-data -> /data
requirements.txt
```

## 八、待补项与说明

1. **Docker 实跑待在有引擎的环境复核**：本次交付沙箱内没有 Docker CLI / daemon，
   因此未实际执行 `docker compose up --build`；`docker-compose.yml` 与 `Dockerfile`
   均未改动业务结构（仅应用代码新增模块，`COPY app ./app` 自动包含），YAML 已校验，
   且全部功能在与镜像同版本的 Python 3.12 + 锁定依赖下经 uvicorn 与 TestClient 实测。
   交付环境建议执行一次 `docker compose up --build`，打开 `/docs` 跑
   `scripts/settlement_demo.py`（容器内或宿主均可，指向映射端口）并确认卷
   `approval-data` 持久化。
2. **单价粒度**：按题面“该馆本月每张图一天收多少分”实现为「馆 + 月」一个整数单价，
   对该馆当月所有图、所有天同价；若业务后续要求按图号差异化定价，需扩展
   `settlement_prices` 与出账请求（共摊引擎本身已按格携带单价，改动面可控）。
3. **无鉴权/审计人**：接口与原服务一致为内网开放，未加登录与操作人字段；
   账单 `note` 可记备注。生产化需补认证、授权与操作审计。
4. **账单为内部台账**：差额单允许负行、红冲单与重开单配对，均为会计更正语义；
   未对接真实供图方支付、发票或外部账务系统。
5. **跨月展期**：登记段必须同时落在原单展期与登记月内，跨月展期需按自然月拆成
   多份登记（同一原单可在不同 `month` 下各有一条登记），核准单台账会跨月汇总核对。
```
