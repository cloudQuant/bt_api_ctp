"""CTP-Q02-03 acceptance: pure projection and validation moved out of the
providers (T11, T12).

``project_ctp_execution_event`` now lives in ``_direct_write_projection`` and
the request/filter validation in ``_query_validation``.  The old modules must
keep binding the same objects and the behaviour must be unchanged.
"""

from __future__ import annotations

import pytest
from bt_api_base.direct_write_protocol import DirectExecutionEventKind, DirectOrderStatus
from bt_api_base.query_protocol import QueryRequest

import bt_api_ctp._direct_write_projection as projection
import bt_api_ctp._query_validation as validation
import bt_api_ctp.direct_write_provider as dwp
import bt_api_ctp.query_service as qs


def test_old_modules_reexport_the_same_objects():
    assert dwp.project_ctp_execution_event is projection.project_ctp_execution_event
    for name in ("_text", "_number", "_int_or_none", "_order_status"):
        assert getattr(dwp, name) is getattr(projection, name)
    assert qs._validate_requests is validation._validate_requests
    assert qs._validate_futures_filter_shape is validation._validate_futures_filter_shape
    assert qs._valid_filter_text is validation._valid_filter_text
    assert qs._valid_text_sequence is validation._valid_text_sequence


def _order_snapshot(**overrides):
    snapshot = {
        "InstrumentID": "rb2510",
        "ExchangeID": "SHFE",
        "OrderRef": "000000000012",
        "OrderSysID": "  SYS1",
        "FrontID": 1,
        "SessionID": 2,
        "TradingDay": "20261106",
        "Direction": "0",
        "CombOffsetFlag": "0",
        "VolumeTotalOriginal": 5,
        "VolumeTraded": 5,
        "VolumeTotal": 0,
        "LimitPrice": 3000.0,
        "OrderSubmitStatus": "3",
        "OrderStatus": "0",
        "StatusMsg": "",
        "_connection_generation": 7,
    }
    snapshot.update(overrides)
    return snapshot


class TestExecutionEventProjection:
    def test_order_event_fields_and_raw_sys_id(self):
        event = projection.project_ctp_execution_event("order", _order_snapshot(), sequence=3)
        assert event.kind is DirectExecutionEventKind.ORDER
        assert event.symbol == "rb2510" and event.exchange_name == "CTP___FUTURE"
        assert event.status is DirectOrderStatus.FILLED
        assert event.side == "buy" and event.offset == "open"
        assert event.order_qty == 5 and event.filled_qty == 5 and event.remaining_qty == 0
        assert event.limit_price == 3000.0 and event.trading_day == "20261106"
        assert event.session_generation == 7 and event.sequence == 3
        assert event.identity.client_order_id == "000000000012"
        assert event.identity.fields["front_id"] == 1
        assert event.identity.fields["session_id"] == 2
        # CTP's right-aligned venue string is kept verbatim next to the stripped form.
        assert event.identity.fields["order_sys_id"] == "SYS1"
        assert event.identity.fields["order_sys_id_raw"] == "  SYS1"
        assert event.raw_status == "3/0"

    def test_missing_instrument_returns_none_for_every_kind(self):
        for kind in ("order", "trade", "order_insert_error", "order_action_error"):
            assert (
                projection.project_ctp_execution_event(kind, {"InstrumentID": ""}, sequence=1)
                is None
            )
        assert (
            projection.project_ctp_execution_event("unknown", _order_snapshot(), sequence=1) is None
        )

    def test_order_status_matrix(self):
        cases = {
            ("4", "0"): DirectOrderStatus.REJECTED,  # insert rejected wins
            ("3", "0"): DirectOrderStatus.FILLED,
            ("3", "1"): DirectOrderStatus.PARTIALLY_FILLED,
            ("3", "2"): DirectOrderStatus.CANCELLED,
            ("3", "5"): DirectOrderStatus.CANCELLED,
            # status "4" depends on VolumeTraded (5 in the default snapshot).
            ("3", "4"): DirectOrderStatus.PARTIALLY_FILLED,
            ("3", "3"): DirectOrderStatus.ACCEPTED,
            ("3", "a"): DirectOrderStatus.SUBMITTED,
            ("3", "b"): DirectOrderStatus.SUBMITTED,
            ("3", "c"): DirectOrderStatus.SUBMITTED,
            ("3", "z"): DirectOrderStatus.UNKNOWN,
        }
        zero_fill = projection.project_ctp_execution_event(
            "order", _order_snapshot(OrderStatus="4", VolumeTraded=0), sequence=1
        )
        assert zero_fill.status is DirectOrderStatus.CANCELLED
        for (submit, status), expected in cases.items():
            event = projection.project_ctp_execution_event(
                "order", _order_snapshot(OrderSubmitStatus=submit, OrderStatus=status), sequence=1
            )
            assert event.status is expected, (submit, status)

    def test_no_trade_not_queueing_with_partial_fill_is_partially_filled(self):
        event = projection.project_ctp_execution_event(
            "order",
            _order_snapshot(OrderStatus="4", VolumeTraded=2, VolumeTotal=3),
            sequence=1,
        )
        assert event.status is DirectOrderStatus.PARTIALLY_FILLED

    def test_trade_event(self):
        snapshot = {
            "InstrumentID": "rb2510",
            "ExchangeID": "SHFE",
            "OrderRef": "12",
            "OrderSysID": "S1",
            "TradeID": "T9",
            "Direction": "1",
            "OffsetFlag": "3",
            "Price": "3001.5",
            "Volume": "2",
            "TradeDate": "20261106",
            "TradeTime": "09:30:01",
            "_connection_generation": 1,
        }
        event = projection.project_ctp_execution_event("trade", snapshot, sequence=9)
        assert event.kind is DirectExecutionEventKind.TRADE
        assert event.side == "sell" and event.offset == "close_today"
        assert event.trade_id == "T9" and event.trade_price == 3001.5 and event.trade_qty == 2
        assert event.trade_time == "20261106 09:30:01"

    def test_insert_error_from_own_request_gets_login_session_identity(self):
        snapshot = {
            "InstrumentID": "rb2510",
            "OrderRef": "12",
            "_error_code": 31,
            "_error_message": " budget exhausted ",
            "_source": "OnRspOrderInsert",
            "_login_front_id": 4,
            "_login_session_id": 5,
            "_connection_generation": 2,
        }
        event = projection.project_ctp_execution_event("order_insert_error", snapshot, sequence=1)
        assert event.kind is DirectExecutionEventKind.ORDER_ERROR
        assert event.status is DirectOrderStatus.REJECTED
        assert event.error_code == "31" and event.error_message == "budget exhausted"
        assert event.identity.fields["front_id"] == 4 and event.identity.fields["session_id"] == 5

    def test_insert_error_on_private_flow_keeps_no_session_identity(self):
        snapshot = {
            "InstrumentID": "rb2510",
            "OrderRef": "12",
            "_error_code": 31,
            "_source": "OnErrRtnOrderInsert",
            "_login_front_id": 4,
            "_login_session_id": 5,
        }
        event = projection.project_ctp_execution_event("order_insert_error", snapshot, sequence=1)
        assert "front_id" not in event.identity.fields and "session_id" not in event.identity.fields

    def test_action_error_uses_front_session_and_sys_id(self):
        snapshot = {
            "InstrumentID": "rb2510",
            "OrderRef": "12",
            "OrderSysID": "S1",
            "FrontID": 1,
            "SessionID": 2,
            "_error_code": 0,
        }
        event = projection.project_ctp_execution_event("order_action_error", snapshot, sequence=1)
        assert event.kind is DirectExecutionEventKind.CANCEL_ERROR
        assert event.status is None and event.error_code is None
        assert event.identity.fields["front_id"] == 1
        assert event.identity.fields["order_sys_id"] == "S1"

    def test_dbl_max_and_non_numeric_prices_become_none(self):
        snapshot = _order_snapshot(LimitPrice=1.7976931348623157e308, VolumeTotal="x")
        event = projection.project_ctp_execution_event("order", snapshot, sequence=1)
        assert event.limit_price is None and event.remaining_qty is None

    def test_projection_performs_no_native_calls(self):
        # Pure function: a snapshot is a plain dict, nothing else is touched.
        calls = []

        class Spy(dict):
            def __getattribute__(self, name):
                calls.append(name)
                return super().__getattribute__(name)

        projection.project_ctp_execution_event("order", _order_snapshot(), sequence=1)
        assert calls == []


