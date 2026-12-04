"""Fake-only integration tests for TraderClient's durable callback owner seam."""

from __future__ import annotations

import sys as _sys
import threading
import time
from pathlib import Path as _Path
from types import SimpleNamespace

import pytest

import bt_api_ctp.ctp.client as client_module
from bt_api_ctp.ctp.callback_ingress import (
    CtpTraderCallbackIngressAckV2,
)
from bt_api_ctp.ctp.client import CtpExecutionGateError, TraderClient
from bt_api_ctp.ctp.ctp_structs_order import (
    CThostFtdcInputOrderActionField,
    CThostFtdcInputOrderField,
)

_TESTS_DIR = str(_Path(__file__).resolve().parent)
if _TESTS_DIR not in _sys.path:
    _sys.path.insert(0, _TESTS_DIR)

from _ctp_callback_ingress_fixtures import (  # noqa: E402
    _binding,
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
)


def test_native_request_can_join_callback_thread_without_sdk_lock_deadlock(monkeypatch):
    client, api, sink, owner = _new_active_client(monkeypatch)
    try:
        payload = _request_payload()
        binding = _binding(owner, client._callback_ingress.active_session, payload, request_id=43)
        lease = client.acquire_managed_native_call_lease(owner, binding)
        field = _field(CThostFtdcInputOrderField, payload)
        api.callback_during_insert = "cross_thread"

        with pytest.raises(CtpExecutionGateError, match="native_call_result_ambiguous"):
            client.submit_order_insert_with_lease(lease, field, 43)
        disconnect_records = [
            record for record in sink.records if record.callback_name == "OnFrontDisconnected"
        ]
        assert len(disconnect_records) == 1
        assert client._callback_ingress.poisoned
        assert sink.poisons and sink.poisons[-1][1] == "disconnect"
        assert client._callback_ingress.native_call_refs == 0
        assert client._native_request_inflight_refs == 0
    finally:
        client.stop()


def test_stop_poison_defers_unregister_and_release_until_pinned_req_returns(
    monkeypatch,
):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    payload = _request_payload()
    binding = _binding(owner, client._callback_ingress.active_session, payload, request_id=45)
    lease = client.acquire_managed_native_call_lease(owner, binding)
    field = _field(CThostFtdcInputOrderField, payload)
    api.block_insert = True
    api.insert_release.clear()
    result = []
    errors = []

    def send():
        try:
            result.append(client.submit_order_insert_with_lease(lease, field, 45))
        except Exception as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    thread = threading.Thread(target=send)
    thread.start()
    assert api.insert_entered.wait(1)

    client.stop()

    assert client._callback_ingress.poisoned
    assert not api.release_completed.is_set()
    assert api.spi is not None
    api.insert_release.set()
    thread.join(2)
    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], CtpExecutionGateError)
    assert "native_call_result_ambiguous" in str(errors[0])
    assert not result
    assert api.release_completed.wait(2)
    assert api.spi is None


def test_same_thread_native_callback_reentry_is_recorded_before_req_returns(
    monkeypatch,
):
    client, api, sink, owner = _new_active_client(monkeypatch)
    try:
        payload = _request_payload()
        binding = _binding(owner, client._callback_ingress.active_session, payload, request_id=44)
        lease = client.acquire_managed_native_call_lease(owner, binding)
        field = _field(CThostFtdcInputOrderField, payload)
        api.callback_during_insert = "same_thread"

        with pytest.raises(CtpExecutionGateError, match="native_call_result_ambiguous"):
            client.submit_order_insert_with_lease(lease, field, 44)
        assert [record.callback_name for record in sink.records][-1] == "OnFrontDisconnected"
        assert client._callback_ingress.poisoned
    finally:
        client.stop()


def test_direct_legacy_send_is_closed_when_ingress_owner_is_installed(monkeypatch):
    client, api, _sink, _owner = _new_active_client(monkeypatch)
    try:
        with pytest.raises(CtpExecutionGateError, match="lease_required"):
            client.submit_order_insert(object(), 41)
        with pytest.raises(CtpExecutionGateError, match="lease_required"):
            client.submit_order_action(object(), 41)
        assert not any(call[0] in {"ReqOrderInsert", "ReqOrderAction"} for call in api.calls)
    finally:
        client.stop()


