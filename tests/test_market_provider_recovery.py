"""Focused tests for the native CTP quote-v2 ServiceMarket adapter."""

from __future__ import annotations

import sys
import sys as _sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path as _Path

import pytest
from bt_api_base.market_protocol import MarketInstrumentKey, MarketSubscriptionKey

from bt_api_ctp.ctp.client import CtpNativeStopReceipt
from bt_api_ctp.feeds import live_ctp_feed
from bt_api_ctp.feeds.live_ctp_feed import ConnectionState, CtpMarketStream
from bt_api_ctp.market_provider import (
    BoundedCtpQuoteV2Queue,
    CtpQuoteV2MarketProvider,
    CtpQuoteV2MarketProviderError,
)

_TESTS_DIR = str(_Path(__file__).resolve().parent)
if _TESTS_DIR not in _sys.path:
    _sys.path.insert(0, _TESTS_DIR)

from _market_provider_fixtures import (  # noqa: E402
    _ENTITLEMENT_REF,
    _SOURCE_REF,
    _key,
    _stream_factory,
    _SyntheticMdClient,
)


def test_ctp_market_provider_reconnect_requires_stop_ack_tick_and_hub_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _SyntheticMdClient.instances.clear()
    created: list[_SyntheticMdClient] = []

    def make_client(*args: object) -> _SyntheticMdClient:
        client = _SyntheticMdClient(*args)
        if created:
            client.reverse_subscription_acks = True
        created.append(client)
        return client

    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", make_client)
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=1.0,
    )
    handle = provider.subscribe(_key(), generation="hub-generation-r1")
    second_key = _key(
        instrument=MarketInstrumentKey(
            provider="ctp",
            venue="CFFEX",
            environment="simnow",
            product_type="future",
            instrument_id="IH2612",
            native_symbol="IH2612",
        )
    )
    second_handle = provider.subscribe(second_key, generation="hub-generation-r1")
    old_client = created[0]
    old_scope = provider._known_handles[handle].source_scope
    assert (
        provider.describe_source(
            handle,
            key=handle.key,
            generation=handle.generation,
            stream_id=handle.key.stream_id,
            epoch="hub-epoch-r1",
        )
        is not None
    )

    # This native observation is queued before disconnect and must be drained
    # with the old source epoch, never relabelled onto the replacement client.
    old_client.emit_tick(
        InstrumentID="IF2612",
        ExchangeID="CFFEX",
        LastPrice=4_002.0,
        Volume=2,
        TradingDay="20261020",
        ActionDay="20261020",
        UpdateTime="09:30:02",
        UpdateMillisec=0,
    )
    old_client.stop_receipts.extend(
        (
            CtpNativeStopReceipt(
                connection_generation=1,
                join_required=False,
                join_completed=True,
                native_released=False,
                thread_alive=False,
                timed_out=False,
            ),
            CtpNativeStopReceipt(
                connection_generation=1,
                join_required=False,
                join_completed=True,
                native_released=True,
                thread_alive=False,
                timed_out=False,
            ),
        )
    )
    old_client.emit_disconnect()

    assert provider.poll(handle, limit=1) == ()
    assert provider.diagnostics["source_recovery_active"] == 1
    recovery = provider._source_recovery
    assert recovery is not None
    assert recovery.stop_done.wait(timeout=1.0) is True
    assert old_client.stop_wait_calls == 2
    assert len(_SyntheticMdClient.instances) == 1

    # The owner consumes the exact complete receipt and starts one replacement
    # worker. Its synchronous startup completes off-poll; readiness does not
    # resume until a later owner poll consumes the result.
    assert provider.poll(handle, limit=1) == ()
    recovery = provider._source_recovery
    assert recovery is not None
    assert recovery.reconnect_done.wait(timeout=1.0) is True
    assert recovery.reconnect_worker is not None
    recovery.reconnect_worker.join(timeout=1.0)
    assert len(_SyntheticMdClient.instances) == 2
    new_client = created[1]
    assert new_client.subscribed == ["IF2612", "IH2612"]
    assert new_client.reverse_subscription_acks is True
    assert provider.poll(handle, limit=1) == ()
    assert provider.source_epoch_reset_required(handle) is False
    assert provider.poll(handle, limit=1) == ()
    assert provider.source_epoch_reset_required(handle) is True
    assert provider.source_epoch_reset_required(second_handle) is True
    new_scope = provider._known_handles[handle].source_scope
    assert new_scope is not old_scope
    assert new_scope.connection_generation > old_scope.connection_generation
    assert new_scope.clock_source_session_id != old_scope.clock_source_session_id
    assert (
        provider.describe_source(
            handle,
            key=handle.key,
            generation=handle.generation,
            stream_id=handle.key.stream_id,
            epoch="hub-epoch-r1",
        )
        is None
    )
    assert (
        provider.describe_source(
            second_handle,
            key=second_handle.key,
            generation=second_handle.generation,
            stream_id=second_handle.key.stream_id,
            epoch="hub-epoch-r1",
        )
        is None
    )

    # Hub reset/ack is an owner-thread barrier. Only after it accepts a new
    # epoch can a subsequent native tick become a public provider event.
    assert provider.acknowledge_source_epoch_reset(handle, epoch="hub-epoch-r2") is True
    assert provider.source_epoch_reset_required(handle) is False
    assert provider.source_epoch_reset_required(second_handle) is True
    assert provider.acknowledge_source_epoch_reset(second_handle, epoch="hub-epoch-r2") is True
    assert provider.source_epoch_reset_required(handle) is False
    old_client.emit_tick(
        InstrumentID="IF2612",
        ExchangeID="CFFEX",
        LastPrice=4_003.0,
        Volume=3,
        TradingDay="20261020",
        ActionDay="20261020",
        UpdateTime="09:30:03",
        UpdateMillisec=0,
    )
    assert provider._known_handles[handle].queue.drain(1) == ()
    new_client.emit_tick(
        InstrumentID="IF2612",
        ExchangeID="CFFEX",
        LastPrice=4_004.0,
        Volume=4,
        TradingDay="20261020",
        ActionDay="20261020",
        UpdateTime="09:30:04",
        UpdateMillisec=0,
    )
    (event,) = provider.poll(handle, limit=1)
    assert event.data["provider_connection_generation"] == new_scope.connection_generation
    assert event.data["last_price"] == 4_004.0
    descriptor = provider.describe_source(
        handle,
        key=handle.key,
        generation=handle.generation,
        stream_id=handle.key.stream_id,
        epoch="hub-epoch-r2",
    )
    assert descriptor is not None
    assert descriptor.epoch == "hub-epoch-r2"
    assert descriptor.connection_generation == new_scope.connection_generation
    second_descriptor = provider.describe_source(
        second_handle,
        key=second_handle.key,
        generation=second_handle.generation,
        stream_id=second_handle.key.stream_id,
        epoch="hub-epoch-r2",
    )
    assert second_descriptor is not None
    assert second_descriptor.epoch == "hub-epoch-r2"
    assert second_descriptor.connection_generation == new_scope.connection_generation
    assert provider.close() is True


