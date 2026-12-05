"""Implicit invariants of messaging, cache, outbound HTTP, gRPC and background tasks.

Each test states one invariant the code relies on or promises without a type enforcing it, and
carries the strongest status it can honestly defend (``# invariant [STATUS]: ...``):

- PROVED-EXHAUSTIVE: the real code ran on every element of a finite domain read from the code.
- PROVED-MODEL: every reachable state of the real object was explored, within stated bounds.
- PROVED-STATIC: true by construction; the test asserts that the mechanism is in place.
- TESTED: a Hypothesis property over an unbounded domain, or a complete run over a domain that
  is listed by hand (``TESTED; exhaustive over ...``). Evidence, not proof.
- COUNTEREXAMPLE: the invariant is false at HEAD. The test asserts the invariant and is marked
  ``xfail(strict=True, raises=AssertionError)``: only the invariant's own assertion counts as the
  expected failure, and the test turns red on the day the code is fixed. Qualifiers after the
  semicolon say what kind of finding it is: ``deliberate, pinned by <test>`` (an existing test
  asserts the opposite on purpose: a decision for the owner, not a defect), ``latent, <why>``
  (nothing in this repository reaches it today; a product built on it would) and
  ``unverified on real Redis`` (seen against a stand-in only).

The Kafka simulation, the fake clients and the gRPC chain helpers are imported from
``test_property_messaging_cache_bugs.py``. Nothing here needs a broker, Redis or the network.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import copy
import fnmatch
import functools
import inspect
import itertools
import json
import math
import random
import ssl
import threading
import warnings
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest import mock
from urllib.parse import quote

import httpx
import pytest
from hypothesis import assume, given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule
from redis.exceptions import ConnectionError as RedisConnectionError

from core.config import KafkaSettings
from infrastructure.external import circuit_breaker as breaker_module
from infrastructure.external.api_clients import base as api_base
from infrastructure.external.api_clients.base import (
    APIError,
    BaseAPIClient,
    HTTPMethod,
    ServerError,
)
from infrastructure.external.cache import redis_client as redis_mod
from infrastructure.external.cache.redis_client import (
    CachePatterns,
    CacheUnavailableError,
    RedisClient,
)
from infrastructure.external.circuit_breaker import CircuitBreakerOpenError, SREBreaker
from infrastructure.external.messaging.base import Envelope, HandleResult
from infrastructure.external.messaging.config import (
    KafkaConfig,
    ProducerTuning,
    RetryConfig,
    RetryLayer,
    SASLConfig,
    TLSConfig,
)
from infrastructure.external.messaging.config_builder import messaging_config_from_settings
from infrastructure.external.messaging.exceptions import SerializationError
from infrastructure.external.messaging.middlewares.retry import RetryPolicy
from infrastructure.external.messaging.providers.aiokafka import _client_config as client_config
from infrastructure.external.messaging.providers.aiokafka._offsets import (
    OffsetTracker,
    PartitionKey,
)
from infrastructure.external.messaging.serializers.json import JsonSerializer
from tests.test_api_client_request import _MockHTTP
from tests.test_property_messaging_cache_bugs import (
    BOOTSTRAP,
    DLQ_TOPIC,
    DROP_OUTCOMES,
    JSON_VALUES,
    METHOD,
    PASSWORDS,
    RETRY,
    RETRY_OUTCOMES,
    TOPIC,
    TYPED_ERRORS,
    Plan,
    PubControl,
    Scenario,
    Sim,
    SimFailure,
    _Context,
    _Down,
    _hold_lock,
    _PingClient,
    aiokafka,
    build_consumer,
    captured_events,
    celery_config,
    check_clients,
    check_commits,
    drive,
    grpc,
    grpc_exceptions,
    grpc_logging,
    needs_celery,
    needs_grpc,
    needs_kafka,
    offline_publisher,
    production_server,
    run_sim,
    sim_patches,
    start_sim,
)

# Celery is an optional extra: the two tests that need it skip without it.
try:
    from celery import Celery
    from celery.exceptions import AlwaysEagerIgnored

    from infrastructure.tasks.utils import dispatcher as dispatcher_module
except ImportError:  # pragma: no cover
    Celery = None

# --------------------------------------------------------------------------------------
# Part A - OffsetTracker: which offsets are pending, and when a batched commit is due
# --------------------------------------------------------------------------------------

KEYS: tuple[PartitionKey, ...] = (("orders", 0), ("orders", 1))
# records one partition delivers per ownership in the bounded exploration
MODEL_MAX_OFFSET = 2


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class TrackedGroup:
    """The real OffsetTracker, driven the way AiokafkaConsumer drives it, next to a ghost of
    what the consumer group saw. ``check`` compares the tracker with the ghost."""

    def __init__(self, every_n: int, interval_ms: int) -> None:
        self.every_n = max(1, every_n)
        self.interval_s = max(0, interval_ms) / 1000
        self.clock = _Clock()
        self.tracker = OffsetTracker(every_n, interval_ms, clock=self.clock)
        # next offset each owned partition delivers / offsets the group coordinator holds
        self.position: dict[PartitionKey, int] = {}
        self.group: dict[PartitionKey, int] = {}
        # spec: offsets handled but not committed yet, and the batch counters
        self.pending: dict[PartitionKey, int] = {}
        self.since = 0
        self.attempt_at = 0.0

    def next_offset(self, key: PartitionKey) -> int:
        return self.position.get(key, self.group.get(key, 0))

    def handle(self, key: PartitionKey, transactional: bool) -> None:
        """One record settled (consumer.py _settle / _requeue). A transactional requeue commits
        the record's offset itself (_requeue_in_transaction)."""
        offset = self.next_offset(key)
        self.tracker.processed(*key, offset)
        self.position[key] = offset + 1
        self.pending[key] = offset + 1
        self.since += 1
        if transactional:
            self.tracker.mark_committed({key: offset + 1})
            self._committed({key: offset + 1})

    def tick(self, seconds: float) -> None:
        self.clock.now += seconds

    def flush(self, ok: bool) -> None:
        """A full commit attempt (consumer.py _commit_offsets without keys)."""
        self.tracker.attempted()
        self.since, self.attempt_at = 0, self.clock.now
        self._commit(self.tracker.uncommitted(), ok)

    def revoke(self, key: PartitionKey, ok: bool) -> None:
        """The partition leaves (consumer.py _release_partitions): flush it, then forget it."""
        offsets = self.tracker.uncommitted([key])
        assert set(offsets) <= {key}
        self._commit(offsets, ok)
        self.tracker.forget([key])
        # whoever owns the partition next starts from the group's offset
        self.pending.pop(key, None)
        self.position.pop(key, None)

    def _commit(self, offsets: dict[PartitionKey, int], ok: bool) -> None:
        for key, offset in offsets.items():
            # never backwards, never a repeat, never beyond a handled record
            assert self.group.get(key, 0) < offset <= self.position[key]
        if ok:
            self.tracker.mark_committed(offsets)
            self._committed(offsets)

    def _committed(self, offsets: dict[PartitionKey, int]) -> None:
        self.group.update(offsets)
        for key in offsets:
            del self.pending[key]

    def check(self) -> None:
        assert self.tracker.uncommitted() == self.pending
        waited = self.clock.now - self.attempt_at >= self.interval_s
        due = self.since >= self.every_n or (waited and bool(self.pending))
        assert self.tracker.commit_due() is due

    def state(self) -> tuple[Any, ...]:
        """The real tracker's state plus the group's. The two batch counters are cut off where
        commit_due() stops telling them apart (it only compares them with >=)."""
        tracker = self.tracker
        return (
            tuple(sorted(self.position.items())),
            tuple(sorted(self.group.items())),
            tuple(sorted(tracker.next_offsets.items())),
            tuple(sorted(tracker._committed.items())),
            min(tracker._since_attempt, tracker._every_n),
            self.clock.now - tracker._last_attempt >= tracker._interval_s,
        )


