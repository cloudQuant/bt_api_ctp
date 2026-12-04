"""Trader SPI adapter, callback fencing, and capture custody registries.

Split from ``ctp/client.py`` so ``_TraderSpi``, SPI callback decorators, and
capture-custody registrations stay cleanly separated from ``TraderClient``.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from functools import wraps
from typing import Any
from urllib.parse import urlsplit

from ._client_compat import client_attr as _client_attr
from .client_native_lifecycle import (
    _TRADER_LOGIN_CLOCK_SEAL,
    _TRADER_LOGIN_IDENTITY_SEAL,
)
from .client_runtime_query_models import (
    _native_callback_flag,
    _native_text_field,
    _rsp_error,
    _snapshot_ctp_field,
)
from .client_trader_ingress_helpers import (
    _TraderLoginClockObservation,
    _TraderLoginError,
    _TraderLoginIdentityObservation,
)
from .ctp_trader_api import CThostFtdcTraderSpi
from .session_relogin import should_log_refusal, transient_provider_refusal

_logger = logging.getLogger("bt_api_ctp.ctp.client")


def _error_capture_scoped(callback):
    """Finish captured error leases even if later handler work fails."""

    @wraps(callback)
    def scoped(owner, *args, **kwargs):
        client = owner._c if isinstance(owner, _client_attr("_TraderSpi", _TraderSpi)) else owner
        with client._error_capture_scope():
            return callback(owner, *args, **kwargs)

    return scoped


def _direct_login_capture_scoped(callback):
    """Track direct login capture until the original callback actually returns."""

    @wraps(callback)
    def scoped(spi, *args, **kwargs):
        with spi._c._direct_login_capture_scope():
            return callback(spi, *args, **kwargs)

    return scoped


def _fence_trader_spi_callback(callback):
    is_trade_return = callback.__name__ == "OnRtnTrade"
    return_callbacks = {
        "OnRtnOrder": ("order", ("pOrder",)),
        "OnRtnTrade": ("trade", ("pTrade",)),
        "OnRspOrderInsert": (
            "insert_response",
            ("pInputOrder", "pRspInfo", "nRequestID", "bIsLast"),
        ),
        "OnErrRtnOrderInsert": ("insert_error", ("pInputOrder", "pRspInfo")),
        "OnRspOrderAction": (
            "action_response",
            ("pInputOrderAction", "pRspInfo", "nRequestID", "bIsLast"),
        ),
        "OnErrRtnOrderAction": ("action_error", ("pOrderAction", "pRspInfo")),
    }
    return_spec = return_callbacks.get(callback.__name__)
    return_kind = return_spec[0] if return_spec else None

    @wraps(callback)
    def guarded(self, *args, **kwargs):
        client = self._c
        with client._query_state_lock:
            client._callback_inflight_refs += 1
            current = self._is_current_locked()
            trade_scope = client._trade_callback_scope_locked() if current and return_kind else None
            if return_kind and client._gateway_return_buffer is not None:
                names = return_spec[1]
                try:
                    if (
                        len(args) > len(names)
                        or any(name not in names for name in kwargs)
                        or any(name in kwargs for name in names[: len(args)])
                    ):
                        raise ValueError("callback_arguments")
                    normalized = args + tuple(kwargs[name] for name in names[len(args) :])
                except (KeyError, ValueError):
                    client._gateway_return_buffer._mark_gap("source_failure")
                else:
                    client._capture_gateway_return_locked(
                        self, return_kind, normalized, trade_scope, current
                    )
        callback_state = client._native_callback_thread_state
        previous_depth = getattr(callback_state, "depth", 0)
        if current:
            callback_state.depth = previous_depth + 1
        try:
            if not current:
                return None
            # Callback bodies take the state lock only while mutating SDK
            # state. User callbacks may synchronously start a typed query.
            if is_trade_return:
                kwargs["_callback_scope"] = trade_scope
            return callback(self, *args, **kwargs)
        finally:
            if current:
                callback_state.depth = previous_depth
            with client._query_state_lock:
                client._callback_inflight_refs = max(0, client._callback_inflight_refs - 1)
                client._maybe_finish_deferred_native_release_locked()

    if return_kind not in ("order", "trade"):
        return guarded

    @wraps(callback)
    def admission_guarded(self, *args, **kwargs):
        client = self._c
        stack = getattr(client._order_trade_spi_admission_local, "stack", None)
        if (
            stack
            and stack[-1].outer_unclaimed
            and stack[-1].spi is self
            and stack[-1].kind == return_kind
        ):
            stack[-1].outer_unclaimed = False
            return guarded(self, *args, **kwargs)
        with client._order_trade_spi_admission_scope(self, return_kind, args, kwargs):
            return guarded(self, *args, **kwargs)

    return admission_guarded


class _TraderSpi(CThostFtdcTraderSpi):
    def __init__(self, client, native_api=None):
        super().__init__()
        self._c = client
        self._native_api = native_api
        self._native_spi_source_id = uuid.uuid4().hex
        self._native_api_generation: int | None = None
        self._native_client_epoch: str | None = None
        self._native_api_source_id: str | None = None
        self._callback_source_tags: Any = None

    def _is_current_locked(self) -> bool:
        if self._native_api is None:
            # Offline unit tests construct an unbound SPI directly.
            return True
        return self._c._spi is self and self._c._api is self._native_api

    def _is_current(self) -> bool:
        with self._c._query_state_lock:
            return self._is_current_locked()

    @_fence_trader_spi_callback
    def OnFrontConnected(self):
        with self._c._gateway_td_connection_change(), self._c._query_state_lock:
            if not self._is_current_locked():
                return
            self._c._on_front_connected()
            field, request_id, generation = self._c._begin_authenticate_locked()
            api = self._c._api
        _logger.info("CTP trader front connected (generation=%s)", generation)
        self._c._submit_authenticate(api, generation, request_id, field)

    @_fence_trader_spi_callback
    def OnFrontDisconnected(self, nReason):
        with self._c._gateway_td_connection_change(), self._c._query_state_lock:
            if not self._is_current_locked():
                return
            self._c._on_front_disconnected(nReason)

    @_fence_trader_spi_callback
    @_error_capture_scoped
    def OnRspAuthenticate(self, pRspAuthenticateField, pRspInfo, nRequestID, bIsLast):
        error_callback = None
        login_submission = None
        auth_failed = False
        with self._c._gateway_td_connection_change(), self._c._query_state_lock:
            accepted = (
                self._is_current_locked()
                and self._c._authentication_state == "authenticating"
                and self._c._authentication_request_id == int(nRequestID)
                and self._c._authentication_connection_generation == self._c._connection_generation
            )
            if not accepted:
                self._c._authentication_late_callback_count += 1
                return
            if _native_callback_flag(bIsLast) is not True:
                return
            self._c._authentication_request_id = None
            self._c._authentication_connection_generation = None
            error_id, _ = _rsp_error(pRspInfo)
            generation = self._c._connection_generation
            retry_in = None
            if error_id not in (None, 0):
                self._c._authentication_state = "failed"
                self._c._login_identity_observation = None
                self._c._trading_day = ""
                self._c._last_session_error = _client_attr(
                    "_snapshot_ctp_field", _snapshot_ctp_field
                )(pRspInfo)
                error_callback = self._c._capture_error_callback_locked(pRspInfo, self._c.on_error)
                auth_failed = True
                # Only "not ready" codes; a client-authentication refusal
                # (63, 4060, ...) is never repeated on the same link.
                retry_in = self._c._schedule_session_retry_locked(
                    generation, transient_provider_refusal(error_id), "authenticate"
                )
            else:
                self._c._authentication_state = "authenticated"
                self._c._login_identity_observation = None
                self._c._trading_day = ""
                field, request_id, generation = self._c._begin_user_login_locked()
                login_submission = (self._c._api, field, request_id, generation)
        if auth_failed:
            _logger.warning(
                "CTP trader authentication failed (generation=%s, error_id=%s, "
                "error_msg=[redacted], retry_in=%s)",
                generation,
                error_id,
                retry_in,
            )
            if error_callback is not None:
                error_callback(pRspInfo)
            return
        if login_submission is None:
            return
        api, field, request_id, generation = login_submission
        self._c._submit_user_login(api, generation, request_id, field)

    @_fence_trader_spi_callback
    @_error_capture_scoped
    @_direct_login_capture_scoped
    def OnRspUserLogin(self, pRspUserLogin, pRspInfo, nRequestID, bIsLast):
        login_callback = None
        error_callback = None
        error_info = pRspInfo
        login_logged = None
        with self._c._gateway_td_connection_change(), self._c._query_state_lock:
            try:
                request_id = int(nRequestID)
            except (TypeError, ValueError, OverflowError):
                request_id = -1
            accepted = (
                self._is_current_locked()
                and self._c._login_state == "logging_in"
                and self._c._login_request_id == request_id
                and self._c._login_connection_generation == self._c._connection_generation
            )
            if not accepted:
                self._c._login_late_callback_count += 1
                return
            if _native_callback_flag(bIsLast) is not True:
                return
            generation = self._c._connection_generation
            self._c._login_request_id = None
            self._c._login_connection_generation = None
            error_id, _ = _rsp_error(pRspInfo)
            broker_id = _native_text_field(pRspUserLogin, "BrokerID").strip()
            user_id = _native_text_field(pRspUserLogin, "UserID").strip()
            trading_day = _native_text_field(pRspUserLogin, "TradingDay").strip()
            failure_reason = ""
            if error_id not in (None, 0):
                failure_reason = "provider_login_rejected"
            elif not broker_id or broker_id != self._c._bound_broker_id:
                failure_reason = "broker_id_mismatch"
            elif not user_id or user_id != self._c._bound_user_id:
                failure_reason = "user_id_mismatch"
            elif len(trading_day) != 8 or not trading_day.isascii() or not trading_day.isdigit():
                failure_reason = "trading_day_invalid"
            else:
                try:
                    _client_attr("datetime", datetime).strptime(trading_day, "%Y%m%d")
                except ValueError:
                    failure_reason = "trading_day_invalid"

            if not failure_reason:
                self._c._login_state = "logged_in"
                self._c._front_id = getattr(pRspUserLogin, "FrontID", 0)
                self._c._session_id = getattr(pRspUserLogin, "SessionID", 0)
                self._c._trading_day = trading_day
                # A new trading day at a re-login of the same broker/user is a
                # valid login: the day is adopted here and the switch is left to
                # the consumer (R-3).  Identity is still checked above.
                previous_day = self._c._last_login_trading_day
                self._c._last_login_trading_day = trading_day
                self._c._cancel_session_retry_locked()
                self._c._session_retry_failures = 0
                login_logged = (
                    "ok",
                    generation,
                    trading_day,
                    previous_day is not None and previous_day != trading_day,
                )
                # Tests may substitute ``time``; never let clock capture
                # break the login path.
                wall_ns = getattr(_client_attr("time", time), "time_ns", None)
                mono_ns = getattr(_client_attr("time", time), "monotonic_ns", None)
                self._c._login_local_received_ns = wall_ns() if callable(wall_ns) else None
                self._c._login_local_monotonic_ns = mono_ns() if callable(mono_ns) else None
                self._c._login_exchange_times = {
                    venue: _native_text_field(pRspUserLogin, f"{venue}Time").strip()
                    for venue in ("SHFE", "DCE", "CZCE", "FFEX", "INE", "GFEX")
                }
                self._c._login_identity_observation = _TraderLoginIdentityObservation(
                    _seal=_TRADER_LOGIN_IDENTITY_SEAL,
                    broker_id=broker_id,
                    user_id=user_id,
                    trading_day=trading_day,
                    connection_generation=generation,
                    request_id=request_id,
                )
                self._c._login_clock_observation = _TraderLoginClockObservation(
                    _seal=_TRADER_LOGIN_CLOCK_SEAL,
                    login=self._c._login_identity_observation,
                    exchange_times=tuple(sorted(self._c._login_exchange_times.items())),
                    local_received_ns=self._c._login_local_received_ns,
                    local_monotonic_ns=self._c._login_local_monotonic_ns,
                )
                with suppress(TypeError, ValueError):
                    self._c._max_order_ref = max(
                        self._c._max_order_ref,
                        int(getattr(pRspUserLogin, "MaxOrderRef", "") or 0),
                    )
                self._c._ready = False
                self._c._settlement_readback_verified = False
                self._c._settlement_proof_source = "none"
                self._c._settlement_proof_query_request_id = None
                # Settlement confirmation is a real terminal write.  Do not
                # synthesize an authorization from ``auto_settlement_confirm``
                # during login: an SDK-managed, explicit confirmation with its
                # opaque capability is required before this session can trade.
                # Keeping the logged-in session read-only remains sufficient
                # for account, position, instrument and quote discovery.
                self._c._settlement_state = "not_requested"
                if self._c._managed_login_capture_registration is None:
                    login_callback = self._c._capture_direct_login_locked(
                        self, pRspUserLogin, self._c.on_login
                    )
                else:
                    login_callback = self._c._capture_managed_login_locked(
                        self, pRspUserLogin, self._c.on_login
                    )
            else:
                self._c._login_state = "failed"
                self._c._login_identity_observation = None
                self._c._trading_day = ""
                self._c._ready = False
                self._c._last_session_error = {
                    "error": "login_identity_rejected",
                    "reason": failure_reason,
                }
                candidate = self._c.on_error
                error_callback = self._c._capture_error_callback_locked(error_info, candidate)
                if candidate is not None and error_id == 0:
                    error_info = _client_attr("_TraderLoginError", _TraderLoginError)(
                        ErrorID=-1, ErrorMsg=failure_reason
                    )
                    self._c._replace_current_error_capture_field_locked(error_info)
                # Retried on the same link only when the front is not ready:
                # a "not ready" venue code, an invalid trading day, or an empty
                # identity field.  A response naming another broker/user and
                # any credential refusal stay final (no lockout by repetition).
                if failure_reason == "provider_login_rejected":
                    retryable = transient_provider_refusal(error_id)
                elif failure_reason == "broker_id_mismatch":
                    retryable = not broker_id
                elif failure_reason == "user_id_mismatch":
                    retryable = not user_id
                else:
                    retryable = True
                retry_in = self._c._schedule_session_retry_locked(generation, retryable, "login")
                login_logged = (
                    "failed",
                    generation,
                    error_id,
                    failure_reason,
                    retryable,
                    retry_in,
                    self._c._session_retry_failures,
                )
        if login_logged is not None and login_logged[0] == "ok":
            _logger.info(
                "CTP trader login ok (generation=%s, trading_day=%s, trading_day_changed=%s)",
                *login_logged[1:],
            )
        elif login_logged is not None:
            _logger.log(
                logging.WARNING if should_log_refusal(max(login_logged[6], 1)) else logging.DEBUG,
                "CTP trader login failed (generation=%s, error_id=%s, error_msg=[redacted], "
                "reason=%s, retryable=%s, retry_in=%s, attempt=%s)",
                *login_logged[1:],
            )
        if login_callback is not None:
            ingress = self._c._callback_ingress
            if ingress is None:
                login_callback(pRspUserLogin)
                self._c._mark_direct_login_capture_delivered()
            else:
                if self._c._current_direct_login_capture_pending():
                    raise RuntimeError("ctp_direct_login_capture_ingress_changed")
                if self._c._managed_login_capture_registration is None:
                    with self._c._query_state_lock:
                        ingress.pending_login_callback = (login_callback, pRspUserLogin)
                else:
                    self._c._transfer_managed_login_capture(ingress, login_callback, pRspUserLogin)
        if error_callback is not None:
            error_callback(error_info)

    @staticmethod
    def _source_identity_text(value):
        """Keep only exact nonempty callback strings; never synthesize fields."""

        return value if type(value) is str and value else None

    @_fence_trader_spi_callback
    @_error_capture_scoped
    def OnRspSettlementInfoConfirm(self, pSettlementInfoConfirm, pRspInfo, nRequestID, bIsLast):
        error_callback = None
        with self._c._gateway_td_connection_change(), self._c._query_state_lock:
            if not self._is_current_locked():
                return
            if not self._c._accept_settlement_callback(nRequestID, pSettlementInfoConfirm):
                return
            self._c._settlement_observation_epoch += 1
            error_id, _ = _rsp_error(pRspInfo)
            if error_id in (None, 0):
                self._c._settlement_state = "confirmed"
                self._c._ready = False
                self._c._settlement_readback_verified = False
                self._c._settlement_proof_source = "direct_confirmation"
                self._c._settlement_proof_query_request_id = None
                self._c._revoke_execution_gate_locked(
                    "ctp_execution_gate_settlement_direct_confirmation_requires_readback"
                )
            else:
                self._c._settlement_state = "failed"
                self._c._ready = False
                self._c._settlement_readback_verified = False
                self._c._last_session_error = _client_attr(
                    "_snapshot_ctp_field", _snapshot_ctp_field
                )(pRspInfo)
                error_callback = self._c._capture_error_callback_locked(pRspInfo, self._c.on_error)
            self._c._settlement_done.set()
        if error_callback is not None:
            error_callback(pRspInfo)

    @_fence_trader_spi_callback
    def OnRspQryTradingAccount(self, pTradingAccount, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("account", pTradingAccount, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRspQryInvestorPosition(self, pPos, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("positions", pPos, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRspQryOrder(self, pOrder, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("orders", pOrder, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRspQryTrade(self, pTrade, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("trades", pTrade, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRspQryProduct(self, pProduct, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("products", pProduct, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRspQryInstrument(self, pInstrument, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("instruments", pInstrument, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRspQryDepthMarketData(self, pDepthMarketData, pRspInfo, nRequestID, bIsLast):
        self._c._handle_query_callback(
            "depth_market_data", pDepthMarketData, pRspInfo, nRequestID, bIsLast
        )

    @_fence_trader_spi_callback
    def OnRspQryOptionInstrTradeCost(self, pOptionInstrTradeCost, pRspInfo, nRequestID, bIsLast):
        self._c._handle_query_callback(
            "option_trade_cost", pOptionInstrTradeCost, pRspInfo, nRequestID, bIsLast
        )

    @_fence_trader_spi_callback
    def OnRspQryOptionInstrCommRate(self, pOptionInstrCommRate, pRspInfo, nRequestID, bIsLast):
        self._c._handle_query_callback(
            "option_commission_rate",
            pOptionInstrCommRate,
            pRspInfo,
            nRequestID,
            bIsLast,
        )

    @_fence_trader_spi_callback
    def OnRspQryInstrumentMarginRate(self, pInstrumentMarginRate, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback(
            "margin_rate", pInstrumentMarginRate, pRspInfo, nRequestID, bIsLast
        )

    @_fence_trader_spi_callback
    def OnRspQryInstrumentCommissionRate(
        self, pInstrumentCommissionRate, pRspInfo, nRequestID, bIsLast
    ):
        if not self._is_current():
            return
        self._c._handle_query_callback(
            "commission_rate",
            pInstrumentCommissionRate,
            pRspInfo,
            nRequestID,
            bIsLast,
        )

    @_fence_trader_spi_callback
    def OnRspQrySettlementInfoConfirm(self, pSettlementInfoConfirm, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback(
            "settlement_confirmation",
            pSettlementInfoConfirm,
            pRspInfo,
            nRequestID,
            bIsLast,
        )

    @_fence_trader_spi_callback
    def OnRspQryInvestor(self, pInvestor, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("investor", pInvestor, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRspQryTradingCode(self, pTradingCode, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("trading_code", pTradingCode, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRtnOrder(self, pOrder):
        admission = self._c._current_order_trade_spi_admission(self, "order", pOrder)
        if admission is None:
            self._c._handle_order_return(pOrder, origin_api=self._native_api, origin_spi=self)
        else:
            self._c._handle_order_return(
                pOrder, origin_api=self._native_api, origin_spi=self, _spi_admission=admission
            )

    @_fence_trader_spi_callback
    def OnRspOrderAction(self, pInputOrderAction, pRspInfo, nRequestID, bIsLast):
        self._c._handle_order_action_callback(
            source="OnRspOrderAction",
            field=pInputOrderAction,
            rsp_info=pRspInfo,
            request_id=nRequestID,
            is_last=bIsLast,
            origin_api=self._native_api,
            origin_spi=self,
        )

    @_fence_trader_spi_callback
    def OnErrRtnOrderAction(self, pOrderAction, pRspInfo):
        self._c._handle_order_action_callback(
            source="OnErrRtnOrderAction",
            field=pOrderAction,
            rsp_info=pRspInfo,
            request_id=None,
            is_last=None,
            origin_api=self._native_api,
            origin_spi=self,
        )

    @_fence_trader_spi_callback
    def OnRtnTrade(self, pTrade, *, _callback_scope):
        admission = self._c._current_order_trade_spi_admission(self, "trade", pTrade)
        if admission is None:
            self._c._push_trade_event(
                pTrade, origin_api=self._native_api, origin_spi=self, callback_scope=_callback_scope
            )
        else:
            self._c._push_trade_event(
                pTrade,
                origin_api=self._native_api,
                origin_spi=self,
                callback_scope=_callback_scope,
                _spi_admission=admission,
            )

    @_fence_trader_spi_callback
    def OnRtnInstrumentStatus(self, pInstrumentStatus):
        self._c._handle_instrument_status_return(
            pInstrumentStatus, origin_api=self._native_api, origin_spi=self
        )

    @_fence_trader_spi_callback
    def OnRspOrderInsert(self, pInputOrder, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_order_insert_response(
            pInputOrder,
            pRspInfo,
            nRequestID,
            bIsLast,
            origin_api=self._native_api,
            origin_spi=self,
        )
        self._c._push_error_event(
            event_type="order_insert_response",
            rsp_info=pRspInfo,
            field=pInputOrder,
            request_id=nRequestID,
        )

    @_fence_trader_spi_callback
    def OnErrRtnOrderInsert(self, pInputOrder, pRspInfo):
        if not self._is_current():
            return
        self._c._handle_order_insert_error(
            pInputOrder,
            pRspInfo,
            origin_api=self._native_api,
            origin_spi=self,
        )
        self._c._push_error_event(
            event_type="order_insert_error",
            rsp_info=pRspInfo,
            field=pInputOrder,
        )

    @_fence_trader_spi_callback
    def OnRspError(self, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_error(pRspInfo, nRequestID, bIsLast)
        self._c._push_error_event(
            event_type="response_error",
            rsp_info=pRspInfo,
            request_id=nRequestID,
        )


def _dispatch_trader_spi_callback(
    spi: _TraderSpi,
    callback_name: str,
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
    original: Callable[..., Any],
) -> Any:
    """Class-level dispatcher shared by managed and ordinary Trader clients."""

    client = getattr(spi, "_c", None)
    if client is None:
        return None
    kind = {"OnRtnOrder": "order", "OnRtnTrade": "trade"}.get(callback_name)
    if kind is None:
        return client._dispatch_callback_ingress(spi, callback_name, args, kwargs, original)
    with client._order_trade_spi_admission_scope(spi, kind, args, kwargs, outer=True):
        return client._dispatch_callback_ingress(spi, callback_name, args, kwargs, original)


def _ctp_query_callback_name(request_type: str) -> str | None:
    """Map each SDK query accumulator kind to its one exact callback family."""

    return {
        "account": "OnRspQryTradingAccount",
        "positions": "OnRspQryInvestorPosition",
        "orders": "OnRspQryOrder",
        "trades": "OnRspQryTrade",
        "products": "OnRspQryProduct",
        "instruments": "OnRspQryInstrument",
        "depth_market_data": "OnRspQryDepthMarketData",
        "option_trade_cost": "OnRspQryOptionInstrTradeCost",
        "option_commission_rate": "OnRspQryOptionInstrCommRate",
        "margin_rate": "OnRspQryInstrumentMarginRate",
        "commission_rate": "OnRspQryInstrumentCommissionRate",
        "settlement_confirmation": "OnRspQrySettlementInfoConfirm",
        "investor": "OnRspQryInvestor",
        "trading_code": "OnRspQryTradingCode",
    }.get(request_type)


def _validate_explicit_ctp_front(front: Any) -> None:
    """Validate a configured TCP endpoint without attempting a network probe."""

    if type(front) is not str or not front or front != front.strip():
        raise ValueError("invalid configured CTP front")
    try:
        parsed = urlsplit(front)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid configured CTP front") from exc
    if (
        parsed.scheme != "tcp"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or port is None
        or not 1 <= port <= 65535
        or any(char.isspace() or ord(char) < 32 for char in front)
    ):
        raise ValueError("invalid configured CTP front")


# Keep an opt-in capture owner alive while its outcome remains uncertain.
# The only lock order is the owning Trader's query lock followed by this lock.
_ORDER_TRADE_CAPTURE_CUSTODY_LOCK = threading.Lock()
_ORDER_TRADE_CAPTURE_CUSTODY: set[Any] = set()


def _retain_order_trade_capture(registration: Any) -> None:
    with _ORDER_TRADE_CAPTURE_CUSTODY_LOCK:
        _ORDER_TRADE_CAPTURE_CUSTODY.add(registration)


def _release_order_trade_capture_if_complete(registration: Any) -> None:
    if (
        registration.sealed
        and not registration.conflict
        and not registration.pending
        and not registration.failed
    ):
        with _ORDER_TRADE_CAPTURE_CUSTODY_LOCK:
            _ORDER_TRADE_CAPTURE_CUSTODY.discard(registration)


@dataclass(frozen=True)
class _OrderTradeCaptureStatus:
    """Local capture observation, not a native producer-stop receipt."""

    sealed: bool
    captured: int
    completed: int
    pending: int
    failed: int
    conflict: bool

    @property
    def complete(self) -> bool:
        return self.sealed and not self.conflict and self.pending == 0 and self.failed == 0


@dataclass
class _OrderTradeSpiAdmission:
    registration: Any
    spi: Any
    native_api: Any
    kind: str
    callback: Any
    args: Any
    kwargs: Any
    field: Any
    generation: int
    native_generation: int
    transferred: bool = False
    outer_unclaimed: bool = False


class _OrderTradeCaptureRegistration:
    """Exact callbacks and retained, unresolved capture leases for one client."""

    def __init__(self, client: Any, order: Callable[..., Any], trade: Callable[..., Any]):
        self.client = client
        self.token = object()
        self.order = order
        self.trade = trade
        self.sealed = False
        self.conflict = False
        self.captured = 0
        self.completed = 0
        self.pending: dict[object, tuple[Any, Any]] = {}
        self.failed: dict[object, tuple[Any, Any]] = {}
        self.spi_admission_enabled = False
        self.spi_admission_pending: dict[object, _OrderTradeSpiAdmission] = {}
        self.spi_admission_failed: dict[object, _OrderTradeSpiAdmission] = {}


_ERROR_CAPTURE_CUSTODY_LOCK = threading.Lock()
_ERROR_CAPTURE_CUSTODY: set[Any] = set()


@dataclass(frozen=True)
class _ErrorCaptureStatus:
    """A local error-capture observation, not a producer-stop receipt."""

    sealed: bool
    captured: int
    completed: int
    pending: int
    failed: int
    conflict: bool

    @property
    def complete(self) -> bool:
        return self.sealed and not self.conflict and self.pending == 0 and self.failed == 0


class _ErrorCaptureRegistration:
    def __init__(self, client: Any, callback: Callable[..., Any]):
        self.client = client
        self.token = object()
        self.callback = callback
        self.sealed = False
        self.conflict = False
        self.captured = 0
        self.completed = 0
        self.pending: dict[object, tuple[Any, Any]] = {}
        self.failed: dict[object, tuple[Any, Any]] = {}


def _retain_error_capture(registration: Any) -> None:
    with _ERROR_CAPTURE_CUSTODY_LOCK:
        _ERROR_CAPTURE_CUSTODY.add(registration)


def _release_error_capture_if_complete(registration: Any) -> None:
    if (
        registration.sealed
        and not registration.conflict
        and not registration.pending
        and not registration.failed
    ):
        with _ERROR_CAPTURE_CUSTODY_LOCK:
            _ERROR_CAPTURE_CUSTODY.discard(registration)


_DIRECT_LOGIN_CAPTURE_CUSTODY_LOCK = threading.Lock()
_DIRECT_LOGIN_CAPTURE_CUSTODY: set[Any] = set()


@dataclass(frozen=True)
class _DirectLoginCaptureSource:
    client: Any
    spi: Any
    native_api: Any
    connection_generation: int
    native_api_generation: int
    login_observation: Any


@dataclass(frozen=True)
class _DirectLoginCaptureStatus:
    """Local callback capture only; not a native producer-stop receipt."""

    sealed: bool
    captured: int
    completed: int
    pending: int
    failed: int
    conflict: bool

    @property
    def complete(self) -> bool:
        return self.sealed and not self.conflict and self.pending == 0 and self.failed == 0


class _DirectLoginCaptureRegistration:
    def __init__(self, client: Any, callback: Callable[..., Any]):
        self.client = client
        self.token = object()
        self.callback = callback
        self.sealed = False
        self.conflict = False
        self.captured = 0
        self.completed = 0
        self.pending: dict[object, tuple[Any, Any, Any, bool]] = {}
        self.failed: dict[object, tuple[Any, Any, Any]] = {}


def _retain_direct_login_capture(registration: Any) -> None:
    with _DIRECT_LOGIN_CAPTURE_CUSTODY_LOCK:
        _DIRECT_LOGIN_CAPTURE_CUSTODY.add(registration)


def _release_direct_login_capture_if_complete(registration: Any) -> None:
    if (
        registration.sealed
        and not registration.conflict
        and not registration.pending
        and not registration.failed
    ):
        with _DIRECT_LOGIN_CAPTURE_CUSTODY_LOCK:
            _DIRECT_LOGIN_CAPTURE_CUSTODY.discard(registration)


_MANAGED_LOGIN_CAPTURE_CUSTODY_LOCK = threading.Lock()
_MANAGED_LOGIN_CAPTURE_CUSTODY: set[Any] = set()


@dataclass(frozen=True)
class _ManagedLoginCaptureSource:
    client: Any
    ingress: Any
    owner: Any
    owner_intent_id: str
    spi: Any
    native_api: Any
    connection_generation: int
    native_api_generation: int
    login_observation: Any
    source_tags: Any
    source_tag_values: Any


@dataclass(frozen=True)
class _ManagedLoginCaptureStatus:
    """Local managed callback capture only; not producer quiescence."""

    sealed: bool
    captured: int
    completed: int
    pending: int
    failed: int
    conflict: bool

    @property
    def complete(self) -> bool:
        return self.sealed and not self.conflict and self.pending == 0 and self.failed == 0


class _ManagedLoginCaptureRegistration:
    def __init__(self, client: Any, state: Any, callback: Callable[..., Any]):
        self.client = client
        self.state = state
        self.owner = state.owner_handle
        self.callback = callback
        self.token = object()
        self.sealed = False
        self.conflict = False
        self.captured = 0
        self.completed = 0
        self.pending: dict[object, tuple[Any, Any, Any, Any]] = {}
        self.failed: dict[object, tuple[Any, Any, Any]] = {}


def _retain_managed_login_capture(registration: Any) -> None:
    with _MANAGED_LOGIN_CAPTURE_CUSTODY_LOCK:
        _MANAGED_LOGIN_CAPTURE_CUSTODY.add(registration)


def _release_managed_login_capture_if_complete(registration: Any) -> None:
    if (
        registration.sealed
        and not registration.conflict
        and not registration.pending
        and not registration.failed
    ):
        with _MANAGED_LOGIN_CAPTURE_CUSTODY_LOCK:
            _MANAGED_LOGIN_CAPTURE_CUSTODY.discard(registration)