def test_ctp_market_provider_stop_worker_keeps_poll_nonblocking_until_exact_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _SyntheticMdClient.instances.clear()
    created: list[_SyntheticMdClient] = []

    def make_client(*args: object) -> _SyntheticMdClient:
        client = _SyntheticMdClient(*args)
        created.append(client)
        return client

    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", make_client)
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=1.0,
    )
    handle = provider.subscribe(_key(), generation="hub-generation-r1")
    (old_client,) = created
    owner_thread_id = threading.get_ident()
    stop_entered = threading.Event()
    allow_stop_return = threading.Event()
    stop_thread_ids: list[int] = []
    exact_receipt = CtpNativeStopReceipt(
        connection_generation=old_client.connection_generation,
        join_required=False,
        join_completed=True,
        native_released=True,
        thread_alive=False,
        timed_out=False,
    )

    def blocked_stop_and_wait(*, timeout: float) -> CtpNativeStopReceipt:
        assert timeout == 0.0
        old_client.stop_wait_calls += 1
        stop_thread_ids.append(threading.get_ident())
        stop_entered.set()
        if not allow_stop_return.wait(timeout=3.0):
            raise TimeoutError("synthetic stop observer was not released")
        return exact_receipt

    old_client.stop_and_wait = blocked_stop_and_wait  # type: ignore[method-assign]
    try:
        old_client.emit_disconnect()
        started = time.monotonic()
        assert provider.poll(handle, limit=1) == ()
        assert time.monotonic() - started < 0.25
        assert stop_entered.wait(timeout=1.0) is True
        recovery = provider._source_recovery
        assert recovery is not None
        worker = recovery.stop_worker
        assert worker is not None
        assert recovery.old_client is old_client
        assert recovery.stop_done.is_set() is False
        assert recovery.stop_receipt is None
        assert stop_thread_ids == [worker.ident]
        assert worker.ident != owner_thread_id

        # Neither subsequent owner polls nor close wait on native stop or start
        # a replacement while the exact stop call remains blocked.
        for _ in range(3):
            started = time.monotonic()
            assert provider.poll(handle, limit=1) == ()
            assert time.monotonic() - started < 0.25
        assert provider.close() is False
        assert len(created) == 1
        assert old_client.stop_wait_calls == 1
        assert recovery.stop_worker is worker
        assert recovery.stop_done.is_set() is False

        allow_stop_return.set()
        assert recovery.stop_done.wait(timeout=1.0) is True
        assert recovery.stop_receipt is exact_receipt
        assert len(created) == 1  # the worker cannot reconnect by itself

        assert provider.poll(handle, limit=1) == ()
        reconnect_worker = recovery.reconnect_worker
        assert reconnect_worker is not None
        assert recovery.reconnect_done.wait(timeout=1.0) is True
        reconnect_worker.join(timeout=1.0)
        assert len(created) == 2  # only the owner starts the reconnect worker
        assert reconnect_worker.ident != owner_thread_id
        assert provider.poll(handle, limit=1) == ()  # owner consumes worker result
        assert provider.poll(handle, limit=1) == ()
        assert provider.source_epoch_reset_required(handle) is True
        assert provider.acknowledge_source_epoch_reset(handle, epoch="hub-epoch-r2") is True
        assert provider.close() is True
    finally:
        allow_stop_return.set()
        recovery = provider._source_recovery
        if recovery is not None and recovery.stop_worker is not None:
            recovery.stop_worker.join(timeout=1.0)


