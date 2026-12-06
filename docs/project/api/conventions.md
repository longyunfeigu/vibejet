# API Conventions

This file is the current baseline for reusable REST API behavior in the
`vibejet` foundation library. Module-specific downstream product contracts
should live in downstream application repositories or archived examples, not in
this base library.

## 版本与前缀

- 业务端点统一挂载在 `/api/v1` 前缀下（`backend/main.py` `include_router(..., prefix="/api/v1")`）。
- 健康检查 / metrics 不带 `/api/v1` 前缀（`/health/*`、`/metrics`）。

## 统一响应信封

所有业务响应走统一信封（`backend/core/response.py`）：

```json
{
  "code": 0,
  "message": "Success",
  "data": { "...": "业务数据" },
  "error": null
}
```

- `code`：`shared.codes.BusinessCode`（成功为 `0`）。
- 成功用 `success_response(data, message)`；分页用 `paginated_response(items,total,page,size)` → `data` 为 `{items,total,page,size,pages}`。
- **业务数据始终在 `data` 内**（如 `body.data.user.*`），不要把字段提到顶层。
- **DELETE 统一 payload**：所有删除端点（含软删除）成功时 `data = { "id": <id>, "deleted": true }`
  （`DeletedResourceDTO`），不回传被删资源本体；需要删除后状态时再 GET。

## 错误响应

错误经全局异常处理器统一渲染（`backend/core/exceptions.py`）：

```json
{
  "code": 30001,
  "message": "...(i18n)",
  "data": null,
  "error": { "type": "...", "message_key": "...", "field": null, "request_id": "...", "locale": "..." }
}
```

- `error` 是对象，不是字符串；判别错误用 `error.message_key` 或 `code`，不要断言 `body.error == "字符串"`。
- 业务码 → HTTP / gRPC 状态的唯一登记处是 `backend/shared/codes/__init__.py` 的 `TRANSPORT_STATUS`
  （HTTP 处理器与 gRPC 拦截器都从这里取；新增业务码漏登记由 `tests/test_error_status_mapping.py` 拦下）。
  分类口径：参数错误→400/422；not-found 类→404；已存在→409；直传对象尚未上传（`FILE_NOT_UPLOADED (20005)`）、
  资产已确认/已删除后再要上传链接（`FILE_UPLOAD_CLOSED (20006)`）→ 409 + `FAILED_PRECONDITION`；状态前置条件不满足（未就绪/处理中等）→400 + `FAILED_PRECONDITION`；
  上游 LLM 故障→502、超时→504；依赖能力未配置（LLM、某个 OAuth provider、文档解析器）→
  `SERVICE_UNAVAILABLE (40003)` / 503（message 不含配置项名，原因只进服务端日志）。
- 401 响应附带 `WWW-Authenticate: Bearer` 头。
- 路由层自己产生的 404（没有这个路径）和 405（方法不对，带 `Allow` 头）也是这个信封
  （`error.type = "HTTPError"`，`code` 分别是 `NOT_FOUND` 和 `BUSINESS_ERROR`），不是 FastAPI 默认的 `{"detail": ...}`。
- 没人处理的异常 → 500，同样是这个信封（`SYSTEM_ERROR`），和其他响应一样带 `X-Request-ID` 与 CORS 头
  （在中间件栈里面生成，见 `UnhandledExceptionMiddleware`；所以 `register_exception_handlers(app)` 要在
  `add_middleware` 之前调用）。`DEBUG=true` 时 `error.details` 里带 traceback。
- `X-Request-ID`：每个响应都带，`error.request_id` 与它一致。客户端传来的值是 1–128 个可见 ASCII 字符就沿用，
  否则换成服务端生成的 UUID（不因此拒绝请求）。
