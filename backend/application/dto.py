"""
数据传输对象（DTO）- 应用层与表现层之间的数据传输
"""

import math
from datetime import datetime, timezone
from typing import Any, ClassVar, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_serializer

from domain.user.oauth_account import is_placeholder_email

# 主键和 INTEGER 列在 PostgreSQL 上是 32 位：范围外的整数要到驱动那里才报错（500），在入口就拒掉
DB_INT_MAX = 2**31 - 1
DB_INT_MIN = -(2**31)

# 落库的 JSON 字段（metadata）最多嵌套多少层对象 / 数组。再深的值存得进去，但响应序列化不出来
# （pydantic 的序列化器实测到 254 层报错），之后每个带这一行的响应都是 500。64 是留足余量的
# 取值（.NET 的 JSON 库默认上限也是 64），不是精确边界；有测试钉住"这么深的值读得回来"
MAX_JSON_DEPTH = 64


class DTOBase(BaseModel):
    """Base DTO: unify datetime serialization to UTC-Z for all subclasses."""

    @model_serializer(mode="wrap")
    def _serialize_model(self, handler):
        data = handler(self)

        def convert(value):
            if isinstance(value, datetime):
                ts = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
                s = ts.astimezone(timezone.utc).isoformat()
                return s.replace("+00:00", "Z")
            if isinstance(value, list):
                return [convert(v) for v in value]
            if isinstance(value, tuple):
                return tuple(convert(v) for v in value)
            if isinstance(value, dict):
                return {k: convert(v) for k, v in value.items()}
            return value

        return convert(data)


def _unstorable(value: Any) -> str | None:
    """``value``（JSON 解码后的任意结构）存不进库、或存进去就读不出来的原因；没有问题返回 None。"""
    pending: list[tuple[Any, int]] = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return "text must be valid Unicode (unpaired surrogate found)"
        elif isinstance(item, float):
            # 只查对象 / 数组里面的数；字段本身是 float 的由该字段自己的范围约束管
            if depth and not math.isfinite(item):
                return "numbers must be finite (NaN and Infinity are not valid JSON)"
        elif isinstance(item, (dict, list, tuple)):
            if depth >= MAX_JSON_DEPTH:
                return f"must not be nested deeper than {MAX_JSON_DEPTH} levels"
            children = [*item.keys(), *item.values()] if isinstance(item, dict) else item
            pending.extend((child, depth + 1) for child in children)
    return None


class RequestDTO(DTOBase):
    """会落库的请求体 DTO 的基类：存不进库的文本在入口就是 422，不留到落库或返回时变成 500。

    - 半个 emoji（落单的 UTF-16 代理项，JSON 里写作 ``"\\ud83d"``）：Python 的 json 解析照收，
      但它编不成 UTF-8。写进 text 列时驱动报错；写进 JSON 列能存下，之后每个带这一行的响应都
      序列化失败（agent-configs 是共享的，一个请求就能让所有人的列表 500）；当 JSON 的键时
      会被悄悄换成乱码返回。字段里任意深度的键和值都查。
    - 空字符（NUL）：PostgreSQL 的 text / varchar 不收。只查字符串字段本身；JSON 字段里的
      NUL 两种库都存得下，不动。
    - JSON 字段里的 NaN / Infinity（Python 的 json 解析照收，不是合法 JSON）：PostgreSQL 的
      json 列不收。
    - JSON 字段嵌套超过 ``MAX_JSON_DEPTH`` 层：存得进去，读不出来（见该常量的说明）。
    """

    # 不落成文本列的字段：密码只做哈希，不查空字符，带空字符的旧密码照样能登录
    unstored_fields: ClassVar[frozenset[str]] = frozenset({"password"})

    @field_validator("*", mode="before")
    @classmethod
    def _reject_unstorable_text(cls, value: Any, info: ValidationInfo) -> Any:
        reason = _unstorable(value)
        if reason is not None:
            raise ValueError(reason)
        nul_checked = isinstance(value, str) and info.field_name not in cls.unstored_fields
        if nul_checked and "\x00" in value:
            raise ValueError("text must not contain the NUL character")
        return value


class DeletedResourceDTO(DTOBase):
    """统一的 DELETE 响应 payload：所有删除端点都返回 ``{id, deleted: true}``。"""

    id: int
    deleted: bool = True