def test_ctp_market_provider_reconnect_startup_worker_times_out_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _SyntheticMdClient.instances.clear()
    created: list[_SyntheticMdClient] = []
    startup_entered = threading.Event()
    allow_startup = threading.Event()

    def make_client(*args: object) -> _SyntheticMdClient:
        client = _SyntheticMdClient(*args)
        if created:
            client.start_entered = startup_entered
            client.allow_start = allow_startup
        created.append(client)
        return client

    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", make_client)
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=0.15,
    )
    handle = provider.subscribe(_key(), generation="hub-generation-r1")
    (old_client,) = created
    exact_receipt = CtpNativeStopReceipt(
        connection_generation=old_client.connection_generation,
        join_required=False,
        join_completed=True,
        native_released=True,
        thread_alive=False,
        timed_out=False,
    )
    old_client.stop_receipts.append(exact_receipt)
    owner_thread_id = threading.get_ident()
    old_client.emit_disconnect()

    try:
        assert provider.poll(handle, limit=1) == ()
        recovery = provider._source_recovery
        assert recovery is not None
        assert recovery.stop_done.wait(timeout=1.0) is True

        # The exact old-client receipt is consumed before the one reconnect
        # worker begins native startup. The owner poll only launches it.
        started = time.monotonic()
        assert provider.poll(handle, limit=1) == ()
        assert time.monotonic() - started < 0.25
        assert startup_entered.wait(timeout=1.0) is True
        assert created[0] is old_client
        new_client = created[1]
        worker = recovery.reconnect_worker
        assert worker is not None
        assert worker.ident != owner_thread_id
        assert recovery.stop_receipt is exact_receipt
        assert recovery.reconnect_done.is_set() is False
        assert recovery.reconnected_client is None
        assert new_client.start_thread_id == worker.ident

        # CtpMarketStream.connect holds its callback lock across start().
        # Repeated owner polls and close must remain bounded while that native
        # startup call is blocked, and neither may reset an epoch or open a
        # second replacement client.
        release_timer = threading.Timer(0.5, allow_startup.set)
        release_timer.start()
        for _ in range(3):
            started = time.monotonic()
            assert provider.poll(handle, limit=1) == ()
            assert time.monotonic() - started < 0.25
        started = time.monotonic()
        assert provider.close() is False
        assert time.monotonic() - started < 0.25
        assert provider.source_epoch_reset_required(handle) is False
        assert len(created) == 2
        assert recovery.reconnect_worker is worker
        assert recovery.reconnect_done.is_set() is False

        # Once the bounded recovery deadline expires, owner polling must still
        # return while native startup owns the stream lock. It fences provider
        # publication and retains custody until the exact worker exits.
        time.sleep(0.16)
        started = time.monotonic()
        assert provider.poll(handle, limit=1) == ()
        assert time.monotonic() - started < 0.25
        # Iteration 62, defect 25: a start past its deadline is not final.  The
        # attempt is abandoned (cancelled, publication revoked) and the next
        # one begins only after this worker has returned.
        assert recovery.state == "abandoning"
        assert provider.source_recovery_state(handle) == "recovering"
        assert recovery.reconnect_cancelled.is_set() is True
        assert provider.source_epoch_reset_required(handle) is False
        started = time.monotonic()
        assert provider.close() is False
        assert time.monotonic() - started < 0.25

        allow_startup.set()
        release_timer.cancel()
        assert recovery.reconnect_done.wait(timeout=1.0) is True
        worker.join(timeout=1.0)
        assert not worker.is_alive()
        assert recovery.reconnect_succeeded is True
        assert recovery.reconnect_error is None
        assert recovery.reconnected_client is new_client
        assert recovery.reconnect_fenced is True
        assert provider._known_handles[handle].stream.quote_v2_service_fail_closed is True
        assert provider._known_handles[handle].stream.get_quote_v2_service_ready_scope() is None
        assert provider.source_epoch_reset_required(handle) is False
        # The late client stays fenced; the next attempt stops it first.
        assert provider.poll(handle, limit=1) == ()
        retry = provider._source_recovery
        assert retry is not recovery and retry.attempt == 2
        assert retry.old_client is new_client and retry.state == "stopping"
        assert provider.poll(handle, limit=1) == ()  # starts the stop observer
        assert retry.stop_done.wait(timeout=1.0) is True
        assert provider.poll(handle, limit=1) == ()
        assert retry.state == "retry_wait"
        assert provider._known_handles[handle].stream._md_client is None
        assert new_client.stop_wait_calls >= 1
        assert len(created) == 2
        assert provider.close() is True
    finally:
        allow_startup.set()
        if "release_timer" in locals():
            release_timer.cancel()
        recovery = provider._source_recovery
        if recovery is not None:
            if recovery.stop_worker is not None:
                recovery.stop_worker.join(timeout=1.0)
            if recovery.reconnect_worker is not None:
                recovery.reconnect_worker.join(timeout=1.0)


