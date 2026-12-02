"""Offline tests for the opt-in Trader order/trade capture boundary."""

import gc
import threading
import weakref
from types import SimpleNamespace

import pytest

import bt_api_ctp.ctp.client as client_module
from bt_api_ctp.ctp.client import TraderClient, _TraderSpi


def _client():
    return TraderClient("tcp://offline.invalid:1", "broker", "investor", "fixture")


def _emit(client, kind, field):
    if kind == "order":
        spi = _TraderSpi(client, None)
        client._handle_order_return(field, origin_api=None, origin_spi=spi)
    elif kind == "legacy_order":
        client._push_order_event(field)
    else:
        client._push_trade_event(field)


@pytest.mark.parametrize("kind", ["order", "trade"])
def test_captured_callback_completes_once_after_seal(kind):
    client = _client()
    entered = threading.Event()
    release = threading.Event()
    observed = []
    errors = []
    field = SimpleNamespace(InstrumentID="synthetic", TradeID="synthetic")

    def listener(_kind, _payload):
        entered.set()
        if not release.wait(3):
            raise AssertionError("listener was not released")

    client.add_execution_listener(listener)
    handle = client._register_order_trade_capture(
        on_order=observed.append, on_trade=observed.append
    )

    def dispatch():
        try:
            _emit(client, kind, field)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=dispatch, daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        status = client._seal_order_trade_capture(handle)
        assert (status.sealed, status.captured, status.pending, status.completed) == (True, 1, 1, 0)
        assert not status.complete
        assert client.on_order is None and client.on_trade is None
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors
    assert observed == [field]
    status = client._order_trade_capture_status(handle)
    assert (status.captured, status.completed, status.pending, status.failed) == (1, 1, 0, 0)
    assert status.complete
    _emit(client, kind, SimpleNamespace(InstrumentID="after-seal"))
    assert observed == [field]


@pytest.mark.parametrize("kind", ["order", "legacy_order", "trade"])
def test_callback_failure_retains_field_and_never_confirms(kind):
    client = _client()
    field = SimpleNamespace(InstrumentID="synthetic")

    def fail(_field):
        raise RuntimeError("synthetic callback failure")

    handle = client._register_order_trade_capture(on_order=fail, on_trade=fail)
    with pytest.raises(RuntimeError, match="synthetic callback failure"):
        _emit(client, kind, field)
    status = client._seal_order_trade_capture(handle)
    assert (status.captured, status.completed, status.pending, status.failed) == (1, 0, 0, 1)
    assert not status.complete
    retained_callback, retained_field = next(
        iter(client._order_trade_capture_registration.failed.values())
    )
    assert retained_callback is fail and retained_field is field
    with pytest.raises(RuntimeError, match="capture_slot_unavailable"):
        client._register_order_trade_capture(on_order=fail, on_trade=fail)


def test_replaced_slot_is_not_cleared_and_event_is_retained():
    client = _client()
    old_events, replacement_events = [], []
    handle = client._register_order_trade_capture(
        on_order=old_events.append, on_trade=old_events.append
    )
    replacement = replacement_events.append
    client.on_order = replacement
    field = SimpleNamespace(InstrumentID="synthetic")
    _emit(client, "order", field)
    status = client._seal_order_trade_capture(handle)
    assert status.conflict and status.failed == 1 and not status.complete
    assert old_events == [] and replacement_events == []
    assert next(iter(client._order_trade_capture_registration.failed.values()))[1] is field
    assert client.on_order is replacement and client.on_trade is None


def test_slot_conflict_and_wrong_handle_do_not_mutate_existing_callbacks():
    client = _client()
    callback = lambda _field: None
    client.on_order = callback
    with pytest.raises(RuntimeError, match="capture_slot_unavailable"):
        client._register_order_trade_capture(on_order=callback, on_trade=callback)
    assert client.on_order is callback and client.on_trade is None
    client.on_order = None
    handle = client._register_order_trade_capture(on_order=callback, on_trade=callback)
    with pytest.raises(ValueError, match="registration_invalid"):
        client._seal_order_trade_capture(object())
    assert client.on_order is callback and client.on_trade is callback
    assert client._seal_order_trade_capture(handle).complete


