"""Owned trade-stream capture integration, using real Trader and fake native leaves."""

import queue
import threading
from types import SimpleNamespace

import pytest

from bt_api_ctp.ctp import client as ctp_client
from bt_api_ctp.feeds.base_stream import ConnectionState
from bt_api_ctp.feeds.live_ctp_feed import CtpTradeStream


def _install_fake_lifecycle(monkeypatch):
    calls = {"start": 0, "stop": 0}
    monkeypatch.setattr(
        "bt_api_ctp.feeds.live_ctp_feed.flow_binding", lambda _value: "fixture-binding"
    )
    monkeypatch.setattr(
        ctp_client.TraderClient, "trusted_flow_binding", property(lambda _self: "fixture-binding")
    )

    def start(client, **_kwargs):
        calls["start"] += 1
        with client._query_state_lock:
            calls["before_start"] = (
                client._order_trade_capture_registration,
                client._error_capture_registration,
                client._direct_login_capture_registration,
            )
            client._startup_api_attempt_id = "a" * 32
            client._startup_api_phase = "api_created"
            client._api = object()
            client._connection_generation = 1

    def stop(client, *, timeout):
        calls["stop"] += 1
        with client._query_state_lock:
            client._api = None
            return ctp_client.CtpNativeStopReceipt(1, False, True, True, False, False)

    monkeypatch.setattr(ctp_client.TraderClient, "start", start)
    monkeypatch.setattr(ctp_client.TraderClient, "stop_startup_and_wait", stop)
    return calls


def _stream():
    return CtpTradeStream(queue.Queue(), td_front="tcp://synthetic-td")


def _held(stream, custody):
    return any(
        owner is stream and binding is stream._trade_capture_binding
        for owner, binding in custody.values()
    )


def test_owned_registers_exact_direct_callbacks_before_start_and_seals_on_stop(monkeypatch):
    calls = _install_fake_lifecycle(monkeypatch)
    stream = _stream()
    stream.connect()
    trader = stream._trader
    order_trade, error, login = calls["before_start"]
    assert (
        order_trade is trader._order_trade_capture_registration
        and order_trade.spi_admission_enabled
    )
    assert (
        error is trader._error_capture_registration
        and login is trader._direct_login_capture_registration
    )
    assert order_trade.order is trader.on_order and order_trade.trade is trader.on_trade
    assert error.callback is trader.on_error and login.callback is trader.on_login
    stream.disconnect()
    assert calls["stop"] == 1 and stream.state is ConnectionState.DISCONNECTED
    assert order_trade.sealed and error.sealed and login.sealed
    assert trader._order_trade_capture_status(order_trade.token).complete
    assert trader._error_capture_status(error.token).complete
    assert trader._direct_login_capture_status(login.token).complete


def test_partial_registration_failure_retains_owner_and_refuses_start(monkeypatch):
    calls = _install_fake_lifecycle(monkeypatch)

    def fail(_client, **_kwargs):
        raise RuntimeError("synthetic error registration failure")

    monkeypatch.setattr(ctp_client.TraderClient, "_register_error_capture", fail)
    stream = _stream()
    with pytest.raises(RuntimeError, match="synthetic error registration failure"):
        stream.connect()
    trader = stream._trader
    assert trader is not None and calls["start"] == 0
    assert trader._order_trade_capture_registration is not None
    assert not trader._order_trade_capture_registration.sealed
    assert stream.state is ConnectionState.ERROR


def test_pending_capture_preserves_owner_and_does_not_repeat_stop(monkeypatch):
    calls = _install_fake_lifecycle(monkeypatch)
    stream = _stream()
    stream.connect()
    trader = stream._trader
    field = SimpleNamespace(InstrumentID="synthetic", TradingDay="20260926")
    with trader._query_state_lock:
        callback, capture = trader._capture_order_trade_callback_locked("order", field)
    assert capture is not None
    with pytest.raises(RuntimeError, match="capture"):
        stream.disconnect()
    assert stream._trader is trader and stream.state is ConnectionState.ERROR and calls["stop"] == 1
    try:
        callback(field)
    finally:
        trader._finish_order_trade_capture(capture, succeeded=True)
    assert stream.data_queue.qsize() == 1
    with pytest.raises(RuntimeError):
        stream.disconnect()
    assert calls["stop"] == 1 and stream._trader is trader


