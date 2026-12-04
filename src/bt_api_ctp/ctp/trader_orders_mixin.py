"""Order insert/action submission, evidence recording, and execution/status listeners.

Split from ``ctp/client.py``.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from bt_api_ctp.order_action import CtpOrderActionEvidence

from ._client_compat import client_attr as _client_attr
from .client_auth_models import (
    CtpExecutionGateError,
    _copy_managed_order_action_field,
    _CtpNativeRequestDispatchOutcome,
    _validate_managed_cancel_identity,
    _validate_managed_cancel_native_fields,
)
from .client_native_lifecycle import (
    _TRADER_ORDER_ACTION_CALLBACK_FIELDS,
    _TRADER_ORDER_CALLBACK_FIELDS,
)
from .client_runtime_query_models import (
    CtpOrderInsertEvidence,
    _managed_order_action_field_snapshot,
    _native_int_field,
    _order_action_identity,
    _order_insert_identity,
    _rsp_error,
    _snapshot_ctp_field,
)
from .client_trader_spi import (
    _error_capture_scoped,
    _TraderSpi,
)

_logger = logging.getLogger("bt_api_ctp.ctp.client")


class _TraderOrdersMixin:
    """Order insert/action submission, evidence recording, and execution/status listeners."""

    def submit_order_insert(
        self,
        field: Any,
        request_id: int,
        *,
        execution_capability: object | None = None,
        runtime_order_id: str | None = None,
        managed_intent_id: str | None = None,
        _prepared_place_pre_dispatch: Callable[[], None] | None = None,
        _prepared_place_dispatch_outcome: _CtpNativeRequestDispatchOutcome | None = None,
    ) -> Any:
        """Submit one order and retain its exact native callback evidence."""

        if (_prepared_place_pre_dispatch is None) != (_prepared_place_dispatch_outcome is None):
            raise CtpExecutionGateError("ctp_prepared_place_hook_invalid")
        if _prepared_place_pre_dispatch is not None and (
            not callable(_prepared_place_pre_dispatch)
            or type(_prepared_place_dispatch_outcome) is not _CtpNativeRequestDispatchOutcome
            or _prepared_place_dispatch_outcome.native_call_started is not False
        ):
            raise CtpExecutionGateError("ctp_prepared_place_hook_invalid")

        with self._query_state_lock:
            if self._callback_ingress is not None:
                raise CtpExecutionGateError("ctp_managed_native_call_lease_required")
            authorization = self._require_execution_write_locked(
                execution_capability,
                getattr(field, "InstrumentID", ""),
                getattr(field, "ExchangeID", ""),
                operation="insert",
                runtime_order_id=runtime_order_id,
                managed_intent_id=managed_intent_id,
            )
            native_field_user_id = self._require_native_field_identity_locked(
                field, require_user_id=True
            )
            api = self._api
            if api is None:
                raise CtpExecutionGateError("ctp_execution_gate_native_api_unavailable")
            if type(request_id) is not int or request_id <= 0:
                raise CtpExecutionGateError("ctp_execution_gate_order_insert_request_id_invalid")
            if type(getattr(field, "RequestID", None)) is not int:
                raise CtpExecutionGateError(
                    "ctp_execution_gate_order_insert_field_request_id_invalid"
                )
            identity = _order_insert_identity(field)
            if identity.field_request_id != request_id:
                raise CtpExecutionGateError(
                    "ctp_execution_gate_order_insert_field_request_id_mismatch"
                )
            if not identity.order_ref:
                raise CtpExecutionGateError("ctp_execution_gate_order_insert_order_ref_missing")
            if not all(
                (
                    identity.broker_id,
                    identity.investor_id,
                    identity.user_id,
                    identity.instrument_id,
                    identity.exchange_id,
                )
            ):
                raise CtpExecutionGateError(
                    "ctp_execution_gate_order_insert_native_identity_incomplete"
                )
            if (
                type(self._connection_generation) is not int
                or self._connection_generation <= 0
                or type(self._trading_day) is not str
                or len(self._trading_day) != 8
                or not self._trading_day.isascii()
                or not self._trading_day.isdigit()
            ):
                raise CtpExecutionGateError(
                    "ctp_execution_gate_order_insert_session_identity_incomplete"
                )
            key = (request_id, identity.order_ref)
            if key in self._order_insert_history:
                raise CtpExecutionGateError(
                    "ctp_execution_gate_order_insert_request_identity_reused"
                )
            if any(
                known_request_id == request_id for known_request_id, _ in self._order_insert_history
            ):
                raise CtpExecutionGateError("ctp_execution_gate_order_insert_request_id_reused")
            direct_authorization = (
                None
                if authorization is not None
                else self._mint_direct_native_write_authorization_locked(
                    capability=execution_capability,
                    api=api,
                    operation="insert",
                    instrument_id=identity.instrument_id,
                    exchange_id=identity.exchange_id,
                    request_id=request_id,
                    native_field=field,
                    field_identity=identity,
                    user_id=native_field_user_id,
                )
            )
        dispatch_outcome = (
            _CtpNativeRequestDispatchOutcome()
            if _prepared_place_dispatch_outcome is None
            else _prepared_place_dispatch_outcome
        )
        attempt_evidence: CtpOrderInsertEvidence | None = None
        attempt_count_recorded = False

        def record_dispatch() -> None:
            nonlocal attempt_evidence, attempt_count_recorded
            # Called under the final native-request lock only after the
            # SimNow verifier has accepted the exact outgoing field.
            if key in self._order_insert_history or any(
                known_request_id == request_id for known_request_id, _ in self._order_insert_history
            ):
                raise CtpExecutionGateError("ctp_execution_gate_order_insert_request_id_reused")
            if _prepared_place_pre_dispatch is not None:
                _prepared_place_pre_dispatch()
            evidence = CtpOrderInsertEvidence(
                request_id=request_id,
                order_ref=identity.order_ref,
                status="unknown",
                account_fingerprint=f"acct_{self._account_fingerprint}",
                trading_day=self._trading_day,
                connection_generation=self._connection_generation,
                instrument_id=identity.instrument_id,
                exchange_id=identity.exchange_id,
                evidence_source="",
                callback_received=False,
                evidence_received=False,
                error_code=None,
                error_message="",
                reason="awaiting_native_callback",
                submitted_at_utc=_client_attr("datetime", datetime).now(UTC),
                observed_at_utc=None,
                submit_code=None,
            )
            self._order_insert_history[key] = evidence
            attempt_evidence = evidence
            self._order_insert_identities[key] = identity
            self._record_request("order_insert")
            attempt_count_recorded = True

        try:
            result = self._invoke_session_native_request(
                api,
                "ReqOrderInsert",
                field,
                request_id,
                simnow_write_authorization=authorization,
                direct_write_authorization=direct_authorization,
                dispatch_outcome=dispatch_outcome,
                pre_dispatch=record_dispatch,
            )
        except BaseException:
            with self._query_state_lock:
                if (
                    not dispatch_outcome.native_call_started
                    and attempt_evidence is not None
                    and self._order_insert_history.get(key) is attempt_evidence
                ):
                    self._order_insert_history.pop(key, None)
                    self._order_insert_identities.pop(key, None)
                    if attempt_count_recorded:
                        self._request_counts["order_insert"] = max(
                            0, self._request_counts.get("order_insert", 0) - 1
                        )
                elif dispatch_outcome.native_call_started and attempt_evidence is not None:
                    if self._order_insert_history.get(key) is attempt_evidence:
                        self._order_insert_history[key] = replace(
                            attempt_evidence, reason="native_submit_exception"
                        )
            raise
        with self._query_state_lock:
            if key in self._order_insert_history:
                self._order_insert_history[key] = replace(
                    self._order_insert_history[key],
                    submit_code=result if type(result) is int else None,
                )
        return result

    def get_order_insert_evidence(
        self,
        request_id: int,
        *,
        order_ref: str | int | None = None,
    ) -> CtpOrderInsertEvidence | None:
        """Return the immutable evidence snapshot for one insert request.

        ``None`` means this client has no matching recorded request. A
        recorded request without a matched native callback returns an explicit
        ``unknown`` snapshot.
        """

        try:
            normalized_request_id = int(request_id)
        except (TypeError, ValueError, OverflowError):
            return None
        with self._query_state_lock:
            if order_ref is None:
                matches = [
                    evidence
                    for (known_request_id, _), evidence in self._order_insert_history.items()
                    if known_request_id == normalized_request_id
                ]
                return matches[0] if len(matches) == 1 else None
            key = (normalized_request_id, str(order_ref))
            return self._order_insert_history.get(key)

    def _record_order_insert_callback(
        self,
        *,
        source: str,
        field: Any,
        rsp_info: Any,
        request_id: int | None,
        is_last: bool | None,
        origin_api: Any = None,
        origin_spi: _TraderSpi | None = None,
    ) -> None:
        identity = _order_insert_identity(field)
        error_code, error_message = _rsp_error(rsp_info)
        with self._query_state_lock:
            # The SPI decorator fences callback entry, but API replacement can
            # happen after that check and before this recorder acquires the
            # lock. Revalidate the originating SPI/API atomically with the
            # evidence mutation so a stale callback cannot resolve a request.
            if (
                origin_spi is None
                or origin_spi._native_api is not origin_api
                or not origin_spi._is_current_locked()
            ):
                return
            if error_code not in (None, 0) and self._execution_listeners:
                insert_listeners = list(self._execution_listeners)
                insert_payload = self._execution_listener_payload_locked(
                    _client_attr("_snapshot_ctp_field", _snapshot_ctp_field)(field),
                    _error_code=error_code,
                    _error_message=error_message,
                    _source=source,
                )
            else:
                insert_listeners = []
                insert_payload = {}
        if insert_listeners:
            self._emit_execution_listeners(insert_listeners, "order_insert_error", insert_payload)
        with self._query_state_lock:
            if (
                origin_spi is None
                or origin_spi._native_api is not origin_api
                or not origin_spi._is_current_locked()
            ):
                return

            if source == "OnRspOrderInsert":
                candidates = [
                    key
                    for key in self._order_insert_history
                    if request_id is not None and key[0] == request_id
                ]
                if len(candidates) != 1:
                    candidates = [key for key in candidates if key[1] == identity.order_ref]
            else:
                candidates = [
                    key for key in self._order_insert_history if key[1] == identity.order_ref
                ]
                if identity.field_request_id not in (None, 0):
                    candidates = [key for key in candidates if key[0] == identity.field_request_id]
                exact_candidates = [
                    key for key in candidates if self._order_insert_identities[key] == identity
                ]
                if exact_candidates:
                    candidates = exact_candidates

            if len(candidates) != 1:
                self._order_insert_late_callback_count += 1
                return

            key = candidates[0]
            evidence = self._order_insert_history[key]
            expected_identity = self._order_insert_identities[key]
            observed_at = _client_attr("datetime", datetime).now(UTC)
            identity_matches = expected_identity == identity
            scope_matches = (
                evidence.account_fingerprint == f"acct_{self._account_fingerprint}"
                and evidence.connection_generation == self._connection_generation
                and evidence.trading_day == self._trading_day
            )
            identity_present = bool(
                identity.order_ref
                and identity.broker_id
                and identity.investor_id
                and identity.user_id
                and identity.instrument_id
                and identity.exchange_id
            )
            if evidence.status != "unknown" and (not identity_matches or not scope_matches):
                self._order_insert_late_callback_count += 1
                return
            callback_evidence = replace(
                evidence,
                evidence_source=source,
                callback_received=True,
                evidence_received=identity_matches and scope_matches,
                error_code=error_code,
                error_message=error_message,
                observed_at_utc=observed_at,
            )
            if not identity_matches:
                reason = "callback_identity_mismatch"
                status = "unknown"
            elif identity.field_request_id != evidence.request_id:
                reason = "native_request_id_mismatch"
                status = "unknown"
                callback_evidence = replace(callback_evidence, evidence_received=False)
            elif not scope_matches:
                reason = "callback_session_scope_mismatch"
                status = "unknown"
                callback_evidence = replace(callback_evidence, evidence_received=False)
            elif not identity_present:
                reason = "native_order_identity_incomplete"
                status = "unknown"
                callback_evidence = replace(callback_evidence, evidence_received=False)
            elif error_code is None:
                reason = "native_response_info_missing"
                status = "unknown"
            elif source == "OnRspOrderInsert" and is_last is not True:
                reason = "native_response_not_terminal"
                status = "unknown"
            elif error_code != 0:
                reason = "native_order_insert_rejected"
                status = "rejected"
            elif source == "OnErrRtnOrderInsert":
                reason = "native_error_return_without_error_code"
                status = "unknown"
            else:
                reason = "order_insert_request_accepted"
                status = "accepted"

            # A later matching error return may downgrade request acceptance
            # to rejection. Unmatched callbacks cannot replace known evidence.
            if evidence.status == "rejected" and status == "accepted":
                status = "rejected"
                reason = evidence.reason
            elif evidence.status == "accepted" and status == "unknown":
                status = evidence.status
                reason = evidence.reason
            self._order_insert_history[key] = replace(
                callback_evidence,
                status=status,
                reason=reason,
            )

    def _handle_order_insert_response(
        self,
        field: Any,
        rsp_info: Any,
        request_id: Any,
        is_last: Any,
        *,
        origin_api: Any = None,
        origin_spi: _TraderSpi | None = None,
    ) -> None:
        try:
            normalized_request_id = int(request_id)
        except (TypeError, ValueError, OverflowError):
            normalized_request_id = None
        self._record_order_insert_callback(
            source="OnRspOrderInsert",
            field=field,
            rsp_info=rsp_info,
            request_id=normalized_request_id,
            is_last=is_last if type(is_last) is bool else None,
            origin_api=origin_api,
            origin_spi=origin_spi,
        )

    def _handle_order_insert_error(
        self,
        field: Any,
        rsp_info: Any,
        *,
        origin_api: Any = None,
        origin_spi: _TraderSpi | None = None,
    ) -> None:
        self._record_order_insert_callback(
            source="OnErrRtnOrderInsert",
            field=field,
            rsp_info=rsp_info,
            request_id=_native_int_field(field, "RequestID"),
            is_last=None,
            origin_api=origin_api,
            origin_spi=origin_spi,
        )

    def submit_order_action(
        self,
        field: Any,
        request_id: int,
        *,
        execution_capability: object | None = None,
        deadline_monotonic: float | None = None,
        runtime_order_id: str | None = None,
        managed_intent_id: str | None = None,
        runtime_action_id: str | None = None,
        managed_cancel_intent_id: str | None = None,
        _prepared_cancel_pre_dispatch: Callable[[], None] | None = None,
        _prepared_cancel_dispatch_outcome: _CtpNativeRequestDispatchOutcome | None = None,
    ) -> Any:
        """Submit one gated cancellation and retain its exact callback target.

        Supplying the managed identity tuple opts into the strict I9 target
        contract. Calls that omit it preserve the legacy OrderRef/OrderSysID
        target alternatives for existing public callers. ``deadline_monotonic``
        is an optional absolute ``time.monotonic()`` deadline. It is checked
        before admission work and again immediately before native
        ``ReqOrderAction`` after SDK state-lock waits.
        """

        if deadline_monotonic is not None:
            if (
                type(deadline_monotonic) is not float
                or not math.isfinite(deadline_monotonic)
                or deadline_monotonic < 0.0
            ):
                raise CtpExecutionGateError("ctp_execution_gate_cancel_deadline_invalid")
            if _client_attr("time", time).monotonic() >= deadline_monotonic:
                raise CtpExecutionGateError("ctp_execution_gate_cancel_deadline_expired")
        if (_prepared_cancel_pre_dispatch is None) != (_prepared_cancel_dispatch_outcome is None):
            raise CtpExecutionGateError("ctp_prepared_cancel_hook_invalid")
        if _prepared_cancel_pre_dispatch is not None and (
            not callable(_prepared_cancel_pre_dispatch)
            or type(_prepared_cancel_dispatch_outcome) is not _CtpNativeRequestDispatchOutcome
            or _prepared_cancel_dispatch_outcome.native_call_started is not False
        ):
            raise CtpExecutionGateError("ctp_prepared_cancel_hook_invalid")
        dispatch_outcome = (
            _CtpNativeRequestDispatchOutcome()
            if _prepared_cancel_dispatch_outcome is None
            else _prepared_cancel_dispatch_outcome
        )
        request_count_recorded = False

        managed_cancel = _validate_managed_cancel_identity(
            runtime_order_id=runtime_order_id,
            managed_intent_id=managed_intent_id,
            runtime_action_id=runtime_action_id,
            managed_cancel_intent_id=managed_cancel_intent_id,
        )

        with self._query_state_lock:
            if self._callback_ingress is not None:
                raise CtpExecutionGateError("ctp_managed_native_call_lease_required")
            if type(request_id) is not int or request_id <= 0:
                raise CtpExecutionGateError("ctp_execution_gate_cancel_request_id_invalid")
            if managed_cancel:
                snapshot = _managed_order_action_field_snapshot(field)
                identity = snapshot.identity
                authorization = self._require_execution_write_locked(
                    execution_capability,
                    identity.instrument_id,
                    identity.exchange_id,
                    operation="cancel",
                    runtime_order_id=runtime_order_id,
                    managed_intent_id=managed_intent_id,
                    runtime_action_id=runtime_action_id,
                    managed_cancel_intent_id=managed_cancel_intent_id,
                )
                self._require_native_field_identity_snapshot_locked(
                    snapshot,
                    require_user_id=False,
                )
                native_field_user_id = snapshot.user_id
                api = self._api
                if api is None:
                    raise CtpExecutionGateError("ctp_execution_gate_native_api_unavailable")
                _validate_managed_cancel_native_fields(snapshot, request_id)
                request_field = _copy_managed_order_action_field(field, snapshot)
            else:
                authorization = self._require_execution_write_locked(
                    execution_capability,
                    getattr(field, "InstrumentID", ""),
                    getattr(field, "ExchangeID", ""),
                    operation="cancel",
                    runtime_order_id=runtime_order_id,
                    managed_intent_id=managed_intent_id,
                    runtime_action_id=runtime_action_id,
                    managed_cancel_intent_id=managed_cancel_intent_id,
                )
                native_field_user_id = self._require_native_field_identity_locked(
                    field, require_user_id=False
                )
                api = self._api
                if api is None:
                    raise CtpExecutionGateError("ctp_execution_gate_native_api_unavailable")
                identity = _order_action_identity(field)
                request_field = field
            key = (request_id, identity.order_action_ref)
            order_identity_present = bool(
                (identity.order_ref and identity.front_id and identity.session_id)
                or (identity.order_sys_id and identity.exchange_id)
            )
            if (
                identity.field_request_id != request_id
                or not identity.order_action_ref
                or identity.action_flag != "0"
                or not order_identity_present
                or self._connection_generation <= 0
                or not self._trading_day
            ):
                raise CtpExecutionGateError("ctp_execution_gate_cancel_request_invalid")
            if key in self._order_action_history:
                raise CtpExecutionGateError("ctp_execution_gate_cancel_request_identity_reused")
            if any(
                known_request_id == request_id for known_request_id, _ in self._order_action_history
            ):
                raise CtpExecutionGateError("ctp_execution_gate_cancel_request_id_reused")
            if managed_cancel and managed_cancel_intent_id in self._managed_cancel_actions_seen:
                raise CtpExecutionGateError("ctp_execution_gate_managed_cancel_action_reused")
            direct_authorization = (
                None
                if authorization is not None
                else self._mint_direct_native_write_authorization_locked(
                    capability=execution_capability,
                    api=api,
                    operation="cancel",
                    instrument_id=identity.instrument_id,
                    exchange_id=identity.exchange_id,
                    request_id=request_id,
                    native_field=request_field,
                    field_identity=identity,
                    user_id=native_field_user_id,
                )
            )

            now = _client_attr("datetime", datetime).now(UTC)
            self._order_action_history[key] = CtpOrderActionEvidence(
                request_id=request_id,
                order_action_ref=identity.order_action_ref,
                status="unknown",
                account_fingerprint=f"acct_{self._account_fingerprint}",
                trading_day=self._trading_day,
                connection_generation=self._connection_generation,
                order_ref=identity.order_ref,
                order_sys_id=identity.order_sys_id,
                front_id=identity.front_id or 0,
                session_id=identity.session_id or 0,
                instrument_id=identity.instrument_id,
                exchange_id=identity.exchange_id,
                action_flag=identity.action_flag,
                evidence_source="",
                callback_received=False,
                evidence_received=False,
                error_code=None,
                error_message="",
                reason="awaiting_native_callback",
                submitted_at_utc=now,
                observed_at_utc=None,
                submit_code=None,
            )
            self._order_action_identities[key] = identity
            if managed_cancel:
                # Reserve before native dispatch: an exception can mean the
                # provider saw the request, so this action ID is never retried.
                self._managed_cancel_actions_seen.add(managed_cancel_intent_id)
            self._record_request("order_action")
            request_count_recorded = True
        try:
            ret = self._invoke_session_native_request(
                api,
                "ReqOrderAction",
                request_field,
                request_id,
                simnow_write_authorization=authorization,
                direct_write_authorization=direct_authorization,
                deadline_monotonic=deadline_monotonic,
                dispatch_outcome=dispatch_outcome,
                pre_dispatch=_prepared_cancel_pre_dispatch,
            )
        except BaseException:
            with self._query_state_lock:
                if key in self._order_action_history:
                    if not dispatch_outcome.native_call_started:
                        if request_count_recorded:
                            self._request_counts["order_action"] = max(
                                0, self._request_counts.get("order_action", 0) - 1
                            )
                        self._order_action_history.pop(key, None)
                        self._order_action_identities.pop(key, None)
                        if managed_cancel:
                            self._managed_cancel_actions_seen.discard(managed_cancel_intent_id)
                    else:
                        self._order_action_history[key] = replace(
                            self._order_action_history[key], reason="native_submit_exception"
                        )
            raise
        try:
            submit_code = int(ret) if ret is not None else None
        except (TypeError, ValueError, OverflowError):
            submit_code = None
        with self._query_state_lock:
            if key in self._order_action_history:
                self._order_action_history[key] = replace(
                    self._order_action_history[key], submit_code=submit_code
                )
        return ret

    def get_order_action_evidence(
        self,
        request_id: int,
        *,
        order_action_ref: str | int | None = None,
    ) -> CtpOrderActionEvidence | None:
        try:
            normalized_request_id = int(request_id)
        except (TypeError, ValueError, OverflowError):
            return None
        with self._query_state_lock:
            if order_action_ref is None:
                matches = [
                    value
                    for (known_request_id, _), value in self._order_action_history.items()
                    if known_request_id == normalized_request_id
                ]
                return matches[0] if len(matches) == 1 else None
            return self._order_action_history.get((normalized_request_id, str(order_action_ref)))

    def add_execution_listener(self, listener: Any) -> None:
        """Register an extra observer of native order/trade/error returns.

        ``listener(kind, snapshot)`` runs on the SPI thread after the native
        return was recorded; ``kind`` is one of ``order``, ``trade``,
        ``order_insert_error`` or ``order_action_error``.  Snapshots carry the
        native field values plus ``_login_front_id``/``_login_session_id``/
        ``_trading_day``/``_connection_generation`` of the receiving session.
        """

        if not callable(listener):
            raise TypeError("execution listener must be callable")
        with self._query_state_lock:
            if listener not in self._execution_listeners:
                self._execution_listeners.append(listener)

    def remove_execution_listener(self, listener: Any) -> None:
        with self._query_state_lock:
            if listener in self._execution_listeners:
                self._execution_listeners.remove(listener)

    def add_instrument_status_listener(self, listener: Any) -> None:
        """Register an observer of the exact ``OnRtnInstrumentStatus`` payload.

        ``listener(payload)`` runs on the SPI thread with the same bounded,
        scalar-only mapping as the callback ingress record
        (``ctp_trader_callback_ingress.v2``); it must not block, raise into
        the native callback, or treat the payload as a trading permission.
        """

        if not callable(listener):
            raise TypeError("instrument status listener must be callable")
        with self._query_state_lock:
            if listener not in self._instrument_status_listeners:
                self._instrument_status_listeners.append(listener)

    def remove_instrument_status_listener(self, listener: Any) -> None:
        with self._query_state_lock:
            private = self._instrument_status_provider_listeners.get(id(listener))
            if private is not None and private[0] is listener:
                try:
                    private[1](self._connection_generation, self._trading_day, self._spi)
                except BaseException:
                    pass
            if listener in self._instrument_status_listeners:
                self._instrument_status_listeners.remove(listener)
            if private is not None and private[0] is listener:
                del self._instrument_status_provider_listeners[id(listener)]

    def _add_instrument_status_provider_listener(self, listener: Any, failure: Any) -> None:
        """Register the local direct provider's internal source-failure hook."""
        if not callable(listener) or not callable(failure):
            raise TypeError("instrument status listener must be callable")
        with self._query_state_lock:
            if not any(item is listener for item in self._instrument_status_listeners):
                self._instrument_status_listeners.append(listener)
            self._instrument_status_provider_listeners[id(listener)] = (listener, failure)

    def _instrument_status_fail_locked(self, spi: Any, generation: int, trading_day: Any) -> None:
        """Invalidate only the current native callback source's current scope."""
        if (
            self._instrument_status_listeners
            and self._connected
            and self._trading_day
            and type(generation) is int
            and generation == self._connection_generation
            and type(trading_day) is str
            and trading_day == self._trading_day
            and spi._native_api is self._api
            and spi._is_current_locked()
        ):
            self._instrument_status_unavailable_scope = (generation, self._trading_day, spi)
            for listener, failure in tuple(self._instrument_status_provider_listeners.values()):
                try:
                    if any(item is listener for item in self._instrument_status_listeners):
                        failure(generation, trading_day, spi)
                except BaseException:
                    pass

    def instrument_status_listener_state(self, listener: Any) -> tuple[int, Any, bool, bool, Any]:
        """Sample local listener registration and status capture health only."""
        with self._query_state_lock:
            generation, day = self._connection_generation, self._trading_day
            spi = self._spi
            failed = self._instrument_status_unavailable_scope
            unavailable = (
                type(failed) is tuple
                and len(failed) == 3
                and failed[:2] == (generation, day)
                and failed[2] is spi
            )
            ingress_poisoned = self._callback_ingress is not None and bool(
                getattr(self._callback_ingress, "poisoned", False)
            )
            spi_current = (
                spi is not None and spi._native_api is self._api and spi._is_current_locked()
            )
            healthy = (
                bool(self._connected)
                and type(generation) is int
                and generation >= 0
                and type(day) is str
                and bool(day)
                and spi_current
                and not unavailable
                and not ingress_poisoned
            )
            return (
                generation,
                day,
                any(item is listener for item in self._instrument_status_listeners),
                healthy,
                spi,
            )

    def _emit_instrument_status_payload(
        self, payload: Any, *, source_generation: int, source_trading_day: Any, origin_spi: Any
    ) -> None:
        """Deliver one validated ingress payload to every current listener."""

        with self._query_state_lock:
            if (
                source_generation != self._connection_generation
                or source_trading_day != self._trading_day
                or origin_spi._native_api is not self._api
                or not origin_spi._is_current_locked()
            ):
                return
            listeners = [
                (listener, self._instrument_status_provider_listeners.get(id(listener)))
                for listener in self._instrument_status_listeners
            ]
        for listener, private in listeners:
            try:
                if private is not None and private[0] is listener:
                    result = listener(
                        payload,
                        _source_generation=source_generation,
                        _source_trading_day=source_trading_day,
                        _source_spi=origin_spi,
                    )
                    if result is False:
                        with self._query_state_lock:
                            self._instrument_status_fail_locked(
                                origin_spi, source_generation, source_trading_day
                            )
                else:
                    listener(payload)
            except BaseException:
                with self._query_state_lock:
                    self._instrument_status_fail_locked(
                        origin_spi, source_generation, source_trading_day
                    )
                try:
                    _logger.debug("ctp instrument status listener failed")
                except BaseException:
                    pass

    def _execution_listener_payload_locked(
        self, snapshot: Mapping[str, Any] | None, **extra: Any
    ) -> dict[str, Any]:
        payload = dict(snapshot or {})
        payload["_login_front_id"] = self._front_id
        payload["_login_session_id"] = self._session_id
        payload["_trading_day"] = self._trading_day
        payload["_connection_generation"] = self._connection_generation
        payload.update(extra)
        return payload

    def _emit_execution_listeners(
        self, listeners: list[Any], kind: str, payload: dict[str, Any]
    ) -> None:
        for listener in listeners:
            try:
                listener(kind, payload)
            except Exception:
                _logger.debug("ctp execution listener failed for %s", kind, exc_info=True)

    def _handle_order_return(
        self, field: Any, *, origin_api: Any, origin_spi: _TraderSpi, _spi_admission=None
    ) -> None:
        callback = None
        listeners: list[Any] = []
        payload: dict[str, Any] = {}
        with self._query_state_lock:
            if (
                origin_spi._native_api is not origin_api
                or not origin_spi._is_current_locked()
                or not self._order_trade_spi_admission_matches_locked(
                    _spi_admission, origin_spi, "order", field
                )
            ):
                return
            if origin_api is not None:
                if _spi_admission is None:
                    self._record_native_callback_event(
                        origin_spi,
                        event_type="OnRtnOrder",
                        native_field=field,
                        field_names=_TRADER_ORDER_CALLBACK_FIELDS,
                    )
                else:
                    self._record_native_callback_event(
                        origin_spi,
                        event_type="OnRtnOrder",
                        native_field=field,
                        field_names=_TRADER_ORDER_CALLBACK_FIELDS,
                        _spi_admission=_spi_admission,
                    )
            if not self._order_trade_spi_admission_matches_locked(
                _spi_admission, origin_spi, "order", field
            ):
                return
            snapshot = _client_attr("_snapshot_ctp_field", _snapshot_ctp_field)(field)
            if not self._order_trade_spi_admission_matches_locked(
                _spi_admission, origin_spi, "order", field
            ):
                return
            if snapshot:
                self._order_events.put(snapshot)
                if self._execution_listeners:
                    listeners = list(self._execution_listeners)
                    payload = self._execution_listener_payload_locked(snapshot)
            callback, capture = self._capture_order_trade_callback_locked("order", field)
            self._transfer_order_trade_spi_admission_locked(
                _spi_admission, origin_spi, "order", field, capture
            )
        succeeded = False
        try:
            if listeners:
                self._emit_execution_listeners(listeners, "order", payload)
            if callback is not None:
                callback(field)
            succeeded = True
        finally:
            self._finish_order_trade_capture(capture, succeeded=succeeded)

    @_error_capture_scoped
    def _handle_order_action_callback(
        self,
        *,
        source: str,
        field: Any,
        rsp_info: Any,
        request_id: Any,
        is_last: Any,
        origin_api: Any,
        origin_spi: _TraderSpi,
    ) -> None:
        if type(is_last) is not bool:
            is_last = None

        error_callback = None
        action_listeners: list[Any] = []
        action_payload: dict[str, Any] = {}
        with self._query_state_lock:
            if origin_spi._native_api is not origin_api or not origin_spi._is_current_locked():
                return
            peek_code, peek_message = _rsp_error(rsp_info)
            if peek_code not in (None, 0) and self._execution_listeners:
                action_listeners = list(self._execution_listeners)
                action_payload = self._execution_listener_payload_locked(
                    _client_attr("_snapshot_ctp_field", _snapshot_ctp_field)(field),
                    _error_code=peek_code,
                    _error_message=peek_message,
                    _source=source,
                )
        if action_listeners:
            self._emit_execution_listeners(action_listeners, "order_action_error", action_payload)
        with self._query_state_lock:
            if origin_spi._native_api is not origin_api or not origin_spi._is_current_locked():
                return

            identity = _order_action_identity(field)
            error_code, error_message = _rsp_error(rsp_info)
            request_value = (
                _native_int_field(field, "RequestID")
                if source == "OnErrRtnOrderAction" and request_id is None
                else request_id
            )
            try:
                normalized_request_id = int(request_value)
            except (TypeError, ValueError, OverflowError):
                normalized_request_id = None

            # Both source provenance and the typed target result are recorded
            # before releasing the API-generation lock. A replacement cannot
            # split one callback across two generations.
            if origin_api is not None:
                self._record_native_callback_event(
                    origin_spi,
                    event_type=source,
                    native_field=field,
                    field_names=_TRADER_ORDER_ACTION_CALLBACK_FIELDS,
                    rsp_info=rsp_info,
                    callback_fields=(
                        (("nRequestID", request_id), ("bIsLast", is_last))
                        if source == "OnRspOrderAction"
                        else ()
                    ),
                )

            if source == "OnRspOrderAction":
                candidates = [
                    key
                    for key in self._order_action_history
                    if normalized_request_id is not None and key[0] == normalized_request_id
                ]
                if len(candidates) != 1:
                    candidates = [key for key in candidates if key[1] == identity.order_action_ref]
            else:
                candidates = [
                    key for key in self._order_action_history if key[1] == identity.order_action_ref
                ]
                if identity.field_request_id not in (None, 0):
                    candidates = [key for key in candidates if key[0] == identity.field_request_id]
                exact_candidates = [
                    key for key in candidates if self._order_action_identities[key] == identity
                ]
                if exact_candidates:
                    candidates = exact_candidates

            if len(candidates) == 1:
                key = candidates[0]
                evidence = self._order_action_history[key]
                expected_identity = self._order_action_identities[key]
                identity_matches = expected_identity == identity
                scope_matches = (
                    evidence.account_fingerprint == f"acct_{self._account_fingerprint}"
                    and evidence.connection_generation == self._connection_generation
                    and evidence.trading_day == self._trading_day
                )
                order_identity_present = bool(
                    (identity.order_ref and identity.front_id and identity.session_id)
                    or (identity.order_sys_id and identity.exchange_id)
                )
                if evidence.status != "unknown" and (not identity_matches or not scope_matches):
                    self._order_action_late_callback_count += 1
                else:
                    updated = replace(
                        evidence,
                        evidence_source=source,
                        callback_received=True,
                        evidence_received=identity_matches and scope_matches,
                        error_code=error_code,
                        error_message=error_message,
                        observed_at_utc=_client_attr("datetime", datetime).now(UTC),
                    )
                    if not identity_matches:
                        reason, status = "callback_identity_mismatch", "unknown"
                    elif identity.field_request_id != evidence.request_id:
                        reason, status = "native_request_id_mismatch", "unknown"
                        updated = replace(updated, evidence_received=False)
                    elif not scope_matches:
                        reason, status = "callback_session_scope_mismatch", "unknown"
                        updated = replace(updated, evidence_received=False)
                    elif not order_identity_present:
                        reason, status = "native_order_identity_incomplete", "unknown"
                        updated = replace(updated, evidence_received=False)
                    elif identity.action_flag != "0":
                        reason, status = "action_flag_not_cancel", "unknown"
                        updated = replace(updated, evidence_received=False)
                    elif error_code is None:
                        reason, status = "native_response_info_missing", "unknown"
                    elif source == "OnRspOrderAction" and is_last is not True:
                        reason, status = "native_response_not_terminal", "unknown"
                    elif error_code != 0:
                        reason, status = "native_cancel_rejected", "rejected"
                    elif source == "OnErrRtnOrderAction":
                        reason, status = "native_error_return_without_error_code", "unknown"
                    else:
                        reason, status = "cancel_request_accepted", "accepted"
                    if evidence.status == "rejected" and status == "accepted":
                        reason, status = evidence.reason, "rejected"
                    elif evidence.status == "accepted" and status == "unknown":
                        reason, status = evidence.reason, "accepted"
                    self._order_action_history[key] = replace(updated, status=status, reason=reason)
            else:
                self._order_action_late_callback_count += 1

            error_payload = {
                "event": "order_action_response"
                if source == "OnRspOrderAction"
                else "order_action_error",
                "request_id": normalized_request_id,
                "error_id": error_code if error_code is not None else 0,
                "error_msg": error_message,
                "field": _client_attr("_snapshot_ctp_field", _snapshot_ctp_field)(field),
            }
            self._error_events.put(error_payload)
            error_callback = (
                self._capture_error_callback_locked(rsp_info, self.on_error)
                if rsp_info is not None
                else None
            )
        if error_callback is not None:
            error_callback(rsp_info)
