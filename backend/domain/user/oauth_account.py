"""Domain entity for a federated identity linked to a user (e.g. Google)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from domain.common.entity import BaseEntity
from domain.common.exceptions import DomainValidationException


@dataclass
class OAuthAccount(BaseEntity[int]):
    """A federated login identity belonging to a user.

    ``provider`` + ``provider_sub`` together uniquely identify an external
    identity (e.g. provider="google", provider_sub=Google 的稳定 user id)。
    """

    user_id: int = 0
    provider: str = ""
    provider_sub: str = ""
    email: Optional[str] = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.provider or not self.provider.strip():
            raise DomainValidationException("provider is required", field="provider")
        if not self.provider_sub or not self.provider_sub.strip():
            raise DomainValidationException("provider_sub is required", field="provider_sub")


def placeholder_email(provider: str, provider_sub: str) -> str:
    """联合登录没带回可信邮箱时，``users.email`` 里填的占位邮箱（该列非空且唯一）。"""
    return f"{provider_sub}@{provider}.local"


def is_placeholder_email(email: str) -> bool:
    """这个邮箱是不是落在占位邮箱的命名空间里：``<任意>@<一段>.local``，不分大小写。

    这块命名空间只留给 ``placeholder_email``，用户自己填的邮箱不能进来：否则任何人都能抢先把
    ``<sub>@feishu.local`` 注册掉，那个飞书身份第一次登录时建号就撞邮箱唯一索引，永远登不进来。
    """
    label, _, tld = email.rpartition("@")[2].lower().rpartition(".")
    return tld == "local" and bool(label) and "." not in label
