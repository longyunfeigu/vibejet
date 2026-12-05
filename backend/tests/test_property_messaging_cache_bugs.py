"""Property tests for bugs fixed in messaging, cache, outbound HTTP, gRPC and background tasks.

Each test names the fix commit it guards (``# bug <sha>: ...``) and states the general law the
bug violated, quantified over inputs: a generated scenario, or a complete enumeration of a
domain read from the code under test.

Part A is a virtual-time simulation of a Kafka cluster. It drives the real
``AiokafkaConsumer.start`` loop without a broker: partitions are in-memory logs addressed by real
``TopicPartition`` objects, the clock is virtual (``now_ms`` and ``asyncio.sleep`` are replaced, so
a five-second retry delay costs nothing), and the handler outcome, send failures, commit failures
and rebalances of a run come from a ``Scenario``. The fake clients check the delivery contract on
every call (a commit never passes an unsettled record, a record is settled or parked before the
next poll, a producer is never reused after a rejected delivery, ...) and report breaches in
``Sim.violations``. ``test_property_messaging_cache_invariants.py`` imports this harness.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import functools
import inspect
import itertools
import logging
import signal
import threading
from collections import Counter
from collections.abc import Callable, Iterator, MutableMapping
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any
from unittest import mock
from urllib.parse import quote

import httpx
import pytest
import structlog
from hypothesis import assume, given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError
from structlog.testing import capture_logs

from core.config import KafkaSettings
from core.observability import health as health_module
from core.observability.health import DependencyHealth, DependencyStatus
from domain.common.exceptions import BusinessException
from infrastructure.external.api_clients import base as api_base
from infrastructure.external.api_clients.base import (
    APIError,
    AuthenticationError,
    BaseAPIClient,
    NotFoundError,
    RateLimitError,
    ServerError,
)
from infrastructure.external.cache import redis_client as redis_mod
from infrastructure.external.cache.redis_client import CacheUnavailableError, RedisClient
from infrastructure.external.circuit_breaker import SREBreaker
from infrastructure.external.messaging import factory as messaging_factory
from infrastructure.external.messaging.base import Envelope, HandleResult
from infrastructure.external.messaging.config import (
    ConsumerTuning,
    KafkaConfig,
    MessagingConfig,
    ProducerTuning,
    RetryConfig,
    RetryLayer,
)
from infrastructure.external.messaging.exceptions import (
    NonRetryableError,
    PublishError,
    RequeueProducerFatalError,
    RetryableError,
    SerializationError,
)
from infrastructure.external.messaging.providers.aiokafka import _client_config as client_config
from infrastructure.external.messaging.providers.aiokafka import consumer as consumer_module
from infrastructure.external.messaging.providers.aiokafka.consumer import AiokafkaConsumer
from infrastructure.external.messaging.providers.aiokafka.publisher import AiokafkaPublisher
from infrastructure.external.messaging.serializers.json import JsonSerializer
from shared.codes import BusinessCode, transport_status
from tests.test_api_client_request import _MockHTTP

# The Kafka, gRPC and Celery clients are optional extras: tests that need one skip without it.
try:
    import aiokafka
    from aiokafka import errors as kafka_errors
except ImportError:  # pragma: no cover
    aiokafka = None
    kafka_errors = None

try:
    import grpc
    from grpc_health.v1 import health_pb2

    import grpc_main
    from grpc_app import server as grpc_server
    from grpc_app.interceptors import exceptions as grpc_exceptions
    from grpc_app.interceptors import logging as grpc_logging
    from grpc_app.interceptors.request_id import REQUEST_ID_META_KEY, get_request_id
except ImportError:  # pragma: no cover
    # the invariants file imports these modules by name: without the extra they must still be
    # importable, and every test that uses one carries needs_grpc
    grpc = health_pb2 = grpc_main = grpc_server = grpc_exceptions = grpc_logging = None

try:
    from infrastructure.tasks.config import celery as celery_config
except ImportError:  # pragma: no cover
    celery_config = None

needs_kafka = pytest.mark.skipif(aiokafka is None, reason="needs the aiokafka extra")
needs_grpc = pytest.mark.skipif(grpc is None, reason="needs the grpc extra")
needs_celery = pytest.mark.skipif(celery_config is None, reason="needs the celery extra")


@contextlib.contextmanager
def captured_events(*modules: Any) -> Iterator[list[MutableMapping[str, Any]]]:
    """Capture what the modules' structlog loggers emit instead of printing it.

    Each module gets a fresh lazy logger for the duration: a cached one would bypass capture.
    """
    with capture_logs() as events, contextlib.ExitStack() as stack:
        for module in modules:
            fresh = structlog.get_logger(module.__name__)
            stack.enter_context(mock.patch.object(module, "logger", fresh))
        yield events


# --------------------------------------------------------------------------------------
# Part A - virtual-time simulation of a Kafka cluster for the real consumer loop
# --------------------------------------------------------------------------------------

START_MS = 1_700_000_000_000
POLL_BUDGET = 600
TOPIC = "orders"
GROUP = "prop-group"
FIRST_DELAY_MS = 700
RETRY = RetryConfig(
    layers=[
        RetryLayer(suffix="retry.a", delay_ms=FIRST_DELAY_MS),
        RetryLayer(suffix="retry.b", delay_ms=5_000),
    ],
    dlq_suffix="dlq",
)
RETRY_TOPIC = f"{TOPIC}.retry.a"
DLQ_TOPIC = f"{TOPIC}.dlq"
RETRY_OUTCOMES = ("retry", "raise_retryable", "raise_other")
DROP_OUTCOMES = ("drop", "raise_non_retryable", "poison")
FORWARD_OUTCOMES = RETRY_OUTCOMES + DROP_OUTCOMES
OUTCOMES = ("ack",) + FORWARD_OUTCOMES
ERROR_CLASS = {
    "raise_retryable": b"RetryableError",
    "raise_other": b"ValueError",
    "raise_non_retryable": b"NonRetryableError",
    "poison": b"SerializationError",
}
POISON = b"\xff not json"
STARTUP_STEPS = ("consumer_start", "producer_start", "subscribe")
_REAL_SLEEP = asyncio.sleep


class Drained(Exception):
    """Raised by the simulated consumer once every assigned partition is fully consumed."""


class SimFailure(RuntimeError):
    """A failure the scenario injected (startup step, poll, send or commit)."""


class SimViolation(AssertionError):
    """The consume loop broke the simulation's budget; ends the run."""


@dataclass(frozen=True)
class Plan:
    """What happens to one record: the handler outcome and the faults on its way out."""

    outcome: str = "ack"
    send_failures: int = 0
    defer_ms: int = 0
    # "fenced" or "flag": the forward meets a producer that can never send again
    fatal: str = ""

    @property
    def forwards(self) -> bool:
        return self.outcome != "ack"

    @property
    def failures(self) -> int:
        return self.send_failures if self.forwards else 0


@dataclass(frozen=True)
class Scenario:
    partitions: tuple[tuple[Plan, ...], ...]
    picks: tuple[int, ...] = (0,)
    commit_failures: frozenset[int] = frozenset()
    commit_every_n: int = 1
    commit_interval_ms: int = 0
    transactional: bool = False
    # (poll number, partition index): the partition is revoked during that poll
    revoke: tuple[int, int] | None = None
    # the revoked partition comes back this many polls later (None: never)
    reassign_after: int | None = None
    # startup step that raises (one of STARTUP_STEPS), and the poll number that raises
    fail_at: str = ""
    fail_poll: int | None = None
    # source topic per partition (default: TOPIC everywhere)
    topics: tuple[str, ...] = ()
    # closed loop: a forwarded record is appended to the simulated partition of its target topic
    loopback: bool = False


@dataclass
class SimRecord:
    topic: str
    partition: int
    offset: int
    value: bytes | None
    key: bytes
    headers: list[tuple[str, bytes]]


RecordId = tuple[str, int, int]


def record_id(record: SimRecord) -> RecordId:
    return (record.topic, record.partition, record.offset)


@dataclass(frozen=True)
class Handled:
    key: bytes
    at_ms: int
    thread: threading.Thread
    payload: Any
    # the consumed record the handler was called for, and the headers it saw
    source: RecordId
    headers: dict[str, bytes]


@dataclass(frozen=True)
class Produced:
    topic: str
    value: bytes | None
    key: bytes
    headers: dict[str, bytes]
    at_ms: int
    # the consumed record this send forwards
    source: RecordId


def _raise(exc: BaseException) -> Any:
    raise exc


HANDLER_OUTCOMES: dict[str, Callable[[], Any]] = {
    "ack": lambda: HandleResult.ACK,
    "retry": lambda: HandleResult.RETRY,
    "drop": lambda: HandleResult.DROP,
    "raise_retryable": lambda: _raise(RetryableError("boom-retryable")),
    "raise_non_retryable": lambda: _raise(NonRetryableError("boom-non-retryable")),
    "raise_other": lambda: _raise(ValueError("boom-other")),
    # contract breaches a handler can commit (used by the invariants file)
    "return_none": lambda: None,
    "exit": lambda: _raise(SystemExit(3)),
}


Decide = Callable[["Sim", Envelope], Any]


def _scripted_outcome(sim: Sim, env: Envelope) -> Any:
    return HANDLER_OUTCOMES[sim.plans[env.key].outcome]()


class _ListHandler(logging.Handler):
    def __init__(self, records: list[logging.LogRecord]) -> None:
        super().__init__()
        self._records = records

    def emit(self, record: logging.LogRecord) -> None:
        self._records.append(record)