@pytest.mark.parametrize(
    "method_name",
    [
        "_register_order_trade_capture",
        "_enable_order_trade_spi_admission",
        "_register_error_capture",
        "_register_direct_login_capture",
    ],
)
def test_registration_exception_after_mutation_retains_exact_custody(method_name, monkeypatch):
    from bt_api_ctp.feeds.live_ctp_feed import _CTP_TRADE_CAPTURE_CUSTODY

    calls = _install_fake_lifecycle(monkeypatch)
    original = getattr(ctp_client.TraderClient, method_name)

    def fail_after(client, *args, **kwargs):
        original(client, *args, **kwargs)
        raise KeyboardInterrupt("synthetic partial setup")

    monkeypatch.setattr(ctp_client.TraderClient, method_name, fail_after)
    stream = _stream()
    with pytest.raises(KeyboardInterrupt, match="synthetic partial setup"):
        stream.connect()
    trader = stream._trader
    assert trader is not None and calls["start"] == 0
    assert _held(stream, _CTP_TRADE_CAPTURE_CUSTODY)
    assert stream._trade_capture_binding["trader"] is trader
    assert trader._order_trade_capture_registration is not None
    assert not trader._order_trade_capture_registration.sealed
    assert stream.state is ConnectionState.ERROR


@pytest.mark.parametrize("slot", ["on_order", "on_trade", "on_error", "on_login"])
def test_conflicting_callback_slot_preserves_owner_without_partial_seal(slot, monkeypatch):
    from bt_api_ctp.feeds.live_ctp_feed import _CTP_TRADE_CAPTURE_CUSTODY

    calls = _install_fake_lifecycle(monkeypatch)
    stream = _stream()
    stream.connect()
    trader = stream._trader
    replacement = lambda _field: None
    setattr(trader, slot, replacement)
    with pytest.raises(RuntimeError, match="capture"):
        stream.disconnect()
    assert stream._trader is trader and _held(stream, _CTP_TRADE_CAPTURE_CUSTODY)
    assert getattr(trader, slot) is replacement and calls["stop"] == 1
    assert not trader._order_trade_capture_registration.sealed
    assert not trader._error_capture_registration.sealed
    assert not trader._direct_login_capture_registration.sealed
    with pytest.raises(RuntimeError):
        stream.disconnect()
    assert calls["stop"] == 1


def test_capture_delivered_during_stop_is_published_before_detach(monkeypatch):
    calls = _install_fake_lifecycle(monkeypatch)
    original_stop = ctp_client.TraderClient.stop_startup_and_wait
    field = SimpleNamespace(InstrumentID="synthetic", TradingDay="20260926")

    def stop_and_deliver(trader, *, timeout):
        with trader._query_state_lock:
            callback, capture = trader._capture_order_trade_callback_locked("order", field)
        try:
            callback(field)
        finally:
            trader._finish_order_trade_capture(capture, succeeded=True)
        return original_stop(trader, timeout=timeout)

    monkeypatch.setattr(ctp_client.TraderClient, "stop_startup_and_wait", stop_and_deliver)
    stream = _stream()
    stream.connect()
    trader = stream._trader
    stream.disconnect()
    assert calls["stop"] == 1 and stream._trader is None
    assert stream.data_queue.qsize() == 1
    assert trader._order_trade_capture_registration.completed == 1