class FileAssetDTO(DTOBase):
    """File asset detail DTO."""

    id: int
    owner_id: Optional[int]
    storage_type: str
    bucket: Optional[str]
    region: Optional[str]
    key: str
    size: int
    etag: Optional[str]
    content_type: Optional[str]
    original_filename: Optional[str]
    kind: Optional[str]
    is_public: bool
    metadata: dict[str, Any] = Field(default_factory=dict)
    url: Optional[str]
    status: str
    created_at: datetime
    updated_at: datetime
    deleted_at: Optional[datetime]

    model_config = ConfigDict(from_attributes=True)


class FileAssetSummaryDTO(DTOBase):
    """Reduced file asset payload for lightweight responses."""

    id: int
    key: str
    status: str
    original_filename: Optional[str]
    content_type: Optional[str]
    etag: Optional[str]
    size: int
    url: Optional[str]


class PresignUploadRequestDTO(RequestDTO):
    """Input payload for requesting a presigned upload."""

    filename: str
    mime_type: Optional[str] = Field(default=None, alias="mime_type", max_length=100)
    size_bytes: int = Field(ge=0, alias="size_bytes")
    kind: str = Field(default="uploads", max_length=50)
    method: Literal["PUT", "POST"] = Field(default="PUT")
    expires_in: int = Field(default=600, ge=60, le=3600)


class CompleteUploadRequestDTO(RequestDTO):
    """Payload for confirming a presigned upload."""

    id: Optional[int] = Field(default=None, ge=DB_INT_MIN, le=DB_INT_MAX)
    key: Optional[str] = None

    @field_validator("id", "key")
    def _strip_empty(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("key")
    def _normalize_key(cls, value):
        if value:
            return value.lstrip("/")
        return value

    def ensure_identifier(self) -> None:
        if self.id is None and not self.key:
            raise ValueError("id 或 key 必须提供一个")


class FileAccessURLRequestDTO(DTOBase):
    """Payload for generating access URLs."""

    expires_in: int = Field(default=600, ge=60, le=3600)
    filename: Optional[str] = None


class PresignUploadDetailDTO(DTOBase):
    """Presigned request information returned to clients."""

    url: str
    method: str
    headers: dict[str, str] = Field(default_factory=dict)
    fields: dict[str, str] = Field(default_factory=dict)
    expires_in: int


class PresignUploadResponseDTO(DTOBase):
    """Response payload for presigned upload preparation."""

    file: FileAssetSummaryDTO
    upload: PresignUploadDetailDTO


class StorageUploadResponseDTO(DTOBase):
    """Response payload after direct upload completes via API relay."""

    key: str
    etag: Optional[str]
    size: int
    content_type: Optional[str]
    url: Optional[str]
    file_id: int
    file_status: str


# ── Auth / User DTOs ────────────────────────────────────────────────


class RegisterRequestDTO(RequestDTO):
    """Input for user registration."""

    username: str = Field(min_length=3, max_length=50, pattern=r"^[a-zA-Z0-9_.-]+$")
    email: str = Field(max_length=255, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(min_length=8, max_length=128)
    full_name: Optional[str] = Field(default=None, max_length=100)

    @field_validator("email")
    @classmethod
    def _email_is_not_a_placeholder(cls, value: str) -> str:
        if is_placeholder_email(value):
            raise ValueError("addresses at '<name>.local' are reserved, use another email")
        return value


class LoginRequestDTO(RequestDTO):
    """Input for login. `username` accepts username or email."""

    username: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1, max_length=128)


class GoogleLoginRequestDTO(DTOBase):
    """Input for Google login: the OAuth authorization code from the popup auth-code flow."""

    code: str = Field(min_length=1, max_length=8192)


class OAuthLoginRequestDTO(DTOBase):
    """Input for federated OAuth login (Feishu/Lark): authorization code from the redirect flow."""

    code: str = Field(min_length=1, max_length=8192)


class RefreshRequestDTO(DTOBase):
    """Input for refreshing an access token."""

    refresh_token: str = Field(min_length=1)


class TokenPairDTO(DTOBase):
    """Issued token pair."""

    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = 0


class UserDTO(DTOBase):
    """Public user payload (never exposes the password hash)."""

    id: int
    username: str
    email: str
    full_name: Optional[str] = None
    is_active: bool = True
    is_superuser: bool = False
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


# ── Agent / Conversation DTOs ────────────────────────────────────────


class CreateConversationDTO(RequestDTO):
    """Input for creating a new conversation."""

    title: str = Field(max_length=255)
    system_prompt: Optional[str] = None
    model: Optional[str] = Field(default=None, max_length=100)
    metadata: dict[str, Any] = Field(default_factory=dict)


class UpdateConversationDTO(RequestDTO):
    """Input for updating a conversation."""

    title: Optional[str] = Field(default=None, max_length=255)
    system_prompt: Optional[str] = None
    model: Optional[str] = Field(default=None, max_length=100)


class ConversationDTO(DTOBase):
    """Conversation detail DTO."""

    id: int
    title: str
    system_prompt: Optional[str]
    model: Optional[str]
    status: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime
    deleted_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class MessageDTO_Agent(DTOBase):
    """Message DTO for conversation history."""

    id: int
    conversation_id: int
    role: str
    content: str
    run_id: Optional[int] = None
    token_count: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# Run 上存的 error_message 是排障用的原文：上游 LLM 的报错可能带内部网关地址、账号 ID，
# 落库失败的异常文本可能带 SQL。原文只留在库和日志里；接口只原样返回应用自己写的固定文案
# （客户端断连），其余一律换成 RUN_FAILED_MESSAGE
RUN_CANCELLED_BY_CLIENT = "stream cancelled by client"
RUN_FAILED_MESSAGE = "run failed, see server logs"


class RunDTO(DTOBase):
    """Run tracking DTO."""

    id: int
    conversation_id: int
    status: str
    model: Optional[str]
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    error_message: Optional[str] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)

    @field_validator("error_message")
    @classmethod
    def _hide_stored_error_text(cls, value: Optional[str]) -> Optional[str]:
        if value is None or value == RUN_CANCELLED_BY_CLIENT:
            return value
        return RUN_FAILED_MESSAGE


