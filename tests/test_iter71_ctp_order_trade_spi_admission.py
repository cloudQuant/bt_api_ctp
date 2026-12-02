"""Synthetic-only tests for opt-in order/trade SPI admission."""

import threading
from types import SimpleNamespace

import pytest

from bt_api_ctp.ctp.client import TraderClient, _TraderSpi


def _setup(kind, monkeypatch):
    client = TraderClient("tcp://offline.invalid:1", "broker", "investor", "fixture")
    seen = []
    callback = seen.append
    token = client._register_order_trade_capture(on_order=callback, on_trade=callback)
    client._enable_order_trade_spi_admission(token)
    api = object()
    spi = _TraderSpi(client, api)
    with client._query_state_lock:
        client._api = api
        client._spi = spi
    field = SimpleNamespace(InstrumentID="synthetic", TradeID="synthetic")
    entered, release = threading.Event(), threading.Event()
    method_name = "_handle_order_return" if kind == "order" else "_push_trade_event"
    original = getattr(client, method_name)

    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(client, method_name, paused)
    errors = []

    def emit():
        try:
            (spi.OnRtnOrder if kind == "order" else spi.OnRtnTrade)(field)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=emit, daemon=True)
    return client, token, spi, field, seen, entered, release, errors, thread


@pytest.mark.parametrize("kind", ["order", "trade"])
def test_seal_cannot_cross_spi_admission_before_capture(kind, monkeypatch):
    client, token, _spi, field, seen, entered, release, errors, thread = _setup(kind, monkeypatch)
    thread.start()
    try:
        assert entered.wait(2)
        with pytest.raises(RuntimeError, match="spi_admission_pending"):
            client._seal_order_trade_capture(token)
        assert client.on_order is not None and client.on_trade is not None
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors
    assert seen == [field]
    status = client._seal_order_trade_capture(token)
    assert status.complete and status.completed == 1


@pytest.mark.parametrize("kind", ["order", "trade"])
def test_stop_invalidates_admitted_spi_before_capture_and_retains_unknown(kind, monkeypatch):
    client, token, spi, field, seen, entered, release, errors, thread = _setup(kind, monkeypatch)
    thread.start()
    try:
        assert entered.wait(2)
        # Simulate the same public state invalidation performed by stop; no native API is called.
        with client._query_state_lock:
            client._api = None
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors and seen == []
    registration = client._order_trade_capture_registration
    status = client._seal_order_trade_capture(token)
    assert status.conflict and not status.complete
    assert any(
        entry.spi is spi and entry.field is field
        for entry in registration.spi_admission_failed.values()
    )


@pytest.mark.parametrize("kind", ["order", "trade"])
def test_after_seal_spi_admission_marks_unknown_and_retains_field(kind, monkeypatch):
    client, token, spi, field, seen, _entered, release, errors, thread = _setup(kind, monkeypatch)
    assert client._seal_order_trade_capture(token).complete
    release.set()
    thread.start()
    thread.join(3)
    assert not thread.is_alive() and not errors and seen == []
    status = client._order_trade_capture_status(token)
    assert status.conflict and not status.complete
    entries = client._order_trade_capture_registration.spi_admission_failed.values()
    assert any(entry.spi is spi and entry.field is field for entry in entries)


@pytest.mark.parametrize("kind", ["order", "trade"])
def test_handler_exception_before_capture_preserves_exact_admission(kind, monkeypatch):
    client, token, spi, field, seen, _entered, release, _errors, _thread = _setup(kind, monkeypatch)
    method = "_handle_order_return" if kind == "order" else "_push_trade_event"

    def fail(*_args, **_kwargs):
        raise KeyboardInterrupt("synthetic")

    monkeypatch.setattr(client, method, fail)
    release.set()
    with pytest.raises(KeyboardInterrupt, match="synthetic"):
        (spi.OnRtnOrder if kind == "order" else spi.OnRtnTrade)(field)
    status = client._seal_order_trade_capture(token)
    assert status.conflict and not status.complete and seen == []
    assert any(
        entry.spi is spi and entry.field is field
        for entry in client._order_trade_capture_registration.spi_admission_failed.values()
    )