def _moves(group: TrackedGroup) -> Iterator[tuple[Any, ...]]:
    for key in KEYS:
        if group.next_offset(key) < MODEL_MAX_OFFSET:
            yield ("handle", key, False)
            yield ("handle", key, True)
        yield ("revoke", key, False)
        yield ("revoke", key, True)
    yield ("flush", False)
    yield ("flush", True)
    if group.clock.now - group.attempt_at < group.interval_s:
        yield ("tick", group.interval_s)


def _explore(every_n: int, interval_ms: int) -> tuple[int, int]:
    """Breadth-first over every state the tracker can reach; returns (states, transitions)."""
    start = TrackedGroup(every_n, interval_ms)
    start.check()
    seen = {start.state()}
    frontier = [start]
    transitions = 0
    while frontier:
        reached = []
        for group in frontier:
            for name, *args in _moves(group):
                twin = copy.deepcopy(group)
                getattr(twin, name)(*args)
                twin.check()
                transitions += 1
                if twin.state() not in seen:
                    seen.add(twin.state())
                    reached.append(twin)
        frontier = reached
    return len(seen), transitions


# invariant [PROVED-MODEL]: in every reachable state of the real OffsetTracker, uncommitted() is
# exactly the handled-but-uncommitted offsets, commit_due() is exactly the documented batch rule,
# and no commit it offers moves the group backwards or past a handled record
def test_offset_tracker_is_consistent_in_every_reachable_state() -> None:
    total = 0
    for every_n, interval_ms in itertools.product((1, 2, 3), (0, 1000)):
        states, transitions = _explore(every_n, interval_ms)
        assert transitions > states > 100
        total += states
    assert total > 2000


MACHINE_KEYS = st.tuples(st.sampled_from(("orders", "orders.retry.a")), st.integers(0, 2))


class OffsetTrackerMachine(RuleBasedStateMachine):
    """The model check without its bounds: any partitions, offsets, tick lengths and settings."""

    @initialize(every_n=st.integers(-1, 5), interval_ms=st.sampled_from((-5, 0, 500, 2000)))
    def configure(self, every_n: int, interval_ms: int) -> None:
        self.group = TrackedGroup(every_n, interval_ms)

    @rule(key=MACHINE_KEYS, transactional=st.booleans())
    def handle(self, key: PartitionKey, transactional: bool) -> None:
        self.group.handle(key, transactional)

    @rule(seconds=st.floats(0, 3))
    def tick(self, seconds: float) -> None:
        self.group.tick(seconds)

    @rule(ok=st.booleans())
    def flush(self, ok: bool) -> None:
        self.group.flush(ok)

    @rule(key=MACHINE_KEYS, ok=st.booleans())
    def revoke(self, key: PartitionKey, ok: bool) -> None:
        self.group.revoke(key, ok)

    @invariant()
    def tracker_agrees_with_the_group(self) -> None:
        self.group.check()


# invariant [TESTED]: the same three OffsetTracker laws for arbitrary partitions, offsets, tick
# lengths and batch settings (including the clamped every_n <= 0 and interval < 0)
TestOffsetTrackerMachine = OffsetTrackerMachine.TestCase
TestOffsetTrackerMachine.settings = hyp_settings(max_examples=60, stateful_step_count=30)

# --------------------------------------------------------------------------------------
# Part B - consumer delivery: the retry chain, and what a handler can do to the loop
# --------------------------------------------------------------------------------------


# invariant [TESTED]: a message whose handler keeps failing is handled once per retry tier (plus
# once per rejected forward), in tier order and not before each tier's delay, then lands in the
# DLQ exactly once; payload, key and custom headers survive every hop
@needs_kafka
@hyp_settings(max_examples=60)
@given(
    delays=st.lists(st.sampled_from((0, 300, 700, 5000)), min_size=1, max_size=3),
    outcome=st.sampled_from(RETRY_OUTCOMES),
    send_failures=st.integers(0, 2),
    neighbours=st.integers(0, 2),
    transactional=st.booleans(),
    commit_every_n=st.sampled_from((1, 2, 100)),
)
def test_a_message_that_keeps_failing_visits_every_retry_tier_once_then_the_dlq(
    delays: list[int],
    outcome: str,
    send_failures: int,
    neighbours: int,
    transactional: bool,
    commit_every_n: int,
) -> None:
    layers = [RetryLayer(f"retry.{index}", delay) for index, delay in enumerate(delays)]
    retry = RetryConfig(layers=layers, dlq_suffix="dead")
    topics = (TOPIC,) + tuple(f"{TOPIC}.{layer.suffix}" for layer in layers)
    main = (Plan(outcome, send_failures=send_failures),) + (Plan("ack"),) * neighbours
    scenario = Scenario(
        partitions=(main,) + ((),) * len(layers),
        topics=topics,
        loopback=True,
        transactional=transactional,
        commit_every_n=commit_every_n,
    )

    sim = run_sim(scenario, retry=retry)

    assert sim.error is None and sim.violations == []
    first = sim.logs[aiokafka.TopicPartition(TOPIC, 0)][0]
    hops = [p for p in sim.produced if p.key == first.key]
    assert [hop.topic for hop in hops] == list(topics[1:]) + [f"{TOPIC}.dead"]
    assert [hop.headers["x-attempts"] for hop in hops] == [
        b"%d" % n for n in range(1, len(hops) + 1)
    ]
    for hop, delay in zip(hops, delays):
        assert hop.headers["x-retry-not-before"] == b"%d" % (hop.at_ms + delay)
    for hop in hops:
        assert hop.headers["x-original-topic"] == TOPIC.encode()
        assert (hop.value, hop.headers["x-custom"]) == (first.value, first.key)
    visits = [h for h in sim.handled if h.key == first.key]
    assert len(visits) == len(topics) + send_failures
    assert all(v.at_ms >= int(v.headers.get("x-retry-not-before", b"0")) for v in visits)
    check_commits(sim)


def _fate(sim: Sim, key: bytes) -> str:
    """What became of the first record of the main partition."""
    if sim.error is not None:
        return "consumer stopped"
    if any(p.key == key for p in sim.produced):
        return "forwarded"
    committed = sim.committed.get(aiokafka.TopicPartition(TOPIC, 0), 0)
    return "committed" if committed > 0 else "left for redelivery"


# invariant [COUNTEREXAMPLE; only for a handler that breaks its typed contract (base.py:76);
# latent, no in-repo consumer]: what happens to a record never depends on the records behind it
@needs_kafka
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; only for a handler that breaks its typed contract; latent, no"
    " in-repo consumer: a handler that returns None leaves its record neither acked, retried nor"
    " dead-lettered; alone it is redelivered, but the next acked record commits past it",
)
def test_the_fate_of_a_record_does_not_depend_on_its_successor() -> None:
    for returned in (None, True, "ACK"):

        def decide(sim: Sim, env: Envelope, returned: Any = returned) -> Any:
            return returned if env.key == b"orders/0/0" else HandleResult.ACK

        alone = run_sim(Scenario(partitions=((Plan(),),)), decide)
        followed = run_sim(Scenario(partitions=((Plan(), Plan()),)), decide)

        assert _fate(alone, b"orders/0/0") == _fate(followed, b"orders/0/0"), returned


def _start_on_a_thread(sim: Sim, consumer: Any, wait_s: float) -> tuple[bool, list[Any]]:
    """Run start() on a thread; True when it is still blocked after ``wait_s``."""
    outcome: list[Any] = []

    def run() -> None:
        try:
            consumer.start(sim.handler)
        except BaseException as exc:  # noqa: B036 - how start() ended is what is under test
            outcome.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    with sim_patches(sim):
        thread.start()
        thread.join(wait_s)
        hung = thread.is_alive()
        if hung and consumer._run_future is not None:
            # nothing will ever complete the future start() waits on: fail it so the thread ends
            consumer._run_future.set_exception(SimFailure("start() was still blocked"))
            thread.join(5)
    return hung, outcome


