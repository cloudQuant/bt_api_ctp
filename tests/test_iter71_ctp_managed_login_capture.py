"""Managed login capture through real dispatcher and an entirely fake API."""

import copy
import gc
import importlib.util
import threading
import weakref
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

import bt_api_ctp.ctp.client as client_module
from bt_api_ctp.ctp.client import TraderClient

_spec = importlib.util.spec_from_file_location(
    "ctp_ingress_fake_fixture", Path(__file__).with_name("test_ctp_callback_ingress_client.py")
)
fixture = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fixture)


def _setup(monkeypatch, callback, *, binder=None):
    factory = fixture._FakeTraderApiFactory
    factory.instances = []
    factory.block_join = False
    factory.register_spi_exception = None
    factory.init_exception = None
    monkeypatch.setattr(client_module, "_check_native_module", lambda: None)
    monkeypatch.setattr(client_module, "_flow_dir", lambda _name: "fake-flow")
    monkeypatch.setattr(client_module, "_register_ctp_native_api", lambda _api: None)
    monkeypatch.setattr(client_module, "CThostFtdcTraderApi", factory)
    saved = {}

    def fake_login(api, field, request_id):
        response = SimpleNamespace(
            BrokerID=field.BrokerID,
            UserID=field.UserID,
            TradingDay="20260926",
            FrontID=7,
            SessionID=19,
            MaxOrderRef="17",
        )
        saved["field"] = response
        api.spi.OnRspUserLogin(response, SimpleNamespace(ErrorID=0, ErrorMsg=""), request_id, True)
        return 0

    monkeypatch.setattr(fixture._FakeTraderApi, "ReqUserLogin", fake_login)
    client = TraderClient("tcp://offline.invalid:1", "9999", "investor-1", "fixture")
    owner, sink = fixture._OwnerIntent(), fixture._Sink()
    client.install_callback_ingress_sink(
        owner,
        sink,
        binder or fixture._session_binder,
        lambda verified, binding: binding if verified is owner else None,
    )
    token = client._register_managed_login_capture(owner, on_login=callback)
    return client, owner, token, saved


def test_sealed_after_capture_still_transfers_and_delivers(monkeypatch):
    entered, resume = threading.Event(), threading.Event()
    seen, errors = [], []
    client, _owner, token, saved = _setup(monkeypatch, seen.append)

    def pause(message, *_args, **_kwargs):
        if message.startswith("CTP trader login ok"):
            entered.set()
            assert resume.wait(3)

    monkeypatch.setattr(client_module._logger, "info", pause)

    def start():
        try:
            client.start(block=False, join_observer=False)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=start, daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        status = client._seal_managed_login_capture(token)
        assert status.pending == 1 and not status.complete
    finally:
        resume.set()
        thread.join(3)
    try:
        assert not thread.is_alive() and not errors
        assert seen == [saved["field"]]
        assert client._managed_login_capture_status(token).complete
    finally:
        client.stop()


def test_binder_failure_retains_exact_callback_and_field(monkeypatch):
    seen = []
    callback = seen.append

    def binder(*_args, **_kwargs):
        raise RuntimeError("synthetic binder failure")

    client, _owner, token, saved = _setup(monkeypatch, callback, binder=binder)
    try:
        client.start(block=False, join_observer=False)
        status = client._seal_managed_login_capture(token)
        assert status.failed == 1 and not status.complete
        held = next(iter(client._managed_login_capture_registration.failed.values()))
        assert held[0] is callback and held[1] is saved["field"]
        source = held[2]
        assert source.client is client and source.owner is _owner
        assert (
            source.ingress is client._callback_ingress
            and source.spi is fixture._FakeTraderApiFactory.instances[-1].spi
        )
        assert source.native_api is fixture._FakeTraderApiFactory.instances[-1]
        assert seen == [] and client._callback_ingress.poisoned
    finally:
        client.stop()


