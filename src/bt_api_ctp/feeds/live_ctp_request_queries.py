"""Query, order dispatch, and exchange-metadata mixin for ``CtpRequestData``.

Split from ``live_ctp_feed.py`` so account/position/order/instrument query methods
and native order/cancel wrappers stay separated from connection lifecycle and
execution-gate management.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import Any

from bt_api_base.containers.orders.order import OrderStatus
from bt_api_base.containers.requestdatas.request_data import RequestData

from bt_api_ctp.containers.ctp.ctp_account import CtpAccountData
from bt_api_ctp.containers.ctp.ctp_order import CtpOrderData
from bt_api_ctp.containers.ctp.ctp_position import CtpPositionData
from bt_api_ctp.containers.ctp.ctp_position_evidence import (
    CtpPositionEvidence,
    CtpPositionEvidenceError,
    build_ctp_position_evidence,
)
from bt_api_ctp.containers.ctp.ctp_trade import CtpTradeData
from bt_api_ctp.ctp import client as ctp_client
from bt_api_ctp.ctp.ctp_structs_order import (
    CThostFtdcInputOrderActionField,
    CThostFtdcInputOrderField,
)
from bt_api_ctp.ctp_env_selector import verify_official_simnow_profile
from bt_api_ctp.errors import CtpOrderSubmissionOutcomeUnknown
from bt_api_ctp.instrument import (
    build_ctp_instrument_spec,
    ctp_instrument_evidence_errors,
    ctp_query_bundle_errors,
)
from bt_api_ctp.query import QueryResult

from .live_ctp_helpers import (
    CTP_DIRECTION_FLAG,
    CTP_OFFSET_FLAG,
    _get_ctp_field_to_dict,
    _is_exact_ctp_order_ref,
    _positive_ctp_price,
    _positive_int_lot,
    _query_evidence,
    _safe_native_return_type_name,
)


class _CtpRequestQueriesMixin:
    """Query, order submission/cancellation, and session-inspection methods for ``CtpRequestData``."""

    def _make_request_data(
        self, data_list, request_type, symbol_name=None, extra_data=None, status=True
    ):
        payload = extra_data.copy() if extra_data else {}
        payload.setdefault("exchange_name", self.exchange_name)
        payload.setdefault("symbol_name", symbol_name or "")
        payload.setdefault("asset_type", self.asset_type)
        payload.setdefault("request_type", request_type)
        request = RequestData(data_list, payload, status=status)
        request.data = data_list
        request.has_been_init_data = True
        return request

    def get_account(self, symbol=None, extra_data=None, **kwargs):
        self._ensure_connected()
        trader = self._trader
        if trader is None:
            return self._make_request_data([], "get_account", symbol, extra_data, status=False)
        result = trader.query_account_result(timeout=kwargs.get("timeout", 5))
        payload = dict(extra_data or {})
        payload.update(_query_evidence(result))
        rows = [
            CtpAccountData(_get_ctp_field_to_dict()(raw), symbol, self.asset_type, True)
            for raw in result.records
        ]
        snapshot_complete = result.complete and len(rows) == 1
        payload["account_snapshot_complete"] = snapshot_complete
        if result.complete and not rows:
            payload["account_snapshot_error"] = "complete_query_returned_no_account"
        elif result.complete and len(rows) > 1:
            payload["account_snapshot_error"] = "complete_query_returned_multiple_accounts"
        return self._make_request_data(
            rows if snapshot_complete else [],
            "get_account",
            symbol,
            payload,
            status=snapshot_complete,
        )

    def get_balance(self, symbol=None, extra_data=None, **kwargs):
        return self.get_account(symbol, extra_data, **kwargs)

    def get_position(self, symbol=None, extra_data=None, **kwargs):
        self._ensure_connected()
        trader = self._trader
        if trader is None:
            return self._make_request_data([], "get_position", symbol, extra_data, status=False)
        result = trader.query_positions_result(timeout=kwargs.get("timeout", 5))
        payload = dict(extra_data or {})
        payload.update(_query_evidence(result))
        rows = []
        for raw in result.records:
            data = _get_ctp_field_to_dict()(raw)
            rows.append(
                CtpPositionData(data, data.get("InstrumentID", symbol), self.asset_type, True)
            )
        return self._make_request_data(
            rows if result.complete else [],
            "get_position",
            symbol,
            payload,
            status=result.complete,
        )

    def get_tick(self, symbol, extra_data=None, **kwargs):
        return self._make_request_data([], "get_tick", symbol, extra_data, status=False)

    def get_depth(self, symbol, count=5, extra_data=None, **kwargs):
        return self._make_request_data([], "get_depth", symbol, extra_data, status=False)

    def get_kline(self, symbol, period, count=100, extra_data=None, **kwargs):
        return self._make_request_data([], "get_kline", symbol, extra_data, status=False)

    def make_order(
        self,
        symbol,
        volume,
        price=None,
        order_type="buy-limit",
        offset="open",
        post_only=False,
        client_order_id=None,
        extra_data=None,
        **kwargs,
    ):
        return self._make_order_native(
            symbol,
            volume,
            price,
            order_type,
            offset,
            post_only,
            client_order_id,
            extra_data,
            **kwargs,
        )

    def _make_order_native(
        self,
        symbol,
        volume,
        price=None,
        order_type="buy-limit",
        offset="open",
        post_only=False,
        client_order_id=None,
        extra_data=None,
        **kwargs,
    ):
        execution_capability = kwargs.pop("_execution_capability", None)
        if (
            self._sdk_write_admission_active is True or self.sdk_write_admission_active() is True
        ) and any(
            kwargs.get(name) is not None
            for name in (
                "runtime_order_id",
                "managed_intent_id",
                "runtime_action_id",
                "managed_cancel_intent_id",
            )
        ):
            raise ctp_client.CtpExecutionGateError("ctp_sdk_managed_identity_forbidden")
        exchange_id = kwargs.get("exchange_id", "")
        self._ensure_execution_permitted(execution_capability, symbol, exchange_id)
        if not _is_exact_ctp_order_ref(client_order_id):
            raise ValueError("managed CTP orders require an exact 12-digit ASCII client_order_id")
        self._ensure_trading_ready()
        trader = self._trader
        if trader is None:
            return self._make_request_data([], "make_order", symbol, extra_data, status=False)
        self._ensure_execution_permitted(execution_capability, symbol, exchange_id)
        try:
            side, order_kind = str(order_type or "").lower().split("-", 1)
        except ValueError as exc:
            raise ValueError(
                f"CTP order_type must be '<buy|sell>-limit' (got {order_type!r})."
            ) from exc
        if side not in CTP_DIRECTION_FLAG:
            raise ValueError(f"CTP order side must be buy or sell (got {side!r}).")
        if order_kind != "limit":
            raise ValueError(
                f"CTP order kind {order_kind!r} is unsupported; use a positive-price limit order."
            )
        offset_text = str(offset or "open").lower()
        if offset_text not in CTP_OFFSET_FLAG:
            raise ValueError(f"CTP order offset {offset!r} is unsupported.")
        order_volume = _positive_int_lot(volume, "volume")
        hedge_flag = kwargs.get("hedge_flag", "1")
        if type(hedge_flag) is not str or hedge_flag not in {"1", "2", "3", "5", "6", "7"}:
            raise ValueError("CTP hedge_flag must be a supported single-character CTP flag")
        direction = CTP_DIRECTION_FLAG[side]
        offset_flag = CTP_OFFSET_FLAG[offset_text]
        field = CThostFtdcInputOrderField()
        field.BrokerID = self.broker_id
        field.InvestorID = self.user_id
        field.UserID = self.user_id
        field.InstrumentID = symbol
        if exchange_id:
            field.ExchangeID = exchange_id
        field.Direction = direction
        field.CombOffsetFlag = offset_flag
        field.CombHedgeFlag = hedge_flag
        field.VolumeTotalOriginal = order_volume
        field.MinVolume = 1
        field.ForceCloseReason = "0"
        field.IsAutoSuspend = 0
        field.UserForceClose = 0
        field.ContingentCondition = "1"
        limit_price = _positive_ctp_price(price)
        field.OrderPriceType = "2"
        field.TimeCondition = "3"
        field.VolumeCondition = "1"
        time_in_force = str(kwargs.get("time_in_force") or kwargs.get("tif") or "GFD").upper()
        if time_in_force == "DAY":
            time_in_force = "GFD"
        if time_in_force != "GFD":
            raise ValueError(
                f"CTP time_in_force {time_in_force!r} is unsupported; iteration 22 requires GFD."
            )
        field.LimitPrice = limit_price
        field.OrderRef = client_order_id
        next_req_id = trader._next_request_id()
        if type(next_req_id) is not int or next_req_id <= 0:
            raise ctp_client.CtpExecutionGateError(
                "ctp_execution_gate_order_insert_request_id_invalid"
            )
        field.RequestID = next_req_id
        submit = getattr(trader, "submit_order_insert", None)
        if callable(submit):
            submit_kwargs = {"execution_capability": execution_capability}
            if self._execution_bound_profile == "config_front_pair":
                submit_kwargs.update(
                    runtime_order_id=kwargs.get("runtime_order_id"),
                    managed_intent_id=kwargs.get("managed_intent_id"),
                )
            ret = submit(
                field,
                next_req_id,
                **submit_kwargs,
            )
        else:
            # Do not preserve a raw ``ReqOrderInsert`` compatibility fallback:
            # it would bypass the locked final gate in ``TraderClient`` after
            # the feed has validated its initial authorization.
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_native_contract_unavailable")
        if type(ret) is not int:
            raise CtpOrderSubmissionOutcomeUnknown(
                client_order_id=client_order_id,
                request_id=next_req_id,
                native_return_type=_safe_native_return_type_name(ret),
            )
        order_dict = _get_ctp_field_to_dict()(field)
        order_dict["_ret"] = ret
        order_dict["FrontID"] = getattr(trader, "_front_id", 0)
        order_dict["SessionID"] = getattr(trader, "_session_id", 0)
        if ret != 0:
            return self._make_request_data([], "make_order", symbol, extra_data, status=False)
        return self._make_request_data(
            [
                CtpOrderData._from_local_submit_return(
                    order_dict,
                    symbol,
                    self.asset_type,
                    True,
                    return_code=ret,
                )
            ],
            "make_order",
            symbol,
            extra_data,
        )

    def cancel_order(self, symbol, order_id=None, extra_data=None, **kwargs):
        return self._cancel_order_native(symbol, order_id, extra_data, **kwargs)

    def _cancel_order_native(self, symbol, order_id=None, extra_data=None, **kwargs):
        execution_capability = kwargs.pop("_execution_capability", None)
        if (
            self._sdk_write_admission_active is True or self.sdk_write_admission_active() is True
        ) and any(
            kwargs.get(name) is not None
            for name in (
                "runtime_order_id",
                "managed_intent_id",
                "runtime_action_id",
                "managed_cancel_intent_id",
            )
        ):
            raise ctp_client.CtpExecutionGateError("ctp_sdk_managed_identity_forbidden")
        exchange_id = kwargs.get("exchange_id", "")
        runtime_order_id = kwargs.get("runtime_order_id")
        managed_intent_id = kwargs.get("managed_intent_id")
        runtime_action_id = kwargs.get("runtime_action_id")
        managed_cancel_intent_id = kwargs.get("managed_cancel_intent_id")
        managed_cancel = ctp_client._validate_managed_cancel_identity(
            runtime_order_id=runtime_order_id,
            managed_intent_id=managed_intent_id,
            runtime_action_id=runtime_action_id,
            managed_cancel_intent_id=managed_cancel_intent_id,
        )
        order_ref = kwargs.get("order_ref", "")
        front_id = kwargs.get("front_id", 0)
        session_id = kwargs.get("session_id", 0)
        if managed_cancel:
            ctp_client._validate_managed_cancel_target_values(
                order_ref=order_ref,
                order_sys_id=order_id,
                exchange_id=exchange_id,
                front_id=front_id,
                session_id=session_id,
            )
        self._ensure_execution_permitted(execution_capability, symbol, exchange_id)
        self._ensure_trading_ready()
        trader = self._trader
        if trader is None:
            return self._make_request_data([], "cancel_order", symbol, extra_data, status=False)
        self._ensure_execution_permitted(execution_capability, symbol, exchange_id)
        field = CThostFtdcInputOrderActionField()
        field.BrokerID = self.broker_id
        field.InvestorID = self.user_id
        field.InstrumentID = symbol
        field.ActionFlag = "0"
        if exchange_id:
            field.ExchangeID = exchange_id
        if managed_cancel:
            field.UserID = self.user_id
            field.ExchangeID = exchange_id
            field.OrderRef = order_ref
            field.OrderSysID = order_id
            field.FrontID = front_id
            field.SessionID = session_id
        elif order_id:
            field.OrderSysID = str(order_id)
        if not managed_cancel and order_ref:
            field.OrderRef = str(order_ref)
            field.FrontID = int(front_id) if front_id else trader._front_id
            field.SessionID = int(session_id) if session_id else trader._session_id
        request_id = trader._next_request_id()
        field.RequestID = request_id
        field.OrderActionRef = request_id
        submit = getattr(trader, "submit_order_action", None)
        if callable(submit):
            submit_kwargs = {"execution_capability": execution_capability}
            if managed_cancel:
                submit_kwargs.update(
                    runtime_order_id=runtime_order_id,
                    managed_intent_id=managed_intent_id,
                    runtime_action_id=runtime_action_id,
                    managed_cancel_intent_id=managed_cancel_intent_id,
                )
            ret = submit(field, request_id, **submit_kwargs)
        else:
            # See the insert path above.  A cancellation is also a real CTP
            # write and must cross the typed, locked native gate.
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_native_contract_unavailable")
        return self._make_request_data(
            [_get_ctp_field_to_dict()(field)],
            "cancel_order",
            symbol,
            extra_data,
            status=(ret == 0),
        )

    def query_order(self, symbol=None, order_id=None, extra_data=None, **kwargs):
        trader = self._trader
        if trader is None or not getattr(trader, "is_read_only_ready", False):
            return self._make_request_data([], "query_order", symbol, extra_data, status=False)
        result = trader.query_orders_result(
            instrument_id=symbol or "",
            exchange_id=kwargs.get("exchange_id", ""),
            order_sys_id=order_id or "",
            timeout=kwargs.get("timeout", 5),
        )
        payload = dict(extra_data or {})
        payload.update(_query_evidence(result))
        rows = []
        for raw in result.records:
            data = raw if isinstance(raw, dict) else _get_ctp_field_to_dict()(raw)
            # OrderRef is local to a front/session and is not an OrderSysID.
            # The native query filters OrderSysID; filter the alternative
            # client reference here before returning public order containers.
            if any(
                kwargs.get(key) is not None and str(data.get(native_key, "")) != str(kwargs[key])
                for key, native_key in (
                    ("order_ref", "OrderRef"),
                    ("front_id", "FrontID"),
                    ("session_id", "SessionID"),
                )
            ):
                continue
            rows.append(CtpOrderData(data, data.get("InstrumentID", symbol), self.asset_type, True))
        return self._make_request_data(
            rows if result.complete else [],
            "query_order",
            symbol,
            payload,
            status=result.complete,
        )

    def get_open_orders(self, symbol=None, extra_data=None, **kwargs):
        response = self.query_order(symbol=symbol, extra_data=extra_data, **kwargs)
        if not response.get_status():
            return self._make_request_data(
                [],
                "get_open_orders",
                symbol,
                response.get_extra_data(),
                status=False,
            )
        rows = []
        for row in response.get_data() or []:
            order = row.init_data()
            if order.get_order_status() in {
                OrderStatus.COMPLETED,
                OrderStatus.CANCELED,
                OrderStatus.REJECTED,
                OrderStatus.EXPIRED,
                OrderStatus.MMP_CANCELED,
                OrderStatus.EXPIRED_IN_MATCH,
            }:
                continue
            if int(order.volume_total or 0) > 0:
                rows.append(order)
        return self._make_request_data(rows, "get_open_orders", symbol, response.get_extra_data())

    def get_deals(
        self,
        symbol=None,
        count=100,
        start_time=None,
        end_time=None,
        extra_data=None,
        **kwargs,
    ):
        trader = self._trader
        if trader is None or not getattr(trader, "is_read_only_ready", False):
            return self._make_request_data([], "get_deals", symbol, extra_data, status=False)
        result = trader.query_trades_result(
            instrument_id=symbol or "",
            exchange_id=kwargs.get("exchange_id", ""),
            trade_id=kwargs.get("trade_id", ""),
            start_time=start_time or "",
            end_time=end_time or "",
            timeout=kwargs.get("timeout", 5),
        )
        payload = dict(extra_data or {})
        payload.update(_query_evidence(result))
        rows = []
        for raw in result.records:
            data = raw if isinstance(raw, dict) else _get_ctp_field_to_dict()(raw)
            rows.append(CtpTradeData(data, data.get("InstrumentID", symbol), self.asset_type, True))
        total_records = len(rows)
        truncated = False
        if count is not None:
            limit = max(int(count), 0)
            truncated = total_records > limit
            rows = rows[-limit:] if limit else []
        snapshot_complete = result.complete and not truncated
        payload.update(
            trade_snapshot_complete=snapshot_complete,
            trade_record_count=total_records,
            returned_trade_record_count=len(rows),
            records_truncated=truncated,
            evidence_complete=snapshot_complete,
        )
        return self._make_request_data(
            rows if snapshot_complete else [],
            "get_deals",
            symbol,
            payload,
            status=snapshot_complete,
        )

    def get_instruments(self, symbol=None, extra_data=None, **kwargs):
        self._ensure_connected()
        trader = self._trader
        if trader is None:
            return self._make_request_data([], "get_instruments", symbol, extra_data, status=False)
        query_kwargs = {
            "instrument_id": symbol or "",
            "exchange_id": kwargs.get("exchange_id", ""),
            "timeout": kwargs.get("timeout", 5),
        }
        product_id = kwargs.get("product_id", "")
        if product_id:
            query_kwargs["product_id"] = product_id
        result = trader.query_instruments_result(**query_kwargs)
        payload = dict(extra_data or {})
        payload.update(_query_evidence(result))
        rows = [
            raw if isinstance(raw, dict) else _get_ctp_field_to_dict()(raw)
            for raw in result.records
        ]
        return self._make_request_data(
            rows if result.complete else [],
            "get_instruments",
            symbol,
            payload,
            status=result.complete,
        )

    def get_instrument_margin_rate(self, symbol, extra_data=None, **kwargs):
        self._ensure_connected()
        result = self._trader.query_instrument_margin_rate_result(
            symbol,
            exchange_id=kwargs.get("exchange_id", ""),
            hedge_flag=kwargs.get("hedge_flag", "1"),
            timeout=kwargs.get("timeout", 5),
        )
        payload = dict(extra_data or {})
        payload.update(_query_evidence(result))
        rows = [
            raw if isinstance(raw, dict) else _get_ctp_field_to_dict()(raw)
            for raw in result.records
        ]
        return self._make_request_data(
            rows if result.complete else [],
            "get_instrument_margin_rate",
            symbol,
            payload,
            status=result.complete,
        )

    def get_instrument_commission_rate(self, symbol, extra_data=None, **kwargs):
        self._ensure_connected()
        result = self._trader.query_instrument_commission_rate_result(
            symbol,
            exchange_id=kwargs.get("exchange_id", ""),
            timeout=kwargs.get("timeout", 5),
        )
        payload = dict(extra_data or {})
        payload.update(_query_evidence(result))
        rows = [
            raw if isinstance(raw, dict) else _get_ctp_field_to_dict()(raw)
            for raw in result.records
        ]
        return self._make_request_data(
            rows if result.complete else [],
            "get_instrument_commission_rate",
            symbol,
            payload,
            status=result.complete,
        )

    def get_exchange_info(self, symbol=None, extra_data=None, **kwargs):
        """Bridge terminal instrument/margin/fee queries to one strict public spec."""
        if not symbol:
            response = self.get_instruments(symbol=None, extra_data=extra_data, **kwargs)
            payload = dict(response.get_extra_data() or {})
            payload.update(
                metadata_complete=False,
                metadata_evidence="instrument_enumeration_has_no_account_fee_or_margin_join",
            )
            records = []
            for raw in response.get_data() or []:
                record = dict(raw) if isinstance(raw, dict) else _get_ctp_field_to_dict()(raw)
                record.update(metadata_complete=False, evidence_complete=False)
                records.append(record)
            return self._make_request_data(
                records,
                "get_exchange_info",
                symbol,
                payload,
                status=response.get_status(),
            )

        text = str(symbol).strip()
        exchange_id = str(kwargs.get("exchange_id") or "").strip().upper()
        instrument = text
        for separator in (".", "_"):
            if separator not in text:
                continue
            left, right = (part.strip() for part in text.split(separator, 1))
            if left.upper() in {"SHFE", "DCE", "CZCE", "CFFEX", "INE", "GFEX"}:
                exchange_id, instrument = left.upper(), right
            elif right.upper() in {"SHFE", "DCE", "CZCE", "CFFEX", "INE", "GFEX"}:
                instrument, exchange_id = left, right.upper()
            break

        timeout = kwargs.get("timeout", 5)
        hedge_flag = kwargs.get("hedge_flag", "1")
        instrument_result = self.query_instruments_result(
            instrument_id=instrument,
            exchange_id=exchange_id,
            timeout=timeout,
        )
        margin_result = self.query_instrument_margin_rate_result(
            instrument,
            exchange_id=exchange_id,
            hedge_flag=hedge_flag,
            timeout=timeout,
        )
        commission_result = self.query_instrument_commission_rate_result(
            instrument,
            exchange_id=exchange_id,
            timeout=timeout,
        )
        results = (instrument_result, margin_result, commission_result)
        payload = dict(extra_data or {})
        payload["component_queries"] = {
            result.request_type: result.as_dict(include_records=False) for result in results
        }
        record_complete = all(result.complete and len(result.records) == 1 for result in results)
        session_getter = getattr(self._trader, "get_session_state", None)
        current_session = session_getter() if callable(session_getter) else None
        bundle_errors = ctp_query_bundle_errors(results, current_session=current_session)
        if not record_complete or bundle_errors:
            payload["metadata_error"] = (
                "query_record_incomplete" if not record_complete else ",".join(bundle_errors)
            )
            payload.update(metadata_complete=False, evidence_complete=False)
            return self._make_request_data([], "get_exchange_info", text, payload, status=False)

        spec = build_ctp_instrument_spec(
            instrument,
            exchange_id,
            instrument_result.records[0],
            margin_result.records[0],
            commission_result.records[0],
        )
        evidence_errors = ctp_instrument_evidence_errors(
            instrument,
            exchange_id,
            instrument_result.records[0],
            margin_result.records[0],
            commission_result.records[0],
        )
        metadata_complete = not evidence_errors
        if evidence_errors:
            payload["metadata_error"] = ",".join(evidence_errors)
        spec.update(
            symbol=text,
            instrument=instrument,
            metadata_complete=metadata_complete,
            evidence_complete=metadata_complete,
        )
        payload.update(
            metadata_complete=metadata_complete,
            evidence_complete=metadata_complete,
        )
        return self._make_request_data(
            [spec] if metadata_complete else [],
            "get_exchange_info",
            text,
            payload,
            status=metadata_complete,
        )

    @property
    def trader_client(self):
        return self._trader

    def get_verified_stream_configuration(self, parameters: Mapping[str, Any]) -> dict[str, str]:
        """Return provider-verified settings for the associated stream clients."""
        from bt_api_ctp.stream_configuration import verified_stream_configuration

        return verified_stream_configuration(self, parameters)

    def get_environment_info(self) -> dict[str, Any]:
        profile = str(self.ctp_env_profile or "").strip()
        binding_is_current = (
            profile == self._execution_bound_profile
            and str(self.ctp_environment or "").strip() == self._execution_bound_environment
            and str(self.td_front or "").strip() == self._execution_bound_td_front
            and str(self.md_front or "").strip() == self._execution_bound_md_front
            and str(self.broker_id or "").strip() == self._execution_bound_broker_id
            and str(self.user_id or "").strip() == self._execution_bound_user_id
        )
        official_simnow = bool(
            binding_is_current
            and self._execution_bound_environment == "simnow"
            and profile
            and verify_official_simnow_profile(
                self._execution_bound_td_front,
                self._execution_bound_md_front,
                profile,
            )
        )
        return {
            "environment": "demo" if official_simnow else "unknown",
            "simulated": True if official_simnow else None,
            "verified": official_simnow,
            "profile": profile,
            "readiness": self.ctp_env_readiness,
        }

    def get_session_state(self) -> dict[str, Any]:
        if self._trader is None:
            return {
                "connected": False,
                "auth_state": "disconnected",
                "login_state": "disconnected",
                "settlement_state": "unknown",
                "read_only_ready": False,
                "trading_ready": False,
                "settlement_readback_verified": False,
                "request_counts": ctp_client.empty_ctp_request_counts(),
                "environment_profile": self.ctp_env_profile,
                "environment_readiness": self.ctp_env_readiness,
            }
        result = self._trader.get_session_state()
        result.update(
            environment_profile=self.ctp_env_profile,
            environment_readiness=self.ctp_env_readiness,
        )
        return result

    def get_query_session_scope(self) -> Any:
        """Return the client's opaque scope for strict query evidence."""

        self._ensure_connected()
        trader = getattr(self, "_trader", None)
        method = getattr(trader, "get_query_session_scope", None)
        if trader is None or not callable(method):
            raise CtpPositionEvidenceError("position_session_scope_untrusted")
        return method()

    def get_request_counts(self) -> dict[str, int]:
        if self._trader is None:
            return ctp_client.empty_ctp_request_counts()
        return self._trader.get_request_counts()

    def confirm_settlement(
        self,
        timeout: float = 5.0,
        *,
        _execution_capability: object | None = None,
        _settlement_authorization: object | None = None,
    ) -> bool:
        with self._connect_lock:
            self._ensure_read_only_connection_safe()
            settlement_authorization, environment = self._ensure_settlement_confirmation_permitted(
                _execution_capability, _settlement_authorization
            )
            return bool(
                self._trader.confirm_settlement(
                    timeout=timeout,
                    _execution_capability=_execution_capability,
                    _settlement_authorization=settlement_authorization,
                    _settlement_environment_profile=environment["environment_profile"],
                    _settlement_environment_verified=environment["environment_verified"],
                )
            )

    def verify_settlement_confirmation(self, timeout: float = 5.0) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.verify_settlement_confirmation(timeout=timeout)

    def query_account_result(self, timeout: float = 5.0) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_account_result(timeout=timeout)

    def query_positions_result(
        self,
        timeout: float = 5.0,
        *,
        instrument_id: str = "",
        exchange_id: str = "",
    ) -> QueryResult[Any]:
        """Whole-account positions, or one instrument when filters are given.

        Filters are forwarded to the native request only when supplied, so the
        unfiltered whole-account call is unchanged (D62-11a).
        """
        self._ensure_connected()
        if not instrument_id and not exchange_id:
            return self._trader.query_positions_result(timeout=timeout)
        return self._trader.query_positions_result(
            timeout=timeout, instrument_id=instrument_id, exchange_id=exchange_id
        )

    def query_positions_evidence(
        self, timeout: float = 5.0, ttl_seconds: float = 5.0
    ) -> CtpPositionEvidence:
        """Return strict immutable evidence from the public positions query.

        The feed obtains the query and current session scope through the
        existing read-only APIs.  It never submits an order and does not
        accept caller supplied account/day identity, so an empty result can be
        promoted to a flat-account fact only when the terminal QueryResult and
        current session agree.
        """

        self._ensure_connected()
        try:
            if isinstance(ttl_seconds, bool):
                raise ValueError
            ttl = float(ttl_seconds)
        except (TypeError, ValueError):
            ttl = float("nan")
        if not isfinite(ttl) or ttl <= 0:
            raise CtpPositionEvidenceError("position_query_expiry_invalid")
        result = self.query_positions_result(timeout=timeout)
        session_scope = self.get_query_session_scope()
        now = datetime.now(UTC)
        monotonic_now = time.monotonic()
        source = result.query_source
        try:
            expires = source.completed_at_utc + timedelta(seconds=ttl)
            monotonic_expires = source.completed_monotonic + ttl
        except (AttributeError, TypeError):
            expires = now + timedelta(seconds=ttl)
            monotonic_expires = monotonic_now + ttl
        return build_ctp_position_evidence(
            result,
            session_state=session_scope,
            now_utc=now,
            expires_at_utc=expires,
            monotonic_now=monotonic_now,
            monotonic_expires_at=monotonic_expires,
        )

    def query_orders_result(self, **kwargs: Any) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_orders_result(**kwargs)

    def query_trades_result(self, **kwargs: Any) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_trades_result(**kwargs)

    def query_instruments_result(
        self,
        instrument_id: str = "",
        exchange_id: str = "",
        product_id: str = "",
        timeout: float = 5,
        **kwargs: Any,
    ) -> QueryResult[Any]:
        self._ensure_connected()
        query_kwargs = {
            "instrument_id": instrument_id,
            "exchange_id": exchange_id,
            "timeout": timeout,
            **kwargs,
        }
        if product_id:
            query_kwargs["product_id"] = product_id
        return self._trader.query_instruments_result(**query_kwargs)

    def query_instrument_margin_rate_result(self, *args: Any, **kwargs: Any) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_instrument_margin_rate_result(*args, **kwargs)

    def query_instrument_commission_rate_result(
        self, *args: Any, **kwargs: Any
    ) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_instrument_commission_rate_result(*args, **kwargs)

    def query_settlement_confirmation_result(self, **kwargs: Any) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_settlement_confirmation_result(**kwargs)

    def query_investor_result(self, **kwargs: Any) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_investor_result(**kwargs)

    def query_trading_codes_result(self, **kwargs: Any) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_trading_codes_result(**kwargs)

    def query_depth_market_data_result(self, **kwargs: Any) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_depth_market_data_result(**kwargs)

    def query_option_instrument_trade_cost_result(
        self, *args: Any, **kwargs: Any
    ) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_option_instrument_trade_cost_result(*args, **kwargs)

    def query_option_instrument_commission_rate_result(
        self, *args: Any, **kwargs: Any
    ) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_option_instrument_commission_rate_result(*args, **kwargs)
