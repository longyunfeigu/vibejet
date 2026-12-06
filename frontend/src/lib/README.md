# src/lib — 跨域基础设施

被 features / routes / components 复用的客户端基础设施模块（无 UI、无业务规则）。

| 文件 | 职责 | 对外导出 |
|------|------|---------|
| `utils.ts` | className 合并工具 | `cn(...inputs)`（clsx + tailwind-merge） |
| `apiClient.ts` | 统一 HTTP 客户端（注入 Bearer + 401 单飞刷新） | `apiClient`（axios 实例，`baseURL = ${VITE_API_URL}/api/v1`，`withCredentials`，`allowAbsoluteUrls: false`） |
| `authStore.ts` | 客户端会话存储（token 持久化 + 变更订阅，`useSyncExternalStore` 兼容） | `type Session`、`getSession`、`setSession`、`renewSession`、`clearSession`、`getLoginSerial`、`subscribe` |
| `queryClient.ts` | 全局共享的 React Query 客户端单例 | `queryClient` |
| `tokenPair.ts` | 后端 token 信封形状的唯一声明 + 到 `Session` 的映射（apiClient 刷新与 auth feature 共用） | `type TokenPairResponse`、`toSession(d)` |

## 约定

- `apiClient` 的 `baseURL`：`VITE_API_URL` 留空时为相对路径 `/api/v1`，经 Vite dev 代理转发到后端避免 CORS；设为绝对地址时直连后端。
- `apiClient` 只和自己的后端说话：传进来的 url 一律当成 `baseURL` 下的路径（`allowAbsoluteUrls: false`），绝对地址和 `//host/…` 不会把 Bearer 带到别的源。访问别的源（如预签名上传地址）直接用 `fetch`。
- `apiClient` 响应拦截器在受保护端点首次 401 时用 `refresh_token` 静默刷新一次并重放原请求；并发 401 共享同一次刷新（单飞），刷新走裸 `fetch` 避免拦截器递归；refresh token 被后端拒绝（401/403）时调 `clearSession`，其余刷新失败保留会话。发 token 的端点（`/auth/login`、`/auth/register`、`/auth/refresh`、`/auth/google`、`/auth/oauth/{provider}`）按整段路径认，它们自己的 401 不触发刷新。
- 请求只以发出它的那次登录的身份重放：发请求时记下 `getLoginSerial()`，401 回来时序号变了（期间登出又登录过，可能换了账号）就原样抛出，不重放、不刷新、不动新会话。同一次登录里 token 被刷新不算换登录，照常用新 token 重放。
- `authStore` 的快照引用仅在 `setSession` / `renewSession` / `clearSession` 时变更，满足 `useSyncExternalStore` 对稳定引用的要求；会话持久化在 `localStorage('vibejet.session')`。`clearSession` 会连带 `queryClient.clear()`，避免换用户后旧缓存被命中。
- 登录一律用 `setSession`（登录序号加一）；`renewSession` 只给 `apiClient` 的刷新用（换 token，不算新登录）。登录序号只在内存里，页面刷新后从 0 开始。
- `queryClient` 为单例：`main.tsx` 用它挂 `QueryClientProvider`，`authStore.clearSession` 登出时清同一份缓存；不在 `queryClient.ts` 内 import `authStore`（保持 `authStore → queryClient` 单向无环）。
- 这些模块只做技术能力封装，不含业务逻辑；业务用例编排在 `features/<x>/hooks/`。
