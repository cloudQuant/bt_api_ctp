"""Offline opt-in Trader error callback capture tests."""

import gc
import threading
import weakref
from types import SimpleNamespace

import pytest

import bt_api_ctp.ctp.client as client_module
from bt_api_ctp.ctp.client import TraderClient, _TraderSpi


def _client():
    return TraderClient("tcp://offline.invalid:1", "broker", "investor", "fixture")


def _info():
    return SimpleNamespace(ErrorID=7, ErrorMsg="synthetic")


def _auth(client, info):
    with client._query_state_lock:
        client._authentication_state = "authenticating"
        client._authentication_request_id = 1
        client._authentication_connection_generation = client._connection_generation
    client._schedule_session_retry_locked = lambda *_args: None
    _TraderSpi(client, None).OnRspAuthenticate(None, info, 1, True)


def test_helper_captured_callback_after_seal_completes_once():
    client = _client()
    entered, release = threading.Event(), threading.Event()
    seen, errors = [], []
    info = _info()

    def callback(value):
        entered.set()
        assert release.wait(3)
        seen.append(value)

    token = client._register_error_capture(on_error=callback)

    def emit():
        try:
            client._push_error_event("synthetic", rsp_info=info)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=emit, daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        status = client._seal_error_capture(token)
        assert status.pending == 1 and not status.complete
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors and seen == [info]
    assert client._error_capture_status(token).complete


def test_auth_log_failure_after_capture_retains_info(monkeypatch):
    client = _client()
    info = _info()
    token = client._register_error_capture(on_error=lambda _value: None)

    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic logging failure")

    monkeypatch.setattr(client_module._logger, "warning", fail)
    with pytest.raises(RuntimeError, match="synthetic logging failure"):
        _auth(client, info)
    status = client._seal_error_capture(token)
    assert status.failed == 1 and not status.complete
    assert next(iter(client._error_capture_registration.failed.values()))[1] is info


def test_legacy_helper_keeps_two_reads_and_none_truthiness():
    client = _client()
    seen = []

    class Callback:
        def __bool__(self):
            seen.append("bool")
            client.on_error = lambda field: seen.append(field)
            return True

        def __call__(self, _field):
            pytest.fail("expected legacy second read")

    client.on_error = Callback()
    client._push_error_event("synthetic", rsp_info=None)
    assert seen == ["bool"]
    client.on_error = Callback()
    info = _info()
    client._push_error_event("synthetic", rsp_info=info)
    assert seen == ["bool", "bool", info]


def test_legacy_inflight_blocks_new_registration():
    client = _client()
    entered, release = threading.Event(), threading.Event()

    def callback(_value):
        entered.set()
        assert release.wait(3)

    client.on_error = callback
    thread = threading.Thread(
        target=client._push_error_event,
        args=("synthetic",),
        kwargs={"rsp_info": _info()},
        daemon=True,
    )
    thread.start()
    try:
        assert entered.wait(2)
        client.on_error = None
        with pytest.raises(RuntimeError, match="capture_slot_unavailable"):
            client._register_error_capture(on_error=lambda _value: None)
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    token = client._register_error_capture(on_error=lambda _value: None)
    assert client._seal_error_capture(token).complete


def _login_failure(client, info):
    with client._query_state_lock:
        client._login_state = "logging_in"
        client._login_request_id = 1
        client._login_connection_generation = client._connection_generation
    client._schedule_session_retry_locked = lambda *_args: None
    _TraderSpi(client, None).OnRspUserLogin(
        SimpleNamespace(BrokerID="wrong", UserID="investor", TradingDay="20261120"),
        info,
        1,
        True,
    )


def _settlement_failure(client, info):
    client._accept_settlement_callback = lambda *_args: True
    _TraderSpi(client, None).OnRspSettlementInfoConfirm(None, info, 1, True)


def _action_failure(client, info):
    spi = _TraderSpi(client, None)
    client._handle_order_action_callback(
        source="OnErrRtnOrderAction",
        field=SimpleNamespace(),
        rsp_info=info,
        request_id=None,
        is_last=None,
        origin_api=None,
        origin_spi=spi,
    )


@pytest.mark.parametrize("emit", [_auth, _login_failure, _settlement_failure, _action_failure])
def test_error_capture_source_branches_deliver_exact_info(emit):
    client = _client()
    seen = []
    info = _info()
    token = client._register_error_capture(on_error=seen.append)
    emit(client, info)
    assert seen == [info]
    status = client._seal_error_capture(token)
    assert status.complete and (status.captured, status.completed) == (1, 1)


