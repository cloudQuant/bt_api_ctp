"""Fake-only integration tests for TraderClient's durable callback owner seam."""

from __future__ import annotations

import hashlib
import json
import sys as _sys
import threading
import time
from pathlib import Path as _Path
from types import SimpleNamespace

import pytest

from bt_api_ctp.ctp.client import CtpExecutionGateError
from bt_api_ctp.ctp.ctp_structs_order import (
    CThostFtdcInputOrderActionField,
    CThostFtdcInputOrderField,
)

_TESTS_DIR = str(_Path(__file__).resolve().parent)
if _TESTS_DIR not in _sys.path:
    _sys.path.insert(0, _TESTS_DIR)

from _ctp_callback_ingress_fixtures import (  # noqa: E402
    _binding,
    _FakeNativeQueryField,
    _FakeTraderApi,
    _FakeTraderApiFactory,
    _field,
    _install_query_field_fakes,
    _new_active_client,
    _OwnerIntent,
    _query_callback_info,
    _query_callback_row,
    _request_payload,
    _session_binder,
    _Sink,
    _typed,
)

__all__ = [
    "_FakeNativeQueryField",
    "_FakeTraderApi",
    "_FakeTraderApiFactory",
    "_OwnerIntent",
    "_Sink",
    "_binding",
    "_field",
    "_install_query_field_fakes",
    "_new_active_client",
    "_query_callback_info",
    "_query_callback_row",
    "_request_payload",
    "_session_binder",
    "_typed",
]


def test_native_start_installs_owner_before_spi_and_acks_before_login_exposure(
    monkeypatch,
):
    client, api, sink, _owner = _new_active_client(monkeypatch)
    try:
        assert api.calls[:2] == [("ReqAuthenticate", 1), ("ReqUserLogin", 2)]
        assert client._callback_ingress.active_session.connection_generation == 1
        assert client._callback_ingress.active_session.source_connection_generation == 0
        assert client._callback_ingress.active_session.source_high_watermark == 3
        assert all(record.capture_complete for record in sink.records)
        assert client._test_login_exposure == [(3, "ACTIVE", True)]
    finally:
        client.stop()


