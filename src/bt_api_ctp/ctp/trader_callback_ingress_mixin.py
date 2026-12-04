"""Callback ingress installation, session binding, and managed native call leases.

Split from ``ctp/client.py``.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
import uuid
from collections.abc import Callable
from typing import Any

from ._client_compat import client_attr as _client_attr
from .client_auth_models import (
    _CTP_EXECUTION_AUTHORIZATION_SEAL,
    CtpExecutionGateError,
    _CtpDirectNativeWriteAuthorization,
    _CtpNativeRequestDeadlineExpired,
    _CtpNativeRequestDispatchOutcome,
    _CtpRuntimeSimNowWriteAuthorization,
    _CtpSettlementAuthorization,
    _validate_managed_cancel_identity,
)
from .client_native_lifecycle import (
    _TRADER_LOGIN_IDENTITY_SEAL,
)
from .client_runtime_query_models import (
    _AsyncInstrumentQuery,
    _order_action_identity,
    _order_insert_identity,
)
from .client_trader_ingress_helpers import (
    _CTP_INGRESS_SAFE_REQUEST_METHODS,
    _CTP_MANAGED_NATIVE_CALL_LEASE_SEAL,
    CtpManagedNativeCallLeaseV2,
    _copy_managed_native_field,
    _is_callback_ingress_poison_receipt,
    _managed_native_binding_payload,
    _managed_native_field_scalar,
    _TraderCallbackIngressState,
)
from .client_trader_spi import (
    _dispatch_trader_spi_callback,
    _TraderSpi,
)

_logger = logging.getLogger("bt_api_ctp.ctp.client")


class _TraderCallbackIngressMixin:
    """Callback ingress installation, session binding, and managed native call leases."""

    def _poison_callback_ingress_locked(
        self,
        reason_code: str,
        *,
        source_tags: tuple[str, str, str, str, int, int] | None = None,
    ) -> None:
        """Latch a one-way managed-source fence while the lifecycle lock is held."""

        state = getattr(self, "_callback_ingress", None)
        if state is None or state.poisoned:
            return
        allowed_reasons = {
            "owner_stop",
            "source_replaced",
            "disconnect",
            "lifecycle_transition",
            "source_gap",
            "queue_overflow",
            "unknown_source",
            "unsupported_financial",
            "capture_incomplete",
            "callback_handler_error",
            "append_failure",
            "append_commit_unknown",
            "native_call_ambiguous",
            "native_call_receipt_mismatch",
            "native_call_lease_failure",
            "source_identity_mismatch",
        }
        if reason_code not in allowed_reasons:
            reason_code = "source_gap"
        state.poisoned = True
        state.phase = "POISONED"
        state.poison_reason = reason_code
        state.active_session = None
        state.login_bind_pending = False
        managed_leases = getattr(self, "_managed_native_call_leases", {})
        for nonce, lease in tuple(managed_leases.items()):
            if state.command_lease is lease:
                managed_leases.pop(nonce, None)
                state.command_lease = None
                state.native_call_refs = max(0, state.native_call_refs - 1)
        if getattr(self, "_execution_gate_capability", None) is not None:
            self._revoke_execution_gate_locked(f"ctp_callback_ingress_{reason_code}")
        poison_sink = state.poison_sink
        if poison_sink is None:
            return
        source_tags = source_tags or state.current_source_tags
        try:
            receipt = poison_sink(
                state.owner_handle,
                reason_code,
                source_tags=source_tags,
                last_sequence=state.sequence,
            )
        except BaseException:
            # The durable owner intent is itself a permanent restart fence.
            # Keep this process poisoned when its additional poison write is
            # absent or ambiguous.
            return
        if not _is_callback_ingress_poison_receipt(receipt, state.owner_intent_id, state.sequence):
            state.poison_reason = "append_commit_unknown"

    def install_callback_ingress_sink(
        self,
        owner_handle: Any,
        append_sink: Any,
        session_binder: Callable[..., Any],
        command_binding_verifier: Callable[..., Any],
    ) -> None:
        """Install the fixed durable callback owner before any native start.

        The caller must first persist a one-shot Store owner intent. The SDK
        keeps the exact sink, binder, and verifier objects for this client;
        none can be replaced after installation.
        """

        owner_intent_id = getattr(owner_handle, "owner_intent_id", None)
        if (
            type(owner_intent_id) is not str
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", owner_intent_id, re.ASCII)
            is None
        ):
            raise CtpExecutionGateError("ctp_callback_ingress_owner_handle_invalid")
        if not callable(getattr(append_sink, "append", None)) or not callable(
            getattr(append_sink, "poison_ingress", None)
        ):
            raise CtpExecutionGateError("ctp_callback_ingress_sink_invalid")
        if not callable(session_binder) or not callable(command_binding_verifier):
            raise CtpExecutionGateError("ctp_callback_ingress_binding_invalid")

        with self._query_state_lock:
            if self._direct_login_capture_registration is not None:
                raise CtpExecutionGateError("ctp_callback_ingress_direct_login_capture_present")
            if self._callback_ingress is not None:
                raise CtpExecutionGateError("ctp_callback_ingress_already_installed")
            if (
                self._api is not None
                or self._starting_generation is not None
                or self._native_api_generation != 0
                or self._callback_source_sequence != 0
                or self._connected
                or self._login_identity_observation is not None
                or self._native_callback_consumer_lease is not None
                or self._native_callback_legacy_waiters != 0
                or not self._native_callback_events.empty()
                or not self._order_events.empty()
                or not self._trade_events.empty()
                or not self._error_events.empty()
                or self._pending_native_join_api_ids
                or self._query_history
            ):
                raise CtpExecutionGateError("ctp_callback_ingress_cutover_not_clean")

            state = _TraderCallbackIngressState(
                owner_handle=owner_handle,
                owner_intent_id=owner_intent_id,
                append_sink=append_sink,
                session_binder=session_binder,
                command_binding_verifier=command_binding_verifier,
                poison_sink=append_sink.poison_ingress,
            )
            # Install the same code-owned dispatcher on every generated SPI
            # method. The helper checks exact inventory equality and is
            # idempotent only for this dispatcher.
            from .callback_ingress import install_trader_spi_callback_dispatch

            install_trader_spi_callback_dispatch(
                _client_attr("_TraderSpi", _TraderSpi), _dispatch_trader_spi_callback
            )
            self._callback_ingress = state

    def bind_active_callback_session(self, owner_handle: Any) -> Any:
        """Bind the installed owner after this SDK accepts terminal login."""

        with self._query_state_lock:
            state = self._callback_ingress
            observation = self._login_identity_observation
            spi = self._spi
            api = self._api
            if (
                state is None
                or owner_handle is not state.owner_handle
                or state.owner_intent_id != getattr(owner_handle, "owner_intent_id", None)
                or state.poisoned
                or state.active_session is not None
                or state.phase != "LOGIN_BIND_PENDING"
                or not state.login_bind_pending
                or observation is None
                or observation._seal is not _TRADER_LOGIN_IDENTITY_SEAL
                or self._current_login_identity_locked() is not observation
                or spi is None
                or api is None
                or spi._native_api is not api
                or spi._native_api_source_id != self._native_api_source_id
                or spi._native_api_generation != self._native_api_generation
                or spi._native_client_epoch != self._native_client_epoch
                or self._session_native_api is not api
            ):
                self._poison_callback_ingress_locked("lifecycle_transition")
                raise CtpExecutionGateError("ctp_callback_ingress_login_binding_invalid")

            tags = spi._callback_source_tags
            tag_values = (
                getattr(tags, "source_instance_id", None),
                getattr(tags, "native_client_epoch", None),
                getattr(tags, "native_api_source_id", None),
                getattr(tags, "native_spi_source_id", None),
                getattr(tags, "native_api_generation", None),
                getattr(tags, "connection_generation", None),
            )
            if (
                tags is not state.current_source_tags_object
                or tag_values != state.current_source_tags
            ):
                self._poison_callback_ingress_locked("source_identity_mismatch")
                raise CtpExecutionGateError("ctp_callback_ingress_source_identity_mismatch")
            try:
                session = state.session_binder(
                    owner_handle,
                    observation=observation,
                    source_tags=tags,
                    high_watermark=state.sequence,
                )
            except BaseException as exc:
                self._poison_callback_ingress_locked("lifecycle_transition")
                raise CtpExecutionGateError("ctp_callback_ingress_session_bind_failed") from exc
            expected_tags = (
                tags.source_instance_id,
                tags.native_client_epoch,
                tags.native_api_source_id,
                tags.native_spi_source_id,
                tags.native_api_generation,
                tags.connection_generation,
            )
            session_identity_matches = (
                type(session).__name__ == "CtpCallbackSessionBindingV1"
                and type(getattr(session, "source_high_watermark", None)) is int
                and type(getattr(session, "source_connection_generation", None)) is int
                and type(getattr(session, "connection_generation", None)) is int
                and type(getattr(session, "native_api_generation", None)) is int
                and type(getattr(session, "dispatch_front_id", None)) is int
                and type(getattr(session, "dispatch_session_id", None)) is int
                and all(
                    type(getattr(session, name, None)) is str and bool(getattr(session, name, None))
                    for name in (
                        "owner_intent_id",
                        "account_key",
                        "scope_key",
                        "trading_day",
                        "session_generation_id",
                        "source_instance_id",
                        "native_client_epoch",
                        "native_api_source_id",
                        "native_spi_source_id",
                        "session_binding_sha256",
                    )
                )
                and getattr(session, "owner_intent_id", None) == state.owner_intent_id
                and getattr(session, "source_instance_id", None) == tags.source_instance_id
                and getattr(session, "native_client_epoch", None) == tags.native_client_epoch
                and getattr(session, "native_api_source_id", None) == tags.native_api_source_id
                and getattr(session, "native_spi_source_id", None) == tags.native_spi_source_id
                and getattr(session, "native_api_generation", None) == tags.native_api_generation
                and getattr(session, "connection_generation", None)
                == observation.connection_generation
                and getattr(session, "source_high_watermark", None) == state.sequence
                and getattr(session, "trading_day", None) == observation.trading_day
                and getattr(session, "dispatch_front_id", None) == self._front_id
                and getattr(session, "dispatch_session_id", None) == self._session_id
                and type(getattr(session, "session_binding_sha256", None)) is str
                and re.fullmatch(
                    r"[0-9a-f]{64}",
                    getattr(session, "session_binding_sha256", ""),
                    re.ASCII,
                )
                is not None
            )
            if not session_identity_matches:
                self._poison_callback_ingress_locked("lifecycle_transition")
                raise CtpExecutionGateError("ctp_callback_ingress_session_bind_unconfirmed")
            source_tags_tuple = expected_tags
            if (
                tuple(
                    getattr(session, name, None)
                    for name in (
                        "source_instance_id",
                        "native_client_epoch",
                        "native_api_source_id",
                        "native_spi_source_id",
                        "native_api_generation",
                        "source_connection_generation",
                    )
                )
                != source_tags_tuple
            ):
                self._poison_callback_ingress_locked("source_identity_mismatch")
                raise CtpExecutionGateError("ctp_callback_ingress_session_source_mismatch")
            state.active_session = session
            state.phase = "ACTIVE"
            state.login_bind_pending = False
            return session

    def _invoke_session_native_request(
        self,
        api: Any,
        method_name: str,
        *args: Any,
        request_submitter: Callable[[Any, tuple[Any, ...]], Any] | None = None,
        settlement_authorization: Any = None,
        simnow_write_authorization: _CtpRuntimeSimNowWriteAuthorization | None = None,
        direct_write_authorization: _CtpDirectNativeWriteAuthorization | None = None,
        deadline_monotonic: float | None = None,
        dispatch_outcome: _CtpNativeRequestDispatchOutcome | None = None,
        pre_dispatch: Callable[[], None] | None = None,
        query_session_binding: _AsyncInstrumentQuery | None = None,
    ) -> Any:
        """Invoke a pinned session Req with every SDK lock released.

        This internal lease is limited to authentication, login, and read-only
        queries. Managed order/action sends use their Store-issued one-shot
        `CtpManagedNativeCallLeaseV2` instead. Direct ReqOrderInsert/Action
        calls revalidate their typed session authorization under the final
        state-lock gate. A direct ReqOrderAction may also carry an absolute
        monotonic deadline; after SDK state-lock validation, it is checked
        immediately before entering the native method. The SDK lock is not
        held across native code. OS scheduling can still pause the thread
        between the final checks and method entry, and an entered native call
        cannot be interrupted.
        """

        if not method_name.startswith("Req"):
            raise CtpExecutionGateError("ctp_managed_native_request_kind_blocked")
        if deadline_monotonic is not None:
            if (
                method_name != "ReqOrderAction"
                or request_submitter is not None
                or pre_dispatch is not None
            ):
                raise CtpExecutionGateError("ctp_execution_gate_cancel_deadline_scope_mismatch")
            if (
                type(deadline_monotonic) is not float
                or not math.isfinite(deadline_monotonic)
                or deadline_monotonic < 0.0
            ):
                raise CtpExecutionGateError("ctp_execution_gate_cancel_deadline_invalid")
        if dispatch_outcome is not None and (
            type(dispatch_outcome) is not _CtpNativeRequestDispatchOutcome
            or method_name not in {"ReqOrderInsert", "ReqOrderAction"}
            or dispatch_outcome.native_call_started is not False
        ):
            raise CtpExecutionGateError("ctp_native_request_dispatch_outcome_scope_mismatch")
        with self._query_state_lock:
            state = self._callback_ingress
            if query_session_binding is not None and (
                method_name != "ReqQryInstrument"
                or type(query_session_binding) is not _AsyncInstrumentQuery
                or not self._async_instrument_session_current_locked(query_session_binding)
            ):
                raise CtpExecutionGateError("ctp_async_query_session_changed")
            if (
                query_session_binding is not None
                and _client_attr("time", time).monotonic() >= query_session_binding.deadline
            ):
                raise CtpExecutionGateError("ctp_async_query_deadline_expired")
            if api is None or self._api is not api or (state is not None and self._spi is None):
                if state is not None:
                    self._poison_callback_ingress_locked("source_identity_mismatch")
                raise CtpExecutionGateError("ctp_managed_native_request_source_mismatch")
            if method_name in {"ReqOrderInsert", "ReqOrderAction"}:
                if state is not None:
                    if (
                        simnow_write_authorization is not None
                        or direct_write_authorization is not None
                    ):
                        raise CtpExecutionGateError("ctp_simnow_write_authorization_scope_mismatch")
                elif (
                    self._is_simnow_write_restricted_locked()
                    and not self._direct_sim_admission_is_current_locked()
                ):
                    authorization = simnow_write_authorization
                    if (
                        type(authorization) is not _CtpRuntimeSimNowWriteAuthorization
                        or direct_write_authorization is not None
                    ):
                        raise CtpExecutionGateError("ctp_simnow_write_authorization_required")
                    if len(args) != 2:
                        raise CtpExecutionGateError("ctp_simnow_write_authorization_scope_mismatch")
                    self._consume_runtime_simnow_write_authorization_locked(
                        authorization,
                        capability=authorization._capability,
                        operation=("insert" if method_name == "ReqOrderInsert" else "cancel"),
                        native_field=args[0],
                        request_id=args[1],
                        instrument_id=authorization._instrument_id,
                        exchange_id=authorization._exchange_id,
                        runtime_order_id=authorization._runtime_order_id,
                        managed_intent_id=authorization._managed_intent_id,
                        runtime_action_id=authorization._runtime_action_id,
                        managed_cancel_intent_id=authorization._managed_cancel_intent_id,
                    )
                else:
                    if simnow_write_authorization is not None:
                        raise CtpExecutionGateError("ctp_simnow_write_authorization_scope_mismatch")
                    if len(args) != 2:
                        raise CtpExecutionGateError(
                            "ctp_execution_gate_direct_write_authorization_scope_mismatch"
                        )
                    self._consume_direct_native_write_authorization_locked(
                        direct_write_authorization,
                        api=api,
                        method_name=method_name,
                        native_field=args[0],
                        request_id=args[1],
                    )
            elif simnow_write_authorization is not None or direct_write_authorization is not None:
                if simnow_write_authorization is not None:
                    raise CtpExecutionGateError("ctp_simnow_write_authorization_scope_mismatch")
                raise CtpExecutionGateError(
                    "ctp_execution_gate_direct_write_authorization_scope_mismatch"
                )
            if method_name == "ReqSettlementInfoConfirm":
                authorization = settlement_authorization
                if (
                    type(authorization) is not _CtpSettlementAuthorization
                    or authorization._seal is not _CTP_EXECUTION_AUTHORIZATION_SEAL
                    or authorization._client_ref() is not self
                    or authorization._used is not True
                    or authorization._native_entered is not False
                    or authorization._native_api is not api
                    or authorization._native_spi is not self._spi
                    or self._session_native_api is not api
                    or authorization._account_fingerprint != f"acct_{self._account_fingerprint}"
                    or authorization._trading_day != self._trading_day
                    or authorization._connection_generation != self._connection_generation
                    or self._settlement_state != "confirming"
                    or len(args) != 2
                    or type(args[1]) is not int
                    or args[1] != self._settlement_request_id
                    or getattr(args[0], "BrokerID", None) != self._bound_broker_id
                    or getattr(args[0], "InvestorID", None) != self._bound_user_id
                ):
                    raise CtpExecutionGateError("ctp_settlement_authorization_required")
                if authorization._observation_consume is not None:
                    authorization._observation_consume()
                authorization._native_entered = True
                self._settlement_observation_epoch += 1
            elif settlement_authorization is not None:
                raise CtpExecutionGateError("ctp_settlement_authorization_required")
            if state is not None:
                if state.poisoned or state.phase not in {"PRE_LOGIN", "ACTIVE"}:
                    raise CtpExecutionGateError("ctp_callback_ingress_owner_poisoned")
                if method_name not in _CTP_INGRESS_SAFE_REQUEST_METHODS:
                    self._poison_callback_ingress_locked("unsupported_financial")
                    raise CtpExecutionGateError("ctp_callback_ingress_native_request_unsupported")
                if method_name in {"ReqAuthenticate", "ReqUserLogin"}:
                    if state.phase != "PRE_LOGIN" or state.active_session is not None:
                        self._poison_callback_ingress_locked("lifecycle_transition")
                        raise CtpExecutionGateError(
                            "ctp_callback_ingress_lifecycle_request_invalid"
                        )
                elif state.phase != "ACTIVE" or state.active_session is None:
                    self._poison_callback_ingress_locked("lifecycle_transition")
                    raise CtpExecutionGateError("ctp_callback_ingress_query_before_active")
                if method_name.startswith("ReqQry") and (
                    state.command_lease is not None or state.native_call_refs > 0
                ):
                    raise CtpExecutionGateError("ctp_native_request_inflight")
                if method_name == "ReqSettlementInfoConfirm":
                    if state.command_lease is not None:
                        raise CtpExecutionGateError("ctp_native_request_inflight")
                    state.command_lease = settlement_authorization
                spi = self._spi
                if (
                    spi._native_api is not api
                    or spi._callback_source_tags is None
                    or spi._callback_source_tags.native_api_generation
                    != self._native_api_generation
                    or spi._callback_source_tags.native_api_source_id != self._native_api_source_id
                ):
                    self._poison_callback_ingress_locked("source_identity_mismatch")
                    raise CtpExecutionGateError("ctp_callback_ingress_source_identity_mismatch")
            else:
                spi = self._spi
            method = None
            if request_submitter is None:
                try:
                    method = getattr(api, method_name, None)
                except BaseException:
                    if state is not None:
                        self._poison_callback_ingress_locked("native_call_lease_failure")
                    raise
                if not callable(method):
                    if state is not None:
                        self._poison_callback_ingress_locked("native_call_lease_failure")
                    raise CtpExecutionGateError("ctp_native_request_method_unavailable")
            elif not callable(request_submitter):
                if state is not None:
                    self._poison_callback_ingress_locked("native_call_lease_failure")
                raise CtpExecutionGateError("ctp_native_request_submitter_unavailable")
            if pre_dispatch is not None:
                if method_name not in {"ReqOrderInsert", "ReqOrderAction"} or not callable(
                    pre_dispatch
                ):
                    raise CtpExecutionGateError("ctp_native_request_dispatch_hook_invalid")
                pre_dispatch()
            if state is not None:
                state.native_call_refs += 1
            self._native_request_inflight_refs += 1

        call_failed = False
        invalid_return_type = False
        native_call_started = False
        result = None
        try:
            if request_submitter is None:
                if (
                    deadline_monotonic is not None
                    and _client_attr("time", time).monotonic() >= deadline_monotonic
                ):
                    raise _CtpNativeRequestDeadlineExpired(
                        "ctp_execution_gate_cancel_deadline_expired"
                    )
                if query_session_binding is not None:
                    if _client_attr("time", time).monotonic() >= query_session_binding.deadline:
                        raise CtpExecutionGateError("ctp_async_query_deadline_expired")
                    query_session_binding.native_may_have_entered = True
                native_call_started = True
                if dispatch_outcome is not None:
                    dispatch_outcome.native_call_started = True
                result = method(*args)
            else:
                native_call_started = True
                if dispatch_outcome is not None:
                    dispatch_outcome.native_call_started = True
                result = request_submitter(api, args)
        except BaseException:
            call_failed = native_call_started
            raise
        finally:
            with self._query_state_lock:
                self._native_request_inflight_refs = max(0, self._native_request_inflight_refs - 1)
                if state is not None:
                    state.native_call_refs -= 1
                    if state.command_lease is settlement_authorization:
                        state.command_lease = None
                    if call_failed:
                        self._poison_callback_ingress_locked("native_call_ambiguous")
                    elif native_call_started and type(result) is not int:
                        invalid_return_type = True
                        self._poison_callback_ingress_locked("native_call_ambiguous")
                    elif (
                        native_call_started
                        and result != 0
                        and method_name in {"ReqAuthenticate", "ReqUserLogin"}
                    ):
                        self._poison_callback_ingress_locked("lifecycle_transition")
                self._maybe_finish_deferred_native_release_locked()
        if invalid_return_type:
            raise CtpExecutionGateError("ctp_callback_ingress_native_request_result_invalid")
        return result

    def acquire_managed_native_call_lease(
        self,
        owner_handle: Any,
        binding: Any,
    ) -> CtpManagedNativeCallLeaseV2:
        """Pin the exact active API/SPI for one Store-claimed command call."""

        with self._query_state_lock:
            state = self._callback_ingress
            if (
                state is None
                or owner_handle is not state.owner_handle
                or state.poisoned
                or state.phase != "ACTIVE"
                or state.active_session is None
                or state.command_lease is not None
                or state.native_call_refs != 0
                or self._native_request_inflight_refs != 0
                or any(
                    not accumulator.sealed
                    and accumulator.connection_generation == self._connection_generation
                    for accumulator in self._query_history.values()
                )
            ):
                raise CtpExecutionGateError("ctp_managed_native_call_owner_unavailable")
            api = self._api
            spi = self._spi
            tags = getattr(spi, "_callback_source_tags", None) if spi is not None else None
            if (
                api is None
                or spi is None
                or spi._native_api is not api
                or tags is None
                or tags != state.current_source_tags_object
                or self._session_native_api is not api
            ):
                self._poison_callback_ingress_locked("source_identity_mismatch")
                raise CtpExecutionGateError("ctp_managed_native_call_source_mismatch")

            try:
                verified = state.command_binding_verifier(owner_handle, binding)
            except BaseException as exc:
                self._poison_callback_ingress_locked("native_call_lease_failure")
                raise CtpExecutionGateError("ctp_managed_native_call_binding_rejected") from exc
            if verified is not binding:
                self._poison_callback_ingress_locked("native_call_lease_failure")
                raise CtpExecutionGateError("ctp_managed_native_call_binding_rejected")
            source_sequence = state.sequence
            try:
                envelope, _payload, _native_payload = _managed_native_binding_payload(
                    binding,
                    state.owner_intent_id,
                )
            except Exception as exc:
                self._poison_callback_ingress_locked("native_call_lease_failure")
                if isinstance(exc, CtpExecutionGateError):
                    raise
                raise CtpExecutionGateError("ctp_managed_native_call_binding_invalid") from exc
            session = state.active_session
            session_values = {
                "account_key": getattr(session, "account_key", None),
                "scope_key": getattr(session, "scope_key", None),
                "trading_day": getattr(session, "trading_day", None),
                "session_binding_sha256": getattr(session, "session_binding_sha256", None),
                "session_generation_id": getattr(session, "session_generation_id", None),
                "dispatch_front_id": getattr(session, "dispatch_front_id", None),
                "dispatch_session_id": getattr(session, "dispatch_session_id", None),
            }
            if (
                any(envelope.get(name) != value for name, value in session_values.items())
                or envelope["expires_at_ns"] <= _client_attr("time", time).time_ns()
                or envelope["operation"] not in {"SUBMIT", "CANCEL"}
                or (envelope["operation"] == "SUBMIT" and envelope["native_action_ref"] is not None)
                or (
                    envelope["operation"] == "CANCEL"
                    and (
                        type(envelope["managed_action_id"]) is not str
                        or not envelope["managed_action_id"]
                    )
                )
            ):
                self._poison_callback_ingress_locked("native_call_lease_failure")
                raise CtpExecutionGateError("ctp_managed_native_call_binding_session_mismatch")

            source_tag_tuple = (
                tags.source_instance_id,
                tags.native_client_epoch,
                tags.native_api_source_id,
                tags.native_spi_source_id,
                tags.native_api_generation,
                tags.connection_generation,
            )
            if (
                getattr(session, "source_instance_id", None) != source_tag_tuple[0]
                or getattr(session, "native_client_epoch", None) != source_tag_tuple[1]
                or getattr(session, "native_api_source_id", None) != source_tag_tuple[2]
                or getattr(session, "native_spi_source_id", None) != source_tag_tuple[3]
                or getattr(session, "native_api_generation", None) != source_tag_tuple[4]
                or getattr(session, "source_connection_generation", None) != source_tag_tuple[5]
                or getattr(session, "connection_generation", None) != self._connection_generation
                or type(getattr(session, "source_high_watermark", None)) is not int
                or session.source_high_watermark > state.sequence
            ):
                self._poison_callback_ingress_locked("source_identity_mismatch")
                raise CtpExecutionGateError("ctp_managed_native_call_session_source_mismatch")

            used_commands = getattr(state, "used_command_ids", None)
            if used_commands is None:
                state.used_command_ids = set()
                used_commands = state.used_command_ids
            command_id = envelope["command_id"]
            if command_id in used_commands:
                self._poison_callback_ingress_locked("native_call_lease_failure")
                raise CtpExecutionGateError("ctp_managed_native_call_binding_reused")
            operation = envelope["operation"]
            method_name = "ReqOrderInsert" if operation == "SUBMIT" else "ReqOrderAction"
            lease = CtpManagedNativeCallLeaseV2(
                _seal=_CTP_MANAGED_NATIVE_CALL_LEASE_SEAL,
                _owner_handle=owner_handle,
                _binding=binding,
                _api=api,
                _spi=spi,
                _active_session=session,
                _source_tags=source_tag_tuple,
                _source_sequence=source_sequence,
                _method_name=method_name,
                _nonce=uuid.uuid4().hex,
                _binding_payload_json=json.dumps(
                    envelope,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                    allow_nan=False,
                ),
                _logical_request_payload_json=envelope["request_payload_json"],
                _native_request_payload_json=envelope["native_request_payload_json"],
            )
            used_commands.add(command_id)
            state.command_lease = lease
            state.native_call_refs += 1
            self._managed_native_call_leases[lease._nonce] = lease
            return lease

    def release_managed_native_call_lease(self, lease: CtpManagedNativeCallLeaseV2) -> None:
        """Poison and retire an acquired lease that was not sent."""

        with self._query_state_lock:
            state = self._callback_ingress
            current = self._managed_native_call_leases.get(getattr(lease, "_nonce", ""))
            if (
                state is None
                or current is not lease
                or lease._seal is not _CTP_MANAGED_NATIVE_CALL_LEASE_SEAL
            ):
                raise CtpExecutionGateError("ctp_managed_native_call_lease_invalid")
            self._managed_native_call_leases.pop(lease._nonce, None)
            state.command_lease = None
            state.native_call_refs = max(0, state.native_call_refs - 1)
            self._poison_callback_ingress_locked("native_call_lease_failure")
            self._maybe_finish_deferred_native_release_locked()

    def _submit_with_managed_native_call_lease(
        self,
        lease: CtpManagedNativeCallLeaseV2,
        field: Any,
        request_id: int,
        *,
        method_name: str,
        runtime_action_id: str | None = None,
        managed_cancel_intent_id: str | None = None,
    ) -> Any:
        managed_cancel_tuple_supplied = (
            runtime_action_id is not None or managed_cancel_intent_id is not None
        )
        with self._query_state_lock:
            state = self._callback_ingress
            current = self._managed_native_call_leases.get(getattr(lease, "_nonce", ""))
            if (
                state is None
                or current is not lease
                or state.command_lease is not lease
                or lease._seal is not _CTP_MANAGED_NATIVE_CALL_LEASE_SEAL
                or lease._owner_handle is not state.owner_handle
                or state.poisoned
                or state.phase != "ACTIVE"
                or state.active_session is not lease._active_session
                or self._api is not lease._api
                or self._spi is not lease._spi
                or getattr(lease._spi, "_callback_source_tags", None) is None
                or (
                    getattr(lease._spi, "_callback_source_tags", None)
                    != getattr(state, "current_source_tags_object", None)
                )
                or lease._source_tags
                != (
                    getattr(lease._spi._callback_source_tags, "source_instance_id", None),
                    getattr(lease._spi._callback_source_tags, "native_client_epoch", None),
                    getattr(lease._spi._callback_source_tags, "native_api_source_id", None),
                    getattr(lease._spi._callback_source_tags, "native_spi_source_id", None),
                    getattr(lease._spi._callback_source_tags, "native_api_generation", None),
                    getattr(lease._spi._callback_source_tags, "connection_generation", None),
                )
            ):
                if state is not None and current is lease:
                    self._managed_native_call_leases.pop(lease._nonce, None)
                    if state.command_lease is lease:
                        state.command_lease = None
                    state.native_call_refs = max(0, state.native_call_refs - 1)
                    self._poison_callback_ingress_locked("source_identity_mismatch")
                    self._maybe_finish_deferred_native_release_locked()
                raise CtpExecutionGateError("ctp_managed_native_call_lease_invalid")

            if state.sequence != lease._source_sequence:
                self._managed_native_call_leases.pop(lease._nonce, None)
                state.command_lease = None
                state.native_call_refs = max(0, state.native_call_refs - 1)
                self._maybe_finish_deferred_native_release_locked()
                raise CtpExecutionGateError("ctp_managed_native_call_source_sequence_changed")

            self._managed_native_call_leases.pop(lease._nonce, None)
            state.command_lease = None
            self._native_request_inflight_refs += 1
            try:
                binding = lease._binding
                envelope, payload, native_payload = _managed_native_binding_payload(
                    binding,
                    state.owner_intent_id,
                )
                if envelope["operation"] == "SUBMIT" and managed_cancel_tuple_supplied:
                    raise CtpExecutionGateError("ctp_managed_native_cancel_identity_on_submit")
                if (
                    envelope["operation"]
                    != ("SUBMIT" if method_name == "ReqOrderInsert" else "CANCEL")
                    or method_name != lease._method_name
                    or envelope["expires_at_ns"] <= _client_attr("time", time).time_ns()
                    or json.dumps(
                        envelope,
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=True,
                        allow_nan=False,
                    )
                    != lease._binding_payload_json
                    or envelope["request_payload_json"] != lease._logical_request_payload_json
                    or envelope["native_request_payload_json"] != lease._native_request_payload_json
                    or type(request_id) is not int
                    or request_id != envelope["native_request_id"]
                ):
                    raise CtpExecutionGateError("ctp_managed_native_call_binding_changed")
                sdk_admitted = self._direct_sim_admission_is_current_locked()
                if (
                    self._is_simnow_write_restricted_locked()
                    and self._runtime_simnow_credential_binding is None
                    # Iteration 62 (I62-10, D62-01/02): bt_api_py write admission
                    # replaces the SimNow credential binding; the armed native
                    # gate is still revalidated below on every write.
                    and not sdk_admitted
                ):
                    raise CtpExecutionGateError("ctp_simnow_execution_not_admitted")
                detached_extras: dict[str, Any] = {}
                if envelope["operation"] == "CANCEL" or self._is_simnow_write_restricted_locked():
                    detached_extras["RequestID"] = envelope["native_request_id"]
                for field_name, expected_identity in (
                    ("BrokerID", self._bound_broker_id),
                    ("InvestorID", self._bound_user_id),
                    ("UserID", self._bound_user_id),
                ):
                    if field_name in payload and payload[field_name] != expected_identity:
                        raise CtpExecutionGateError("ctp_managed_native_field_account_mismatch")
                detached = _copy_managed_native_field(
                    field,
                    native_payload,
                    extra_values=detached_extras,
                )
                if envelope["operation"] == "CANCEL":
                    if (
                        _managed_native_field_scalar("RequestID", detached.RequestID)
                        != envelope["native_request_id"]
                        or _managed_native_field_scalar("OrderActionRef", detached.OrderActionRef)
                        != envelope["native_action_ref"]
                        or payload.get("OrderRef") != envelope["cancel_target_order_ref"]
                        or payload.get("ExchangeID") != envelope["cancel_target_exchange_id"]
                        or payload.get("OrderSysID") != envelope["cancel_target_order_sys_id"]
                        or payload.get("FrontID") != envelope["cancel_target_front_id"]
                        or payload.get("SessionID") != envelope["cancel_target_session_id"]
                        or payload.get("ActionFlag") != "0"
                    ):
                        raise CtpExecutionGateError("ctp_managed_native_cancel_field_mismatch")
                    if managed_cancel_tuple_supplied:
                        _validate_managed_cancel_identity(
                            runtime_order_id=envelope["runtime_order_id"],
                            managed_intent_id=envelope["reservation_managed_intent_id"],
                            runtime_action_id=runtime_action_id,
                            managed_cancel_intent_id=managed_cancel_intent_id,
                        )
                        if managed_cancel_intent_id != envelope["managed_action_id"]:
                            raise CtpExecutionGateError(
                                "ctp_managed_native_cancel_identity_mismatch"
                            )
                if self._is_simnow_write_restricted_locked():
                    self._require_native_field_identity_locked(detached, require_user_id=True)
                    if envelope["operation"] == "SUBMIT":
                        insert_identity = _order_insert_identity(detached)
                        if (
                            insert_identity.order_ref != envelope["order_ref"]
                            or insert_identity.field_request_id != request_id
                        ):
                            raise CtpExecutionGateError("ctp_managed_native_insert_field_mismatch")
                        authorization = self._require_execution_write_locked(
                            self._execution_gate_capability,
                            insert_identity.instrument_id,
                            insert_identity.exchange_id,
                            operation="insert",
                            runtime_order_id=envelope["runtime_order_id"],
                            managed_intent_id=envelope["reservation_managed_intent_id"],
                        )
                        self._consume_runtime_simnow_write_authorization_locked(
                            authorization,
                            capability=self._execution_gate_capability,
                            operation="insert",
                            native_field=detached,
                            request_id=request_id,
                            instrument_id=insert_identity.instrument_id,
                            exchange_id=insert_identity.exchange_id,
                            runtime_order_id=envelope["runtime_order_id"],
                            managed_intent_id=envelope["reservation_managed_intent_id"],
                            runtime_action_id=None,
                            managed_cancel_intent_id=None,
                        )
                    else:
                        if not managed_cancel_tuple_supplied and not sdk_admitted:
                            # Never infer runtime cancellation authority from
                            # the managed intent or Store action identifier.
                            # (Under SDK admission no SimNow cancel grant is
                            # consumed; the armed gate is revalidated instead.)
                            raise CtpExecutionGateError("ctp_simnow_runtime_action_id_required")
                        cancel_identity = _order_action_identity(detached)
                        instrument_id = cancel_identity.instrument_id
                        exchange_id = cancel_identity.exchange_id
                        if not instrument_id or not exchange_id:
                            raise CtpExecutionGateError("ctp_managed_native_cancel_field_mismatch")
                        authorization = self._require_execution_write_locked(
                            self._execution_gate_capability,
                            instrument_id,
                            exchange_id,
                            operation="cancel",
                            runtime_order_id=envelope["runtime_order_id"],
                            managed_intent_id=envelope["reservation_managed_intent_id"],
                            runtime_action_id=runtime_action_id,
                            managed_cancel_intent_id=managed_cancel_intent_id,
                        )
                        self._consume_runtime_simnow_write_authorization_locked(
                            authorization,
                            capability=self._execution_gate_capability,
                            operation="cancel",
                            native_field=detached,
                            request_id=request_id,
                            instrument_id=instrument_id,
                            exchange_id=exchange_id,
                            runtime_order_id=envelope["runtime_order_id"],
                            managed_intent_id=envelope["reservation_managed_intent_id"],
                            runtime_action_id=runtime_action_id,
                            managed_cancel_intent_id=managed_cancel_intent_id,
                        )
                native_method = getattr(lease._api, method_name, None)
                if not callable(native_method):
                    raise CtpExecutionGateError("ctp_managed_native_call_method_unavailable")
            except BaseException:
                state.native_call_refs = max(0, state.native_call_refs - 1)
                self._native_request_inflight_refs = max(0, self._native_request_inflight_refs - 1)
                self._poison_callback_ingress_locked("native_call_lease_failure")
                self._maybe_finish_deferred_native_release_locked()
                raise

        call_failed = False
        invalid_result = False
        lifecycle_invalid = False
        try:
            result = native_method(detached, request_id)
        except BaseException:
            call_failed = True
            raise
        finally:
            with self._query_state_lock:
                state.native_call_refs = max(0, state.native_call_refs - 1)
                self._native_request_inflight_refs = max(0, self._native_request_inflight_refs - 1)
                invalid_result = not call_failed and (type(result) is not int or result != 0)
                lifecycle_invalid = (
                    self._callback_ingress is not state
                    or state.poisoned
                    or state.phase != "ACTIVE"
                    or state.owner_handle is not lease._owner_handle
                    or state.active_session is not lease._active_session
                    or self._api is not lease._api
                    or self._spi is not lease._spi
                    or getattr(lease._spi, "_callback_source_tags", None)
                    != getattr(state, "current_source_tags_object", None)
                )
                if call_failed or invalid_result or lifecycle_invalid:
                    self._poison_callback_ingress_locked("native_call_ambiguous")
                self._maybe_finish_deferred_native_release_locked()
        if invalid_result or lifecycle_invalid:
            raise CtpExecutionGateError("ctp_managed_native_call_result_ambiguous")
        return result

    def submit_order_insert_with_lease(
        self,
        lease: CtpManagedNativeCallLeaseV2,
        field: Any,
        request_id: int,
    ) -> Any:
        """Invoke exactly one pinned ReqOrderInsert without holding SDK locks."""

        return self._submit_with_managed_native_call_lease(
            lease,
            field,
            request_id,
            method_name="ReqOrderInsert",
        )

    def submit_order_action_with_lease(
        self,
        lease: CtpManagedNativeCallLeaseV2,
        field: Any,
        request_id: int,
        *,
        runtime_action_id: str | None = None,
        managed_cancel_intent_id: str | None = None,
    ) -> Any:
        """Invoke one pinned ReqOrderAction with an explicit cancel identity tuple.

        The tuple is optional for backward-compatible non-SimNow V2 calls.
        Restricted SimNow writes require it and never infer it from the Store
        managed action identifier.
        """

        return self._submit_with_managed_native_call_lease(
            lease,
            field,
            request_id,
            method_name="ReqOrderAction",
            runtime_action_id=runtime_action_id,
            managed_cancel_intent_id=managed_cancel_intent_id,
        )