def test_existing_pending_slot_is_not_overwritten_or_dispatched(monkeypatch):
    seen, foreign = [], []
    client, _owner, token, saved = _setup(monkeypatch, seen.append)
    foreign_item = (foreign.append, object())

    def occupy(message, *_args, **_kwargs):
        if message.startswith("CTP trader login ok"):
            with client._query_state_lock:
                client._callback_ingress.pending_login_callback = foreign_item

    monkeypatch.setattr(client_module._logger, "info", occupy)
    try:
        client.start(block=False, join_observer=False)
        status = client._seal_managed_login_capture(token)
        assert status.failed == 1 and not status.complete
        assert client._callback_ingress.pending_login_callback is foreign_item
        assert seen == foreign == []
        assert (
            next(iter(client._managed_login_capture_registration.failed.values()))[1]
            is saved["field"]
        )
    finally:
        client.stop()


def test_poison_after_capture_before_transfer_retains_field(monkeypatch):
    seen = []
    client, _owner, token, saved = _setup(monkeypatch, seen.append)

    def poison(message, *_args, **_kwargs):
        if message.startswith("CTP trader login ok"):
            with client._query_state_lock:
                client._poison_callback_ingress_locked("owner_stop")

    monkeypatch.setattr(client_module._logger, "info", poison)
    try:
        client.start(block=False, join_observer=False)
        status = client._seal_managed_login_capture(token)
        assert status.conflict and status.failed == 1 and not status.complete
        assert (
            next(iter(client._managed_login_capture_registration.failed.values()))[1]
            is saved["field"]
        )
        assert seen == [] and client._callback_ingress.pending_login_callback is None
    finally:
        client.stop()


def test_callback_baseexception_preserves_original_capture(monkeypatch):
    def fail(_field):
        raise KeyboardInterrupt()

    client, _owner, token, saved = _setup(monkeypatch, fail)
    try:
        client.start(block=False, join_observer=False)
        status = client._seal_managed_login_capture(token)
        assert status.failed == 1 and not status.complete
        assert (
            next(iter(client._managed_login_capture_registration.failed.values()))[1]
            is saved["field"]
        )
        assert client._callback_ingress.poisoned
    finally:
        client.stop()


def test_source_change_before_transfer_is_unknown(monkeypatch):
    seen = []
    client, _owner, token, saved = _setup(monkeypatch, seen.append)

    def change(message, *_args, **_kwargs):
        if message.startswith("CTP trader login ok"):
            with client._query_state_lock:
                client._connection_generation += 1

    monkeypatch.setattr(client_module._logger, "info", change)
    try:
        client.start(block=False, join_observer=False)
        status = client._seal_managed_login_capture(token)
        assert status.conflict and status.failed == 1 and not status.complete
        assert (
            next(iter(client._managed_login_capture_registration.failed.values()))[1]
            is saved["field"]
        )
        assert seen == [] and client._callback_ingress.pending_login_callback is None
    finally:
        client.stop()


def test_reentrant_binder_slot_change_cannot_consume_or_deliver(monkeypatch):
    seen = []
    reference = {}

    def binder(owner, **kwargs):
        client = reference["client"]
        client.on_login = reference["replacement"]
        return fixture._session_binder(owner, **kwargs)

    client, _owner, token, saved = _setup(monkeypatch, seen.append, binder=binder)
    reference.update(client=client, replacement=lambda _field: None)
    try:
        client.start(block=False, join_observer=False)
        status = client._seal_managed_login_capture(token)
        assert status.conflict and status.failed == 1 and not status.complete
        assert (
            next(iter(client._managed_login_capture_registration.failed.values()))[1]
            is saved["field"]
        )
        assert client._callback_ingress.pending_login_callback[1] is saved["field"]
        assert seen == [] and client.on_login is reference["replacement"]
    finally:
        client.stop()


def test_callback_can_reenter_seal_without_waiting_for_itself(monkeypatch):
    seen = []
    reference = {}

    def callback(field):
        seen.append((field, reference["client"]._seal_managed_login_capture(reference["token"])))

    client, _owner, token, saved = _setup(monkeypatch, callback)
    reference.update(client=client, token=token)
    try:
        client.start(block=False, join_observer=False)
        assert len(seen) == 1 and seen[0][0] is saved["field"]
        assert seen[0][1].pending == 1 and not seen[0][1].complete
        assert client._managed_login_capture_status(token).complete
    finally:
        client.stop()


