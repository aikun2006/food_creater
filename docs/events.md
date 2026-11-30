# 事件流协议（SSE）

> R1 交付物。前端只解析本协议字段，不解析自然语言。
> 实现位置：后端 `app/main.py` 的 `/cases/{cid}/events`，前端 `frontend/src/api.js` 的 `openEventStream`。

## 传输

- 端点：`GET /cases/{cid}/events`，`text/event-stream`
- 每条事件格式：`event: <type>\ndata: <JSON>\n\n`
- 服务端在 `verdict` 后发 `close` 并结束流；前端收到 `verdict` 即关连接
- 重连/恢复场景（`?case=<id>`）服务端会**重放全量发言**，前端按事件标识去重（`id` 优先，`round+agent` 兜底）

## 事件类型

### 1. `agent_speak` — 角色发言

```json
{
  "type": "agent_speak",
  "round": 2,
  "agent": "主厨",
  "text": "这次做番茄炒蛋。"
}
```

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `round` | int | 会诊轮次，从 1 起；前端按轮次分组渲染 |
| `agent` | string | 角色名：`证物官` `主厨` `军师` `管家` `红队` `主持人`。demo 模式为本地规则发言；agentarts 模式来自五角色工作流主持人输出的 `events` 数组 |
| `text` | string | 发言内容；只可观察事实，不含自由发挥 |

### 2. `verdict` — 剧本（流结束标志）

```json
{
  "status": "ready",
  "title": "番茄炒蛋",
  "duration_min": 12,
  "servings": 2,
  "purchase_count": 0,
  "used_items": [{"id": "i1", "name": "鸡蛋", "qty": 2, "unit": "个"}],
  "steps": [{"n": 1, "title": "备料", "detail": "鸡蛋打散，番茄切块。", "minutes": 2}],
  "note": "油、盐和酱油按常备调料计算。用时为估计。"
}
```

| 字段 | 说明 |
| --- | --- |
| `status` | `ready` / `insufficient`；`insufficient` 时其余字段为空 |
| `used_items` | 只含实际用量，不超库存（agentarts 模式经管家审计校验） |
| `steps[].n` | 步骤编号，与 `POST /cases/{cid}/steps/{n}` 对应 |

### 3. `close` — 流终止

`data: {}`，前端可据此置 `streamState: done`。

## 预留（未实现，按开发方案第 7 节）

以下类型已定名但当前版本不发，前端不解析：

- `timer_fire`：`{"type": "timer_fire", "text": "下酱"}` — 到点提醒
- `inventory_change`：`{"type": "inventory_change", "item": "豆腐", "from": "半块", "to": "用完"}` — 库存扣减

## 上行接口（前端 → 后端，与事件流配套）

```
POST /cases                          建案（multipart photo 可选；photo 模式仅本机预览，不识别）
GET  /cases/{cid}                    查案（恢复场景）
POST /cases/{cid}/confirm            确认食材清单 → 触发规划 → 产生 events + verdict
POST /cases/{cid}/steps/{n}          勾选第 n 步完成（只记 done，不撤销）
GET  /health                         健康检查，返回当前 provider 模式
```
