"""Synthetic start/stop custody tests for CTP trade streams.

These tests replace the native client before a stream is connected. They do
not load a vendor API, contact a CTP front, or use an account.
"""

from __future__ import annotations

import queue
import threading
from types import SimpleNamespace

import pytest

from bt_api_ctp.ctp import client as ctp_client
from bt_api_ctp.feeds.base_stream import ConnectionState
from bt_api_ctp.feeds.live_ctp_feed import CtpTradeStream


def _install_fake_trader(monkeypatch, *, start_action=None, stop_action=None):
    real_trader = ctp_client.TraderClient

    class FakeTrader:
        instances = []
        _register_order_trade_capture = real_trader._register_order_trade_capture
        _enable_order_trade_spi_admission = real_trader._enable_order_trade_spi_admission
        _order_trade_capture_status = real_trader._order_trade_capture_status
        _seal_order_trade_capture = real_trader._seal_order_trade_capture
        _register_error_capture = real_trader._register_error_capture
        _error_capture_status = real_trader._error_capture_status
        _seal_error_capture = real_trader._seal_error_capture
        _register_direct_login_capture = real_trader._register_direct_login_capture
        _direct_login_capture_status = real_trader._direct_login_capture_status
        _seal_direct_login_capture = real_trader._seal_direct_login_capture

        def __init__(self, *_args, **kwargs):
            self.trusted_flow_binding = "trade-stream-test-binding"
            self.auto_settlement_confirm = kwargs["auto_settlement_confirm"]
            self._query_state_lock = threading.RLock()
            self._attempt_id = None
            self._attempt_phase = "preflight_no_owner"
            self._client_binding = object()
            self._connection_generation = 0
            self._starting_generation = None
            self._api = None
            self._native_stop_in_progress = False
            self._native_callback_thread_state = threading.local()
            self._order_trade_capture_registration = None
            self._error_capture_registration = None
            self._direct_login_capture_registration = None
            self._callback_ingress = None
            self._callback_inflight_refs = 0
            self._legacy_order_callback_inflight = 0
            self._legacy_error_callback_inflight = 0
            self._native_api_generation = 0
            self._native_init_started = False
            self.on_order = None
            self.on_trade = None
            self.on_login = None
            self.on_error = None
            self.start_calls = 0
            self.stop_calls = 0
            self.start_action = start_action
            self.stop_action = stop_action
            type(self).instances.append(self)

        @property
        def native_startup_attempt(self):
            with self._query_state_lock:
                return ctp_client.CtpNativeStartupAttempt(
                    self._attempt_id, self._attempt_phase, self._client_binding
                )

        @property
        def connection_generation(self):
            with self._query_state_lock:
                return self._connection_generation

        @property
        def is_read_only_ready(self):
            return False

        def get_session_state(self):
            return {}

        def start(self, **_kwargs):
            self.start_calls += 1
            if self.start_action is not None:
                return self.start_action(self)
            with self._query_state_lock:
                self._attempt_id = "a" * 32
                self._attempt_phase = "api_created"
                self._api = object()
                self._connection_generation = 1

        def stop_startup_and_wait(self, *, timeout):
            self.stop_calls += 1
            if self.stop_action is not None:
                return self.stop_action(self, timeout)
            with self._query_state_lock:
                if self._connection_generation > 0:
                    self._api = None
                    return ctp_client.CtpNativeStopReceipt(
                        self._connection_generation,
                        False,
                        True,
                        True,
                        False,
                        False,
                    )
                self._api = None
                return ctp_client.CtpNativeStartupStopReceipt(
                    self._attempt_id,
                    "api_created_released",
                    0,
                    True,
                    False,
                    True,
                    False,
                    False,
                    self._client_binding,
                )

        def stop(self):
            pytest.fail("trade stream must use typed stop receipts, never stop()")

    monkeypatch.setattr(ctp_client, "TraderClient", FakeTrader)
    monkeypatch.setattr(
        "bt_api_ctp.feeds.live_ctp_feed.flow_binding",
        lambda _flow: "trade-stream-test-binding",
    )
    return FakeTrader


def _stream(**kwargs):
    return CtpTradeStream(queue.Queue(), td_front="tcp://synthetic-td", **kwargs)


def test_connect_reserves_start_before_connecting_waker_can_reenter(monkeypatch):
    trader_type = _install_fake_trader(monkeypatch)
    stream = None
    reentered = []

    def waker():
        if stream.state is ConnectionState.CONNECTING and not reentered:
            reentered.append(True)
            stream.disconnect()

    stream = _stream(_event_waker=waker)

    with pytest.raises(RuntimeError, match="ctp_trade_start_cancelled"):
        stream.connect()

    assert reentered == [True]
    assert trader_type.instances == []
    assert stream.trader_client is None
    assert stream.state is ConnectionState.ERROR