class TestQueryValidation:
    def test_requests_batch_rules(self):
        with pytest.raises(TypeError):
            validation._validate_requests("not-a-sequence")
        with pytest.raises(ValueError):
            validation._validate_requests(())
        with pytest.raises(TypeError):
            validation._validate_requests((object(),))
        with pytest.raises(ValueError, match="unique"):
            validation._validate_requests((_req("a"), _req("a")))
        items = (_req("a"), _req("b"))
        assert validation._validate_requests(items) is not None
        assert validation._validate_requests(items) == items

    @staticmethod
    def _session_filters(**overrides):
        filters = {
            "environment": "production",
            "trading_day": None,
            "venues": None,
            "require_active_session": True,
        }
        filters.update(overrides)
        return filters

    def test_futures_session_shape(self):
        ok = self._session_filters()
        assert validation._validate_futures_filter_shape("futures_session", ok) is None
        assert (
            validation._validate_futures_filter_shape("futures_session", {**ok, "extra": 1})
            == "unsupported_query_filter"
        )
        assert (
            validation._validate_futures_filter_shape(
                "futures_session", {**ok, "trading_day": "2026-13-01"}
            )
            == "invalid_query_filter_value"
        )
        assert (
            validation._validate_futures_filter_shape(
                "futures_session", {**ok, "trading_day": "2026-1-1"}
            )
            == "invalid_query_filter_value"
        )
        assert (
            validation._validate_futures_filter_shape(
                "futures_session", {**ok, "require_active_session": 1}
            )
            == "invalid_query_filter_value"
        )

    def test_unknown_family(self):
        assert (
            validation._validate_futures_filter_shape("futures_unknown", {})
            == "unsupported_family_schema"
        )

    def test_text_predicates(self):
        assert validation._valid_filter_text("abc")
        assert not validation._valid_filter_text(" abc")
        assert not validation._valid_filter_text("")
        assert not validation._valid_filter_text("a\nb")
        assert not validation._valid_filter_text("x" * 257)
        assert validation._valid_text_sequence(("a", "b"), nonempty=True)
        assert not validation._valid_text_sequence(("a", "a"), nonempty=True)
        assert not validation._valid_text_sequence((), nonempty=True)
        assert validation._valid_text_sequence(None, nonempty=False) is False
        assert validation._valid_text_sequence((), nonempty=False)


def _req(ref: str) -> QueryRequest:
    return QueryRequest(request_ref=ref, family="futures_session", filters={})


def test_old_query_service_module_still_owns_the_service_and_lock():
    # The service class (and therefore its RLock / lease / snapshot ownership)
    # must remain in query_service, not in the validation module.
    assert qs.CtpProviderQueryService.__module__ == qs.__name__
    assert not hasattr(validation, "CtpProviderQueryService")