@pytest.mark.parametrize("kind", ["order", "trade"])
def test_seal_reentrant_after_capture_preserves_delivery(kind):
    client = TraderClient("tcp://offline.invalid:1", "broker", "investor", "fixture")
    statuses = []
    token = None

    def callback(_field):
        statuses.append(client._seal_order_trade_capture(token))

    token = client._register_order_trade_capture(on_order=callback, on_trade=callback)
    client._enable_order_trade_spi_admission(token)
    api = object()
    spi = _TraderSpi(client, api)
    with client._query_state_lock:
        client._api = api
        client._spi = spi
    (spi.OnRtnOrder if kind == "order" else spi.OnRtnTrade)(
        SimpleNamespace(InstrumentID="synthetic")
    )
    assert len(statuses) == 1 and statuses[0].pending == 1 and not statuses[0].complete
    assert client._order_trade_capture_status(token).complete


def test_enable_requires_exact_unmodified_registration_before_start():
    client = TraderClient("tcp://offline.invalid:1", "broker", "investor", "fixture")
    callback = lambda _field: None
    token = client._register_order_trade_capture(on_order=callback, on_trade=callback)
    with pytest.raises(RuntimeError, match="spi_admission_unavailable"):
        client._enable_order_trade_spi_admission(object())
    client.on_order = lambda _field: None
    with pytest.raises(RuntimeError, match="spi_admission_unavailable"):
        client._enable_order_trade_spi_admission(token)
    assert not client._order_trade_capture_registration.spi_admission_enabled


@pytest.mark.parametrize("kind", ["order", "trade"])
def test_connection_generation_change_before_capture_preserves_unknown(kind, monkeypatch):
    client, token, spi, field, seen, entered, release, errors, thread = _setup(kind, monkeypatch)
    thread.start()
    try:
        assert entered.wait(2)
        with client._query_state_lock:
            client._connection_generation += 1
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors and seen == []
    assert client._order_events.empty() and client._trade_events.empty()
    status = client._seal_order_trade_capture(token)
    assert status.conflict and not status.complete
    assert any(
        entry.spi is spi and entry.field is field and entry.generation == 0
        for entry in client._order_trade_capture_registration.spi_admission_failed.values()
    )


@pytest.mark.parametrize("kind", ["order", "trade"])
def test_outer_ingress_admission_precedes_dispatch_and_retains_early_exit(kind, monkeypatch):
    from bt_api_ctp.ctp.client import _dispatch_trader_spi_callback

    client, token, spi, field, seen, _entered, _release, errors, _thread = _setup(kind, monkeypatch)
    entered, release = threading.Event(), threading.Event()

    def dispatcher(*_args):
        entered.set()
        assert release.wait(3)
        return None

    monkeypatch.setattr(client, "_dispatch_callback_ingress", dispatcher)
    name = "OnRtnOrder" if kind == "order" else "OnRtnTrade"

    def run():
        try:
            _dispatch_trader_spi_callback(spi, name, (field,), {}, lambda *_args: None)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        with pytest.raises(RuntimeError, match="spi_admission_pending"):
            client._seal_order_trade_capture(token)
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors and seen == []
    status = client._seal_order_trade_capture(token)
    assert status.conflict and not status.complete
    assert any(
        entry.spi is spi and entry.field is field
        for entry in client._order_trade_capture_registration.spi_admission_failed.values()
    )