# invariant [COUNTEREXAMPLE; latent, no in-repo consumer]: start() ends once its consume loop is
# over, however a handler ends
@needs_kafka
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; latent, no in-repo consumer: a handler that raises SystemExit kills"
    " the consumer's loop thread; the clients are closed but start() blocks forever",
)
def test_start_ends_when_a_handler_raises_system_exit() -> None:
    sim = Sim(Scenario(partitions=((Plan("exit"),),)))
    consumer = build_consumer(sim)

    hung, outcome = _start_on_a_thread(sim, consumer, wait_s=0.4)

    # the loop did close its clients on the way out; only the caller of start() is never told
    check_clients(sim)
    assert not hung, outcome


# invariant [COUNTEREXAMPLE; deliberate, pinned by
# tests/test_aiokafka_consumer_start.py::test_drop_on_retry_topic_uses_retry_topic_dlq_name and
# ::test_deserialization_failure_on_retry_topic_uses_retry_topic_dlq_name; latent, no in-repo
# consumer]: every dead letter of a topic lands in that topic's one DLQ. env.example:243-244
# documents exactly one ("then the <topic>.<RETRY_DLQ_SUFFIX> dead-letter topic"), so the finding
# is that the documentation and the pinned behaviour disagree
@needs_kafka
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; deliberate, pinned by tests/test_aiokafka_consumer_start.py::"
    "test_drop_on_retry_topic_uses_retry_topic_dlq_name; latent, no in-repo consumer: a record"
    " dropped (or undecodable) on a retry tier is sent to orders.retry.a.dlq, not to the"
    " orders.dlq that retry exhaustion uses and env.example:243-244 documents",
)
def test_every_dead_letter_of_a_topic_lands_in_its_one_dlq_topic() -> None:
    sources = (TOPIC,) + tuple(f"{TOPIC}.{layer.suffix}" for layer in RETRY.layers)
    dead_letter_topics = set()
    for source, outcome in itertools.product(sources, DROP_OUTCOMES):
        sim = run_sim(Scenario(partitions=((Plan(outcome),),), topics=(source,)))
        dead_letter_topics |= {p.topic for p in sim.produced}
    exhausted = run_sim(Scenario(partitions=((Plan("retry"),),), topics=(sources[-1],)))
    dead_letter_topics |= {p.topic for p in exhausted.produced}

    assert dead_letter_topics == {DLQ_TOPIC}


TOPIC_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789.-_"
SUFFIX = st.text(TOPIC_CHARS, min_size=1, max_size=8)


def _overlap(one: str, other: str) -> bool:
    """True when a topic that ends in one suffix also ends in the other."""
    return ("." + one).endswith("." + other) or ("." + other).endswith("." + one)


def _walk(policy: RetryPolicy, topic: str, hops: int) -> list[Any]:
    """Follow next_for_retry from ``topic`` until the DLQ, for at most ``hops`` decisions."""
    decisions = []
    for _ in range(hops):
        decision = policy.next_for_retry(topic)
        decisions.append(decision)
        if decision.is_dlq:
            break
        topic = decision.next_topic
    return decisions


# invariant [TESTED]: with suffixes that cannot be mistaken for one another, the retry chain of
# any topic visits each layer once, in order, with that layer's delay, and then the DLQ
@hyp_settings(max_examples=150)
@given(
    main=st.text(TOPIC_CHARS, min_size=1, max_size=12),
    layers=st.lists(st.tuples(SUFFIX, st.integers(0, 10**7)), min_size=1, max_size=4),
    dlq=SUFFIX,
)
def test_retry_chain_visits_each_layer_in_order_then_the_dlq(
    main: str, layers: list[tuple[str, int]], dlq: str
) -> None:
    suffixes = [suffix for suffix, _ in layers] + [dlq]
    assume(not any(_overlap(a, b) for a, b in itertools.combinations(suffixes, 2)))
    assume(not any(main.endswith("." + suffix) for suffix in suffixes))
    config = RetryConfig(layers=[RetryLayer(s, delay) for s, delay in layers], dlq_suffix=dlq)
    policy = RetryPolicy(config)

    decisions = _walk(policy, main, hops=len(layers) + 5)

    expected = [(f"{main}.{suffix}", delay, False) for suffix, delay in layers]
    expected.append((f"{main}.{dlq}", 0, True))
    assert [(d.next_topic, d.delay_ms, d.is_dlq) for d in decisions] == expected
    for index, decision in enumerate(decisions):
        assert policy.analyze_topic(decision.next_topic) == (main, index)


# invariant [COUNTEREXAMPLE; latent, no in-repo consumer]: every retry-layer setting the config
# builder accepts ends in the DLQ
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; latent, no in-repo consumer: KAFKA__RETRY_LAYERS='retry:1000,"
    "retry:5000' is accepted, and a failing message then cycles on orders.retry forever instead"
    " of reaching the DLQ",
)
def test_every_accepted_retry_layer_setting_ends_in_the_dlq() -> None:
    for raw in ("retry:1000,retry:5000", "retry:1000,slow.retry:5000"):
        config = messaging_config_from_settings(KafkaSettings(retry_layers=raw))

        decisions = _walk(RetryPolicy(config.retry), TOPIC, hops=len(config.retry.layers) + 1)

        assert decisions[-1].is_dlq, raw


# invariant [COUNTEREXAMPLE; latent, env settings cannot produce an empty layer list]: a retry
# config without layers dead-letters a failed record at once
@needs_kafka
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; latent, env settings cannot produce an empty layer list: with"
    " RetryConfig(layers=[]) the first RETRY raises IndexError out of start() and the consumer"
    " stops",
)
def test_a_retry_config_without_layers_dead_letters_at_once() -> None:
    no_layers = RetryConfig(layers=[], dlq_suffix="dlq")

    sim = run_sim(Scenario(partitions=((Plan("retry"),),)), retry=no_layers)

    assert sim.error is None
    assert [p.topic for p in sim.produced] == [DLQ_TOPIC]


HEADER_NAMES = st.text("abcdefghijklmnopqrstuvwxyz-", min_size=1, max_size=8)
ENVELOPES = st.builds(
    Envelope,
    payload=JSON_VALUES,
    key=st.none() | st.binary(max_size=8),
    headers=st.dictionaries(HEADER_NAMES, st.binary(max_size=8), max_size=3),
)


def consume_published(envelopes: list[Envelope]) -> list[Envelope]:
    """Publish through the real publisher, then feed what reached the wire to the real consumer;
    returns the envelopes its handler was called with."""
    control = PubControl()
    with offline_publisher(control) as publisher:
        publisher.publish_many(TOPIC, envelopes)
    received: list[Envelope] = []

    def decide(sim: Sim, env: Envelope) -> Any:
        received.append(env)
        return HandleResult.ACK

    sim = Sim(Scenario(partitions=((Plan(),) * len(envelopes),)), decide)
    records = sim.logs[aiokafka.TopicPartition(TOPIC, 0)]
    for record, (_, _, value, key, headers) in zip(records, control.sends):
        record.value, record.key, record.headers = value, key, headers
    with sim_patches(sim):
        start_sim(sim, build_consumer(sim))
    assert sim.error is None and sim.violations == []
    return received


# invariant [TESTED]: what a publisher sends is what the consumer's handler receives: payload,
# key and headers of every envelope, in publish order
@needs_kafka
@hyp_settings(max_examples=40)
@given(envelopes=st.lists(ENVELOPES, max_size=4))
def test_what_is_published_is_what_the_handler_receives(envelopes: list[Envelope]) -> None:
    received = consume_published(envelopes)

    sent = [(e.payload, e.key, e.headers) for e in envelopes]
    assert [(e.payload, e.key, e.headers) for e in received] == sent


# invariant [COUNTEREXAMPLE; latent, no in-repo publisher]: every field of a published Envelope
# reaches the handler
@needs_kafka
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; latent, no in-repo publisher: Envelope.version and"
    " Envelope.timestamp are never put on the wire; the handler sees version 'v1' and the time"
    " of consumption",
)
def test_envelope_version_and_timestamp_reach_the_handler() -> None:
    sent = Envelope(
        payload={"n": 1},
        key=b"k",
        version="v2",
        timestamp=datetime(2020, 1, 2, tzinfo=timezone.utc),
    )

    [received] = consume_published([sent])

    assert (received.version, received.timestamp) == (sent.version, sent.timestamp)