def test_commission_query_native_stall_outlives_deadline_and_fences_session_work(
    monkeypatch,
):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    native_request_ids = []
    query_results = []
    query_errors = []
    deadline = time.monotonic() + 0.08
    observer = None

    def blocked_commission_query(_field, request_id):
        native_request_ids.append(request_id)
        entered.set()
        if not release.wait(2):
            raise AssertionError("test did not release the fake native request")
        return 0

    api.ReqQryInstrumentCommissionRate = blocked_commission_query
    client._query_interval = 0
    client._last_query_submitted_at = 0.0

    def run_blocked_query():
        try:
            query_results.append(
                client.query_instrument_commission_rate_result(
                    "rb2610",
                    "SHFE",
                    timeout=1,
                    deadline_monotonic=deadline,
                )
            )
        except BaseException as exc:
            query_errors.append(exc)

    query_thread = threading.Thread(target=run_blocked_query)
    try:
        query_thread.start()
        assert entered.wait(1)
        assert len(native_request_ids) == 1

        # The SDK's deadline cannot interrupt a synchronous native Req call.
        remaining = max(0.0, deadline - time.monotonic()) + 0.03
        assert release.wait(remaining) is False
        assert time.monotonic() > deadline
        assert query_thread.is_alive()
        with client._query_state_lock:
            assert client._callback_ingress.native_call_refs == 1
            assert client._native_request_inflight_refs == 1

        # Other threads can still read query state, while same-session native
        # work and a managed write lease remain fenced by the in-flight Req.
        visible = {}
        visible_done = threading.Event()

        def read_query_state():
            visible["counts"] = client.get_request_counts()
            with client._query_state_lock:
                visible["native_call_refs"] = client._callback_ingress.native_call_refs
            visible_done.set()

        observer = threading.Thread(target=read_query_state)
        observer.start()
        assert visible_done.wait(0.5)
        observer.join(timeout=1)
        assert not observer.is_alive()
        assert visible["counts"]["query_commission_rate"] == 1
        assert visible["native_call_refs"] == 1

        # The in-flight commission Req holds the session query slot, so a second
        # query waits within its own timeout and fails locally without a Req.
        core_result = client.query_instruments_result(
            timeout=0.5,
            deadline_monotonic=time.monotonic() + 1,
        )
        assert core_result.complete is False
        assert core_result.timed_out is True
        assert core_result.error_message == "query_slot_busy"
        assert core_result.completion_origin == "query_slot_busy"
        assert not any(call[0] == "ReqQryInstrument" for call in api.calls)

        binding = _binding(owner, client._callback_ingress.active_session, _request_payload())
        with pytest.raises(
            CtpExecutionGateError,
            match="ctp_managed_native_call_owner_unavailable",
        ):
            client.acquire_managed_native_call_lease(owner, binding)
        assert not any(call[0] == "ReqOrderInsert" for call in api.calls)

        release.set()
        query_thread.join(timeout=1)
        assert not query_thread.is_alive()
        assert query_errors == []
        assert len(query_results) == 1
        assert query_results[0].timed_out is True
        assert query_results[0].error_message == "query_deadline_exceeded"
        with client._query_state_lock:
            assert client._callback_ingress.native_call_refs == 0
            assert client._native_request_inflight_refs == 0
            # The accepted Req stays outstanding at the vendor after the deadline.
            assert client._query_native_inflight is not None
            assert client._query_native_inflight[0] == native_request_ids[0]

        # Its late terminal packet frees the slot but never reopens the result.
        api.spi.OnRspQryInstrumentCommissionRate(
            SimpleNamespace(InstrumentID="rb2610"), None, native_request_ids[0], True
        )
        with client._query_state_lock:
            assert client._query_native_inflight is None
        late = client.get_query_result(native_request_ids[0])
        assert late.timed_out is True
        assert late.records == ()
        assert late.late_callback_count == 1

        def complete_instrument_query(field, request_id):
            api.calls.append(("ReqQryInstrument", field, request_id))
            api.spi.OnRspQryInstrument(
                SimpleNamespace(InstrumentID="rb2610"), None, request_id, True
            )
            return 0

        def complete_commission_query(field, request_id):
            api.calls.append(("ReqQryInstrumentCommissionRate", field, request_id))
            api.spi.OnRspQryInstrumentCommissionRate(
                SimpleNamespace(InstrumentID=field.InstrumentID),
                None,
                request_id,
                True,
            )
            return 0

        api.ReqQryInstrument = complete_instrument_query
        api.ReqQryInstrumentCommissionRate = complete_commission_query
        recovered_core = client.query_instruments_result(
            timeout=0.5,
            deadline_monotonic=time.monotonic() + 1,
        )
        recovered_commission = client.query_instrument_commission_rate_result(
            "rb2610",
            "SHFE",
            timeout=0.5,
            deadline_monotonic=time.monotonic() + 1,
        )
        assert recovered_core.complete is True
        assert recovered_core.first["InstrumentID"] == "rb2610"
        assert recovered_commission.complete is True
        assert recovered_commission.first["InstrumentID"] == "rb2610"

        recovered_binding = _binding(
            owner,
            client._callback_ingress.active_session,
            _request_payload(),
            request_id=42,
        )
        assert client.acquire_managed_native_call_lease(owner, recovered_binding)
    finally:
        release.set()
        query_thread.join(timeout=2)
        if observer is not None:
            observer.join(timeout=1)
        client.stop()
        assert not query_thread.is_alive()
        assert observer is None or not observer.is_alive()


