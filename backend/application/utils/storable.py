"""把外部产出的文本 / JSON 清成数据库存得下、之后也读得回的样子。

请求体里的同类内容在入口直接拒绝（422，规则见 ``application.dto.RequestDTO``）：发请求的人
可以改了重发。解析器的产出没有人能改，所以这里清理而不拒绝，去掉的都是本来就不是文字的东西。
"""

from __future__ import annotations

import math
from typing import Any

from application.dto import MAX_JSON_DEPTH


def _valid_unicode(text: str) -> str:
    """落单的 UTF-16 代理项（半个 emoji）换成 U+FFFD；其余原样。"""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        # 经 UTF-16 走一遍：紧挨着的一对代理项合回一个字符，落单的才换成 U+FFFD
        return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return text


def storable_text(text: str) -> str:
    """要写进 text 列的文本：半个 emoji 换成 U+FFFD，空字符（PostgreSQL 的 text 不收）删掉。"""
    return _valid_unicode(text).replace("\x00", "")


def storable_json(value: Any, _depth: int = 0) -> Any:
    """要写进 JSON 列的结构：每个字符串（键也算）里的半个 emoji 换成 U+FFFD，NaN / Infinity 和
    嵌套超过 ``MAX_JSON_DEPTH`` 层的部分换成 None。字符串里的空字符两种库的 JSON 列都存得下，
    不动。清完的值满足 ``RequestDTO`` 对落库 JSON 的全部要求。
    """
    if isinstance(value, str):
        return _valid_unicode(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (dict, list, tuple)):
        if _depth >= MAX_JSON_DEPTH:
            return None
        if isinstance(value, dict):
            return {
                storable_json(key, _depth + 1): storable_json(item, _depth + 1)
                for key, item in value.items()
            }
        return [storable_json(item, _depth + 1) for item in value]
    return value