def test_borrowed_mode_does_not_install_owned_capture(monkeypatch):
    calls = _install_fake_lifecycle(monkeypatch)

    def forbidden(*_args, **_kwargs):
        pytest.fail("borrowed session must not install a capture registration")

    monkeypatch.setattr(ctp_client.TraderClient, "_register_order_trade_capture", forbidden)
    borrowed = SimpleNamespace(
        trusted_flow_binding="fixture-binding",
        auto_settlement_confirm=False,
        is_read_only_ready=True,
        on_order=None,
        on_trade=None,
        on_error=None,
        on_login=None,
        _query_state_lock=threading.RLock(),
    )
    request_feed = SimpleNamespace(
        _trusted_flow=object(),
        _execution_bound_profile="",
        _connect_lock=threading.Lock(),
        trader_client=borrowed,
        connect=lambda: None,
    )
    stream = CtpTradeStream(queue.Queue(), request_feed=request_feed, td_front="tcp://synthetic-td")
    stream.connect()
    assert stream._trader is borrowed and not stream._owns_trader
    assert stream._trade_capture_binding is None and calls["start"] == 0
    stream.disconnect()
    assert stream._trader is None and calls["stop"] == 0


@pytest.mark.parametrize("site", ["on_state_change", "waker"])
def test_stop_attempt_survives_initial_error_notification_exception(site, monkeypatch):
    from bt_api_ctp.feeds.live_ctp_feed import _CTP_TRADE_CAPTURE_CUSTODY

    calls = _install_fake_lifecycle(monkeypatch)
    stream = _stream()
    stream.connect()
    trader = stream._trader

    def fail(*_args):
        raise KeyboardInterrupt("synthetic stop notification")

    if site == "on_state_change":
        monkeypatch.setattr(stream, "on_state_change", fail)
    else:
        stream._event_waker = fail
    with pytest.raises(KeyboardInterrupt, match="synthetic stop notification"):
        stream.disconnect()
    assert calls["stop"] == 1 and stream._trader is trader
    assert _held(stream, _CTP_TRADE_CAPTURE_CUSTODY)
    stream._event_waker = None
    monkeypatch.setattr(stream, "on_state_change", lambda *_args: None)
    with pytest.raises(RuntimeError, match="stop_in_progress_or_uncertain"):
        stream.disconnect()
    assert calls["stop"] == 1 and stream._trader is trader


@pytest.mark.parametrize("kind", ["order", "trade"])
def test_admitted_before_capture_blocks_local_close_and_retains_event(kind, monkeypatch):
    calls = _install_fake_lifecycle(monkeypatch)
    stream = _stream()
    stream.connect()
    trader = stream._trader
    api = trader._api
    spi = ctp_client._TraderSpi(trader, api)
    with trader._query_state_lock:
        trader._spi = spi
    field = SimpleNamespace(InstrumentID="synthetic", TradingDay="20260926")
    entered, release = threading.Event(), threading.Event()
    method = "_handle_order_return" if kind == "order" else "_push_trade_event"
    original = getattr(trader, method)

    def pause(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(trader, method, pause)
    errors = []

    def dispatch():
        try:
            (spi.OnRtnOrder if kind == "order" else spi.OnRtnTrade)(field)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=dispatch, daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        with pytest.raises(RuntimeError, match="capture"):
            stream.disconnect()
        assert calls["stop"] == 1 and stream._trader is trader
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors and stream.data_queue.empty()
    assert any(
        row.spi is spi and row.field is field
        for row in trader._order_trade_capture_registration.spi_admission_failed.values()
    )
    assert not trader._order_trade_capture_registration.sealed
    with pytest.raises(RuntimeError):
        stream.disconnect()
    assert calls["stop"] == 1 and stream._trader is trader


def test_initial_notification_exception_survives_stop_exception(monkeypatch):
    from bt_api_ctp.feeds.live_ctp_feed import _CTP_TRADE_CAPTURE_CUSTODY

    calls = _install_fake_lifecycle(monkeypatch)
    first = KeyboardInterrupt("original notification")

    def fail_stop(_trader, *, timeout):
        calls["stop"] += 1
        raise RuntimeError("synthetic stop failure")

    monkeypatch.setattr(ctp_client.TraderClient, "stop_startup_and_wait", fail_stop)
    stream = _stream()
    stream.connect()
    trader = stream._trader

    def fail_notification(*_args):
        raise first

    monkeypatch.setattr(stream, "on_state_change", fail_notification)
    with pytest.raises(KeyboardInterrupt) as caught:
        stream.disconnect()
    assert caught.value is first
    assert calls["stop"] == 1 and stream._trader is trader
    assert _held(stream, _CTP_TRADE_CAPTURE_CUSTODY)


def test_old_stop_cannot_release_new_generation_capture_custody(monkeypatch):
    import bt_api_ctp.feeds.live_ctp_feed as module

    _install_fake_lifecycle(monkeypatch)
    stream = _stream()
    stream.connect()
    old = stream._trader
    old_key = stream._trade_capture_binding["custody_key"]
    entered, release = threading.Event(), threading.Event()
    lock = threading.Lock()

    class GateLock:
        def __enter__(self):
            if threading.current_thread().name == "old-stop":
                entered.set()
                assert release.wait(3)
            lock.acquire()
            return self

        def __exit__(self, *_args):
            lock.release()

    monkeypatch.setattr(module, "_CTP_TRADE_CAPTURE_CUSTODY_LOCK", GateLock())
    errors = []

    def stop():
        try:
            stream.disconnect()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=stop, name="old-stop", daemon=True)
    thread.start()
    try:
        assert entered.wait(2) and stream._trader is None
        stream.connect()
        new = stream._trader
        assert new is not old
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors
    assert stream._trader is new
    assert old_key not in module._CTP_TRADE_CAPTURE_CUSTODY
    assert _held(stream, module._CTP_TRADE_CAPTURE_CUSTODY)