def test_disconnect_during_native_start_cancels_attach_but_retains_owner(monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def blocked_start(trader):
        with trader._query_state_lock:
            trader._attempt_id = "b" * 32
            trader._attempt_phase = "api_created"
            trader._api = object()
        entered.set()
        assert release.wait(timeout=2.0)
        with trader._query_state_lock:
            trader._connection_generation = 1

    trader_type = _install_fake_trader(monkeypatch, start_action=blocked_start)
    state_wakes = []
    stream = None

    def waker():
        state_wakes.append(stream.state)

    stream = _stream(_event_waker=waker)
    errors = []

    def connect():
        try:
            stream.connect()
        except BaseException as exc:  # surfaced and asserted below
            errors.append(exc)

    thread = threading.Thread(target=connect, name="trade-stream-connect")
    thread.start()
    assert entered.wait(timeout=2.0)
    trader = trader_type.instances[0]

    with pytest.raises(RuntimeError, match="ctp_trade_start_in_progress"):
        stream.disconnect()

    assert stream.trader_client is trader
    assert trader.stop_calls == 0
    trader.on_login(None)
    trader.on_order(SimpleNamespace(InstrumentID="IF2612"))
    trader.on_trade(SimpleNamespace(InstrumentID="IF2612"))
    assert stream.state is ConnectionState.ERROR
    assert ConnectionState.AUTHENTICATED not in state_wakes
    assert stream.data_queue.qsize() == 2
    release.set()
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], RuntimeError)
    assert str(errors[0]) == "ctp_trade_start_cancelled"
    assert stream.trader_client is trader
    trader.on_login(None)
    assert stream.state is ConnectionState.ERROR
    assert ConnectionState.AUTHENTICATED not in state_wakes

    stream.disconnect()
    assert trader.stop_calls == 1
    assert stream.trader_client is None
    assert stream.state is ConnectionState.DISCONNECTED


def test_partial_start_exception_retains_owner_and_requires_typed_receipt(monkeypatch):
    def partial_start(trader):
        with trader._query_state_lock:
            trader._attempt_id = "c" * 32
            trader._attempt_phase = "api_created"
            trader._api = object()
        raise RuntimeError("synthetic partial native start")

    trader_type = _install_fake_trader(monkeypatch, start_action=partial_start)
    stream = _stream()

    with pytest.raises(RuntimeError, match="synthetic partial native start"):
        stream.connect()

    trader = trader_type.instances[0]
    assert stream.trader_client is trader
    assert stream._owns_trader is True
    trader.on_login(None)
    assert stream.state is ConnectionState.ERROR
    stream.disconnect()
    assert trader.stop_calls == 1
    assert stream.trader_client is None


def test_partial_start_error_wakes_consumer_before_releasing_reservation(monkeypatch):
    def partial_start(trader):
        with trader._query_state_lock:
            trader._attempt_id = "e" * 32
            trader._attempt_phase = "api_created"
            trader._api = object()
        raise RuntimeError("synthetic partial start with waker")

    trader_type = _install_fake_trader(monkeypatch, start_action=partial_start)
    observed = []
    reentry_errors = []
    stream = None

    def waker():
        if stream.state is ConnectionState.ERROR:
            observed.append(stream.state)
            try:
                stream.disconnect()
            except RuntimeError as exc:
                reentry_errors.append(str(exc))

    stream = _stream(_event_waker=waker)

    with pytest.raises(RuntimeError, match="synthetic partial start with waker"):
        stream.connect()

    trader = trader_type.instances[0]
    assert observed == [ConnectionState.ERROR]
    assert reentry_errors == ["ctp_trade_start_in_progress"]
    assert stream._trade_starting is None
    assert stream.trader_client is trader
    assert trader.stop_calls == 0
    stream.disconnect()
    assert trader.stop_calls == 1


def test_start_control_exception_survives_control_exception_from_waker(monkeypatch):
    def interrupted_start(trader):
        with trader._query_state_lock:
            trader._attempt_id = "f" * 32
            trader._attempt_phase = "api_created"
            trader._api = object()
        raise KeyboardInterrupt("original start interruption")

    trader_type = _install_fake_trader(monkeypatch, start_action=interrupted_start)
    stream = None

    def waker():
        if stream.state is ConnectionState.ERROR:
            raise KeyboardInterrupt("secondary waker interruption")

    stream = _stream(_event_waker=waker)

    with pytest.raises(KeyboardInterrupt, match="original start interruption"):
        stream.connect()

    trader = trader_type.instances[0]
    assert stream._trade_starting is None
    assert stream.trader_client is trader
    assert trader.stop_calls == 0
    stream.disconnect()
    assert trader.stop_calls == 1