class Sim:
    """In-memory cluster plus virtual clock; the fakes report contract breaches in ``violations``."""

    def __init__(self, scenario: Scenario, decide: Decide | None = None) -> None:
        self.scenario = scenario
        # what the handler does with a record (default: the outcome its Plan scripts)
        self.decide: Decide = decide or _scripted_outcome
        self.now = START_MS
        self.plans: dict[bytes, Plan] = {}
        self.source: dict[bytes, SimRecord] = {}
        self.logs: dict[Any, list[SimRecord]] = {}
        for index, plans in enumerate(scenario.partitions):
            topic = scenario.topics[index] if scenario.topics else TOPIC
            tp = aiokafka.TopicPartition(topic, index)
            self.logs[tp] = [self._record(tp, offset, plan) for offset, plan in enumerate(plans)]
        self.assigned: set[Any] = set(self.logs)
        self.revoked: set[Any] = set()
        self.paused: set[Any] = set()
        self.position: dict[Any, int] = dict.fromkeys(self.logs, 0)
        self.committed: dict[Any, int] = {}
        self.settled: set[RecordId] = set()
        self.violations: list[str] = []
        self.handled: list[Handled] = []
        self.produced: list[Produced] = []
        self.failed_sends: list[bytes] = []
        self.forward_attempts: Counter[bytes] = Counter()
        self.settled_redeliveries: Counter[RecordId] = Counter()
        self.polls = 0
        self.pick_index = 0
        self.commit_calls = 0
        self.failed_commits = 0
        self.last_commit_failed = False
        self.last_delivered: SimRecord | None = None
        self.fatal = False
        self.consumers: list[SimConsumer] = []
        self.producers: list[SimProducer] = []
        self.loop_thread: threading.Thread | None = None
        self.error: BaseException | None = None
        self.log_records: list[logging.LogRecord] = []
        self.logger = logging.Logger("sim.consumer")
        self.logger.addHandler(_ListHandler(self.log_records))

    def _record(self, tp: Any, offset: int, plan: Plan) -> SimRecord:
        key = f"{tp.topic}/{tp.partition}/{offset}".encode()
        headers = [("x-custom", key)]
        if plan.defer_ms:
            headers.append(("x-retry-not-before", str(START_MS + plan.defer_ms).encode()))
        value = POISON
        if plan.outcome != "poison":
            value = JsonSerializer().dumps({"p": tp.partition, "o": offset})
        record = SimRecord(tp.topic, tp.partition, offset, value, key, headers)
        self.plans[key] = plan
        self.source[key] = record
        return record

    # -- clock ---------------------------------------------------------------------------

    def clock(self) -> int:
        return self.now

    async def sleep(self, delay: float, result: Any = None) -> Any:
        """Stand-in for asyncio.sleep: sleeping moves the virtual clock, never the wall clock."""
        if delay > 0:
            self.now += int(delay * 1000)
        await _REAL_SLEEP(0)
        return result

    # -- bookkeeping ---------------------------------------------------------------------

    def violate(self, message: str) -> None:
        self.violations.append(message)

    def fail_if(self, step: str) -> None:
        if self.scenario.fail_at == step:
            raise SimFailure(step)

    def settled_prefix(self, tp: Any) -> int:
        """How many leading records of the partition reached a terminal outcome."""
        log = self.logs[tp]
        for count, record in enumerate(log):
            if record_id(record) not in self.settled:
                return count
        return len(log)

    def handler(self, env: Envelope) -> Any:
        """The message handler; runs on the consumer's handler thread."""
        record = self.last_delivered
        assert record is not None
        source, thread = record_id(record), threading.current_thread()
        # the consumer goes on to mutate these headers when it forwards the record: copy them
        seen = Handled(env.key, self.now, thread, env.payload, source, dict(env.headers))
        self.handled.append(seen)
        result = self.decide(self, env)
        if result is HandleResult.ACK:
            self.settled.add(source)
        return result

    # -- polling -------------------------------------------------------------------------

    def begin_poll(self) -> None:
        self.polls += 1
        if self.polls > POLL_BUDGET:
            self.violate("poll budget exhausted: the consume loop is spinning")
            raise SimViolation("poll budget exhausted")
        if self.scenario.fail_poll == self.polls:
            raise SimFailure(f"poll {self.polls}")
        self._check_last_delivered()

    def _check_last_delivered(self) -> None:
        record, self.last_delivered = self.last_delivered, None
        if record is None or record_id(record) in self.settled:
            return
        tp = aiokafka.TopicPartition(record.topic, record.partition)
        parked = tp in self.paused and self.position[tp] == record.offset
        if tp in self.assigned and not parked:
            self.violate(f"{record.key!r} was neither settled nor parked before the next poll")

    def pick_ready(self) -> Any:
        ready = sorted(
            tp
            for tp in self.assigned
            if tp not in self.paused and self.position[tp] < len(self.logs[tp])
        )
        if not ready:
            return None
        picks = self.scenario.picks
        choice = picks[self.pick_index % len(picks)] % len(ready)
        self.pick_index += 1
        return ready[choice]

    def drained(self) -> bool:
        return not (self.assigned & self.paused) and not self._reassign_pending()

    def deliver(self, tp: Any) -> SimRecord:
        record = self.logs[tp][self.position[tp]]
        self.position[tp] += 1
        self.last_delivered = record
        if record_id(record) in self.settled:
            self.settled_redeliveries[record_id(record)] += 1
        return record

    # -- rebalances ----------------------------------------------------------------------

    def _rebalance_target(self) -> Any:
        return list(self.logs)[self.scenario.revoke[1] % len(self.logs)]

    def _reassign_pending(self) -> bool:
        scenario = self.scenario
        if scenario.revoke is None or scenario.reassign_after is None:
            return False
        tp = self._rebalance_target()
        waiting = tp in self.revoked and tp not in self.assigned
        return waiting and self.polls < scenario.revoke[0] + scenario.reassign_after

    async def rebalance(self, listener: Any) -> None:
        """Run the scenario's revoke / re-assign when its poll comes, as the coordinator would."""
        scenario = self.scenario
        if scenario.revoke is None:
            return
        tp = self._rebalance_target()
        if self.polls == scenario.revoke[0] and tp in self.assigned:
            await self._revoke(listener, tp)
            return
        due = scenario.reassign_after is not None and (
            self.polls == scenario.revoke[0] + scenario.reassign_after
        )
        if due and tp in self.revoked and tp not in self.assigned:
            self.assigned.add(tp)
            self.position[tp] = self.committed.get(tp, 0)
            listener.on_partitions_assigned({tp})

    async def _revoke(self, listener: Any, tp: Any) -> None:
        failed_before = self.failed_commits
        await listener.on_partitions_revoked({tp})
        flushed = self.committed.get(tp, 0) == self.settled_prefix(tp)
        if not flushed and self.failed_commits == failed_before:
            self.violate(f"revoke of {tp} returned before its settled offsets were committed")
        self.assigned.discard(tp)
        self.paused.discard(tp)
        self.revoked.add(tp)

    # -- commits -------------------------------------------------------------------------

    def commit(self, offsets: Any) -> None:
        index = self.commit_calls
        self.commit_calls += 1
        if not offsets:
            self.violate("commit() was called without explicit offsets")
        if index in self.scenario.commit_failures:
            self.failed_commits += 1
            self.last_commit_failed = True
            raise SimFailure(f"commit {index} rejected")
        for tp, offset in (offsets or {}).items():
            if tp not in self.assigned:
                self.violate(f"commit names {tp}, which is not assigned")
                raise kafka_errors.IllegalStateError(f"{tp} is not assigned")
            self.apply_commit(tp, offset)
        self.last_commit_failed = False

    def apply_commit(self, tp: Any, offset: int) -> None:
        if offset < self.committed.get(tp, 0):
            self.violate(f"commit moved {tp} backwards to {offset}")
        if offset > self.settled_prefix(tp):
            self.violate(f"commit of {tp} at {offset} passed an unsettled record")
        self.committed[tp] = offset

    # -- retry / DLQ sends -----------------------------------------------------------------

    def forward(
        self, producer: SimProducer, topic: str, value: Any, key: Any, headers: Any
    ) -> Exception | None:
        """One send to a retry/DLQ topic: the delivery error, or None once it is recorded."""
        if producer.stopped:
            self.violate("send on a stopped producer")
        if producer.rejected:
            self.violate("send on a producer that already had a rejected delivery")
        record = self.last_delivered
        plan = self.plans.get(key)
        if record is None or plan is None or record.key != key:
            self.violate(f"forwarded {key!r}, which is not the record in flight")
            return None
        attempt = self.forward_attempts[key]
        self.forward_attempts[key] += 1
        if plan.fatal:
            return self._fatal_error(plan)
        if attempt < plan.failures:
            producer.rejected = True
            self.failed_sends.append(key)
            return SimFailure(f"broker rejected attempt {attempt} of {key!r}")
        produced = Produced(topic, value, key, dict(headers or []), self.now, record_id(record))
        if producer.txn is not None:
            producer.txn.pending.append(produced)
        else:
            self.apply_produce(produced)
        return None

    def _fatal_error(self, plan: Plan) -> Exception:
        if plan.fatal == "fenced":
            return kafka_errors.ProducerFenced()
        self.fatal = True
        return kafka_errors.KafkaError("the producer is in a fatal state")

    def apply_produce(self, produced: Produced) -> None:
        self.produced.append(produced)
        self.settled.add(produced.source)
        if self.scenario.loopback:
            self._loop_back(produced)

    def _loop_back(self, produced: Produced) -> None:
        """Closed loop: the forwarded record becomes the next record of its target topic."""
        for tp, log in self.logs.items():
            if tp.topic == produced.topic:
                headers = list(produced.headers.items())
                copy = SimRecord(
                    tp.topic, tp.partition, len(log), produced.value, produced.key, headers
                )
                log.append(copy)
                return

    def commit_transaction(self, txn: SimTransaction) -> None:
        """Apply a requeue transaction atomically: its record and its source offset."""
        expected = {}
        for produced in txn.pending:
            topic, partition, offset = produced.source
            expected[aiokafka.TopicPartition(topic, partition)] = offset + 1
            self.apply_produce(produced)
        if len(txn.pending) != 1 or txn.offsets != expected or txn.group != GROUP:
            self.violate(f"transaction carried {txn.offsets} for group {txn.group!r}")
        for tp, offset in txn.offsets.items():
            self.apply_commit(tp, offset)


