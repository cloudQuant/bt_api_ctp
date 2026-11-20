"""Synthetic lifecycle tests for request-feed native stop custody."""

from __future__ import annotations

import queue
import threading

import pytest

from bt_api_base.exceptions import ExchangeConnectionAlias as BtConnectionError
from bt_api_ctp.ctp import client as ctp_client
from bt_api_ctp.feeds.live_ctp_feed import (
    CtpRequestDataFuture,
    _CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS,
)


def _install_synthetic_trader(monkeypatch, *, fail_start: bool = False):
    class SyntheticTrader:
        instances = []

        def __init__(self, *_args, **kwargs):
            self.trusted_flow_binding = None
            self.auto_settlement_confirm = kwargs["auto_settlement_confirm"]
            self._query_state_lock = threading.RLock()
            self._attempt_id = None
            self._attempt_phase = "preflight_no_owner"
            self._client_binding = object()
            self._connection_generation = 0
            self._starting_generation = None
            self._api = None
            self._native_stop_in_progress = False
            self.stop_action = None
            self.stop_calls = []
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
            return self.connection_generation > 0

        def start(self, **_kwargs):
            with self._query_state_lock:
                self._attempt_id = "a" * 32
                self._attempt_phase = "api_created"
                self._api = object()
            if fail_start:
                raise RuntimeError("synthetic partial start")
            with self._query_state_lock:
                self._connection_generation = 1

        def wait_ready(self, *, timeout):
            return True

        def disarm_execution_gate(self, *_args):
            return None

        def stop_startup_and_wait(self, *, timeout):
            self.stop_calls.append(timeout)
            if self.stop_action is not None:
                receipt = self.stop_action(self, timeout)
            elif self.connection_generation > 0:
                receipt = ctp_client.CtpNativeStopReceipt(
                    self.connection_generation,
                    False,
                    True,
                    True,
                    False,
                    False,
                )
            else:
                receipt = _complete_startup_receipt(self)
            if getattr(receipt, "complete", False) is True:
                with self._query_state_lock:
                    self._api = None
            return receipt

        def stop(self):
            pytest.fail("unverified stop() must not be used as a receipt")

    monkeypatch.setattr(ctp_client, "TraderClient", SyntheticTrader)
    return SyntheticTrader


def _feed(monkeypatch) -> CtpRequestDataFuture:
    feed = CtpRequestDataFuture(
        queue.Queue(),
        broker_id="9999",
        user_id="synthetic-account",
        td_front="tcp://synthetic-td",
    )
    monkeypatch.setattr(feed, "_ensure_read_only_connection_safe", lambda: None)
    return feed


def _complete_startup_receipt(trader):
    return ctp_client.CtpNativeStartupStopReceipt(
        trader._attempt_id,
        "api_created_released",
        0,
        True,
        False,
        True,
        False,
        False,
        trader._client_binding,
    )


def _complete_active_receipt(trader):
    return ctp_client.CtpNativeStopReceipt(
        trader.connection_generation,
        False,
        True,
        True,
        False,
        False,
    )


class _PauseAfterDisconnectUnlock:
    """Pause one disconnect after its state decision leaves the feed lock."""

    def __init__(self):
        self._lock = threading.Lock()
        self.released = threading.Event()
        self.resume = threading.Event()
        self._paused = False

    def __enter__(self):
        self._lock.acquire()
        return self

    def __exit__(self, _exc_type, _exc, _traceback):
        self._lock.release()
        if threading.current_thread().name == "feed-disconnect" and not self._paused:
            self._paused = True
            self.released.set()
            if not self.resume.wait(timeout=2.0):
                raise AssertionError("disconnect barrier was not released")


def test_stop_exception_retains_exact_owner_blocks_reconnect_and_retries(monkeypatch):
    trader_type = _install_synthetic_trader(monkeypatch)
    feed = _feed(monkeypatch)
    feed.connect()
    trader = feed.trader_client

    def fail_stop(_trader, _timeout):
        raise RuntimeError("synthetic stop failure")

    trader.stop_action = fail_stop
    with pytest.raises(BtConnectionError):
        feed.disconnect()

    assert feed.trader_client is trader
    assert feed._native_stop_pending is True
    assert feed._connected is False
    assert trader.stop_calls == [_CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS]
    with pytest.raises(BtConnectionError):
        feed.connect()
    assert len(trader_type.instances) == 1

    trader.stop_action = lambda current, _timeout: _complete_active_receipt(current)
    feed.disconnect()
    assert feed.trader_client is None
    assert feed._native_stop_pending is False
    assert trader.stop_calls == [
        _CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS,
        _CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS,
    ]