def test_login_identity_failure_captures_synthesized_error(monkeypatch):
    client = _client()
    seen = []
    token = client._register_error_capture(on_error=seen.append)
    _login_failure(client, SimpleNamespace(ErrorID=0, ErrorMsg=""))
    assert len(seen) == 1 and seen[0].ErrorID == -1
    assert client._seal_error_capture(token).complete


def test_settlement_event_set_exception_retains_capture():
    client = _client()
    info = _info()

    class BrokenEvent:
        def set(self):
            raise KeyboardInterrupt()

    client._settlement_done = BrokenEvent()
    token = client._register_error_capture(on_error=lambda _value: None)
    with pytest.raises(KeyboardInterrupt):
        _settlement_failure(client, info)
    status = client._seal_error_capture(token)
    assert status.failed == 1 and not status.complete
    assert next(iter(client._error_capture_registration.failed.values()))[1] is info


def test_login_logger_failure_retains_actual_synthetic_error(monkeypatch):
    client = _client()
    token = client._register_error_capture(on_error=lambda _value: None)

    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic logger")

    monkeypatch.setattr(client_module._logger, "log", fail)
    with pytest.raises(RuntimeError, match="synthetic logger"):
        _login_failure(client, SimpleNamespace(ErrorID=0, ErrorMsg=""))
    status = client._seal_error_capture(token)
    assert status.failed == 1 and not status.complete
    assert next(iter(client._error_capture_registration.failed.values()))[1].ErrorID == -1


def test_auth_capture_then_seal_before_dispatch(monkeypatch):
    client = _client()
    entered, release = threading.Event(), threading.Event()
    seen, errors = [], []
    info = _info()
    token = client._register_error_capture(on_error=seen.append)

    def pause(*_args, **_kwargs):
        entered.set()
        assert release.wait(3)

    monkeypatch.setattr(client_module._logger, "warning", pause)

    def dispatch():
        try:
            _auth(client, info)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=dispatch, daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        assert client._seal_error_capture(token).pending == 1
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors and seen == [info]
    assert client._error_capture_status(token).complete


def test_callback_slot_conflict_retains_payload_and_never_calls_replacement():
    client = _client()
    original, replacement = [], []
    token = client._register_error_capture(on_error=original.append)
    callback = replacement.append
    client.on_error = callback
    info = _info()
    client._push_error_event("synthetic", rsp_info=info)
    status = client._seal_error_capture(token)
    assert status.conflict and status.failed == 1 and not status.complete
    assert client.on_error is callback and original == replacement == []
    assert next(iter(client._error_capture_registration.failed.values()))[1] is info


def test_reentrant_seal_and_falsey_callable():
    client = _client()
    statuses = []

    class Callback:
        def __bool__(self):
            return False

        def __call__(self, _field):
            statuses.append(client._seal_error_capture(token))

    callback = Callback()
    token = client._register_error_capture(on_error=callback)
    client._push_error_event("synthetic", rsp_info=_info())
    assert statuses[0].pending == 1 and not statuses[0].complete
    assert client._error_capture_status(token).complete


def test_error_and_order_trade_registrations_can_coexist():
    client = _client()
    errors, trades = [], []
    error_token = client._register_error_capture(on_error=errors.append)
    trade_token = client._register_order_trade_capture(
        on_order=trades.append, on_trade=trades.append
    )
    info = _info()
    client._push_error_event("synthetic", rsp_info=info)
    assert errors == [info]
    assert client._seal_error_capture(error_token).complete
    assert client._seal_order_trade_capture(trade_token).complete


def test_synthetic_login_error_construction_failure_retains_original_info(monkeypatch):
    client = _client()
    info = SimpleNamespace(ErrorID=0, ErrorMsg="")
    token = client._register_error_capture(on_error=lambda _value: None)

    def fail(**_kwargs):
        raise RuntimeError("synthetic constructor")

    monkeypatch.setattr(client_module, "_TraderLoginError", fail)
    with pytest.raises(RuntimeError, match="synthetic constructor"):
        _login_failure(client, info)
    status = client._seal_error_capture(token)
    assert status.failed == 1 and not status.complete
    assert next(iter(client._error_capture_registration.failed.values()))[1] is info


