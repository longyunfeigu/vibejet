"""Engine kwargs tests: pool settings apply to network databases, not SQLite."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from core.config import settings
from infrastructure.database import (
    _build_async_url,
    _create_engine,
    _engine_kwargs,
    _install_idle_pre_ping,
    _uses_idle_pre_ping,
)

PG_URL = "postgresql+asyncpg://u:p@localhost/db"


def test_network_database_gets_pool_configuration() -> None:
    kwargs = _engine_kwargs(PG_URL)
    # 默认配置下探活由闲置阈值监听接管，SQLAlchemy 自带的每次都探关掉
    assert kwargs["pool_pre_ping"] is False
    assert _uses_idle_pre_ping(PG_URL)
    assert kwargs["pool_recycle"] == settings.database.pool_recycle
    assert kwargs["pool_size"] == settings.database.pool_size
    assert kwargs["max_overflow"] == settings.database.max_overflow
    assert kwargs["pool_timeout"] == settings.database.pool_timeout


def test_sqlite_keeps_default_pool_behaviour() -> None:
    kwargs = _engine_kwargs("sqlite+aiosqlite:///./app.db")
    for key in ("pool_pre_ping", "pool_recycle", "pool_size", "max_overflow", "pool_timeout"):
        assert key not in kwargs


def test_build_async_url_upgrades_sync_drivers() -> None:
    assert _build_async_url("postgresql://u:p@h/db").startswith("postgresql+asyncpg://")
    assert _build_async_url("sqlite:///./app.db").startswith("sqlite+aiosqlite://")


def test_zero_idle_threshold_falls_back_to_pinging_every_checkout(monkeypatch) -> None:
    monkeypatch.setattr(settings.database, "pool_pre_ping_idle_seconds", 0.0)
    assert _engine_kwargs(PG_URL)["pool_pre_ping"] is True
    assert not _uses_idle_pre_ping(PG_URL)


def test_pre_ping_switched_off_disables_both_paths(monkeypatch) -> None:
    monkeypatch.setattr(settings.database, "pool_pre_ping", False)
    assert _engine_kwargs(PG_URL)["pool_pre_ping"] is False
    assert not _uses_idle_pre_ping(PG_URL)


def test_sqlite_never_uses_idle_pre_ping() -> None:
    assert not _uses_idle_pre_ping("sqlite+aiosqlite:///./app.db")


# ---------------------------------------------------------------------------
# 引擎接线：网络型数据库的引擎上，两种探活恰好开着一种
# ---------------------------------------------------------------------------


def _has_idle_pre_ping(engine: AsyncEngine) -> bool:
    dispatch = engine.sync_engine.pool.dispatch
    return bool(dispatch.checkout) and bool(dispatch.checkin)


def test_default_engine_pings_idle_connections_only() -> None:
    engine = _create_engine(PG_URL)
    assert _has_idle_pre_ping(engine)
    assert engine.sync_engine.pool._pre_ping is False


def test_zero_idle_threshold_engine_uses_the_native_ping(monkeypatch) -> None:
    monkeypatch.setattr(settings.database, "pool_pre_ping_idle_seconds", 0.0)
    engine = _create_engine(PG_URL)
    assert not _has_idle_pre_ping(engine)
    assert engine.sync_engine.pool._pre_ping is True


def test_pre_ping_switched_off_engine_never_pings(monkeypatch) -> None:
    monkeypatch.setattr(settings.database, "pool_pre_ping", False)
    engine = _create_engine(PG_URL)
    assert not _has_idle_pre_ping(engine)
    assert engine.sync_engine.pool._pre_ping is False


# ---------------------------------------------------------------------------
# 闲置阈值探活的行为：用可控时钟和文件 SQLite 上的小连接池
# ---------------------------------------------------------------------------

IDLE_SECONDS = 10.0


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Harness:
    """装了闲置探活的引擎，外加探活次数和可控时钟。"""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.clock = _Clock()
        self.pings = 0
        # 见过的底层连接都留住引用：连接被关掉释放后，新连接可能分到同一个内存地址，
        # id() 就不再能区分"换了一条"和"还是那条"
        self._seen: list[object] = []
        self.dialect = engine.sync_engine.dialect
        real_ping = self.dialect.do_ping

        def counting_ping(dbapi_connection) -> bool:
            self.pings += 1
            return real_ping(dbapi_connection)

        self.dialect.do_ping = counting_ping  # type: ignore[method-assign]
        _install_idle_pre_ping(engine, IDLE_SECONDS, clock=self.clock)

    def fail_next_ping_as_disconnect(self) -> None:
        """下一次探活按断连失败，之后恢复正常。"""
        healthy_ping = self.dialect.do_ping

        def dead_once(dbapi_connection) -> bool:
            self.dialect.do_ping = healthy_ping  # type: ignore[method-assign]
            raise self.dialect.loaded_dbapi.OperationalError("server closed the connection")

        self.dialect.do_ping = dead_once  # type: ignore[method-assign]
        self.dialect.is_disconnect = (  # type: ignore[method-assign]
            lambda e, connection, cursor: True
        )

    async def use(self) -> int:
        """取出连接跑一条查询再还回去，返回底层连接的身份。"""
        async with self.engine.connect() as conn:
            return await self._query(conn)

    async def use_two_at_once(self) -> set[int]:
        """同时占住两条连接，返回它们的身份。"""
        async with self.engine.connect() as first, self.engine.connect() as second:
            return {await self._query(first), await self._query(second)}

    async def _query(self, conn: AsyncConnection) -> int:
        await conn.execute(text("select 1"))
        raw = await conn.get_raw_connection()
        self._seen.append(raw.driver_connection)
        return id(raw.driver_connection)


@pytest.fixture
def harness(tmp_path) -> Callable[..., AbstractAsyncContextManager[_Harness]]:
    """``async with harness(pool_size=1) as h``：池里最多 pool_size 条连接，不溢出。"""

    @asynccontextmanager
    async def _make(pool_size: int = 1) -> AsyncIterator[_Harness]:
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path / 'ping.db'}",
            poolclass=AsyncAdaptedQueuePool,
            pool_size=pool_size,
            max_overflow=0,
        )
        try:
            yield _Harness(engine)
        finally:
            await engine.dispose()

    return _make


async def test_connection_reused_within_the_idle_threshold_is_not_pinged(harness) -> None:
    async with harness() as h:
        await h.use()  # 新建连接：不探
        h.clock.now += IDLE_SECONDS - 0.1
        await h.use()
        assert h.pings == 0


async def test_connection_idle_past_the_threshold_is_pinged_once(harness) -> None:
    async with harness() as h:
        await h.use()
        h.clock.now += IDLE_SECONDS
        await h.use()
        assert h.pings == 1
        # 刚用过，下一次又不用探了
        await h.use()
        assert h.pings == 1


async def test_dead_idle_connection_is_replaced_before_the_caller_sees_it(harness) -> None:
    async with harness() as h:
        first = await h.use()
        h.fail_next_ping_as_disconnect()
        h.clock.now += IDLE_SECONDS
        # 探活失败不冒给调用方：池作废旧连接、换一条新的，查询照常成功
        assert await h.use() != first


async def test_one_dead_ping_replaces_every_connection_in_the_pool(harness) -> None:
    async with harness(pool_size=2) as h:
        old = await h.use_two_at_once()
        assert len(old) == 2
        h.fail_next_ping_as_disconnect()
        h.clock.now += IDLE_SECONDS
        # 只有第一条的探活失败；第二条没被单独探出问题，也一样被换掉（整池作废）
        new = await h.use_two_at_once()
        assert new.isdisjoint(old)


async def test_ping_that_reports_dead_without_raising_replaces_the_connection(harness) -> None:
    async with harness() as h:
        first = await h.use()
        healthy_ping = h.dialect.do_ping

        def reports_dead_once(dbapi_connection) -> bool:
            h.dialect.do_ping = healthy_ping
            return False

        h.dialect.do_ping = reports_dead_once
        h.clock.now += IDLE_SECONDS
        assert await h.use() != first


async def test_ping_failure_that_is_not_a_disconnect_is_raised(harness) -> None:
    async with harness() as h:
        await h.use()

        def broken_ping(dbapi_connection) -> bool:
            raise h.dialect.loaded_dbapi.OperationalError("permission denied")

        h.dialect.do_ping = broken_ping
        h.clock.now += IDLE_SECONDS
        with pytest.raises(OperationalError, match="permission denied"):
            await h.use()