class SimConsumer:
    """Stands in for AIOKafkaConsumer; checks every call the way the real client would."""

    def __init__(self, sim: Sim, **kwargs: Any) -> None:
        self.sim = sim
        self.kwargs = kwargs
        self.listener: Any = None
        self.stopped = 0
        sim.consumers.append(self)
        # constructed inside the consume coroutine: this is the event-loop thread
        sim.loop_thread = threading.current_thread()

    async def start(self) -> None:
        self.sim.fail_if("consumer_start")

    def subscribe(self, topics: list[str], listener: Any = None) -> None:
        if not isinstance(listener, aiokafka.ConsumerRebalanceListener):
            self.sim.violate("the rebalance listener is not a ConsumerRebalanceListener")
        self.listener = listener
        self.sim.fail_if("subscribe")

    async def getmany(
        self, *partitions: Any, timeout_ms: int = 0, max_records: int | None = None
    ) -> dict[Any, list[SimRecord]]:
        sim = self.sim
        sim.begin_poll()
        await sim.rebalance(self.listener)
        tp = sim.pick_ready()
        if tp is not None:
            return {tp: [sim.deliver(tp)]}
        if sim.drained():
            raise Drained()
        # nothing to deliver: like the real client, return empty once the timeout has passed
        sim.now += max(int(timeout_ms), 1)
        return {}

    def _owns(self, call: str, tp: Any) -> bool:
        owned = isinstance(tp, aiokafka.TopicPartition) and tp in self.sim.assigned
        if not owned:
            self.sim.violate(f"{call}({tp!r}): not a TopicPartition assigned to this consumer")
        return owned

    def pause(self, *partitions: Any) -> None:
        for tp in partitions:
            if self._owns("pause", tp):
                self.sim.paused.add(tp)

    def resume(self, *partitions: Any) -> None:
        for tp in partitions:
            if self._owns("resume", tp):
                self.sim.paused.discard(tp)

    def seek(self, tp: Any, offset: int) -> None:
        if not self._owns("seek", tp):
            return
        last = self.sim.last_delivered
        if last is None or (last.topic, last.partition, last.offset) != (*tp, offset):
            self.sim.violate(f"seek({tp}, {offset}) does not rewind to the record just delivered")
        self.sim.position[tp] = offset

    def assignment(self) -> set[Any]:
        return set(self.sim.assigned)

    async def commit(self, offsets: Any = None) -> None:
        self.sim.commit(offsets)

    async def stop(self) -> None:
        self.stopped += 1


class SimTransaction:
    def __init__(self, producer: SimProducer) -> None:
        self.producer = producer
        self.pending: list[Produced] = []
        self.offsets: dict[Any, int] = {}
        self.group: str | None = None

    async def __aenter__(self) -> SimTransaction:
        if self.producer.txn is not None:
            self.producer.sim.violate("a transaction was opened inside another one")
        self.producer.txn = self
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.producer.txn = None
        if exc_type is None:
            self.producer.sim.commit_transaction(self)


class SimProducer:
    """Stands in for the consumer's retry/DLQ AIOKafkaProducer."""

    def __init__(self, sim: Sim, **kwargs: Any) -> None:
        self.sim = sim
        self.kwargs = kwargs
        self.stopped = 0
        self.rejected = False
        self.txn: SimTransaction | None = None
        # aiokafka's producer._txn_manager; the consumer only asks is_fatal_error()
        self._txn_manager = SimpleNamespace(is_fatal_error=lambda: sim.fatal)
        sim.producers.append(self)

    async def start(self) -> None:
        self.sim.fail_if("producer_start")

    async def send(
        self, topic: str, value: Any = None, key: Any = None, headers: Any = None
    ) -> asyncio.Future[Any]:
        """Like aiokafka: returns at once; the outcome lands on the returned delivery future."""
        delivery: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        error = self.sim.forward(self, topic, value, key, headers)
        if error is None:
            delivery.set_result(None)
        else:
            delivery.set_exception(error)
        return delivery

    async def send_and_wait(
        self, topic: str, value: Any = None, key: Any = None, headers: Any = None
    ) -> Any:
        delivery = await self.send(topic, value=value, key=key, headers=headers)
        return await delivery

    def transaction(self) -> SimTransaction:
        return SimTransaction(self)

    async def send_offsets_to_transaction(self, offsets: Any, group_id: str) -> None:
        if self.txn is None:
            self.sim.violate("send_offsets_to_transaction outside a transaction")
            return
        self.txn.offsets.update(offsets)
        self.txn.group = group_id

    async def abort_transaction(self) -> None:
        # the real client also raises when no transaction is open
        raise RuntimeError("no transaction in progress")

    async def stop(self) -> None:
        self.stopped += 1


def build_consumer(sim: Sim, retry: RetryConfig = RETRY) -> AiokafkaConsumer:
    """The real consumer, configured from the scenario and subscribed to the simulated topics."""
    scenario = sim.scenario
    cfg = KafkaConfig(
        transactional_id="txn-prop" if scenario.transactional else None,
        consumer=ConsumerTuning(
            commit_every_n=scenario.commit_every_n,
            commit_interval_ms=scenario.commit_interval_ms,
        ),
    )
    consumer = AiokafkaConsumer(cfg, retry, JsonSerializer(), logger=sim.logger)
    consumer.subscribe(sorted({tp.topic for tp in sim.logs}), GROUP)
    return consumer


@contextlib.contextmanager
def sim_patches(sim: Sim) -> Iterator[None]:
    """Swap aiokafka's clients, the consumer's clock and asyncio.sleep for the simulation."""
    with (
        mock.patch.object(aiokafka, "AIOKafkaConsumer", functools.partial(SimConsumer, sim)),
        mock.patch.object(aiokafka, "AIOKafkaProducer", functools.partial(SimProducer, sim)),
        mock.patch.object(consumer_module, "now_ms", sim.clock),
        mock.patch.object(asyncio, "sleep", sim.sleep),
    ):
        yield


def start_sim(sim: Sim, consumer: AiokafkaConsumer) -> None:
    """Block in the real start() until the simulation drains or the loop fails."""
    try:
        consumer.start(sim.handler)
    except Drained:
        pass
    except Exception as exc:  # noqa: BLE001 - kept for the test to assert on
        sim.error = exc


def run_sim(scenario: Scenario, decide: Decide | None = None, retry: RetryConfig = RETRY) -> Sim:
    """Run the real consumer loop against the simulation until it drains or fails."""
    sim = Sim(scenario, decide)
    consumer = build_consumer(sim, retry)
    with sim_patches(sim):
        start_sim(sim, consumer)
    return sim


def _times(sim: Sim, key: bytes) -> list[int]:
    handled = [h.at_ms for h in sim.handled if h.key == key]
    return handled + [p.at_ms for p in sim.produced if p.key == key]


def check_isolation(sim: Sim) -> None:
    """Records ahead of a partition's first deferred or failing record never wait for the clock."""
    for tp, log in sim.logs.items():
        if tp in sim.revoked:
            continue
        for record in log:
            plan = sim.plans[record.key]
            if plan.defer_ms or plan.failures:
                break
            assert set(_times(sim, record.key)) == {START_MS}, record.key


def check_commits(sim: Sim) -> None:
    """Committed offsets never pass an unsettled record; a clean final flush commits everything."""
    for tp, log in sim.logs.items():
        committed = sim.committed.get(tp, 0)
        assert committed <= sim.settled_prefix(tp), tp
        if tp in sim.assigned and not sim.last_commit_failed:
            assert committed == len(log), tp


def check_threads(sim: Sim) -> None:
    """Every handler call ran on one thread, and that thread is not the event loop's."""
    threads = {h.thread for h in sim.handled}
    assert sim.loop_thread not in threads
    assert len(threads) <= 1


def check_clients(sim: Sim) -> None:
    """Every client that was constructed is stopped exactly once; no needless producer rebuild."""
    assert [c.stopped for c in sim.consumers] == [1] * len(sim.consumers)
    assert [p.stopped for p in sim.producers] == [1] * len(sim.producers)
    assert len(sim.producers) <= 1 + len(sim.failed_sends)


def check_warnings(sim: Sim) -> None:
    """One warning per failed retry/DLQ send, naming the record; one per failed commit."""
    expected = []
    for key in sim.failed_sends:
        source = sim.source[key]
        retried = sim.plans[key].outcome in RETRY_OUTCOMES
        message = (
            consumer_module._RETRY_SEND_FAILED if retried else consumer_module._DLQ_SEND_FAILED
        )
        expected.append((message, source.topic, source.partition, source.offset))
    send_messages = (consumer_module._RETRY_SEND_FAILED, consumer_module._DLQ_SEND_FAILED)
    logged = [
        (r.getMessage(), r.topic, r.partition, r.offset)  # type: ignore[attr-defined]
        for r in sim.log_records
        if r.getMessage() in send_messages
    ]
    assert sorted(logged) == sorted(expected)
    commit_warnings = [
        r for r in sim.log_records if r.getMessage() == consumer_module._COMMIT_FAILED
    ]
    assert len(commit_warnings) == sim.failed_commits
    assert all(r.levelno == logging.WARNING for r in sim.log_records)


def _check_produced(record: SimRecord, plan: Plan, produced: Produced) -> None:
    retried = plan.outcome in RETRY_OUTCOMES
    assert produced.topic == (RETRY_TOPIC if retried else DLQ_TOPIC)
    assert (produced.value, produced.key) == (record.value, record.key)
    assert produced.headers["x-custom"] == record.key
    assert produced.headers.get("x-error-class") == ERROR_CLASS.get(plan.outcome)
    if retried:
        assert produced.headers["x-attempts"] == b"1"
        assert produced.headers["x-original-topic"] == TOPIC.encode()
        due = str(produced.at_ms + FIRST_DELAY_MS).encode()
        assert produced.headers["x-retry-not-before"] == due