def test_incomplete_active_receipt_keeps_owner_until_complete_retry(monkeypatch):
    _install_synthetic_trader(monkeypatch)
    feed = _feed(monkeypatch)
    feed.connect()
    trader = feed.trader_client
    incomplete = ctp_client.CtpNativeStopReceipt(
        trader.connection_generation,
        False,
        True,
        False,
        True,
        True,
    )
    trader.stop_action = lambda _current, _timeout: incomplete

    with pytest.raises(BtConnectionError):
        feed.disconnect()
    assert feed.trader_client is trader
    assert feed._native_stop_pending is True

    trader.stop_action = lambda current, _timeout: _complete_active_receipt(current)
    feed.disconnect()
    assert feed.trader_client is None
    assert feed._native_stop_pending is False


def test_partial_start_keeps_client_and_requires_matching_startup_receipt(monkeypatch):
    _install_synthetic_trader(monkeypatch, fail_start=True)
    feed = _feed(monkeypatch)

    with pytest.raises(RuntimeError, match="synthetic partial start"):
        feed.connect()
    trader = feed.trader_client
    assert trader is not None
    assert feed._native_stop_pending is True

    unconfirmed = ctp_client.CtpNativeStartupStopReceipt(
        trader._attempt_id,
        "api_created_unconfirmed",
        0,
        False,
        False,
        False,
        None,
        False,
        trader._client_binding,
    )
    results = iter((unconfirmed, _complete_startup_receipt(trader)))
    trader.stop_action = lambda _current, _timeout: next(results)

    with pytest.raises(BtConnectionError):
        feed.disconnect()
    assert feed.trader_client is trader
    assert feed._native_stop_pending is True

    feed.disconnect()
    assert feed.trader_client is None
    assert feed._native_stop_pending is False
    assert trader.stop_calls == [
        _CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS,
        _CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS,
    ]


def test_partial_start_control_exception_retains_owner_and_propagates(monkeypatch):
    trader_type = _install_synthetic_trader(monkeypatch)
    feed = _feed(monkeypatch)

    def interrupt_start(self, **_kwargs):
        self._attempt_id = "b" * 32
        self._attempt_phase = "api_created"
        raise KeyboardInterrupt

    monkeypatch.setattr(trader_type, "start", interrupt_start)
    with pytest.raises(KeyboardInterrupt):
        feed.connect()

    trader = feed.trader_client
    assert trader is not None
    assert feed._native_stop_pending is True
    with pytest.raises(BtConnectionError):
        feed.connect()

    feed.disconnect()
    assert feed.trader_client is None
    assert feed._native_stop_pending is False


def test_startup_receipt_with_wrong_client_binding_does_not_release_owner(monkeypatch):
    _install_synthetic_trader(monkeypatch, fail_start=True)
    feed = _feed(monkeypatch)
    with pytest.raises(RuntimeError):
        feed.connect()
    trader = feed.trader_client
    assert trader is not None

    wrong_binding_receipt = ctp_client.CtpNativeStartupStopReceipt(
        trader._attempt_id,
        "api_created_released",
        0,
        True,
        False,
        True,
        False,
        False,
        object(),
    )
    trader.stop_action = lambda _current, _timeout: wrong_binding_receipt
    with pytest.raises(BtConnectionError):
        feed.disconnect()

    assert feed.trader_client is trader
    assert feed._native_stop_pending is True


def test_control_exception_propagates_while_owner_remains_retained(monkeypatch):
    _install_synthetic_trader(monkeypatch)
    feed = _feed(monkeypatch)
    feed.connect()
    trader = feed.trader_client

    def interrupt(_trader, _timeout):
        raise KeyboardInterrupt

    trader.stop_action = interrupt
    with pytest.raises(KeyboardInterrupt):
        feed.disconnect()

    assert feed.trader_client is trader
    assert feed._native_stop_pending is True


