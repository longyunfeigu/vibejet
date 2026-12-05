"""
数据库配置和连接管理
"""

import asyncio
import os
import time
from pathlib import Path
from typing import Any, AsyncGenerator, Callable

from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.exc import InvalidatePoolError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from alembic import command
from alembic.config import Config
from core.config import settings
from core.logging_config import get_logger
from infrastructure.models import Base

_pool_logger = get_logger("infrastructure.database.pool")


# 创建异步引擎
def _build_async_url(database_url: str) -> str:
    """确保数据库URL使用异步驱动"""
    url = make_url(database_url)
    drivername = url.drivername

    if "+" in drivername:
        return database_url

    driver_map = {
        "postgresql": "postgresql+asyncpg",
        "postgres": "postgresql+asyncpg",
        "mysql": "mysql+aiomysql",
        "sqlite": "sqlite+aiosqlite",
    }

    if drivername not in driver_map:
        raise ValueError(
            f"不支持的数据库驱动: {drivername}. 请使用 async 驱动或更新数据库连接字符串"
        )

    async_driver = driver_map[drivername]
    return str(url.set(drivername=async_driver))


def _uses_idle_pre_ping(async_url: str) -> bool:
    """探活是否走 _install_idle_pre_ping（只探闲置过的连接），而不是 SQLAlchemy 自带的每次都探。"""
    db = settings.database
    return (
        not make_url(async_url).drivername.startswith("sqlite")
        and db.pool_pre_ping
        and db.pool_pre_ping_idle_seconds > 0
    )


def _engine_kwargs(async_url: str) -> dict[str, Any]:
    """构造引擎参数：池配置只对网络型数据库下发。

    SQLite（本地文件/内存，dev/test 路径）保持 SQLAlchemy 默认池行为——
    pre_ping/recycle/池容量对本地文件库没有意义。
    """
    kwargs: dict[str, Any] = {"echo": settings.DEBUG, "future": True}
    if not make_url(async_url).drivername.startswith("sqlite"):
        db = settings.database
        kwargs.update(
            pool_pre_ping=db.pool_pre_ping and not _uses_idle_pre_ping(async_url),
            pool_recycle=db.pool_recycle,
            pool_size=db.pool_size,
            max_overflow=db.max_overflow,
            pool_timeout=db.pool_timeout,
        )
    return kwargs


_CHECKED_IN_AT = "checked_in_at"


def _install_idle_pre_ping(
    target: AsyncEngine, idle_seconds: float, *, clock: Callable[[], float] = time.time
) -> None:
    """取出连接时探活，但只探在池里闲置超过 idle_seconds 的连接。

    SQLAlchemy 自带的 pool_pre_ping 每次取出都探，asyncpg 上一次探活是三次往返
    （BEGIN、空语句、ROLLBACK）；一个带鉴权的读接口取两次连接，就多出六次往返。
    探活要防的是空闲超时和故障切换留下的死连接。刚还回来的连接不会是前者，所以空闲断链
    仍然对调用方不可见。后者有代价：数据库重启/切换后，拿到热连接的请求会失败，直到
    SQLAlchemy 检测到第一个断连、把整池作废为止——顺序请求下实测丢 1 个，并发时在那之前
    已经拿到死连接的请求都会失败（上限是池里的连接数）；每次都探则是 0 个。不接受这个
    代价就把 DATABASE__POOL_PRE_PING_IDLE_SECONDS 设为 0。
    例外：SQLAlchemy 用时间戳的 `<` 判断要不要整池作废，上次作废时在同一时钟刻度里新建的
    那条连接再断时不触发整池作废，要等下一条连接断（自带 pre_ping 走同一段代码；
    tests/test_property_chat_db_bugs.py 的同刻度反例复现了它）。

    用墙上时钟（与 SQLAlchemy 自己判断 pool_recycle 的时钟一致）：单调时钟在机器休眠期间
    不走，唤醒后的死连接会被误判成刚用过。

    checkout/checkin 是每请求各两次的最热路径：监听里只有一次时钟读取和一次字典读写，
    不要往里加日志。
    """
    sync_engine = target.sync_engine
    dialect = sync_engine.dialect

    @event.listens_for(sync_engine, "checkin")
    def _stamp_checkin(dbapi_connection, connection_record) -> None:
        connection_record.info[_CHECKED_IN_AT] = clock()

    @event.listens_for(sync_engine, "checkout")
    def _ping_if_idle(dbapi_connection, connection_record, connection_proxy) -> None:
        checked_in_at = connection_record.info.get(_CHECKED_IN_AT)
        # 没有时间戳 = 刚建好还没还过池的新连接，不用探
        if checked_in_at is None or clock() - checked_in_at < idle_seconds:
            return
        try:
            alive = dialect.do_ping(dbapi_connection)
        except dialect.loaded_dbapi.Error as err:
            if not dialect.is_disconnect(err, dbapi_connection, None):
                raise
            alive = False
        if not alive:
            # 与自带 pre_ping 探活失败时一致：整池作废，池随即换一条新连接重试本次取出
            raise InvalidatePoolError()


def _create_engine(async_url: str) -> AsyncEngine:
    new_engine = create_async_engine(async_url, **_engine_kwargs(async_url))
    if _uses_idle_pre_ping(async_url):
        _install_idle_pre_ping(new_engine, settings.database.pool_pre_ping_idle_seconds)
    return new_engine


engine = _create_engine(_build_async_url(settings.database.url))


# 池健康可观测分工：利用率/容量走既有 Prometheus gauges
# （core/observability/metrics.collect_db_pool_metrics，经 /metrics 拉取），
# 这里只补事件型信号——invalidate 意味着连接被判死（服务端掐断/故障切换），
# 属 WARNING 级异常事件。
@event.listens_for(engine.sync_engine, "invalidate")
def _on_pool_invalidate(dbapi_connection, connection_record, exception) -> None:
    _pool_logger.warning(
        "db_connection_invalidated",
        error=str(exception) if exception else None,
    )


# 创建异步会话工厂 (SQLAlchemy 1.4 兼容)
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    expire_on_commit=False,
)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """获取数据库会话（不自动提交，由调用方控制事务）

    使用异步上下文管理器自动关闭会话，无需显式 close。
    """
    async with AsyncSessionLocal() as session:
        yield session


async def create_tables():
    """
    创建所有表（仅供测试使用）

    生产/开发启动路径只走 Alembic 迁移（见 main.py lifespan）。
    这里直接 create_all 会绕过迁移版本管理，导致 schema 双轨漂移。
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def drop_tables():
    """
    删除所有表

    警告：仅用于测试环境，会删除所有数据！
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _run_alembic_upgrade_to_head() -> None:
    """同步执行 Alembic 迁移到最新版本。"""
    project_root = Path(__file__).resolve().parent.parent
    alembic_ini_path = project_root / "alembic.ini"
    alembic_script_path = project_root / "alembic"

    alembic_config = Config(str(alembic_ini_path))
    alembic_config.set_main_option("script_location", str(alembic_script_path))
    # 进程内迁移沿用应用已配好的 structlog，不让 env.py 用 alembic.ini 重配 root logger
    alembic_config.attributes["configure_logger"] = False

    # 确保 env.py 能读取到当前进程的数据库配置
    os.environ["DATABASE__URL"] = settings.database.url
    command.upgrade(alembic_config, "head")


async def upgrade_schema_to_head() -> None:
    """在线程池中执行 Alembic，避免阻塞事件循环。"""
    await asyncio.to_thread(_run_alembic_upgrade_to_head)
