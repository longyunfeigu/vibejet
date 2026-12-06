"""
Locale 解析中间件（纯 ASGI 实现）

优先级：?lang=xx > X-Lang > Accept-Language > 默认 'en'。

注意：不使用 BaseHTTPMiddleware。详见 api/middleware/__init__.py。
"""

from __future__ import annotations

from urllib.parse import parse_qs

from starlette.types import ASGIApp, Receive, Scope, Send

from core.i18n import set_locale


def _ranked_tags(al: str) -> list[str]:
    """Parse Accept-Language with q weights: the tags the client accepts, best first.

    Tags of equal weight keep the order they were written in; ``q=0`` means "not acceptable"
    and is left out.

    Examples:
      'zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7' -> ['zh-CN', 'zh', 'en-US', 'en']
      'zh-CN;q=0,en' -> ['en']
    """
    items = []
    for part in al.split(","):
        seg = part.strip().split(";", 1)
        lang = seg[0].strip()
        if not lang:
            continue
        q = 1.0
        if len(seg) == 2 and seg[1].strip().startswith("q="):
            try:
                q = float(seg[1].strip()[2:])
            except ValueError:
                q = 1.0
        if q > 0:
            items.append((lang, q))
    items.sort(key=lambda x: x[1], reverse=True)
    return [lang for lang, _ in items]


def _supported(lang: str) -> str | None:
    """Our locale for a browser tag; None when we have no catalog for that language."""
    tag = lang.replace("_", "-").lower()
    if tag in {"zh-cn", "zh-hans", "zh"}:
        return "zh_Hans"
    if tag == "en" or tag.startswith("en-"):
        return "en"
    return None


def _normalize(lang: str) -> str:
    """Map common browser tags to our locales; anything unsupported falls back to ``en``.

    Never pass the raw tag through: core.i18n caches one translator per locale string,
    so client-controlled values would grow that cache without bound.
    """
    return _supported(lang or "en") or "en"


def _get_header(scope: Scope, name: str) -> str:
    name_lower = name.lower().encode("latin-1")
    headers: list[tuple[bytes, bytes]] = scope.get("headers", [])
    for key, value in headers:
        if key == name_lower:
            return value.decode("latin-1")
    return ""


def _get_query_param(scope: Scope, name: str) -> str:
    qs: bytes = scope.get("query_string", b"")
    if not qs:
        return ""
    parsed = parse_qs(qs.decode("latin-1"))
    values = parsed.get(name)
    return values[0] if values else ""


class LocaleMiddleware:
    """Parse locale from query/header and set into context (纯 ASGI)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        lang = _get_query_param(scope, "lang") or _get_header(scope, "X-Lang")
        if lang:
            locale = _normalize(lang)
        else:
            # 浏览器会列出一串语言：按客户端的偏好顺序取第一个我们有翻译的，而不是只看排第一的
            # （'zh-TW,zh;q=0.9,en;q=0.8' 应该给中文，不该因为没有 zh-TW 就直接退到英文）
            ranked = _ranked_tags(_get_header(scope, "Accept-Language"))
            lang = ranked[0] if ranked else "en"
            locale = next((found for found in map(_supported, ranked) if found), "en")

        set_locale(locale)

        # 同时写入 scope.state，保留 request.state.locale 的访问语义
        state = scope.setdefault("state", {})
        state["locale"] = lang

        await self.app(scope, receive, send)
