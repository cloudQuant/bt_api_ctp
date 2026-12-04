"""Market-data SPI adapter and callback fencing (``_MdSpi``).

Split from ``ctp/client.py`` so native MD SPI callback handling stays separated
from ``MdClient`` session lifecycle and diagnostics.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import wraps

from bt_api_ctp.md_diagnostics import (
    MdLoginBrokerIdShape,
    MdLoginCallbackDisposition,
    MdLoginRequestIdRelation,
    MdLoginResponseErrorStatus,
    MdLoginTradingDayShape,
    MdLoginUserIdShape,
    identity_shape,
    request_id_relation,
    response_error_status,
    source_text,
    trading_day_shape,
)
from bt_api_ctp.md_identity import MdIdentityObservation

from .ctp_md_api import CThostFtdcMdSpi
from .session_relogin import LoginRefusal, should_log_refusal, transient_provider_refusal

_logger = logging.getLogger("bt_api_ctp.ctp.client")


@dataclass(frozen=True)
class _MdLoginError:
    ErrorID: int
    ErrorMsg: str


def _fence_md_spi_callback(callback):
    @wraps(callback)
    def guarded(self, *args, **kwargs):
        client = self._c
        with client._state_lock:
            client._callback_inflight_refs += 1
            current = self._is_current_locked()
        callback_state = client._native_callback_thread_state
        previous_depth = getattr(callback_state, "depth", 0)
        if current:
            callback_state.depth = previous_depth + 1
        try:
            if not current:
                return None
            return callback(self, *args, **kwargs)
        finally:
            if current:
                callback_state.depth = previous_depth
            with client._state_lock:
                client._callback_inflight_refs = max(0, client._callback_inflight_refs - 1)
                client._maybe_finish_deferred_native_release_locked()

    return guarded


class _MdSpi(CThostFtdcMdSpi):
    def __init__(self, client, native_api=None):
        super().__init__()
        self._c = client
        self._native_api = native_api

    def _is_current_locked(self) -> bool:
        if self._native_api is None:
            # Offline unit tests can construct an unbound SPI directly.
            return True
        return self._c._spi is self and self._c._api is self._native_api

    def _is_current(self) -> bool:
        with self._c._state_lock:
            return self._is_current_locked()

    @_fence_md_spi_callback
    def OnFrontConnected(self):
        with self._c._gateway_md_connection_change(), self._c._state_lock:
            if not self._is_current_locked():
                return
            self._c._connection_generation += 1
            self._c._reset_md_login_diagnostic_locked()
            self._c._connected = True
            self._c._loggedin = False
            self._c._clear_active_md_identity_locked()
            generation = self._c._connection_generation
            # A new connection supersedes any retry armed for the previous one;
            # its first login is sent at once and its refusals count afresh.
            self._c._front_link_generation = generation
            self._c._cancel_relogin_locked()
            self._c._relogin_generation = generation
            self._c._relogin_failures = 0
            front = self._c._bound_front
            request_id = self._c._begin_md_login_request_locked(generation)
            field = self._c._md_login_field()
            api = self._c._api
        # 连接代次是断线/重连的唯一权威标识，必须留痕，否则无人值守时断线不可见。
        _logger.info("CTP market-data front connected (generation=%s, front=%s)", generation, front)
        if request_id is None:
            _logger.error(
                "CTP market-data login request ID space exhausted (generation=%s)", generation
            )
            return
        if api is not None:
            self._c._submit_md_login(api, self, generation, request_id, field)

    @_fence_md_spi_callback
    def OnFrontDisconnected(self, nReason):
        with self._c._gateway_md_connection_change(), self._c._state_lock:
            if not self._is_current_locked():
                return
            self._c._connected = False
            self._c._loggedin = False
            self._c._clear_active_md_identity_locked()
            self._c._login_request_pending = False
            self._c._login_request_id = None
            self._c._login_request_generation = None
            # The link is gone: a pending same-connection retry is void.  The
            # native API reconnects by itself and the next OnFrontConnected
            # logs in again.
            self._c._front_link_generation = None
            self._c._cancel_relogin_locked()
            generation = self._c._connection_generation
            callback = self._c.on_disconnect
            generation_callback = self._c.on_disconnect_with_generation
        # 常见原因码：0x1001 网络读失败、0x2001 接收心跳超时、0x2003 收到错误报文。
        _logger.warning(
            "CTP market-data front disconnected (reason=%s, generation=%s)", nReason, generation
        )
        if generation_callback is not None:
            generation_callback(nReason, generation)
        elif callback is not None:
            callback(nReason)

    @_fence_md_spi_callback
    def OnRspUserLogin(self, pRspUserLogin, pRspInfo, nRequestID, bIsLast):

        subscribe = None
        callback = None
        error_callback = None
        error_info = None
        failure_callback = None
        refusal = None
        retry_in = None
        refusal_count = 0
        previous_day = None
        login_ok = False
        trading_day = ""
        pending = 0
        generation = None
        with self._c._gateway_md_connection_change(), self._c._state_lock:
            self._c._login_callback_count += 1
            self._c._login_callback_request_id_relation = MdLoginRequestIdRelation.NOT_OBSERVED
            self._c._login_callback_response_error_status = MdLoginResponseErrorStatus.NOT_OBSERVED
            self._c._login_callback_disposition = MdLoginCallbackDisposition.NONE
            if not self._is_current_locked():
                self._c._login_callback_disposition = MdLoginCallbackDisposition.STALE_SPI
                return
            generation = self._c._connection_generation
            expected = self._c._login_request_id
            self._c._login_callback_request_id_relation = request_id_relation(nRequestID, expected)
            status, error_id = response_error_status(pRspInfo)
            self._c._login_callback_response_error_status = status
            broker_id, broker_readable = source_text(pRspUserLogin, "BrokerID")
            user_id, user_readable = source_text(pRspUserLogin, "UserID")
            trading_day, day_readable = source_text(pRspUserLogin, "TradingDay")
            self._c._login_callback_broker_id_shape = identity_shape(
                broker_id, broker_readable, self._c._bound_broker_id, MdLoginBrokerIdShape
            )
            self._c._login_callback_user_id_shape = identity_shape(
                user_id, user_readable, self._c._bound_user_id, MdLoginUserIdShape
            )
            self._c._login_callback_trading_day_shape = trading_day_shape(trading_day, day_readable)
            if (
                not self._c._connected
                or type(generation) is not int
                or generation <= 0
                or not self._c._login_request_pending
                or self._c._login_request_generation != generation
                or type(expected) is not int
            ):
                self._c._login_callback_disposition = MdLoginCallbackDisposition.GENERATION_MISMATCH
                return
            terminal = bIsLast is True
            zero_response = (
                type(nRequestID) is int and nRequestID == 0 and self._c._allow_zero_login_response
            )
            current_request = (
                type(nRequestID) is int
                and self._c._login_request_pending
                and (self._c._login_request_id == nRequestID or zero_response)
                and self._c._login_request_generation == generation
            )
            if type(nRequestID) is not int:
                self._c._login_callback_disposition = (
                    MdLoginCallbackDisposition.REQUEST_ID_TYPE_INVALID
                )
                return
            if not current_request:
                self._c._login_callback_disposition = MdLoginCallbackDisposition.REQUEST_ID_MISMATCH
                return
            if not terminal:
                self._c._login_callback_disposition = MdLoginCallbackDisposition.NONTERMINAL
                return
            self._c._login_request_pending = False
            if status is MdLoginResponseErrorStatus.ZERO:
                if not broker_readable or (
                    broker_id != self._c._bound_broker_id
                    and not (zero_response and broker_id == "")
                ):
                    failure_reason = "broker_id_mismatch"
                elif not user_readable or (
                    user_id != self._c._bound_user_id and not (zero_response and user_id == "")
                ):
                    failure_reason = "user_id_mismatch"
                elif (
                    not day_readable
                    or trading_day_shape(trading_day, True) is not MdLoginTradingDayShape.VALID
                ):
                    failure_reason = "trading_day_invalid"
                else:
                    failure_reason = ""
                if failure_reason:
                    self._c._loggedin = False
                    self._c._clear_active_md_identity_locked()
                    self._c._login_callback_disposition = (
                        MdLoginCallbackDisposition.IDENTITY_REJECTED
                    )
                    error_callback = self._c.on_error
                    error_info = _MdLoginError(-1, f"login_identity_rejected:{failure_reason}")
                    # An empty or unreadable identity field, or an invalid
                    # trading day, is a front that is not ready; a field that
                    # names another broker or user stays a final rejection.
                    if failure_reason == "broker_id_mismatch":
                        retryable = self._c._login_callback_broker_id_shape in (
                            MdLoginBrokerIdShape.EMPTY,
                            MdLoginBrokerIdShape.UNREADABLE,
                        )
                    elif failure_reason == "user_id_mismatch":
                        retryable = self._c._login_callback_user_id_shape in (
                            MdLoginUserIdShape.EMPTY,
                            MdLoginUserIdShape.UNREADABLE,
                        )
                    else:
                        retryable = True
                    refusal = LoginRefusal(
                        reason=failure_reason,
                        retryable=retryable,
                        connection_generation=generation,
                        error_id=None,
                    )
                else:
                    self._c._loggedin = True
                    login_ok = True
                    self._c._cancel_relogin_locked()
                    self._c._relogin_failures = 0
                    previous_day = self._c._login_trading_day
                    self._c._login_trading_day = trading_day
                    self._c._login_callback_disposition = (
                        MdLoginCallbackDisposition.READ_ONLY_ACCEPTED
                        if zero_response
                        else MdLoginCallbackDisposition.ACCEPTED
                    )
                    if zero_response:
                        # Some MD fronts do not echo the request ID. Allow
                        # quote collection only; this is not a correlated
                        # identity observation for execution authorization.
                        self._c._clear_active_md_identity_locked()
                    else:
                        self._c._active_md_identity = MdIdentityObservation(
                            front=self._c._bound_front,
                            broker_id=broker_id,
                            user_id=user_id,
                            connection_generation=generation,
                            request_id=nRequestID,
                            trading_day=trading_day,
                            authenticated=True,
                        )
                        self._c._active_md_identity_api = (
                            self._native_api if self._native_api is not None else self._c._api
                        )
                        self._c._active_md_identity_spi = self
                    pending = len(self._c._pending_instruments)
                    if self._c._pending_instruments and self._c.auto_resubscribe_on_login:
                        subscribe = (self._c._api, list(self._c._pending_instruments))
                    callback = self._c.on_login
            else:
                self._c._loggedin = False
                self._c._clear_active_md_identity_locked()
                self._c._login_callback_disposition = MdLoginCallbackDisposition.PROVIDER_REJECTED
                error_callback = self._c.on_error
                error_info = _MdLoginError(
                    error_id if error_id not in (None, 0) else -1, "provider_login_rejected"
                )
                # Only "not ready" venue codes are retried; a missing or
                # unreadable ErrorID is no credential refusal either.
                refusal = LoginRefusal(
                    reason="provider_login_rejected",
                    retryable=(
                        status is not MdLoginResponseErrorStatus.NONZERO
                        or transient_provider_refusal(error_id)
                    ),
                    connection_generation=generation,
                    error_id=error_id,
                )
            if refusal is not None:
                retry_in = self._c._schedule_relogin_locked(generation, refusal.retryable)
                refusal_count = self._c._relogin_failures
                if self._c.on_login_failure is not None:
                    # A bound refusal callback replaces the legacy error
                    # callback for login refusals (OnRspError is unchanged).
                    failure_callback = self._c.on_login_failure
                    error_callback = None
        if login_ok:
            if zero_response:
                _logger.info(
                    "CTP market-data read-only login compatibility: response_id=0; "
                    "correlated identity unavailable"
                )
            _logger.info(
                "CTP market-data login ok (generation=%s, trading_day=%s, pending=%d, "
                "trading_day_changed=%s)",
                generation,
                trading_day,
                pending,
                previous_day is not None and previous_day != trading_day,
            )
        else:
            # Fixed reason tokens only; the venue message stays redacted.
            _logger.log(
                logging.WARNING if should_log_refusal(max(refusal_count, 1)) else logging.DEBUG,
                "CTP market-data login failed (generation=%s, error_id=%s, error_msg=%s, "
                "reason=%s, retryable=%s, attempt=%s, retry_in=%s)",
                generation,
                error_id,
                "[redacted]",
                refusal.reason if refusal is not None else "unknown",
                refusal.retryable if refusal is not None else False,
                refusal_count,
                retry_in,
            )
        if subscribe is not None and subscribe[0] is not None:
            self._c._invoke_native_request(subscribe[0], "SubscribeMarketData", subscribe[1])
        if callback is not None:
            callback(pRspUserLogin)
        if failure_callback is not None:
            failure_callback(refusal)
        if error_callback is not None:
            error_callback(error_info)

    @staticmethod
    def _source_identity_text(value):
        """Keep only exact nonempty callback strings; never synthesize fields."""

        return value if type(value) is str and value else None

    @_fence_md_spi_callback
    def OnRtnDepthMarketData(self, pDepthMarketData):
        with self._c._state_lock:
            if not self._is_current_locked():
                return
            callback = self._c.on_tick
            generation_callback = self._c.on_tick_with_generation
            connection_generation = self._c._connection_generation
        if generation_callback is not None:
            generation_callback(pDepthMarketData, connection_generation)
        elif callback is not None:
            callback(pDepthMarketData)

    @_fence_md_spi_callback
    def OnRspSubMarketData(self, pSpecificInstrument, pRspInfo, nRequestID, bIsLast):
        with self._c._state_lock:
            if not self._is_current_locked():
                return
            callback = self._c.on_subscribe
            response_callback = self._c.on_subscribe_response
            connection_generation = self._c._connection_generation
        if callback is not None:
            callback(pSpecificInstrument, pRspInfo)
        if response_callback is not None:
            response_callback(
                pSpecificInstrument,
                pRspInfo,
                nRequestID,
                bIsLast,
                connection_generation,
            )

    @_fence_md_spi_callback
    def OnRspError(self, pRspInfo, nRequestID, bIsLast):
        with self._c._state_lock:
            if not self._is_current_locked():
                return
            callback = self._c.on_error
        if callback is not None:
            callback(pRspInfo)
