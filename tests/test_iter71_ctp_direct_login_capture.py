"""Offline tests for direct-only successful-login callback capture."""

import gc
import threading
import weakref
from types import SimpleNamespace

import pytest

import bt_api_ctp.ctp.client as client_module
from bt_api_ctp.ctp.client import CtpExecutionGateError, TraderClient, _TraderSpi


def _client():
    return TraderClient("tcp://offline.invalid:1", "broker", "investor", "fixture")


def _login(client, field):
    with client._query_state_lock:
        client._login_state = "logging_in"
        client._login_request_id = 1
        client._login_connection_generation = client._connection_generation
    _TraderSpi(client, None).OnRspUserLogin(field, SimpleNamespace(ErrorID=0, ErrorMsg=""), 1, True)


def _field():
    return SimpleNamespace(
        BrokerID="broker",
        UserID="investor",
        TradingDay="20261120",
        FrontID=7,
        SessionID=19,
        MaxOrderRef="1",
    )


def _install(client):
    owner = SimpleNamespace(owner_intent_id="synthetic-owner")
    sink = SimpleNamespace(append=lambda _record: None, poison_ingress=lambda *_a, **_kw: None)
    client.install_callback_ingress_sink(owner, sink, lambda *_a, **_kw: None, lambda *_a: None)


def test_capture_then_seal_before_direct_dispatch(monkeypatch):
    client = _client()
    seen, errors = [], []
    token = client._register_direct_login_capture(on_login=seen.append)
    entered, release = threading.Event(), threading.Event()

    def pause(*_args, **_kwargs):
        entered.set()
        assert release.wait(3)

    monkeypatch.setattr(client_module._logger, "info", pause)
    field = _field()

    def dispatch():
        try:
            _login(client, field)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=dispatch, daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        status = client._seal_direct_login_capture(token)
        assert status.pending == 1 and not status.complete
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors and seen == [field]
    assert client._direct_login_capture_status(token).complete


def test_logger_failure_retains_callback_field_and_source(monkeypatch):
    client = _client()
    field = _field()
    callback = lambda _value: None
    token = client._register_direct_login_capture(on_login=callback)

    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic logger failure")

    monkeypatch.setattr(client_module._logger, "info", fail)
    with pytest.raises(RuntimeError, match="synthetic logger failure"):
        _login(client, field)
    status = client._seal_direct_login_capture(token)
    assert status.failed == 1 and not status.complete
    captured_callback, captured_field, source = next(
        iter(client._direct_login_capture_registration.failed.values())
    )
    assert captured_callback is callback and captured_field is field
    assert source.client is client and source.spi._c is client


def test_direct_registration_excludes_managed_installation():
    client = _client()
    token = client._register_direct_login_capture(on_login=lambda _value: None)
    with pytest.raises(CtpExecutionGateError):
        _install(client)
    assert client._callback_ingress is None
    assert client._seal_direct_login_capture(token).complete
    with pytest.raises(CtpExecutionGateError):
        _install(client)


def test_existing_managed_ingress_excludes_direct_registration():
    client = _client()
    # A sentinel is sufficient to exercise the same-lock exclusion without
    # installing a class-wide managed dispatcher or touching native code.
    with client._query_state_lock:
        ingress = object()
        client._callback_ingress = ingress
    with pytest.raises(RuntimeError, match="capture_slot_unavailable"):
        client._register_direct_login_capture(on_login=lambda _value: None)
    assert client._callback_ingress is ingress and client.on_login is None


def test_unselected_direct_login_callback_is_unchanged():
    client = _client()
    seen = []
    field = _field()
    client.on_login = seen.append
    _login(client, field)
    assert seen == [field]


def test_callback_control_exception_retains_exact_source_and_owner():
    class LoginField:
        BrokerID = "broker"
        UserID = "investor"
        TradingDay = "20261120"
        FrontID = 7
        SessionID = 19
        MaxOrderRef = "1"

    client, field = _client(), LoginField()

    def interrupt(_field):
        raise KeyboardInterrupt()

    token = client._register_direct_login_capture(on_login=interrupt)
    with pytest.raises(KeyboardInterrupt):
        _login(client, field)
    status = client._seal_direct_login_capture(token)
    assert status.failed == 1 and not status.complete
    registration = client._direct_login_capture_registration
    callback, held_field, source = next(iter(registration.failed.values()))
    assert callback is interrupt and held_field is field
    assert source.client is client and source.spi._c is client
    assert source.native_api is source.spi._native_api
    assert source.connection_generation == client._connection_generation
    assert source.login_observation is client._login_identity_observation
    client_ref, field_ref, registration_ref = (
        weakref.ref(client),
        weakref.ref(field),
        weakref.ref(registration),
    )
    del client, field, registration, token, held_field, source
    gc.collect()
    try:
        assert client_ref() is not None and field_ref() is not None
        assert registration_ref() in client_module._DIRECT_LOGIN_CAPTURE_CUSTODY
    finally:
        with client_module._DIRECT_LOGIN_CAPTURE_CUSTODY_LOCK:
            client_module._DIRECT_LOGIN_CAPTURE_CUSTODY.discard(registration_ref())


def test_slot_conflict_retains_original_callback_and_field():
    client, field = _client(), _field()
    original, replaced = [], []
    callback, replacement = original.append, replaced.append
    token = client._register_direct_login_capture(on_login=callback)
    client.on_login = replacement
    _login(client, field)
    status = client._seal_direct_login_capture(token)
    assert status.conflict and status.failed == 1 and not status.complete
    held_callback, held_field, source = next(
        iter(client._direct_login_capture_registration.failed.values())
    )
    assert held_callback is callback and held_field is field and source.client is client
    assert client.on_login is replacement and original == replaced == []


