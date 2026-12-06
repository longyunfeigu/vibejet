"""Application idempotency orchestration.

Implements generic Idempotency-Key behavior on top of the IdempotencyStore port.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from application.ports.idempotency import IdempotencyRecord, IdempotencyStore
from core.logging_config import get_logger
from domain.common.exceptions import DomainValidationException

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class IdempotencyDecision:
    execute: bool
    payload: Optional[dict[str, Any]] = None


def _store_key(subject: str, key: str) -> str:
    """把 subject 编进 store key：不同用户的同名 Idempotency-Key 互不碰撞。"""
    return f"{subject}:{key}"


class IdempotencyService:
    def __init__(
        self,
        *,
        store: IdempotencyStore,
        # lock_ttl 必须大于被保护操作的最坏执行时长：锁先于执行完成过期的话，
        # 并发重试会再次抢锁成功并重复执行 side effect
        lock_ttl_seconds: int = 30,
        result_ttl_seconds: int = 24 * 60 * 60,
    ) -> None:
        self._store = store
        self._lock_ttl_seconds = int(lock_ttl_seconds)
        self._result_ttl_seconds = int(result_ttl_seconds)

    async def decide(
        self,
        *,
        scope: str,
        subject: str,
        key: str,
        request_hash: str,
    ) -> IdempotencyDecision:
        key = _store_key(subject, key)
        record = await self._store.get(scope=scope, key=key)
        if record is not None:
            return self._replay(record, scope=scope, request_hash=request_hash)

        acquired = await self._store.try_start(
            scope=scope,
            key=key,
            request_hash=request_hash,
            ttl_seconds=self._lock_ttl_seconds,
        )
        if not acquired:
            # Another in-flight request is executing; check if result appeared.
            record = await self._store.get(scope=scope, key=key)
            if record is not None and record.request_hash == request_hash:
                return IdempotencyDecision(execute=False, payload=record.payload)
            raise DomainValidationException(
                "Request with this Idempotency-Key is in progress",
                field="Idempotency-Key",
                details={"scope": scope},
                message_key="idempotency.in_progress",
            )

        # 抢到锁后必须再读一次结果：上面那次读和抢锁之间，前一个请求可能刚好写完结果并放了锁，
        # 不重读就会把同一个 key 再执行一遍。persist_result 先写结果后放锁，所以"能抢到锁"
        # 时前一次成功执行的结果一定已经可读。
        # 这次读遇到 store 故障照常上抛（调用方 fail-open）：锁不主动放，留给 TTL，
        # 让这段时间内的同 key 重试得到 in_progress，而不是并发再执行一遍。
        record = await self._store.get(scope=scope, key=key)
        if record is not None:
            # 结果已经读到了，放锁只是收尾：放不掉（store 恰好这时出故障）就留给 TTL。
            # 让这个异常抛出去的话，调用方 fail-open 会把已经有结果的操作再执行一遍
            try:
                await self._store.release(scope=scope, key=key)
            except Exception as exc:  # noqa: BLE001 - 收尾失败不改变已经确定的答复
                logger.warning("idempotency_lock_release_failed", scope=scope, error=str(exc))
            return self._replay(record, scope=scope, request_hash=request_hash)

        return IdempotencyDecision(execute=True)

    @staticmethod
    def _replay(record: IdempotencyRecord, *, scope: str, request_hash: str) -> IdempotencyDecision:
        """已有结果：同请求回放；同 key 不同请求体拒绝。"""
        if record.request_hash != request_hash:
            raise DomainValidationException(
                "Idempotency-Key reused with different request",
                field="Idempotency-Key",
                details={"scope": scope},
                message_key="idempotency.key.reused",
            )
        return IdempotencyDecision(execute=False, payload=record.payload)

    async def persist_result(
        self,
        *,
        scope: str,
        subject: str,
        key: str,
        request_hash: str,
        payload: dict[str, Any],
    ) -> None:
        key = _store_key(subject, key)
        await self._store.set_result(
            scope=scope,
            key=key,
            request_hash=request_hash,
            payload=payload,
            ttl_seconds=self._result_ttl_seconds,
        )
        await self._store.release(scope=scope, key=key)

    async def release(
        self,
        *,
        scope: str,
        subject: str,
        key: str,
    ) -> None:
        """释放执行锁（被保护操作失败时调用），让同 key 重试重新执行而非报 in_progress。"""
        await self._store.release(scope=scope, key=_store_key(subject, key))