def test_append_ack_failure_before_local_capture_never_reports_complete(monkeypatch):
    class Sink(fixture._Sink):
        def append(self, record):
            ack = super().append(record)
            if record.callback_name == "OnRspUserLogin":
                return fixture.CtpTraderCallbackIngressAckV2(
                    owner_id=record.owner_intent_id,
                    sequence=record.source_sequence,
                    digest=record.canonical_sha256,
                    commit_state="COMMITTED",
                    high_watermark=record.source_sequence + 1,
                )
            return ack

    seen = []
    client, _owner, token, _saved = _setup(monkeypatch, seen.append)
    with client._query_state_lock:
        sink = Sink()
        client._callback_ingress.append_sink = sink
        client._callback_ingress.poison_sink = sink.poison_ingress
    try:
        client.start(block=False, join_observer=False)
        status = client._seal_managed_login_capture(token)
        assert status.conflict and status.captured == 0 and not status.complete
        assert seen == [] and client._callback_ingress.poisoned
    finally:
        client.stop()


def test_binder_replaces_pending_slot_without_losing_original(monkeypatch):
    seen, foreign = [], []
    context = {}
    foreign_item = (foreign.append, object())

    def binder(owner, **kwargs):
        client = context["client"]
        client._callback_ingress.pending_login_callback = foreign_item
        return fixture._session_binder(owner, **kwargs)

    client, _owner, token, saved = _setup(monkeypatch, seen.append, binder=binder)
    context["client"] = client
    try:
        client.start(block=False, join_observer=False)
        status = client._seal_managed_login_capture(token)
        assert status.conflict and status.failed == 1 and not status.complete
        assert client._callback_ingress.pending_login_callback is foreign_item
        assert (
            next(iter(client._managed_login_capture_registration.failed.values()))[1]
            is saved["field"]
        )
        assert seen == foreign == []
    finally:
        client.stop()


def test_binder_source_change_does_not_publish_captured_login(monkeypatch):
    seen, context = [], {}

    def binder(owner, **kwargs):
        context["client"]._connection_generation += 1
        return fixture._session_binder(owner, **kwargs)

    client, _owner, token, saved = _setup(monkeypatch, seen.append, binder=binder)
    context["client"] = client
    try:
        client.start(block=False, join_observer=False)
        status = client._seal_managed_login_capture(token)
        assert status.conflict and status.failed == 1 and not status.complete
        assert (
            next(iter(client._managed_login_capture_registration.failed.values()))[1]
            is saved["field"]
        )
        assert seen == []
    finally:
        client.stop()


def test_failed_capture_keeps_client_and_source_in_process_custody(monkeypatch):
    def binder(*_args, **_kwargs):
        raise RuntimeError("synthetic binder failure")

    client, _owner, token, saved = _setup(monkeypatch, lambda _field: None, binder=binder)
    client.start(block=False, join_observer=False)
    assert not client._seal_managed_login_capture(token).complete
    registration = client._managed_login_capture_registration
    source = next(iter(registration.failed.values()))[2]
    assert source.client is client and source.ingress is client._callback_ingress
    client.stop()
    client_ref, registration_ref, source_ref = (
        weakref.ref(client),
        weakref.ref(registration),
        weakref.ref(source),
    )
    fixture._FakeTraderApiFactory.instances = []
    del client, registration, source, token, _owner, saved
    gc.collect()
    try:
        assert (
            client_ref() is not None and registration_ref() is not None and source_ref() is not None
        )
        assert registration_ref() in client_module._MANAGED_LOGIN_CAPTURE_CUSTODY
    finally:
        with client_module._MANAGED_LOGIN_CAPTURE_CUSTODY_LOCK:
            client_module._MANAGED_LOGIN_CAPTURE_CUSTODY.discard(registration_ref())


def test_wrong_owner_and_preexisting_direct_capture_are_rejected():
    client = TraderClient("tcp://offline.invalid:1", "9999", "investor-1", "fixture")
    with pytest.raises(RuntimeError, match="capture_slot_unavailable"):
        client._register_managed_login_capture(object(), on_login=lambda _field: None)
    direct = client._register_direct_login_capture(on_login=lambda _field: None)
    with pytest.raises(RuntimeError, match="capture_slot_unavailable"):
        client._register_managed_login_capture(object(), on_login=lambda _field: None)
    assert client._seal_direct_login_capture(direct).complete


