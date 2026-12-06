# Conversations & Chat API

会话与聊天模块公共接口。端点无模块前缀（直接挂在 `/api/v1` 下），要求 Bearer 认证，
返回统一业务信封（见 [conventions.md](conventions.md)）。

**归属**：全部会话端点 owner-scoped——创建写 `owner_id=当前用户`，列表只返回自己的会话，
详情/变更/消息/Run/chat 越权 → `CONVERSATION_NOT_FOUND (60001)` / HTTP 404（与不存在同响应）。

## 端点

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/v1/conversations` | 创建会话（title 必填；system_prompt / model / metadata 可选） |
| GET | `/api/v1/conversations` | 分页列表（`page`/`size`/`status`），仅当前用户 |
| GET | `/api/v1/conversations/{id}` | 详情 |
| PATCH | `/api/v1/conversations/{id}` | 更新 title / system_prompt / model |
| DELETE | `/api/v1/conversations/{id}` | 软删除（写 `deleted_at`，`status` 不变）；`data = { id, deleted: true }` |
| GET | `/api/v1/conversations/{id}/messages` | 消息历史（分页） |
| GET | `/api/v1/conversations/{id}/runs` | Run 列表 |
| POST | `/api/v1/conversations/{id}/chat` | 发消息；`stream=true` 走 SSE |

## Chat 行为

- `stream=true`：SSE 事件序列 `message_created → message_delta* → message_complete → run_complete → done`；
  会话不存在/越权的校验在流开始**之前**完成（4xx，而非 200 断流）。
- `stream=false`：同步返回 `{ message, run }`。
- 越权 chat 不产生任何副作用（不落消息、不建 Run、不调 LLM）。
- LLM 未配置 → `SERVICE_UNAVAILABLE (40003)` / 503，`message_key=llm.not_configured`。
- `message` 长度 1..32000 字符，超限 422（防超大文本直通 LLM/DB）。
- 发消息会刷新会话 `updated_at`（列表按"最近活跃"排序）；只写 `updated_at` 且限未删除行，
  不覆盖并发 PATCH，也不会复活并发删除的会话（此时该次 chat → 404）。
- `stream=true` 时客户端中途断开：回复还在生成 → Run 记为 `failed`，不存 assistant 消息；
  回复已生成完、正在落库 → 落库照常做完，Run 记为 `completed`，回复保留（下次拉消息历史能看到）。
  两种情况 Run 都不会停在 `running`。

## Run 的 `error_message`

接口返回的 Run（`GET /api/v1/conversations/{id}/runs`）不带失败原文
（上游 LLM 的报错可能带内部网关地址、账号 ID，落库失败的异常可能带 SQL）：

| Run 状态 | 接口返回的 `error_message` |
|----------|---------------------------|
| `completed` / `running` | `null` |
| `failed`，客户端断开 | `stream cancelled by client` |
| `failed`，其他原因 | `run failed, see server logs` |

原文仍写在 Run 记录和服务端日志里，排障时按 `run_id` 查。

## agent-configs（同 router，无归属）

`/api/v1/agent-configs` CRUD 为共享配置资源，仅要求登录，暂无 owner 边界
（见 conventions.md 鉴权与归属的已知例外）。DELETE 返回 `data = { id, deleted: true }`。
