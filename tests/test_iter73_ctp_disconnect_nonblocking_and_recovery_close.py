"""Iteration 73.10 regression tests: non-blocking TD disconnect and recovery close."""

from __future__ import annotations

import threading
import time
from dataclasses import replace

import pytest
from bt_api_base.exceptions import ExchangeConnectionError
from test_iter63_gateway_session import prepared  # noqa: F401
from test_market_provider import (
    _ENTITLEMENT_REF,
    _SOURCE_REF,
    _key,
    _stream_factory,
    _SyntheticMdClient,
)

from bt_api_ctp.ctp.client import CtpNativeStopReceipt
from bt_api_ctp.feeds import live_ctp_feed
from bt_api_ctp.gateway_session import CtpGatewaySessionError
from bt_api_ctp.market_provider import (
    CtpQuoteV2MarketProvider,
    _SourceRecoveryContractError,
)


def _complete_receipt(generation: int) -> CtpNativeStopReceipt:
    return CtpNativeStopReceipt(
        connection_generation=generation,
        join_required=False,
        join_completed=True,
        native_released=True,
        thread_alive=False,
        timed_out=False,
    )


def _incomplete_receipt(generation: int) -> CtpNativeStopReceipt:
    return CtpNativeStopReceipt(
        connection_generation=generation,
        join_required=False,
        join_completed=True,
        native_released=False,
        thread_alive=False,
        timed_out=True,
    )


def test_td_disconnect_borrow_refresh_and_retained_market_fail_fast(prepared, monkeypatch):
    """TD disconnect must never block owner in feed.connect()/wait_ready(30s)."""
    create, _, _, feeds, _, _, _, _ = prepared
    session = create(connect_timeout_seconds=10.0)
    session.connect(generation="iter73-td-drop", timeout=10.0)
    feed = feeds[0]
    trader = feed.trader_client
    connect_calls = []
    monkeypatch.setattr(feed, "connect", lambda: connect_calls.append(True))

    trader._spi.OnFrontDisconnected(4097)
    assert session.connection_status() == "reconnecting"

    started = time.monotonic()
    with pytest.raises(ExchangeConnectionError):
        session._reader.borrow_request_feed()
    with pytest.raises(CtpGatewaySessionError, match="^SESSION_UNAVAILABLE$"):
        session.refresh_session()
    with pytest.raises(CtpGatewaySessionError, match="^SESSION_UNAVAILABLE$"):
        _ = session.market_provider
    # retained_market_provider allows MD polling & recovery while TD reconnects.
    retained = session.retained_market_provider()
    elapsed = time.monotonic() - started

    assert retained is session._market
    assert connect_calls == []
    assert elapsed < 0.5

    # Tampered binding still fails closed with SESSION_CHANGED.
    original_spi = trader._spi
    trader._spi = object()
    with pytest.raises(CtpGatewaySessionError, match="^SESSION_CHANGED$"):
        session.retained_market_provider()
    trader._spi = original_spi

    assert session.close() is True
    with pytest.raises(CtpGatewaySessionError, match="^SESSION_NOT_CONNECTED$"):
        session.retained_market_provider()


def test_close_settles_confirmed_stopping_recovery_without_extra_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exact Run #2 Half B repro: close() during state='stopping' after stop_worker finished."""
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
        stop_timeout_seconds=1.0,
    )
    handle = provider.subscribe(_key(), generation="hub-g1")
    (old_client,) = created
    old_client.stop_receipts.append(_complete_receipt(old_client.connection_generation))

    old_client.emit_disconnect()
    # One poll enters state='stopping' and launches stop_worker; no second poll runs.
    assert provider.poll(handle, limit=1) == ()
    recovery = provider._source_recovery
    assert recovery is not None and recovery.state == "stopping"
    assert recovery.stop_done.wait(timeout=2.0) is True
    assert recovery.state == "stopping"
    assert recovery.stop_receipt is not None and recovery.stop_receipt.complete is True

    assert provider.close() is True
    assert len(created) == 1
    assert old_client.stop_wait_calls == 1
    assert provider.diagnostics["active_handles"] == 0