@pytest.mark.parametrize("kind", ["order", "trade"])
def test_generation_change_in_snapshot_getter_does_not_project(kind, monkeypatch):
    import bt_api_ctp.ctp.client as module

    client, token, spi, field, seen, _entered, release, errors, thread = _setup(kind, monkeypatch)
    original = module._snapshot_ctp_field

    def change_generation(value):
        snapshot = original(value)
        with client._query_state_lock:
            client._connection_generation += 1
        return snapshot

    monkeypatch.setattr(module, "_snapshot_ctp_field", change_generation)
    release.set()
    thread.start()
    thread.join(3)
    assert not thread.is_alive() and not errors and seen == []
    assert client._order_events.empty() and client._trade_events.empty()
    status = client._seal_order_trade_capture(token)
    assert status.conflict and not status.complete
    assert any(
        entry.spi is spi and entry.field is field
        for entry in client._order_trade_capture_registration.spi_admission_failed.values()
    )


def test_generation_change_inside_native_event_snapshot_does_not_publish(monkeypatch):
    import bt_api_ctp.ctp.client as module

    client, token, spi, field, seen, _entered, release, errors, thread = _setup(
        "order", monkeypatch
    )
    original = module.snapshot_exact_fields

    def change_generation(*args):
        result = original(*args)
        with client._query_state_lock:
            client._connection_generation += 1
        return result

    monkeypatch.setattr(module, "snapshot_exact_fields", change_generation)
    release.set()
    thread.start()
    thread.join(3)
    assert not thread.is_alive() and not errors and seen == []
    assert client._native_callback_events.empty() and client._order_events.empty()
    assert not client._seal_order_trade_capture(token).complete


@pytest.mark.parametrize("kind", ["order", "trade"])
def test_outer_dispatcher_and_inner_fence_share_one_admission(kind, monkeypatch):
    from bt_api_ctp.ctp.client import _dispatch_trader_spi_callback

    client, token, spi, field, seen, _entered, release, errors, _thread = _setup(kind, monkeypatch)
    release.set()
    name = "OnRtnOrder" if kind == "order" else "OnRtnTrade"
    original = getattr(type(spi), name)
    if getattr(original, "__ctp_callback_ingress_wrapper_v2__", False):
        original = original.__wrapped__
    _dispatch_trader_spi_callback(spi, name, (field,), {}, original)
    registration = client._order_trade_capture_registration
    assert not errors and seen == [field]
    assert not registration.spi_admission_failed and not registration.spi_admission_pending
    status = client._seal_order_trade_capture(token)
    assert status.complete and status.captured == status.completed == 1