def test_partial_registration_custody_strongly_retains_stream_and_owner(monkeypatch):
    import gc
    import weakref

    from bt_api_ctp.feeds.live_ctp_feed import _CTP_TRADE_CAPTURE_CUSTODY

    _install_fake_lifecycle(monkeypatch)
    original = ctp_client.TraderClient._register_error_capture

    def fail_after(client, **kwargs):
        original(client, **kwargs)
        raise RuntimeError("synthetic partial setup")

    monkeypatch.setattr(ctp_client.TraderClient, "_register_error_capture", fail_after)
    stream = _stream()
    with pytest.raises(RuntimeError, match="synthetic partial setup"):
        stream.connect()
    trader = stream._trader
    key = stream._trade_capture_binding["custody_key"]
    stream_ref, trader_ref = weakref.ref(stream), weakref.ref(trader)
    del stream, trader
    gc.collect()
    assert stream_ref() is not None and trader_ref() is not None
    owner, binding = _CTP_TRADE_CAPTURE_CUSTODY[key]
    assert owner is stream_ref() and binding["trader"] is trader_ref()


def test_owned_managed_ingress_is_rejected_before_registration_and_start(monkeypatch):
    from bt_api_ctp.feeds.live_ctp_feed import _CTP_TRADE_CAPTURE_CUSTODY

    calls = _install_fake_lifecycle(monkeypatch)
    original_init = ctp_client.TraderClient.__init__
    ingress = object()

    def init_managed(client, *args, **kwargs):
        original_init(client, *args, **kwargs)
        client._callback_ingress = ingress

    monkeypatch.setattr(ctp_client.TraderClient, "__init__", init_managed)
    stream = _stream()
    with pytest.raises(RuntimeError, match="direct_owner_required"):
        stream.connect()
    trader = stream._trader
    assert trader is not None and trader._callback_ingress is ingress
    assert trader._order_trade_capture_registration is None
    assert trader._error_capture_registration is None
    assert trader._direct_login_capture_registration is None
    assert calls["start"] == 0 and _held(stream, _CTP_TRADE_CAPTURE_CUSTODY)