def test_incomplete_stop_is_not_replayed_by_later_disconnect(monkeypatch):
    incomplete = ctp_client.CtpNativeStopReceipt(1, False, False, False, True, True)

    def incomplete_stop(trader, _timeout):
        return incomplete

    trader_type = _install_fake_trader(monkeypatch, stop_action=incomplete_stop)
    stream = _stream()
    stream.connect()
    trader = trader_type.instances[0]

    with pytest.raises(RuntimeError, match="ctp_trade_stop_unconfirmed"):
        stream.disconnect()
    assert stream.trader_client is trader
    assert trader.stop_calls == 1

    with pytest.raises(RuntimeError, match="ctp_trade_stop_in_progress_or_uncertain"):
        stream.disconnect()
    assert stream.trader_client is trader
    assert trader.stop_calls == 1


def test_native_callback_reentry_does_not_consume_stop_attempt(monkeypatch):
    trader_type = _install_fake_trader(monkeypatch)
    stream = _stream()
    stream.connect()
    trader = trader_type.instances[0]
    trader._native_callback_thread_state.depth = 1

    with pytest.raises(RuntimeError, match="ctp_trade_stop_from_native_callback"):
        stream.disconnect()

    assert trader.stop_calls == 0
    assert stream._trade_stop_attempted is False
    assert stream.trader_client is trader

    trader._native_callback_thread_state.depth = 0
    stream.disconnect()
    assert trader.stop_calls == 1


def test_control_exception_retains_owner_and_prevents_stop_replay(monkeypatch):
    def interrupt_stop(trader, _timeout):
        assert trader.stop_calls == 1
        raise KeyboardInterrupt

    trader_type = _install_fake_trader(monkeypatch, stop_action=interrupt_stop)
    stream = _stream()
    stream.connect()
    trader = trader_type.instances[0]

    with pytest.raises(KeyboardInterrupt):
        stream.disconnect()

    assert stream.trader_client is trader
    assert trader.stop_calls == 1
    with pytest.raises(RuntimeError, match="ctp_trade_stop_in_progress_or_uncertain"):
        stream.disconnect()
    assert trader.stop_calls == 1


def test_successful_stop_then_repeated_disconnect_stops_once(monkeypatch):
    trader_type = _install_fake_trader(monkeypatch)
    stream = _stream()
    stream.connect()
    trader = trader_type.instances[0]

    stream.stop()
    stream.disconnect()

    assert trader.stop_calls == 1
    assert stream.trader_client is None
    assert stream.state is ConnectionState.DISCONNECTED


def test_borrowed_disconnect_only_detaches_callbacks(monkeypatch):
    _install_fake_trader(monkeypatch)
    stream = _stream()
    trader = type("BorrowedTrader", (), {})()
    stop_calls = []
    trader.on_order = stream._on_order
    trader.on_trade = stream._on_trade
    trader.on_login = stream._on_login
    trader.on_error = stream._on_error
    trader._query_state_lock = threading.RLock()
    trader.stop = lambda: stop_calls.append(True)
    stream._trader = trader
    stream._owns_trader = False
    callbacks = tuple(
        (name, getattr(trader, name)) for name in ("on_order", "on_trade", "on_login", "on_error")
    )
    stream._trade_borrowed_binding = {
        "trader": trader,
        "callbacks": callbacks,
        "installed": list(callbacks),
    }
    captured_order_callback = trader.on_order

    stream.disconnect()

    assert stream.trader_client is None
    assert stream._owns_trader is False
    assert trader.on_order is None
    assert trader.on_trade is None
    assert trader.on_login is None
    assert trader.on_error is None
    assert stop_calls == []

    # Trader may already have captured a callback before these attributes are
    # detached. Preserve the original callback path; do not add a wrapper that
    # silently drops this event or imply that disconnect drained it.
    captured_order_callback(type("OrderField", (), {"InstrumentID": "IF2612"})())
    assert stream.data_queue.qsize() == 1


def test_cancelled_borrowed_start_detaches_exact_local_binding(monkeypatch):
    _install_fake_trader(monkeypatch)
    trader = SimpleNamespace(
        trusted_flow_binding="trade-stream-test-binding",
        auto_settlement_confirm=False,
        is_read_only_ready=True,
        on_order=None,
        on_trade=None,
        on_login=None,
        on_error=None,
        _query_state_lock=threading.RLock(),
        stop_calls=0,
        stop=lambda self=None: setattr(trader, "stop_calls", trader.stop_calls + 1),
    )
    request_feed = SimpleNamespace(
        _trusted_flow=object(),
        _execution_bound_profile="",
        _connect_lock=threading.Lock(),
        trader_client=trader,
        connect=lambda: None,
    )
    reentry_errors = []
    stream = None

    def waker():
        if stream.state is ConnectionState.AUTHENTICATED:
            try:
                stream.disconnect()
            except RuntimeError as exc:
                reentry_errors.append(str(exc))

    stream = _stream(request_feed=request_feed, _event_waker=waker)

    with pytest.raises(RuntimeError, match="ctp_trade_start_cancelled"):
        stream.connect()

    assert reentry_errors == ["ctp_trade_start_in_progress"]
    assert stream.trader_client is None
    assert stream._owns_trader is False
    assert trader.on_order is None
    assert trader.on_trade is None
    assert trader.on_login is None
    assert trader.on_error is None
    assert trader.stop_calls == 0


