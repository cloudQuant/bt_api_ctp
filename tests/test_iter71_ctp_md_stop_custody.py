"""Synthetic legacy CTP MD stop-custody checks; no native/API access.

These checks cover this stream's client receipt and callback token only. They
do not prove all producers sharing a route queue are quiescent or that native
stop calls are time-bounded.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from bt_api_ctp.feeds import live_ctp_feed
from bt_api_ctp.feeds.live_ctp_feed import (
    ConnectionState,
    CtpMarketStream,
    CtpTradeStream,
)


def _receipt(*, generation: int = 7, released: bool = True):
    return live_ctp_feed.ctp_client.CtpNativeStopReceipt(
        connection_generation=generation,
        join_required=False,
        join_completed=False,
        native_released=released,
        thread_alive=not released,
        timed_out=not released,
    )


def _stream(client=None):
    value = CtpMarketStream(None, topics=[])
    value._md_client = client
    rows = []
    value.push_data = rows.append
    return value, rows


class _SyntheticMdClient:
    trusted_flow_binding = None

    def __init__(self, receipt=None, error=None):
        self.connection_generation = 7
        self.receipt = receipt
        self.error = error
        self.stop_calls = []
        self.legacy_stop_calls = []

    def stop_and_wait(self, *, timeout):
        self.stop_calls.append(timeout)
        if self.error is not None:
            raise self.error
        if self.receipt is not None:
            return self.receipt
        return _receipt(generation=self.connection_generation)

    def stop(self):
        self.legacy_stop_calls.append(True)


def test_legacy_md_detaches_only_after_exact_complete_stop_receipt():
    client = _SyntheticMdClient()
    stream, _rows = _stream(client)

    stream.disconnect()

    assert client.stop_calls == [2.0]
    assert client.legacy_stop_calls == []
    assert stream._md_client is None
    assert stream._legacy_md_stop_owner is None
    assert stream.state is ConnectionState.DISCONNECTED


@pytest.mark.parametrize(
    ("receipt", "message"),
    [
        (_receipt(released=False), "ctp_md_stop_unconfirmed"),
        (_receipt(generation=8), "ctp_md_stop_unconfirmed"),
    ],
)
def test_legacy_md_incomplete_or_wrong_generation_receipt_is_not_replayed(
    receipt, message
):
    client = _SyntheticMdClient(receipt=receipt)
    stream, _rows = _stream(client)

    with pytest.raises(RuntimeError, match=message):
        stream.disconnect()

    assert stream._md_client is client
    assert stream._legacy_md_stop_owner is client
    with pytest.raises(RuntimeError, match="ctp_md_stop_in_progress_or_uncertain"):
        stream.disconnect()
    assert client.stop_calls == [2.0]
    assert client.legacy_stop_calls == []


def test_legacy_md_without_receipt_api_fails_closed_without_stop_fallback():
    class Client:
        connection_generation = 7

        def __init__(self):
            self.stop_calls = []

        def stop(self):
            self.stop_calls.append(True)

    client = Client()
    stream, _rows = _stream(client)

    with pytest.raises(RuntimeError, match="ctp_md_stop_receipt_unavailable"):
        stream.disconnect()

    assert stream._md_client is client
    assert stream._legacy_md_stop_owner is client
    assert client.stop_calls == []
    with pytest.raises(RuntimeError, match="ctp_md_stop_in_progress_or_uncertain"):
        stream.disconnect()


@pytest.mark.parametrize("barrier", ["subscribe", "start"])
def test_disconnect_during_legacy_start_fences_until_start_returns(monkeypatch, barrier):
    entered = threading.Event()
    release = threading.Event()
    start_calls = []
    connect_errors = []

    class StartingClient(_SyntheticMdClient):
        def __init__(self):
            super().__init__()
            self.connection_generation = 0

        def subscribe(self, _instruments):
            if barrier == "subscribe":
                entered.set()
                assert release.wait(3)

        def start(self, *, block, join_observer):
            assert block is False and join_observer is False
            start_calls.append(True)
            entered.set()
            if barrier == "start":
                assert release.wait(3)
            # Model MdClient's generation becoming available during start.
            self.connection_generation = 7

    client = StartingClient()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", lambda *_a, **_k: client)
    stream = CtpMarketStream(None, topics=[{"topic": "tick", "symbol": "IF2612"}])
    rows = []
    stream.push_data = rows.append

    def connect():
        try:
            stream.connect()
        except BaseException as exc:  # report control exceptions from the worker
            connect_errors.append(exc)

    worker = threading.Thread(target=connect)
    worker.start()
    assert entered.wait(2)
    assert stream._md_client is client
    assert stream._legacy_md_starting == (client, stream._md_client_token)

    with pytest.raises(RuntimeError, match="ctp_md_start_in_progress"):
        stream.disconnect()

    assert client.stop_calls == []
    assert stream._md_client is client
    assert stream._legacy_md_stop_owner is None
    assert stream.state is ConnectionState.ERROR
    release.set()
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert len(connect_errors) == 1
    assert str(connect_errors[0]) == "ctp_md_start_cancelled"
    assert stream._legacy_md_starting is None
    assert stream._md_client is client
    assert start_calls == ([] if barrier == "subscribe" else [True])

    # A post-start close can now make the first stop attempt on this exact
    # owner; the earlier start-in-progress refusal did not invoke stop.
    stream.disconnect()
    assert client.stop_calls == [2.0]
    assert stream._md_client is None
    assert stream._legacy_md_stop_owner is None
    assert stream.state is ConnectionState.DISCONNECTED


def test_legacy_partial_start_failure_retains_client_for_one_stop_attempt(monkeypatch):
    class PartialStartClient(_SyntheticMdClient):
        def subscribe(self, _instruments):
            pass

        def start(self, *, block, join_observer):
            assert block is False and join_observer is False
            self.connection_generation = 7
            raise RuntimeError("synthetic partial start")

    client = PartialStartClient()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", lambda *_a, **_k: client)
    stream = CtpMarketStream(None, topics=[{"topic": "tick", "symbol": "IF2612"}])

    with pytest.raises(RuntimeError, match="synthetic partial start"):
        stream.connect()

    assert stream._md_client is client
    assert stream._legacy_md_starting is None
    assert stream._legacy_md_stop_owner is None
    assert client.stop_calls == []
    assert stream.state is ConnectionState.ERROR

    stream.disconnect()
    assert client.stop_calls == [2.0]
    assert stream._md_client is None
    assert stream._legacy_md_stop_owner is None
    assert stream.state is ConnectionState.DISCONNECTED


def test_native_callback_reentrant_close_defers_the_first_stop_attempt():
    client = _SyntheticMdClient()
    client._native_callback_thread_state = threading.local()
    client._native_callback_thread_state.depth = 1
    stream, _rows = _stream(client)

    with pytest.raises(RuntimeError, match="ctp_md_stop_from_native_callback"):
        stream.disconnect()

    assert stream._md_client is client
    assert stream._legacy_md_stop_owner is client
    assert stream._legacy_md_stop_attempted is False
    assert client.stop_calls == []

    client._native_callback_thread_state.depth = 0
    stream.disconnect()
    assert client.stop_calls == [2.0]
    assert stream._md_client is None


def test_connecting_waker_reentrant_disconnect_cancels_before_client_creation(monkeypatch):
    stream_ref = []
    waker_errors = []
    client_factory_calls = []

    def event_waker():
        stream = stream_ref[0]
        if stream.state is ConnectionState.CONNECTING and not waker_errors:
            try:
                stream.disconnect()
            except RuntimeError as exc:
                waker_errors.append(str(exc))

    monkeypatch.setattr(
        live_ctp_feed.ctp_client,
        "MdClient",
        lambda *_args, **_kwargs: client_factory_calls.append(True),
    )
    stream = CtpMarketStream(None, _event_waker=event_waker, topics=[])
    stream_ref.append(stream)

    with pytest.raises(RuntimeError, match="ctp_md_start_cancelled"):
        stream.connect()

    assert waker_errors == ["ctp_md_start_in_progress"]
    assert client_factory_calls == []
    assert stream._md_client is None
    assert stream._legacy_md_starting is None
    assert stream.state is ConnectionState.ERROR


def test_connecting_state_notification_exception_releases_empty_reservation():
    stream, _rows = _stream()

    def fail_on_connecting(old_state, new_state):
        if new_state is ConnectionState.CONNECTING:
            raise KeyboardInterrupt("state notification interrupted")

    stream.on_state_change = fail_on_connecting

    with pytest.raises(KeyboardInterrupt, match="state notification interrupted"):
        stream.connect()

    assert stream._md_client is None
    assert stream._legacy_md_starting is None
    assert stream.state is ConnectionState.ERROR


def test_incomplete_legacy_stop_is_sticky_and_closes_visible_callback_path(monkeypatch):
    client = _SyntheticMdClient(receipt=_receipt(released=False))
    stream, rows = _stream(client)
    stream._quote_v2_service_readiness_enabled = True
    stream._quote_v2_service_recovery_required = True
    old_token = stream._md_client_token
    monkeypatch.setattr(
        live_ctp_feed.ctp_client,
        "MdClient",
        lambda *_args, **_kwargs: pytest.fail("uncertain owner must not be replaced"),
    )

    with pytest.raises(RuntimeError, match="ctp_md_stop_unconfirmed"):
        stream.disconnect()

    assert stream._md_client is client
    assert stream._legacy_md_stop_owner is client
    assert stream._md_client_token == old_token + 1
    assert stream._managed_quote_v2_callback_capability is None
    assert stream.state is ConnectionState.ERROR

    with pytest.raises(RuntimeError, match="ctp_md_stop_in_progress_or_uncertain"):
        stream.disconnect()
    with pytest.raises(RuntimeError, match="ctp_md_stop_in_progress_or_uncertain"):
        stream.connect()
    assert stream.detach_quote_v2_client_for_recovery(client) is False
    with pytest.raises(RuntimeError, match="ctp_md_stop_in_progress_or_uncertain"):
        stream.subscribe_topics([{"topic": "tick", "symbol": "IF2612"}])
    with pytest.raises(RuntimeError, match="ctp_md_stop_in_progress_or_uncertain"):
        stream.unsubscribe_topics([{"topic": "tick", "symbol": "IF2612"}])
    stream._on_tick(
        SimpleNamespace(InstrumentID="IF2612"),
        client=client,
        client_token=old_token,
    )

    assert client.stop_calls == [2.0]
    assert client.legacy_stop_calls == []
    assert rows == []


@pytest.mark.parametrize(
    ("exception_type", "message"),
    [(RuntimeError, "synthetic stop failure"), (KeyboardInterrupt, "synthetic interrupt")],
)
def test_legacy_md_stop_exception_preserves_owner_and_is_not_replayed(
    exception_type, message
):
    client = _SyntheticMdClient(error=exception_type(message))
    stream, _rows = _stream(client)

    with pytest.raises(exception_type, match=message):
        stream.disconnect()

    assert stream._md_client is client
    assert stream._legacy_md_stop_owner is client
    assert stream.state is ConnectionState.ERROR
    with pytest.raises(RuntimeError, match="ctp_md_stop_in_progress_or_uncertain"):
        stream.disconnect()
    assert client.stop_calls == [2.0]
    assert client.legacy_stop_calls == []


def test_stop_waits_for_stream_callback_lock_before_native_stop(monkeypatch):
    callback_entered = threading.Event()
    release_callback = threading.Event()
    published = threading.Event()
    disconnect_started = threading.Event()
    disconnect_errors = []
    original_convert = live_ctp_feed._ctp_field_to_dict

    def pause_conversion(value):
        assert stream._md_callback_lock._is_owned()
        callback_entered.set()
        assert release_callback.wait(3)
        return original_convert(value)

    class Client(_SyntheticMdClient):
        def stop_and_wait(self, *, timeout):
            assert not stream._md_callback_lock._is_owned()
            assert published.is_set()
            return super().stop_and_wait(timeout=timeout)

    client = Client()
    stream, rows = _stream(client)
    stream.push_data = lambda row: (rows.append(row), published.set())
    token = stream._md_client_token
    monkeypatch.setattr(live_ctp_feed, "_ctp_field_to_dict", pause_conversion)

    fields = SimpleNamespace(
        InstrumentID="IF2612",
        ExchangeID="CFFEX",
        LastPrice=4000.0,
        BidPrice1=3999.0,
        AskPrice1=4001.0,
        BidVolume1=2,
        AskVolume1=3,
        OpenInterest=1000,
        UpperLimitPrice=4400.0,
        LowerLimitPrice=3600.0,
        Volume=100,
        TradingDay="20260909",
        ActionDay="20260909",
        UpdateTime="09:30:01",
        UpdateMillisec=0,
    )

    callback = threading.Thread(
        target=lambda: stream._on_tick(fields, client=client, client_token=token)
    )
    callback.start()
    assert callback_entered.wait(2)

    def disconnect():
        disconnect_started.set()
        try:
            stream.disconnect()
        except BaseException as exc:  # test thread reports rather than suppresses
            disconnect_errors.append(exc)

    stopper = threading.Thread(target=disconnect)
    stopper.start()
    assert disconnect_started.wait(2)
    assert client.stop_calls == []
    assert not published.is_set()

    release_callback.set()
    callback.join(timeout=3)
    stopper.join(timeout=3)
    assert not callback.is_alive() and not stopper.is_alive()
    assert disconnect_errors == []
    assert client.stop_calls == [2.0]
    assert len(rows) == 1

    # An old native callback cannot publish after the stream fence.
    stream._on_tick(fields, client=client, client_token=token)
    assert len(rows) == 1
    assert stream._md_client is None


def test_outer_md_callback_lease_drains_during_bounded_stop_receipt():
    finalizer_entered = threading.Event()
    release_finalizer = threading.Event()
    stop_entered = threading.Event()
    disconnect_errors = []
    callback_errors = []

    class FinalizerBarrierLock:
        """Pause the real callback fence immediately before lease release."""

        def __init__(self):
            self._lock = threading.RLock()
            self._entries = 0

        def __enter__(self):
            self._entries += 1
            if self._entries == 2:
                finalizer_entered.set()
                assert release_finalizer.wait(3)
            self._lock.acquire()
            return self

        def __exit__(self, *_exc_info):
            self._lock.release()

    class LeaseClient(_SyntheticMdClient):
        def __init__(self):
            super().__init__()
            self._state_lock = FinalizerBarrierLock()
            self._native_callback_thread_state = threading.local()
            self._callback_inflight_refs = 0
            self.callback_drained = threading.Event()

        def _is_current_locked(self):
            return True

        def _maybe_finish_deferred_native_release_locked(self):
            if self._callback_inflight_refs == 0:
                self.callback_drained.set()

        def stop_and_wait(self, *, timeout):
            self.stop_calls.append(timeout)
            stop_entered.set()
            released = self.callback_drained.wait(timeout)
            return _receipt(generation=self.connection_generation, released=released)

    client = LeaseClient()
    stream, rows = _stream(client)
    token = stream._md_client_token

    class SyntheticSpi:
        def __init__(self):
            self._c = client

        def _is_current_locked(self):
            return True

        @live_ctp_feed.ctp_client._fence_md_spi_callback
        def OnRtnDepthMarketData(self, tick):
            stream._on_tick(tick, client=client, client_token=token)

    fields = SimpleNamespace(
        InstrumentID="IF2612",
        ExchangeID="CFFEX",
        LastPrice=4000.0,
        BidPrice1=3999.0,
        AskPrice1=4001.0,
        BidVolume1=2,
        AskVolume1=3,
        OpenInterest=1000,
        UpperLimitPrice=4400.0,
        LowerLimitPrice=3600.0,
        Volume=100,
        TradingDay="20260909",
        ActionDay="20260909",
        UpdateTime="09:30:01",
        UpdateMillisec=0,
    )

    def invoke_callback():
        try:
            SyntheticSpi().OnRtnDepthMarketData(fields)
        except BaseException as exc:  # report worker failures to the test thread
            callback_errors.append(exc)

    callback = threading.Thread(target=invoke_callback)
    callback.start()
    assert finalizer_entered.wait(2)
    assert client._callback_inflight_refs == 1
    assert len(rows) == 1

    def disconnect():
        try:
            stream.disconnect()
        except BaseException as exc:  # report worker failures to the test thread
            disconnect_errors.append(exc)

    stopper = threading.Thread(target=disconnect)
    stopper.start()
    assert stop_entered.wait(2)
    assert client.stop_calls == [2.0]
    assert stream._md_client is client
    assert stream._legacy_md_stop_owner is client

    # The actual `_fence_md_spi_callback` wrapper now releases its outer lease;
    # stop_and_wait observes that drain and returns the exact complete receipt.
    release_finalizer.set()
    callback.join(timeout=3)
    stopper.join(timeout=3)
    assert not callback.is_alive() and not stopper.is_alive()
    assert callback_errors == []
    assert disconnect_errors == []
    assert client._callback_inflight_refs == 0
    assert stream._md_client is None
    assert stream._legacy_md_stop_owner is None
    assert stream.state is ConnectionState.DISCONNECTED


def test_real_callback_wrapper_reentry_defers_stop_until_external_close():
    client = _SyntheticMdClient()
    client._state_lock = threading.RLock()
    client._native_callback_thread_state = threading.local()
    client._callback_inflight_refs = 0
    client._maybe_finish_deferred_native_release_locked = lambda: None
    stream, _rows = _stream(client)
    callback_disconnect_errors = []
    token = stream._md_client_token

    class SyntheticSpi:
        def __init__(self):
            self._c = client

        def _is_current_locked(self):
            return True

        @live_ctp_feed.ctp_client._fence_md_spi_callback
        def OnRtnDepthMarketData(self, tick):
            stream._on_tick(tick, client=client, client_token=token)

    def reentrant_publish(_row):
        try:
            stream.disconnect()
        except RuntimeError as exc:
            callback_disconnect_errors.append(str(exc))

    stream.push_data = reentrant_publish
    fields = SimpleNamespace(
        InstrumentID="IF2612",
        ExchangeID="CFFEX",
        LastPrice=4000.0,
        BidPrice1=3999.0,
        AskPrice1=4001.0,
        BidVolume1=2,
        AskVolume1=3,
        OpenInterest=1000,
        UpperLimitPrice=4400.0,
        LowerLimitPrice=3600.0,
        Volume=100,
        TradingDay="20260909",
        ActionDay="20260909",
        UpdateTime="09:30:01",
        UpdateMillisec=0,
    )

    SyntheticSpi().OnRtnDepthMarketData(fields)

    assert callback_disconnect_errors == ["ctp_md_stop_from_native_callback"]
    assert client.stop_calls == []
    assert client._callback_inflight_refs == 0
    assert stream._md_client is client
    assert stream._legacy_md_stop_owner is client
    assert stream._legacy_md_stop_attempted is False

    stream.disconnect()
    assert client.stop_calls == [2.0]
    assert stream._md_client is None
    assert stream._legacy_md_stop_owner is None


def test_trade_stream_still_detaches_borrowed_trader_without_stopping_it():
    # Model the real borrow path: callbacks are installed through
    # ``_install_borrowed_trade_callbacks`` (which records the exact binding and
    # takes the feed -> trader lock order), so ``disconnect`` detaches exactly
    # what was installed instead of relying on hand-set attributes.
    stream = CtpTradeStream(None)
    stop_calls = []
    trader = SimpleNamespace(
        on_order=None,
        on_trade=None,
        on_login=None,
        on_error=None,
        _query_state_lock=threading.RLock(),
        stop=lambda: stop_calls.append(True),
    )
    feed = SimpleNamespace(_connect_lock=threading.RLock(), trader_client=trader)
    stream._request_feed = feed
    stream._trader = trader
    stream._owns_trader = False
    stream._install_borrowed_trade_callbacks(trader)
    # Bound methods compare equal (``==``) but are not the same object on each
    # attribute access; the install path records the exact callback objects.
    assert trader.on_order == stream._on_order
    assert trader.on_login == stream._on_login

    stream.disconnect()

    assert stream._trader is None
    assert stream._owns_trader is False
    assert trader.on_order is None
    assert trader.on_trade is None
    assert trader.on_login is None
    assert trader.on_error is None
    assert stop_calls == []
    assert stream.state is ConnectionState.DISCONNECTED