class ChatRequestDTO(RequestDTO):
    """Input for sending a chat message."""

    # 上限防误传超大文本直通 LLM（token 成本）与 DB；32k 字符 ≈ 8k-10k token
    message: str = Field(min_length=1, max_length=32_000)
    model: Optional[str] = Field(default=None, max_length=100)
    temperature: Optional[float] = Field(default=None, ge=0, le=2)
    max_tokens: Optional[int] = Field(default=None, ge=1)
    stream: bool = True


class CreateAgentConfigDTO(RequestDTO):
    """Input for creating an agent configuration."""

    name: str = Field(max_length=100)
    system_prompt: Optional[str] = None
    model: Optional[str] = Field(default=None, max_length=100)
    temperature: Optional[float] = Field(default=None, ge=0, le=2)
    max_tokens: Optional[int] = Field(default=None, ge=1, le=DB_INT_MAX)
    metadata: dict[str, Any] = Field(default_factory=dict)


class UpdateAgentConfigDTO(RequestDTO):
    """Input for updating an agent configuration."""

    name: Optional[str] = Field(default=None, max_length=100)
    system_prompt: Optional[str] = None
    model: Optional[str] = Field(default=None, max_length=100)
    temperature: Optional[float] = Field(default=None, ge=0, le=2)
    max_tokens: Optional[int] = Field(default=None, ge=1, le=DB_INT_MAX)
    metadata: Optional[dict[str, Any]] = None


class AgentConfigDTO(DTOBase):
    """Agent configuration DTO."""

    id: int
    name: str
    system_prompt: Optional[str]
    model: Optional[str]
    temperature: Optional[float]
    max_tokens: Optional[int]
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


# ── Document DTOs ──────────────────────────────────────────────────


class CreateDocumentDTO(RequestDTO):
    """Input for creating a document from an uploaded file asset."""

    file_asset_id: int = Field(ge=1, le=DB_INT_MAX)
    title: Optional[str] = Field(default=None, max_length=255)


class DocumentDTO(DTOBase):
    """Document detail DTO（不含 Markdown 正文，正文走 content 端点）。"""

    id: int
    owner_id: Optional[int]
    file_asset_id: int
    title: Optional[str]
    source_filename: Optional[str]
    content_type: Optional[str]
    parser: Optional[str]
    status: str
    error_code: Optional[str]
    error_message: Optional[str]
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class DocumentContentDTO(DTOBase):
    """Parsed document content (canonical Markdown)."""

    id: int
    status: str
    parser: Optional[str]
    markdown: str
