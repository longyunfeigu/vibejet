# 数据模型 · 认证（users / oauth_accounts）

> 由 Google 登录特性引入 `oauth_accounts` 表并放开 `users.hashed_password` 非空约束时补写。
> 迁移：init `0001`（`20260704_0001_init.py`，squash 后唯一迁移，users / oauth_accounts 均含其中）。

## users（认证主体）

| 列 | 类型 | 约束 | 说明 |
|---|---|---|---|
| id | int | PK | |
| username | varchar(50) | 唯一索引 `ix_users_username` | |
| email | varchar(255) | 唯一索引 `ix_users_email` | |
| hashed_password | varchar(255) | **可空** | 联合登录(Google)用户无本地密码时为 NULL |
| full_name | varchar(100) | 可空 | 显示名 |
| is_active | bool | 默认 true | |
| is_superuser | bool | 默认 false | |
| created_at / updated_at | timestamptz | | |
| deleted_at | timestamptz | 可空 | 软删除 |

要点：`hashed_password` 可空（联合登录用户无本地密码）。密码登录路径对空哈希用户视作凭据错误（不报 500）。

## oauth_accounts（联合登录身份）

一个用户可绑定多个外部身份（1 user ↔ N identities）。

| 列 | 类型 | 约束 | 说明 |
|---|---|---|---|
| id | int | PK | |
| user_id | int | FK→users.id `ON DELETE CASCADE`，索引 `ix_oauth_user_id` | 所属用户 |
| provider | varchar(32) | | 身份提供方：`google` / `feishu` / `lark`（飞书与 Lark 分属不同开放平台，独立 app，故各占一个 provider） |
| provider_sub | varchar(255) | | 提供方稳定唯一标识：Google 的 `sub`；飞书/Lark 的 `union_id`（缺失回退 `open_id`） |
| email | varchar(255) | 可空 | 提供方返回邮箱（参考用，非真相源）；飞书/Lark 存 `enterprise_email`（无则空） |
| created_at | timestamptz | | |

- **唯一约束** `uq_oauth_provider_sub (provider, provider_sub)`：同一外部身份只能绑一次，兜底并发链接竞争。
- 查询：`get_by_oauth(provider, sub)` 经此表 join 到 users。

## 链接策略（写入规则）

所有联合登录共用一段编排 `_complete_oauth_login(provider, identity)`：按 `(provider, sub)` 命中 → 该用户；否则当
`email_verified=true` 且邮箱命中已有用户 → 新建 oauth_accounts 链接；都不命中 → 新建无密码 user + 链接。**未验证邮箱不得自动链接到已有账号，也不得写入 `users.email`**——create 分支只接受 verified 邮箱，否则合成占位邮箱（同无邮箱路径）。否则攻击者可用未验证邮箱先建号占据 `users.email`，等真正的邮箱主人后续以 verified 身份登录时被自动链接到攻击者账号（预注册接管）；撞 email 唯一约束的 409 还会泄露邮箱注册状态。

**链接到已有账号时，作废那个账号的密码。** 注册接口不验证邮箱归属，所以"邮箱命中的已有账号"可能是别人拿这个邮箱
抢先注册的，密码在对方手里。verified 身份链接到一个有密码的账号时，`users.hashed_password` 置空
（日志事件 `password_cleared_on_oauth_link`），之后这个账号只能用联合登录进。

- 代价：自己用邮箱 + 密码注册、后来又用同一邮箱的 Google / 飞书登录的用户，密码同样被作废。
  系统分不清"本人注册"和"别人抢注"，所以一律作废；目前也没有重新设置密码的接口。
- 还没堵上的部分：**链接之前签发的令牌仍然有效**。令牌是无状态 JWT，`users` 表里没有可以拿来和令牌比对的列。
  抢注者如果在链接之前登录过，手里的 access token 在过期前（默认 30 分钟）照常可用；refresh token 每刷新一次
  就换来一对新令牌，只要在有效期内（默认 7 天）刷新一次，就能一直续下去。堵上它要改表
  （例如加 `users.sessions_valid_after`，校验令牌时和令牌的签发时间比对），或者引入服务端的令牌黑名单。
  这个缺口由 `tests/test_property_auth_api_invariants.py::test_a_session_opened_before_the_link_does_not_survive_it` 钉着。
- 只在链接发生的那一刻作废：此前已经链接过、密码还在的账号不会被回头清理。

各 provider 的 `email` / `email_verified` 来源：
- **Google**：id_token 的 `email` + `email_verified`（Google 总有邮箱）。
- **飞书 / Lark**：仅把 `enterprise_email`（管理员分配、组织管控，可信）作为 email 并视作 `email_verified=true`；
  用户自填的 `email` 字段**不参与链接**（不可信）。无 `enterprise_email` 时 `email=None, email_verified=False`，
  create 分支合成占位邮箱 `{union_id}@{provider}.local`（满足 `users.email` 非空+唯一）。
  **无 schema 变更**：复用既有 `users` / `oauth_accounts`（迁移仍为 init `0001`）。

**占位邮箱的命名空间不对用户开放。** `<任意>@<一段>.local`（不分大小写，如 `x@feishu.local`、`x@corp.local`）
只由 `placeholder_email()` 生成（`backend/domain/user/oauth_account.py`）；注册接口拒收落在这里面的邮箱（422）。
否则任何人都能抢先把 `{union_id}@feishu.local` 注册掉，那个飞书身份第一次登录建号时撞邮箱唯一索引（409），
永远登不进来。多段的 `.local` 域名（`x@mail.corp.local`）不在其中，照常可以注册。
这条检查只拦新注册：库里已有的这类邮箱不会被清理，照常可以登录。