def _check_record(sim: Sim, tp: Any, record: SimRecord) -> None:
    plan = sim.plans[record.key]
    produced = [p for p in sim.produced if p.key == record.key]
    handled = [h for h in sim.handled if h.key == record.key]
    if tp in sim.assigned or record_id(record) in sim.settled:
        # exactly one terminal outcome, plus one per redelivery that a failed commit caused
        again = sim.settled_redeliveries[record_id(record)]
        attempts = plan.failures + 1 + again
        assert record_id(record) in sim.settled
        assert len(produced) == (1 + again if plan.forwards else 0)
        assert sim.forward_attempts[record.key] == (attempts if plan.forwards else 0)
        assert len(handled) == (0 if plan.outcome == "poison" else attempts)
    for item in produced:
        _check_produced(record, plan, item)
    assert all(at >= START_MS + plan.defer_ms for at in _times(sim, record.key))


def check_records(sim: Sim) -> None:
    """Every record ends acked or forwarded to the right topic: never lost, never duplicated."""
    for tp, log in sim.logs.items():
        for record in log:
            _check_record(sim, tp, record)
    if not sim.scenario.commit_failures:
        assert not sim.settled_redeliveries


def check_delivery_contract(sim: Sim) -> None:
    """The whole contract of one drained run."""
    assert sim.error is None
    assert sim.violations == []
    check_records(sim)
    check_commits(sim)
    check_isolation(sim)
    check_threads(sim)
    check_clients(sim)
    check_warnings(sim)


def plans(
    outcomes: tuple[str, ...] = OUTCOMES,
    failures: st.SearchStrategy[int] = st.integers(0, 2),
    defer: st.SearchStrategy[int] = st.sampled_from((0, 0, 300, 1200)),
) -> st.SearchStrategy[Plan]:
    return st.builds(
        Plan, outcome=st.sampled_from(outcomes), send_failures=failures, defer_ms=defer
    )


def scenarios(
    plan: st.SearchStrategy[Plan] | None = None,
    *,
    min_partitions: int = 1,
    commit_failures: st.SearchStrategy[frozenset[int]] = st.frozensets(
        st.integers(0, 6), max_size=2
    ),
    revoke: st.SearchStrategy[tuple[int, int] | None] = st.none(),
    reassign_after: st.SearchStrategy[int | None] = st.none(),
) -> st.SearchStrategy[Scenario]:
    partition = st.lists(plans() if plan is None else plan, max_size=4).map(tuple)
    return st.builds(
        Scenario,
        partitions=st.lists(partition, min_size=min_partitions, max_size=3).map(tuple),
        picks=st.lists(st.integers(0, 5), min_size=1, max_size=6).map(tuple),
        commit_failures=commit_failures,
        commit_every_n=st.sampled_from((1, 2, 100)),
        commit_interval_ms=st.sampled_from((0, 10**9)),
        transactional=st.booleans(),
        revoke=revoke,
        reassign_after=reassign_after,
    )


REVOKES = st.tuples(st.integers(1, 6), st.integers(0, 2))

# --------------------------------------------------------------------------------------
# Part B - consumer bugs
# --------------------------------------------------------------------------------------


# bug 3928498: a delayed retry record slept the whole consume loop instead of pausing its partition
@needs_kafka
@hyp_settings(max_examples=100)
@given(scenario=scenarios(plans(defer=st.sampled_from((0, 300, 1200, 2600))), min_partitions=2))
def test_deferred_record_never_delays_other_partitions(scenario: Scenario) -> None:
    sim = run_sim(scenario)
    check_isolation(sim)
    check_delivery_contract(sim)


# bug 3928498: a failed retry/DLQ send left the record unparked, so the next commit skipped it
@needs_kafka
@hyp_settings(max_examples=100)
@given(scenario=scenarios(plans(outcomes=FORWARD_OUTCOMES + ("ack",), failures=st.integers(0, 2))))
def test_commit_never_passes_a_record_whose_forward_failed(scenario: Scenario) -> None:
    sim = run_sim(scenario)
    assert sim.violations == []
    check_commits(sim)
    check_records(sim)
    check_delivery_contract(sim)


# bug 3928498: the handler ran on the event loop, so a slow handler starved heartbeats
@needs_kafka
@hyp_settings(max_examples=60)
@given(scenario=scenarios())
def test_handler_never_runs_on_the_event_loop_thread(scenario: Scenario) -> None:
    sim = run_sim(scenario)
    check_threads(sim)
    check_delivery_contract(sim)


# bug 3928498: the retry/DLQ producer was reused after a failed send (aiokafka never resets its
# sequence numbers, so every later send to that partition fails)
@needs_kafka
@hyp_settings(max_examples=100)
@given(scenario=scenarios(plans(outcomes=FORWARD_OUTCOMES, failures=st.integers(0, 2))))
def test_requeue_producer_is_never_reused_after_a_rejected_send(scenario: Scenario) -> None:
    sim = run_sim(scenario)
    assert [v for v in sim.violations if "producer" in v] == []
    check_clients(sim)
    check_delivery_contract(sim)


# bug 3928498: the revoke callback did not wait for the offset flush (and the listener / pause /
# resume calls did not have the types aiokafka requires), so a moved partition redelivered
@needs_kafka
@hyp_settings(max_examples=100)
@given(
    scenario=scenarios(
        revoke=REVOKES,
        reassign_after=st.none() | st.integers(1, 3),
        commit_failures=st.just(frozenset()),
    )
)
def test_revoke_flushes_settled_offsets_before_the_partition_moves(scenario: Scenario) -> None:
    sim = run_sim(scenario)
    assert sim.violations == []
    assert not sim.settled_redeliveries
    check_delivery_contract(sim)


# bug 4063c0e: retry/DLQ send failures (and commit failures) were swallowed without a log line
@needs_kafka
@hyp_settings(max_examples=100)
@given(
    scenario=scenarios(
        plans(outcomes=FORWARD_OUTCOMES + ("ack",), failures=st.integers(0, 2)),
        commit_failures=st.frozensets(st.integers(0, 4), max_size=3),
        revoke=st.none() | REVOKES,
        reassign_after=st.none() | st.integers(1, 3),
    )
)
def test_every_failed_send_and_commit_is_logged_once(scenario: Scenario) -> None:
    sim = run_sim(scenario)
    check_warnings(sim)
    check_delivery_contract(sim)


# bug 3928498: clients were not stopped (and settled offsets not flushed) when startup or the
# loop failed
@needs_kafka
@hyp_settings(max_examples=100)
@given(
    scenario=scenarios(commit_failures=st.just(frozenset())),
    step=st.sampled_from(STARTUP_STEPS) | st.integers(1, 12),
)
def test_clients_are_closed_and_offsets_flushed_wherever_the_loop_fails(
    scenario: Scenario, step: Any
) -> None:
    if isinstance(step, str):
        scenario = replace(scenario, fail_at=step)
    else:
        scenario = replace(scenario, fail_poll=step)

    sim = run_sim(scenario)

    # the loop may drain before the failing poll comes; otherwise start() re-raises the failure
    assert sim.error is None or isinstance(sim.error, SimFailure)
    if isinstance(step, str):
        assert str(sim.error) == step
    assert sim.violations == []
    check_clients(sim)
    for tp in sim.assigned:
        assert sim.committed.get(tp, 0) == sim.settled_prefix(tp)


# bug 3928498: a fenced / fatal retry-DLQ producer was retried forever instead of stopping
@needs_kafka
@hyp_settings(max_examples=100)
@given(
    acked_before=st.integers(0, 3),
    outcome=st.sampled_from(FORWARD_OUTCOMES),
    fatal=st.sampled_from(("fenced", "flag")),
    transactional=st.booleans(),
    commit_every_n=st.sampled_from((1, 100)),
)
def test_fenced_or_fatal_producer_stops_the_consumer(
    acked_before: int, outcome: str, fatal: str, transactional: bool, commit_every_n: int
) -> None:
    doomed = Plan(outcome=outcome, fatal=fatal)
    partition = (Plan(),) * acked_before + (doomed, Plan())
    scenario = Scenario(
        partitions=(partition,), transactional=transactional, commit_every_n=commit_every_n
    )

    sim = run_sim(scenario)

    tp = aiokafka.TopicPartition(TOPIC, 0)
    assert isinstance(sim.error, RequeueProducerFatalError)
    assert isinstance(sim.error.__cause__, kafka_errors.KafkaError)
    assert sim.violations == []
    # sent once, never retried; nothing behind it is handled; no commit passes it
    assert sim.forward_attempts[sim.logs[tp][acked_before].key] == 1
    assert len(sim.handled) == acked_before + (0 if outcome == "poison" else 1)
    assert sim.committed.get(tp, 0) == acked_before
    check_clients(sim)


# --------------------------------------------------------------------------------------
# Part C - publisher bugs
# --------------------------------------------------------------------------------------

DELIVERY_ERRORS = (
    "OutOfOrderSequenceNumber",
    "UnknownProducerId",
    "KafkaTimeoutError",
    "MessageSizeTooLargeError",
    "NotLeaderForPartitionError",
    "KafkaError",
    "RuntimeError",
)
UNSERIALIZABLE: dict[str, Callable[[], Any]] = {
    "object": object,
    "set": lambda: {1, 2},
    "nested": lambda: {"k": [object()]},
    "complex": lambda: complex(1, 2),
}
JSON_VALUES = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(max_size=5),
    lambda children: st.lists(children, max_size=3)
    | st.dictionaries(st.text(max_size=3), children, max_size=3),
    max_leaves=5,
)