def test_concurrent_disconnect_and_reconnect_fail_closed_during_stop(monkeypatch):
    _install_synthetic_trader(monkeypatch)
    feed = _feed(monkeypatch)
    feed.connect()
    trader = feed.trader_client
    entered = threading.Event()
    release = threading.Event()
    errors = []
    feed._connect_lock = _PauseAfterDisconnectUnlock()

    def blocked_stop(current, _timeout):
        entered.set()
        assert release.wait(timeout=2.0)
        return _complete_active_receipt(current)

    trader.stop_action = blocked_stop

    def disconnect_in_thread():
        try:
            feed.disconnect()
        except BaseException as exc:  # asserted below; keep thread errors visible
            errors.append(exc)

    thread = threading.Thread(target=disconnect_in_thread)
    thread.name = "feed-disconnect"
    thread.start()
    assert feed._connect_lock.released.wait(timeout=2.0)

    with pytest.raises(BtConnectionError):
        feed.connect()
    with pytest.raises(BtConnectionError):
        feed.disconnect()
    assert feed.trader_client is trader

    feed._connect_lock.resume.set()
    assert entered.wait(timeout=2.0)
    release.set()
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert errors == []
    assert feed.trader_client is None
    assert feed._native_stop_pending is False
    assert trader.stop_calls == [_CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS]


def test_no_owner_disconnect_decision_precedes_a_later_connect(monkeypatch):
    trader_type = _install_synthetic_trader(monkeypatch)
    feed = _feed(monkeypatch)
    feed._connect_lock = _PauseAfterDisconnectUnlock()
    errors = []

    def disconnect_in_thread():
        try:
            feed.disconnect()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=disconnect_in_thread, name="feed-disconnect")
    thread.start()
    assert feed._connect_lock.released.wait(timeout=2.0)

    # The disconnect has atomically observed no owner and returned its state
    # decision. A subsequent connect therefore starts a new generation which
    # the completed no-op disconnect must not erase.
    feed.connect()
    trader = feed.trader_client
    assert trader is not None and len(trader_type.instances) == 1
    feed._connect_lock.resume.set()
    thread.join(timeout=2.0)

    assert not thread.is_alive()
    assert errors == []
    assert feed.trader_client is trader
    assert feed._connected is True
    assert trader.stop_calls == []


def test_borrowed_detach_decision_precedes_later_attach(monkeypatch):
    trader_type = _install_synthetic_trader(monkeypatch)
    feed = _feed(monkeypatch)
    trader = trader_type(
        "tcp://synthetic-td",
        "9999",
        "synthetic-account",
        "",
        auto_settlement_confirm=False,
    )

    class Binding:
        def resolve_trader(self, _feed):
            return trader

    feed._trader = trader
    feed._managed_runtime_binding = Binding()
    feed._connected = True
    feed._connect_lock = _PauseAfterDisconnectUnlock()
    errors = []

    def disconnect_in_thread():
        try:
            feed.disconnect()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=disconnect_in_thread, name="feed-disconnect")
    thread.start()
    assert feed._connect_lock.released.wait(timeout=2.0)

    feed.connect()
    assert feed.trader_client is trader
    assert feed._connected is True
    feed._connect_lock.resume.set()
    thread.join(timeout=2.0)

    assert not thread.is_alive()
    assert errors == []
    assert feed.trader_client is trader
    assert feed._connected is True
    assert feed._native_stop_pending is False
    assert trader.stop_calls == []


def test_borrowed_disconnect_detaches_without_stopping_shared_client(monkeypatch):
    _install_synthetic_trader(monkeypatch)
    feed = _feed(monkeypatch)
    trader = ctp_client.TraderClient(
        "tcp://synthetic-td",
        "9999",
        "synthetic-account",
        "",
        auto_settlement_confirm=False,
    )
    feed._trader = trader
    feed._managed_runtime_binding = object()
    feed._connected = True

    feed.disconnect()

    assert feed.trader_client is None
    assert feed._connected is False
    assert feed._native_stop_pending is False
    assert trader.stop_calls == []