def _borrowed_fixture(*, managed=False, locked=True):
    original = [lambda _value, n=n: n for n in range(4)]
    trader = SimpleNamespace(
        trusted_flow_binding="fixture-binding",
        auto_settlement_confirm=False,
        is_read_only_ready=True,
        on_order=original[0],
        on_trade=original[1],
        on_error=original[2],
        on_login=original[3],
        stop_calls=0,
    )
    if locked:
        trader._query_state_lock = threading.RLock()
    trader.stop = lambda: setattr(trader, "stop_calls", trader.stop_calls + 1)
    feed = SimpleNamespace(
        _trusted_flow=object(),
        _execution_bound_profile="",
        trader_client=trader,
        _connect_lock=threading.Lock(),
        _managed_runtime_binding=object() if managed else None,
        connect_calls=0,
    )
    feed.connect = lambda: setattr(feed, "connect_calls", feed.connect_calls + 1)
    return feed, trader, original


def test_managed_borrowed_feed_refuses_before_connect_or_slot_mutation(monkeypatch):
    _install_fake_lifecycle(monkeypatch)
    feed, trader, original = _borrowed_fixture(managed=True)
    stream = CtpTradeStream(queue.Queue(), request_feed=feed, td_front="tcp://synthetic-td")
    with pytest.raises(RuntimeError, match="managed|borrowed"):
        stream.connect()
    assert feed.connect_calls == 0 and trader.stop_calls == 0
    assert [trader.on_order, trader.on_trade, trader.on_error, trader.on_login] == original


@pytest.mark.parametrize("slot", ["on_order", "on_trade", "on_error", "on_login"])
def test_borrowed_occupied_slot_is_not_overwritten_or_cleared(slot, monkeypatch):
    _install_fake_lifecycle(monkeypatch)
    feed, trader, original = _borrowed_fixture()
    for name in ("on_order", "on_trade", "on_error", "on_login"):
        setattr(trader, name, None)
    expected = original[("on_order", "on_trade", "on_error", "on_login").index(slot)]
    setattr(trader, slot, expected)
    stream = CtpTradeStream(queue.Queue(), request_feed=feed, td_front="tcp://synthetic-td")
    with pytest.raises(RuntimeError, match="borrowed"):
        stream.connect()
    assert getattr(trader, slot) is expected and trader.stop_calls == 0
    stream.disconnect()
    assert getattr(trader, slot) is expected and trader.stop_calls == 0


def test_borrowed_missing_lock_is_refused_without_changing_slots(monkeypatch):
    _install_fake_lifecycle(monkeypatch)
    feed, trader, _ = _borrowed_fixture(locked=False)
    for name in ("on_order", "on_trade", "on_error", "on_login"):
        setattr(trader, name, None)
    stream = CtpTradeStream(queue.Queue(), request_feed=feed, td_front="tcp://synthetic-td")
    with pytest.raises(RuntimeError, match="borrowed"):
        stream.connect()
    assert [trader.on_order, trader.on_trade, trader.on_error, trader.on_login] == [None] * 4
    assert trader.stop_calls == 0


def test_borrowed_disconnect_does_not_clear_equal_but_distinct_callback(monkeypatch):
    _install_fake_lifecycle(monkeypatch)
    feed, trader, _ = _borrowed_fixture()
    for name in ("on_order", "on_trade", "on_error", "on_login"):
        setattr(trader, name, None)
    stream = CtpTradeStream(queue.Queue(), request_feed=feed, td_front="tcp://synthetic-td")
    stream.connect()
    prior = trader.on_order
    replacement = stream._on_order
    assert prior == replacement and prior is not replacement
    trader.on_order = replacement
    stream.disconnect()
    assert trader.on_order is replacement and trader.stop_calls == 0


def test_borrowed_route_becoming_managed_during_connect_preserves_slots(monkeypatch):
    _install_fake_lifecycle(monkeypatch)
    feed, trader, original = _borrowed_fixture()
    marker = object()

    def connect_managed():
        feed._managed_runtime_binding = marker

    feed.connect = connect_managed
    stream = CtpTradeStream(queue.Queue(), request_feed=feed, td_front="tcp://synthetic-td")
    with pytest.raises(RuntimeError, match="borrowed"):
        stream.connect()
    assert feed._managed_runtime_binding is marker and trader.stop_calls == 0
    assert [trader.on_order, trader.on_trade, trader.on_error, trader.on_login] == original