def test_ctp_market_provider_closes_constructor_failed_reconnect_from_exact_old_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _SyntheticMdClient.instances.clear()
    created: list[_SyntheticMdClient] = []
    constructor_attempts = 0

    def make_client(*args: object) -> _SyntheticMdClient:
        nonlocal constructor_attempts
        constructor_attempts += 1
        if constructor_attempts > 1:
            raise RuntimeError("synthetic replacement constructor failure")
        client = _SyntheticMdClient(*args)
        created.append(client)
        return client

    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", make_client)
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=1.0,
    )
    handle = provider.subscribe(_key(), generation="hub-generation-r1")
    (old_client,) = created
    exact_receipt = CtpNativeStopReceipt(
        connection_generation=old_client.connection_generation,
        join_required=False,
        join_completed=True,
        native_released=True,
        thread_alive=False,
        timed_out=False,
    )
    old_client.stop_receipts.append(exact_receipt)
    old_client.emit_disconnect()

    assert provider.poll(handle, limit=1) == ()
    recovery = provider._source_recovery
    assert recovery is not None
    assert recovery.stop_done.wait(timeout=1.0) is True
    assert recovery.stop_receipt is exact_receipt

    assert provider.poll(handle, limit=1) == ()
    worker = recovery.reconnect_worker
    assert worker is not None
    assert recovery.reconnect_done.wait(timeout=1.0) is True
    worker.join(timeout=1.0)
    assert not worker.is_alive()
    assert constructor_attempts == 2
    assert created == [old_client]
    assert recovery.reconnect_succeeded is False
    assert recovery.reconnected_client is None

    stream = provider._known_handles[handle].stream
    assert stream._md_client is None
    assert stream.state is live_ctp_feed.ConnectionState.ERROR
    assert stream._quote_v2_service_recovery_stopped_client is old_client
    assert (
        stream._quote_v2_service_recovery_stopped_generation == exact_receipt.connection_generation
    )
    assert old_client.stop_wait_calls == 1

    assert provider.poll(handle, limit=1) == ()
    # Iteration 62, defect 25: a replacement that could not be constructed is
    # retried from the same confirmed old-client stop (not observed again).
    retry = provider._source_recovery
    assert retry is not recovery and retry.attempt == 2
    assert retry.state == "retry_wait" and retry.old_client is old_client
    assert retry.stop_receipt is exact_receipt
    assert provider.source_recovery_state(handle) == "recovering"
    assert provider.close() is True
    assert stream.state is live_ctp_feed.ConnectionState.DISCONNECTED
    assert stream._running is False
    assert stream._md_client is None
    assert old_client.stop_calls == 0
    assert old_client.native_stop_requests == 1
    assert old_client.stop_wait_calls == 1
    assert constructor_attempts == 2


def test_ctp_market_provider_recovery_without_fresh_ack_tick_publishes_nothing_while_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _SyntheticMdClient.instances.clear()
    original_factory = _SyntheticMdClient
    created: list[_SyntheticMdClient] = []

    def make_client(*args: object) -> _SyntheticMdClient:
        client = original_factory(*args)
        if created:
            client.emit_startup_readiness_tick = False
            client.emit_tick_before_startup_acks = True
        created.append(client)
        return client

    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", make_client)
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=0.05,
    )
    handle = provider.subscribe(_key(), generation="hub-generation-r1")
    old_client = created[0]
    old_client.emit_disconnect()
    assert provider.poll(handle, limit=1) == ()
    recovery = provider._source_recovery
    assert recovery is not None
    assert recovery.stop_done.wait(timeout=1.0) is True
    assert provider.poll(handle, limit=1) == ()
    assert recovery.reconnect_done.wait(timeout=1.0) is True
    assert recovery.reconnect_worker is not None
    recovery.reconnect_worker.join(timeout=1.0)
    assert provider.poll(handle, limit=1) == ()
    new_client = created[1]
    assert provider.poll(handle, limit=1) == ()
    assert provider._known_handles[handle].stream.get_quote_v2_service_ready_scope() is None
    # The reconnect fake sent a tick only after all ACKs; with that fresh tick
    # deliberately omitted, no new scope or Hub reset is authorized.
    assert new_client.subscribed == ["IF2612"]
    assert provider.source_epoch_reset_required(handle) is False
    time.sleep(0.06)
    assert provider.poll(handle, limit=1) == ()
    # Iteration 62 continuity-7: the recovery deadline bounds only the native
    # stop and start.  A started replacement that is not yet ticking (a front
    # can stay closed for hours between sessions) is awaited, but nothing is
    # authorized meanwhile: no scope, no reset, no event, no descriptor.
    assert provider._source_recovery is recovery
    assert recovery.state == "connecting"
    assert provider._known_handles[handle].stream.quote_v2_service_fail_closed is False
    assert provider.source_epoch_reset_required(handle) is False
    assert provider._known_handles[handle].stream.get_quote_v2_service_ready_scope() is None
    assert (
        provider.describe_source(
            handle,
            key=handle.key,
            generation=handle.generation,
            stream_id=handle.key.stream_id,
            epoch="hub-epoch-r1",
        )
        is None
    )
    assert provider.close() is True


def test_ctp_market_provider_close_retries_failed_start_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _SyntheticMdClient.instances.clear()
    _SyntheticMdClient.authenticate = False
    _SyntheticMdClient.stop_receipts_on_create = [
        CtpNativeStopReceipt(
            connection_generation=1,
            join_required=False,
            join_completed=True,
            native_released=False,
            thread_alive=False,
            timed_out=False,
        )
    ]
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=0.05,
        stop_timeout_seconds=2.0,
    )
    try:
        with pytest.raises(CtpQuoteV2MarketProviderError) as error:
            provider.subscribe(_key(), generation="hub-generation-r1")
        assert error.value.code == "CTP_MARKET_AUTH_TIMEOUT"
        assert provider.diagnostics["pending_start_cleanup"] == 1
        (client,) = _SyntheticMdClient.instances
        client.stop_receipts.append(
            CtpNativeStopReceipt(
                connection_generation=1,
                join_required=False,
                join_completed=True,
                native_released=True,
                thread_alive=False,
                timed_out=False,
            )
        )
        assert provider.close() is True
        assert provider.diagnostics["pending_start_cleanup"] == 0
        assert client.stop_wait_calls == 2
    finally:
        _SyntheticMdClient.authenticate = True
        _SyntheticMdClient.stop_receipts_on_create = []