# --------------------------------------------------------------------------------------
# Part C - JSON serializer
# --------------------------------------------------------------------------------------

LONE_SURROGATE = "\ud800"
TEXT = st.text(
    st.sampled_from(["a", "é", " ", "\U0001f600", "\x00", '"', "\\", LONE_SURROGATE]),
    max_size=5,
)
JSON_DOCUMENTS = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | TEXT,
    lambda children: st.lists(children, max_size=3) | st.dictionaries(TEXT, children, max_size=3),
    max_leaves=6,
)


# invariant [TESTED]: the serializer is lossless on JSON documents, and the only thing it
# refuses (with SerializationError, never another error) is text UTF-8 cannot carry
@hyp_settings(max_examples=150)
@given(document=JSON_DOCUMENTS)
def test_json_serializer_is_lossless_or_refuses(document: Any) -> None:
    serializer = JsonSerializer()
    try:
        data = serializer.dumps(document)
    except SerializationError:
        assert "\\ud800" in json.dumps(document)
        return

    assert serializer.loads(data) == document
    assert json.loads(data.decode("utf-8")) == document


# invariant [COUNTEREXAMPLE; latent, no in-repo publisher]: what the serializer emits is standard
# JSON (RFC 8259)
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; latent, no in-repo publisher: dumps(float('nan')) emits the bare"
    " token NaN, which is not JSON; consumers written in other languages reject the record",
)
def test_json_serializer_never_emits_non_standard_json() -> None:
    serializer = JsonSerializer()
    non_standard: list[str] = []
    for value in (math.nan, math.inf, -math.inf, {"score": math.nan}):
        try:
            data = serializer.dumps(value)
        except SerializationError:
            continue
        # Python's parser calls this hook for exactly the tokens RFC 8259 does not have
        json.loads(data, parse_constant=non_standard.append)

    assert non_standard == []


# --------------------------------------------------------------------------------------
# Part D - Kafka client configuration
# --------------------------------------------------------------------------------------

ACKS = tuple(client_config._NUMERIC_ACKS) + ("all",)
MISSING_FILE = "/nonexistent/vibejet-prop.pem"
MECHANISMS = (None, "", "PLAIN", "SCRAM-SHA-256", "SCRAM-SHA-512", "GSSAPI", "OAUTHBEARER", "NTLM")
SUPPORTED_MECHANISMS = set(MECHANISMS[2:7])
PROTOCOLS = {
    (False, False): "PLAINTEXT",
    (False, True): "SASL_PLAINTEXT",
    (True, False): "SSL",
    (True, True): "SASL_SSL",
}


# invariant [TESTED; exhaustive over a partly hand-listed grid of 64 producer configs]: for every
# combination of acks (the numeric spellings read from _NUMERIC_ACKS plus a hand-added "all"),
# idempotence, transactional id (absent / one sample) and codec (read from aiokafka), an
# idempotent or transactional producer is built with acks=all on the wire or is refused by
# aiokafka with an error naming acks; it is never silently built weaker
@needs_kafka
async def test_idempotent_producers_get_acks_all_or_a_clear_refusal() -> None:
    codecs = sorted(aiokafka.AIOKafkaProducer._COMPRESSORS)
    grid = itertools.product(ACKS, (False, True), (None, "txn-prop"), codecs)
    for acks, idempotent, transactional_id, codec in grid:
        tuning = ProducerTuning(acks=acks, enable_idempotence=idempotent, compression_type=codec)
        cfg = KafkaConfig(transactional_id=transactional_id, producer=tuning)
        kwargs = client_config.requeue_producer_kwargs(cfg)
        durable = acks in ("-1", "all")
        needs_all = idempotent or transactional_id is not None

        if needs_all and not durable:
            with pytest.raises(ValueError, match="acks"):
                aiokafka.AIOKafkaProducer(**BOOTSTRAP, **kwargs)
            continue
        producer = aiokafka.AIOKafkaProducer(**BOOTSTRAP, **kwargs)
        wire_acks = producer._sender._acks
        await producer.stop()
        assert wire_acks == (-1 if durable else int(acks)), (acks, idempotent, transactional_id)


def _check_ssl_context(tls: TLSConfig, context: Any) -> None:
    if not tls.enable:
        assert context is None
        return
    assert isinstance(context, ssl.SSLContext)
    if tls.verify:
        assert context.verify_mode is ssl.CERT_REQUIRED and context.check_hostname
    else:
        assert context.verify_mode is ssl.CERT_NONE and not context.check_hostname


def _refused_by_aiokafka(cfg: KafkaConfig) -> bool:
    """aiokafka refuses an unknown SASL mechanism, and PLAIN without both credentials."""
    sasl = cfg.sasl
    if not sasl.mechanism:
        return False
    plain_incomplete = sasl.mechanism == "PLAIN" and not (sasl.username and sasl.password)
    return sasl.mechanism not in SUPPORTED_MECHANISMS or plain_incomplete


# invariant [TESTED; exhaustive over a hand-listed grid of 256 security settings]: over TLS
# on/off x verify x client certificate x 8 SASL mechanisms x credentials, the security settings
# give a coherent client (protocol matches TLS and SASL, an SSL context exactly when TLS is on,
# verification as configured) or a clear error
@needs_kafka
async def test_security_settings_give_a_coherent_client_or_a_clear_error() -> None:
    grid = itertools.product(
        (False, True), (False, True), (None, MISSING_FILE), MECHANISMS, (None, "u"), (None, "p")
    )
    for enable, verify, client_cert, mechanism, username, password in grid:
        tls = TLSConfig(enable=enable, verify=verify, certificate=client_cert, key=client_cert)
        cfg = KafkaConfig(tls=tls, sasl=SASLConfig(mechanism, username, password))
        if enable and client_cert:
            # a client certificate that cannot be read is an error, never a silent downgrade
            with pytest.raises(OSError):
                client_config.security_kwargs(cfg)
            continue

        kwargs = client_config.security_kwargs(cfg)

        assert kwargs["security_protocol"] == PROTOCOLS[(enable, bool(mechanism))]
        _check_ssl_context(tls, kwargs["ssl_context"])
        assert kwargs["sasl_mechanism"] == mechanism
        assert (kwargs["sasl_plain_username"], kwargs["sasl_plain_password"]) == (
            username,
            password,
        )
        if _refused_by_aiokafka(cfg):
            with pytest.raises(ValueError, match="(?i)sasl"):
                aiokafka.AIOKafkaProducer(**BOOTSTRAP, **kwargs)
            continue
        await aiokafka.AIOKafkaProducer(**BOOTSTRAP, **kwargs).stop()


# invariant [COUNTEREXAMPLE; deliberate, pinned by
# tests/test_aiokafka_consumer_start.py::test_tls_ca_load_failure_falls_back_to_default_certs;
# latent, no in-repo Kafka client]: a configured CA file that cannot be loaded is an error
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; deliberate, pinned by tests/test_aiokafka_consumer_start.py::"
    "test_tls_ca_load_failure_falls_back_to_default_certs; latent, no in-repo Kafka client: an"
    " unreadable KAFKA__TLS_CA_LOCATION is silently replaced by the system trust store",
)
def test_unreadable_ca_file_is_an_error_not_a_silent_fallback() -> None:
    tls = TLSConfig(enable=True, verify=True, ca_location=MISSING_FILE)
    refused = False

    try:
        client_config.build_ssl_context(tls)
    except OSError:
        refused = True

    assert refused, "an SSL context was built on the system trust store instead"


# --------------------------------------------------------------------------------------
# Part E - Redis client
# --------------------------------------------------------------------------------------


class _MemoryPipeline:
    def __init__(self, redis: _MemoryRedis) -> None:
        self._redis = redis
        self._doomed: list[str] = []

    async def __aenter__(self) -> _MemoryPipeline:
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        return None

    def delete(self, key: str) -> None:
        self._doomed.append(key)

    async def execute(self) -> list[int]:
        return [int(self._redis.data.pop(key, None) is not None) for key in self._doomed]