@dataclass
class PubControl:
    """Control plane of the publisher's fake producers."""

    created: list[PubProducer] = field(default_factory=list)
    sends: list[tuple[Any, ...]] = field(default_factory=list)
    # delivery outcome of the next sends, in order (None: delivered)
    errors: list[BaseException | None] = field(default_factory=list)
    call: int = 0
    reused_after_rejection: list[tuple[int, int]] = field(default_factory=list)
    used_after_stop: int = 0
    start_error: BaseException | None = None


class PubProducer:
    def __init__(self, control: PubControl, **kwargs: Any) -> None:
        self.control = control
        self.kwargs = kwargs
        self.stopped = 0
        self.rejected_in: int | None = None
        control.created.append(self)

    async def start(self) -> None:
        if self.control.start_error is not None:
            raise self.control.start_error

    async def stop(self) -> None:
        self.stopped += 1

    async def send(
        self, topic: str, value: Any = None, key: Any = None, headers: Any = None
    ) -> asyncio.Future[Any]:
        control = self.control
        if self.stopped:
            control.used_after_stop += 1
        if self.rejected_in is not None and self.rejected_in < control.call:
            control.reused_after_rejection.append((self.rejected_in, control.call))
        control.sends.append((self, topic, value, key, headers))
        error = control.errors.pop(0) if control.errors else None
        delivery: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        if error is None:
            delivery.set_result(SimpleNamespace(partition=0, offset=len(control.sends) - 1))
        else:
            self.rejected_in = control.call
            delivery.set_exception(error)
        return delivery


def _quiet_logger() -> logging.Logger:
    logger = logging.Logger("prop.publisher")
    logger.addHandler(logging.NullHandler())
    return logger


@contextlib.contextmanager
def offline_publisher(control: PubControl, *, idempotent: bool = True) -> Iterator[Any]:
    """A real AiokafkaPublisher whose producers are PubProducer fakes; closed on exit."""
    cfg = KafkaConfig(producer=ProducerTuning(enable_idempotence=idempotent, acks="all"))
    factory = functools.partial(PubProducer, control)
    with mock.patch.object(aiokafka, "AIOKafkaProducer", factory):
        publisher = AiokafkaPublisher(cfg, JsonSerializer(), logger=_quiet_logger())
        try:
            yield publisher
        finally:
            publisher.close()


def _delivery_error(name: str | None) -> BaseException | None:
    if name is None:
        return None
    error: BaseException = getattr(kafka_errors, name, RuntimeError)()
    return error


def _publish_call(publisher: Any, control: PubControl, outcomes: list[str | None]) -> None:
    """One publish (single outcome) or publish_many call; checks its result against the script."""
    errors = [_delivery_error(name) for name in outcomes]
    control.errors = list(errors)
    envelopes = [Envelope(payload={"n": n}, key=b"k%d" % n) for n in range(len(outcomes))]
    first = len(control.sends)
    try:
        if len(envelopes) == 1:
            results = [publisher.publish(TOPIC, envelopes[0])]
        else:
            results = publisher.publish_many(TOPIC, envelopes)
    except PublishError as exc:
        failures = [e for e in errors if e is not None]
        assert failures and exc.__cause__ is failures[0]
    else:
        assert not any(errors)
        assert [r.offset for r in results] == list(range(first, first + len(envelopes)))
    # every record was handed over, in order, whatever happened to the others
    sent = [(value, key) for _, _, value, key, _ in control.sends[first:]]
    assert sent == [(JsonSerializer().dumps(e.payload), e.key) for e in envelopes]


# bug 7cd0ec1: an idempotent publisher kept its producer after a rejected delivery unless the
# error was one of two sequence errors, so every later send on that partition failed
@needs_kafka
@hyp_settings(max_examples=40)
@given(
    calls=st.lists(
        st.lists(st.none() | st.sampled_from(DELIVERY_ERRORS), min_size=1, max_size=4),
        min_size=1,
        max_size=6,
    ),
    idempotent=st.booleans(),
)
def test_publisher_never_reuses_a_producer_after_a_rejected_delivery(
    calls: list[list[str | None]], idempotent: bool
) -> None:
    control = PubControl()
    with offline_publisher(control, idempotent=idempotent) as publisher:
        for number, outcomes in enumerate(calls, start=1):
            control.call = number
            _publish_call(publisher, control, outcomes)

    rejected_calls = sum(1 for outcomes in calls[:-1] if any(outcomes))
    assert control.used_after_stop == 0
    assert [p.stopped for p in control.created] == [1] * len(control.created)
    if idempotent:
        assert control.reused_after_rejection == []
        assert len(control.created) == 1 + rejected_calls
    else:
        # without idempotence there are no sequence numbers to break: one producer for life
        assert len(control.created) == 1


# bug 7cd0ec1: an unserializable payload surfaced as PublishError after earlier records of the
# batch were already sent
@needs_kafka
@hyp_settings(max_examples=30)
@given(
    good=st.lists(JSON_VALUES, max_size=4),
    position=st.integers(0, 4),
    kind=st.sampled_from(sorted(UNSERIALIZABLE)),
)
def test_unserializable_payload_raises_serialization_error_and_sends_nothing(
    good: list[Any], position: int, kind: str
) -> None:
    payloads = list(good)
    payloads.insert(min(position, len(good)), UNSERIALIZABLE[kind]())
    control = PubControl()
    with offline_publisher(control) as publisher:
        with pytest.raises(SerializationError):
            publisher.publish_many(TOPIC, [Envelope(payload=p) for p in payloads])
        with pytest.raises(SerializationError):
            publisher.publish(TOPIC, Envelope(payload=UNSERIALIZABLE[kind]()))

    assert control.sends == []


# bug 3928498: a publisher whose first producer failed to start left its loop thread running
# and the half-started producer open
@needs_kafka
@hyp_settings(max_examples=20)
@given(
    error=st.sampled_from(("RuntimeError", "OSError", "TimeoutError", "CancelledError", "Kafka")),
    attempts=st.integers(1, 3),
    idempotent=st.booleans(),
)
def test_failed_publisher_constructor_leaves_nothing_running(
    error: str, attempts: int, idempotent: bool
) -> None:
    error_types: dict[str, Any] = {
        "RuntimeError": RuntimeError,
        "OSError": OSError,
        "TimeoutError": asyncio.TimeoutError,
        "CancelledError": asyncio.CancelledError,
        "Kafka": kafka_errors.KafkaConnectionError,
    }
    # a cancelled start reaches the constructor's caller as the thread-side CancelledError
    surfaced = {"CancelledError": concurrent.futures.CancelledError}.get(error, error_types[error])
    before = set(threading.enumerate())
    control = PubControl()
    cfg = KafkaConfig(producer=ProducerTuning(enable_idempotence=idempotent, acks="all"))

    for _ in range(attempts):
        control.start_error = error_types[error]("cannot start")
        factory = functools.partial(PubProducer, control)
        with (
            mock.patch.object(aiokafka, "AIOKafkaProducer", factory),
            pytest.raises(surfaced),
        ):
            AiokafkaPublisher(cfg, JsonSerializer(), logger=_quiet_logger())

    assert [t for t in threading.enumerate() if t not in before and t.is_alive()] == []
    assert [p.stopped for p in control.created] == [1] * attempts


# --------------------------------------------------------------------------------------
# Part D - client configuration bugs
# --------------------------------------------------------------------------------------

BOOTSTRAP = {"bootstrap_servers": "127.0.0.1:9", "client_id": "prop"}
WHITESPACE = st.text(alphabet=" \t", max_size=2)


# bug 7cd0ec1: rebalance_timeout_ms was left at aiokafka's default (the session timeout), so a
# partition moved while its record was still being handled
@needs_kafka
@hyp_settings(max_examples=30)
@given(
    max_poll_ms=st.integers(1_000, 3_600_000),
    session_fraction=st.floats(0.01, 1.0),
    transactional=st.booleans(),
)
async def test_rebalance_timeout_follows_max_poll_interval(
    max_poll_ms: int, session_fraction: float, transactional: bool
) -> None:
    cfg = KafkaConfig(
        transactional_id="txn" if transactional else None,
        consumer=ConsumerTuning(
            max_poll_interval_ms=max_poll_ms,
            session_timeout_ms=max(1, int(max_poll_ms * session_fraction)),
        ),
    )

    kwargs = client_config.consumer_kwargs(cfg, GROUP)
    consumer = aiokafka.AIOKafkaConsumer(**BOOTSTRAP, **kwargs)

    try:
        assert kwargs["rebalance_timeout_ms"] == max_poll_ms
        # the real client took the value (this is what it sends in JoinGroup)
        assert consumer._rebalance_timeout_ms == max_poll_ms
    finally:
        await consumer.stop()


