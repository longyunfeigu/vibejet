"""路由参数的共用类型：数据库装不下的值在入口就是 422，不留到驱动报错变成 500。"""

from typing import Annotated

from fastapi import Path, Query
from pydantic import AfterValidator

from application.dto import DB_INT_MAX, DB_INT_MIN


def _no_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("text must not contain the NUL character")
    return value


# 资源 id（路径参数）。范围就是 INTEGER 列装得下的范围：0 和负数查不到东西，照旧是 404
ResourceId = Annotated[int, Path(ge=DB_INT_MIN, le=DB_INT_MAX)]

# 页码。主键是 INTEGER，一张表不会超过 DB_INT_MAX 行，更大的页码不可能有内容；
# 不设上限时 (page - 1) * size 会超出数据库 OFFSET 的范围
PageNumber = Annotated[int, Query(ge=1, le=DB_INT_MAX)]

# 拿去和文本列比较的查询参数（status、kind 这类过滤条件）：PostgreSQL 的文本参数不收空字符
FilterText = Annotated[str, AfterValidator(_no_nul)]