class _MemoryRedis:
    """A dict-backed stand-in for redis.asyncio.Redis: only what the invariants below touch.

    Glob matching uses fnmatch, which agrees with Redis for the patterns used here (a literal
    prefix followed by ``*``).
    """

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.set_options: list[dict[str, Any]] = []

    async def set(self, key: str, value: str, **options: Any) -> bool:
        self.set_options.append(options)
        self.data[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def scan(self, cursor: int = 0, match: str = "*", count: int = 10) -> Any:
        return 0, [key for key in self.data if fnmatch.fnmatchcase(key, match)]

    async def scan_iter(self, match: str = "*") -> AsyncIterator[str]:
        for key in list(self.data):
            if fnmatch.fnmatchcase(key, match):
                yield key

    def pipeline(self) -> _MemoryPipeline:
        return _MemoryPipeline(self)


def _memory_client(namespace: str = "ns", redis: _MemoryRedis | None = None) -> RedisClient:
    backend: Any = redis or _MemoryRedis()
    return RedisClient(backend, namespace=namespace, enable_logging=False)


REDIS_VALUES = (
    st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.lists(JSON_VALUES, max_size=3)
    | st.dictionaries(st.text(max_size=3), JSON_VALUES, max_size=3)
)


# invariant [TESTED]: numbers, lists and dicts read back from the cache equal what was written
@hyp_settings(max_examples=80)
@given(value=REDIS_VALUES, key=st.text(max_size=6))
async def test_numbers_lists_and_dicts_round_trip_through_the_cache(value: Any, key: str) -> None:
    client = _memory_client()

    assert await client.set(key, value) is True
    assert await client.get(key) == value


SCALARS = (False, True, "123", "null", "true", " 1", "[]", "1e3")


# invariant [COUNTEREXAMPLE; latent, no in-repo caller of cache_aside and the repo caches only
# dicts today]: a cached value reads back as written, so cache_aside answers the same from a
# warm cache as from the data source
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; latent, the repo caches only dicts today: set(k, False) reads back"
    " as the truthy string 'False' (bools are stored with str()), and strings that look like"
    " JSON come back parsed ('123' -> 123)",
)
async def test_cache_aside_answers_the_same_warm_as_cold() -> None:
    patterns = CachePatterns(_memory_client())
    mismatches = []
    for index, value in enumerate(SCALARS):

        async def fetch(value: Any = value) -> Any:
            return value

        cold = await patterns.cache_aside(f"k{index}", fetch)
        warm = await patterns.cache_aside(f"k{index}", fetch)
        if (type(warm), warm) != (type(cold), cold):
            mismatches.append((cold, warm))

    assert mismatches == []


# invariant [COUNTEREXAMPLE; unverified on real Redis; latent, no in-repo caller of keepttl]:
# set() never sends Redis two expiry options at once
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; unverified on real Redis; latent, no in-repo caller of keepttl:"
    " set(k, v, keepttl=True) also sends EX <default_ttl>; the Redis documentation says the"
    " server rejects KEEPTTL combined with EX as a syntax error (not checked against a server)",
)
async def test_set_keepttl_does_not_also_send_an_expiry() -> None:
    redis = _MemoryRedis()

    with mock.patch.object(redis_mod.settings.redis, "default_ttl", 300):
        await _memory_client(redis=redis).set("k", "v", keepttl=True)

    [options] = redis.set_options
    assert options["keepttl"] is True and options["ex"] is None


# invariant [COUNTEREXAMPLE; latent, no in-repo caller of subscribe()/psubscribe()]: every public
# method reports an outage as CacheUnavailableError
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; latent, no in-repo caller of subscribe()/psubscribe(): both raise"
    " the raw redis ConnectionError: their cleanup unsubscribes on the dead connection, fails"
    " again and replaces the typed error",
)
async def test_pubsub_generators_report_an_outage_as_cache_unavailable() -> None:
    generators = ("subscribe", "psubscribe")
    surfaced: dict[str, Any] = {}
    for name in generators:
        down: Any = _Down(RedisConnectionError("redis is down"))
        client = RedisClient(down, namespace="ns", enable_logging=False)

        with captured_events(redis_mod):
            try:
                await drive(getattr(client, name)("events"))
            except Exception as exc:  # which type reaches the caller is what is under test
                surfaced[name] = type(exc)

    assert surfaced == dict.fromkeys(generators, CacheUnavailableError)


NAMESPACES = st.text("abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=6)


# invariant [TESTED]: two clients whose namespaces contain no colon never read each other's
# keys, whatever the keys look like; within one namespace distinct keys stay distinct
@hyp_settings(max_examples=80)
@given(one=NAMESPACES, other=NAMESPACES, key=st.text(max_size=8), other_key=st.text(max_size=8))
async def test_colon_free_namespaces_never_share_a_key(
    one: str, other: str, key: str, other_key: str
) -> None:
    assume(one != other)
    redis = _MemoryRedis()
    mine, theirs = _memory_client(one, redis), _memory_client(other, redis)

    await mine.set(key, 1)

    assert await theirs.get(other_key) is None
    assert await mine.get(other_key) == (1 if other_key == key else None)


# invariant [COUNTEREXAMPLE; the keys()/clear_namespace() half is unverified on real Redis;
# latent, the repo uses a single namespace]: a namespace isolates its keys from every other
# namespace
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; SCAN half unverified on real Redis; latent, the repo uses a single"
    " namespace: 'app' and 'app:sessions' overlap: app/'sessions:k' is the same Redis key as"
    " app:sessions/'k', and clear_namespace() on 'app' deletes the other's keys",
)
async def test_namespaces_isolate_keys_from_each_other() -> None:
    redis = _MemoryRedis()
    outer, inner = _memory_client("app", redis), _memory_client("app:sessions", redis)
    await inner.set("k", "inner")

    with captured_events(redis_mod):
        read_by_outer = await outer.get("sessions:k")
        listed_by_outer = await outer.keys()
        cleared_by_outer = await outer.clear_namespace()
    left_for_inner = await inner.get("k")

    seen = (read_by_outer, listed_by_outer, cleared_by_outer, left_for_inner)
    assert seen == (None, [], 0, "inner")


# invariant [COUNTEREXAMPLE; deliberate, pinned by
# tests/test_redis_client_lock.py::test_lock_release_failure_is_logged_not_raised; latent, no
# in-repo caller of lock()]: a caller learns when the lock it held could not be released
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; deliberate, pinned by tests/test_redis_client_lock.py::"
    "test_lock_release_failure_is_logged_not_raised; latent, no in-repo caller of lock(): when"
    " release() fails (the lock expired and someone else took it) the context manager only"
    " logs; the caller never learns that its critical section ran unprotected",
)
async def test_leaving_a_lock_whose_release_failed_raises() -> None:
    with captured_events(redis_mod):
        lock, raised = await _hold_lock(True, False, False, True)

    assert lock.release_calls == 1
    assert raised is not None


# invariant [COUNTEREXAMPLE; latent, no in-repo caller of create_redis_client()]: a Redis factory
# whose startup ping fails leaves no pool behind
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; latent, no in-repo caller of create_redis_client(): it does not"
    " close the pool it just created when the ping fails (init_redis_client was fixed for this"
    " in 5915e48; this sibling was not)",
)
async def test_create_redis_client_closes_its_pool_when_the_ping_fails() -> None:
    pool = _PingClient(RedisConnectionError("refused"))
    redis_settings = SimpleNamespace(url="redis://cache.internal:6379/0", max_connections=10)
    fake_aioredis = SimpleNamespace(from_url=lambda *args, **kwargs: pool)

    with (
        mock.patch.object(redis_mod, "settings", SimpleNamespace(redis=redis_settings)),
        mock.patch.object(redis_mod, "aioredis", fake_aioredis),
        pytest.raises(CacheUnavailableError),
    ):
        await redis_mod.create_redis_client("ns")

    assert pool.closed == 1


# --------------------------------------------------------------------------------------
# Part F - adaptive circuit breaker
# --------------------------------------------------------------------------------------


