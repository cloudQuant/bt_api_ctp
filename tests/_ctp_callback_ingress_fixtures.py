"""Fake-only integration tests for TraderClient's durable callback owner seam."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from types import SimpleNamespace

import bt_api_ctp.ctp.client as client_module
from bt_api_ctp.ctp.callback_ingress import (
    CALLBACK_SPECS,
    SAFE_FIELD_KINDS,
    CtpTraderCallbackIngressAckV2,
)
from bt_api_ctp.ctp.client import TraderClient


class _OwnerIntent:
    owner_intent_id = "owner-intent-1"


class _Sink:
    def __init__(self):
        self.records = []
        self.poisons = []

    def append(self, record):
        self.records.append(record)
        return CtpTraderCallbackIngressAckV2(
            owner_id=record.owner_intent_id,
            sequence=record.source_sequence,
            digest=record.canonical_sha256,
            commit_state="COMMITTED",
            high_watermark=record.source_sequence,
        )

    def poison_ingress(self, owner, code, *, source_tags=None, last_sequence=None):
        self.poisons.append((owner, code, source_tags, last_sequence))

        class CtpTraderCallbackIngressPoisonAckV2:
            def __init__(self):
                self.owner_intent_id = owner.owner_intent_id
                self.durable_state = "POISONED"
                self.last_source_sequence = last_sequence
                self.poison_code = code
                self.committed = True

        return CtpTraderCallbackIngressPoisonAckV2()


def _typed(name, **values):
    cls = type(name, (), {})
    obj = cls()
    for key, value in values.items():
        setattr(obj, key, value)
    return obj


class _FakeTraderApi:
    def __init__(self):
        self.spi = None
        self.calls = []
        self.register_spi_exception = None
        self.init_exception = None
        self.order_insert_exception = None
        self.join_started = threading.Event()
        self.join_release = threading.Event()
        self.join_release.set()
        self.order_insert_result = 0
        self.order_action_result = 0
        self.query_result = 0
        self.query_callbacks = {}
        self.callback_during_insert = None
        self.block_insert = False
        self.insert_entered = threading.Event()
        self.insert_release = threading.Event()
        self.insert_release.set()
        self.release_completed = threading.Event()

    def RegisterSpi(self, spi):
        if spi is not None and self.register_spi_exception is not None:
            raise self.register_spi_exception
        self.spi = spi

    def SubscribePrivateTopic(self, _topic):
        return None

    def SubscribePublicTopic(self, _topic):
        return None

    def RegisterFront(self, _front):
        return None

    def Init(self):
        if self.init_exception is not None:
            raise self.init_exception
        self.spi.OnFrontConnected()

    def Join(self):
        self.join_started.set()
        self.join_release.wait(2)
        return 0

    def Release(self):
        self.calls.append(("Release",))
        self.release_completed.set()

    def ReqAuthenticate(self, field, request_id):
        self.calls.append(("ReqAuthenticate", request_id))
        response = SimpleNamespace(BrokerID=field.BrokerID, UserID=field.UserID)
        info = SimpleNamespace(ErrorID=0, ErrorMsg="")
        self.spi.OnRspAuthenticate(response, info, request_id, True)
        return 0

    def ReqUserLogin(self, field, request_id):
        self.calls.append(("ReqUserLogin", request_id))
        response = SimpleNamespace(
            BrokerID=field.BrokerID,
            UserID=field.UserID,
            TradingDay="20260926",
            FrontID=7,
            SessionID=19,
            MaxOrderRef="17",
        )
        info = SimpleNamespace(ErrorID=0, ErrorMsg="")
        self.spi.OnRspUserLogin(response, info, request_id, True)
        return 0

    def ReqOrderInsert(self, field, request_id):
        self.calls.append(("ReqOrderInsert", field, request_id))
        if self.order_insert_exception is not None:
            raise self.order_insert_exception
        if self.block_insert:
            self.insert_entered.set()
            self.insert_release.wait(2)
        if self.callback_during_insert == "same_thread":
            self.spi.OnFrontDisconnected(1001)
        elif self.callback_during_insert == "cross_thread":
            finished = threading.Event()

            def callback():
                self.spi.OnFrontDisconnected(1001)
                finished.set()

            thread = threading.Thread(target=callback)
            thread.start()
            thread.join(2)
            if thread.is_alive() or not finished.is_set():
                raise AssertionError("native request held an SDK lock across callback wait")
        return self.order_insert_result

    def ReqOrderAction(self, field, request_id):
        self.calls.append(("ReqOrderAction", field, request_id))
        return self.order_action_result

    def ReqQryTradingAccount(self, field, request_id):
        self.calls.append(("ReqQryTradingAccount", field, request_id))
        return self.query_result

    def ReqQryProduct(self, field, request_id):
        self.calls.append(("ReqQryProduct", field, request_id))
        callback = self.query_callbacks.get("ReqQryProduct")
        if callback is not None:
            callback(field, request_id)
        return self.query_result

    def ReqQryInstrument(self, field, request_id):
        self.calls.append(("ReqQryInstrument", field, request_id))
        callback = self.query_callbacks.get("ReqQryInstrument")
        if callback is not None:
            callback(field, request_id)
        return self.query_result

    def ReqQryDepthMarketData(self, field, request_id):
        self.calls.append(("ReqQryDepthMarketData", field, request_id))
        callback = self.query_callbacks.get("ReqQryDepthMarketData")
        if callback is not None:
            callback(field, request_id)
        return self.query_result


class _FakeTraderApiFactory:
    instances = []
    block_join = False
    register_spi_exception = None
    init_exception = None

    @classmethod
    def CreateFtdcTraderApi(cls, _flow_path):
        api = _FakeTraderApi()
        if cls.block_join:
            api.join_release.clear()
        api.register_spi_exception = cls.register_spi_exception
        api.init_exception = cls.init_exception
        cls.instances.append(api)
        return api


def _session_binder(owner, *, observation, source_tags, high_watermark):
    return _typed(
        "CtpCallbackSessionBindingV1",
        owner_intent_id=owner.owner_intent_id,
        account_key="account-key-1",
        scope_key="scope-key-1",
        trading_day=observation.trading_day,
        session_generation_id="session-generation-1",
        dispatch_front_id=7,
        dispatch_session_id=19,
        source_instance_id=source_tags.source_instance_id,
        native_client_epoch=source_tags.native_client_epoch,
        native_api_source_id=source_tags.native_api_source_id,
        native_spi_source_id=source_tags.native_spi_source_id,
        native_api_generation=source_tags.native_api_generation,
        source_connection_generation=source_tags.connection_generation,
        connection_generation=observation.connection_generation,
        source_high_watermark=high_watermark,
        session_binding_sha256="a" * 64,
    )


def _new_active_client(
    monkeypatch,
    *,
    sink=None,
    expect_active=True,
    block_join=False,
    front="tcp://fake",
):
    _FakeTraderApiFactory.instances = []
    _FakeTraderApiFactory.block_join = block_join
    _FakeTraderApiFactory.register_spi_exception = None
    _FakeTraderApiFactory.init_exception = None
    monkeypatch.setattr(client_module, "_check_native_module", lambda: None)
    monkeypatch.setattr(client_module, "_flow_dir", lambda _name: "fake-flow")
    monkeypatch.setattr(client_module, "_register_ctp_native_api", lambda _api: None)
    monkeypatch.setattr(client_module, "CThostFtdcTraderApi", _FakeTraderApiFactory)

    client = TraderClient(front, "9999", "investor-1", "not-a-real-secret")
    sink = sink or _Sink()
    owner = _OwnerIntent()
    exposure = []
    client.on_login = lambda _field: exposure.append(
        (
            len(sink.records),
            client._callback_ingress.phase,
            client._callback_ingress.active_session is not None,
        )
    )
    client.install_callback_ingress_sink(
        owner,
        sink,
        _session_binder,
        lambda verified_owner, binding: binding if verified_owner is owner else None,
    )
    client.start()
    assert _FakeTraderApiFactory.instances
    api = _FakeTraderApiFactory.instances[-1]
    assert api.join_started.wait(1)
    assert client._callback_ingress is not None
    if expect_active:
        assert client._callback_ingress.phase == "ACTIVE", (
            client._callback_ingress.poison_reason,
            [record.callback_name for record in sink.records],
            sink.poisons,
        )
        assert [record.callback_name for record in sink.records] == [
            "OnFrontConnected",
            "OnRspAuthenticate",
            "OnRspUserLogin",
        ]
        assert client._callback_ingress.active_session.source_high_watermark == 3
    client._test_login_exposure = exposure
    return client, api, sink, owner


def _request_payload(**changes):
    values = {
        "BrokerID": "9999",
        "InvestorID": "investor-1",
        "UserID": "investor-1",
        "InstrumentID": "rb2610",
        "OrderRef": "000000000017",
        "Direction": "0",
        "CombOffsetFlag": "0",
        "CombHedgeFlag": "1",
        "OrderPriceType": "2",
        "LimitPrice": "3512.5",
        "VolumeTotalOriginal": 1,
        "TimeCondition": "3",
        "ExchangeID": "SHFE",
    }
    values.update(changes)
    return values


def _binding(owner, session, payload, *, operation="SUBMIT", action_ref=None, request_id=41):
    payload_text = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    native_payload = dict(payload)
    if operation == "CANCEL":
        native_payload["OrderActionRef"] = action_ref
    native_payload_text = json.dumps(
        native_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    envelope = {
        "binding_type": "ctp_managed_native_call_binding.v2",
        "owner_intent_id": owner.owner_intent_id,
        "account_key": session.account_key,
        "scope_key": session.scope_key,
        "command_id": f"command-{operation.lower()}-{request_id}",
        "operation": operation,
        "trading_day": session.trading_day,
        "request_payload_json": payload_text,
        "request_payload_sha256": hashlib.sha256(payload_text.encode("utf-8")).hexdigest(),
        "native_request_payload_json": native_payload_text,
        "native_request_payload_sha256": hashlib.sha256(
            native_payload_text.encode("utf-8")
        ).hexdigest(),
        "reservation_managed_intent_id": "intent.order-1",
        "managed_action_id": "managed-action-1",
        "runtime_order_id": "bt-managed-v1:" + "b" * 64,
        "order_ref": payload["OrderRef"],
        "native_request_id": request_id,
        "native_action_ref": action_ref,
        "cancel_target_order_ref": payload["OrderRef"] if operation == "CANCEL" else None,
        "cancel_target_exchange_id": payload.get("ExchangeID") if operation == "CANCEL" else None,
        "cancel_target_order_sys_id": payload.get("OrderSysID") if operation == "CANCEL" else None,
        "cancel_target_front_id": payload.get("FrontID") if operation == "CANCEL" else None,
        "cancel_target_session_id": payload.get("SessionID") if operation == "CANCEL" else None,
        "session_binding_sha256": session.session_binding_sha256,
        "session_generation_id": session.session_generation_id,
        "dispatch_front_id": session.dispatch_front_id,
        "dispatch_session_id": session.dispatch_session_id,
        "writer_owner_id": "writer-1",
        "writer_fencing_token": 3,
        "expires_at_ns": time.time_ns() + 30_000_000_000,
    }

    class CtpManagedNativeCallBindingV2:
        def __init__(self):
            self.envelope = dict(envelope)

        def to_payload(self):
            return dict(self.envelope)

    return CtpManagedNativeCallBindingV2()


def _field(field_type, payload, **extras):
    field = field_type()
    for name, value in {**payload, **extras}.items():
        setattr(field, name, float(value) if name == "LimitPrice" else value)
    return field


class _FakeNativeQueryField:
    """Attribute-backed stand-in for one native request struct."""


def _query_callback_row(callback_name, **overrides):
    safe_fields = dict(CALLBACK_SPECS[callback_name].safe_fields_by_slot)[0]
    defaults = {"string": "", "char": "1", "integer": 0, "float": 0.0}
    values = {name: defaults[SAFE_FIELD_KINDS[name]] for name in safe_fields}
    values.update(overrides)
    return SimpleNamespace(**values)


def _query_callback_info(error_id=0):
    return SimpleNamespace(ErrorID=error_id, ErrorMsg="not captured by safe ingress")


def _install_query_field_fakes(monkeypatch):
    monkeypatch.setattr(client_module, "CThostFtdcQryProductField", _FakeNativeQueryField)
    monkeypatch.setattr(client_module, "CThostFtdcQryInstrumentField", _FakeNativeQueryField)
    monkeypatch.setattr(client_module, "CThostFtdcQryDepthMarketDataField", _FakeNativeQueryField)