- **下面这些数据库装不下的输入在入口就是 422**，不留到驱动报错变成 500
  （这是一份已覆盖的清单，不是"任何输入都不会 500"的保证）：
  - 整数（主键和 INTEGER 列在 PostgreSQL 上是 32 位）：路径里的资源 id、`file_asset_id` 过滤参数、
    `/storage/complete` 的 `id` 限定在 −2³¹ … 2³¹−1；`page`、`skip`、请求体里的 `file_asset_id`、
    agent-config 的 `max_tokens` 上限为 2³¹−1（下限照旧）。超出范围的 id 是 422 而不是 404；
    范围内查不到的 id（含 0 和负数）仍是 404。聊天请求的 `max_tokens` 不落库，不设上限。
    路由参数用 `backend/api/utils/params.py` 的 `ResourceId` / `PageNumber`。
  - 文本：会落库的请求体继承 `RequestDTO`（`backend/application/dto.py`）——任何字段里出现不成对的代理字符
    （"半个 emoji"，含 `metadata` 的键和各层值）、或字符串字段里出现空字符（U+0000）→ 422。
    密码字段不查空字符（只做哈希，不落成文本；半个 emoji 照样拒绝）；`metadata` 值里的空字符 JSON 列存得下，也不查。
    拿去和文本列比较的查询参数（`status`、`kind`）用 `FilterText`，含空字符 → 422。
  - 落库的 JSON 字段（`metadata`）：对象 / 数组最多嵌套 64 层（`MAX_JSON_DEPTH`；再深存得进去，
    但带这一行的响应序列化不出来），里面不能有 NaN / Infinity（PostgreSQL 的 json 列不收）→ 422。
  - 这些检查只拦新请求。库里已经有的半个 emoji / 超深 `metadata` 行不会被修复，带它的响应仍是 500，要清数据。

## 鉴权与归属

- 登录：JWT Bearer（`backend/api/dependencies.py` 的 `get_current_user` → `UserDTO(id, is_superuser, ...)`），
  业务路由统一挂 router 级认证闸门；未认证 → `UNAUTHORIZED (30001)` / 401。
- **Ownership（default-deny，已强制）**：conversations / chat / files / storage / documents 的资源端点
  只作用于当前用户的资源——创建时写 `owner_id=当前用户`；列表强制 owner 过滤（无"查看全部"参数）；
  详情/变更在 application service 里加载后用领域方法 `belongs_to(owner_id)` 断言。
- **越权响应 = 404**：非 owner 访问与资源不存在同响应（同业务码、同 message_key），不泄露资源存在性。
  `owner_id` 为 NULL 的遗留行视为孤儿，对所有用户不可见。superuser 无越权通道（未来 RBAC epic 再设计）。
- **模式约定**：route-facing 服务方法的 `owner_id` 是**必填**关键字参数（fail-closed，漏传即 TypeError）；
  路由只负责传 `current_user.id`；后台 worker/清理任务不经过归属断言（无"当前用户"语义）。
  下游新增业务端点照此模式实现。
- **已知例外**：`/agent-configs` 是共享配置资源，无 owner 语义，目前任何登录用户可读写；
  多用户产品接入前需按产品需求补角色/租户边界（agent_configs 为共享配置资源，基础库不引入 owner 语义）。

## 分页 / 幂等

- 分页查询参数：`page`（≥1）、`size`（默认 `DEFAULT_PAGE_SIZE=20`，上限 `MAX_PAGE_SIZE=100`）。
- 幂等：基座提供 `IdempotencyService`（Redis / Noop），路由经 `idempotency_for(scope)` 取 `IdempotencyContext`。
  通用语义：`Idempotency-Key` 按**认证用户 id** 隔离（不同用户同 key 互不影响；换 token 重试仍是同一 subject），
  因此幂等端点必须认证；被保护操作失败时释放执行锁，同 key 重试会重新执行并拿到真实错误。
  同一用户同 key 的并发请求里，被保护操作至多成功执行一次（拿到执行锁后会再读一次已存结果，读到就回放）；
  前提是操作在执行锁 TTL（`idempotency.lock_ttl_seconds`，默认 30s）内完成、幂等 store 可用——store 故障时放行执行、不去重。
  Endpoint-specific idempotency semantics belong in that endpoint's API contract.

## 模块索引

- [auth.md](auth.md) — 注册 / 登录 / 当前用户 / OAuth
- [conversations.md](conversations.md) — 会话 CRUD、消息/Run 查询、chat（SSE）
- [documents.md](documents.md) — 文档创建 / 解析 / 内容获取
- [files.md](files.md) — 文件列表 / 详情 / 签名 URL / 删除、storage 上传与确认