def test_reentrant_seal_is_nonblocking_and_keeps_current_capture():
    client = _client()
    statuses = []
    handle = None

    def callback(_field):
        statuses.append(client._seal_order_trade_capture(handle))

    handle = client._register_order_trade_capture(on_order=callback, on_trade=callback)
    _emit(client, "trade", SimpleNamespace(InstrumentID="synthetic"))
    assert statuses[0].pending == 1 and not statuses[0].complete
    assert client._order_trade_capture_status(handle).complete


def test_unselected_legacy_callbacks_keep_their_existing_path():
    client = _client()
    seen = []
    client.on_order = lambda field: seen.append(("order", field))
    client.on_trade = lambda field: seen.append(("trade", field))
    field = SimpleNamespace(InstrumentID="synthetic")
    for kind in ("order", "legacy_order", "trade"):
        _emit(client, kind, field)
    assert [kind for kind, _ in seen] == ["order", "order", "trade"]


def test_falsey_callable_is_still_invoked_for_a_registered_trade():
    client = _client()

    class Callback:
        def __init__(self):
            self.count = 0

        def __bool__(self):
            return False

        def __call__(self, _field):
            self.count += 1

    callback = Callback()
    handle = client._register_order_trade_capture(on_order=callback, on_trade=callback)
    _emit(client, "trade", SimpleNamespace(InstrumentID="synthetic"))
    assert callback.count == 1
    assert client._seal_order_trade_capture(handle).complete