@pytest.mark.parametrize(
    ("start_failure_type", "cleanup_failure_type"),
    (
        (KeyboardInterrupt, SystemExit),
        (SystemExit, KeyboardInterrupt),
    ),
)
def test_ctp_market_provider_retains_stream_when_start_and_cleanup_are_interrupted(
    monkeypatch: pytest.MonkeyPatch,
    start_failure_type: type[BaseException],
    cleanup_failure_type: type[BaseException],
) -> None:
    _SyntheticMdClient.instances.clear()
    _SyntheticMdClient.authenticate = True
    _SyntheticMdClient.stop_receipts_on_create = [
        CtpNativeStopReceipt(
            connection_generation=1,
            join_required=False,
            join_completed=True,
            native_released=False,
            thread_alive=False,
            timed_out=False,
        )
    ]
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)
    start_failure = start_failure_type("native startup interrupted")
    cleanup_failure = cleanup_failure_type("native cleanup interrupted")
    start_attempts: list[CtpMarketStream] = []
    cleanup_calls = 0
    original_stop = CtpMarketStream.stop

    def factory(key: MarketSubscriptionKey, queue: BoundedCtpQuoteV2Queue) -> CtpMarketStream:
        stream = _stream_factory(key, queue)
        start_attempts.append(stream)
        return stream

    def start_then_interrupt(stream: CtpMarketStream) -> None:
        # Run the real CTP connect binding and login callback first, then
        # interrupt the caller after a native client has been installed.
        stream.connect()
        raise start_failure

    def cleanup_interrupts_once(stream: CtpMarketStream) -> None:
        nonlocal cleanup_calls
        cleanup_calls += 1
        if cleanup_calls == 1:
            raise cleanup_failure
        original_stop(stream)

    monkeypatch.setattr(CtpMarketStream, "start", start_then_interrupt)
    monkeypatch.setattr(CtpMarketStream, "stop", cleanup_interrupts_once)
    provider = CtpQuoteV2MarketProvider(
        stream_factory=factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
    )

    try:
        with pytest.raises(start_failure_type) as error:
            provider.subscribe(_key(), generation="hub-generation-interrupted")

        assert error.value is start_failure
        (stream,) = start_attempts
        (client,) = _SyntheticMdClient.instances
        (pending,) = provider._pending_start_cleanup
        assert pending.stream is stream
        assert pending.native_client is client
        assert pending.native_stop_confirmed is False
        assert provider.diagnostics["pending_start_cleanup"] == 1

        # A later owner-thread close retries the exact retained stream.  The
        # first native receipt remains uncertain; only the second confirms it.
        assert provider.close() is False
        (pending,) = provider._pending_start_cleanup
        assert pending.stream is stream
        assert pending.native_client is client
        # The provider observed the later receipt once, but keeps local
        # stream ownership until the next owner close applies it.
        assert client.stop_wait_calls == 2
        assert client.native_stop_requests == 1
        assert provider.close() is True
        assert provider.diagnostics["pending_start_cleanup"] == 0
        assert client.stop_wait_calls == 2
        assert client.native_stop_requests == 1
    finally:
        _SyntheticMdClient.authenticate = True
        _SyntheticMdClient.stop_receipts_on_create = []


def test_ctp_native_callback_queue_is_bounded_and_nonblocking() -> None:
    callback_queue = BoundedCtpQuoteV2Queue(capacity=2)
    callback_queue.put("first", block=True, timeout=0)
    callback_queue.put("second", block=True, timeout=0)
    callback_queue.put("third", block=True, timeout=0)

    assert callback_queue.dropped_oldest == 1
    assert callback_queue.drain(2) == ("second", "third")
    assert callback_queue.size == 0


def _added_key() -> MarketSubscriptionKey:
    return _key(
        instrument=MarketInstrumentKey(
            provider="ctp",
            venue="CFFEX",
            environment="simnow",
            product_type="future",
            instrument_id="IH2612",
            native_symbol="IH2612",
        )
    )


class _AsyncAckMdClient(_SyntheticMdClient):
    """A real front acknowledges an added subscription later, on its own thread."""

    ack_delay_seconds: float | None = 0.15
    ack_error_id = 0

    def subscribe_additional(self, instruments: list[str]) -> tuple[str, ...]:
        self.subscribe_additional_calls += 1
        additions = tuple(item for item in instruments if item not in self.subscribed)
        self.subscribed.extend(additions)
        if additions and self.ack_delay_seconds is not None:
            request_id = self.next_request_id
            self.next_request_id += 1
            timer = threading.Timer(
                self.ack_delay_seconds,
                self.emit_subscription_batch,
                args=(additions,),
                kwargs={"request_id": request_id, "error_id": self.ack_error_id},
            )
            timer.daemon = True
            timer.start()
        return additions


def _async_ack_provider(
    monkeypatch: pytest.MonkeyPatch, *, delay: float | None, error_id: int = 0, timeout: float = 2.0
) -> CtpQuoteV2MarketProvider:
    _SyntheticMdClient.instances.clear()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _AsyncAckMdClient)
    monkeypatch.setattr(_AsyncAckMdClient, "ack_delay_seconds", delay)
    monkeypatch.setattr(_AsyncAckMdClient, "ack_error_id", error_id)
    return CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=timeout,
    )


