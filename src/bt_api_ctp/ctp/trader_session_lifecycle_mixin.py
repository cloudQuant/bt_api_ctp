"""Front connection, authenticate/login retry, settlement confirmation, and startup/join.

Split from ``ctp/client.py``.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from bt_api_ctp.query import (
    _new_query_session_scope,
    _QuerySessionScope,
)

from ._client_compat import client_attr as _client_attr
from ._client_values import (
    CtpNativeJoinWaitResult,
)
from ._ctp_base import CtpNativeAbiError
from .client_auth_models import (
    _CTP_EXECUTION_AUTHORIZATION_SEAL,
    CtpExecutionGateError,
    _CtpSettlementAuthorization,
    _is_ctp_core_execution_authority,
)
from .client_native_lifecycle import (
    _CTP_STOP_POLL_SECONDS,
    _TRADER_LOGIN_IDENTITY_SEAL,
    _claim_ctp_native_join,
    _clear_ctp_native_join_observer_policy,
    _ctp_native_api_release_confirmed,
    _CtpNativeJoinTracker,
    _gateway_partial_source_change,
    _mark_ctp_native_join_returned,
    _register_ctp_native_api,
    _release_retired_ctp_native_session_after_join,
    _retain_live_ctp_native_session,
    _set_retired_ctp_native_session_join_thread,
)
from .client_runtime_query_models import (
    _check_native_module,
    _flow_dir,
    _submit_trader_user_login,
)
from .client_trader_ingress_helpers import (
    _TraderLoginIdentityObservation,
    _TraderSessionRetryBinding,
)
from .client_trader_spi import (
    _TraderSpi,
)
from .ctp_structs_common import (
    CThostFtdcReqAuthenticateField,
    CThostFtdcReqUserLoginField,
    CThostFtdcSettlementInfoConfirmField,
)
from .ctp_trader_api import CThostFtdcTraderApi
from .session_relogin import (
    relogin_delay,
    transient_submit_code,
)

_logger = logging.getLogger("bt_api_ctp.ctp.client")


class _TraderSessionLifecycleMixin:
    """Front connection, authenticate/login retry, settlement confirmation, and startup/join."""

    def _next_request_id(self) -> int:
        with self._query_state_lock:
            self._req_id += 1
            return self._req_id

    def _record_request(self, request_type: str) -> None:
        with self._query_state_lock:
            self._request_counts[request_type] = self._request_counts.get(request_type, 0) + 1

    def _clear_settlement_readback_locked(
        self,
        reason: str,
        *,
        request_id: int | None = None,
    ) -> None:
        """Invalidate server-readback proof and revoke any native write grant."""

        self._settlement_observation_epoch += 1
        self._ready = False
        self._settlement_readback_verified = False
        self._settlement_proof_source = "none"
        self._settlement_proof_query_request_id = None
        self._last_session_error = {
            "error": reason,
            "query_request_id": request_id,
        }
        self._revoke_execution_gate_locked(reason)

    def _has_current_settlement_readback_locked(self) -> bool:
        return (
            self._settlement_readback_verified
            and self._settlement_proof_source == "confirmation_query"
            and self._settlement_proof_query_request_id is not None
            and self._settlement_connection_generation == self._connection_generation
            and self._settlement_account_fingerprint == self._account_fingerprint
            and self._settlement_trading_day == self._trading_day
        )

    def _bind_gateway_td_dispatch_coordinator(
        self, coordinator, *, account_scope, service_generation
    ):
        """Bind the owner-local coordinator for selected TD callback paths.

        Other session and clock writers do not yet participate, and MD has a
        separate partial binding. This cannot establish complete coverage or
        enable dispatch.
        """
        from bt_api_py.gateway_dispatch_claim import GatewayDispatchClaimCoordinator

        if type(
            coordinator
        ) is not GatewayDispatchClaimCoordinator or not coordinator.matches_owner(
            account_scope, service_generation
        ):
            raise ValueError("ctp_gateway_dispatch_owner_mismatch")
        with self._query_state_lock:
            if self._gateway_td_dispatch_coordinator is not None:
                raise ValueError("ctp_gateway_dispatch_coordinator_already_bound")
            self._gateway_td_dispatch_coordinator = coordinator

    def _gateway_td_connection_change(self):
        """Invalidate selected TD source writers, without CTP lock inversion."""
        return _gateway_partial_source_change(
            getattr(self, "_gateway_td_dispatch_coordinator", None)
        )

    def _on_front_connected(self) -> None:
        with self._query_state_lock:
            self._revoke_execution_gate_locked("ctp_execution_gate_connection_generation_changed")
            self._session_native_api = self._api
            # The registered front is fixed by start(); a reconnect does not
            # accept a mutable public ``front`` replacement.
            self._session_native_front = self._bound_front
            # A new connection supersedes a retry armed for the previous one;
            # it authenticates at once and its refusals count afresh.
            self._cancel_session_retry_locked()
            self._session_retry_generation = self._connection_generation + 1
            self._session_retry_failures = 0
            self._connection_generation += 1
            self._execution_preflight_epoch += 1
            self._connected = True
            self._ready = False
            self._authentication_state = "authenticating"
            self._login_state = "not_started"
            self._login_identity_observation = None
            self._trading_day = ""
            self._authentication_request_id = None
            self._authentication_connection_generation = None
            self._login_request_id = None
            self._login_connection_generation = None
            self._settlement_state = "unknown"
            self._settlement_request_id = None
            self._settlement_connection_generation = None
            self._settlement_account_fingerprint = None
            self._settlement_trading_day = None
            self._settlement_proof_source = "none"
            self._settlement_proof_query_request_id = None
            self._settlement_readback_verified = False
            self._last_session_error = {}

    def _on_front_disconnected(
        self, reason: Any, *, query_completion_origin: str = "front_disconnected"
    ) -> None:
        with self._query_state_lock:
            self._settlement_observation_epoch += 1
            # The link is gone: a pending same-connection retry is void; the
            # native API reconnects by itself and authenticates again.
            self._cancel_session_retry_locked()
            if query_completion_origin == "front_disconnected":
                _logger.warning(
                    "CTP trader front disconnected (reason=%s, generation=%s)",
                    reason,
                    self._connection_generation,
                )
            self._revoke_execution_gate_locked("ctp_execution_gate_disconnected")
            self._session_native_api = None
            self._session_native_front = None
            self._execution_preflight_epoch += 1
            self._connected = False
            self._ready = False
            self._authentication_state = "disconnected"
            self._login_state = "disconnected"
            self._login_identity_observation = None
            self._trading_day = ""
            self._authentication_request_id = None
            self._authentication_connection_generation = None
            self._login_request_id = None
            self._login_connection_generation = None
            self._settlement_state = "unknown"
            self._settlement_request_id = None
            self._settlement_connection_generation = None
            self._settlement_account_fingerprint = None
            self._settlement_trading_day = None
            self._settlement_proof_source = "none"
            self._settlement_proof_query_request_id = None
            self._settlement_readback_verified = False
            self._last_session_error = {"disconnect_reason": reason}
            # The vendor session that owned an outstanding ReqQry* is gone.
            self._query_native_inflight = None
            for accumulator in self._query_history.values():
                if accumulator.sealed:
                    continue
                accumulator.record_completion_origin(query_completion_origin)
                accumulator.error_code = -2
                accumulator.error_message = "connection_lost"
                accumulator.completed_at_utc = _client_attr("datetime", datetime).now(UTC)
                accumulator.sealed = True
                accumulator.event.set()

    def _begin_authenticate_locked(self) -> tuple[Any, int, int]:
        """Record one authentication request of the current link (lock held)."""

        field = _client_attr("CThostFtdcReqAuthenticateField", CThostFtdcReqAuthenticateField)()
        field.BrokerID = self._bound_broker_id
        field.UserID = self._bound_user_id
        field.AppID = self.app_id
        field.AuthCode = self.auth_code
        request_id = self._next_request_id()
        generation = self._connection_generation
        self._authentication_state = "authenticating"
        self._authentication_request_id = request_id
        self._authentication_connection_generation = generation
        self._record_request("authenticate")
        return field, request_id, generation

    def _submit_authenticate(self, api: Any, generation: int, request_id: int, field: Any) -> None:
        """Send one authentication request; a refused submit may arm a retry."""

        try:
            ret = self._invoke_session_native_request(api, "ReqAuthenticate", field, request_id)
        except Exception as exc:
            error = {"error": "authentication_submit_failed", "detail": type(exc).__name__}
            code: Any = -1
        else:
            if ret in (None, 0):
                return
            error = {"error": "authentication_submit_rejected", "submit_code": ret}
            code = ret
        retry_in = None
        with self._gateway_td_connection_change(), self._query_state_lock:
            if (
                self._authentication_request_id == request_id
                and self._authentication_connection_generation == generation
                and self._connection_generation == generation
            ):
                self._authentication_state = "failed"
                self._last_session_error = error
                retry_in = self._schedule_session_retry_locked(
                    generation, transient_submit_code(code), "authenticate"
                )
        _logger.warning(
            "CTP trader authentication request rejected (generation=%s, result=%s, retry_in=%s)",
            generation,
            code,
            retry_in,
        )

    def _begin_user_login_locked(self) -> tuple[Any, int, int]:
        """Record one login request of the current link (lock held)."""

        field = _client_attr("CThostFtdcReqUserLoginField", CThostFtdcReqUserLoginField)()
        field.BrokerID = self._bound_broker_id
        field.UserID = self._bound_user_id
        field.Password = self.password
        request_id = self._next_request_id()
        generation = self._connection_generation
        self._login_state = "logging_in"
        self._login_request_id = request_id
        self._login_connection_generation = generation
        self._record_request("login")
        return field, request_id, generation

    def _submit_user_login(self, api: Any, generation: int, request_id: int, field: Any) -> None:
        """Send one login request; a refused submit may arm a retry."""

        try:
            ret = self._invoke_session_native_request(
                api,
                "ReqUserLogin",
                field,
                request_id,
                request_submitter=lambda pinned_api, request_args: _client_attr(
                    "_submit_trader_user_login", _submit_trader_user_login
                )(pinned_api, *request_args),
            )
        except Exception as exc:
            error = {
                "error": "login_submit_failed",
                "detail": (exc.code if isinstance(exc, CtpNativeAbiError) else type(exc).__name__),
            }
            code: Any = -1
        else:
            if ret in (None, 0):
                return
            error = {"error": "login_submit_rejected", "submit_code": ret}
            code = ret
        retry_in = None
        with self._gateway_td_connection_change(), self._query_state_lock:
            if (
                self._login_request_id == request_id
                and self._login_connection_generation == generation
                and self._connection_generation == generation
            ):
                self._login_state = "failed"
                self._login_identity_observation = None
                self._trading_day = ""
                self._last_session_error = error
                retry_in = self._schedule_session_retry_locked(
                    generation, transient_submit_code(code), "login"
                )
        _logger.warning(
            "CTP trader login request rejected (generation=%s, result=%s, retry_in=%s)",
            generation,
            code,
            retry_in,
        )

    def _schedule_session_retry_locked(
        self, generation: Any, retryable: bool, step: str
    ) -> float | None:
        """Count one refusal and arm at most one retry of ``step`` (lock held).

        ``step`` is ``"authenticate"`` or ``"login"``.  Returns the delay, or
        ``None`` when no retry was armed (not retryable, disabled, the link is
        gone, or the per-connection cap was reached).
        """

        if self._session_retry_generation != generation:
            self._session_retry_generation = generation
            self._session_retry_failures = 0
        self._session_retry_failures += 1
        if (
            retryable is not True
            or self.session_retry_enabled is not True
            or step not in ("authenticate", "login")
            or type(generation) is not int
            or self._connection_generation != generation
            or not self._connected
            or self._api is None
            or self._spi is None
            or self._session_native_api is not self._api
        ):
            return None
        delay = _client_attr("relogin_delay", relogin_delay)(self._session_retry_failures)
        if delay is None:
            return None
        self._cancel_session_retry_locked()
        token = object()
        timer = self._session_retry_timer_factory(
            delay, self._session_retry_due, args=(token, generation, step, self._api, self._spi)
        )
        timer.daemon = True
        self._session_retry_timer = timer
        self._session_retry_token = token
        self._session_retry_binding = _TraderSessionRetryBinding(
            timer, token, generation, step, self._api, self._spi
        )
        try:
            timer.start()
        except BaseException:
            self._session_retry_timer = None
            self._session_retry_token = None
            self._session_retry_binding = None
            timer.cancel()
            raise
        return delay

    def _cancel_session_retry_locked(self) -> None:
        timer = self._session_retry_timer
        self._session_retry_timer = None
        self._session_retry_token = None
        self._session_retry_binding = None
        if timer is not None:
            timer.cancel()

    def _session_retry_current_locked(self, *, api: Any, spi: Any) -> bool:
        """Check a genuinely pending built-in timer, without scheduling or I/O."""
        binding = self._session_retry_binding
        if (
            type(binding) is not _TraderSessionRetryBinding
            or type(binding.timer) is not threading.Timer
            or binding.timer is not self._session_retry_timer
            or binding.token is not self._session_retry_token
            or binding.api is not api
            or binding.spi is not spi
            or self._api is not api
            or self._spi is not spi
            or self._session_native_api is not api
            or self._connected is not True
            or self.session_retry_enabled is not True
            or type(binding.generation) is not int
            or binding.generation != self._connection_generation
            or binding.generation != self._session_retry_generation
            or binding.step not in ("authenticate", "login")
            or binding.timer.finished.is_set()
            or not binding.timer._started.is_set()
        ):
            return False
        function = binding.timer.function
        if (
            getattr(function, "__self__", None) is not self
            or getattr(function, "__func__", None)
            is not _TraderSessionLifecycleMixin._session_retry_due
            or type(binding.timer.args) is not tuple
            or len(binding.timer.args) != 5
            or binding.timer.args[0] is not binding.token
            or type(binding.timer.args[1]) is not int
            or binding.timer.args[1] != binding.generation
            or type(binding.timer.args[2]) is not str
            or binding.timer.args[2] != binding.step
            or binding.timer.args[3] is not api
            or binding.timer.args[4] is not spi
            or binding.timer.kwargs
        ):
            return False
        return bool(
            (
                binding.step == "authenticate"
                and self._authentication_state == "failed"
                and self._login_state == "not_started"
            )
            or (
                binding.step == "login"
                and self._authentication_state == "authenticated"
                and self._login_state == "failed"
            )
        )

    def _session_retry_due(
        self, token: object, generation: int, step: str, api: Any, spi: Any
    ) -> None:
        """Timer callback: resend the refused step if the same link still waits."""

        with self._gateway_td_connection_change(), self._query_state_lock:
            if self._session_retry_token is not token:
                return
            self._session_retry_timer = None
            self._session_retry_token = None
            self._session_retry_binding = None
            if (
                self._api is not api
                or self._spi is not spi
                or self._session_native_api is not api
                or not self._connected
                or self._connection_generation != generation
            ):
                return
            if step == "authenticate":
                if self._authentication_state != "failed":
                    return
                field, request_id, _ = self._begin_authenticate_locked()
            else:
                if self._authentication_state != "authenticated" or self._login_state != "failed":
                    return
                field, request_id, _ = self._begin_user_login_locked()
            attempt = self._session_retry_failures + 1
        _logger.info("CTP trader %s retry (generation=%s, attempt=%s)", step, generation, attempt)
        if step == "authenticate":
            self._submit_authenticate(api, generation, request_id, field)
        else:
            self._submit_user_login(api, generation, request_id, field)

    @property
    def last_login_trading_day(self) -> str | None:
        """Trading day of the latest accepted login (kept across reconnects)."""

        with self._query_state_lock:
            return self._last_login_trading_day

    def _require_settlement_write_locked(
        self,
        execution_capability: object | None,
        settlement_authorization: object | None,
        settlement_environment_profile: object | None,
        settlement_environment_verified: object,
    ) -> _CtpSettlementAuthorization:
        installed = self._execution_gate_capability
        if installed is None or not _is_ctp_core_execution_authority(installed):
            raise CtpExecutionGateError("ctp_execution_gate_capability_required")
        if execution_capability is not installed:
            raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
        self._require_bound_identity_locked(require_active_front=True)
        if (
            type(settlement_authorization) is not _CtpSettlementAuthorization
            or settlement_authorization._seal is not _CTP_EXECUTION_AUTHORIZATION_SEAL
            or settlement_authorization._client_ref() is not self
            or settlement_authorization._capability is not installed
            or settlement_authorization._used
            or settlement_authorization._scope != "settlement_confirmation"
            or settlement_authorization._budget != 1
            or settlement_authorization._connection_generation != self._connection_generation
            or settlement_authorization._account_fingerprint != f"acct_{self._account_fingerprint}"
            or settlement_authorization._trading_day != self._trading_day
            or settlement_environment_verified is not True
            or str(settlement_environment_profile or "").strip()
            != settlement_authorization._environment_profile
        ):
            raise CtpExecutionGateError("ctp_settlement_authorization_required")
        if self.auto_settlement_confirm is not False:
            raise CtpExecutionGateError("ctp_execution_gate_auto_settlement_confirm_enabled")
        if self._execution_gate_proof is not None:
            raise CtpExecutionGateError("ctp_execution_gate_settlement_requires_disarmed")
        if not self.is_read_only_ready or self._connection_generation <= 0 or not self._trading_day:
            raise CtpExecutionGateError("ctp_execution_gate_session_not_read_only_ready")
        if self._api is None or self._api is not self._session_native_api:
            raise CtpExecutionGateError("ctp_execution_gate_native_api_mismatch")
        if (
            self._api is not settlement_authorization._native_api
            or self._spi is not settlement_authorization._native_spi
        ):
            raise CtpExecutionGateError("ctp_settlement_authorization_required")
        if settlement_authorization._observation_check is not None:
            settlement_authorization._observation_check()
        return settlement_authorization

    def _request_settlement_confirmation(
        self,
        *,
        execution_capability: object | None = None,
        settlement_authorization: object | None = None,
        settlement_environment_profile: object | None = None,
        settlement_environment_verified: object = False,
        expected_generation: int | None = None,
    ) -> bool:
        with self._query_state_lock:
            authorization = self._require_settlement_write_locked(
                execution_capability,
                settlement_authorization,
                settlement_environment_profile,
                settlement_environment_verified,
            )
            if (
                expected_generation is not None
                and expected_generation != self._connection_generation
            ):
                return False
            if self._settlement_state == "confirmed":
                return True
            if (
                self._execution_gate_capability is not None
                and self._settlement_request_id is not None
            ):
                # One managed confirmation attempt is allowed per connection.
                return self._settlement_state == "confirming"
            api = self._api
            if api is None:
                raise CtpExecutionGateError("ctp_execution_gate_native_api_unavailable")
            # The terminal write consumes its independently issued budget and
            # invalidates every arm token/proof issued from the preceding
            # preflight epoch before a native method can run.
            authorization._used = True
            self._execution_preflight_epoch += 1
            self._revoke_execution_gate_locked("ctp_settlement_confirmation_invalidated_preflight")
            field = _client_attr(
                "CThostFtdcSettlementInfoConfirmField", CThostFtdcSettlementInfoConfirmField
            )()
            field.BrokerID = self._bound_broker_id
            field.InvestorID = self._bound_user_id
            request_id = self._next_request_id()
            self._settlement_done.clear()
            self._settlement_state = "confirming"
            self._settlement_request_id = request_id
            self._settlement_connection_generation = self._connection_generation
            self._settlement_account_fingerprint = self._account_fingerprint
            self._settlement_trading_day = self._trading_day
            self._ready = False
            self._settlement_readback_verified = False
            self._record_request("settlement_confirm")
            generation = self._connection_generation
        try:
            ret = self._invoke_session_native_request(
                api,
                "ReqSettlementInfoConfirm",
                field,
                request_id,
                settlement_authorization=authorization,
            )
        except Exception as exc:
            with self._query_state_lock:
                if (
                    self._settlement_state == "confirming"
                    and self._settlement_request_id == request_id
                    and self._settlement_connection_generation == generation
                    and self._connection_generation == generation
                ):
                    self._settlement_observation_epoch += 1
                    self._settlement_state = "failed"
                    self._last_session_error = {
                        "error": "settlement_confirm_submit_failed",
                        "detail": type(exc).__name__,
                    }
            return False
        if ret not in (None, 0):
            with self._query_state_lock:
                if (
                    self._settlement_state == "confirming"
                    and self._settlement_request_id == request_id
                    and self._settlement_connection_generation == generation
                    and self._connection_generation == generation
                ):
                    self._settlement_observation_epoch += 1
                    self._settlement_state = "failed"
                    self._last_session_error = {
                        "error": "settlement_confirm_submit_rejected",
                        "submit_code": ret,
                    }
            return False
        with self._query_state_lock:
            if self._connection_generation != generation:
                return False
            if self._settlement_request_id != request_id:
                return False
            if self._settlement_state == "failed":
                return False
            return True

    def _accept_settlement_callback(self, request_id: int, field: Any = None) -> bool:
        """Fence confirmation responses by request, generation and pending state."""
        with self._query_state_lock:
            accepted = (
                self._settlement_state == "confirming"
                and self._settlement_request_id == int(request_id)
                and self._settlement_connection_generation == self._connection_generation
                and self._settlement_account_fingerprint == self._account_fingerprint
                and self._settlement_trading_day == self._trading_day
            )
            field_broker = str(getattr(field, "BrokerID", "") or "")
            field_investor = str(getattr(field, "InvestorID", "") or "")
            field_trading_day = str(
                getattr(field, "TradingDay", "") or getattr(field, "ConfirmDate", "") or ""
            )
            if field_broker and field_broker != self._bound_broker_id:
                accepted = False
            if field_investor and field_investor != self._bound_user_id:
                accepted = False
            if field_trading_day and field_trading_day != self._trading_day:
                accepted = False
            if not accepted:
                self._settlement_late_callback_count += 1
                return False
            return True

    def confirm_settlement(
        self,
        timeout: float = 5.0,
        *,
        _execution_capability: object | None = None,
        _settlement_authorization: object | None = None,
        _settlement_environment_profile: object | None = None,
        _settlement_environment_verified: object = False,
    ) -> bool:
        """Submit confirmation; trading stays read-only until server readback."""
        with self._query_state_lock:
            self._require_settlement_write_locked(
                _execution_capability,
                _settlement_authorization,
                _settlement_environment_profile,
                _settlement_environment_verified,
            )
            if not self.is_read_only_ready:
                return False
            if self._settlement_state == "confirmed":
                return True
        if not self._request_settlement_confirmation(
            execution_capability=_execution_capability,
            settlement_authorization=_settlement_authorization,
            settlement_environment_profile=_settlement_environment_profile,
            settlement_environment_verified=_settlement_environment_verified,
        ):
            return False
        if not self._settlement_done.wait(max(float(timeout), 0.0)):
            with self._query_state_lock:
                if self._settlement_state == "confirmed":
                    return True
                if self._settlement_state == "confirming":
                    self._settlement_observation_epoch += 1
                    self._settlement_state = "failed"
                    self._ready = False
                    self._last_session_error = {"error": "settlement_confirm_timeout"}
                return False
        return self._settlement_state == "confirmed"

    def get_session_state(self) -> dict[str, Any]:
        """Return distinct authentication, login, settlement and query state."""
        with self._query_state_lock:
            execution_gate = self._execution_gate_state_locked()
            return {
                "connected": self._connected,
                "auth_state": self._authentication_state,
                "login_state": self._login_state,
                "settlement_state": self._settlement_state,
                "read_only_ready": self.is_read_only_ready,
                "trading_ready": self.is_trading_ready,
                "ready": self.is_ready,
                "auto_settlement_confirm": self.auto_settlement_confirm,
                "front_id": self._front_id,
                "session_id": self._session_id,
                "trading_day": self._trading_day,
                "connection_generation": self._connection_generation,
                "account_fingerprint": self._account_fingerprint,
                "settlement_request_id": self._settlement_request_id,
                "settlement_connection_generation": self._settlement_connection_generation,
                "settlement_account_fingerprint": self._settlement_account_fingerprint,
                "settlement_trading_day": self._settlement_trading_day,
                "settlement_late_callback_count": self._settlement_late_callback_count,
                "settlement_proof_source": self._settlement_proof_source,
                "settlement_proof_query_request_id": self._settlement_proof_query_request_id,
                "settlement_readback_verified": (self._has_current_settlement_readback_locked()),
                "authentication_request_id": self._authentication_request_id,
                "authentication_connection_generation": (
                    self._authentication_connection_generation
                ),
                "authentication_late_callback_count": (self._authentication_late_callback_count),
                "login_request_id": self._login_request_id,
                "login_connection_generation": self._login_connection_generation,
                "login_late_callback_count": self._login_late_callback_count,
                "request_counts": dict(self._request_counts),
                "last_error": dict(self._last_session_error),
                "execution_gate_managed": execution_gate["managed"],
                "execution_gate_armed": execution_gate["armed"],
                "execution_gate_connection_generation": execution_gate["connection_generation"],
                "execution_gate_instrument": execution_gate["instrument"],
                "execution_gate_scope_version": execution_gate["scope_version"],
                "execution_gate_authorized_instruments": execution_gate["authorized_instruments"],
                "execution_gate_proof_sha256": execution_gate["proof_sha256"],
                "execution_gate_revocation_reason": execution_gate["revocation_reason"],
            }

    def issued_query_evidence(self, issuer: object) -> bool:
        """Whether ``issuer`` is this client's private query-evidence issuer.

        Identity only: lets a consumer check that a session scope or query
        source came from this exact client without exposing the issuer.
        """

        return issuer is self._query_evidence_issuer

    def get_query_session_scope(self) -> _QuerySessionScope:
        """Return an opaque typed scope for strict read-only query consumers.

        The returned object is issued by this client instance and carries the
        current account/day/generation identity.  It is separate from the
        historical mapping returned by :meth:`get_session_state`, which stays
        a compatibility diagnostic view and cannot certify a query result.
        """

        # Capture this strict scope after the public session read.  This
        # preserves query-completion-to-scope latency in the same clock
        # domain when a client supplies a delayed session readback.  The
        # mapping returned by that read is deliberately ignored: only the
        # typed scope created below is trusted by evidence consumers.
        self.get_session_state()
        with self._query_state_lock:
            observation = self._current_login_identity_locked()
            if observation is None:
                broker_id = ""
                investor_id = ""
                trading_day = ""
                account_fingerprint = ""
                read_only_ready = False
            else:
                broker_id = observation.broker_id
                investor_id = observation.user_id
                trading_day = observation.trading_day
                account_fingerprint = hashlib.sha256(
                    f"{broker_id}:{investor_id}".encode()
                ).hexdigest()[:16]
                read_only_ready = True
            return _new_query_session_scope(
                issuer=self._query_evidence_issuer,
                account_fingerprint=account_fingerprint,
                connection_generation=self._connection_generation,
                trading_day=trading_day,
                broker_id=broker_id,
                investor_id=investor_id,
                read_only_ready=read_only_ready,
                captured_at_utc=_client_attr("datetime", datetime).now(UTC),
                captured_monotonic=_client_attr("time", time).monotonic(),
                source_tags=self._query_source_tags_locked(),
            )

    def _query_source_tags_locked(
        self,
    ) -> tuple[str, str, str, str, int, int] | None:
        """Capture the current immutable native callback-source identity.

        The callback registration's connection generation is intentionally
        retained as its own source tag. It can differ from the logical query
        connection generation after the initial front-connected callback.
        """

        api = self._api
        spi = self._spi
        if api is None or spi is None:
            return None
        tags = getattr(spi, "_callback_source_tags", None)
        if tags is not None:
            values = (
                getattr(tags, "source_instance_id", None),
                getattr(tags, "native_client_epoch", None),
                getattr(tags, "native_api_source_id", None),
                getattr(tags, "native_spi_source_id", None),
                getattr(tags, "native_api_generation", None),
                getattr(tags, "connection_generation", None),
            )
        else:
            values = (
                self._callback_source_instance_id,
                self._native_client_epoch,
                self._native_api_source_id,
                getattr(spi, "_native_spi_source_id", None),
                self._native_api_generation,
                self._connection_generation,
            )
        if (
            any(type(value) is not str or not value for value in values[:4])
            or type(values[4]) is not int
            or values[4] <= 0
            or type(values[5]) is not int
            or values[:3]
            != (
                self._callback_source_instance_id,
                self._native_client_epoch,
                self._native_api_source_id,
            )
            or values[3] != getattr(spi, "_native_spi_source_id", None)
            or values[4] != self._native_api_generation
        ):
            return None
        return values

    def _current_login_identity_locked(
        self,
    ) -> _TraderLoginIdentityObservation | None:
        observation = self._login_identity_observation
        ingress = self._callback_ingress
        if (
            (ingress is not None and ingress.poisoned)
            or type(observation) is not _TraderLoginIdentityObservation
            or observation._seal is not _TRADER_LOGIN_IDENTITY_SEAL
            or observation.connection_generation != self._connection_generation
            or observation.connection_generation <= 0
            or observation.request_id <= 0
            or observation.broker_id != self._bound_broker_id
            or observation.user_id != self._bound_user_id
            or observation.trading_day != self._trading_day
            or self._login_state != "logged_in"
            or self._authentication_state != "authenticated"
            or not self._connected
        ):
            return None
        if not self._bound_identity_is_current(require_active_front=False):
            return None
        return observation

    def get_request_counts(self) -> dict[str, int]:
        """Return a read-only snapshot of native requests issued this session."""
        with self._query_state_lock:
            return dict(self._request_counts)

    def _reserve_start_generation(self) -> int:
        """Reserve one startup generation before creating the native API."""

        with self._gateway_td_connection_change(), self._query_state_lock:
            # Preserve the managed-gate revocation contract even when this is
            # a rejected re-entrant start attempt.
            self._revoke_execution_gate_locked("ctp_execution_gate_client_start")
            if self._pending_native_join_api_ids:
                raise RuntimeError("ctp_trader_client_native_join_pending")
            if self._api is not None or self._starting_generation is not None:
                raise RuntimeError("ctp_trader_client_already_started")
            if self._startup_api_phase == "factory_uncertain":
                raise RuntimeError("ctp_trader_client_startup_factory_uncertain")
            if self._startup_api_phase == "api_created":
                startup_api = self._startup_native_api
                if (
                    startup_api is None
                    or self._last_stopped_native_api is not startup_api
                    or not _ctp_native_api_release_confirmed(startup_api)
                ):
                    raise RuntimeError("ctp_trader_client_startup_api_custody_unresolved")
            self._lifecycle_generation += 1
            generation = self._lifecycle_generation
            self._starting_generation = generation
            self._startup_cancel_event.clear()
            return generation

    def _clear_start_reservation(self, generation: int) -> None:
        with self._query_state_lock:
            if self._starting_generation == generation:
                self._starting_generation = None

    def _is_start_current_locked(self, api: Any, spi: Any, generation: int) -> bool:
        return (
            self._lifecycle_generation == generation
            and self._starting_generation == generation
            and self._api is api
            and self._spi is spi
            and not self._startup_cancel_event.is_set()
        )

    def _run_startup_call(
        self,
        api: Any,
        spi: Any,
        generation: int,
        callback: Callable[[], Any],
        *,
        starts_native_thread: bool = False,
    ) -> tuple[bool, bool]:
        """Run one native startup call with pre/post cancellation fences."""

        with self._query_state_lock:
            if not self._is_start_current_locked(api, spi, generation):
                return False, False
            if starts_native_thread:
                # A re-entrant stop from Init() must treat the API as live
                # before the vendor is allowed to create its callback thread.
                self._native_init_started = True
                self._join_active = self._join_observer_for_api_locked(api)
            # stop() sets its event before it waits for this lock.  Repeat the
            # precondition immediately before entering native code so a stop
            # that arrived during the preceding bookkeeping cancels this step.
            if not self._is_start_current_locked(api, spi, generation):
                if starts_native_thread:
                    self._native_init_started = False
                    self._join_active = False
                return False, False
            ingress = self._callback_ingress
            self._native_request_inflight_refs += 1
            if ingress is not None:
                ingress.native_call_refs += 1

        callback_error: BaseException | None = None
        try:
            callback()
        except BaseException as exc:
            callback_error = exc
            raise
        finally:
            run_inline_deferred_cleanup = False
            with self._query_state_lock:
                self._native_request_inflight_refs = max(0, self._native_request_inflight_refs - 1)
                if ingress is not None:
                    ingress.native_call_refs = max(0, ingress.native_call_refs - 1)
                    if callback_error is not None:
                        self._poison_callback_ingress_locked("native_call_ambiguous")
                state = self._callback_ingress
                pending = self._callback_ingress_deferred_cleanup
                if (
                    pending is not None
                    and pending[0] is api
                    and pending[4] is True
                    and not self._callback_ingress_cleanup_scheduled
                    and self._native_request_inflight_refs == 0
                    and self._callback_inflight_refs == 0
                    and (
                        state is None or (state.native_call_refs == 0 and state.callback_refs == 0)
                    )
                ):
                    self._callback_ingress_cleanup_scheduled = True
                    run_inline_deferred_cleanup = True
                else:
                    self._maybe_finish_deferred_native_release_locked()
            if run_inline_deferred_cleanup:
                try:
                    self._finish_deferred_native_release()
                except BaseException:
                    if callback_error is None:
                        raise
                    _logger.exception(
                        "CTP trader deferred startup cleanup failed while preserving startup error"
                    )
        with self._query_state_lock:
            return True, self._is_start_current_locked(api, spi, generation)

    def _abort_startup(
        self,
        api: Any,
        spi: Any,
        generation: int,
        *,
        native_init_may_be_live: bool = False,
    ) -> bool:
        """Clean up a failed startup only while this generation owns it."""

        release_now = False
        observe_join = False
        release_inline = False
        with self._gateway_td_connection_change(), self._query_state_lock:
            if not self._is_start_current_locked(api, spi, generation):
                return False
            native_live = native_init_may_be_live or self._native_init_started
            join_observer = self._join_observer_for_api_locked(api)
            if native_live:
                self._pending_native_join_api_ids.add(id(api))
                _retain_live_ctp_native_session(api, spi, self._thread if join_observer else None)
                observe_join = join_observer
                # A Join observer is installed below for this exact retained
                # API.  Record the same bounded join facts the normal stop path
                # records so a later receipt cannot report join_required=False.
                self._last_stop_join_required = bool(join_observer)
                self._last_stop_join_thread = self._thread
                self._last_stop_join_tracker = self._native_join_tracker
                if not join_observer and self._callback_ingress_deferred_cleanup is None:
                    # Record the owner in this lock: re-recording it after the
                    # lock could revive a record a drained worker had already
                    # released and cleared.
                    self._callback_ingress_deferred_cleanup = (api, spi, True, False, False)
            else:
                self._pending_native_join_api_ids.add(id(api))
                if join_observer:
                    release_now = True
                else:
                    _retain_live_ctp_native_session(api, spi, None)
                    self._callback_ingress_deferred_cleanup = (api, spi, False, False, False)
                    # Init was never entered, so release promptly once no
                    # lease is in flight. Claim before ``_api`` is cleared so
                    # the ingress setter cannot schedule a second worker.
                    release_inline = self._claim_uninitialized_no_join_release_locked(api)
            self._api = None
            self._thread = None
            self._join_active = False
            self._native_init_started = False
            self._starting_generation = None
            self._lifecycle_generation += 1
            # Record this exact API as the one startup cleanup stopped so a
            # retry can pass the custody guard once Release is confirmed.
            self._last_stopped_native_api = api
            self._last_stopped_connection_generation = self._connection_generation

        if observe_join:
            with suppress(Exception):
                api.RegisterSpi(None)
            self._start_join_observer(api)
        elif release_now:
            self._release_native_api_immediately(api, spi)
        elif release_inline:
            self._finish_deferred_native_release()
        elif not join_observer:
            with self._query_state_lock:
                self._maybe_finish_deferred_native_release_locked()
        return True

    def _join_native_api(self, api: Any, *, _already_claimed: bool = False) -> None:
        if not _already_claimed and not _claim_ctp_native_join(api):
            return
        tracker = self._native_join_tracker
        tracker.begin()
        join_returned = False
        try:
            join_result = api.Join()
            join_returned = True
            tracker.returned(join_result)
            _mark_ctp_native_join_returned(api)
        except BaseException as exc:
            tracker.failed(exc)
            raise
        finally:
            if join_returned:
                with self._query_state_lock:
                    if self._api is api:
                        self._join_active = False
                        self._native_init_started = False
                    if self._thread is threading.current_thread():
                        self._thread = None
                retired_session_released = _release_retired_ctp_native_session_after_join(api)
                if retired_session_released:
                    with self._query_state_lock:
                        self._pending_native_join_api_ids.discard(id(api))
                        _clear_ctp_native_join_observer_policy(
                            self._join_observer_policy_by_api_id, api
                        )

    def wait_native_join(self, timeout: float) -> CtpNativeJoinWaitResult:
        """Wait at most ``timeout`` seconds for the latest native Join call.

        ``timeout`` must be finite and between zero and 60 seconds. The typed
        result reports whether Join returned or raised; a returned Join does
        not certify a successful ``Release`` or an empty process.
        """

        return self._native_join_tracker.wait(timeout)

    def _start_join_observer(self, api: Any) -> bool:
        """Start one Join observer for either the current or retired session."""

        with self._query_state_lock:
            if not self._join_observer_for_api_locked(api):
                return False
        thread = threading.Thread(
            target=self._join_native_api,
            args=(api,),
            kwargs={"_already_claimed": True},
            daemon=True,
        )
        with self._query_state_lock:
            if self._api is api:
                if self._thread is not None or not _claim_ctp_native_join(api):
                    return False
                self._thread = thread
                self._join_active = True
            elif not _set_retired_ctp_native_session_join_thread(api, thread):
                return False
        thread.start()
        return True

    def start(self, block=False, *, join_observer=True):
        """Start this API generation, optionally without a Join observer."""

        if type(join_observer) is not bool:
            raise ValueError("join_observer must be an exact bool")
        if block and not join_observer:
            raise ValueError("join_observer=False cannot be combined with block=True")
        with self._query_state_lock:
            ingress_state = self._callback_ingress
            if ingress_state is not None and (
                ingress_state.poisoned or ingress_state.phase != "PRE_START"
            ):
                raise CtpExecutionGateError("ctp_callback_ingress_owner_not_startable")
        _client_attr("_check_native_module", _check_native_module)()
        generation = self._reserve_start_generation()
        with self._query_state_lock:
            # A fresh start is admitted only after the previous exact API has
            # left native custody. Reset the single-attempt startup projection
            # only after that reservation succeeds.
            self._startup_api_attempt_id = None
            self._startup_api_phase = "preflight_no_owner"
            self._startup_native_api = None
            self._startup_base_connection_generation = self._connection_generation
            self._last_stopped_native_api = None
            self._last_stopped_connection_generation = 0
            self._last_stop_join_required = False
            self._last_stop_join_thread = None
            self._last_stop_join_tracker = None
        try:
            with self._query_state_lock:
                self._require_bound_identity_locked(require_active_front=False)
            flow = (
                self._trusted_flow.native_path("td")
                if self._trusted_flow is not None
                else _client_attr("_flow_dir", _flow_dir)(
                    f"td_{self._bound_broker_id}_{self._bound_user_id}"
                )
            )
        except BaseException:
            self._clear_start_reservation(generation)
            raise
        api = None
        api_attempt_id = uuid.uuid4().hex
        with self._query_state_lock:
            self._startup_api_attempt_id = api_attempt_id
            self._startup_api_phase = "factory_uncertain"
        try:
            api = _client_attr("CThostFtdcTraderApi", CThostFtdcTraderApi).CreateFtdcTraderApi(flow)
            if api is None:
                # A factory that was entered but returned no usable object is
                # not proof that no native allocation occurred.
                raise RuntimeError("ctp_native_api_factory_returned_no_api")
            with self._query_state_lock:
                self._join_observer_policy_by_api_id[id(api)] = (api, join_observer)
                self._startup_native_api = api
                self._startup_api_phase = "api_created"
                self._native_init_started = False
                self._join_active = False
                self._native_join_tracker = _CtpNativeJoinTracker()
            _client_attr("_register_ctp_native_api", _register_ctp_native_api)(api)
        except BaseException:
            with self._query_state_lock:
                self._poison_callback_ingress_locked("source_gap")
            if api is not None:
                try:
                    self._stop_uninitialized_native_api(api, spi=None)
                except BaseException:
                    pass
            self._clear_start_reservation(generation)
            raise
        with self._query_state_lock:
            cancelled_before_spi = (
                self._starting_generation != generation
                or self._lifecycle_generation != generation
                or self._startup_cancel_event.is_set()
            )
        if cancelled_before_spi:
            with self._query_state_lock:
                self._poison_callback_ingress_locked("owner_stop")
            self._stop_uninitialized_native_api(api, spi=None)
            self._clear_start_reservation(generation)
            return
        try:
            spi = _client_attr("_TraderSpi", _TraderSpi)(self, api)
        except BaseException:
            with self._query_state_lock:
                self._poison_callback_ingress_locked("source_gap")
            try:
                self._stop_uninitialized_native_api(api, spi=None)
            except BaseException:
                pass
            self._clear_start_reservation(generation)
            raise
        with self._gateway_td_connection_change(), self._query_state_lock:
            if (
                self._starting_generation != generation
                or self._lifecycle_generation != generation
                or self._startup_cancel_event.is_set()
            ):
                cancelled_before_registration = True
            else:
                cancelled_before_registration = False
                # Keep the exact API in startup custody while SPI construction
                # runs. Publishing it on ``_api`` here would let a concurrent
                # stop call Release while the constructor is still using it.
                self._api = api
                self._spi = spi
                spi._native_api_generation = self._native_api_generation
                spi._native_client_epoch = self._native_client_epoch
                spi._native_api_source_id = self._native_api_source_id
                from .callback_ingress import CtpTraderCallbackSourceTagsV2

                spi._callback_source_tags = CtpTraderCallbackSourceTagsV2(
                    source_instance_id=self._callback_source_instance_id,
                    native_client_epoch=self._native_client_epoch,
                    native_api_source_id=self._native_api_source_id,
                    native_spi_source_id=spi._native_spi_source_id,
                    native_api_generation=self._native_api_generation,
                    connection_generation=self._connection_generation,
                )
                if self._callback_ingress is not None:
                    self._callback_ingress.current_source_tags = (
                        spi._callback_source_tags.source_instance_id,
                        spi._callback_source_tags.native_client_epoch,
                        spi._callback_source_tags.native_api_source_id,
                        spi._callback_source_tags.native_spi_source_id,
                        spi._callback_source_tags.native_api_generation,
                        spi._callback_source_tags.connection_generation,
                    )
                    self._callback_ingress.current_source_tags_object = spi._callback_source_tags
                    self._callback_ingress.phase = "PRE_LOGIN"
                self._native_init_started = False
                self._join_active = False
                self._native_join_tracker = _CtpNativeJoinTracker()
        if cancelled_before_registration:
            with self._query_state_lock:
                self._poison_callback_ingress_locked("owner_stop")
            self._stop_uninitialized_native_api(api, spi=spi)
            return

        init_invoked = False

        # ``RegisterFront`` below always receives this immutable value.  Keep
        # the exact native-front binding alongside the native API so a later
        # public ``front`` mutation cannot be mistaken for a verified
        # environment on reconnect.
        with self._gateway_td_connection_change(), self._query_state_lock:
            source_changed = self._api is not api or self._spi is not spi
            if not source_changed:
                self._session_native_front = self._bound_front
        if source_changed:
            self._abort_startup(api, spi, generation)
            return

        def init_native_api() -> None:
            nonlocal init_invoked
            init_invoked = True
            api.Init()

        try:
            startup_calls = (
                lambda: api.RegisterSpi(spi),
                lambda: api.SubscribePrivateTopic(int(self.private_topic_resume_type)),
                lambda: api.SubscribePublicTopic(int(self.public_topic_resume_type)),
                lambda: api.RegisterFront(self._bound_front),
            )
            for startup_call in startup_calls:
                invoked, active = self._run_startup_call(api, spi, generation, startup_call)
                if not invoked or not active:
                    self._abort_startup(api, spi, generation)
                    return
            invoked, active = self._run_startup_call(
                api,
                spi,
                generation,
                init_native_api,
                starts_native_thread=True,
            )
            if not invoked:
                self._abort_startup(api, spi, generation)
                return
            if not active:
                # stop() detached this API while Init was running. The exact
                # generation's policy owns its already-scheduled cleanup.
                if join_observer:
                    self._start_join_observer(api)
                return
        except BaseException:
            # Init is a void vendor call. Preserve the exact generation's
            # selected cleanup policy when it raises after entry.
            handled = self._abort_startup(
                api,
                spi,
                generation,
                native_init_may_be_live=init_invoked,
            )
            if init_invoked and not handled:
                # A concurrent stop may have set the cancellation fence while
                # Init raised.  Attach the observer whether it already
                # retained the session or is about to do so.
                if join_observer:
                    self._start_join_observer(api)
            raise

        if block:
            with self._query_state_lock:
                current = self._is_start_current_locked(api, spi, generation)
            if not current:
                self._start_join_observer(api)
                return
            try:
                self._join_native_api(api)
            except KeyboardInterrupt:
                pass
            finally:
                self.stop()
            return

        if join_observer:
            self._start_join_observer(api)

    def wait_ready(self, timeout=15, *, should_stop: Callable[[], bool] | None = None):
        """Wait for login, direct confirmation and matching server readback."""
        deadline = _client_attr("time", time).monotonic() + timeout
        while _client_attr("time", time).monotonic() < deadline:
            if should_stop is not None and should_stop():
                return False
            if self.is_ready:
                return True
            with self._query_state_lock:
                should_read_back = (
                    self.auto_settlement_confirm
                    and self.is_read_only_ready
                    and self._settlement_state == "confirmed"
                    and self._settlement_proof_source == "direct_confirmation"
                    and not self._has_current_settlement_readback_locked()
                )
            if should_read_back:
                remaining = max(0.0, deadline - _client_attr("time", time).monotonic())
                if should_stop is None:
                    self.verify_settlement_confirmation(timeout=min(5.0, remaining))
                else:
                    self.verify_settlement_confirmation(
                        timeout=min(5.0, remaining),
                        should_stop=should_stop,
                    )
                continue
            remaining = max(0.0, deadline - _client_attr("time", time).monotonic())
            interval = _CTP_STOP_POLL_SECONDS if should_stop is not None else 0.2
            _client_attr("time", time).sleep(min(interval, remaining))
        if should_stop is not None and should_stop():
            return False
        return self.is_ready