@pytest.mark.parametrize("kind", ["order", "trade"])
def test_replacement_after_capture_preserves_the_original_callback(kind):
    client = _client()
    entered, release = threading.Event(), threading.Event()
    original, replaced = [], []
    field = SimpleNamespace(InstrumentID="synthetic")

    def listener(_kind, _payload):
        entered.set()
        assert release.wait(3)

    client.add_execution_listener(listener)
    handle = client._register_order_trade_capture(
        on_order=original.append, on_trade=original.append
    )
    thread = threading.Thread(target=_emit, args=(client, kind, field), daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        replacement = replaced.append
        setattr(client, "on_order" if kind == "order" else "on_trade", replacement)
        status = client._seal_order_trade_capture(handle)
        assert status.conflict and status.pending == 1 and not status.complete
        assert getattr(client, "on_order" if kind == "order" else "on_trade") is replacement
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert original == [field] and replaced == []
    status = client._order_trade_capture_status(handle)
    assert status.completed == 1 and status.conflict and not status.complete


@pytest.mark.parametrize("kind", ["order", "legacy_order", "trade"])
def test_slot_replacement_after_seal_is_reported_and_not_dispatched(kind):
    client = _client()
    original, replacement = [], []
    handle = client._register_order_trade_capture(
        on_order=original.append, on_trade=original.append
    )
    assert client._seal_order_trade_capture(handle).complete
    callback = replacement.append
    setattr(client, "on_order" if kind != "trade" else "on_trade", callback)
    field = SimpleNamespace(InstrumentID="synthetic")
    _emit(client, kind, field)
    status = client._order_trade_capture_status(handle)
    assert status.conflict and status.failed == 1 and not status.complete
    assert next(iter(client._order_trade_capture_registration.failed.values()))[1] is field
    assert replacement == [] and original == []


def test_uncertain_capture_has_process_custody_until_external_reconciliation():
    class Field:
        InstrumentID = "synthetic"

    client = _client()
    field = Field()

    def fail(_field):
        raise RuntimeError("synthetic")

    handle = client._register_order_trade_capture(on_order=fail, on_trade=fail)
    with pytest.raises(RuntimeError, match="synthetic"):
        _emit(client, "trade", field)
    assert not client._seal_order_trade_capture(handle).complete
    registration = client._order_trade_capture_registration
    client_ref, field_ref, registration_ref = (
        weakref.ref(client),
        weakref.ref(field),
        weakref.ref(registration),
    )
    del client, field, handle, registration
    gc.collect()
    try:
        assert (
            client_ref() is not None and field_ref() is not None and registration_ref() is not None
        )
        assert registration_ref() in client_module._ORDER_TRADE_CAPTURE_CUSTODY
    finally:
        # This test owns only synthetic objects and does not reconcile a real host.
        with client_module._ORDER_TRADE_CAPTURE_CUSTODY_LOCK:
            client_module._ORDER_TRADE_CAPTURE_CUSTODY.discard(registration_ref())


def test_confirmed_sealed_capture_does_not_remain_in_global_custody():
    client = _client()
    callback = lambda _field: None
    handle = client._register_order_trade_capture(on_order=callback, on_trade=callback)
    registration = client._order_trade_capture_registration
    assert registration in client_module._ORDER_TRADE_CAPTURE_CUSTODY
    assert client._seal_order_trade_capture(handle).complete
    assert registration not in client_module._ORDER_TRADE_CAPTURE_CUSTODY


def test_capture_token_is_opaque_and_bound_to_one_client():
    first, second = _client(), _client()
    callback = lambda _field: None
    token = first._register_order_trade_capture(on_order=callback, on_trade=callback)
    other = second._register_order_trade_capture(on_order=callback, on_trade=callback)
    assert type(token) is object and token is not other
    with pytest.raises(ValueError, match="registration_invalid"):
        first._seal_order_trade_capture(other)
    with pytest.raises(ValueError, match="registration_invalid"):
        second._order_trade_capture_status(token)
    assert first._seal_order_trade_capture(token).complete
    assert second._seal_order_trade_capture(other).complete


def test_legacy_callback_blocks_registration_until_its_dispatch_finishes():
    client = _client()
    entered, release = threading.Event(), threading.Event()
    seen = []

    def old_callback(field):
        entered.set()
        assert release.wait(3)
        seen.append(field)

    client.on_order = old_callback
    field = SimpleNamespace(InstrumentID="synthetic")
    thread = threading.Thread(target=_emit, args=(client, "legacy_order", field), daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        client.on_order = None
        with pytest.raises(RuntimeError, match="capture_slot_unavailable"):
            client._register_order_trade_capture(on_order=seen.append, on_trade=seen.append)
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and seen == [field]
    token = client._register_order_trade_capture(on_order=seen.append, on_trade=seen.append)
    assert client._seal_order_trade_capture(token).complete


def test_slot_change_after_seal_keeps_custody_when_last_callback_returns():
    client = _client()
    entered, release = threading.Event(), threading.Event()
    seen = []

    def listener(_kind, _payload):
        entered.set()
        assert release.wait(3)

    client.add_execution_listener(listener)
    token = client._register_order_trade_capture(on_order=seen.append, on_trade=seen.append)
    registration = client._order_trade_capture_registration
    field = SimpleNamespace(InstrumentID="synthetic")
    thread = threading.Thread(target=_emit, args=(client, "trade", field), daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        assert client._seal_order_trade_capture(token).pending == 1
        replacement = lambda _field: None
        client.on_trade = replacement
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and seen == [field]
    assert registration in client_module._ORDER_TRADE_CAPTURE_CUSTODY
    status = client._order_trade_capture_status(token)
    assert status.conflict and not status.complete and client.on_trade is replacement


def test_legacy_helper_preserves_the_original_two_callback_reads():
    client = _client()
    seen = []

    def replacement(field):
        seen.append(field)

    class ReplacingCallback:
        def __bool__(self):
            client.on_order = replacement
            return True

        def __call__(self, _field):
            pytest.fail("legacy path must perform its second attribute read")

    client.on_order = ReplacingCallback()
    field = SimpleNamespace(InstrumentID="synthetic")
    _emit(client, "legacy_order", field)
    assert seen == [field]


def test_control_exception_still_retains_captured_field():
    client = _client()
    field = SimpleNamespace(InstrumentID="synthetic")

    def interrupt(_field):
        raise KeyboardInterrupt()

    token = client._register_order_trade_capture(on_order=interrupt, on_trade=interrupt)
    with pytest.raises(KeyboardInterrupt):
        _emit(client, "trade", field)
    status = client._seal_order_trade_capture(token)
    assert status.failed == 1 and not status.complete
    assert next(iter(client._order_trade_capture_registration.failed.values()))[1] is field