def test_added_key_is_acquired_only_after_the_asynchronous_venue_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Iteration 62 (SimNow 2026-11-06): the Gateway Hub describes an added key's
    source in the same subscribe call; a real front acknowledges it later."""

    provider = _async_ack_provider(monkeypatch, delay=0.15)
    first_key, added_key = _key(), _added_key()
    first = provider.subscribe(first_key, generation="hub-generation-a")

    started = time.monotonic()
    added = provider.subscribe(added_key, generation="hub-generation-b")
    assert time.monotonic() - started >= 0.1  # returned after the acknowledgement

    descriptor = provider.describe_source(
        added,
        key=added_key,
        generation="hub-generation-b",
        stream_id=added_key.stream_id,
        epoch="hub-epoch-b",
    )
    assert descriptor is not None
    assert descriptor.key == added_key
    assert (
        provider.describe_source(
            first,
            key=first_key,
            generation="hub-generation-a",
            stream_id=first_key.stream_id,
            epoch="hub-epoch-a",
        )
        is not None
    )
    assert provider._known_handles[first].stream.quote_v2_service_fail_closed is False
    assert provider.unsubscribe(added) is True
    assert provider.unsubscribe(first) is True
    assert provider.diagnostics["active_sessions"] == 0


@pytest.mark.parametrize(
    ("delay", "error_id"),
    [(None, 0), (0.05, 16)],  # no acknowledgement at all / the venue rejects the add
)
def test_unacknowledged_added_key_fails_the_shared_session_closed(
    monkeypatch: pytest.MonkeyPatch, delay: float | None, error_id: int
) -> None:
    provider = _async_ack_provider(monkeypatch, delay=delay, error_id=error_id, timeout=0.4)
    first = provider.subscribe(_key(), generation="hub-generation-a")
    stream = provider._known_handles[first].stream

    started = time.monotonic()
    with pytest.raises(CtpQuoteV2MarketProviderError) as error:
        provider.subscribe(_added_key(), generation="hub-generation-b")
    elapsed = time.monotonic() - started

    assert error.value.code == "CTP_MARKET_SUBSCRIBE_UNACKNOWLEDGED"
    if delay is not None:
        assert elapsed < 0.35  # a rejection fails promptly, not at the timeout
    # The native add was sent: its outcome is ambiguous, so the shared session
    # is fenced and only the existing handle remains, as cleanup authority.
    assert stream._ambiguous_quote_v2_subscriptions == {"IH2612"}
    assert stream.get_quote_clock_source_scope() is None
    assert stream.state is ConnectionState.ERROR
    assert set(provider._handles_by_symbol) == {"IF2612"}
    assert provider.unsubscribe(first) is True
    assert provider.diagnostics["active_handles"] == 0


# ---------------------------------------------------------------------------
# D62-38 (iteration 62): continuity means the current scope with no locally
# known loss; volume accounting is bar-only.  Evidence level: UNIT/FAKE (the
# synthetic MdClient drives the real CtpMarketStream callbacks).

_CTP_TZ = timezone(timedelta(hours=8))


class _LiveBookMdClient(_SyntheticMdClient):
    """Every tick carries a full valid book stamped with the current CTP time."""

    def __init__(self, *args: object) -> None:
        super().__init__(*args)
        self.trading_day: str | None = None

    def emit_tick(self, **fields: object) -> None:
        now = datetime.now(_CTP_TZ)
        tick: dict[str, object] = {
            "ExchangeID": "CFFEX",
            "LastPrice": 4_001.0,
            "BidPrice1": 4_000.0,
            "BidVolume1": 2,
            "AskPrice1": 4_002.0,
            "AskVolume1": 3,
            "OpenInterest": 1_000.0,
            "Turnover": 1.0,
            "UpperLimitPrice": 4_200.0,
            "LowerLimitPrice": 3_800.0,
        }
        tick.update(fields)
        tick.update(
            TradingDay=self.trading_day or now.strftime("%Y%m%d"),
            ActionDay=now.strftime("%Y%m%d"),
            UpdateTime=now.strftime("%H:%M:%S"),
            UpdateMillisec=now.microsecond // 1000,
        )
        super().emit_tick(**tick)


def _live_provider(
    monkeypatch: pytest.MonkeyPatch, *, queue_capacity: int = 1_024
) -> tuple[CtpQuoteV2MarketProvider, object, _LiveBookMdClient]:
    _SyntheticMdClient.instances.clear()
    _SyntheticMdClient.authenticate = True
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _LiveBookMdClient)
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        queue_capacity=queue_capacity,
        connect_timeout_seconds=1.0,
    )
    handle = provider.subscribe(_key(), generation="hub-generation-c1")
    (client,) = _SyntheticMdClient.instances
    return provider, handle, client


def _tick_facts(event: object) -> tuple[object, ...]:
    data = event.data
    return (
        data["delta_volume"],
        data["volume_complete"],
        data["volume_quality"],
        data["continuity_status"],
    )


def test_the_readiness_tick_is_published_as_a_continuous_volume_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The startup tick (Volume=1) proves the source flows; it is no longer
    # discarded but published first, tradable for its price if fresh.
    provider, handle, client = _live_provider(monkeypatch)
    client.emit_tick(InstrumentID="IF2612", Volume=6)
    readiness, counted = provider.poll(handle, limit=8)
    assert readiness.data["cumulative_volume"] == 1.0
    assert _tick_facts(readiness) == (0.0, False, "baseline", "continuous")
    assert readiness.data["quality_flags"] == []
    assert readiness.data["execution_eligible"] is False  # the SDK qualifies later
    assert _tick_facts(counted) == (5.0, True, "continuous", "continuous")
    assert provider.close() is True


def test_a_trading_day_switch_starts_a_continuous_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, handle, client = _live_provider(monkeypatch)
    client.emit_tick(InstrumentID="IF2612", Volume=900)
    client.trading_day = "20991231"  # the next trading day on the same session
    client.emit_tick(InstrumentID="IF2612", Volume=4)
    client.emit_tick(InstrumentID="IF2612", Volume=9)
    _readiness, _old_day, new_day, resumed = provider.poll(handle, limit=8)
    assert new_day.data["trading_date"] == "2099-12-31"
    assert _tick_facts(new_day) == (0.0, False, "baseline", "continuous")
    assert new_day.data["quality_flags"] == []
    assert _tick_facts(resumed) == (5.0, True, "continuous", "continuous")
    assert provider.close() is True


def test_a_volume_decrease_is_continuous_with_only_the_volume_flagged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, handle, client = _live_provider(monkeypatch)
    client.emit_tick(InstrumentID="IF2612", Volume=50)
    client.emit_tick(InstrumentID="IF2612", Volume=40)
    _readiness, _counted, reset = provider.poll(handle, limit=8)
    assert _tick_facts(reset) == (0.0, False, "discontinuous", "continuous")
    assert reset.data["quality_flags"] == ["VOLUME_DISCONTINUITY"]
    assert provider.close() is True


@pytest.mark.parametrize(
    ("book", "flag", "absent"),
    [
        (
            {
                "LastPrice": 4_200.0,
                "BidPrice1": 4_200.0,
                "BidVolume1": 80,
                "AskPrice1": sys.float_info.max,
                "AskVolume1": 0,
            },
            "LIMIT_LOCKED_UP",
            "ask_price",
        ),
        (
            {
                "LastPrice": 3_800.0,
                "AskPrice1": 3_800.0,
                "AskVolume1": 80,
                "BidPrice1": sys.float_info.max,
                "BidVolume1": 0,
            },
            "LIMIT_LOCKED_DOWN",
            "bid_price",
        ),
    ],
)
def test_a_limit_locked_one_sided_book_is_a_valid_continuous_quote(
    monkeypatch: pytest.MonkeyPatch, book: dict[str, float], flag: str, absent: str
) -> None:
    provider, handle, client = _live_provider(monkeypatch)
    client.emit_tick(InstrumentID="IF2612", Volume=7, **book)
    _readiness, locked = provider.poll(handle, limit=8)
    assert _tick_facts(locked) == (6.0, True, "continuous", "continuous")
    assert locked.data["quality_flags"] == sorted([flag, "ZERO_DEPTH"])
    # The empty side is absent, never CTP's DBL_MAX sentinel.
    assert locked.data[absent] is None
    assert locked.data["upper_limit"] == 4_200.0 and locked.data["lower_limit"] == 3_800.0
    assert provider.close() is True


def test_quote_warnings_are_not_reported_as_provider_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, handle, client = _live_provider(monkeypatch)
    client.emit_tick(InstrumentID="IF2612", Volume=2, BidPrice1=4_001.0, AskPrice1=4_001.0)
    client.emit_tick(InstrumentID="IF2612", Volume=3, AskVolume1=0)
    _readiness, locked, thin = provider.poll(handle, limit=8)
    assert locked.data["quality_flags"] == ["LOCKED_BOOK"]
    assert thin.data["quality_flags"] == ["ZERO_DEPTH"]
    assert {locked.data["continuity_status"], thin.data["continuity_status"]} == {"continuous"}
    assert provider.close() is True


def test_a_genuinely_invalid_quote_stays_a_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, handle, client = _live_provider(monkeypatch)
    client.emit_tick(InstrumentID="IF2612", Volume=5, BidPrice1=4_003.0, AskPrice1=4_002.0)
    client.emit_tick(InstrumentID="IF2612", Volume=6, AskPrice1=sys.float_info.max, AskVolume1=0)
    client.emit_tick(InstrumentID="IF2612", Volume=8)
    _readiness, crossed, one_sided, after = provider.poll(handle, limit=8)
    for invalid in (crossed, one_sided):
        assert _tick_facts(invalid) == (0.0, False, "unavailable", "gap")
        assert "PROVIDER_QUALITY_FAILURE" in invalid.data["quality_flags"]
        assert not {"LIMIT_LOCKED_UP", "LIMIT_LOCKED_DOWN"} & set(invalid.data["quality_flags"])
    assert one_sided.data["ask_price"] is None  # not at the limit: still invalid
    assert _tick_facts(after) == (7.0, True, "continuous", "continuous")
    assert provider.close() is True


def test_a_dropped_queue_entry_makes_the_next_drained_tick_a_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, handle, client = _live_provider(monkeypatch, queue_capacity=2)
    for volume in (10, 20, 30, 40):  # readiness + 4 ticks into 2 slots: 3 dropped
        client.emit_tick(InstrumentID="IF2612", Volume=volume)
    after_loss, next_tick = provider.poll(handle, limit=8)
    assert after_loss.data["cumulative_volume"] == 30.0
    # Its own delta is kept, but the dropped rows' volume is missing.
    assert _tick_facts(after_loss) == (10.0, False, "discontinuous", "gap")
    assert _tick_facts(next_tick) == (10.0, True, "continuous", "continuous")
    assert provider.diagnostics["dropped_oldest"] == 3
    client.emit_tick(InstrumentID="IF2612", Volume=41)
    (resumed,) = provider.poll(handle, limit=8)
    assert _tick_facts(resumed) == (1.0, True, "continuous", "continuous")
    assert provider.close() is True


def test_a_queue_loss_is_reported_once_and_cleared_with_the_queue() -> None:
    queue = BoundedCtpQuoteV2Queue(capacity=1)
    queue.put("a")
    queue.put("b")
    assert queue.drain_marking_loss(4) == (("b",), True)
    assert queue.drain_marking_loss(4) == ((), False)
    queue.put("c")
    assert queue.drain_marking_loss(4) == (("c",), False)
    queue.put("d")
    queue.put("e")
    queue.clear()  # a recovery discards the scope with its pending loss
    queue.put("f")
    assert queue.drain_marking_loss(4) == (("f",), False)


def _finish_recovery(provider: CtpQuoteV2MarketProvider, handle: object, epoch: str) -> None:
    """Drive the owner polls until the replacement source needs a Hub epoch."""

    deadline = time.monotonic() + 3.0
    while not provider.source_epoch_reset_required(handle):
        assert provider.poll(handle, limit=8) == ()  # nothing published meanwhile
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert provider.acknowledge_source_epoch_reset(handle, epoch=epoch) is True


def test_a_disconnect_still_publishes_nothing_until_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, handle, client = _live_provider(monkeypatch)
    client.emit_tick(InstrumentID="IF2612", Volume=2)
    assert len(provider.poll(handle, limit=8)) == 2
    client.emit_disconnect()
    client.emit_tick(InstrumentID="IF2612", Volume=3)  # late callback, old session
    assert provider.poll(handle, limit=8) == ()
    assert provider.diagnostics["source_recovery_active"] == 1
    assert provider._known_handles[handle].queue.size == 0
    _finish_recovery(provider, handle, "hub-epoch-c2")
    events = provider.poll(handle, limit=8)
    assert events and all(
        event.data["provider_connection_generation"]
        == provider._known_handles[handle].source_scope.connection_generation
        for event in events
    )
    assert 3.0 not in {event.data["cumulative_volume"] for event in events}
    assert provider.close() is True


def test_the_first_tick_after_a_reconnect_is_a_continuous_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, handle, client = _live_provider(monkeypatch)
    client.emit_tick(InstrumentID="IF2612", Volume=2)
    assert len(provider.poll(handle, limit=8)) == 2
    old_scope = provider._known_handles[handle].source_scope
    client.emit_disconnect()
    _finish_recovery(provider, handle, "hub-epoch-c2")
    # The replacement session's readiness tick (Volume=1) is published first.
    readiness, *_ = provider.poll(handle, limit=8)
    assert provider._known_handles[handle].source_scope is not old_scope
    assert readiness.data["provider_connection_generation"] > old_scope.connection_generation
    assert (
        readiness.data["clock_source_session_id"]
        == provider._known_handles[handle].source_scope.clock_source_session_id
    )
    assert _tick_facts(readiness) == (0.0, False, "baseline", "continuous")
    assert provider.close() is True


def test_sdk_qualification_trades_the_fresh_first_tick_but_never_a_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unchanged SDK rule (FRESH and continuous) now implements D62-38."""

    clock = pytest.importorskip("bt_api_py.clock_verification")
    from bt_api_base.market_tick_protocol import (
        MarketEventCursor,
        MarketFreshnessStatus,
        MarketTickPayload,
        bind_market_tick_event,
    )

    provider, handle, client = _live_provider(monkeypatch, queue_capacity=2)
    source = provider.describe_source(
        handle,
        key=handle.key,
        generation=handle.generation,
        stream_id=handle.key.stream_id,
        epoch="hub-epoch-c1",
    )
    assert source is not None
    evidence = clock.ClockEvidence(
        offset_ns=0,
        error_bound_ns=1_000_000,
        server="fake-sntp",
        method="fake",
        measured_monotonic_ns=0,
        valid_until_monotonic_ns=2**62,
    )
    check = clock.VenueClockCheck(
        consistent=True, difference_ms=0.0, tolerance_ms=50.0, source="fake"
    )
    sequence = 0

    def qualified(events: tuple[object, ...]) -> list[object]:
        nonlocal sequence
        result = []
        for event in events:
            sequence += 1
            bound = bind_market_tick_event(
                MarketTickPayload.from_dict(event.data),
                source,
                MarketEventCursor(source.stream_id, source.epoch, sequence),
            )
            result.append(
                clock.qualify_market_tick_event(bound, evidence, check, max_latency_seconds=60.0)
            )
        return result

    client.emit_tick(InstrumentID="IF2612", Volume=1, BidPrice1=4_003.0, AskPrice1=4_002.0)
    readiness, crossed = qualified(provider.poll(handle, limit=8))
    for tick in (readiness, crossed):
        assert tick.data.freshness_status is MarketFreshnessStatus.FRESH
    assert readiness.data.volume_quality == "baseline"
    assert readiness.data.execution_eligible is True  # the first tick trades on its price
    assert crossed.data.execution_eligible is False

    client.emit_tick(
        InstrumentID="IF2612",
        Volume=2,
        LastPrice=4_200.0,
        BidPrice1=4_200.0,
        AskPrice1=sys.float_info.max,
        AskVolume1=0,
    )
    (locked,) = qualified(provider.poll(handle, limit=8))
    assert locked.data.execution_eligible is True  # the venue judges the order (D62-33)

    for volume in (3, 4, 5):  # one more than the two queue slots: one dropped
        client.emit_tick(InstrumentID="IF2612", Volume=volume)
    after_loss, next_tick = qualified(provider.poll(handle, limit=8))
    assert after_loss.data.continuity_status == "gap"
    assert after_loss.data.execution_eligible is False
    assert next_tick.data.execution_eligible is True
    assert provider.close() is True