@pytest.mark.parametrize("callback_name", ["OnRspOrderAction", "OnErrRtnOrderAction"])
def test_real_spi_action_error_capture_completes_exactly_once(callback_name):
    client = _client()
    seen = []
    token = client._register_error_capture(on_error=seen.append)
    info = _info()
    spi = _TraderSpi(client, None)
    if callback_name == "OnRspOrderAction":
        spi.OnRspOrderAction(SimpleNamespace(), info, 1, True)
    else:
        spi.OnErrRtnOrderAction(SimpleNamespace(), info)
    assert seen == [info]
    status = client._seal_error_capture(token)
    assert status.complete and (status.captured, status.completed, status.failed) == (1, 1, 0)


@pytest.mark.parametrize("callback_name", ["OnRspOrderAction", "OnErrRtnOrderAction"])
def test_real_spi_action_error_callback_failure_retains_info(callback_name):
    client = _client()

    def fail(_info):
        raise RuntimeError("synthetic action callback")

    token = client._register_error_capture(on_error=fail)
    info = _info()
    spi = _TraderSpi(client, None)
    with pytest.raises(RuntimeError, match="synthetic action callback"):
        if callback_name == "OnRspOrderAction":
            spi.OnRspOrderAction(SimpleNamespace(), info, 1, True)
        else:
            spi.OnErrRtnOrderAction(SimpleNamespace(), info)
    status = client._seal_error_capture(token)
    assert status.failed == 1 and not status.complete
    assert next(iter(client._error_capture_registration.failed.values()))[1] is info


def test_slot_replaced_after_seal_preserves_custody_when_capture_returns():
    client = _client()
    entered, release = threading.Event(), threading.Event()

    def callback(_info):
        entered.set()
        assert release.wait(3)

    token = client._register_error_capture(on_error=callback)
    registration = client._error_capture_registration
    thread = threading.Thread(
        target=client._push_error_event,
        args=("synthetic",),
        kwargs={"rsp_info": _info()},
        daemon=True,
    )
    thread.start()
    try:
        assert entered.wait(2)
        assert client._seal_error_capture(token).pending == 1
        replacement = lambda _field: None
        client.on_error = replacement
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert registration in client_module._ERROR_CAPTURE_CUSTODY
    status = client._error_capture_status(token)
    assert status.conflict and not status.complete and client.on_error is replacement


def test_failed_capture_has_process_custody_without_external_references():
    class Info:
        ErrorID = 7
        ErrorMsg = "synthetic"

    client = _client()
    info = Info()

    def fail(_info):
        raise RuntimeError("synthetic callback")

    token = client._register_error_capture(on_error=fail)
    with pytest.raises(RuntimeError, match="synthetic callback"):
        client._push_error_event("synthetic", rsp_info=info)
    assert not client._seal_error_capture(token).complete
    registration = client._error_capture_registration
    client_ref, info_ref, reg_ref = (
        weakref.ref(client),
        weakref.ref(info),
        weakref.ref(registration),
    )
    del client, info, registration, token
    gc.collect()
    try:
        assert client_ref() is not None and info_ref() is not None and reg_ref() is not None
        assert reg_ref() in client_module._ERROR_CAPTURE_CUSTODY
    finally:
        with client_module._ERROR_CAPTURE_CUSTODY_LOCK:
            client_module._ERROR_CAPTURE_CUSTODY.discard(reg_ref())


def test_successful_capture_releases_process_custody_after_seal():
    client = _client()
    token = client._register_error_capture(on_error=lambda _info: None)
    registration = client._error_capture_registration
    assert registration in client_module._ERROR_CAPTURE_CUSTODY
    assert client._seal_error_capture(token).complete
    assert registration not in client_module._ERROR_CAPTURE_CUSTODY


def test_conflicted_login_capture_retains_the_synthesized_error_object():
    client = _client()
    seen, replaced = [], []
    original = seen.append
    token = client._register_error_capture(on_error=original)
    replacement = replaced.append
    client.on_error = replacement
    _login_failure(client, SimpleNamespace(ErrorID=0, ErrorMsg=""))
    status = client._seal_error_capture(token)
    assert status.conflict and status.failed == 1 and not status.complete
    callback, info = next(iter(client._error_capture_registration.failed.values()))
    assert callback is original and info.ErrorID == -1
    assert client.on_error is replacement and seen == replaced == []