def test_state_waker_can_wait_for_other_thread_disconnect_without_lifecycle_deadlock(
    monkeypatch,
):
    trader_type = _install_fake_trader(monkeypatch)
    authenticated_waker_entered = threading.Event()
    disconnect_done = threading.Event()
    login_started = threading.Event()
    state_changes = []
    stream = None

    def on_state_change(old_state, new_state):
        state_changes.append((old_state, new_state))

    def waker():
        if login_started.is_set() and not authenticated_waker_entered.is_set():
            authenticated_waker_entered.set()
            assert disconnect_done.wait(timeout=2.0)

    stream = _stream(_event_waker=waker)
    stream.on_state_change = on_state_change
    stream.connect()
    trader = trader_type.instances[0]
    errors = []

    def trigger_login():
        try:
            login_started.set()
            trader.on_login(None)
        except BaseException as exc:
            errors.append(exc)

    def disconnect_from_other_thread():
        assert authenticated_waker_entered.wait(timeout=2.0)
        try:
            stream.disconnect()
        except BaseException as exc:
            errors.append(exc)
        finally:
            disconnect_done.set()

    login_thread = threading.Thread(target=trigger_login, name="trade-stream-login")
    disconnect_thread = threading.Thread(
        target=disconnect_from_other_thread, name="trade-stream-disconnect"
    )
    login_thread.start()
    disconnect_thread.start()
    login_thread.join(timeout=3.0)
    disconnect_thread.join(timeout=3.0)

    assert not login_thread.is_alive()
    assert not disconnect_thread.is_alive()
    assert errors == []
    assert state_changes == [
        (ConnectionState.DISCONNECTED, ConnectionState.CONNECTING),
        (ConnectionState.CONNECTING, ConnectionState.AUTHENTICATED),
        (ConnectionState.AUTHENTICATED, ConnectionState.ERROR),
        (ConnectionState.ERROR, ConnectionState.DISCONNECTED),
    ]
    assert trader.stop_calls == 1
    assert stream.trader_client is None
    assert stream.state is ConnectionState.DISCONNECTED


@pytest.mark.parametrize("failure_site", ["on_state_change", "waker"])
def test_state_notification_base_exception_drains_concurrent_transition_and_recovers(
    monkeypatch, failure_site
):
    _install_fake_trader(monkeypatch)
    callback_entered = threading.Event()
    queued_transition_done = threading.Event()
    waker_failure_raised = threading.Event()
    callback_seen = []
    worker_errors = []
    stream = _stream()
    raised = KeyboardInterrupt(f"{failure_site} notification interruption")

    def transition_during_callback():
        try:
            assert callback_entered.wait(timeout=2.0)
            assert stream._set_trade_state(ConnectionState.DISCONNECTED)
        except BaseException as exc:
            worker_errors.append(exc)
        finally:
            queued_transition_done.set()

    worker = threading.Thread(
        target=transition_during_callback, name="trade-stream-state-transition"
    )

    def on_state_change(old_state, new_state):
        callback_seen.append((old_state, new_state))
        if new_state is ConnectionState.ERROR:
            callback_entered.set()
            assert queued_transition_done.wait(timeout=2.0)
            if failure_site == "on_state_change":
                raise raised

    def waker():
        if failure_site == "waker" and not waker_failure_raised.is_set():
            waker_failure_raised.set()
            assert queued_transition_done.wait(timeout=2.0)
            raise raised

    stream.on_state_change = on_state_change
    stream._event_waker = waker
    worker.start()
    with pytest.raises(KeyboardInterrupt) as caught:
        stream._set_trade_state(ConnectionState.ERROR)
    worker.join(timeout=2.0)

    assert not worker.is_alive()
    assert worker_errors == []
    assert caught.value is raised
    assert callback_seen == [
        (ConnectionState.DISCONNECTED, ConnectionState.ERROR),
        (ConnectionState.ERROR, ConnectionState.DISCONNECTED),
    ]
    assert not stream._trade_state_notification_draining
    assert list(stream._trade_state_notifications) == []

    # A later transition starts a fresh drain after the first BaseException.
    stream._event_waker = None
    assert stream._set_trade_state(ConnectionState.CONNECTING)
    assert callback_seen[-1] == (
        ConnectionState.DISCONNECTED,
        ConnectionState.CONNECTING,
    )
    assert not stream._trade_state_notification_draining
    assert list(stream._trade_state_notifications) == []