# bug 3928498: the adapter passed parameters aiokafka does not have (batch_size, max_in_flight,
# librdkafka names), so every client constructor raised TypeError
@needs_kafka
@hyp_settings(max_examples=30)
@given(
    linger_ms=st.integers(0, 1_000),
    batch_size=st.integers(1, 1 << 20),
    max_in_flight=st.integers(1, 10),
    timeout_ms=st.integers(1_000, 300_000),
    compression=st.sampled_from(("gzip", "zstd")),
    idempotent=st.booleans(),
    transactional=st.booleans(),
    reset=st.sampled_from(("earliest", "latest")),
    fetch_min=st.integers(1, 1 << 16),
    fetch_max=st.integers(1 << 16, 1 << 26),
    concurrency=st.integers(1, 64),
)
async def test_adapter_passes_only_parameters_the_real_clients_accept(
    linger_ms: int,
    batch_size: int,
    max_in_flight: int,
    timeout_ms: int,
    compression: str,
    idempotent: bool,
    transactional: bool,
    reset: str,
    fetch_min: int,
    fetch_max: int,
    concurrency: int,
) -> None:
    cfg = KafkaConfig(
        transactional_id="txn" if transactional else None,
        producer=ProducerTuning(
            enable_idempotence=idempotent,
            compression_type=compression,
            linger_ms=linger_ms,
            batch_size=batch_size,
            max_in_flight=max_in_flight,
            message_timeout_ms=timeout_ms,
        ),
        consumer=ConsumerTuning(
            auto_offset_reset=reset,
            fetch_min_bytes=fetch_min,
            fetch_max_bytes=fetch_max,
            max_concurrency=concurrency,
            inflight_max=concurrency,
        ),
    )
    security = client_config.security_kwargs(cfg)
    producer_args = {**BOOTSTRAP, **client_config.requeue_producer_kwargs(cfg), **security}
    publisher_args = {**BOOTSTRAP, **client_config.producer_kwargs(cfg), **security}
    consumer_args = {**BOOTSTRAP, **client_config.consumer_kwargs(cfg, GROUP), **security}

    producer_names = set(inspect.signature(aiokafka.AIOKafkaProducer.__init__).parameters)
    consumer_names = set(inspect.signature(aiokafka.AIOKafkaConsumer.__init__).parameters)
    assert set(producer_args) | set(publisher_args) <= producer_names
    assert set(consumer_args) <= consumer_names
    # and the real constructors accept the values (they validate without a broker)
    for client in (
        aiokafka.AIOKafkaProducer(**producer_args),
        aiokafka.AIOKafkaProducer(**publisher_args),
        aiokafka.AIOKafkaConsumer(**consumer_args),
    ):
        await client.stop()


# bug 3928498: acks reached aiokafka as text ("1", "-1"), which its constructor rejects
@needs_kafka
@hyp_settings(max_examples=40)
@given(
    acks=st.sampled_from(("0", "1", "-1", "all")),
    left=WHITESPACE,
    right=WHITESPACE,
    upper=st.booleans(),
    idempotent=st.booleans(),
)
async def test_every_acks_spelling_reaches_aiokafka_as_a_value_it_accepts(
    acks: str, left: str, right: str, upper: bool, idempotent: bool
) -> None:
    spelling = left + (acks.upper() if upper else acks) + right
    cfg = KafkaConfig(producer=ProducerTuning(acks=spelling, enable_idempotence=idempotent))

    kwargs = client_config.producer_kwargs(cfg)

    assert any(kwargs["acks"] is accepted for accepted in (0, 1, -1)) or kwargs["acks"] == "all"
    if idempotent and acks in ("0", "1"):
        # aiokafka's own rule: idempotence needs acks=all; a clear error, not a silent downgrade
        with pytest.raises(ValueError, match="acks"):
            aiokafka.AIOKafkaProducer(**BOOTSTRAP, **kwargs)
        return
    producer = aiokafka.AIOKafkaProducer(**BOOTSTRAP, **kwargs)
    await producer.stop()


# bug 3928498: a driver other than aiokafka (the removed confluent one, or a typo) was accepted
# and silently ran on a different code path
@hyp_settings(max_examples=60)
@given(driver=st.text(max_size=12) | st.sampled_from(("confluent", "Aiokafka", "aiokafka ", "")))
def test_any_driver_other_than_aiokafka_is_rejected(driver: str) -> None:
    assume(driver != "aiokafka")

    with pytest.raises(ValidationError) as raised:
        KafkaSettings(driver=driver)
    assert f"KAFKA__DRIVER={driver!r}" in str(raised.value)

    cfg = MessagingConfig(kafka=KafkaConfig(driver=driver))
    # the mocks keep a regression from starting a real client against localhost
    unsupported = pytest.raises(ValueError, match="Unsupported Kafka driver")
    with mock.patch.object(messaging_factory, "AiokafkaPublisher"), unsupported:
        messaging_factory.create_publisher(cfg, JsonSerializer())
    unsupported = pytest.raises(ValueError, match="Unsupported Kafka driver")
    with mock.patch.object(messaging_factory, "AiokafkaConsumer"), unsupported:
        messaging_factory.create_consumer(cfg, JsonSerializer())


# --------------------------------------------------------------------------------------
# Part E - RedisClient bugs
# --------------------------------------------------------------------------------------


class _Down:
    """A Redis whose every round trip fails: awaiting or iterating anything raises ``error``.

    Every attribute and every call returns the object itself, so it stands in for the client,
    a pipeline, a lock, a pubsub or a scan iterator without knowing which method is under test.
    """

    def __init__(self, error: Exception) -> None:
        self._error = error

    def __getattr__(self, name: str) -> _Down:
        return self

    def __call__(self, *args: Any, **kwargs: Any) -> _Down:
        return self

    async def _fail(self) -> Any:
        raise self._error

    def __await__(self) -> Any:
        return self._fail().__await__()

    def __aiter__(self) -> _Down:
        return self

    async def __anext__(self) -> Any:
        raise self._error

    async def __aenter__(self) -> _Down:
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        return None


# one sample argument per annotation used by RedisClient's public methods
_SAMPLES: dict[str, Any] = {
    "str": "k",
    "int": 1,
    "float": 1.0,
    "Any": "v",
    "list[str]": ["k"],
    "dict[str, Any]": {"f": "v"},
    "dict[Any, float]": {"m": 1.0},
    "str | list[str]": "k",
}
# hset validates its arguments before it touches Redis: give it something to write
_EXTRA_KWARGS: dict[str, dict[str, Any]] = {"hset": {"mapping": {"f": "v"}}}
# the health probe reports instead of raising (its documented job)
_REPORTS_INSTEAD = {"health_check"}
# generators whose cleanup runs a second round trip; see the invariants file for what that hides
_PUBSUB = {"subscribe", "psubscribe"}


def redis_public_methods() -> list[str]:
    return sorted(
        name
        for name, member in vars(RedisClient).items()
        if not name.startswith("_") and callable(member)
    )


def redis_call(client: RedisClient, name: str) -> Any:
    """Call a public method with one sample value for every parameter that has no default."""
    method = getattr(client, name)
    args = [
        _SAMPLES[str(parameter.annotation)]
        for parameter in inspect.signature(method).parameters.values()
        if parameter.default is parameter.empty
    ]
    return method(*args, **_EXTRA_KWARGS.get(name, {}))


async def drive(call: Any) -> Any:
    """Run a coroutine, an async context manager or an async generator to its end."""
    if hasattr(call, "__aenter__"):
        async with call as value:
            return value
    if hasattr(call, "__anext__"):
        return [item async for item in call]
    return await call


# bug d865077: RedisClient methods swallowed connection errors and returned a default, so a
# cache outage looked like a miss (or like a successful write)
@pytest.mark.parametrize("name", redis_public_methods())
async def test_no_public_redis_method_swallows_an_outage(name: str) -> None:
    for error_type, metrics in itertools.product(
        (RedisConnectionError, RedisTimeoutError), (False, True)
    ):
        error = error_type("redis is down")
        down: Any = _Down(error)
        client = RedisClient(down, namespace="ns", enable_metrics=metrics, enable_logging=False)

        if name in _REPORTS_INSTEAD:
            with captured_events(redis_mod):
                assert await drive(redis_call(client, name)) is False
            continue
        with (
            captured_events(redis_mod),
            pytest.raises((CacheUnavailableError, error_type)) as raised,
        ):
            await drive(redis_call(client, name))
        if name not in _PUBSUB:
            assert type(raised.value) is CacheUnavailableError
            assert raised.value.__cause__ is error


# bug d865077: usage errors (WRONGTYPE, NOAUTH, ...) were swallowed together with outages
@pytest.mark.parametrize("name", redis_public_methods())
async def test_redis_usage_errors_propagate_unchanged(name: str) -> None:
    error = ResponseError("WRONGTYPE Operation against a key holding the wrong kind of value")
    down: Any = _Down(error)
    client = RedisClient(down, namespace="ns", enable_metrics=True, enable_logging=False)

    with captured_events(redis_mod):
        if name in _REPORTS_INSTEAD:
            assert await drive(redis_call(client, name)) is False
            return
        with pytest.raises(ResponseError) as raised:
            await drive(redis_call(client, name))
    assert raised.value is error


class _SteppingLock:
    """A redis lock whose round trips yield to the loop, so a holder can be cancelled in them."""

    def __init__(self, acquire: Any = True, release_error: Exception | None = None) -> None:
        self._acquire = acquire  # True, False, or the exception acquire() raises
        self._release_error = release_error
        self.held = False
        self.release_calls = 0

    async def acquire(self) -> bool:
        await asyncio.sleep(0)
        if isinstance(self._acquire, Exception):
            raise self._acquire
        self.held = bool(self._acquire)
        return self.held

    async def extend(self, additional_time: float) -> bool:
        return True

    async def release(self) -> None:
        self.release_calls += 1
        await asyncio.sleep(0)
        if self._release_error is not None:
            raise self._release_error


def _lock_client(lock: _SteppingLock) -> RedisClient:
    redis: Any = SimpleNamespace(lock=lambda name, **kwargs: lock)
    return RedisClient(redis, namespace="ns", enable_metrics=False, enable_logging=False)


def _stray_tasks() -> list[Any]:
    current = asyncio.current_task()
    return [t for t in asyncio.all_tasks() if t is not current and not t.done()]


class _BodyError(Exception):
    pass


ACQUIRE_OUTCOMES: dict[str, tuple[Any, Any]] = {
    # name -> (what acquire() does, what the caller of client.lock() sees)
    "held": (True, None),
    "busy": (False, TimeoutError),
    "down": (RedisConnectionError("refused"), CacheUnavailableError),
    "slow": (RedisTimeoutError("timed out"), CacheUnavailableError),
    "usage": (ResponseError("WRONGTYPE"), ResponseError),
}