# invariant [TESTED]: the rolling counter reports exactly the events of its last `size` buckets,
# before and after every add, for any bucket count, bucket length and gaps between events
@hyp_settings(max_examples=60)
@given(
    size=st.integers(1, 6),
    duration=st.sampled_from((0.5, 1.0, 12.0)),
    events=st.lists(st.tuples(st.floats(0, 30), st.booleans()), max_size=25),
)
def test_rolling_counter_equals_a_sliding_window_over_its_events(
    size: int, duration: float, events: list[tuple[float, bool]]
) -> None:
    clock = _Clock()
    counter = breaker_module._RollingCounter(size, duration, clock)
    log: list[tuple[int, bool]] = []

    def window(slot: int) -> tuple[int, int]:
        live = [ok for at, ok in log if slot - at < size]
        return sum(live), len(live)

    for gap, success in events:
        clock.now += gap
        slot = int(clock.now // duration)
        assert counter.summary() == window(slot)
        counter.add(int(success))
        log.append((slot, success))
        assert counter.summary() == window(slot)


CALL_ERRORS: dict[str, Any] = {
    "downstream": ConnectionError,
    "caller": ValueError,
    "cancelled": asyncio.CancelledError,
    "interrupt": KeyboardInterrupt,
}


def _guarded_call(breaker: SREBreaker, outcome: str) -> str:
    """One call through guard(): 'rejected', or the outcome the call was scripted to have."""
    try:
        with breaker.guard(lambda exc: isinstance(exc, ConnectionError)):
            if outcome != "ok":
                raise CALL_ERRORS[outcome]()
    except CircuitBreakerOpenError:
        return "rejected"
    except BaseException:  # noqa: B036 - the scripted outcome, KeyboardInterrupt included
        return outcome
    return outcome


# invariant [TESTED]: the breaker counts every finished call exactly once (a rejection and a
# downstream error as failures, a caller-side error as a success, a cancelled call not at all)
# and never rejects while the window is short of `request` calls or holds no failure
@hyp_settings(max_examples=80)
@given(
    calls=st.lists(
        st.tuples(st.sampled_from(sorted(CALL_ERRORS) + ["ok"]), st.floats(0, 1)), max_size=60
    ),
    request=st.integers(1, 12),
    failure_ratio=st.sampled_from((0.1, 0.5, 0.9)),
)
def test_breaker_counts_every_call_once_and_spares_a_healthy_downstream(
    calls: list[tuple[str, float]], request: int, failure_ratio: float
) -> None:
    draw = {"value": 0.0}
    breaker = SREBreaker(
        "prop",
        failure_ratio=failure_ratio,
        request=request,
        window=10**9,
        clock=lambda: 0.0,
        random=lambda: draw["value"],
    )
    successes = total = 0
    with captured_events(breaker_module):
        for outcome, value in calls:
            draw["value"] = value
            healthy = total < request or successes == total

            result = _guarded_call(breaker, outcome)

            if result == "rejected":
                assert not healthy
            successes += result in ("ok", "caller")
            total += result in ("ok", "caller", "downstream", "rejected")
            assert breaker._stat.summary() == (successes, total)


# invariant [TESTED]: for every window of up to 40 successes x 40 failures (exhaustive within
# that bound, default settings) the breaker always lets a probe through with positive
# probability, and one more success never turns an allowed draw into a rejected one, nor one
# more failure a rejected draw into an allowed one
def test_breaker_never_locks_out_and_is_monotone_in_its_window() -> None:
    bound, draws = 40, (0.0, 0.25, 0.5, 0.75, 0.999)
    draw = {"value": 0.0}
    allowed: dict[tuple[int, int], tuple[bool, ...]] = {}

    def verdicts(breaker: SREBreaker) -> tuple[bool, ...]:
        row = []
        for value in draws:
            draw["value"] = value
            row.append(breaker.allow())
        return tuple(row)

    with captured_events(breaker_module):
        for failures in range(bound + 1):
            breaker = SREBreaker(
                "grid", window=10**9, clock=lambda: 0.0, random=lambda: draw["value"]
            )
            for _ in range(failures):
                breaker.mark_failed()
            for successes in range(bound + 1):
                allowed[(successes, failures)] = verdicts(breaker)
                breaker.mark_success()

    request = inspect.signature(SREBreaker).parameters["request"].default
    for (successes, failures), row in allowed.items():
        assert row[-1], (successes, failures)
        if failures == 0 or successes + failures < request:
            assert all(row), (successes, failures)
            continue
        more_successes = allowed.get((successes + 1, failures), row)
        more_failures = allowed.get((successes, failures + 1), row)
        assert all(after >= before for before, after in zip(row, more_successes))
        assert all(after <= before for before, after in zip(row, more_failures))


def _bucket_uses_outside_the_lock(function: ast.AST) -> list[int]:
    """Lines of a method that touch a bucket outside ``with self._lock`` (len() aside)."""
    guarded: set[int] = set()
    for node in ast.walk(function):
        if isinstance(node, ast.With) and any(
            ast.unparse(item.context_expr) == "self._lock" for item in node.items
        ):
            guarded |= {id(inner) for inner in ast.walk(node)}
    sized = {
        id(call.args[0])
        for call in ast.walk(function)
        if isinstance(call, ast.Call) and ast.unparse(call.func) == "len" and call.args
    }
    touches = [
        node
        for node in ast.walk(function)
        if (isinstance(node, ast.Attribute) and node.attr == "_buckets")
        or (isinstance(node, ast.Name) and node.id == "bucket")
    ]
    return [node.lineno for node in touches if id(node) not in guarded | sized]


# invariant [PROVED-STATIC]: after __init__, _RollingCounter reads and writes its buckets only
# inside `with self._lock` (a lexical check of the class source), so add() and summary() running
# on different threads never see a half-updated bucket
def test_rolling_counter_touches_its_buckets_only_under_the_lock() -> None:
    tree = ast.parse(inspect.getsource(breaker_module._RollingCounter))
    methods = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name != "__init__"
    ]

    assert {"add", "summary"} <= {method.name for method in methods}
    unguarded = {method.name: _bucket_uses_outside_the_lock(method) for method in methods}
    assert not any(unguarded.values()), unguarded


def _last_rejection_after_recovery(seed: int, outage_s: float = 240.0) -> float:
    """One request per second through a default breaker whose downstream fails for
    ``outage_s`` and is healthy afterwards; returns how long after the recovery the breaker
    last rejected a call (0.0: it never did)."""
    clock = _Clock()
    breaker = SREBreaker("recovering", clock=clock, random=random.Random(seed).random)
    last = 0.0
    with captured_events(breaker_module):
        while clock.now < outage_s + 1500:
            down = clock.now < outage_s
            result = _guarded_call(breaker, "downstream" if down else "ok")
            if result == "rejected" and not down:
                last = clock.now - outage_s
            clock.now += 1.0
    return last


# invariant [COUNTEREXAMPLE]: once the downstream is healthy again the breaker stops rejecting
# within one window (the module docstring promises "最长约 120s")
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample: at 1 request/s after a 240 s outage the default breaker still"
    " rejects a call 835 s after the downstream recovered (7 windows), because every"
    " rejection is itself recorded as a failure",
)
def test_breaker_stops_rejecting_within_one_window_of_recovery() -> None:
    window_s = inspect.signature(SREBreaker).parameters["window"].default

    worst = max(_last_rejection_after_recovery(seed) for seed in range(4))

    assert worst <= window_s


# invariant [COUNTEREXAMPLE; latent, no in-repo caller passes failure_ratio]: the breaker never
# reports itself open while no call has failed
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; latent, no in-repo caller passes failure_ratio:"
    " SREBreaker(failure_ratio=0) logs circuit_breaker_open after 20 successful calls and no"
    " failure (nothing is rejected, but the open signal is false)",
)
def test_breaker_never_reports_open_without_a_failure() -> None:
    for failure_ratio in (0.9, 0.5, 0.0):
        breaker = SREBreaker("healthy", failure_ratio=failure_ratio, clock=lambda: 0.0)

        with captured_events(breaker_module) as events:
            results = {_guarded_call(breaker, "ok") for _ in range(50)}

        assert results == {"ok"}
        assert [event["event"] for event in events] == [], failure_ratio