def test_close_settles_stopping_without_worker_and_after_stop_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """close() observes old_client stop when no worker ran or prior stop timed out; contract errors stay closed."""
    _SyntheticMdClient.instances.clear()
    created: list[_SyntheticMdClient] = []

    def make_client(*args: object) -> _SyntheticMdClient:
        client = _SyntheticMdClient(*args)
        created.append(client)
        return client

    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", make_client)

    # Case 1: _begin_source_recovery ran, close() called before _drive_source_recovery launched stop_worker.
    # CTP-Q01-04: the owner no longer calls stop_and_wait itself; it hands the
    # bounded observation to a worker and returns "not closed" at once. The
    # worker's confirmed receipt lets the next close() finish.
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=1.0,
        stop_timeout_seconds=1.0,
    )
    handle = provider.subscribe(_key(), generation="hub-g1")
    old_client = created[-1]
    old_client.stop_receipts.append(_complete_receipt(old_client.connection_generation))
    old_client.emit_disconnect()
    provider._begin_source_recovery(provider._stream)
    recovery = provider._source_recovery
    assert recovery is not None and recovery.state == "stopping" and recovery.stop_worker is None
    assert provider.close() is False
    assert recovery.stop_worker is not None
    assert recovery.stop_done.wait(timeout=2.0) is True
    assert old_client.stop_wait_calls >= 1 and old_client.native_stop_requests == 1
    assert provider.close() is True
    assert len(created) == 1

    # Case 2: stop_worker timed out -> incomplete close stays False, later confirmed receipt closes True.
    provider2 = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=0.05,
        stop_timeout_seconds=1.5,
    )
    handle2 = provider2.subscribe(_key(), generation="hub-g2")
    old_client2 = created[-1]
    gen2 = old_client2.connection_generation
    old_client2.stop_receipts.extend([_incomplete_receipt(gen2)] * 20)
    old_client2.emit_disconnect()
    assert provider2.poll(handle2, limit=1) == ()
    recovery2 = provider2._source_recovery
    assert recovery2 is not None
    assert recovery2.stop_done.wait(timeout=2.0) is True
    assert recovery2.stop_timed_out is True

    # Still incomplete on close retry -> fail closed.
    old_client2.stop_receipts.clear()
    old_client2.stop_receipts.append(_incomplete_receipt(gen2))
    assert provider2.close() is False

    # Contract error must stay fail closed even if client later returns complete.
    recovery2.stop_error = _SourceRecoveryContractError("stop_receipt_invalid")
    old_client2.stop_receipts.append(_complete_receipt(gen2))
    assert provider2.close() is False

    # Clear injected contract error: a confirmed receipt is picked up by a
    # fresh close()-driven worker, and the following close() finishes.
    recovery2.stop_error = None
    assert provider2.close() is False
    assert recovery2.stop_done.wait(timeout=2.0) is True
    assert recovery2.stop_receipt.complete is True
    assert provider2.close() is True
    assert len(created) == 2


def test_close_settles_finished_reconnecting_and_abandoning_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """close() finishes cleanly when reconnect_worker already exited (bound or failed)."""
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
        connect_timeout_seconds=0.1,
        stop_timeout_seconds=1.0,
    )
    handle = provider.subscribe(_key(), generation="hub-g1")
    (old_client,) = created
    old_client.stop_receipts.append(_complete_receipt(old_client.connection_generation))
    old_client.emit_disconnect()
    assert provider.poll(handle, limit=1) == ()
    recovery = provider._source_recovery
    assert recovery is not None
    assert recovery.stop_done.wait(timeout=2.0) is True
    assert provider.poll(handle, limit=1) == ()
    assert startup_entered.wait(timeout=2.0) is True
    # Enter abandoning after deadline while worker is blocked.
    time.sleep(0.12)
    assert provider.poll(handle, limit=1) == ()
    assert recovery.state == "abandoning"
    assert provider.close() is False

    # Release worker so it binds & fences the late replacement client, then close immediately.
    new_client = created[1]
    new_client.stop_receipts.append(_complete_receipt(new_client.connection_generation))
    allow_startup.set()
    assert recovery.reconnect_done.wait(timeout=2.0) is True
    recovery.reconnect_worker.join(timeout=2.0)

    # Close stops the fenced replacement client and confirms cleanly without needing extra poll().
    assert provider.close() is True
    assert provider.diagnostics["active_handles"] == 0
    assert new_client.stop_wait_calls >= 1


def test_full_afternoon_close_md_and_td_disconnect_sequence(prepared, monkeypatch):
    """Replicate Run #2 15:54:21 MD+TD disconnect and verify nonblocking recovery + clean close."""
    create, _, _, feeds, _, streams, stops, fake_md = prepared
    fake_md.instances.clear()
    session = create(connect_timeout_seconds=15.0, stop_timeout_seconds=1.0)
    session.connect(generation="iter73-soak", timeout=15.0)
    feed = feeds[0]
    trader = feed.trader_client
    connect_calls = []
    monkeypatch.setattr(feed, "connect", lambda: connect_calls.append(True))

    key1 = _key()
    key2 = _key(instrument=replace(key1.instrument, instrument_id="IH2612", native_symbol="IH2612"))
    market = session.market_provider
    h1 = market.subscribe(key1, generation="m1")
    h2 = market.subscribe(key2, generation="m1")
    assert len(fake_md.instances) == 1
    old_md = fake_md.instances[0]
    old_md.stop_receipts.append(_complete_receipt(old_md.connection_generation))

    # 15:54:21.780: MD disconnects first; hub check initiates recovery.
    old_md.emit_disconnect()
    assert session.retained_market_provider().retained_events_ready(h1) is False
    recovery = market._source_recovery
    assert recovery is not None and recovery.state == "stopping"

    # 15:54:22.272: TD disconnects 0.5s later.
    trader._spi.OnFrontDisconnected(4097)
    assert session.connection_status() == "reconnecting"

    # Subsequent hub checks via retained_market_provider remain sub-millisecond and drive stop_worker.
    started = time.monotonic()
    assert recovery.stop_done.wait(timeout=2.0) is True
    for _ in range(5):
        assert session.retained_market_provider().retained_events_ready(h2) is False
    assert time.monotonic() - started < 1.0
    assert connect_calls == []

    # Shutdown while recovery is in flight / finished must confirm cleanly (market=True direct=True account=True).
    close_deadline = time.monotonic() + 3.0
    closed = False
    while time.monotonic() < close_deadline:
        if session.close() is True:
            closed = True
            break
        time.sleep(0.05)
    assert closed is True
    assert len(stops) == 1
    assert not market._active_handles and market._stream is None