def test_borrowed_preflight_rechecks_slot_under_trader_lock(monkeypatch):
    _install_fake_lifecycle(monkeypatch)
    feed, trader, _ = _borrowed_fixture()
    for name in ("on_order", "on_trade", "on_error", "on_login"):
        setattr(trader, name, None)
    second_feed_lock = threading.Event()
    lock = threading.Lock()

    class FeedLock:
        def __init__(self):
            self.count = 0

        def __enter__(self):
            lock.acquire()
            self.count += 1
            if self.count == 2:
                second_feed_lock.set()
            return self

        def __exit__(self, *_args):
            lock.release()

    feed._connect_lock = FeedLock()
    stream = CtpTradeStream(queue.Queue(), request_feed=feed, td_front="tcp://synthetic-td")
    errors = []

    def connect():
        try:
            stream.connect()
        except BaseException as exc:
            errors.append(exc)

    replacement = lambda _value: None
    with trader._query_state_lock:
        thread = threading.Thread(target=connect, daemon=True)
        thread.start()
        assert second_feed_lock.wait(2)
        trader.on_order = replacement
    thread.join(3)
    assert not thread.is_alive() and len(errors) == 1
    assert isinstance(errors[0], RuntimeError) and "borrowed" in str(errors[0])
    assert trader.on_order is replacement
    assert trader.on_trade is None and trader.on_error is None and trader.on_login is None
    assert trader.stop_calls == 0


def test_borrowed_detach_blocks_reconnect_and_preserves_replacement(monkeypatch):
    _install_fake_lifecycle(monkeypatch)
    feed, trader, _ = _borrowed_fixture()
    for name in ("on_order", "on_trade", "on_error", "on_login"):
        setattr(trader, name, None)
    stream = CtpTradeStream(queue.Queue(), request_feed=feed, td_front="tcp://synthetic-td")
    stream.connect()
    entered = threading.Event()
    original_detach = stream._detach_borrowed_trade_callbacks

    def observed_detach(*args):
        entered.set()
        return original_detach(*args)

    monkeypatch.setattr(stream, "_detach_borrowed_trade_callbacks", observed_detach)
    errors = []

    def disconnect():
        try:
            stream.disconnect()
        except BaseException as exc:
            errors.append(exc)

    replacement = lambda _value: None
    with trader._query_state_lock:
        thread = threading.Thread(target=disconnect, daemon=True)
        thread.start()
        assert entered.wait(2)
        with pytest.raises(RuntimeError, match="borrowed_detach"):
            stream.connect()
        trader.on_order = replacement
    thread.join(3)
    assert not thread.is_alive() and not errors
    assert trader.on_order is replacement and trader.stop_calls == 0
    assert stream._trader is None


@pytest.mark.parametrize(
    "registration",
    [
        "_order_trade_capture_registration",
        "_error_capture_registration",
        "_direct_login_capture_registration",
        "_managed_login_capture_registration",
        "_callback_ingress",
    ],
)
def test_borrowed_capture_owner_refused_even_when_public_slots_empty(registration, monkeypatch):
    _install_fake_lifecycle(monkeypatch)
    feed, trader, _ = _borrowed_fixture()
    for name in ("on_order", "on_trade", "on_error", "on_login"):
        setattr(trader, name, None)
    original = object()
    setattr(trader, registration, original)
    stream = CtpTradeStream(queue.Queue(), request_feed=feed, td_front="tcp://synthetic-td")
    with pytest.raises(RuntimeError, match="borrowed"):
        stream.connect()
    assert getattr(trader, registration) is original
    assert [trader.on_order, trader.on_trade, trader.on_error, trader.on_login] == [None] * 4
    stream.disconnect()
    assert getattr(trader, registration) is original and trader.stop_calls == 0