# --------------------------------------------------------------------------------------
# Part G - outbound API client
# --------------------------------------------------------------------------------------

API = "https://api.example.com"
# RFC 9110 9.2.2: the methods a client must not repeat on its own
NON_IDEMPOTENT = {"POST", "PATCH"}
TRANSIENT = ("429", "502", "503", "504", "connect", "timeout")
FINAL = ("200", "404", "500")


class _Ledger(SREBreaker):
    """A breaker that never rejects and writes down what it is told."""

    def __init__(self) -> None:
        super().__init__("ledger", request=10**9)
        self.entries: list[str] = []

    def mark_success(self) -> None:
        self.entries.append("success")

    def mark_failed(self) -> None:
        self.entries.append("failure")


@contextlib.asynccontextmanager
async def api_client(
    handler: Any, base_url: str = API, **options: Any
) -> AsyncIterator[tuple[BaseAPIClient, _MockHTTP]]:
    """A real BaseAPIClient (real httpx and retry transport) over a scripted handler."""
    http = _MockHTTP(handler)
    with mock.patch.object(api_base, "RetryTransport", http.transport_factory):
        client = BaseAPIClient(base_url, **options)
        try:
            yield client, http
        finally:
            await client.close()


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={})


# invariant [TESTED; exhaustive over the statuses 100-599, one bodyless response each]: every
# status has exactly one outcome and one breaker entry: below 400 the response is returned, from
# 400 up an APIError of the mapped type carrying that status is raised, and only a 5xx counts
# against the downstream. A body can break this: see the undecodable-body counterexample below
async def test_every_status_has_one_outcome_and_one_breaker_entry() -> None:
    current = {"status": 200}
    ledger = _Ledger()

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(current["status"])

    async with api_client(answer, max_retries=0, circuit_breaker=ledger) as (client, http):
        for status in range(100, 600):
            current["status"] = status
            del ledger.entries[:]
            if status < 400:
                response = await client.get("/things")
                assert response.status_code == status and not response.is_error
            else:
                with pytest.raises(APIError) as raised:
                    await client.get("/things")
                assert raised.value.status_code == status
                assert type(raised.value) is TYPED_ERRORS.get(status, APIError), status
            assert ledger.entries == ["failure" if status >= 500 else "success"], status
    assert len(http.requests) == 500


# invariant [COUNTEREXAMPLE; latent, no in-repo BaseAPIClient subclass]: every 5xx surfaces as a
# ServerError
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; latent, no in-repo BaseAPIClient subclass: 501 and 505-599 (96"
    " codes, Cloudflare's 520-526 among them) raise the base APIError, so `except ServerError`"
    " misses them although the breaker counts them",
)
async def test_every_5xx_surfaces_as_a_server_error() -> None:
    current = {"status": 500}
    untyped = []

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(current["status"])

    async with api_client(answer, max_retries=0, circuit_breaker=_Ledger()) as (client, _):
        for status in range(500, 600):
            current["status"] = status
            with pytest.raises(APIError) as raised:
                await client.get("/things")
            if not isinstance(raised.value, ServerError):
                untyped.append(status)

    assert untyped == []


# invariant [COUNTEREXAMPLE; latent, no in-repo BaseAPIClient subclass]: a 5xx is a ServerError
# carrying its status, whatever its body
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; latent, no in-repo BaseAPIClient subclass: a 502 whose JSON-typed"
    " body is not UTF-8 (b'\\x80') raises APIError('Unexpected error ...') with status_code"
    " None, and the breaker records a success",
)
async def test_a_5xx_with_an_undecodable_json_body_is_still_a_server_error() -> None:
    ledger = _Ledger()

    def garbage(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, content=b"\x80", headers={"content-type": "application/json"})

    async with api_client(garbage, max_retries=0, circuit_breaker=ledger) as (client, _):
        with captured_events(api_base), pytest.raises(APIError) as raised:
            await client.get("/things")

    assert (type(raised.value), raised.value.status_code) == (ServerError, 502)
    assert ledger.entries == ["failure"]


def _scripted(outcomes: list[str]) -> Any:
    script = iter(outcomes)

    def handler(request: httpx.Request) -> httpx.Response:
        outcome = next(script)
        if outcome == "connect":
            raise httpx.ConnectError("refused", request=request)
        if outcome == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(int(outcome))

    return handler


# invariant [TESTED]: for any sequence of failures one logical call sends at most
# max_retries + 1 requests; POST and PATCH are sent exactly once; an idempotent call stops at
# the first outcome that is not transient and otherwise uses its whole budget
@hyp_settings(max_examples=80)
@given(
    method=st.sampled_from(sorted(member.value for member in HTTPMethod)),
    max_retries=st.integers(0, 3),
    outcomes=st.lists(st.sampled_from(TRANSIENT + FINAL), min_size=5, max_size=5),
)
async def test_retries_stay_within_the_bound_and_never_repeat_a_non_idempotent_call(
    method: str, max_retries: int, outcomes: list[str]
) -> None:
    options: dict[str, Any] = {
        "max_retries": max_retries,
        "retry_delay": 0,
        "circuit_breaker": _Ledger(),
    }
    async with api_client(_scripted(outcomes), **options) as (client, http):
        with captured_events(api_base), contextlib.suppress(APIError):
            await client._request(method, "/things")

    sent = len(http.requests)
    transient = len(list(itertools.takewhile(TRANSIENT.__contains__, outcomes)))
    if method in NON_IDEMPOTENT:
        assert sent == 1
    else:
        assert sent == min(transient, max_retries) + 1
    assert [request.method for request in http.requests] == [method] * sent


HEADER_NAME = st.text("abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8).map("x-{}".format)
HEADER_VALUE = st.text(st.characters(min_codepoint=33, max_codepoint=126), min_size=1, max_size=8)


# invariant [TESTED]: a per-request header beats the constructor's, the constructor's beats the
# built-in default, the auth token is sent, and a request never changes the client's defaults
@hyp_settings(max_examples=60)
@given(
    defaults=st.dictionaries(HEADER_NAME, HEADER_VALUE, max_size=3),
    per_request=st.dictionaries(HEADER_NAME, HEADER_VALUE, max_size=3),
    token=HEADER_VALUE,
)
async def test_request_headers_override_client_headers_without_changing_them(
    defaults: dict[str, str], per_request: dict[str, str], token: str
) -> None:
    options: dict[str, Any] = {"max_retries": 0, "headers": defaults, "auth_token": token}
    async with api_client(_ok, **options) as (client, http):
        before = dict(client.default_headers)
        await client.get("/things", headers=per_request)
        assert client.default_headers == before

    [request] = http.requests
    for name, value in {**before, **per_request}.items():
        assert request.headers.get_list(name) == [value]
    assert request.headers["authorization"] == f"Bearer {token}"


# invariant [COUNTEREXAMPLE; latent, no in-repo BaseAPIClient subclass]: a per-request header
# replaces the default of the same name
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; latent, no in-repo BaseAPIClient subclass:"
    " headers={'content-type': 'text/plain'} does not replace the default 'Content-Type': the"
    " merge is case-sensitive, so both headers are sent",
)
async def test_a_request_header_replaces_the_default_whatever_its_case() -> None:
    async with api_client(_ok, max_retries=0) as (client, http):
        await client.post("/things", headers={"content-type": "text/plain"})

    [request] = http.requests
    assert request.headers.get_list("content-type") == ["text/plain"]


# invariant [COUNTEREXAMPLE; latent, no in-repo BaseAPIClient subclass]: debug logging never
# writes the client's credentials
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; latent, no in-repo BaseAPIClient subclass: with debug=True the"
    " request log redacts only a header named Authorization: a token set with"
    " set_auth_token(header_name='X-API-Key') and a password in base_url are logged in clear",
)
async def test_debug_logging_never_contains_the_credentials() -> None:
    leaks = []
    for header_name in ("Authorization", "X-API-Key"):
        url = "https://svc:url-pw-123@api.example.com"
        async with api_client(_ok, url, max_retries=0, debug=True) as (client, _):
            client.set_auth_token("token-456", header_name=header_name, prefix="")
            with captured_events(api_base) as events:
                await client.get("/things")
        logged = repr(events)
        leaks += [(header_name, s) for s in ("token-456", "url-pw-123") if s in logged]

    assert leaks == []