def test_callback_reentrant_seal_is_nonblocking():
    client, seen = _client(), []

    def callback(_field):
        seen.append(client._seal_direct_login_capture(token))

    token = client._register_direct_login_capture(on_login=callback)
    _login(client, _field())
    assert seen[0].pending == 1 and not seen[0].complete
    assert client._direct_login_capture_status(token).complete


def test_both_modes_preserve_falsey_login_callback():
    class Callback:
        def __init__(self):
            self.count = 0

        def __bool__(self):
            return False

        def __call__(self, _field):
            self.count += 1

    for registered in (False, True):
        client, callback = _client(), Callback()
        if registered:
            token = client._register_direct_login_capture(on_login=callback)
        else:
            client.on_login = callback
        _login(client, _field())
        assert callback.count == 1
        if registered:
            assert client._seal_direct_login_capture(token).complete


def test_login_and_error_capture_are_independent():
    client = _client()
    seen = []
    login = client._register_direct_login_capture(on_login=seen.append)
    error = client._register_error_capture(on_error=lambda _info: None)
    field = _field()
    _login(client, field)
    assert seen == [field]
    assert client._seal_direct_login_capture(login).complete
    assert client._seal_error_capture(error).complete


def test_managed_install_and_login_registration_are_atomic(monkeypatch):
    from bt_api_ctp.ctp import callback_ingress

    monkeypatch.setattr(
        callback_ingress, "install_trader_spi_callback_dispatch", lambda *_args: None
    )
    client = _client()
    barrier = threading.Barrier(3)
    outcomes = []

    def register():
        barrier.wait(timeout=3)
        try:
            result = client._register_direct_login_capture(on_login=lambda _field: None)
        except RuntimeError:
            outcomes.append("register-rejected")
        else:
            outcomes.append(("registered", result))

    def install():
        barrier.wait(timeout=3)
        try:
            _install(client)
        except CtpExecutionGateError:
            outcomes.append("install-rejected")
        else:
            outcomes.append("installed")

    threads = [threading.Thread(target=register), threading.Thread(target=install)]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=3)
    for thread in threads:
        thread.join(3)
    assert all(not thread.is_alive() for thread in threads)
    if "installed" in outcomes:
        assert "register-rejected" in outcomes
        assert client._callback_ingress is not None and client.on_login is None
    else:
        assert "install-rejected" in outcomes
        token = next(
            item[1] for item in outcomes if isinstance(item, tuple) and item[0] == "registered"
        )
        assert client._callback_ingress is None
        assert client._seal_direct_login_capture(token).complete


def test_unexpected_ingress_after_capture_is_retained_not_transferred(monkeypatch):
    client, field = _client(), _field()
    seen = []
    token = client._register_direct_login_capture(on_login=seen.append)
    ingress = SimpleNamespace(native_call_refs=0, callback_refs=0, pending_login_callback=None)

    def change(*_args, **_kwargs):
        with client._query_state_lock:
            client._callback_ingress = ingress

    monkeypatch.setattr(client_module._logger, "info", change)
    with pytest.raises(RuntimeError, match="capture_ingress_changed"):
        _login(client, field)
    status = client._seal_direct_login_capture(token)
    assert status.conflict and status.failed == 1 and not status.complete
    assert ingress.pending_login_callback is None and seen == []
    assert next(iter(client._direct_login_capture_registration.failed.values()))[1] is field


def test_slot_replacement_after_seal_keeps_custody_on_return(monkeypatch):
    client, field = _client(), _field()
    entered, release = threading.Event(), threading.Event()
    seen = []
    token = client._register_direct_login_capture(on_login=seen.append)
    registration = client._direct_login_capture_registration

    def pause(*_args, **_kwargs):
        entered.set()
        assert release.wait(3)

    monkeypatch.setattr(client_module._logger, "info", pause)
    errors = []

    def run():
        try:
            _login(client, field)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        assert client._seal_direct_login_capture(token).pending == 1
        replacement = lambda _field: None
        client.on_login = replacement
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors and seen == [field]
    assert registration in client_module._DIRECT_LOGIN_CAPTURE_CUSTODY
    status = client._direct_login_capture_status(token)
    assert (
        status.conflict
        and status.failed == 1
        and not status.complete
        and client.on_login is replacement
    )
    assert next(iter(registration.failed.values()))[1] is field


def test_login_capture_tokens_bind_exact_client():
    first, second = _client(), _client()
    first_token = first._register_direct_login_capture(on_login=lambda _value: None)
    second_token = second._register_direct_login_capture(on_login=lambda _value: None)
    assert type(first_token) is object and first_token is not second_token
    with pytest.raises(ValueError, match="registration_invalid"):
        first._seal_direct_login_capture(second_token)
    assert first._seal_direct_login_capture(first_token).complete
    assert second._seal_direct_login_capture(second_token).complete


def test_source_generation_change_after_capture_retains_original_unknown(monkeypatch):
    client, field = _client(), _field()
    seen = []
    original = seen.append
    token = client._register_direct_login_capture(on_login=original)

    def change(*_args, **_kwargs):
        with client._query_state_lock:
            client._connection_generation += 1

    monkeypatch.setattr(client_module._logger, "info", change)
    _login(client, field)
    assert seen == [field]
    status = client._seal_direct_login_capture(token)
    assert status.conflict and status.failed == 1 and not status.complete
    callback, held_field, source = next(
        iter(client._direct_login_capture_registration.failed.values())
    )
    assert callback is original and held_field is field
    assert source.connection_generation + 1 == client._connection_generation
