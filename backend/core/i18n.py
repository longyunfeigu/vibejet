from __future__ import annotations

import gettext
import io
from contextvars import ContextVar
from pathlib import Path

from core.logging_config import get_logger

_current_locale: ContextVar[str] = ContextVar("current_locale", default="en")
_translators: dict[str, gettext.NullTranslations] = {}
# structlog：支持 kwargs 结构化字段（stdlib logging.warning 传 kwargs 会 TypeError）
_logger = get_logger(__name__)


def set_locale(locale: str) -> None:
    """Set current request locale (fallback to 'en')."""
    _current_locale.set(locale or "en")


def get_locale() -> str:
    """Get current request locale (default 'en')."""
    return _current_locale.get()


def _get_translator(locale: str) -> gettext.NullTranslations:
    tr = _translators.get(locale)
    if tr is not None:
        return tr
    localedir = Path(__file__).resolve().parent.parent / "locales"
    try:
        tr = gettext.translation(
            domain="messages",
            localedir=str(localedir),
            languages=[locale],
            fallback=True,
        )
        # 没找到编译好的 .mo 时 gettext 给的就是一个空的 NullTranslations
        if type(tr) is gettext.NullTranslations:
            tr = _load_source_catalog(localedir, locale) or tr
    except Exception as exc:
        # 翻译目录损坏/不可读等：降级为原文，但要留痕，不能静默
        _logger.warning("i18n_translation_load_failed", locale=locale, error=str(exc))
        tr = gettext.NullTranslations()
    _translators[locale] = tr
    return tr


def _load_source_catalog(localedir: Path, locale: str) -> gettext.NullTranslations | None:
    """没有 .mo 时直接读 .po 源文件；连 .po 也没有返回 None。

    *.mo 不进 git：Docker 镜像构建时编译，新克隆的仓库和 CI 没人跑 ``pybabel compile``。
    那里 gettext 只会原样返回 msgid，"validation.failed" 这样的 key 就直接显示给了用户。
    """
    po_file = localedir / locale / "LC_MESSAGES" / "messages.po"
    if not po_file.is_file():
        return None
    # Babel 是运行时依赖（pybabel compile 用的就是它）；只在这条少见的路径上才导入
    from babel.messages.mofile import write_mo
    from babel.messages.pofile import read_po

    with po_file.open("rb") as source:
        catalog = read_po(source)
    compiled = io.BytesIO()
    write_mo(compiled, catalog)
    compiled.seek(0)
    _logger.info("i18n_catalog_not_compiled", locale=locale, source=str(po_file))
    return gettext.GNUTranslations(compiled)


def t(msgid: str, **params) -> str:
    """Translate msgid using current locale and format with params.

    If the locale has no catalog at all (neither .mo nor .po) or the key is not in it,
    returns msgid itself.
    """
    text = _get_translator(get_locale()).gettext(msgid)
    if not params:
        return text
    try:
        return text.format(**params)
    except Exception as exc:
        # Log and fallback to untranslated text to avoid breaking UX
        _logger.warning(
            "i18n_format_failed", msgid=msgid, params=list(params.keys()), error=str(exc)
        )
        return text