# invariant [TESTED]: the breaker name a client derives from its base_url is the host alone:
# it never contains the URL's credentials, port, path or query
@hyp_settings(max_examples=100)
@given(
    password=PASSWORDS,
    user=st.sampled_from(("", "svc")),
    host=st.sampled_from(("api.example.com", "10.0.0.7", "localhost")),
    tail=st.sampled_from(("", ":8443", "/v1", ":8443/v1?key=k")),
)
def test_breaker_name_never_contains_url_credentials(
    password: str, user: str, host: str, tail: str
) -> None:
    url = f"https://{user}:{quote('pw~' + password, safe='')}@{host}{tail}"

    assert api_base._breaker_name(url) == host


# --------------------------------------------------------------------------------------
# Part H - gRPC interceptors
# --------------------------------------------------------------------------------------

ARITIES = ("unary_unary", "unary_stream", "stream_unary", "stream_stream")
GENERIC_INTERNAL = "系统内部错误"


def _raising_handler(arity: str, error: Exception) -> Any:
    async def answers(request: Any, context: Any) -> Any:
        raise error

    async def streams(request: Any, context: Any) -> Any:
        no_messages: tuple[Any, ...] = ()
        for message in no_messages:
            yield message
        raise error

    behavior = streams if arity.endswith("_stream") else answers
    return getattr(grpc, f"{arity}_rpc_method_handler")(behavior)


async def _call_through_chain(arity: str, error: Exception) -> _Context:
    """One RPC of the given arity through the production interceptor chain; the servicer
    raises ``error``. Returns the context the chain reported to."""
    server = await production_server()
    handler = _raising_handler(arity, error)

    async def terminal(_details: Any) -> Any:
        return handler

    continuation: Any = terminal
    for interceptor in reversed(server.interceptors):
        continuation = functools.partial(interceptor.intercept_service, continuation)
    wrapped = await continuation(SimpleNamespace(method=METHOD, invocation_metadata=()))
    context = _Context()
    with (
        captured_events(grpc_exceptions, grpc_logging),
        contextlib.suppress(grpc.aio.AbortError),
    ):
        result = getattr(wrapped, arity)(b"", context)
        if hasattr(result, "__aiter__"):
            async for _ in result:
                pass
        else:
            await result
    return context


# invariant [TESTED]: whatever a unary servicer raises, the client gets INTERNAL with the fixed
# generic message; the exception text is neither in the status details nor in the trailers
@needs_grpc
@hyp_settings(max_examples=40)
@given(secret=PASSWORDS, error_type=st.sampled_from((RuntimeError, ValueError, KeyError, OSError)))
async def test_unary_errors_never_leak_exception_text(secret: str, error_type: Any) -> None:
    context = await _call_through_chain("unary_unary", error_type(f"dsn=pg://app:{secret}@db"))

    assert context.aborts == [(grpc.StatusCode.INTERNAL, GENERIC_INTERNAL)]
    assert secret not in repr(context.trailing)


# invariant [COUNTEREXAMPLE; deliberate, pinned by
# tests/test_grpc_interceptors.py::test_streaming_handler_is_not_wrapped; latent, no streaming
# RPC ships]: errors are mapped the same way for every RPC arity
@needs_grpc
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; deliberate, pinned by tests/test_grpc_interceptors.py::"
    "test_streaming_handler_is_not_wrapped; latent, no streaming RPC ships: the interceptors"
    " wrap only unary-unary handlers; an exception in a streaming RPC escapes them unmapped"
    " (over a real channel grpc then answers UNKNOWN with the exception text)",
)
async def test_errors_of_every_rpc_arity_are_mapped_and_never_leak() -> None:
    mapped = [(grpc.StatusCode.INTERNAL, GENERIC_INTERNAL)]
    outcomes: dict[str, Any] = {}
    for arity in ARITIES:
        try:
            context = await _call_through_chain(arity, RuntimeError("dsn=pg://app:hunter2@db"))
        except RuntimeError as escaped:
            outcomes[arity] = f"escaped the interceptors unmapped: {escaped}"
        else:
            outcomes[arity] = context.aborts

    assert outcomes == dict.fromkeys(ARITIES, mapped)


# --------------------------------------------------------------------------------------
# Part I - Celery tasks and dispatcher
# --------------------------------------------------------------------------------------

SAMPLE_ARGUMENTS = {"int": 7, "str": "someone@example.com"}


def _project_tasks() -> dict[str, Any]:
    """Every task in the app's registry except the ones Celery registers itself."""
    app = celery_config.celery_app
    with captured_events(celery_config):
        app.loader.import_default_modules()
        return {name: task for name, task in app.tasks.items() if not name.startswith("celery.")}


def _dispatched_by_every_dispatcher_method() -> list[tuple[str, tuple[Any, ...], dict[str, Any]]]:
    """Call each task-specific TaskDispatcher method once; returns what it would send."""
    sent: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def record(name: str, args: Any = (), kwargs: Any = None, **options: Any) -> None:
        sent.append((name, tuple(args or ()), dict(kwargs or {})))

    dispatcher = dispatcher_module.TaskDispatcher()
    with mock.patch.object(celery_config.celery_app, "send_task", record):
        for name, method in inspect.getmembers(dispatcher, inspect.ismethod):
            # enqueue() is the generic escape hatch: the caller names the task
            if name.startswith("_") or name == "enqueue":
                continue
            parameters = inspect.signature(method).parameters.values()
            method(*[SAMPLE_ARGUMENTS[str(parameter.annotation)] for parameter in parameters])
    return sent


# invariant [PROVED-EXHAUSTIVE]: every task in the registry (read from the app; Celery's own
# built-ins aside) that retries automatically has a finite retry budget and a capped backoff and
# routes to a queue the app declares; every task name a TaskDispatcher method (read from the
# class) sends is registered and accepts the arguments it is sent
@needs_celery
def test_every_registered_task_is_bounded_routed_and_dispatchable() -> None:
    app = celery_config.celery_app
    tasks = _project_tasks()
    declared = {queue.name for queue in app.conf.task_queues}

    assert tasks
    for name, task in tasks.items():
        if getattr(task, "autoretry_for", ()):
            budget = (task.retry_kwargs or {}).get("max_retries", task.max_retries)
            assert isinstance(budget, int) and budget >= 0, name
            assert task.retry_backoff and 0 < task.retry_backoff_max < math.inf, name
        assert app.amqp.router.route({}, name)["queue"].name in declared, name
    sent = _dispatched_by_every_dispatcher_method()
    assert sent
    for name, args, kwargs in sent:
        assert name in tasks
        inspect.signature(tasks[name].run).bind(*args, **kwargs)


# invariant [COUNTEREXAMPLE; latent, no in-repo caller of TaskDispatcher]: with task_always_eager
# on (the app's default outside production) a dispatched task runs inline
@needs_celery
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample; latent, no in-repo caller of TaskDispatcher: it uses send_task(),"
    " which ignores task_always_eager (Celery warns 'task_always_eager has no effect on"
    " send_task') and publishes to the broker instead of running the task",
)
def test_dispatching_runs_the_task_inline_when_eager_mode_is_on() -> None:
    app = Celery("eager-probe", broker="memory://", backend="cache+memory://", set_as_current=False)
    app.conf.task_always_eager = True
    ran = []

    @app.task(name="infrastructure.tasks.tasks.email.send_welcome_email")
    def send_welcome_email(user_id: int, email: str) -> None:
        ran.append((user_id, email))

    try:
        with (
            mock.patch.object(dispatcher_module, "celery_app", app),
            warnings.catch_warnings(record=True) as caught,
        ):
            # Celery says so itself; record its warning so that the assertion below decides
            warnings.simplefilter("always", AlwaysEagerIgnored)
            dispatcher_module.TaskDispatcher().send_user_welcome_email(7, "someone@example.com")
    finally:
        app.close()

    assert ran == [(7, "someone@example.com")], [str(warning.message) for warning in caught]
