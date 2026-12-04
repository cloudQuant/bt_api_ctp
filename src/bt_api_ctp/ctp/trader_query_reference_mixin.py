"""Reference data queries (instruments/products/rates/depth/options) and settlement readback.

Split from ``ctp/client.py``.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from bt_api_ctp.query import (
    QueryResult,
)

from ._client_compat import client_attr as _client_attr
from .client_native_lifecycle import (
    _QUERY_FILTER_UNSET,
)
from .client_runtime_query_models import (
    _progressive_query_wait_limits,
)
from .ctp_structs_query import (
    CThostFtdcQryDepthMarketDataField,
    CThostFtdcQryInstrumentCommissionRateField,
    CThostFtdcQryInstrumentField,
    CThostFtdcQryInstrumentMarginRateField,
    CThostFtdcQryInvestorField,
    CThostFtdcQryOptionInstrCommRateField,
    CThostFtdcQryOptionInstrTradeCostField,
    CThostFtdcQryProductField,
    CThostFtdcQrySettlementInfoConfirmField,
    CThostFtdcQryTradingCodeField,
)

_logger = logging.getLogger("bt_api_ctp.ctp.client")


class _TraderQueryReferenceMixin:
    """Reference data queries (instruments/products/rates/depth/options) and settlement readback."""

    def query_instruments_result(
        self,
        instrument_id="",
        exchange_id="",
        product_id="",
        timeout=5,
        *,
        should_stop: Callable[[], bool] | None = None,
        max_duration: float | None = None,
        deadline_monotonic: float | None = None,
        max_records: int | None = None,
    ) -> QueryResult[Any]:
        """Read all visible instruments with empty filters, including options.

        Native fields are preserved alongside normalized reference metadata.
        Only ``complete=True`` proves the matching terminal packet; visibility
        is limited to the connected front, account and trading day. When
        ``max_duration`` is set, ``timeout`` bounds packet silence and the
        maximum duration remains a hard cap for the whole query.
        ``deadline_monotonic`` optionally supplies the caller's absolute
        monotonic deadline for query-lock and rate waits. It is checked
        immediately before and after the native request call, which cannot be
        interrupted once entered.
        """
        _progressive_query_wait_limits(timeout, max_duration)
        if should_stop is not None and should_stop():
            return self._local_query_failure(
                "instruments", "query_cancelled", completion_origin="local_cancel"
            )
        field = _client_attr("CThostFtdcQryInstrumentField", CThostFtdcQryInstrumentField)()
        intent_filters = {"InstrumentID": str(instrument_id or "")}
        field.InstrumentID = intent_filters["InstrumentID"]
        if exchange_id:
            intent_filters["ExchangeID"] = str(exchange_id)
            field.ExchangeID = intent_filters["ExchangeID"]
        if product_id:
            try:
                intent_filters["ProductID"] = str(product_id)
                field.ProductID = intent_filters["ProductID"]
            except Exception:
                # Do not silently fall back to the potentially expensive,
                # unfiltered instrument query when this native ABI cannot
                # represent ProductID.
                return self._local_query_failure(
                    "instruments",
                    "native_instrument_filter_unsupported:ProductID",
                    unsupported=True,
                    include_query_source=False,
                )
        api = self._api
        method = getattr(api, "ReqQryInstrument", None) if api is not None else None
        return self._execute_query(
            "instruments",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryInstrument", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            should_stop=should_stop,
            max_duration=max_duration,
            deadline_monotonic=deadline_monotonic,
            max_records=max_records,
        )

    def query_instrument(self, instrument_id, exchange_id="", timeout=5):
        return self.query_instruments_result(
            instrument_id=instrument_id, exchange_id=exchange_id, timeout=timeout
        ).first

    def query_products_result(
        self,
        product_class="",
        exchange_id="",
        product_id="",
        timeout=5,
        *,
        should_stop: Callable[[], bool] | None = None,
        max_duration: float | None = None,
        deadline_monotonic: float | None = None,
        max_records: int | None = None,
    ) -> QueryResult[Any]:
        """Read the visible product catalog with optional exact CTP filters.

        Empty filters retain the native all-visible query behavior. A result is
        catalog-complete only when the matching request receives its successful
        terminal callback and no configured record cap is exceeded.
        """
        _progressive_query_wait_limits(timeout, max_duration)
        if should_stop is not None and should_stop():
            return self._local_query_failure(
                "products", "query_cancelled", completion_origin="local_cancel"
            )
        field = _client_attr("CThostFtdcQryProductField", CThostFtdcQryProductField)()
        intent_filters = {
            "ProductClass": str(product_class or ""),
            "ExchangeID": str(exchange_id or ""),
            "ProductID": str(product_id or ""),
        }
        try:
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "products",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQryProduct", None) if api is not None else None
        return self._execute_query(
            "products",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryProduct", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            should_stop=should_stop,
            max_duration=max_duration,
            deadline_monotonic=deadline_monotonic,
            max_records=max_records,
        )

    def query_product(self, product_class="", exchange_id="", product_id="", timeout=5):
        return self.query_products_result(
            product_class=product_class,
            exchange_id=exchange_id,
            product_id=product_id,
            timeout=timeout,
        ).first

    def query_instrument_margin_rate_result(
        self,
        instrument_id,
        exchange_id="",
        hedge_flag=_QUERY_FILTER_UNSET,
        timeout=5,
        *,
        deadline_monotonic: float | None = None,
    ) -> QueryResult[Any]:
        hedge_flag_explicit = hedge_flag is not _QUERY_FILTER_UNSET
        if not hedge_flag_explicit:
            hedge_flag = "1"
        hedge_flag_value = str(hedge_flag or "")
        field = _client_attr(
            "CThostFtdcQryInstrumentMarginRateField", CThostFtdcQryInstrumentMarginRateField
        )()
        intent_filters = {
            "BrokerID": self._bound_broker_id,
            "InvestorID": self._bound_user_id,
            "InstrumentID": str(instrument_id or ""),
            "ExchangeID": str(exchange_id or ""),
            "HedgeFlag": hedge_flag_value,
        }
        try:
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "margin_rate",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQryInstrumentMarginRate", None) if api is not None else None
        return self._execute_query(
            "margin_rate",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryInstrumentMarginRate", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            explicit_request_filters=("HedgeFlag",) if hedge_flag_explicit else (),
            deadline_monotonic=deadline_monotonic,
        )

    def query_instrument_margin_rate(
        self, instrument_id, exchange_id="", hedge_flag=_QUERY_FILTER_UNSET, timeout=5
    ):
        return self.query_instrument_margin_rate_result(
            instrument_id,
            exchange_id=exchange_id,
            hedge_flag=hedge_flag,
            timeout=timeout,
        ).first

    def query_instrument_commission_rate_result(
        self,
        instrument_id,
        exchange_id="",
        timeout=5,
        *,
        deadline_monotonic: float | None = None,
    ) -> QueryResult[Any]:
        """Read instrument commission rates under an optional total query deadline.

        The absolute monotonic deadline bounds query-lane acquisition, rate
        limiting, request start, and callback waiting. A native request already
        entered cannot be interrupted; the deadline is checked immediately
        before and after that call.
        """
        field = _client_attr(
            "CThostFtdcQryInstrumentCommissionRateField", CThostFtdcQryInstrumentCommissionRateField
        )()
        intent_filters = {
            "BrokerID": self._bound_broker_id,
            "InvestorID": self._bound_user_id,
            "InstrumentID": str(instrument_id or ""),
            "ExchangeID": str(exchange_id or ""),
        }
        try:
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "commission_rate",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQryInstrumentCommissionRate", None) if api is not None else None
        return self._execute_query(
            "commission_rate",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryInstrumentCommissionRate", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            deadline_monotonic=deadline_monotonic,
        )

    def query_instrument_commission_rate(self, instrument_id, exchange_id="", timeout=5):
        return self.query_instrument_commission_rate_result(
            instrument_id, exchange_id=exchange_id, timeout=timeout
        ).first

    def query_investor_result(
        self,
        timeout=5,
        *,
        deadline_monotonic: float | None = None,
    ) -> QueryResult[Any]:
        """Read the bound investor's own row (``ReqQryInvestor``, iteration 62).

        The request is filtered to the bound BrokerID/InvestorID.  Rows keep
        only non-personal fields (see ``_QUERY_RECORD_FIELD_ALLOWLIST``).  An
        active investor is one input of trading-permission facts, never a
        permission proof by itself.
        """
        field = _client_attr("CThostFtdcQryInvestorField", CThostFtdcQryInvestorField)()
        intent_filters = {
            "BrokerID": self._bound_broker_id,
            "InvestorID": self._bound_user_id,
        }
        try:
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "investor",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQryInvestor", None) if api is not None else None
        return self._execute_query(
            "investor",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryInvestor", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            deadline_monotonic=deadline_monotonic,
        )

    def query_trading_codes_result(
        self,
        exchange_id="",
        timeout=5,
        *,
        deadline_monotonic: float | None = None,
    ) -> QueryResult[Any]:
        """Read the bound investor's exchange trading codes (``ReqQryTradingCode``).

        ``exchange_id`` is written into the native request and read back as
        request evidence; without it every visible exchange is queried.  A
        venue may still return rows of other exchanges, so callers must match
        ``ExchangeID`` per row.  A trading code is one input of
        trading-permission facts, never a permission proof by itself.
        """
        if type(exchange_id) is not str:
            return self._local_query_failure(
                "trading_code",
                "native_trading_code_filter_invalid",
                unsupported=True,
                include_query_source=False,
            )
        field = _client_attr("CThostFtdcQryTradingCodeField", CThostFtdcQryTradingCodeField)()
        intent_filters = {
            "BrokerID": self._bound_broker_id,
            "InvestorID": self._bound_user_id,
        }
        if exchange_id:
            intent_filters["ExchangeID"] = exchange_id
        try:
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "trading_code",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQryTradingCode", None) if api is not None else None
        return self._execute_query(
            "trading_code",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryTradingCode", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            deadline_monotonic=deadline_monotonic,
        )

    def _query_reference_result(
        self,
        request_type,
        field_type,
        method_name,
        values,
        timeout,
        *,
        max_duration: float | None = None,
        deadline_monotonic: float | None = None,
        max_records: int | None = None,
    ):
        """Build a read request without silently dropping unsupported ABI fields."""
        try:
            field = field_type()
            for name, value in values.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                request_type,
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, method_name, None) if api is not None else None
        return self._execute_query(
            request_type,
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, method_name, field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters={
                name: value for name, value in values.items() if type(value) is str
            },
            request_intent_parameters={
                name: value for name, value in values.items() if type(value) is float
            },
            max_duration=max_duration,
            deadline_monotonic=deadline_monotonic,
            max_records=max_records,
        )

    def query_depth_market_data_result(
        self,
        instrument_id="",
        exchange_id="",
        timeout=5,
        *,
        product_class: str | None = None,
        max_duration: float | None = None,
        deadline_monotonic: float | None = None,
        max_records: int | None = None,
    ) -> QueryResult[Any]:
        """Query TD reference quotes, or all visible quotes with empty filters.

        Raw source timestamps and prices are retained. A successful query is
        not evidence that the quotes are fresh, synchronized or executable.
        ``deadline_monotonic`` is an optional caller-owned absolute monotonic
        deadline for query-lock and rate waits. It is checked immediately
        before and after the native request call, which cannot be interrupted
        once entered.
        """
        if product_class is not None and type(product_class) is not str:
            raise TypeError("product_class must be an exact string or None")
        filters = {
            "InstrumentID": str(instrument_id or ""),
            "ExchangeID": str(exchange_id or ""),
        }
        if product_class is not None:
            filters["ProductClass"] = product_class
        return self._query_reference_result(
            "depth_market_data",
            _client_attr("CThostFtdcQryDepthMarketDataField", CThostFtdcQryDepthMarketDataField),
            "ReqQryDepthMarketData",
            filters,
            timeout,
            max_duration=max_duration,
            deadline_monotonic=deadline_monotonic,
            max_records=max_records,
        )

    def query_option_instrument_trade_cost_result(
        self,
        instrument_id,
        exchange_id="",
        hedge_flag="1",
        input_price=0.0,
        underlying_price=0.0,
        timeout=5,
    ) -> QueryResult[Any]:
        """Read the broker's option trade-cost response for the supplied prices.

        This preserves native FixedMargin/MiniMargin/Royalty fields; it is not
        a portfolio margin calculation. Zero inputs are passed as native zero
        without claiming a current executable price or a known pricing basis.
        """
        prices = {}
        for name, value in (
            ("InputPrice", input_price),
            ("UnderlyingPrice", underlying_price),
        ):
            if isinstance(value, bool):
                raise ValueError(f"{name} must be finite and non-negative")
            price = float(value)
            if not math.isfinite(price) or price < 0:
                raise ValueError(f"{name} must be finite and non-negative")
            prices[name] = price
        return self._query_reference_result(
            "option_trade_cost",
            _client_attr(
                "CThostFtdcQryOptionInstrTradeCostField", CThostFtdcQryOptionInstrTradeCostField
            ),
            "ReqQryOptionInstrTradeCost",
            {
                "BrokerID": self._bound_broker_id,
                "InvestorID": self._bound_user_id,
                "InstrumentID": str(instrument_id or ""),
                "ExchangeID": str(exchange_id or ""),
                "HedgeFlag": str(hedge_flag or ""),
                **prices,
            },
            timeout,
        )

    def query_option_instrument_commission_rate_result(
        self, instrument_id, exchange_id="", timeout=5
    ) -> QueryResult[Any]:
        """Read native option open/close/close-today and strike commission fields."""
        return self._query_reference_result(
            "option_commission_rate",
            _client_attr(
                "CThostFtdcQryOptionInstrCommRateField", CThostFtdcQryOptionInstrCommRateField
            ),
            "ReqQryOptionInstrCommRate",
            {
                "BrokerID": self._bound_broker_id,
                "InvestorID": self._bound_user_id,
                "InstrumentID": str(instrument_id or ""),
                "ExchangeID": str(exchange_id or ""),
            },
            timeout,
        )

    def query_settlement_confirmation_result(
        self,
        timeout=5,
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> QueryResult[Any]:
        if should_stop is not None and should_stop():
            return self._local_query_failure(
                "settlement_confirmation", "query_cancelled", completion_origin="local_cancel"
            )
        field = _client_attr(
            "CThostFtdcQrySettlementInfoConfirmField", CThostFtdcQrySettlementInfoConfirmField
        )()
        intent_filters = {
            "BrokerID": self._bound_broker_id,
            "InvestorID": self._bound_user_id,
        }
        try:
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "settlement_confirmation",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQrySettlementInfoConfirm", None) if api is not None else None
        return self._execute_query(
            "settlement_confirmation",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQrySettlementInfoConfirm", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            should_stop=should_stop,
        )

    def verify_settlement_confirmation(
        self,
        timeout=5,
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> QueryResult[Any]:
        """Read server confirmation and promote this matching session to trading ready."""
        from bt_api_ctp.registered_sim_session import capture_query_session, validate_query_session
        from bt_api_ctp.store_account_session import _valid_settlement_result

        if should_stop is not None and should_stop():
            return self._local_query_failure(
                "settlement_confirmation", "query_cancelled", completion_origin="local_cancel"
            )
        with self._query_state_lock:
            expected_generation = self._connection_generation
            expected_fingerprint = self._account_fingerprint
            expected_trading_day = self._trading_day
            expected_api = self._api
            expected_spi = self._spi
            self._clear_settlement_readback_locked("ctp_execution_gate_settlement_readback_refresh")
            expected_epoch = self._settlement_observation_epoch
        try:
            binding = capture_query_session(self, environment=None)
        except Exception:
            binding = None
        if should_stop is None:
            result = self.query_settlement_confirmation_result(timeout=timeout)
        else:
            result = self.query_settlement_confirmation_result(
                timeout=timeout,
                should_stop=should_stop,
            )
        if result.error_message == "query_cancelled":
            return result
        failure_reason = ""
        if not result.complete:
            failure_reason = "ctp_execution_gate_settlement_readback_incomplete"
        elif result.connection_generation != expected_generation:
            failure_reason = "ctp_execution_gate_settlement_readback_stale_generation"
        elif result.account_fingerprint != expected_fingerprint:
            failure_reason = "ctp_execution_gate_settlement_readback_wrong_account"
        elif (
            binding is None
            or not _valid_settlement_result(result, binding)
            or not validate_query_session(
                self, binding, now_monotonic=_client_attr("time", time).monotonic()
            )
        ):
            failure_reason = "ctp_execution_gate_settlement_readback_untrusted"

        matched = False
        for record in result.records if not failure_reason else ():
            if isinstance(record, dict):
                getter = record.get
            else:

                def getter(name: str, default: Any = "") -> Any:
                    return getattr(record, name, default)

            broker_id = str(getter("BrokerID", "") or "")
            investor_id = str(getter("InvestorID", "") or "")
            trading_day = str(getter("TradingDay", "") or "")
            confirm_date = str(getter("ConfirmDate", "") or "")
            confirmation_day = trading_day or confirm_date
            if (
                broker_id != self._bound_broker_id
                or investor_id != self._bound_user_id
                or not confirmation_day
                or confirmation_day != expected_trading_day
                or (trading_day and confirm_date and trading_day != confirm_date)
            ):
                matched = False
                break
            matched = True

        if not failure_reason and not matched:
            failure_reason = "ctp_execution_gate_settlement_readback_identity_mismatch"

        with self._query_state_lock:
            if not failure_reason and (
                self._connection_generation != expected_generation
                or self._account_fingerprint != expected_fingerprint
                or self._trading_day != expected_trading_day
                or self._api is not expected_api
                or self._spi is not expected_spi
                or self._settlement_observation_epoch != expected_epoch
            ):
                failure_reason = "ctp_execution_gate_settlement_readback_stale_generation"
            if not failure_reason and not self.is_read_only_ready:
                failure_reason = "ctp_execution_gate_settlement_readback_session_not_ready"
            if failure_reason:
                if (
                    self._connection_generation == expected_generation
                    and self._account_fingerprint == expected_fingerprint
                    and self._trading_day == expected_trading_day
                    and self._api is expected_api
                    and self._spi is expected_spi
                    and self._settlement_observation_epoch == expected_epoch
                ):
                    self._clear_settlement_readback_locked(
                        failure_reason,
                        request_id=result.request_id,
                    )
            else:
                self._settlement_state = "confirmed"
                self._settlement_trading_day = expected_trading_day
                self._settlement_connection_generation = expected_generation
                self._settlement_account_fingerprint = expected_fingerprint
                self._settlement_proof_source = "confirmation_query"
                self._settlement_proof_query_request_id = result.request_id
                self._settlement_readback_verified = True
                self._ready = True
                self._last_session_error = {}
        return result

    def _read_direct_settlement_status(
        self, timeout: float = 5.0, *, _include_evidence: bool = False
    ) -> Any:
        """Read a source-bound current-account settlement status without writes.

        Preserve the existing policy: a complete account-filtered empty
        response or rows with only older confirmation dates are unconfirmed.
        This is a local policy, not proof that a venue's query covers a trading
        day or that ConfirmDate maps to it. Any malformed, conflicting, stale,
        or untrusted observation remains unknown.
        """
        from bt_api_ctp.registered_sim_session import capture_query_session, validate_query_session
        from bt_api_ctp.store_account_session import _valid_settlement_result

        def project(status: str, evidence: Any = None) -> Any:
            return (status, evidence) if _include_evidence else status

        with self._query_state_lock:
            self._settlement_observation_epoch += 1
            readback_epoch = self._settlement_observation_epoch
            initial_scope = (
                self._connection_generation,
                self._account_fingerprint,
                self._trading_day,
                self._api,
                self._spi,
            )
        try:
            binding = capture_query_session(self, environment=None)
            with self._query_state_lock:
                expected_api, expected_spi = self._api, self._spi
            result = self.query_settlement_confirmation_result(timeout=timeout)
            source_valid = _valid_settlement_result(result, binding)
            states: set[str] = set()
            if source_valid:
                current_day = (
                    _client_attr("datetime", datetime)
                    .strptime(binding.trading_day, "%Y%m%d")
                    .date()
                )
                if current_day.strftime("%Y%m%d") != binding.trading_day:
                    source_valid = False
                for record in result.records:
                    if not isinstance(record, Mapping):
                        source_valid = False
                        break
                    broker = record.get("BrokerID")
                    investor = record.get("InvestorID")
                    trading_day = record.get("TradingDay") or ""
                    confirm_day = record.get("ConfirmDate") or ""
                    day = trading_day or confirm_day
                    if (
                        broker != binding.broker_id
                        or investor != binding.investor_id
                        or type(day) is not str
                        or len(day) != 8
                        or not day.isascii()
                        or not day.isdigit()
                        or (trading_day and confirm_day and trading_day != confirm_day)
                    ):
                        source_valid = False
                        break
                    parsed = _client_attr("datetime", datetime).strptime(day, "%Y%m%d").date()
                    if parsed.strftime("%Y%m%d") != day or parsed > current_day:
                        source_valid = False
                        break
                    states.add("current" if parsed == current_day else "older")
                if len(states) > 1:
                    source_valid = False
            with self._query_state_lock:
                if (
                    not validate_query_session(
                        self, binding, now_monotonic=_client_attr("time", time).monotonic()
                    )
                    or self._api is not expected_api
                    or self._spi is not expected_spi
                    or self._settlement_observation_epoch != readback_epoch
                ):
                    if (
                        (self._connection_generation, self._account_fingerprint, self._trading_day)
                        == initial_scope[:3]
                        and self._api is initial_scope[3]
                        and self._spi is initial_scope[4]
                        and self._settlement_observation_epoch == readback_epoch
                    ):
                        self._clear_settlement_readback_locked(
                            "ctp_execution_gate_settlement_readback_untrusted"
                        )
                    return project("unknown")
                if not source_valid:
                    self._clear_settlement_readback_locked(
                        "ctp_execution_gate_settlement_readback_untrusted"
                    )
                    return project("unknown")
                if "current" not in states:
                    self._clear_settlement_readback_locked(
                        "ctp_execution_gate_settlement_readback_unconfirmed",
                        request_id=result.request_id,
                    )
                    evidence = (
                        binding,
                        result,
                        expected_api,
                        expected_spi,
                        self._settlement_observation_epoch,
                    )
                    return project("unconfirmed", evidence)
                self._settlement_state = "confirmed"
                self._settlement_trading_day = binding.trading_day
                self._settlement_connection_generation = binding.connection_generation
                self._settlement_account_fingerprint = binding.account_fingerprint
                self._settlement_proof_source = "confirmation_query"
                self._settlement_proof_query_request_id = result.request_id
                self._settlement_readback_verified = True
                self._ready = True
                self._last_session_error = {}
                if not self.is_trading_ready:
                    return project("unknown")
                evidence = (
                    binding,
                    result,
                    expected_api,
                    expected_spi,
                    self._settlement_observation_epoch,
                )
                return project("confirmed", evidence)
        except Exception:
            with self._query_state_lock:
                if (
                    (self._connection_generation, self._account_fingerprint, self._trading_day)
                    == initial_scope[:3]
                    and self._api is initial_scope[3]
                    and self._spi is initial_scope[4]
                    and self._settlement_observation_epoch == readback_epoch
                ):
                    self._clear_settlement_readback_locked(
                        "ctp_execution_gate_settlement_readback_untrusted"
                    )
            return project("unknown")
