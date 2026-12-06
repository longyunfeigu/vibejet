# Documents API

文档解析模块公共接口。所有端点位于 `/api/v1/documents`，要求 Bearer 认证，
返回统一业务信封 `Response[T]`（见 `docs/project/api/conventions.md`）。

**归属**：全部文档端点 owner-scoped——创建写 `owner_id=当前用户`，列表只返回自己的文档，
详情/内容/重解析/删除越权 → `DOCUMENT_NOT_FOUND (60020)` / HTTP 404（与不存在同响应）。

异步模型：创建/重解析立即返回，解析在后台执行；客户端轮询详情接口直到
`status` 变为 `ready` 或 `failed`，再从 content 端点取 Markdown。

## 状态机

`pending → parsing → ready | failed`；`ready`/`failed` 可通过 reparse 回到 `pending`。

## 端点

### POST /api/v1/documents

从已上传的文件资产创建文档并触发解析。

请求体：

```json
{ "file_asset_id": 123, "title": "可选标题，默认取原始文件名" }
```

响应 `data`: `DocumentDTO`（status 为 `pending`，解析随即开始）。
文件资产不存在、已删除或越权 → 业务码 `NOT_FOUND (20004)`。
文件资产非 `active`（直传后未调 `/storage/complete`）→ 校验错误 422（入口快速失败，
不产生注定解析失败的文档）。
解析器不可用（没装 `documents` extra 且 `DOCUMENT__REQUIRED=false`）→ `SERVICE_UNAVAILABLE (40003)` /
503，`message_key=document.parser_unavailable`，不建文档。reparse 同样回 503、不改文档；
列表、详情、内容、删除不受影响。

### GET /api/v1/documents

分页列表（仅当前用户）。Query：`page`、`size`、`status`（pending/parsing/ready/failed）、`file_asset_id`。

### GET /api/v1/documents/{id}

文档详情（状态轮询用）。`DocumentDTO` 字段：

| 字段 | 说明 |
|------|------|
| `status` | pending / parsing / ready / failed |
| `parser` | 完成（或失败）时所用解析器：markitdown / textin；pending / parsing 时为 null |
| `error_code` | failed 时的稳定错误码，如 `document.parse.empty_content` |
| `error_message` | failed 时的错误详情 |
| `metadata` | 本轮解析的元数据（chars、pages 等）；pending / parsing / failed 时为 `{}` |

不存在或非 owner → `DOCUMENT_NOT_FOUND (60020)` / HTTP 404。

### GET /api/v1/documents/{id}/content

获取解析产物：`{ id, status, parser, markdown }`。
非 ready 状态 → `DOCUMENT_NOT_READY (60021)`。

### POST /api/v1/documents/{id}/reparse

重置为 pending 并重新调度解析，上一轮的产物全部清空（正文、错误、`parser`、`metadata`）。
`parsing` 中调用 → `DOCUMENT_ALREADY_PROCESSING (60022)`；
但 `parsing` 超过 `DOCUMENT__PARSING_STALE_SECONDS`（默认 900s）视为孤儿任务
（如进程重启丢失后台任务），允许强制重置恢复。
请求处理期间文档刚好被 worker 认领时，以认领为准，同样回 60022：同一份文件不会被解析两遍。

### DELETE /api/v1/documents/{id}

软删除。响应 `data`: `{ "id": <id>, "deleted": true }`（全站 DELETE 统一 payload，见 conventions.md）。

## 错误码

| 业务码 | 含义 |
|--------|------|
| 60020 `DOCUMENT_NOT_FOUND` | 文档不存在 |
| 60021 `DOCUMENT_NOT_READY` | 解析未完成，content 不可用 |
| 60022 `DOCUMENT_ALREADY_PROCESSING` | 解析进行中，拒绝并发操作 |

`error_code` 字段（区别于业务码，描述解析失败原因）：

| error_code | 含义 |
|------------|------|
| `document.parse.empty_content` | 未提取到有效文本（markitdown 遇扫描件的典型结果） |
| `document.parse.unsupported_format` | 解析器不支持的格式 |
| `document.parse.timeout` | markitdown 本地转换超时（`DOCUMENT__MARKITDOWN_TIMEOUT`） |
| `document.parse.too_large` | 源文件或解析出的 Markdown 超过 `DOCUMENT__MAX_PARSE_BYTES`（源文件优先用文件资产 size 在下载前拦截；Markdown 超限时整份不存，不截断） |
| `document.parse.file_asset_missing` | 建档后文件资产被删除 |
| `document.parse.textin_error` / `textin_timeout` / `textin_http_error` / `textin_network_error` / `textin_invalid_response` | TextIn 调用失败（details 含 TextIn 原始码或响应片段） |
| `document.parse.internal_error` | 未预期异常兜底（含解析结果写不进库） |

解析出的文本里数据库存不下的内容会先清掉再存，不因此判失败：空字符删除，落单的 UTF-16
代理项（半个 emoji）换成 U+FFFD；`metadata` 里的 NaN / Infinity 和过深的嵌套换成 null。
清完没有文字了按 `empty_content` 处理。

## 配置

| 环境变量 | 默认 | 说明 |
|----------|------|------|
| `DOCUMENT__PARSER` | `markitdown` | 解析器二选一：markitdown / textin，不混用不降级 |
| `DOCUMENT__MAX_PARSE_BYTES` | 50MB | 单文件解析上限：源文件和解析出的 Markdown（按 UTF-8 字节）都按它卡；0 = 不限 |
| `DOCUMENT__PARSING_STALE_SECONDS` | 900 | parsing 超时视为孤儿任务，允许 reparse 强制恢复；0 = 不做孤儿恢复；负数启动失败 |
| `DOCUMENT__MARKITDOWN_TIMEOUT` | 600 | markitdown 本地转换超时（秒）。parser=markitdown 时必须小于 stale 阈值，否则启动失败 |
| `DOCUMENT__REQUIRED` | false | 启动期解析器初始化失败 fail-fast（true）还是降级（false） |
| `DOCUMENT__TEXTIN_APP_ID` / `DOCUMENT__TEXTIN_SECRET_CODE` | - | parser=textin 时必填（缺失则启动失败） |
| `DOCUMENT__TEXTIN_BASE_URL` | `https://api.textin.com` | TextIn 端点 |
| `DOCUMENT__TEXTIN_TIMEOUT` | 120 | TextIn 请求超时（秒）。parser=textin 时必须小于 stale 阈值，否则启动失败 |

超时必须小于 stale 阈值的原因：解析器要在自己的认领被判成孤儿之前放弃，否则还在正常解析的
worker 会被 reparse 顶替，同一份文件解析两遍（TextIn 计两次费）。只检查当前选用的解析器。

markitdown 依赖 optional extra：`uv sync --extra documents`。

## 已知留白（与 files 模块一致）

- BackgroundTasks 为进程内执行：进程重启会令文档停留在 `parsing`，超过
  `DOCUMENT__PARSING_STALE_SECONDS` 后可用 reparse 端点恢复；
  多副本部署应将 `process_document` 迁移到 Celery（service 方法可直接复用）
- `DOCUMENT__MAX_PARSE_BYTES` 不限制转换过程占用的内存：markitdown 会解开压缩包，并且一次
  交回整份文本，服务拿到之后才量得出大小。转换中的内存只有 `DOCUMENT__MARKITDOWN_TIMEOUT` 兜底