async def _hold_lock(acquire: Any, auto_renew: bool, body_fails: bool, release_fails: bool) -> Any:
    lock = _SteppingLock(acquire, ResponseError("lock lost") if release_fails else None)
    raised: BaseException | None = None
    try:
        async with _lock_client(lock).lock(
            "job", timeout=10, auto_renew=auto_renew, renew_interval=3600
        ):
            if body_fails:
                raise _BodyError()
    except Exception as exc:  # noqa: BLE001 - compared with the expected type by the caller
        raised = exc
    return lock, raised


# bug 5915e48: lock() called release() for a lock it never acquired (a failed or raising
# acquire), which logged a misleading error on every contended lock
async def test_lock_is_released_exactly_when_it_was_acquired() -> None:
    grid = itertools.product(ACQUIRE_OUTCOMES, (False, True), (False, True), (False, True))
    for name, auto_renew, body_fails, release_fails in grid:
        acquire, expected = ACQUIRE_OUTCOMES[name]
        if name == "held" and body_fails:
            expected = _BodyError

        with captured_events(redis_mod):
            lock, raised = await _hold_lock(acquire, auto_renew, body_fails, release_fails)

        case = (name, auto_renew, body_fails, release_fails)
        assert type(raised) is (expected or type(None)), case
        assert lock.release_calls == int(lock.held), case
        assert _stray_tasks() == [], case


async def _cancel_holder_after(steps: int, auto_renew: bool) -> tuple[_SteppingLock, bool]:
    """Hold the lock in a task and cancel it after ``steps`` turns of the loop."""
    lock = _SteppingLock()

    async def hold() -> None:
        async with _lock_client(lock).lock(
            "job", timeout=10, auto_renew=auto_renew, renew_interval=3600
        ):
            await asyncio.sleep(0)
            await asyncio.sleep(0)

    task = asyncio.ensure_future(hold())
    for _ in range(steps):
        await asyncio.sleep(0)
    finished = task.done()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    return lock, finished


# bug 5915e48: a holder cancelled while lock() was stopping the renewal task never released
# the lock, which then stayed held until its TTL ran out
@pytest.mark.parametrize("auto_renew", [False, True])
async def test_lock_is_released_wherever_the_holder_is_cancelled(auto_renew: bool) -> None:
    # sweep the cancellation over every turn of the loop until the holder finishes untouched
    for steps in range(50):
        lock, finished = await _cancel_holder_after(steps, auto_renew)

        assert lock.release_calls == int(lock.held), f"cancelled after {steps} steps"
        assert _stray_tasks() == []
        if finished:
            break
    else:
        pytest.fail("the lock holder never finished")
    assert steps >= 4  # the sweep did cross acquire, the body, the renewal stop and release


class _PingClient:
    def __init__(self, error: Exception | None) -> None:
        self._error = error
        self.closed = 0

    async def ping(self) -> bool:
        if self._error is not None:
            raise self._error
        return True

    async def aclose(self) -> None:
        self.closed += 1


async def _init_redis(url: str, error: Exception | None) -> tuple[Any, Any, Any, Any]:
    """Run init_redis_client against a fake pool; returns (pool, log events, raised, globals)."""
    pool = _PingClient(error)
    fake_settings = SimpleNamespace(
        redis=SimpleNamespace(url=url, max_connections=10, namespace="ns", default_ttl=300)
    )
    fake_aioredis = SimpleNamespace(from_url=lambda *args, **kwargs: pool)
    raised: BaseException | None = None
    with contextlib.ExitStack() as stack:
        events = stack.enter_context(captured_events(redis_mod))
        stack.enter_context(mock.patch.object(redis_mod, "settings", fake_settings))
        stack.enter_context(mock.patch.object(redis_mod, "aioredis", fake_aioredis))
        stack.enter_context(mock.patch.object(redis_mod, "_redis_client", None))
        stack.enter_context(mock.patch.object(redis_mod, "_cache_instance", None))
        try:
            await redis_mod.init_redis_client()
        except Exception as exc:  # noqa: BLE001 - returned for the caller to assert on
            raised = exc
        state = (redis_mod._redis_client, redis_mod._cache_instance)
    return pool, events, raised, state


PING_ERRORS: dict[str, tuple[Callable[[], Exception], Any]] = {
    "refused": (lambda: RedisConnectionError("Error 61 connecting. Connection refused."), None),
    "timeout": (lambda: RedisTimeoutError("Timeout connecting to server"), None),
    "noauth": (lambda: ResponseError("NOAUTH Authentication required."), ResponseError),
    "oserror": (lambda: OSError("network unreachable"), OSError),
}
PASSWORDS = st.text(st.characters(min_codepoint=33, max_codepoint=126), min_size=8, max_size=16)


def _url(scheme: str, user: str, password: str, tail: str) -> str:
    return f"{scheme}://{user}:{quote(password, safe='')}@{tail}"


# bug 5915e48: a failed startup ping leaked the connection pool it had just created (one pool
# per health-probe retry while Redis was down)
@hyp_settings(max_examples=30)
@given(failure=st.sampled_from(sorted(PING_ERRORS)), attempts=st.integers(1, 3))
async def test_failed_redis_init_closes_its_pool_and_leaves_no_singleton(
    failure: str, attempts: int
) -> None:
    make_error, surfaced_as = PING_ERRORS[failure]
    for _ in range(attempts):
        pool, _, raised, state = await _init_redis("redis://cache.internal:6379/0", make_error())

        assert type(raised) is (surfaced_as or CacheUnavailableError)
        assert pool.closed == 1
        assert state == (None, None)


# bug 5915e48: init_redis_client logged the whole Redis URL, password included
@hyp_settings(max_examples=40)
@given(
    scheme=st.sampled_from(("redis", "rediss")),
    user=st.sampled_from(("", "default", "app")),
    password=PASSWORDS,
    failure=st.none() | st.sampled_from(sorted(PING_ERRORS)),
)
async def test_redis_init_never_logs_the_url_password(
    scheme: str, user: str, password: str, failure: str | None
) -> None:
    url = _url(scheme, user, "pw~" + password, "cache.internal:6379/0")
    error = PING_ERRORS[failure][0]() if failure else None

    _, events, raised, _ = await _init_redis(url, error)

    logged = repr(events)
    assert events and (raised is None) == (failure is None)
    assert "pw~" not in logged
    assert quote(password, safe="") not in logged and password not in logged
    assert "cache.internal:6379/0" in logged or failure is not None


# --------------------------------------------------------------------------------------
# Part F - outbound HTTP client bugs
# --------------------------------------------------------------------------------------

TYPED_ERRORS: dict[int, type] = {
    401: AuthenticationError,
    403: AuthenticationError,
    404: NotFoundError,
    429: RateLimitError,
    500: ServerError,
    502: ServerError,
    503: ServerError,
    504: ServerError,
}


# bug 4063c0e: the typed error of an HTTP error status (NotFoundError, RateLimitError, ...) was
# caught by the catch-all and re-raised as a generic "Unexpected error" without its status
async def test_every_error_status_surfaces_as_its_typed_error() -> None:
    current = {"status": 400}
    http = _MockHTTP(lambda request: httpx.Response(current["status"], json={"message": "nope"}))
    with mock.patch.object(api_base, "RetryTransport", http.transport_factory):
        client = BaseAPIClient(
            "https://api.example.com",
            max_retries=0,
            retry_delay=0,
            circuit_breaker=SREBreaker("prop", request=10**9),
        )
        try:
            for status, send in itertools.product(range(400, 600), (client.get, client.post)):
                current["status"] = status
                with pytest.raises(APIError) as raised:
                    await send("/things/1")

                error = raised.value
                assert error.status_code == status
                assert error.response is not None and error.response.status_code == status
                assert error.message == "nope"
                assert type(error) is TYPED_ERRORS.get(status, APIError), status
        finally:
            await client.close()
    assert len(http.requests) == 400


# --------------------------------------------------------------------------------------
# Part G - gRPC bugs
# --------------------------------------------------------------------------------------

METHOD = "/prop.Svc/Call"
HEALTH_CHECK = "/grpc.health.v1.Health/Check"
REQUEST_IDS = st.text("abcdefghijklmnopqrstuvwxyz0123456789-", min_size=1, max_size=36)


class _CapturedServer:
    """Stands in for grpc.aio.server(): records what create_server() wires into it."""

    def __init__(self, interceptors: Any = None, options: Any = None, **kwargs: Any) -> None:
        self.interceptors = tuple(interceptors or ())
        self.generic_handlers: list[Any] = []

    def add_generic_rpc_handlers(self, handlers: Any) -> None:
        self.generic_handlers.extend(handlers)

    def add_registered_method_handlers(self, service_name: str, method_handlers: Any) -> None:
        return None

    def add_insecure_port(self, address: str) -> int:
        return 0


class _Context:
    """A servicer context: abort() records the status and raises grpc's AbortError."""

    def __init__(self) -> None:
        self.trailing: tuple[tuple[str, str], ...] = ()
        self.aborts: list[tuple[Any, str]] = []

    def peer(self) -> str:
        return "ipv4:127.0.0.1:50000"

    def set_trailing_metadata(self, metadata: Any) -> None:
        self.trailing = tuple(metadata)

    async def abort(self, code: Any, details: str = "", trailing_metadata: Any = ()) -> None:
        self.aborts.append((code, details))
        raise grpc.aio.AbortError(details)


async def production_server() -> _CapturedServer:
    """What the production create_server() builds: its interceptor chain and its services."""
    with mock.patch.object(grpc.aio, "server", _CapturedServer):
        server: Any = await grpc_server.create_server()
    captured: _CapturedServer = server
    return captured