def test_generic_request_helper_preserves_settlement_grant_and_write_allowlist(
    monkeypatch,
):
    client, api, _sink, _owner = _new_active_client(monkeypatch)
    try:
        with pytest.raises(CtpExecutionGateError, match="settlement_authorization_required"):
            client._invoke_session_native_request(
                api,
                "ReqSettlementInfoConfirm",
                object(),
                67,
            )
        with pytest.raises(CtpExecutionGateError, match="native_request_unsupported"):
            client._invoke_session_native_request(api, "ReqOrderAction", object(), 68)
        assert not any(
            call[0] in {"ReqSettlementInfoConfirm", "ReqOrderAction"} for call in api.calls
        )
        assert client._callback_ingress.poisoned
    finally:
        client.stop()


def test_unconfirmed_append_ack_poison_suppresses_original_login_flow(monkeypatch):
    class _BadAckSink(_Sink):
        def append(self, record):
            self.records.append(record)
            return CtpTraderCallbackIngressAckV2(
                owner_id=record.owner_intent_id,
                sequence=record.source_sequence,
                digest=record.canonical_sha256,
                commit_state="COMMITTED",
                high_watermark=record.source_sequence + 1,
            )

    sink = _BadAckSink()
    client, api, _sink, _owner = _new_active_client(monkeypatch, sink=sink, expect_active=False)
    try:
        assert client._callback_ingress.phase == "POISONED"
        assert client._callback_ingress.poison_reason == "append_commit_unknown"
        assert [record.callback_name for record in sink.records] == ["OnFrontConnected"]
        assert not any(call[0] in {"ReqAuthenticate", "ReqUserLogin"} for call in api.calls)
        assert sink.poisons and sink.poisons[-1][1] == "append_commit_unknown"
    finally:
        client.stop()


def test_stop_before_native_api_creation_permanently_fences_installed_owner(
    monkeypatch,
):
    _FakeTraderApiFactory.instances = []
    monkeypatch.setattr(client_module, "_check_native_module", lambda: None)
    monkeypatch.setattr(client_module, "_flow_dir", lambda _name: "fake-flow")
    monkeypatch.setattr(client_module, "_register_ctp_native_api", lambda _api: None)
    monkeypatch.setattr(client_module, "CThostFtdcTraderApi", _FakeTraderApiFactory)
    client = TraderClient("tcp://fake", "9999", "investor-1", "not-a-real-secret")
    sink = _Sink()
    owner = _OwnerIntent()
    client.install_callback_ingress_sink(
        owner,
        sink,
        _session_binder,
        lambda _owner, binding: binding,
    )

    client.stop()

    assert client._callback_ingress.poisoned
    assert client._callback_ingress.poison_reason == "owner_stop"
    with pytest.raises(CtpExecutionGateError, match="not_startable"):
        client.start()
    assert _FakeTraderApiFactory.instances == []
    assert sink.poisons and sink.poisons[-1][1] == "owner_stop"


