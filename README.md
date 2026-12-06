# 多馆巡展图录 · 展期核准接口

几家分馆共用同一版线上图录连续展出。本服务基于 **FastAPI + SQLite** 实现展期核准：
登记照片在各馆的许可起止日（首尾都算），编辑提交参展馆、各版位首选图/备图、
可选开幕日范围与展期天数，系统按规则自动择优排期并落单；许可可作废，
凭原单号可随时查询原排期与当前有效状态。

## 业务规则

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

## 启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 服务监听 http://localhost:8000
# 交互式文档： http://localhost:8000/docs
# SQLite 数据保存在命名卷 approval-data 中
```

### 本地直接运行

```bash
pip install -r requirements.txt
export APP_DB_PATH=./data/approvals.db   # 可选，默认 /data/approvals.db
uvicorn app.main:app --reload --port 8000
```

启动后打开 <http://localhost:8000/docs> 即可在 Swagger UI 中演示全部接口。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/licenses` | 登记一段许可（馆、图、起止日） |
| GET | `/licenses` | 许可列表（`include_voided=false` 只看有效） |
| POST | `/licenses/{id}/void` | 作废误录许可，返回受影响单号 |
| POST | `/approvals` | 提交核准申请并自动排期，回包单号/开幕日/选图 |
| GET | `/approvals` | 全部核准单（含当前状态） |
| GET | `/approvals/{order_id}` | 凭原单号查原排期与当前状态、缺许可明细 |
| GET | `/health` | 健康检查 |

## 演示脚本（可直接在 /docs 或 curl 中执行）

```bash
# 1. 两馆登记首选图 p1、备图 b1 的许可
for g in branch-sh branch-bj; do
  curl -s -X POST localhost:8000/licenses -H 'Content-Type: application/json' \
    -d "{\"gallery_id\":\"$g\",\"image_id\":\"p1\",\"start_date\":\"2026-12-10\",\"end_date\":\"2026-12-20\"}"
  curl -s -X POST localhost:8000/licenses -H 'Content-Type: application/json' \
    -d "{\"gallery_id\":\"$g\",\"image_id\":\"b1\",\"start_date\":\"2026-12-10\",\"end_date\":\"2026-12-31\"}"
done

# 2. 提交核准：两馆、两个版位、7 天展期、开幕日范围 12-10 ~ 12-18
curl -s -X POST localhost:8000/approvals -H 'Content-Type: application/json' -d '{
  "gallery_ids": ["branch-sh", "branch-bj"],
  "slots": [
    {"slot_id": "wall-a", "preferred_image_id": "p1", "backup_image_id": "b1"}
  ],
  "duration_days": 7,
  "opening_range_start": "2026-12-10",
  "opening_range_end": "2026-12-18"
}'

# 3. 凭单号查询（许可齐全 -> status=valid）
curl -s localhost:8000/approvals/ORD-XXXXXXXX-XXXXXX

# 4. 作废一条误录许可后再查（-> status=invalid，issues 列出馆/图/缺的每一天）
curl -s -X POST localhost:8000/licenses/1/void
curl -s localhost:8000/approvals/ORD-XXXXXXXX-XXXXXX
```

### 核准成功响应示例

```json
{
  "order_id": "ORD-20261206-A1B2C3",
  "status": "valid",
  "opening_date": "2026-12-10",
  "closing_date": "2026-12-16",
  "duration_days": 7,
  "swap_count": 0,
  "galleries": ["branch-sh", "branch-bj"],
  "choices": [
    {"slot_id": "wall-a", "image_id": "p1", "used_backup": false}
  ],
  "scheduled_at": "2026-12-06T08:00:00+00:00"
}
```

### 缺许可时的查单响应（节选）

```json
{
  "order_id": "ORD-20261206-A1B2C3",
  "status": "invalid",
  "issues": [
    {
      "gallery_id": "branch-sh",
      "slot_id": "wall-a",
      "image_id": "p1",
      "missing_dates": ["2026-12-10", "2026-12-11", "2026-12-12"]
    }
  ]
}
```

## 目录结构

```
app/
  main.py         # FastAPI 路由与错误处理
  scheduling.py   # 排期引擎：区间合并、缺口计算、择优排期、复核（纯函数）
  database.py     # SQLite 存储：许可表、核准单表（含许可快照）
  models.py       # Pydantic 请求/响应模型与校验
tests/            # pytest：引擎单测 + API 端到端（21 个用例）
Dockerfile
docker-compose.yml
requirements.txt
```

## 测试

```bash
pip install pytest httpx
python -m pytest tests/ -q
```