@pytest.mark.parametrize("kind", ["order", "trade"])
def test_outer_admission_defers_stop_release_until_dispatch_exits(kind, monkeypatch):
    from bt_api_ctp.ctp.client import _dispatch_trader_spi_callback

    client, token, spi, field, seen, _entered, _release, errors, _thread = _setup(kind, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    cleanup_calls = []

    def dispatcher(*_args):
        entered.set()
        assert release.wait(3)
        return None

    monkeypatch.setattr(client, "_dispatch_callback_ingress", dispatcher)
    monkeypatch.setattr(
        client, "_finish_deferred_native_release", lambda: cleanup_calls.append("release")
    )
    monkeypatch.setattr(
        client, "_release_native_api_immediately", lambda *_args: cleanup_calls.append("release")
    )
    monkeypatch.setattr(
        client,
        "_maybe_finish_deferred_native_release_locked",
        lambda: cleanup_calls.append("consider"),
    )
    name = "OnRtnOrder" if kind == "order" else "OnRtnTrade"

    def run():
        try:
            _dispatch_trader_spi_callback(spi, name, (field,), {}, lambda *_args: None)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        assert client._callback_inflight_refs == 1
        assert client._stop_native_session()
        assert client._callback_ingress_deferred_cleanup is not None
        assert "release" not in cleanup_calls
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors and seen == []
    assert client._callback_inflight_refs == 0
    assert "consider" in cleanup_calls
    assert not client._seal_order_trade_capture(token).complete


@pytest.mark.parametrize("kind", ["order", "trade"])
@pytest.mark.parametrize("append_fails", [False, True])
def test_real_managed_dispatcher_admits_once_or_retains_append_failure(
    kind, append_fails, monkeypatch
):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "admission_fake_ingress_fixture",
        Path(__file__).with_name("test_ctp_callback_ingress_client.py"),
    )
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    seen, tokens = [], []
    original_start = TraderClient.start

    def start_with_admission(client, *args, **kwargs):
        callback = seen.append
        token = client._register_order_trade_capture(on_order=callback, on_trade=callback)
        client._enable_order_trade_spi_admission(token)
        tokens.append(token)
        return original_start(client, *args, **kwargs)

    monkeypatch.setattr(TraderClient, "start", start_with_admission)
    client, api, sink, _owner = fixture._new_active_client(monkeypatch)
    values = dict(
        BrokerID="9999",
        InvestorID="investor-1",
        UserID="investor-1",
        InstrumentID="rb2610",
        ExchangeID="SHFE",
        OrderRef="000000000017",
        TradingDay="20260926",
    )
    if kind == "order":
        values["RequestID"] = 41
    else:
        values.update(TradeID="trade-1", TradeDate="20260926", SequenceNo=1, Price=3512.5, Volume=1)
    field = fixture._typed("Order" if kind == "order" else "Trade", **values)
    if append_fails:

        def fail(_record):
            raise RuntimeError("synthetic append failure")

        monkeypatch.setattr(sink, "append", fail)
    try:
        (api.spi.OnRtnOrder if kind == "order" else api.spi.OnRtnTrade)(field)
        registration = client._order_trade_capture_registration
        status = client._seal_order_trade_capture(tokens[0])
        assert not registration.spi_admission_pending
        if append_fails:
            assert seen == [] and status.conflict and not status.complete
            assert len(registration.spi_admission_failed) == 1
            assert next(iter(registration.spi_admission_failed.values())).field is field
        else:
            assert seen == [field] and status.complete
            assert status.captured == status.completed == 1
            assert not registration.spi_admission_failed
    finally:
        client.stop()


@pytest.mark.parametrize("kind", ["order", "trade"])
def test_outer_and_inner_leases_are_balanced_without_duplicate_admission(kind):
    from bt_api_ctp.ctp.client import _dispatch_trader_spi_callback

    client = TraderClient("tcp://offline.invalid:1", "broker", "investor", "fixture")
    observed = []

    def callback(field):
        registration = client._order_trade_capture_registration
        observed.append(
            (
                field,
                client._callback_inflight_refs,
                client._native_callback_thread_state.depth,
                len(registration.spi_admission_pending),
            )
        )

    token = client._register_order_trade_capture(on_order=callback, on_trade=callback)
    client._enable_order_trade_spi_admission(token)
    api = object()
    spi = _TraderSpi(client, api)
    with client._query_state_lock:
        client._api = api
        client._spi = spi
    field = SimpleNamespace(InstrumentID="synthetic")
    name = "OnRtnOrder" if kind == "order" else "OnRtnTrade"
    original = getattr(type(spi), name)
    if getattr(original, "__ctp_callback_ingress_wrapper_v2__", False):
        original = original.__wrapped__
    _dispatch_trader_spi_callback(spi, name, (field,), {}, original)
    assert observed == [(field, 2, 2, 1)]
    assert client._callback_inflight_refs == 0
    assert getattr(client._native_callback_thread_state, "depth", 0) == 0
    assert client._seal_order_trade_capture(token).complete


def test_outer_admission_marks_callback_thread_before_dispatch(monkeypatch):
    from bt_api_ctp.ctp.client import _dispatch_trader_spi_callback

    client, token, spi, field, _seen, _entered, _release, _errors, _thread = _setup(
        "order", monkeypatch
    )
    depths = []

    def dispatcher(*_args):
        depths.append(client._native_callback_thread_state.depth)
        return None

    monkeypatch.setattr(client, "_dispatch_callback_ingress", dispatcher)
    _dispatch_trader_spi_callback(spi, "OnRtnOrder", (field,), {}, lambda *_args: None)
    assert depths == [1] and client._callback_inflight_refs == 0
    assert not client._seal_order_trade_capture(token).complete