def test_binding_rejects_bool_writer_token_before_lease_or_native_call(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = _request_payload()
        binding = _binding(owner, client._callback_ingress.active_session, payload)
        binding.envelope["writer_fencing_token"] = True

        with pytest.raises(CtpExecutionGateError, match="binding_integer_invalid"):
            client.acquire_managed_native_call_lease(owner, binding)

        assert not any(call[0] == "ReqOrderInsert" for call in api.calls)
        assert client._callback_ingress.poisoned
        assert client._callback_ingress.poison_reason == "native_call_lease_failure"
    finally:
        client.stop()


def test_api_replacement_retains_joined_spi_and_ignores_late_callback(monkeypatch):
    client, old_api, _sink, _owner = _new_active_client(monkeypatch, block_join=True)
    old_spi = old_api.spi
    sequence = client._callback_ingress.sequence
    replacement_api = _FakeTraderApi()
    try:
        client._api = replacement_api

        assert client._callback_ingress.poisoned
        assert client._callback_ingress.poison_reason == "source_replaced"
        assert client._api is replacement_api
        assert client._spi is None
        with client_module._RETIRED_CTP_NATIVE_SESSIONS_LOCK:
            assert any(
                api is old_api and spi is old_spi
                for api, spi, _join_thread in client_module._RETIRED_CTP_NATIVE_SESSIONS
            )

        old_spi.OnHeartBeatWarning(1)
        assert client._callback_ingress.sequence == sequence
        assert not old_api.release_completed.is_set()

        old_api.join_release.set()
        join_result = client.wait_native_join(2)
        assert join_result.observation.state == "returned"
        assert old_api.release_completed.wait(2)
    finally:
        old_api.join_release.set()
        client.stop()


@pytest.mark.parametrize("failure_point", ["registry", "register", "init"])
def test_startup_baseexception_releases_references_and_keeps_owner_poisoned(
    monkeypatch, failure_point
):
    _FakeTraderApiFactory.instances = []
    _FakeTraderApiFactory.block_join = False
    _FakeTraderApiFactory.register_spi_exception = (
        KeyboardInterrupt("fake RegisterSpi interrupt") if failure_point == "register" else None
    )
    _FakeTraderApiFactory.init_exception = (
        KeyboardInterrupt("fake Init interrupt") if failure_point == "init" else None
    )
    monkeypatch.setattr(client_module, "_check_native_module", lambda: None)
    monkeypatch.setattr(client_module, "_flow_dir", lambda _name: "fake-flow")
    if failure_point == "registry":

        def _interrupt_registry(_api):
            raise KeyboardInterrupt("fake registry interrupt")

        monkeypatch.setattr(
            client_module,
            "_register_ctp_native_api",
            _interrupt_registry,
        )
    else:
        monkeypatch.setattr(client_module, "_register_ctp_native_api", lambda _api: None)
    monkeypatch.setattr(client_module, "CThostFtdcTraderApi", _FakeTraderApiFactory)
    client = TraderClient("tcp://fake", "9999", "investor-1", "not-a-real-secret")
    owner = _OwnerIntent()
    client.install_callback_ingress_sink(
        owner, _Sink(), _session_binder, lambda _owner, binding: binding
    )

    try:
        with pytest.raises(KeyboardInterrupt):
            client.start()

        api = _FakeTraderApiFactory.instances[-1]
        assert client._native_request_inflight_refs == 0
        assert client._callback_ingress.native_call_refs == 0
        assert client._callback_ingress.poisoned
        if failure_point == "init":
            assert api.join_started.wait(1)
        assert api.release_completed.wait(2)
    finally:
        client.stop()


@pytest.mark.parametrize("native_result", [None, False, 0.0, -1, 1])
@pytest.mark.parametrize("operation", ["SUBMIT", "CANCEL"])
def test_managed_native_req_accepts_only_exact_integer_zero(native_result, operation, monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        if operation == "SUBMIT":
            api.order_insert_result = native_result
            payload = _request_payload()
            binding = _binding(owner, client._callback_ingress.active_session, payload)
            field_type = CThostFtdcInputOrderField
            submit = client.submit_order_insert_with_lease
            method_name = "ReqOrderInsert"
        else:
            api.order_action_result = native_result
            payload = {
                "InstrumentID": "rb2610",
                "OrderRef": "000000000017",
                "ExchangeID": "SHFE",
                "OrderSysID": "sys-17",
                "FrontID": 7,
                "SessionID": 19,
                "ActionFlag": "0",
                "LimitPrice": 0.0,
                "VolumeChange": 0,
            }
            binding = _binding(
                owner,
                client._callback_ingress.active_session,
                payload,
                operation="CANCEL",
                action_ref=73,
                request_id=41,
            )
            field_type = CThostFtdcInputOrderActionField
            submit = client.submit_order_action_with_lease
            method_name = "ReqOrderAction"
        lease = client.acquire_managed_native_call_lease(owner, binding)
        field_extras = {"RequestID": 41, "OrderActionRef": 73} if operation == "CANCEL" else {}
        field = _field(field_type, payload, **field_extras)

        with pytest.raises(CtpExecutionGateError, match="native_call_result_ambiguous"):
            submit(lease, field, 41)

        assert sum(call[0] == method_name for call in api.calls) == 1
        assert client._callback_ingress.poisoned
        assert client._callback_ingress.native_call_refs == 0
        assert client._native_request_inflight_refs == 0
    finally:
        client.stop()


def test_managed_native_req_baseexception_releases_lease_references(monkeypatch):
    client, api, _sink, owner = _new_active_client(monkeypatch)
    try:
        payload = _request_payload()
        binding = _binding(owner, client._callback_ingress.active_session, payload)
        lease = client.acquire_managed_native_call_lease(owner, binding)
        api.order_insert_exception = KeyboardInterrupt("fake ReqOrderInsert interrupt")
        field = _field(CThostFtdcInputOrderField, payload)

        with pytest.raises(KeyboardInterrupt):
            client.submit_order_insert_with_lease(lease, field, 41)

        assert client._callback_ingress.poisoned
        assert client._callback_ingress.native_call_refs == 0
        assert client._native_request_inflight_refs == 0
        assert not client._managed_native_call_leases
    finally:
        client.stop()


@pytest.mark.parametrize("native_result", [None, False, 0.0])
def test_generic_managed_req_rejects_non_integer_result(native_result, monkeypatch):
    client, api, _sink, _owner = _new_active_client(monkeypatch)
    try:
        api.query_result = native_result
        with pytest.raises(CtpExecutionGateError, match="native_request_result_invalid"):
            client._invoke_session_native_request(
                api,
                "ReqQryTradingAccount",
                SimpleNamespace(),
                99,
            )

        assert sum(call[0] == "ReqQryTradingAccount" for call in api.calls) == 1
        assert client._callback_ingress.poisoned
        assert client._callback_ingress.native_call_refs == 0
        assert client._native_request_inflight_refs == 0
    finally:
        client.stop()


def test_query_products_uses_real_spi_ingress_and_preserves_exact_filter_case(monkeypatch):
    _install_query_field_fakes(monkeypatch)
    client, api, sink, _owner = _new_active_client(monkeypatch)
    try:
        callback_request_ids = []

        def respond(_field, request_id):
            callback_request_ids.append(request_id)
            api.spi.OnRspQryProduct(
                _query_callback_row(
                    "OnRspQryProduct",
                    ProductClass="1",
                    ExchangeID="DCE",
                    ProductID="i",
                ),
                _query_callback_info(),
                request_id,
                False,
            )
            api.spi.OnRspQryProduct(None, _query_callback_info(), request_id, True)

        api.query_callbacks["ReqQryProduct"] = respond
        result = client.query_products_result(
            product_class="1",
            exchange_id="DCE",
            product_id="i",
            timeout=0.5,
            max_duration=1.0,
            max_records=2,
        )

        request_calls = [call for call in api.calls if call[0] == "ReqQryProduct"]
        assert len(request_calls) == 1
        request_field, request_id = request_calls[0][1:]
        assert request_field.ProductClass == "1"
        assert request_field.ExchangeID == "DCE"
        assert request_field.ProductID == "i"
        assert callback_request_ids == [request_id]
        assert result.request_type == "products"
        assert result.request_id == request_id
        assert result.complete
        assert [row["ProductID"] for row in result.records] == ["i"]
        assert result.query_source.request_filters == (
            ("ExchangeID", "DCE"),
            ("ProductClass", "1"),
            ("ProductID", "i"),
        )
        product_callbacks = [
            record for record in sink.records if record.callback_name == "OnRspQryProduct"
        ]
        assert [record.scalar_argument(3) for record in product_callbacks] == [False, True]
        assert all(record.capture_complete for record in product_callbacks)
        product_id_value = product_callbacks[0].field_value(0, "ProductID")
        assert product_id_value.present and product_id_value.value == "i"
        assert product_callbacks[0].field_value(1, "ErrorMsg") is None
    finally:
        client.stop()


def test_query_products_empty_filters_accept_a_complete_empty_terminal_result(monkeypatch):
    _install_query_field_fakes(monkeypatch)
    client, api, sink, _owner = _new_active_client(monkeypatch)
    try:
        api.query_callbacks["ReqQryProduct"] = lambda _field, request_id: api.spi.OnRspQryProduct(
            None, _query_callback_info(), request_id, True
        )

        result = client.query_products_result(timeout=0.5)

        request_calls = [call for call in api.calls if call[0] == "ReqQryProduct"]
        assert len(request_calls) == 1
        request_field = request_calls[0][1]
        assert request_field.ProductClass == ""
        assert request_field.ExchangeID == ""
        assert request_field.ProductID == ""
        assert result.complete
        assert result.records == ()
        assert result.query_source.request_filters == (
            ("ExchangeID", ""),
            ("ProductClass", ""),
            ("ProductID", ""),
        )
        product_callback = next(
            record for record in reversed(sink.records) if record.callback_name == "OnRspQryProduct"
        )
        assert product_callback.capture_complete
        assert product_callback.named_args[0].pointer_is_null
    finally:
        client.stop()


def test_query_products_empty_char_filter_uses_real_swig_field_and_fake_req(monkeypatch):
    """Keep the SWIG char encoding local while exercising the fake native Req."""
    client, api, _sink, _owner = _new_active_client(monkeypatch)
    try:
        api.query_callbacks["ReqQryProduct"] = lambda _field, request_id: api.spi.OnRspQryProduct(
            None, _query_callback_info(), request_id, True
        )

        result = client.query_products_result(timeout=0.5)

        request_calls = [call for call in api.calls if call[0] == "ReqQryProduct"]
        assert len(request_calls) == 1
        request_field = request_calls[0][1]
        assert type(request_field) is client_module.CThostFtdcQryProductField
        # CThostFtdcQryProductField.ProductClass is a CTP char field, so the
        # actual SWIG setter represents an empty assignment with NUL.
        assert request_field.ProductClass == "\x00"
        assert result.complete
        assert result.query_source.request_intent_filters == (
            ("ExchangeID", ""),
            ("ProductClass", ""),
            ("ProductID", ""),
        )
        assert result.query_source.request_filters == result.query_source.request_intent_filters
    finally:
        client.stop()


def test_product_instrument_and_depth_filters_read_back_from_real_request_structs(
    monkeypatch,
):
    """Exercise the actual SWIG request fields while all API calls stay fake."""
    client, api, _sink, _owner = _new_active_client(monkeypatch)
    try:
        api.query_callbacks["ReqQryProduct"] = lambda _field, request_id: api.spi.OnRspQryProduct(
            None, _query_callback_info(), request_id, True
        )
        api.query_callbacks["ReqQryInstrument"] = lambda _field, request_id: (
            api.spi.OnRspQryInstrument(None, _query_callback_info(), request_id, True)
        )
        api.query_callbacks["ReqQryDepthMarketData"] = lambda _field, request_id: (
            api.spi.OnRspQryDepthMarketData(None, _query_callback_info(), request_id, True)
        )

        products = client.query_products_result(
            product_class="1", exchange_id="DCE", product_id="i", timeout=0.5
        )
        instruments = client.query_instruments_result(
            instrument_id="i2710",
            exchange_id="DCE",
            product_id="i",
            timeout=0.5,
        )
        depth = client.query_depth_market_data_result(
            instrument_id="i2710",
            exchange_id="DCE",
            product_class="1",
            timeout=0.5,
        )

        requests = {
            call[0]: call[1]
            for call in api.calls
            if call[0] in {"ReqQryProduct", "ReqQryInstrument", "ReqQryDepthMarketData"}
        }
        assert type(requests["ReqQryProduct"]) is client_module.CThostFtdcQryProductField
        assert requests["ReqQryProduct"].ProductClass == "1"
        assert requests["ReqQryProduct"].ExchangeID == "DCE"
        assert requests["ReqQryProduct"].ProductID == "i"
        assert products.complete
        assert products.query_source.request_filters == (
            ("ExchangeID", "DCE"),
            ("ProductClass", "1"),
            ("ProductID", "i"),
        )

        assert type(requests["ReqQryInstrument"]) is client_module.CThostFtdcQryInstrumentField
        assert requests["ReqQryInstrument"].InstrumentID == "i2710"
        assert requests["ReqQryInstrument"].ExchangeID == "DCE"
        assert requests["ReqQryInstrument"].ProductID == "i"
        assert instruments.complete
        assert instruments.query_source.request_filters == (
            ("ExchangeID", "DCE"),
            ("InstrumentID", "i2710"),
            ("ProductID", "i"),
        )

        assert (
            type(requests["ReqQryDepthMarketData"])
            is client_module.CThostFtdcQryDepthMarketDataField
        )
        assert requests["ReqQryDepthMarketData"].InstrumentID == "i2710"
        assert requests["ReqQryDepthMarketData"].ExchangeID == "DCE"
        assert requests["ReqQryDepthMarketData"].ProductClass == "1"
        assert depth.complete
        assert depth.query_source.request_filters == (
            ("ExchangeID", "DCE"),
            ("InstrumentID", "i2710"),
            ("ProductClass", "1"),
        )
    finally:
        client.stop()


def test_query_products_isolates_request_ids_and_counts_late_rows(monkeypatch):
    _install_query_field_fakes(monkeypatch)
    client, api, _sink, _owner = _new_active_client(monkeypatch)
    try:
        first_ids = []
        second_call = False

        def respond(_field, request_id):
            nonlocal second_call
            if not second_call:
                first_ids.append(request_id)
                api.spi.OnRspQryProduct(
                    _query_callback_row("OnRspQryProduct", ProductID="old"),
                    _query_callback_info(),
                    request_id,
                    True,
                )
                second_call = True
                return
            api.spi.OnRspQryProduct(
                _query_callback_row("OnRspQryProduct", ProductID="late"),
                _query_callback_info(),
                first_ids[0],
                False,
            )
            api.spi.OnRspQryProduct(
                _query_callback_row("OnRspQryProduct", ProductID="MA"),
                _query_callback_info(),
                request_id,
                True,
            )

        api.query_callbacks["ReqQryProduct"] = respond
        first = client.query_products_result(timeout=0.5)
        second = client.query_products_result(product_id="MA", timeout=0.5)

        assert first.request_id != second.request_id
        assert [row["ProductID"] for row in second.records] == ["MA"]
        assert second.query_source.request_filters[-1] == ("ProductID", "MA")
        first_current = client.get_query_result(first.request_id)
        assert first_current is not None
        assert first_current.late_callback_count == 1
        assert sum(call[0] == "ReqQryProduct" for call in api.calls) == 2
    finally:
        client.stop()


def test_query_products_error_is_incomplete_and_error_message_is_not_ingress_captured(
    monkeypatch,
):
    _install_query_field_fakes(monkeypatch)
    client, api, sink, _owner = _new_active_client(monkeypatch)
    try:
        api.query_callbacks["ReqQryProduct"] = lambda _field, request_id: api.spi.OnRspQryProduct(
            None, _query_callback_info(73), request_id, True
        )

        result = client.query_products_result(timeout=0.5)

        assert not result.complete
        assert result.error_code == 73
        assert result.completion_origin == "query_response"
        assert result.query_source is not None
        callback = next(
            record for record in reversed(sink.records) if record.callback_name == "OnRspQryProduct"
        )
        error_id = callback.field_value(1, "ErrorID")
        assert error_id.present and error_id.value == 73
        assert callback.field_value(1, "ErrorMsg") is None
    finally:
        client.stop()


@pytest.mark.parametrize(
    ("request_type", "request_method", "callback_method", "query_kwargs", "row_values"),
    [
        (
            "products",
            "ReqQryProduct",
            "OnRspQryProduct",
            {"product_id": "MA"},
            {"ProductID": "MA"},
        ),
        (
            "instruments",
            "ReqQryInstrument",
            "OnRspQryInstrument",
            {"exchange_id": "SHFE", "product_id": "rb"},
            {"InstrumentID": "rb2710", "ExchangeID": "SHFE", "ProductID": "rb"},
        ),
        (
            "depth_market_data",
            "ReqQryDepthMarketData",
            "OnRspQryDepthMarketData",
            {"instrument_id": "MA2610", "exchange_id": "CZCE", "product_class": "1"},
            {"InstrumentID": "MA2610", "ExchangeID": "CZCE"},
        ),
    ],
)
def test_catalog_query_caps_stop_before_appending_overflow_row(
    request_type,
    request_method,
    callback_method,
    query_kwargs,
    row_values,
    monkeypatch,
):
    _install_query_field_fakes(monkeypatch)
    client, api, _sink, _owner = _new_active_client(monkeypatch)
    try:
        rows_sent = []

        def respond(_field, request_id):
            for index in range(4):
                values = dict(row_values)
                if request_type == "instruments":
                    values["InstrumentID"] = f"rb{2710 + index}"
                elif request_type == "depth_market_data":
                    values["LastPrice"] = float(3000 + index)
                else:
                    values["ProductID"] = "MA" if index == 0 else f"p{index}"
                if index >= 2:
                    values["UnboundedPayload"] = f"overflow-{index}"
                rows_sent.append(values)
                getattr(api.spi, callback_method)(
                    _query_callback_row(callback_method, **values),
                    _query_callback_info(),
                    request_id,
                    index == 2,
                )

        api.query_callbacks[request_method] = respond
        result = getattr(client, f"query_{request_type}_result")(
            **query_kwargs,
            timeout=0.5,
            max_records=2,
        )

        assert len(rows_sent) == 4
        assert rows_sent[0] != rows_sent[1]
        assert rows_sent[1] != rows_sent[2]
        assert rows_sent[2] != rows_sent[3]
        assert len([call for call in api.calls if call[0] == request_method]) == 1
        assert len(result.records) == 2
        if request_type == "products":
            assert [row["ProductID"] for row in result.records] == ["MA", "p1"]
        elif request_type == "instruments":
            assert [row["InstrumentID"] for row in result.records] == [
                "rb2710",
                "rb2711",
            ]
        else:
            assert [row["LastPrice"] for row in result.records] == [3000.0, 3001.0]
        assert all("UnboundedPayload" not in row for row in result.records)
        assert result.record_limit == 2
        assert result.record_limit_exceeded is True
        assert result.completion_origin == "record_limit"
        assert result.first_completion_origin == "record_limit"
        assert result.error_message == "query_record_limit_exceeded"
        assert result.is_last_seen
        assert not result.complete
        assert result.query_source.record_limit == 2
        assert result.query_source.record_limit_exceeded is True
        assert result.late_callback_count == 1
        serialized = result.as_dict()
        assert serialized["record_limit"] == 2
        assert serialized["record_limit_exceeded"] is True
        assert serialized["evidence_complete"] is False
        # The first over-limit callback is captured as the bounded rejection
        # witness; the later callback is counted but not copied into ingress.
        assert sum(record.callback_name == callback_method for record in _sink.records) == 3
        overflow_witness = next(
            record for record in reversed(_sink.records) if record.callback_name == callback_method
        )
        assert overflow_witness.capture_complete
        assert overflow_witness.field_value(0, "UnboundedPayload") is None
        if request_type == "instruments":
            assert result.query_source.request_filters == (
                ("ExchangeID", "SHFE"),
                ("InstrumentID", ""),
                ("ProductID", "rb"),
            )
        elif request_type == "products":
            assert result.query_source.request_filters[-1] == ("ProductID", "MA")
        else:
            assert ("ProductClass", "1") in result.query_source.request_filters
    finally:
        client.stop()


def test_record_limit_ingress_reservation_is_bounded_under_concurrent_callbacks(
    monkeypatch,
):
    _install_query_field_fakes(monkeypatch)
    handler_entered = threading.Event()
    release_handler = threading.Event()
    late_callbacks_waiting = threading.Event()
    callback_errors = []
    callback_threads = []
    errors_lock = threading.Lock()

    class _ObservedRLock:
        """Expose that every overflow callback reached the per-query gate."""

        def __init__(self):
            self._lock = threading.RLock()
            self._state_lock = threading.Lock()
            self._waiting = 0

        def acquire(self):
            if self._lock.acquire(blocking=False):
                return True
            with self._state_lock:
                self._waiting += 1
                if self._waiting == 3:
                    late_callbacks_waiting.set()
            try:
                return self._lock.acquire()
            finally:
                with self._state_lock:
                    self._waiting -= 1

        def release(self):
            self._lock.release()

    dispatch_lock = _ObservedRLock()
    original_handler = TraderClient._handle_query_callback

    def delayed_handler(self, request_type, record, rsp_info, request_id, is_last, **kwargs):
        if request_type == "products" and getattr(record, "ProductID", None) == "p1":
            handler_entered.set()
            if not release_handler.wait(5):
                with errors_lock:
                    callback_errors.append(AssertionError("delayed capped handler timed out"))
        return original_handler(self, request_type, record, rsp_info, request_id, is_last, **kwargs)

    monkeypatch.setattr(TraderClient, "_handle_query_callback", delayed_handler)
    client, api, sink, _owner = _new_active_client(monkeypatch)
    query_results = []
    query_errors = []

    def send_row(product_id, is_last=False):
        try:
            api.spi.OnRspQryProduct(
                _query_callback_row(
                    "OnRspQryProduct",
                    ProductClass="1",
                    ExchangeID="DCE",
                    ProductID=product_id,
                    UnboundedPayload=f"payload-{product_id}",
                ),
                _query_callback_info(),
                request_id,
                is_last,
            )
        except BaseException as exc:
            with errors_lock:
                callback_errors.append(exc)

    def respond(_field, current_request_id):
        nonlocal request_id
        request_id = current_request_id
        send_row("p0")
        with client._query_state_lock:
            accumulator = client._query_history[current_request_id]
            accumulator.callback_dispatch_lock = dispatch_lock

        first_row = threading.Thread(target=send_row, args=("p1",))
        callback_threads.append(first_row)
        first_row.start()
        if not handler_entered.wait(4):
            with errors_lock:
                callback_errors.append(AssertionError("N-th handler did not pause"))
            release_handler.set()
            return

        start_together = threading.Barrier(4)

        def concurrent_row(product_id, is_last):
            try:
                start_together.wait(timeout=3)
            except BaseException as exc:
                with errors_lock:
                    callback_errors.append(exc)
                return
            send_row(product_id, is_last=is_last)

        for product_id, is_last in (("p2", False), ("p3", False), ("p4", True)):
            thread = threading.Thread(
                target=concurrent_row,
                args=(product_id, is_last),
            )
            callback_threads.append(thread)
            thread.start()
        try:
            start_together.wait(timeout=3)
        except BaseException as exc:
            with errors_lock:
                callback_errors.append(exc)
            release_handler.set()
            return

        if not late_callbacks_waiting.wait(4):
            with errors_lock:
                callback_errors.append(
                    AssertionError("concurrent callbacks did not queue at the cap")
                )
        release_handler.set()
        for thread in callback_threads:
            thread.join(5)
            if thread.is_alive():
                with errors_lock:
                    callback_errors.append(AssertionError("callback thread did not finish"))

    api.query_callbacks["ReqQryProduct"] = respond
    request_id = None

    def run_query():
        try:
            query_results.append(client.query_products_result(timeout=0.5, max_records=2))
        except BaseException as exc:
            query_errors.append(exc)

    query_thread = threading.Thread(target=run_query)
    query_thread.start()
    try:
        assert late_callbacks_waiting.wait(4), "concurrent callbacks never reached cap gate"
    finally:
        release_handler.set()
        query_thread.join(7)
        for thread in callback_threads:
            if thread.is_alive():
                thread.join(5)
        client.stop()

    assert not query_thread.is_alive()
    assert not any(thread.is_alive() for thread in callback_threads)
    assert not callback_errors
    assert not query_errors
    assert len(query_results) == 1
    result = query_results[0]
    assert [row["ProductID"] for row in result.records] == ["p0", "p1"]
    assert result.record_limit_exceeded is True
    assert result.completion_origin == "record_limit"
    assert not result.complete
    assert len(result.records) == 2
    assert result.late_callback_count == 2
    query_callback_records = [
        record for record in sink.records if record.callback_name == "OnRspQryProduct"
    ]
    assert len(query_callback_records) == 3
    assert all(record.capture_complete for record in query_callback_records)
    overflow_witness = query_callback_records[-1]
    assert overflow_witness.field_value(0, "UnboundedPayload") is None
    assert api.release_completed.wait(1)
    assert api.spi is None


def test_depth_product_class_is_forwarded_only_when_explicit(monkeypatch):
    _install_query_field_fakes(monkeypatch)
    client, api, _sink, _owner = _new_active_client(monkeypatch)
    try:
        api.query_callbacks["ReqQryDepthMarketData"] = lambda _field, request_id: (
            api.spi.OnRspQryDepthMarketData(None, _query_callback_info(), request_id, True)
        )

        scoped = client.query_depth_market_data_result(
            instrument_id="MA2610",
            exchange_id="CZCE",
            product_class="1",
            timeout=0.5,
            max_duration=1.0,
            max_records=4,
        )
        legacy = client.query_depth_market_data_result(timeout=0.5)

        request_calls = [call for call in api.calls if call[0] == "ReqQryDepthMarketData"]
        assert len(request_calls) == 2
        assert request_calls[0][1].ProductClass == "1"
        assert scoped.query_source.request_filters == (
            ("ExchangeID", "CZCE"),
            ("InstrumentID", "MA2610"),
            ("ProductClass", "1"),
        )
        assert not hasattr(request_calls[1][1], "ProductClass")
        assert legacy.query_source.request_filters == (("ExchangeID", ""), ("InstrumentID", ""))
    finally:
        client.stop()


def test_product_query_deadline_and_record_limit_validation_happen_before_req(monkeypatch):
    _install_query_field_fakes(monkeypatch)
    client, api, _sink, _owner = _new_active_client(monkeypatch)
    try:
        expired = client.query_products_result(deadline_monotonic=time.monotonic() - 1)
        assert expired.completion_origin == "deadline"
        assert not expired.complete
        assert not any(call[0] == "ReqQryProduct" for call in api.calls)

        for invalid in (True, 0, 100_001):
            with pytest.raises(ValueError, match="max_records"):
                client.query_products_result(max_records=invalid)
        cancelled = client.query_products_result(should_stop=lambda: True)
        assert cancelled.completion_origin == "local_cancel"
        assert cancelled.error_message == "query_cancelled"
        assert not cancelled.complete
        assert not any(call[0] == "ReqQryProduct" for call in api.calls)
    finally:
        client.stop()