def test_binder_replaces_source_tag_object_without_publishing(monkeypatch):
    seen, context = [], {}

    def binder(owner, **kwargs):
        context["client"]._callback_ingress.current_source_tags_object = object()
        return fixture._session_binder(owner, **kwargs)

    client, _owner, token, saved = _setup(monkeypatch, seen.append, binder=binder)
    context["client"] = client
    try:
        client.start(block=False, join_observer=False)
        status = client._seal_managed_login_capture(token)
        assert status.conflict and status.failed == 1 and not status.complete
        assert (
            next(iter(client._managed_login_capture_registration.failed.values()))[1]
            is saved["field"]
        )
        assert seen == []
    finally:
        client.stop()


def test_seal_after_dispatch_acceptance_before_local_capture_is_unknown(monkeypatch):
    seen, errors = [], []
    client, _owner, token, saved = _setup(monkeypatch, seen.append)
    entered, resume = threading.Event(), threading.Event()
    original = client._managed_login_dispatch_scope

    @contextmanager
    def pause(state, spi, callback_name):
        if callback_name == "OnRspUserLogin":
            entered.set()
            assert resume.wait(3)
        with original(state, spi, callback_name) as scope:
            yield scope

    monkeypatch.setattr(client, "_managed_login_dispatch_scope", pause)

    def start():
        try:
            client.start(block=False, join_observer=False)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=start, daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        assert client._callback_ingress.login_bind_pending
        status = client._seal_managed_login_capture(token)
        assert not status.complete and status.conflict
        assert (
            client._managed_login_capture_registration
            in client_module._MANAGED_LOGIN_CAPTURE_CUSTODY
        )
    finally:
        resume.set()
        thread.join(3)
    try:
        assert not thread.is_alive() and not errors and seen == []
        status = client._managed_login_capture_status(token)
        assert status.conflict and status.failed == 1 and not status.complete
        assert (
            next(iter(client._managed_login_capture_registration.failed.values()))[1]
            is saved["field"]
        )
    finally:
        client.stop()


def test_pending_slot_replaced_during_callback_is_retained_unknown(monkeypatch):
    context, seen, foreign = {}, [], []
    foreign_item = (foreign.append, object())

    def callback(field):
        seen.append(field)
        status = context["client"]._seal_managed_login_capture(context["token"])
        assert status.pending == 1
        with context["client"]._query_state_lock:
            context["client"]._callback_ingress.pending_login_callback = foreign_item

    client, _owner, token, saved = _setup(monkeypatch, callback)
    context.update(client=client, token=token)
    registration = client._managed_login_capture_registration
    try:
        client.start(block=False, join_observer=False)
        assert seen == [saved["field"]] and foreign == []
        assert registration in client_module._MANAGED_LOGIN_CAPTURE_CUSTODY
        assert next(iter(registration.failed.values()))[1] is saved["field"]
        status = client._managed_login_capture_status(token)
        assert status.conflict and status.failed == 1 and not status.complete
        assert client._callback_ingress.pending_login_callback is foreign_item
    finally:
        client.stop()


def test_replaced_ingress_does_not_mutate_foreign_owner_state(monkeypatch):
    seen = []
    client, _owner, token, saved = _setup(monkeypatch, seen.append)
    original = client._callback_ingress
    foreign = copy.copy(original)
    foreign.callback_refs = 7
    foreign.poisoned = False

    def replace(message, *_args, **_kwargs):
        if message.startswith("CTP trader login ok"):
            with client._query_state_lock:
                client._callback_ingress = foreign

    monkeypatch.setattr(client_module._logger, "info", replace)
    try:
        client.start(block=False, join_observer=False)
        assert foreign.callback_refs == 7 and not foreign.poisoned
        assert original.callback_refs == 0
        status = client._seal_managed_login_capture(token)
        assert status.conflict and status.failed == 1 and not status.complete
        assert (
            next(iter(client._managed_login_capture_registration.failed.values()))[1]
            is saved["field"]
        )
        assert seen == []
    finally:
        client.stop()
