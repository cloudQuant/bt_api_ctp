"""Callback ingress dispatch, deferred release, identity checks, and public API proxy.

Split from ``ctp/client.py``.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from typing import Any

from bt_api_ctp.ctp_env_selector import (
    is_official_simnow_td_front,
    official_simnow_profile_for_td_front,
    registered_broker_sim_profile_for_td_front,
)

from ._client_compat import client_attr as _client_attr
from .callback_ingress import SKIP_ORIGINAL_CALLBACK as _CALLBACK_INGRESS_SKIP_ORIGINAL
from .client_auth_models import (
    _CTP_DIRECT_NATIVE_WRITE_AUTHORIZATION_SEAL,
    _CTP_PUBLIC_NATIVE_READ_CALLS,
    CtpExecutionGateError,
    _CtpDirectNativeWriteAuthorization,
    _execution_gate_proof,
)
from .client_native_lifecycle import (
    SDK_ADMITTED_PROFILE,
    _clear_ctp_native_join_observer_policy,
    _ctp_native_api_release_confirmed,
    _ctp_native_join_claimed,
    _ctp_native_join_returned,
    _poison_ctp_native_session_after_detach_failure,
    _release_retired_ctp_native_session_after_join,
    _release_retired_ctp_native_session_without_join,
)
from .client_runtime_query_models import (
    _ManagedOrderActionFieldSnapshot,
    _order_action_identity,
    _order_insert_identity,
    _rsp_error,
)
from .client_trader_spi import (
    _ctp_query_callback_name,
    _retain_managed_login_capture,
    _TraderSpi,
)

_logger = logging.getLogger("bt_api_ctp.ctp.client")


class _TraderIngressDispatchMixin:
    """Callback ingress dispatch, deferred release, identity checks, and public API proxy."""

    def _handle_instrument_status_return(
        self, field: Any, *, origin_api: Any, origin_spi: _TraderSpi
    ) -> None:
        """Publish one direct-mode ``OnRtnInstrumentStatus`` ingress payload.

        A managed callback owner already built and persisted the exact record;
        in that mode ``_dispatch_callback_ingress`` publishes that same payload
        and this handler returns so one native callback is observed once.  In
        direct mode, the payload is built with the same bounded builder from
        the current source tags and a dedicated per-client status sequence.
        An incomplete capture, unknown source or absent login facts publish
        nothing; they never become an invented status.
        """

        from .callback_ingress import (
            CtpTraderCallbackPhase,
            CtpTraderCallbackSourceTagsV2,
            build_callback_ingress_record_v2,
        )

        with self._query_state_lock:
            if origin_spi._native_api is not origin_api or not origin_spi._is_current_locked():
                return
            if self._callback_ingress is not None:
                return  # the managed owner publishes its own record payload
            if not self._instrument_status_listeners:
                return
            source_tags = getattr(origin_spi, "_callback_source_tags", None)
            if type(source_tags) is not CtpTraderCallbackSourceTagsV2:
                self._instrument_status_fail_locked(
                    origin_spi, self._connection_generation, self._trading_day
                )
                return
            self._instrument_status_source_sequence += 1
            sequence = self._instrument_status_source_sequence
            generation = self._connection_generation
            trading_day = self._trading_day
            phase = (
                CtpTraderCallbackPhase.ACTIVE
                if self._connected and self._trading_day
                else CtpTraderCallbackPhase.PRE_LOGIN
            )
            owner_intent_id = "ctp-status-" + self._instrument_status_source_id
        try:
            record = build_callback_ingress_record_v2(
                owner_intent_id=owner_intent_id,
                callback_name="OnRtnInstrumentStatus",
                source_phase=phase,
                source_tags=source_tags,
                connection_generation=generation,
                source_sequence=sequence,
                callback_monotonic_ns=_client_attr("time", time).monotonic_ns(),
                args=(field,),
            )
        except BaseException:
            with self._query_state_lock:
                self._instrument_status_fail_locked(origin_spi, generation, trading_day)
            try:
                _logger.debug("ctp instrument status callback capture was unusable")
            except BaseException:
                pass
            return
        try:
            if record.capture_complete:
                self._emit_instrument_status_payload(
                    record.to_payload(),
                    source_generation=generation,
                    source_trading_day=trading_day,
                    origin_spi=origin_spi,
                )
            else:
                with self._query_state_lock:
                    self._instrument_status_fail_locked(origin_spi, generation, trading_day)
        except BaseException:
            with self._query_state_lock:
                self._instrument_status_fail_locked(origin_spi, generation, trading_day)

    def _dispatch_callback_ingress(
        self,
        spi: _TraderSpi,
        callback_name: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
        original: Callable[..., Any],
    ) -> Any:
        """Append one exact-origin callback before invoking its old handler."""

        from .callback_ingress import (
            CtpTraderCallbackClass,
            CtpTraderCallbackDisposition,
            CtpTraderCallbackIngressAckV2,
            CtpTraderCallbackPhase,
            CtpTraderCallbackSourceTagsV2,
            build_callback_ingress_record_v2,
            callback_ingress_disposition,
            validate_expected_prelogin_step,
        )

        with self._query_state_lock:
            state = self._callback_ingress
            if state is not None:
                state.callback_refs += 1
        if state is None:
            original(spi, *args, **dict(kwargs))
            return _CALLBACK_INGRESS_SKIP_ORIGINAL

        query_dispatch_lock = None
        query_dispatch_lock_acquired = False

        record = None
        disposition = CtpTraderCallbackDisposition.POISON
        call_original_on_poison = callback_name == "OnFrontDisconnected"
        callback_failed = False
        try:
            if (
                callback_name
                in {
                    "OnRspQryProduct",
                    "OnRspQryInstrument",
                    "OnRspQryDepthMarketData",
                }
                and len(args) > 2
                and type(args[2]) is int
            ):
                with self._query_state_lock:
                    limited_query = self._query_history.get(args[2])
                    if (
                        limited_query is not None
                        and limited_query.connection_generation == self._connection_generation
                        and _ctp_query_callback_name(limited_query.request_type) == callback_name
                        and limited_query.record_limit is not None
                    ):
                        query_dispatch_lock = limited_query.callback_dispatch_lock
            if query_dispatch_lock is not None:
                # Serialize only this capped query's callback capture/handler pair.
                # The global query-state lock is released before waiting here and
                # before invoking the handler, so other requests and lifecycle
                # operations remain independent. This makes a row's accumulator
                # append visible before the next callback reserves the one bounded
                # overflow witness.
                query_dispatch_lock.acquire()
                query_dispatch_lock_acquired = True

            with self._query_state_lock:
                if self._callback_ingress is not state or state.poisoned:
                    if callback_name == "OnRtnInstrumentStatus":
                        self._instrument_status_fail_locked(
                            spi, self._connection_generation, self._trading_day
                        )
                    return _CALLBACK_INGRESS_SKIP_ORIGINAL
                state = self._callback_ingress
                if state is None:
                    callback_without_ingress = True
                    source_tags = None
                else:
                    callback_without_ingress = False
                    if (
                        callback_name
                        in {
                            "OnRspQryProduct",
                            "OnRspQryInstrument",
                            "OnRspQryDepthMarketData",
                        }
                        and len(args) > 2
                        and type(args[2]) is int
                    ):
                        limited_query = self._query_history.get(args[2])
                        if (
                            limited_query is not None
                            and limited_query.connection_generation == self._connection_generation
                            and _ctp_query_callback_name(limited_query.request_type)
                            == callback_name
                            and limited_query.record_limit is not None
                        ):
                            if (
                                limited_query.record_limit_exceeded
                                or limited_query.record_limit_callback_pending
                                or limited_query.sealed
                                or limited_query.is_last_seen
                                or limited_query.error_code not in (None, 0)
                            ):
                                # After the first over-limit row, or any
                                # accepted terminal response, later rows for
                                # this capped request are counted as late
                                # without growing its journal or accumulator.
                                limited_query.late_callback_count += 1
                                if (len(args) > 3 and args[3]) or _rsp_error(
                                    args[1] if len(args) > 1 else None
                                )[0] not in (None, 0):
                                    # Its terminal packet still ends the
                                    # vendor-side request for the query slot.
                                    self._release_query_slot_locked(
                                        args[2], limited_query.request_type
                                    )
                                return _CALLBACK_INGRESS_SKIP_ORIGINAL
                            if (
                                len(args) > 0
                                and args[0] is not None
                                and len(limited_query.records) >= limited_query.record_limit
                            ):
                                # Reserve the single bounded overflow witness
                                # before releasing this lock to build ingress.
                                # A concurrent callback must not grow the
                                # durable journal while the first row seals.
                                limited_query.record_limit_callback_pending = True
                    source_tags = getattr(spi, "_callback_source_tags", None)
                if callback_without_ingress:
                    pass
                elif type(source_tags) is not CtpTraderCallbackSourceTagsV2:
                    if callback_name == "OnRtnInstrumentStatus":
                        self._instrument_status_fail_locked(
                            spi, self._connection_generation, self._trading_day
                        )
                    self._poison_callback_ingress_locked("source_identity_mismatch")
                    return _CALLBACK_INGRESS_SKIP_ORIGINAL
                else:
                    if state.poisoned or state.phase == "POISONED":
                        phase = CtpTraderCallbackPhase.POISONED
                    elif state.phase == "ACTIVE":
                        phase = CtpTraderCallbackPhase.ACTIVE
                    else:
                        phase = CtpTraderCallbackPhase.PRE_LOGIN

                    state.sequence += 1
                    try:
                        record = build_callback_ingress_record_v2(
                            owner_intent_id=state.owner_intent_id,
                            callback_name=callback_name,
                            source_phase=phase,
                            source_tags=source_tags,
                            source_sequence=state.sequence,
                            callback_monotonic_ns=_client_attr("time", time).monotonic_ns(),
                            connection_generation=self._connection_generation,
                            args=args,
                            kwargs=kwargs,
                        )
                    except BaseException:
                        if callback_name == "OnRtnInstrumentStatus":
                            self._instrument_status_fail_locked(
                                spi, self._connection_generation, self._trading_day
                            )
                        self._poison_callback_ingress_locked("capture_incomplete")
                        return _CALLBACK_INGRESS_SKIP_ORIGINAL

                    if not record.capture_complete:
                        if callback_name == "OnRtnInstrumentStatus":
                            self._instrument_status_fail_locked(
                                spi, self._connection_generation, self._trading_day
                            )
                        self._poison_callback_ingress_locked("capture_incomplete")
                        return _CALLBACK_INGRESS_SKIP_ORIGINAL

                    origin_tags = (
                        source_tags.source_instance_id,
                        source_tags.native_client_epoch,
                        source_tags.native_api_source_id,
                        source_tags.native_spi_source_id,
                        source_tags.native_api_generation,
                        source_tags.connection_generation,
                    )
                    current_origin = (
                        self._callback_source_instance_id,
                        self._native_client_epoch,
                        self._native_api_source_id,
                        getattr(self._spi, "_native_spi_source_id", None),
                        self._native_api_generation,
                        getattr(
                            getattr(self._spi, "_callback_source_tags", None),
                            "connection_generation",
                            None,
                        ),
                    )
                    poison_reason = None
                    if (
                        origin_tags != current_origin
                        or spi._native_api is not self._api
                        or spi is not self._spi
                        or origin_tags != state.current_source_tags
                    ):
                        poison_reason = "source_identity_mismatch"

                    active_query_request_id = None
                    active_query_kind = None
                    if phase is CtpTraderCallbackPhase.ACTIVE:
                        request_id_slot = 1 if callback_name == "OnRspError" else 2
                        raw_request_id = record.scalar_argument(request_id_slot)
                        accumulator = None
                        if type(raw_request_id) is int:
                            accumulator = self._query_history.get(raw_request_id)
                        if accumulator is not None:
                            active_query_request_id = raw_request_id
                            active_query_kind = _ctp_query_callback_name(accumulator.request_type)
                        if callback_name != "OnRspError" and active_query_kind != callback_name:
                            active_query_request_id = None
                            active_query_kind = None

                    disposition = callback_ingress_disposition(
                        record,
                        active_query_request_id=active_query_request_id,
                        active_query_kind=active_query_kind,
                    )
                    expected_prelogin = False
                    if phase is CtpTraderCallbackPhase.PRE_LOGIN:
                        if callback_name == "OnFrontConnected":
                            expected_prelogin = (
                                not state.prelogin_front_seen
                                and self._connection_generation == 0
                                and self._connected is False
                            )
                        elif callback_name == "OnRspAuthenticate":
                            expected_prelogin = (
                                state.prelogin_front_seen
                                and self._authentication_state == "authenticating"
                                and self._authentication_request_id == record.scalar_argument(2)
                                and self._authentication_connection_generation
                                == self._connection_generation
                                and validate_expected_prelogin_step(
                                    record,
                                    expected_callback_name=callback_name,
                                    expected_request_id=self._authentication_request_id,
                                    bound_broker_id=self._bound_broker_id,
                                    bound_user_id=self._bound_user_id,
                                )
                            )
                        elif callback_name == "OnRspUserLogin":
                            expected_prelogin = (
                                state.prelogin_front_seen
                                and self._authentication_state == "authenticated"
                                and self._login_state == "logging_in"
                                and self._login_request_id == record.scalar_argument(2)
                                and self._login_connection_generation == self._connection_generation
                                and validate_expected_prelogin_step(
                                    record,
                                    expected_callback_name=callback_name,
                                    expected_request_id=self._login_request_id,
                                    bound_broker_id=self._bound_broker_id,
                                    bound_user_id=self._bound_user_id,
                                )
                            )
                        if not expected_prelogin:
                            disposition = CtpTraderCallbackDisposition.POISON
                        elif callback_name == "OnFrontConnected":
                            state.prelogin_front_seen = True
                        elif callback_name == "OnRspUserLogin":
                            state.phase = "LOGIN_BIND_PENDING"
                            state.login_bind_pending = True
                        elif callback_name == "OnRspAuthenticate":
                            state.phase = "PRE_LOGIN"

                    try:
                        ack = state.append_sink.append(record)
                        if type(ack) is not CtpTraderCallbackIngressAckV2:
                            raise TypeError(
                                "callback ingress sink returned an untyped acknowledgement"
                            )
                        ack.validate_for(record)
                    except BaseException:
                        if callback_name == "OnRtnInstrumentStatus":
                            self._instrument_status_fail_locked(
                                spi, self._connection_generation, self._trading_day
                            )
                        self._poison_callback_ingress_locked("append_commit_unknown")
                        return _CALLBACK_INGRESS_SKIP_ORIGINAL

                    if poison_reason is not None:
                        disposition = CtpTraderCallbackDisposition.POISON
                    if (
                        disposition is not CtpTraderCallbackDisposition.POISON
                        and callback_name == "OnRtnInstrumentStatus"
                    ):
                        # The managed owner persisted the exact record; publish
                        # the same bounded payload to read-only observers so a
                        # direct provider ledger and a managed owner never see
                        # two different records for one native callback.
                        try:
                            self._emit_instrument_status_payload(
                                record.to_payload(),
                                source_generation=record.connection_generation,
                                source_trading_day=self._trading_day,
                                origin_spi=spi,
                            )
                        except BaseException:
                            self._instrument_status_fail_locked(
                                spi, self._connection_generation, self._trading_day
                            )
                    if disposition is CtpTraderCallbackDisposition.POISON:
                        if callback_name == "OnRtnInstrumentStatus":
                            self._instrument_status_fail_locked(
                                spi, self._connection_generation, self._trading_day
                            )
                        reason = poison_reason or (
                            "disconnect"
                            if callback_name == "OnFrontDisconnected"
                            else "unsupported_financial"
                            if record.callback_class is CtpTraderCallbackClass.UNSUPPORTED_FINANCIAL
                            else "lifecycle_transition"
                        )
                        self._poison_callback_ingress_locked(reason, source_tags=origin_tags)
                        call_original_on_poison = callback_name == "OnFrontDisconnected"

            if disposition is CtpTraderCallbackDisposition.POISON and not call_original_on_poison:
                return _CALLBACK_INGRESS_SKIP_ORIGINAL

            with self._managed_login_dispatch_scope(state, spi, callback_name) as managed_scope:
                try:
                    original(spi, *args, **dict(kwargs))
                except BaseException:
                    with self._query_state_lock:
                        registration = self._managed_login_capture_registration
                        if registration is not None and registration.state is state:
                            self._poison_managed_login_capture_locked(registration)
                        else:
                            self._poison_callback_ingress_locked("callback_handler_error")
                    callback_failed = True
                    return _CALLBACK_INGRESS_SKIP_ORIGINAL

                pending_login_callback = None
                registration = self._managed_login_capture_registration
                if callback_name == "OnRspUserLogin" and registration is not None:
                    if registration.conflict:
                        with self._query_state_lock:
                            self._poison_managed_login_capture_locked(registration)
                        callback_failed = True
                        return _CALLBACK_INGRESS_SKIP_ORIGINAL
                    if managed_scope["leases"]:
                        return self._dispatch_managed_login_capture(state, managed_scope)
                    with self._query_state_lock:
                        if state.pending_login_callback is not None:
                            registration.conflict = True
                            _retain_managed_login_capture(registration)
                            self._poison_managed_login_capture_locked(registration)
                            callback_failed = True
                            return _CALLBACK_INGRESS_SKIP_ORIGINAL
                if callback_name == "OnRspUserLogin" and state.login_bind_pending:
                    try:
                        self.bind_active_callback_session(state.owner_handle)
                    except BaseException:
                        callback_failed = True
                        return _CALLBACK_INGRESS_SKIP_ORIGINAL
                    with self._query_state_lock:
                        pending_login_callback = state.pending_login_callback
                        state.pending_login_callback = None
                    if pending_login_callback is not None:
                        callback, field = pending_login_callback
                        try:
                            callback(field)
                        except BaseException:
                            with self._query_state_lock:
                                self._poison_callback_ingress_locked("callback_handler_error")
                            callback_failed = True
                            return _CALLBACK_INGRESS_SKIP_ORIGINAL
                return _CALLBACK_INGRESS_SKIP_ORIGINAL
        finally:
            try:
                with self._query_state_lock:
                    current_state = self._callback_ingress
                    registration = self._managed_login_capture_registration
                    if registration is not None and registration.state is state:
                        state.callback_refs = max(0, state.callback_refs - 1)
                        if current_state is not state:
                            registration.conflict = True
                            _retain_managed_login_capture(registration)
                        else:
                            if callback_failed:
                                self._poison_managed_login_capture_locked(registration)
                            self._maybe_finish_deferred_native_release_locked()
                    elif current_state is not None:
                        current_state.callback_refs = max(0, current_state.callback_refs - 1)
                        if callback_failed:
                            self._poison_callback_ingress_locked("callback_handler_error")
                        self._maybe_finish_deferred_native_release_locked()
            finally:
                if query_dispatch_lock_acquired:
                    query_dispatch_lock.release()

    def _maybe_finish_deferred_native_release_locked(self) -> None:
        state = self._callback_ingress
        if (
            (state is not None and state.native_call_refs != 0)
            or (state is not None and state.callback_refs != 0)
            or self._callback_ingress_deferred_cleanup is None
            or self._callback_ingress_cleanup_scheduled
            or self._native_request_inflight_refs != 0
            or self._callback_inflight_refs != 0
        ):
            return
        self._callback_ingress_cleanup_scheduled = True
        thread = threading.Thread(
            target=self._finish_deferred_native_release,
            name="bt-api-ctp-ingress-release",
            daemon=True,
        )
        try:
            thread.start()
        except BaseException:
            # This can run from a native callback's finally block. Keep the
            # exact pending custody and do not let scheduler failure escape
            # through the SDK callback or fall back to Join/Release here.
            pass

    def _finish_deferred_native_release(self) -> None:
        with self._query_state_lock:
            state = self._callback_ingress
            pending = self._callback_ingress_deferred_cleanup
            if (
                pending is None
                or (state is not None and state.native_call_refs != 0)
                or (state is not None and state.callback_refs != 0)
                or self._native_request_inflight_refs != 0
                or self._callback_inflight_refs != 0
            ):
                self._callback_ingress_cleanup_scheduled = False
                return
            api, spi, join_required, join_claimed, join_observer = pending
            if join_observer:
                self._callback_ingress_deferred_cleanup = None
                self._callback_ingress_cleanup_scheduled = False

        # Native lifecycle operations run without SDK locks. The retained
        # exact API/SPI pair remains pinned until both callback and request
        # references have drained.
        if not join_observer:
            if _client_attr("_ctp_native_join_claimed", _ctp_native_join_claimed)(api):
                # A Join claim is an absolute Release fence, even if an
                # unexpected external owner claimed this no-Join generation.
                return
            try:
                api.RegisterSpi(None)
            except BaseException:
                _poison_ctp_native_session_after_detach_failure(api, spi)
                return
            with self._query_state_lock:
                state = self._callback_ingress
                if (
                    (state is not None and state.native_call_refs != 0)
                    or (state is not None and state.callback_refs != 0)
                    or self._native_request_inflight_refs != 0
                    or self._callback_inflight_refs != 0
                ):
                    self._callback_ingress_cleanup_scheduled = False
                    return
            released = _client_attr(
                "_release_retired_ctp_native_session_without_join",
                _release_retired_ctp_native_session_without_join,
            )(api)
            if released or _ctp_native_api_release_confirmed(api):
                with self._query_state_lock:
                    current = self._callback_ingress_deferred_cleanup
                    if current is not None and current[0] is api:
                        self._callback_ingress_deferred_cleanup = None
                    self._callback_ingress_cleanup_scheduled = False
                    self._pending_native_join_api_ids.discard(id(api))
                    _clear_ctp_native_join_observer_policy(
                        self._join_observer_policy_by_api_id, api
                    )
            return
        if join_required or join_claimed:
            with suppress(Exception):
                api.RegisterSpi(None)
            if _ctp_native_join_returned(api):
                if not _release_retired_ctp_native_session_after_join(api):
                    self._release_native_api_immediately(api, spi)
            return
        self._release_native_api_immediately(api, spi)

    def _bound_identity_is_current(self, *, require_active_front: bool = False) -> bool:
        """Check that public compatibility attributes still name this session.

        This predicate deliberately has no side effects because readiness
        readers use it.  Mutating a public feed/client field may never switch
        the account or front used by an already authenticated managed session.
        """

        current_fingerprint = hashlib.sha256(
            f"{str(self.broker_id or '').strip()}:{str(self.user_id or '').strip()}".encode()
        ).hexdigest()[:16]
        if (
            str(self.front or "").strip() != self._bound_front
            or self.md_front != self._bound_md_front
            or str(self.broker_id or "").strip() != self._bound_broker_id
            or str(self.user_id or "").strip() != self._bound_user_id
            or current_fingerprint != self._account_fingerprint
        ):
            return False
        return not require_active_front or self._session_native_front == self._bound_front

    def _is_simnow_write_restricted_locked(self) -> bool:
        return (
            is_official_simnow_td_front(self._bound_front)
            or self.ctp_env_profile == "config_front_pair"
            or self._runtime_simnow_credential_binding is not None
        )

    def _reject_official_simnow_write_locked(self) -> None:
        if (
            self._is_simnow_write_restricted_locked()
            and not self._direct_sim_admission_is_current_locked()
        ):
            raise CtpExecutionGateError("ctp_simnow_execution_not_admitted")

    def _direct_sim_admission_is_current_locked(self) -> bool:
        """True while an admitted frozen simulation front is still bound.

        ``arm_execution_for_registered_sim`` records the exact profile after
        the bound TD front matched a frozen simulation registry (a registered
        broker simulation or the official SimNow whitelist).  Production
        fronts can never match either registry; the admission is revalidated
        here on every use instead of trusting a stale flag.
        """
        profile = self._direct_sim_admission_profile
        if not profile:
            return False
        if profile == SDK_ADMITTED_PROFILE:
            # D62-01: SDK admission is environment-neutral; it stays current
            # only while the TD front it was granted for is still bound.
            front = self._sdk_admitted_front
            return bool(front) and front == self._bound_front
        expected = registered_broker_sim_profile_for_td_front(
            self._bound_front
        ) or official_simnow_profile_for_td_front(self._bound_front)
        return bool(expected) and expected == profile

    def _mint_direct_native_write_authorization_locked(
        self,
        *,
        capability: object,
        api: Any,
        operation: str,
        instrument_id: str,
        exchange_id: str,
        request_id: int,
        native_field: Any,
        field_identity: Any,
        user_id: str,
    ) -> _CtpDirectNativeWriteAuthorization:
        """Bind a direct write's initial admission to its final dispatch gate."""

        if (
            api is None
            or self._api is not api
            or self._session_native_api is not api
            or self._execution_gate_native_api is not api
            or self._execution_gate_proof is None
            or self._execution_gate_proof_sha256 is None
        ):
            raise CtpExecutionGateError("ctp_execution_gate_direct_write_session_mismatch")
        return _CtpDirectNativeWriteAuthorization(
            client=self,
            capability=capability,
            api=api,
            operation=operation,
            instrument_id=instrument_id,
            exchange_id=exchange_id,
            request_id=request_id,
            native_field=native_field,
            field_identity=field_identity,
            user_id=user_id,
        )

    def _consume_direct_native_write_authorization_locked(
        self,
        authorization: _CtpDirectNativeWriteAuthorization | None,
        *,
        api: Any,
        method_name: str,
        native_field: Any,
        request_id: Any,
    ) -> None:
        """Recheck the exact direct-write admission at the final locked gate."""

        if (
            type(authorization) is not _CtpDirectNativeWriteAuthorization
            or authorization._seal is not _CTP_DIRECT_NATIVE_WRITE_AUTHORIZATION_SEAL
            or authorization._client_ref() is not self
            or authorization._used
        ):
            raise CtpExecutionGateError("ctp_execution_gate_direct_write_authorization_required")
        authorization._used = True
        operation = "insert" if method_name == "ReqOrderInsert" else "cancel"
        if (
            authorization._operation != operation
            or authorization._api is not api
            or authorization._native_field is not native_field
            or type(request_id) is not int
            or authorization._request_id != request_id
        ):
            raise CtpExecutionGateError(
                "ctp_execution_gate_direct_write_authorization_scope_mismatch"
            )
        try:
            current_identity = (
                _order_insert_identity(native_field)
                if operation == "insert"
                else _order_action_identity(native_field)
            )
            current_user_id = str(getattr(native_field, "UserID", "") or "")
            current_proof_sha256 = (
                _execution_gate_proof(self._execution_gate_proof)[1]
                if self._execution_gate_proof is not None
                else None
            )
        except (CtpExecutionGateError, AttributeError, TypeError, ValueError):
            raise CtpExecutionGateError(
                "ctp_execution_gate_direct_write_authorization_scope_mismatch"
            ) from None
        if (
            current_identity != authorization._field_identity
            or authorization._instrument_id != current_identity.instrument_id
            or authorization._exchange_id != current_identity.exchange_id
            or current_user_id != authorization._user_id
        ):
            raise CtpExecutionGateError(
                "ctp_execution_gate_direct_write_authorization_scope_mismatch"
            )
        if (
            authorization._capability is not self._execution_gate_capability
            or authorization._proof is not self._execution_gate_proof
            or authorization._proof_sha256 != self._execution_gate_proof_sha256
            or authorization._proof_sha256 != current_proof_sha256
            or authorization._preflight_epoch != self._execution_preflight_epoch
            or authorization._connection_generation != self._connection_generation
            or authorization._native_api_generation != self._native_api_generation
            or authorization._api is not self._api
            or authorization._api is not self._session_native_api
            or authorization._api is not self._execution_gate_native_api
            or authorization._account_fingerprint != self._account_fingerprint
            or authorization._trading_day != self._trading_day
            or authorization._bound_front != self._bound_front
            or authorization._bound_md_front != self._bound_md_front
            or authorization._session_native_front != self._session_native_front
            or authorization._environment_profile != self._execution_gate_environment_profile
            or authorization._ctp_environment_profile != self.ctp_env_profile
            or authorization._direct_sim_admission_profile != self._direct_sim_admission_profile
            or authorization._runtime_simnow_credential_binding
            is not self._runtime_simnow_credential_binding
            or not self._bound_identity_is_current(require_active_front=True)
            or self.auto_settlement_confirm is not False
            or not self.is_trading_ready
            or (
                self._is_simnow_write_restricted_locked()
                and not self._direct_sim_admission_is_current_locked()
            )
            or (
                authorization._direct_sim_admission_profile
                and not self._direct_sim_admission_is_current_locked()
            )
        ):
            raise CtpExecutionGateError("ctp_execution_gate_direct_write_session_mismatch")

    def _require_bound_identity_locked(self, *, require_active_front: bool = False) -> None:
        """Fail closed before a managed native write can use mutable identity."""

        if not self._bound_identity_is_current(require_active_front=False):
            self._revoke_execution_gate_locked("ctp_execution_gate_account_identity_changed")
            raise CtpExecutionGateError("ctp_execution_gate_account_identity_changed")
        if require_active_front and self._session_native_front != self._bound_front:
            self._revoke_execution_gate_locked("ctp_execution_gate_front_profile_mismatch")
            raise CtpExecutionGateError("ctp_execution_gate_front_profile_mismatch")

    def _require_native_field_identity_locked(
        self,
        field: Any,
        *,
        require_user_id: bool,
    ) -> str:
        """Bind each typed order field to the immutable authenticated account."""

        self._require_bound_identity_locked(require_active_front=True)
        broker_id = str(getattr(field, "BrokerID", "") or "")
        investor_id = str(getattr(field, "InvestorID", "") or "")
        user_id = str(getattr(field, "UserID", "") or "")
        if (
            broker_id != self._bound_broker_id
            or investor_id != self._bound_user_id
            or (require_user_id and user_id != self._bound_user_id)
            or (not require_user_id and user_id and user_id != self._bound_user_id)
        ):
            self._revoke_execution_gate_locked("ctp_execution_gate_native_field_identity_mismatch")
            raise CtpExecutionGateError("ctp_execution_gate_native_field_identity_mismatch")
        return user_id

    def _require_native_field_identity_snapshot_locked(
        self,
        snapshot: _ManagedOrderActionFieldSnapshot,
        *,
        require_user_id: bool,
    ) -> None:
        """Validate account fields from the same detached read as the target."""

        self._require_bound_identity_locked(require_active_front=True)
        identity = snapshot.identity
        if (
            identity.broker_id != self._bound_broker_id
            or identity.investor_id != self._bound_user_id
            or (require_user_id and snapshot.user_id != self._bound_user_id)
            or (
                not require_user_id and snapshot.user_id and snapshot.user_id != self._bound_user_id
            )
        ):
            self._revoke_execution_gate_locked("ctp_execution_gate_native_field_identity_mismatch")
            raise CtpExecutionGateError("ctp_execution_gate_native_field_identity_mismatch")

    def _invoke_public_api_request(
        self,
        name: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        """Resolve a cached public Req* callable at invocation time."""

        with self._query_state_lock:
            if self._callback_ingress is not None:
                raise CtpExecutionGateError("ctp_callback_ingress_typed_request_required")
            is_read_query = name.startswith(("ReqQry", "ReqQuery"))
            if not is_read_query:
                # Never expose native request writes through the public API
                # view.  A caller could otherwise cache ``ReqOrderInsert``
                # before the SDK installs its capability, then bypass the
                # typed final-gate check entirely.  Authentication/login
                # requests are internal lifecycle operations for the same
                # reason.
                raise CtpExecutionGateError("ctp_execution_gate_native_write_blocked")
            if self._execution_gate_capability is not None:
                # Managed callers must use the typed query methods so request
                # IDs, generation fencing and the one-query-at-a-time lock
                # cannot be bypassed through a cached native Req* handle.
                raise CtpExecutionGateError("ctp_execution_gate_raw_request_blocked")
            api = self._api
            if api is None:
                raise CtpExecutionGateError("ctp_execution_gate_native_api_unavailable")
            target = getattr(api, name)
        return target(*args, **kwargs)

    def _get_public_api_attribute(self, name: str) -> Any:
        """Resolve a non-request native attribute without storing it in the view."""

        with self._query_state_lock:
            api = self._api
            if api is None:
                raise AttributeError(name)
            return getattr(api, name)

    def _invoke_public_api_callable(
        self,
        name: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        """Fence cached non-request native callables after gate installation."""

        if name not in _CTP_PUBLIC_NATIVE_READ_CALLS:
            # This guard applies before a managed capability is installed as
            # well.  Otherwise a caller could cache/use RegisterFront, Init
            # or Release on an unmanaged API, then promote that altered native
            # session into a managed execution session later.
            raise CtpExecutionGateError("ctp_execution_gate_native_lifecycle_blocked")
        with self._query_state_lock:
            api = self._api
            if api is None:
                raise CtpExecutionGateError("ctp_execution_gate_native_api_unavailable")
            target = getattr(api, name)
            if not callable(target):
                raise TypeError(f"native API attribute {name!r} is not callable")
        return target(*args, **kwargs)