def test_store_binding_sends_detached_insert_and_consumes_one_lease(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        api.spi.OnHeartBeatWarning(1)
        assert client._callback_ingress.sequence == 4
        assert client._callback_ingress.active_session.source_high_watermark == 3
        payload = _request_payload()
        binding = _binding(owner, client._callback_ingress.active_session, payload)
        lease = client.acquire_managed_native_call_lease(owner, binding)
        field = _field(CThostFtdcInputOrderField, payload)

        assert client.submit_order_insert_with_lease(lease, field, 41) == 0
        calls = [call for call in api.calls if call[0] == "ReqOrderInsert"]
        assert len(calls) == 1
        _name, detached, request_id = calls[0]
        assert request_id == 41
        assert detached is not field
        assert {name: getattr(detached, name) for name in payload} == {
            **payload,
            "LimitPrice": 3512.5,
        }
        with pytest.raises(CtpExecutionGateError):
            client.submit_order_insert_with_lease(lease, field, 41)
    finally:
        client.stop()


def test_managed_native_lease_rejects_live_query_before_store_verifier(monkeypatch):
    client, _api, _sink, owner = _new_active_client(monkeypatch)
    accumulator = None
    try:
        payload = _request_payload()
        binding = _binding(owner, client._callback_ingress.active_session, payload)
        accumulator = client._new_query_accumulator("positions")
        verifier_calls = []
        client._callback_ingress.command_binding_verifier = lambda *_args: verifier_calls.append(
            True
        )

        with pytest.raises(
            CtpExecutionGateError,
            match="ctp_managed_native_call_owner_unavailable",
        ):
            client.acquire_managed_native_call_lease(owner, binding)

        assert verifier_calls == []
        assert not accumulator.sealed
    finally:
        if accumulator is not None:
            with client._query_state_lock:
                accumulator.sealed = True
                accumulator.event.set()
        client.stop()


def test_callback_between_lease_acquire_and_submit_fences_native_insert(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = _request_payload()
        binding = _binding(owner, client._callback_ingress.active_session, payload)
        state = client._callback_ingress
        lease = client.acquire_managed_native_call_lease(owner, binding)
        acquired_sequence = lease._source_sequence
        api.spi.OnHeartBeatWarning(1)
        assert state.sequence == acquired_sequence + 1

        field = _field(CThostFtdcInputOrderField, payload)
        with pytest.raises(
            CtpExecutionGateError,
            match="ctp_managed_native_call_source_sequence_changed",
        ):
            client.submit_order_insert_with_lease(lease, field, 41)

        assert not any(call[0] == "ReqOrderInsert" for call in api.calls)
        assert state.command_lease is None
        assert state.native_call_refs == 0
        assert client._native_request_inflight_refs == 0
        assert not client._managed_native_call_leases
        assert not state.poisoned
    finally:
        client.stop()


def test_new_query_is_rejected_while_managed_lease_is_active_and_sealed(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = _request_payload()
        binding = _binding(owner, client._callback_ingress.active_session, payload)
        lease = client.acquire_managed_native_call_lease(owner, binding)

        result = client.query_account_result(timeout=0)

        assert result.error_message == "query_submit_exception:CtpExecutionGateError"
        accumulator = client._query_history[result.request_id]
        assert accumulator.sealed
        assert accumulator.event.is_set()
        assert not any(call[0] == "ReqQryTradingAccount" for call in api.calls)
        assert client._callback_ingress.command_lease is lease
        assert client._callback_ingress.native_call_refs == 1

        field = _field(CThostFtdcInputOrderField, payload)
        assert client.submit_order_insert_with_lease(lease, field, 41) == 0
        assert any(call[0] == "ReqOrderInsert" for call in api.calls)
    finally:
        client.stop()


def test_synchronous_order_and_trade_callbacks_remain_allowed_during_insert(monkeypatch):
    client, api, sink, owner = _new_active_client(monkeypatch)
    try:
        payload = _request_payload()
        binding = _binding(owner, client._callback_ingress.active_session, payload)
        lease = client.acquire_managed_native_call_lease(owner, binding)
        state = client._callback_ingress
        callback_sequence = state.sequence
        delivered = []
        client.on_order = lambda value: delivered.append(("order", value))
        client.on_trade = lambda value: delivered.append(("trade", value))

        order = _typed(
            "Order",
            BrokerID="9999",
            InvestorID="investor-1",
            UserID="investor-1",
            InstrumentID="rb2610",
            ExchangeID="SHFE",
            OrderRef="000000000017",
            RequestID=41,
            TradingDay="20260926",
        )
        trade = _typed(
            "Trade",
            InstrumentID="rb2610",
            ExchangeID="SHFE",
            BrokerID="9999",
            InvestorID="investor-1",
            UserID="investor-1",
            TradeID="trade-1",
            OrderRef="000000000017",
            TradeDate="20260926",
            TradingDay="20260926",
            SequenceNo=1,
            Price=3512.5,
            Volume=1,
        )

        def req_order_insert(_field, request_id):
            assert request_id == 41
            assert state.command_lease is None
            assert state.native_call_refs == 1
            assert client._native_request_inflight_refs == 1
            api.spi.OnRtnOrder(order)
            api.spi.OnRtnTrade(trade)
            return 0

        api.ReqOrderInsert = req_order_insert
        field = _field(CThostFtdcInputOrderField, payload)
        assert client.submit_order_insert_with_lease(lease, field, 41) == 0

        assert delivered == [("order", order), ("trade", trade)]
        assert [record.callback_name for record in sink.records[-2:]] == [
            "OnRtnOrder",
            "OnRtnTrade",
        ]
        assert state.sequence == callback_sequence + 2
        assert not state.poisoned
        assert state.native_call_refs == 0
        assert client._native_request_inflight_refs == 0
    finally:
        client.stop()


def test_store_command_id_cannot_acquire_a_second_lease_after_insert(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = _request_payload()
        binding = _binding(owner, client._callback_ingress.active_session, payload)
        field = _field(CThostFtdcInputOrderField, payload)
        lease = client.acquire_managed_native_call_lease(owner, binding)

        assert client.submit_order_insert_with_lease(lease, field, 41) == 0
        with pytest.raises(
            CtpExecutionGateError,
            match="ctp_managed_native_call_binding_reused",
        ):
            client.acquire_managed_native_call_lease(owner, binding)

        assert len([call for call in api.calls if call[0] == "ReqOrderInsert"]) == 1
    finally:
        client.stop()


def test_source_replacement_after_lease_acquisition_fences_native_insert(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = _request_payload()
        binding = _binding(owner, client._callback_ingress.active_session, payload)
        lease = client.acquire_managed_native_call_lease(owner, binding)
        field = _field(CThostFtdcInputOrderField, payload)
        replacement_api = _FakeTraderApi()

        client._api = replacement_api

        with pytest.raises(
            CtpExecutionGateError,
            match="ctp_managed_native_call_lease_invalid",
        ):
            client.submit_order_insert_with_lease(lease, field, 41)

        assert not any(call[0] == "ReqOrderInsert" for call in api.calls)
        assert not any(call[0] == "ReqOrderInsert" for call in replacement_api.calls)
    finally:
        client.stop()


def test_managed_insert_rejects_caller_field_that_differs_from_store_binding(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = _request_payload()
        binding = _binding(owner, client._callback_ingress.active_session, payload)
        lease = client.acquire_managed_native_call_lease(owner, binding)
        field = _field(
            CThostFtdcInputOrderField,
            {**payload, "OrderRef": "000000000018"},
        )

        with pytest.raises(
            CtpExecutionGateError,
            match="ctp_managed_native_field_binding_mismatch",
        ):
            client.submit_order_insert_with_lease(lease, field, 41)

        assert not any(call[0] == "ReqOrderInsert" for call in api.calls)
    finally:
        client.stop()


def test_official_simnow_front_blocks_store_lease_before_native_insert(monkeypatch):
    from bt_api_ctp.ctp_env_selector import official_simnow_fronts

    td_front, _md_front = official_simnow_fronts("set2_7x24")
    client, api, _sink, owner = _new_active_client(monkeypatch, front=td_front)
    try:
        payload = _request_payload()
        binding = _binding(owner, client._callback_ingress.active_session, payload)
        lease = client.acquire_managed_native_call_lease(owner, binding)
        field = _field(CThostFtdcInputOrderField, payload)

        with pytest.raises(CtpExecutionGateError, match="ctp_simnow_execution_not_admitted"):
            client.submit_order_insert_with_lease(lease, field, 41)
        assert not any(call[0] == "ReqOrderInsert" for call in api.calls)
    finally:
        client.stop()


def test_cancel_action_ref_is_independent_and_filled_from_store_binding(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = {
            "BrokerID": "9999",
            "InvestorID": "investor-1",
            "UserID": "investor-1",
            "InstrumentID": "rb2610",
            "OrderRef": "000000000017",
            "ExchangeID": "SHFE",
            "OrderSysID": "SYS-17",
            "FrontID": 7,
            "SessionID": 19,
            "ActionFlag": "0",
            "LimitPrice": 0,
            "VolumeChange": 0,
        }
        binding = _binding(
            owner,
            client._callback_ingress.active_session,
            payload,
            operation="CANCEL",
            action_ref=91,
            request_id=53,
        )
        lease = client.acquire_managed_native_call_lease(owner, binding)
        field = _field(
            CThostFtdcInputOrderActionField,
            payload,
            RequestID=53,
            OrderActionRef=91,
        )

        assert client.submit_order_action_with_lease(lease, field, 53) == 0
        calls = [call for call in api.calls if call[0] == "ReqOrderAction"]
        assert len(calls) == 1
        _name, detached, request_id = calls[0]
        assert request_id == detached.RequestID == 53
        assert type(detached.OrderActionRef) is int
        assert detached.OrderActionRef == 91
        assert detached.OrderActionRef != detached.RequestID
        assert detached is not field
    finally:
        client.stop()


@pytest.mark.parametrize("action_ref", [True, "91", 0, 2_147_483_648])
def test_managed_cancel_rejects_non_int32_store_action_ref_before_native_call(
    monkeypatch, action_ref
):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = {
            "BrokerID": "9999",
            "InvestorID": "investor-1",
            "UserID": "investor-1",
            "InstrumentID": "rb2610",
            "OrderRef": "000000000017",
            "ExchangeID": "SHFE",
            "OrderSysID": "SYS-17",
            "FrontID": 7,
            "SessionID": 19,
            "ActionFlag": "0",
            "LimitPrice": 0,
            "VolumeChange": 0,
        }
        binding = _binding(
            owner,
            client._callback_ingress.active_session,
            payload,
            operation="CANCEL",
            action_ref=action_ref,
            request_id=53,
        )
        with pytest.raises(CtpExecutionGateError, match="binding_action_ref_invalid"):
            client.acquire_managed_native_call_lease(owner, binding)
        assert not [call for call in api.calls if call[0] == "ReqOrderAction"]
    finally:
        client.stop()


@pytest.mark.parametrize(
    ("source_action_ref", "error"),
    [
        (0, "ctp_managed_native_field_binding_mismatch"),
        (444, "ctp_managed_native_field_binding_mismatch"),
        ("91", "ctp_managed_native_field_integer_invalid"),
        (True, "ctp_managed_native_field_integer_invalid"),
    ],
)
def test_managed_cancel_requires_caller_field_to_match_store_action_ref(
    monkeypatch, source_action_ref, error
):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = {
            "BrokerID": "9999",
            "InvestorID": "investor-1",
            "UserID": "investor-1",
            "InstrumentID": "rb2610",
            "OrderRef": "000000000017",
            "ExchangeID": "SHFE",
            "OrderSysID": "SYS-17",
            "FrontID": 7,
            "SessionID": 19,
            "ActionFlag": "0",
            "LimitPrice": 0,
            "VolumeChange": 0,
        }
        binding = _binding(
            owner,
            client._callback_ingress.active_session,
            payload,
            operation="CANCEL",
            action_ref=91,
            request_id=53,
        )
        lease = client.acquire_managed_native_call_lease(owner, binding)
        if type(source_action_ref) is not int:
            # SWIG enforces the native integer type before the SDK sees a
            # field, so use an object double to exercise its type guard.
            field = SimpleNamespace(**payload, RequestID=53, OrderActionRef=source_action_ref)
        else:
            field = _field(
                CThostFtdcInputOrderActionField,
                payload,
                RequestID=53,
                OrderActionRef=source_action_ref,
            )

        with pytest.raises(CtpExecutionGateError, match=error):
            client.submit_order_action_with_lease(lease, field, 53)
        assert not [call for call in api.calls if call[0] == "ReqOrderAction"]
    finally:
        client.stop()


def test_managed_cancel_requires_caller_field_request_id_match(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = {
            "BrokerID": "9999",
            "InvestorID": "investor-1",
            "UserID": "investor-1",
            "InstrumentID": "rb2610",
            "OrderRef": "000000000017",
            "ExchangeID": "SHFE",
            "OrderSysID": "SYS-17",
            "FrontID": 7,
            "SessionID": 19,
            "ActionFlag": "0",
            "LimitPrice": 0,
            "VolumeChange": 0,
        }
        binding = _binding(
            owner,
            client._callback_ingress.active_session,
            payload,
            operation="CANCEL",
            action_ref=91,
            request_id=53,
        )
        lease = client.acquire_managed_native_call_lease(owner, binding)
        field = _field(
            CThostFtdcInputOrderActionField,
            payload,
            RequestID=54,
            OrderActionRef=91,
        )

        with pytest.raises(CtpExecutionGateError):
            client.submit_order_action_with_lease(lease, field, 53)
        assert not [call for call in api.calls if call[0] == "ReqOrderAction"]
    finally:
        client.stop()


def test_managed_cancel_rejects_caller_field_without_action_ref_getter(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = {
            "BrokerID": "9999",
            "InvestorID": "investor-1",
            "UserID": "investor-1",
            "InstrumentID": "rb2610",
            "OrderRef": "000000000017",
            "ExchangeID": "SHFE",
            "OrderSysID": "SYS-17",
            "FrontID": 7,
            "SessionID": 19,
            "ActionFlag": "0",
            "LimitPrice": 0,
            "VolumeChange": 0,
        }
        binding = _binding(
            owner,
            client._callback_ingress.active_session,
            payload,
            operation="CANCEL",
            action_ref=91,
            request_id=53,
        )
        lease = client.acquire_managed_native_call_lease(owner, binding)
        field = SimpleNamespace(**payload, RequestID=53)

        with pytest.raises(CtpExecutionGateError):
            client.submit_order_action_with_lease(lease, field, 53)
        assert not [call for call in api.calls if call[0] == "ReqOrderAction"]
    finally:
        client.stop()


def test_managed_cancel_requires_native_payload_exactly_adds_store_action_ref(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = {
            "BrokerID": "9999",
            "InvestorID": "investor-1",
            "UserID": "investor-1",
            "InstrumentID": "rb2610",
            "OrderRef": "000000000017",
            "ExchangeID": "SHFE",
            "OrderSysID": "SYS-17",
            "FrontID": 7,
            "SessionID": 19,
            "ActionFlag": "0",
            "LimitPrice": 0,
            "VolumeChange": 0,
        }
        binding = _binding(
            owner,
            client._callback_ingress.active_session,
            payload,
            operation="CANCEL",
            action_ref=91,
            request_id=53,
        )
        binding.envelope["native_request_payload_json"] = json.dumps(
            {**payload, "OrderActionRef": 92},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        binding.envelope["native_request_payload_sha256"] = hashlib.sha256(
            binding.envelope["native_request_payload_json"].encode("utf-8")
        ).hexdigest()

        with pytest.raises(CtpExecutionGateError, match="payload_action_ref_mismatch"):
            client.acquire_managed_native_call_lease(owner, binding)
        assert not [call for call in api.calls if call[0] == "ReqOrderAction"]
    finally:
        client.stop()


def test_managed_cancel_rejects_caller_action_ref_in_logical_payload(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = {
            "BrokerID": "9999",
            "InvestorID": "investor-1",
            "UserID": "investor-1",
            "InstrumentID": "rb2610",
            "OrderRef": "000000000017",
            "ExchangeID": "SHFE",
            "OrderSysID": "SYS-17",
            "FrontID": 7,
            "SessionID": 19,
            "ActionFlag": "0",
            "LimitPrice": 0,
            "VolumeChange": 0,
            "OrderActionRef": 92,
        }
        binding = _binding(
            owner,
            client._callback_ingress.active_session,
            payload,
            operation="CANCEL",
            action_ref=91,
            request_id=53,
        )

        with pytest.raises(CtpExecutionGateError, match="logical_action_ref_forbidden"):
            client.acquire_managed_native_call_lease(owner, binding)
        assert not [call for call in api.calls if call[0] == "ReqOrderAction"]
    finally:
        client.stop()


def test_managed_submit_requires_native_payload_bytes_equal_logical(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = _request_payload()
        binding = _binding(
            owner,
            client._callback_ingress.active_session,
            payload,
            operation="SUBMIT",
            request_id=41,
        )
        native_payload = dict(payload)
        native_payload["OrderRef"] = "000000000018"
        binding.envelope["native_request_payload_json"] = json.dumps(
            native_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        binding.envelope["native_request_payload_sha256"] = hashlib.sha256(
            binding.envelope["native_request_payload_json"].encode("utf-8")
        ).hexdigest()

        with pytest.raises(CtpExecutionGateError, match="submit_payload_mismatch"):
            client.acquire_managed_native_call_lease(owner, binding)
        assert not [call for call in api.calls if call[0] == "ReqOrderInsert"]
    finally:
        client.stop()


def test_managed_cancel_rejects_native_action_ref_setter_normalization(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = {
            "BrokerID": "9999",
            "InvestorID": "investor-1",
            "UserID": "investor-1",
            "InstrumentID": "rb2610",
            "OrderRef": "000000000017",
            "ExchangeID": "SHFE",
            "OrderSysID": "SYS-17",
            "FrontID": 7,
            "SessionID": 19,
            "ActionFlag": "0",
            "LimitPrice": 0,
            "VolumeChange": 0,
        }

        class NormalizingActionField:
            instances = 0

            def __init__(self):
                type(self).instances += 1
                self.normalize_action_ref = type(self).instances > 1
                self.values = {}

            def __setattr__(self, name, value):
                if name in {"values", "normalize_action_ref"}:
                    object.__setattr__(self, name, value)
                elif name == "OrderActionRef" and self.normalize_action_ref:
                    self.values[name] = value + 1
                else:
                    self.values[name] = value

            def __getattr__(self, name):
                try:
                    return self.values[name]
                except KeyError as exc:
                    raise AttributeError(name) from exc

        binding = _binding(
            owner,
            client._callback_ingress.active_session,
            payload,
            operation="CANCEL",
            action_ref=91,
            request_id=53,
        )
        lease = client.acquire_managed_native_call_lease(owner, binding)
        field = _field(
            NormalizingActionField,
            payload,
            RequestID=53,
            OrderActionRef=91,
        )

        with pytest.raises(CtpExecutionGateError, match="field_snapshot_mismatch"):
            client.submit_order_action_with_lease(lease, field, 53)
        assert not [call for call in api.calls if call[0] == "ReqOrderAction"]
    finally:
        client.stop()


def test_managed_cancel_rejects_legacy_v1_string_binding(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = {
            "BrokerID": "9999",
            "InvestorID": "investor-1",
            "UserID": "investor-1",
            "InstrumentID": "rb2610",
            "OrderRef": "000000000017",
            "ExchangeID": "SHFE",
            "OrderSysID": "SYS-17",
            "FrontID": 7,
            "SessionID": 19,
            "ActionFlag": "0",
            "LimitPrice": 0,
            "VolumeChange": 0,
        }
        v2 = _binding(
            owner,
            client._callback_ingress.active_session,
            payload,
            operation="CANCEL",
            action_ref=91,
            request_id=53,
        )

        class CtpManagedNativeCallBindingV1:
            def to_payload(self):
                envelope = dict(v2.envelope)
                envelope["binding_type"] = "ctp_managed_native_call_binding.v1"
                return envelope

        with pytest.raises(CtpExecutionGateError, match="binding_untyped"):
            client.acquire_managed_native_call_lease(owner, CtpManagedNativeCallBindingV1())
        assert not [call for call in api.calls if call[0] == "ReqOrderAction"]
    finally:
        client.stop()