async def call_through(
    server: _CapturedServer,
    handler: Any,
    context: _Context,
    *,
    request: Any = b"",
    method: str = METHOD,
    metadata: tuple[tuple[str, str], ...] = (),
) -> Any:
    """Invoke a unary handler through the interceptor chain, first interceptor outermost."""
    details = SimpleNamespace(method=method, invocation_metadata=metadata)

    async def terminal(_details: Any) -> Any:
        return handler

    continuation: Any = terminal
    for interceptor in reversed(server.interceptors):
        continuation = functools.partial(interceptor.intercept_service, continuation)
    wrapped = await continuation(details)
    with captured_events(grpc_exceptions, grpc_logging):
        return await wrapped.unary_unary(request, context)


def unary_raising(exc: BaseException) -> Any:
    async def behavior(request: Any, context: Any) -> Any:
        raise exc

    return grpc.unary_unary_rpc_method_handler(behavior)


SERVER_SIDE = ("INTERNAL", "UNAVAILABLE", "DEADLINE_EXCEEDED", "UNKNOWN", "DATA_LOSS")


# bug 4063c0e: not-found business codes aborted as FAILED_PRECONDITION over gRPC while HTTP
# answered 404 (the two transports kept separate, drifting tables)
@needs_grpc
async def test_grpc_and_http_agree_on_every_business_code() -> None:
    server = await production_server()
    for code in BusinessCode:
        context = _Context()
        handler = unary_raising(BusinessException(code=code.value, message="nope"))
        with pytest.raises(grpc.aio.AbortError):
            await call_through(server, handler, context)

        declared = transport_status(code)
        status, details = context.aborts[0]
        assert len(context.aborts) == 1 and details == "nope"
        assert status is grpc.StatusCode[declared.grpc], code
        assert status is not grpc.StatusCode.OK
        assert (status is grpc.StatusCode.NOT_FOUND) == (declared.http == 404), code
        assert (status.name in SERVER_SIDE) == (declared.http >= 500), code
        assert dict(context.trailing)["x-biz-code"] == str(code.value)


# bug 5915e48: the error trailers replaced the ones the request-id interceptor had set, so a
# failed call lost its x-request-id
@needs_grpc
@hyp_settings(max_examples=40)
@given(
    request_id=st.none() | REQUEST_IDS,
    failure=st.sampled_from(sorted(BusinessCode)) | st.text(max_size=20),
)
async def test_error_trailers_always_carry_the_request_id(
    request_id: str | None, failure: Any
) -> None:
    server = await production_server()
    seen: list[str | None] = []

    async def behavior(request: Any, context: Any) -> Any:
        seen.append(get_request_id())
        if isinstance(failure, BusinessCode):
            raise BusinessException(code=failure.value, message="nope")
        raise RuntimeError(failure)

    context = _Context()
    metadata = () if request_id is None else ((REQUEST_ID_META_KEY, request_id),)
    with pytest.raises(grpc.aio.AbortError):
        await call_through(
            server, grpc.unary_unary_rpc_method_handler(behavior), context, metadata=metadata
        )

    assert seen[0] and (request_id is None or seen[0] == request_id)
    assert dict(context.trailing)[REQUEST_ID_META_KEY] == seen[0]
    assert "x-biz-code" in dict(context.trailing)


# bug 5915e48: a servicer's own context.abort(status) was caught as an unknown exception and
# aborted a second time as INTERNAL
@needs_grpc
async def test_servicer_abort_keeps_its_status_for_every_status_code() -> None:
    server = await production_server()
    for status in grpc.StatusCode:

        async def behavior(request: Any, context: Any, status: Any = status) -> Any:
            await context.abort(status, "decided by the servicer")

        context = _Context()
        with pytest.raises(grpc.aio.AbortError):
            await call_through(server, grpc.unary_unary_rpc_method_handler(behavior), context)

        assert context.aborts == [(status, "decided by the servicer")]
        assert "x-biz-code" not in dict(context.trailing)


# bug 5915e48: the sync HealthServicer returned a plain object the aio interceptors could not
# await, so every health check answered INTERNAL
@needs_grpc
@hyp_settings(max_examples=30)
@given(service=st.text(max_size=20))
async def test_health_check_through_the_production_chain_never_answers_internal(
    service: str,
) -> None:
    server = await production_server()
    details = SimpleNamespace(method=HEALTH_CHECK, invocation_metadata=())
    handler = server.generic_handlers[0].service(details)
    context = _Context()
    request = health_pb2.HealthCheckRequest(service=service)

    try:
        reply = await call_through(server, handler, context, request=request, method=HEALTH_CHECK)
    except grpc.aio.AbortError:
        reply = None

    if service == "":
        assert reply is not None and reply.status == health_pb2.HealthCheckResponse.SERVING
        assert context.aborts == []
    else:
        assert [code for code, _ in context.aborts] == [grpc.StatusCode.NOT_FOUND]


class _MainServer:
    def __init__(self) -> None:
        self.terminated = asyncio.Event()
        self.stop_calls: list[Any] = []

    async def start(self) -> None:
        return None

    async def wait_for_termination(self) -> None:
        await self.terminated.wait()

    async def stop(self, grace: Any = None) -> None:
        self.stop_calls.append(grace)


async def _run_grpc_main(trigger: Any, grace: float) -> tuple[_MainServer, dict[Any, Any], bool]:
    """Run grpc_main.main() with a fake server and fire ``trigger`` (a signal, or None)."""
    server = _MainServer()
    handlers: dict[Any, Callable[[], Any]] = {}
    loop = asyncio.get_running_loop()
    grpc_settings = grpc_main.settings.grpc
    patches: tuple[Any, ...] = (
        mock.patch.object(grpc_main, "create_server", mock.AsyncMock(return_value=server)),
        mock.patch.object(grpc_main, "configure_logging"),
        mock.patch.object(grpc_settings, "enabled", True),
        mock.patch.object(grpc_settings, "shutdown_grace_seconds", grace),
        mock.patch.object(loop, "add_signal_handler", handlers.__setitem__),
    )
    with contextlib.ExitStack() as stack:
        for patch in patches:
            stack.enter_context(patch)
        stack.enter_context(captured_events(grpc_main))
        task = asyncio.ensure_future(grpc_main.main())
        for _ in range(5):
            await asyncio.sleep(0)
        fire = handlers.get(trigger, server.terminated.set) if trigger else server.terminated.set
        registered = trigger is None or trigger in handlers
        fire()
        await asyncio.wait_for(task, timeout=5)
    return server, handlers, registered


# bug 4063c0e: only Ctrl-C drained in-flight RPCs; SIGTERM (docker stop, orchestrators) killed
# the server without the grace period
@needs_grpc
@hyp_settings(max_examples=30)
@given(
    trigger=st.sampled_from((signal.SIGTERM, signal.SIGINT, None)),
    grace=st.floats(0, 60, allow_nan=False),
)
async def test_grpc_main_drains_with_the_configured_grace_on_every_stop_signal(
    trigger: Any, grace: float
) -> None:
    server, handlers, registered = await _run_grpc_main(trigger, grace)

    assert registered, f"no handler registered for {trigger!r}"
    assert {signal.SIGTERM, signal.SIGINT} <= set(handlers)
    assert server.stop_calls == [grace]


# --------------------------------------------------------------------------------------
# Part H - health probe and Celery bugs
# --------------------------------------------------------------------------------------

CHECK_NAMES = ("database", "redis", "storage")


def _scripted_check(name: str, behaviour: Any) -> Callable[..., Any]:
    async def check(timeout: float = 0.0) -> DependencyHealth:
        if isinstance(behaviour, DependencyStatus):
            return DependencyHealth(name=name, status=behaviour, latency_ms=0.0)
        raise behaviour("driver detail that must not leak")

    return check


# bug 5915e48: full_health_check reported a cancelled probe as a failed dependency (and so
# swallowed the cancellation of the request that was running it)
async def test_full_health_check_over_every_combination_of_probe_outcomes() -> None:
    behaviours = tuple(DependencyStatus) + (RuntimeError, asyncio.CancelledError)
    failed, ok = DependencyStatus.FAILED, DependencyStatus.OK
    for combo in itertools.product(behaviours, repeat=len(CHECK_NAMES)):
        checks: dict[str, Any] = {
            f"check_{name}": _scripted_check(name, behaviour)
            for name, behaviour in zip(CHECK_NAMES, combo)
        }
        with captured_events(health_module), mock.patch.multiple(health_module, **checks):
            if asyncio.CancelledError in combo:
                with pytest.raises(asyncio.CancelledError):
                    await health_module.full_health_check()
                continue
            report = await health_module.full_health_check()

        expected = [b if isinstance(b, DependencyStatus) else failed for b in combo]
        assert [c.name for c in report.checks] == list(CHECK_NAMES), combo
        assert [c.status for c in report.checks] == expected, combo
        assert report.status == (failed if failed in expected else ok), combo
        assert report.is_ready == (failed not in expected), combo
        assert "driver detail" not in repr(report.to_dict())


# bug 5915e48: the Celery startup log printed the broker and result-backend URLs with their
# passwords
@needs_celery
@hyp_settings(max_examples=40)
@given(
    scheme=st.sampled_from(("redis", "rediss", "amqp")),
    user=st.sampled_from(("", "default", "celery")),
    broker_password=PASSWORDS,
    backend_password=PASSWORDS,
)
def test_celery_startup_log_never_contains_a_url_password(
    scheme: str, user: str, broker_password: str, backend_password: str
) -> None:
    conf = SimpleNamespace(
        broker_url=_url(scheme, user, "pw~" + broker_password, "broker.internal:6379/0"),
        result_backend=_url(scheme, user, "pw~" + backend_password, "backend.internal:6379/1"),
    )

    with captured_events(celery_config) as events:
        celery_config._log_configuration(SimpleNamespace(conf=conf))

    logged = repr(events)
    assert "broker.internal" in logged and "backend.internal" in logged
    assert "pw~" not in logged
    for password in (broker_password, backend_password):
        assert password not in logged and quote(password, safe="") not in logged
