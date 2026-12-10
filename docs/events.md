# 事件流协议（SSE）

网页从建案、确认、重算和查询响应的案例快照读取当前状态。确认和重算的快照包含 `events` 与 `verdict`。后端保留 `/cases/{cid}/events`，供使用 SSE 的客户端回放已保存的会诊记录。

## 传输

- 端点：`GET /cases/{cid}/events`，`text/event-stream`
- 每条事件格式：`event: <type>\ndata: <JSON>\n\n`
- 服务端回放当前裁决的全量发言，在 `verdict` 后发 `close` 并结束流。
- 网页使用 `?case=<id>` 查询最近一次完整快照。已保存的清单、发言、裁决和步骤进度可刷新恢复。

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
| `source` | string，可选 | `summary` 表示工作流未返回角色记录时生成的系统摘要 |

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

`data: {}`，表示本次回放结束。

## 预留（未实现，按开发方案第 7 节）

以下类型已定名但当前版本不发，前端不解析：

- `timer_fire`：`{"type": "timer_fire", "text": "下酱"}` — 到点提醒
- `inventory_change`：`{"type": "inventory_change", "item": "豆腐", "from": "半块", "to": "用完"}` — 库存扣减

## 上行接口（前端 → 后端，与事件流配套）

```
POST /cases                          建案（multipart photo 可选；photo 模式仅本机预览，不识别）
GET  /cases/{cid}                    查案（恢复场景）
POST /cases/{cid}/confirm            确认食材清单 → 触发规划 → 产生 events + verdict
POST /cases/{cid}/reconfirm          同案重算：已确认案例补录/修订后重新规划
POST /cases/{cid}/steps/{n}          勾选第 n 步完成（只记 done，不撤销）
GET  /health                         健康检查，返回当前 provider 模式与 evidence 状态
```

确认和重算均可传入熟饭食材的 `rice_storage`。`unknown`（默认）表示保存情况待核对，`verified` 表示用户已核实保存条件，`unsafe` 表示用户确认保存不当。对于申请可用的熟饭，后端会把待核对和保存不当的条目排除，并在食材行返回 `safety_issue`，包含 `code`、`item_ref` 和 `message`。可用库存仍能成案时保留对排除原因的说明。需补充事实时，裁决返回 `needs_review: true` 和 `issues`。

### 同案重算（reconfirm）

- 请求体：`{"items": [...], "base_version": <int>}`。`base_version` 是本次编辑所基于的库存版本（`GET /cases` 返回的 `version`）。
- 仅允许已确认案例（`planned`/`insufficient`）；`review` 案例返回 409 走 `confirm`。
- `base_version` 与当前版本不一致时返回 409（库存版本已变化），前端提示刷新后基于最新清单重算——防止旧快照提交覆盖新结果。
- 重算成功：`completed_steps` 清空（旧步骤进度不迁移到新菜谱），`version` +1，响应为完整案例快照。
- 云端失败（502/504）：原结果保留，可重试。
- 案例快照新增 `version` 字段（建案 v1，每次确认/重算成功 +1）。
