"""CTP-owned registered-simulation native order gate and callback UNKNOWN latch.

This module is the SDK home for the CTP-specific gate/session and callback
ambiguity behavior formerly hosted by Backtrader's ``RegisteredSimWrapper``.
It uses the exact ``TraderClient`` gate as the authority; local configuration,
session projections, and callback facts can only narrow admission.  It does
not allocate an OrderRef, issue an order reservation, or replace the durable
managed execution owner used by the unified facade.

One old recovery responsibility is intentionally not reproduced here yet:
the former Store retires its native UNKNOWN only after its durable Journal,
fresh complete query, exact terminal projection, and Broker event queue agree.
The SDK currently has no typed authority that verifies that full legacy proof.
The UNKNOWN remains sticky; a QueryFacade lease or caller boolean cannot clear
it. The Store-side proof path must be migrated as a typed SDK verifier before
this authority can safely retire the record. The legacy ``InvestUnitID`` route
helper also has no CTP SDK contract yet; native route writes must stay
unsupported until that exact mapping is defined in the SDK.

The registered-simulation gate is deliberately distinct from the managed
callback-ingress lease path.  For that path, the execution owner must retain
its exact Store claim and call ``TraderClient.acquire_managed_native_call_lease``
before invoking a native request.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

from .managed_order_authority_callbacks import _CtpRegisteredSimCallbackMixin
from .managed_order_authority_models import (
    _CALLBACK_UNKNOWN_LIMIT,
    CtpNativeDispatchEvidence,
    CtpNativeOrderAuthorityError,
    CtpNativeSessionIdentity,
    _bounded_reason,
    _canonical_bound_method,
    _canonical_trader_client_type,
    _CtpNativeDispatchTicket,
    _exact_hash,
    _exact_text,
    _has_explicit_keyword,
    _normalize_dispatch_identity,
    _public_gate_projection,
    _registered_sim_cancel_target_type,
)
from .managed_order_authority_models import (
    CtpCallbackUnknownFacts as CtpCallbackUnknownFacts,
)


class CtpRegisteredSimNativeAuthority(_CtpRegisteredSimCallbackMixin):
    """Own a direct registered-simulation gate for one exact CTP client.

    ``allow_writes`` is only the constructor-time local switch inherited from
    the former Store adapter.  It never arms the native gate.  An arm still
    requires the SDK's registered-simulation admission, exact front/session,
    one-shot native capability, and fresh gate revalidation on every call.
    """

    def __init__(
        self,
        client: Any,
        *,
        allow_writes: bool = False,
        history_limit: int = 64,
        callback_unknown_limit: int = _CALLBACK_UNKNOWN_LIMIT,
        terminal_order_limit: int = 512,
        cancel_target_limit: int = 8,
    ) -> None:
        trader_type = _canonical_trader_client_type()
        if trader_type is None or type(client) is not trader_type:
            raise CtpNativeOrderAuthorityError("ctp_native_client_unavailable")
        if type(allow_writes) is not bool:
            raise TypeError("allow_writes must be bool")
        if type(history_limit) is not int or history_limit <= 0:
            raise ValueError("history_limit must be a positive int")
        if type(callback_unknown_limit) is not int or callback_unknown_limit <= 0:
            raise ValueError("callback_unknown_limit must be a positive int")
        if type(terminal_order_limit) is not int or terminal_order_limit <= 0:
            raise ValueError("terminal_order_limit must be a positive int")
        if type(cancel_target_limit) is not int or cancel_target_limit <= 0:
            raise ValueError("cancel_target_limit must be a positive int")

        self._client = client
        self._allow_writes = allow_writes
        self._lock = threading.RLock()
        self._observation_lock = threading.Lock()
        self._capability: object | None = None
        self._gate_state: Mapping[str, Any] | None = None
        self._armed_key: tuple[str, str] | None = None
        self._expected_session: CtpNativeSessionIdentity | None = None
        self._frozen = False
        self._freeze_reason = ""
        self._arm_templates: Mapping[tuple[str, str], Mapping[str, str]] = MappingProxyType({})
        self._arm_templates_configured = False
        self._arm_history: list[dict[str, Any]] = []
        self._history_limit = history_limit
        self._dispatch_history: list[CtpNativeDispatchEvidence] = []
        self._dispatch_sequence = 0
        self._unknown_dispatch: CtpNativeDispatchEvidence | None = None
        self._active_dispatch_tickets: dict[int, _CtpNativeDispatchTicket] = {}
        self._order_state: OrderedDict[str, str] = OrderedDict()
        self._terminal_order_limit = terminal_order_limit
        self._known_order_refs: OrderedDict[str, None] = OrderedDict()
        self._known_order_ref_limit = max(1_024, history_limit * 8)
        self._dispatching_order_refs: set[str] = set()
        self._cancel_target_limit = cancel_target_limit
        self._cancel_target_issuer: Any = None
        self._cancel_target_seal: Any = None
        self._cancel_targets: dict[int, Any] = {}
        self._active_cancel_target_id: int | None = None
        self._callback_unknown_orders: OrderedDict[str | None, None] = OrderedDict()
        self._callback_unknown_limit = callback_unknown_limit
        self._callback_unknown_overflow = False
        self._callback_unknown_identity_incomplete = False
        self._callback_unknown_missing_order_ref = False
        self._callback_unknown_projection = CtpCallbackUnknownFacts(
            (), 0, False, False, False, False
        )
        self._last_arm_snapshot: Mapping[str, Any] | None = None

    def is_bound_to_client(self, client: Any) -> bool:
        """Return whether this authority owns the exact canonical client.

        SDK composition uses this identity check when attaching the
        simulation-only authority to a selected provider. Matching session
        fields are insufficient: two distinct TraderClient objects can report
        the same front/session values.
        """

        trader_type = _canonical_trader_client_type()
        return trader_type is not None and type(client) is trader_type and self._client is client

    @property
    def allow_writes(self) -> bool:
        """Return the immutable local switch; this is not an authorization."""

        return self._allow_writes

    @staticmethod
    def capture_session(client: Any) -> CtpNativeSessionIdentity:
        """Read a detached session identity through the canonical SDK getter."""

        trader_type = _canonical_trader_client_type()
        if trader_type is None or type(client) is not trader_type:
            raise CtpNativeOrderAuthorityError("ctp_native_client_unavailable")
        getter = getattr(client, "get_session_state", None)
        if getattr(getter, "__func__", None) is not getattr(trader_type, "get_session_state", None):
            raise CtpNativeOrderAuthorityError("ctp_native_session_getter_unavailable")
        lock = getattr(client, "_query_state_lock", None)
        if lock is None:
            raise CtpNativeOrderAuthorityError("ctp_native_session_lock_unavailable")
        try:
            with lock:
                state = getter()
        except BaseException as exc:
            if not isinstance(exc, Exception):
                raise
            raise CtpNativeOrderAuthorityError("ctp_native_session_unobserved") from None
        if not isinstance(state, Mapping):
            raise CtpNativeOrderAuthorityError("ctp_native_session_unobserved")
        front_id = state.get("front_id")
        session_id = state.get("session_id")
        if front_id in (None, 0) and session_id in (None, 0):
            front_id = session_id = None
        elif type(front_id) is not int or type(session_id) is not int:
            raise CtpNativeOrderAuthorityError("ctp_native_session_ids_invalid")
        try:
            return CtpNativeSessionIdentity(
                account_fingerprint=state.get("account_fingerprint"),
                connection_generation=state.get("connection_generation"),
                trading_day=state.get("trading_day"),
                read_only_ready=state.get("read_only_ready"),
                trading_ready=state.get("trading_ready"),
                front_id=front_id,
                session_id=session_id,
            )
        except CtpNativeOrderAuthorityError:
            raise

    @contextlib.contextmanager
    def expected_session_scope(
        self, expected: CtpNativeSessionIdentity
    ) -> Iterator[CtpNativeSessionIdentity]:
        """Hold this authority lock while work is bound to one live session."""

        if type(expected) is not CtpNativeSessionIdentity:
            raise CtpNativeOrderAuthorityError("ctp_native_expected_session_untyped")
        with self._lock:
            current = self._current_session()
            self._require_session_match(current, expected, require_trading_ready=True)
            prior = self._expected_session
            if prior is not None and prior != expected:
                raise CtpNativeOrderAuthorityError("ctp_native_nested_session_conflict")
            self._expected_session = expected
            try:
                yield expected
            finally:
                self._expected_session = prior

    def configure_arm_templates(self, templates: Mapping[Any, Any]) -> None:
        """Seal an exact instrument/exchange allowlist for this authority."""

        if not isinstance(templates, Mapping):
            raise ValueError("arm templates must be a mapping")
        prepared: dict[tuple[str, str], Mapping[str, str]] = {}
        for raw_key, raw_value in templates.items():
            if not isinstance(raw_key, tuple) or len(raw_key) != 2:
                raise ValueError("each arm-template key must be an instrument/exchange pair")
            if not isinstance(raw_value, Mapping):
                raise ValueError("each arm template must be a mapping")
            instrument = _exact_text(raw_key[0], "InstrumentID")
            exchange = _exact_text(raw_key[1], "ExchangeID")
            template = {
                "md_front": _exact_text(raw_value.get("md_front"), "md_front"),
                "strategy_identity_sha256": _exact_hash(
                    raw_value.get("strategy_identity_sha256"), "strategy_identity_sha256"
                ),
                "execution_cycle_id": _exact_text(
                    raw_value.get("execution_cycle_id"), "execution_cycle_id"
                ),
                "preflight_sha256": _exact_hash(
                    raw_value.get("preflight_sha256"), "preflight_sha256"
                ),
            }
            prepared[(instrument, exchange)] = MappingProxyType(template)
        immutable = MappingProxyType(prepared)
        with self._lock:
            self._require_armable()
            if self._arm_templates_configured:
                if dict(self._arm_templates) != prepared:
                    raise CtpNativeOrderAuthorityError("ctp_native_arm_templates_immutable")
                return
            if self._capability is not None:
                raise CtpNativeOrderAuthorityError("ctp_native_disarm_before_template_change")
            self._arm_templates = immutable
            self._arm_templates_configured = True

    def arm_registered_sim_execution(
        self,
        instrument_id: str,
        exchange_id: str = "",
        md_front: str = "",
        *,
        strategy_identity_sha256: str,
        execution_cycle_id: str,
        preflight_sha256: str,
    ) -> Mapping[str, Any]:
        """Obtain and verify the SDK's one-instrument simulation capability."""

        instrument_id = _exact_text(instrument_id, "InstrumentID")
        exchange_id = _exact_text(exchange_id, "ExchangeID")
        md_front = _exact_text(md_front, "md_front")
        strategy_identity_sha256 = _exact_hash(strategy_identity_sha256, "strategy_identity_sha256")
        execution_cycle_id = _exact_text(execution_cycle_id, "execution_cycle_id")
        preflight_sha256 = _exact_hash(preflight_sha256, "preflight_sha256")
        key = (instrument_id, exchange_id)

        with self._lock:
            self._require_armable()
            if self._capability is not None:
                raise CtpNativeOrderAuthorityError("ctp_native_disarm_before_rearm")
            current = self._current_session()
            expected = self._expected_session
            self._require_session_match(current, expected, require_trading_ready=True)
            arm = _canonical_bound_method(self._client, "arm_execution_for_registered_sim")
            if arm is None:
                raise CtpNativeOrderAuthorityError("ctp_native_sim_admission_unavailable")
            try:
                admitted = arm(
                    instrument_id=instrument_id,
                    exchange_id=exchange_id,
                    md_front=md_front,
                    strategy_identity_sha256=strategy_identity_sha256,
                    execution_cycle_id=execution_cycle_id,
                    preflight_sha256=preflight_sha256,
                )
            except BaseException as exc:
                self._freeze("native_admission_outcome_unknown")
                if not isinstance(exc, Exception):
                    raise
                raise CtpNativeOrderAuthorityError("ctp_native_sim_admission_failed") from None
            if not isinstance(admitted, tuple) or len(admitted) != 2 or admitted[0] is None:
                self._freeze("native_admission_result_unobserved")
                raise CtpNativeOrderAuthorityError("ctp_native_sim_admission_unobserved")
            capability, admitted_state = admitted
            self._capability = capability
            self._armed_key = key
            try:
                admitted_snapshot = self._gate_snapshot(admitted_state, key)
                if admitted_snapshot is None or not self._gate_matches_session(
                    admitted_snapshot, current
                ):
                    raise CtpNativeOrderAuthorityError("ctp_native_sim_admission_state_invalid")
                observed = self._read_gate_state()
                current_snapshot = self._gate_snapshot(observed, key)
                if current_snapshot != admitted_snapshot:
                    raise CtpNativeOrderAuthorityError("ctp_native_sim_admission_changed")
                after = self._current_session()
                self._require_session_match(after, current, require_trading_ready=True)
                self._gate_state = MappingProxyType(dict(observed))
                self._last_arm_snapshot = MappingProxyType(dict(admitted_snapshot))
                self._append_arm_history(instrument_id, exchange_id)
                return MappingProxyType(
                    {
                        "armed": True,
                        "instrument": instrument_id,
                        "exchange_id": exchange_id,
                        "state": MappingProxyType(dict(admitted_snapshot)),
                    }
                )
            except BaseException:
                self._freeze("native_admission_verification_failed")
                try:
                    self._disarm_locked("native_admission_verification_failed")
                except BaseException:
                    pass
                raise

    def ensure_registered_sim_arm_for(
        self, instrument_id: str, exchange_id: str
    ) -> Mapping[str, Any]:
        """Keep or switch the single armed route using sealed templates."""

        instrument_id = _exact_text(instrument_id, "InstrumentID")
        exchange_id = _exact_text(exchange_id, "ExchangeID")
        key = (instrument_id, exchange_id)
        with self._lock:
            self._require_armable()
            current = self._current_session()
            self._require_session_match(current, self._expected_session, require_trading_ready=True)
            template = self._arm_templates.get(key)
            if self._arm_templates_configured and template is None:
                raise CtpNativeOrderAuthorityError("ctp_native_arm_template_missing")
            if self._current_grant_matches(key):
                return MappingProxyType(
                    {"armed": True, "instrument": instrument_id, "switched": False}
                )
            observed = self._read_gate_state()
            if not isinstance(observed, Mapping):
                raise CtpNativeOrderAuthorityError("ctp_native_gate_state_unobserved")
            armed = observed.get("armed")
            switched = False
            if armed is True:
                if self._capability is None:
                    raise CtpNativeOrderAuthorityError("ctp_native_gate_has_unowned_grant")
                if not self._current_grant_matches(self._armed_key):
                    raise CtpNativeOrderAuthorityError("ctp_native_gate_grant_stale")
                switched = self._armed_key != key
                self._disarm_locked("registered_sim_instrument_switch")
            elif armed is False:
                switched = self._armed_key is not None
                self._capability = None
                self._armed_key = None
                self._gate_state = None
            else:
                raise CtpNativeOrderAuthorityError("ctp_native_gate_state_malformed")
            if template is None:
                raise CtpNativeOrderAuthorityError("ctp_native_arm_template_unconfigured")
            result = self.arm_registered_sim_execution(
                instrument_id,
                exchange_id,
                template["md_front"],
                strategy_identity_sha256=template["strategy_identity_sha256"],
                execution_cycle_id=template["execution_cycle_id"],
                preflight_sha256=template["preflight_sha256"],
            )
            return MappingProxyType({**dict(result), "switched": switched})

    def disarm_registered_sim_execution(
        self, reason: str = "registered_sim_disarmed"
    ) -> Mapping[str, Any]:
        """Revoke the exact local capability and return detached SDK state."""

        reason = _bounded_reason(reason)
        with self._lock:
            return MappingProxyType(self._disarm_locked(reason))

    def freeze_registered_sim_execution(self, reason: str) -> Mapping[str, Any]:
        """Freeze this authority and attempt one SDK-native gate revocation."""

        reason = _bounded_reason(reason)
        with self._lock:
            self._freeze(reason)
            result = self._disarm_locked(reason)
            return MappingProxyType(
                {"frozen": True, "reason": self._freeze_reason, "native": result["native"]}
            )

    def require_write(self, instrument_id: str, exchange_id: str) -> None:
        """Revalidate session, gate, sticky UNKNOWN, and the exact CTP route."""

        instrument_id = _exact_text(instrument_id, "InstrumentID")
        exchange_id = _exact_text(exchange_id, "ExchangeID")
        key = (instrument_id, exchange_id)
        with self._lock:
            self._require_armable()
            if self.callback_unknown_facts().unresolved:
                raise CtpNativeOrderAuthorityError("ctp_native_callback_unknown_unresolved")
            expected = self._expected_session
            current = self._current_session()
            self._require_session_match(current, expected, require_trading_ready=True)
            if not self._current_grant_matches(key):
                raise CtpNativeOrderAuthorityError("ctp_native_gate_grant_mismatch")
            require_write = _canonical_bound_method(self._client, "require_execution_write")
            if require_write is None or self._capability is None:
                raise CtpNativeOrderAuthorityError("ctp_native_write_gate_unavailable")
            try:
                require_write(self._capability, instrument_id, exchange_id)
            except BaseException as exc:
                if not isinstance(exc, Exception):
                    self._freeze_after_interruption("native_write_admission_interrupted")
                    raise
                raise CtpNativeOrderAuthorityError("ctp_native_write_rejected") from None
            after = self._current_session()
            self._require_session_match(after, current, require_trading_ready=True)
            if not self._current_grant_matches(key):
                self._freeze_after_interruption("native_gate_changed_during_admission")
                raise CtpNativeOrderAuthorityError("ctp_native_gate_changed_during_admission")

    @contextlib.contextmanager
    def native_write_scope(
        self,
        instrument_id: str,
        exchange_id: str,
        *,
        order_ref: str | None = None,
        operation: str | None = None,
        request_id: int | None = None,
        dispatch_identity: Mapping[str, Any] | None = None,
        cancel_target: Any = None,
    ) -> Iterator[_CtpNativeDispatchTicket | None]:
        """Serialize one admitted native write with callback UNKNOWN publication.

        The caller must verify its durable managed claim and explicit SDK
        authorization before entering. This scope supplies the CTP-local
        session/gate boundary and never upgrades a facade authorization.

        ``operation``, ``request_id``, and a detached ``dispatch_identity``
        are mandatory. The yielded one-use ticket must
        record the exact native return with ``record_native_return``. Leaving
        without that observation, or raising after entering the native call,
        records UNKNOWN and revokes the local gate. A canonical SDK cancel
        gate rejection can be marked pre-dispatch only through the ticket's
        typed evidence check. No SWIG field object is retained or inspected.

        ``cancel_target`` is optional for legacy direct cancels. If supplied,
        it must have been registered by this authority after the Store has
        completed its durable owner/query checks; the exact detached native
        Action identity is checked again here and the registration is consumed
        on exit.
        """

        instrument_id = _exact_text(instrument_id, "InstrumentID")
        exchange_id = _exact_text(exchange_id, "ExchangeID")
        state_ref = _exact_text(order_ref, "OrderRef") if order_ref is not None else ""
        with self._lock:
            if operation is None:
                raise CtpNativeOrderAuthorityError("ctp_native_dispatch_identity_required")
            self.require_write(instrument_id, exchange_id)
            ticket: _CtpNativeDispatchTicket | None = None
            target_id: int | None = None
            if operation is not None:
                identity = _normalize_dispatch_identity(
                    dispatch_identity,
                    operation=operation,
                    request_id=request_id,
                    instrument_id=instrument_id,
                    exchange_id=exchange_id,
                    order_ref=state_ref or None,
                )
                if cancel_target is not None:
                    if operation != "cancel":
                        raise CtpNativeOrderAuthorityError(
                            "ctp_native_cancel_target_operation_mismatch"
                        )
                    target_id = self._claim_cancel_target_locked(
                        cancel_target,
                        identity,
                        instrument_id=instrument_id,
                        exchange_id=exchange_id,
                        request_id=request_id,
                    )
                elif operation == "cancel" and self._active_cancel_target_id is not None:
                    raise CtpNativeOrderAuthorityError("ctp_native_cancel_target_dispatch_conflict")
                state_ref = (
                    state_ref or identity["order_ref"] or f"UNKNOWN-{operation}-{request_id}"
                )
            with self._observation_lock:
                if self._callback_unknown_projection.unresolved:
                    if target_id is not None:
                        self._discard_cancel_target_locked(target_id, cancel_target)
                    raise CtpNativeOrderAuthorityError("ctp_native_callback_unknown_unresolved")
                if state_ref and state_ref in self._dispatching_order_refs:
                    if target_id is not None:
                        self._discard_cancel_target_locked(target_id, cancel_target)
                    raise CtpNativeOrderAuthorityError("ctp_native_order_dispatch_reused")
                if state_ref:
                    self._dispatching_order_refs.add(state_ref)
            if operation is not None:
                self._dispatch_sequence += 1
                ticket = _CtpNativeDispatchTicket(
                    self, identity, state_ref, self._dispatch_sequence
                )
                self._active_dispatch_tickets[id(ticket)] = ticket
            try:
                yield ticket
            except BaseException as exc:
                if ticket is not None and not ticket._finished:
                    if not ticket.record_pre_dispatch_rejection(exc):
                        ticket._finished = True
                        evidence = self._finish_dispatch_ticket(
                            ticket, error_type=type(exc).__name__
                        )
                        if isinstance(exc, Exception):
                            raise CtpNativeOrderAuthorityError(
                                "ctp_native_dispatch_outcome_unknown", evidence=evidence
                            ) from None
                raise
            else:
                if ticket is not None and not ticket._finished:
                    ticket._finished = True
                    evidence = self._finish_dispatch_ticket(
                        ticket, error_type="native_return_unobserved"
                    )
                    raise CtpNativeOrderAuthorityError(
                        "ctp_native_dispatch_outcome_unknown", evidence=evidence
                    )
            finally:
                if ticket is not None:
                    self._active_dispatch_tickets.pop(id(ticket), None)
                if state_ref:
                    with self._observation_lock:
                        self._dispatching_order_refs.discard(state_ref)
                if target_id is not None:
                    self._discard_cancel_target_locked(target_id, cancel_target)

    @contextlib.contextmanager
    def native_cancel_scope(
        self,
        target: Any,
        field_identity: Mapping[str, Any],
        *,
        request_id: int,
    ) -> Iterator[_CtpNativeDispatchTicket]:
        """Admit one exact one-shot Action against a registered current target.

        ``field_identity`` is a detached scalar projection of the native Action
        fields. It must be captured by the CTP writer before this call; passing
        a SWIG object is intentionally unsupported.
        """

        if not isinstance(field_identity, Mapping):
            raise CtpNativeOrderAuthorityError("ctp_native_cancel_field_identity_untyped")
        instrument_id = _exact_text(field_identity.get("instrument_id"), "InstrumentID")
        exchange_id = _exact_text(field_identity.get("exchange_id"), "ExchangeID")
        order_ref = _exact_text(field_identity.get("order_ref"), "OrderRef")
        with self.native_write_scope(
            instrument_id,
            exchange_id,
            order_ref=order_ref,
            operation="cancel",
            request_id=request_id,
            dispatch_identity=field_identity,
            cancel_target=target,
        ) as ticket:
            if ticket is None:
                raise CtpNativeOrderAuthorityError("ctp_native_cancel_dispatch_ticket_missing")
            yield ticket

    def bind_cancel_target_issuer(self, issuer: Any, seal: Any) -> None:
        """Bind the one exact Store issuer/seal used for validated target handoff.

        This binds object identity only. The Store remains responsible for
        proving the durable cancel owner and current complete query before it
        registers a target; this CTP authority rechecks exact CTP identity,
        current session/gate, freshness, and one-shot use at the native edge.
        """

        if issuer is None or seal is None:
            raise CtpNativeOrderAuthorityError("ctp_native_cancel_issuer_invalid")
        with self._lock:
            if self._frozen:
                raise CtpNativeOrderAuthorityError("ctp_native_gate_frozen")
            if self._cancel_target_issuer is not None:
                if self._cancel_target_issuer is issuer and self._cancel_target_seal is seal:
                    return
                raise CtpNativeOrderAuthorityError("ctp_native_cancel_issuer_immutable")
            self._cancel_target_issuer = issuer
            self._cancel_target_seal = seal

    def register_cancel_target(self, target: Any) -> None:
        """Register one exact Store-issued CTP target for a single native Action."""

        target_type = _registered_sim_cancel_target_type()
        if target_type is None or type(target) is not target_type:
            raise CtpNativeOrderAuthorityError("ctp_native_cancel_target_untyped")
        with self._lock:
            if self._cancel_target_issuer is None or self._cancel_target_seal is None:
                raise CtpNativeOrderAuthorityError("ctp_native_cancel_issuer_unbound")
            if (
                target._issuer is not self._cancel_target_issuer
                or target._seal is not self._cancel_target_seal
            ):
                raise CtpNativeOrderAuthorityError("ctp_native_cancel_target_issuer_mismatch")
            if time.monotonic() >= target.source_expires_monotonic:
                raise CtpNativeOrderAuthorityError("ctp_native_cancel_target_expired")
            expected = self._expected_session
            current = self._current_session()
            self._require_session_match(current, expected, require_trading_ready=True)
            if expected is None or not self._cancel_target_session_matches(target, expected):
                raise CtpNativeOrderAuthorityError("ctp_native_cancel_target_session_mismatch")
            key = (target.instrument_id, target.exchange_id)
            if not self._current_grant_matches(key):
                raise CtpNativeOrderAuthorityError("ctp_native_cancel_target_route_unarmed")
            if id(target) in self._cancel_targets:
                raise CtpNativeOrderAuthorityError("ctp_native_cancel_target_reused")
            if len(self._cancel_targets) >= self._cancel_target_limit:
                raise CtpNativeOrderAuthorityError("ctp_native_cancel_target_capacity_exceeded")
            self._cancel_targets[id(target)] = target

    def discard_cancel_target(self, target: Any) -> None:
        """Discard an unused exact target after pre-dispatch cleanup."""

        with self._lock:
            target_id = id(target)
            if self._cancel_targets.get(target_id) is target:
                self._cancel_targets.pop(target_id, None)

    def dispatch_history(self) -> tuple[CtpNativeDispatchEvidence, ...]:
        """Return bounded immutable call-boundary evidence."""

        with self._lock:
            return tuple(self._dispatch_history)

    def unknown_dispatch(self) -> CtpNativeDispatchEvidence | None:
        """Return the sticky native UNKNOWN, if one has been observed."""

        with self._lock:
            return self._unknown_dispatch

    def execution_facts(self) -> Mapping[str, Any]:
        """Return a detached local order/gate projection without credentials."""

        with self._lock:
            with self._observation_lock:
                dispatching = tuple(sorted(self._dispatching_order_refs))
                callback_unknown = self._callback_unknown_projection
            unknown_ids = tuple(
                key for key, state in self._order_state.items() if state == "unknown"
            )
            active_ids = tuple(key for key, state in self._order_state.items() if state == "active")
            terminal_ids = tuple(
                key for key, state in self._order_state.items() if state == "terminal"
            )
            return MappingProxyType(
                {
                    "observed": True,
                    "unknown_order_ids": unknown_ids,
                    "active_order_ids": active_ids,
                    "terminal_order_ids": terminal_ids,
                    "dispatching_order_ids": dispatching,
                    "unknown_dispatch": self._unknown_dispatch,
                    "frozen": self._frozen,
                    "armed_route": self._armed_key,
                    "callback_unknown": callback_unknown,
                }
            )

    def order_capacity_facts(self) -> Mapping[str, Any]:
        """Return count-only order capacity facts without blocking callbacks."""

        schema = "bt_api_ctp.registered_sim_order_capacity.v1"
        if not self._lock.acquire(blocking=False):
            return MappingProxyType(
                {"schema": schema, "status": "UNAVAILABLE", "reason_code": "state_lock_busy"}
            )
        try:
            if not self._observation_lock.acquire(blocking=False):
                return MappingProxyType(
                    {
                        "schema": schema,
                        "status": "UNAVAILABLE",
                        "reason_code": "observation_lock_busy",
                    }
                )
            try:
                state = self._order_state
                dispatching = self._dispatching_order_refs
                terminal_limit = self._terminal_order_limit
                if not isinstance(state, OrderedDict):
                    return MappingProxyType(
                        {
                            "schema": schema,
                            "status": "UNAVAILABLE",
                            "reason_code": "order_state_unavailable",
                        }
                    )
                if type(dispatching) is not set:
                    return MappingProxyType(
                        {
                            "schema": schema,
                            "status": "UNAVAILABLE",
                            "reason_code": "dispatch_state_unavailable",
                        }
                    )
                if dispatching:
                    return MappingProxyType(
                        {
                            "schema": schema,
                            "status": "UNAVAILABLE",
                            "reason_code": "native_dispatch_in_progress",
                            "dispatching_order_count": len(dispatching),
                        }
                    )
                if type(terminal_limit) is not int or terminal_limit <= 0:
                    return MappingProxyType(
                        {
                            "schema": schema,
                            "status": "UNAVAILABLE",
                            "reason_code": "terminal_limit_unavailable",
                        }
                    )
                if len(state) > 100_000:
                    return MappingProxyType(
                        {
                            "schema": schema,
                            "status": "UNAVAILABLE",
                            "reason_code": "order_state_scan_bound_exceeded",
                        }
                    )
                counts = {"active": 0, "unknown": 0, "terminal": 0}
                for order_state in state.values():
                    if order_state not in counts:
                        return MappingProxyType(
                            {
                                "schema": schema,
                                "status": "UNAVAILABLE",
                                "reason_code": "unknown_order_state",
                            }
                        )
                    counts[order_state] += 1
                terminal_respected = counts["terminal"] <= terminal_limit
                return MappingProxyType(
                    {
                        "schema": schema,
                        "status": "OBSERVED" if terminal_respected else "UNSTABLE_OR_OVER_CAPACITY",
                        "active_order_count": counts["active"],
                        "unknown_order_count": counts["unknown"],
                        "terminal_order_count": counts["terminal"],
                        "dispatching_order_count": 0,
                        "active_unknown_limit": None,
                        "active_unknown_bounded": False,
                        "terminal_order_limit": terminal_limit,
                        "terminal_limit_respected": terminal_respected,
                    }
                )
            finally:
                self._observation_lock.release()
        finally:
            self._lock.release()

    def registered_sim_arm_history(self) -> tuple[Mapping[str, Any], ...]:
        """Compatibility-shaped bounded arm history for the CTP Store port."""

        with self._lock:
            return tuple(
                MappingProxyType(
                    {
                        "instrument": item["instrument"],
                        "exchange": item["exchange_id"],
                        "at_epoch": item["at_epoch"],
                    }
                )
                for item in self._arm_history
            )

    def registered_sim_dispatch_history(self) -> tuple[CtpNativeDispatchEvidence, ...]:
        """Compatibility name for the bounded CTP native-call history."""

        return self.dispatch_history()

    def registered_sim_execution_facts(self) -> Mapping[str, Any]:
        """Compatibility-shaped local projection used by the CTP Store port."""

        with self._lock:
            with self._observation_lock:
                dispatching = tuple(sorted(self._dispatching_order_refs))
                templates_configured = self._arm_templates_configured
                template_keys = tuple(self._arm_templates)
                callback_facts = self._callback_unknown_projection
            sdk_state: Mapping[str, Any] | None
            try:
                state = self._read_gate_state()
                sdk_state = _public_gate_projection(state) if isinstance(state, Mapping) else None
            except Exception:
                sdk_state = None
            grant_matches = (
                self._current_grant_matches(self._armed_key)
                if self._armed_key is not None
                else False
            )
            if dispatching:
                unknown_ids = active_ids = terminal_ids = None
            else:
                unknown_ids = [
                    key for key, value in self._order_state.items() if value == "unknown"
                ]
                active_ids = [key for key, value in self._order_state.items() if value == "active"]
                terminal_ids = [
                    key for key, value in self._order_state.items() if value == "terminal"
                ]
            return MappingProxyType(
                {
                    "observed": True,
                    "unknown_ids": unknown_ids,
                    "active_order_ids": active_ids,
                    "dispatching_order_ids": list(dispatching),
                    "terminal_order_ids": terminal_ids,
                    "frozen": None if dispatching else self._frozen,
                    "armed_key": None if dispatching else self._armed_key,
                    "current_grant_matches_sdk": None if dispatching else grant_matches,
                    "sdk_gate_projection": None if dispatching else sdk_state,
                    "arm_templates_configured": templates_configured,
                    "arm_template_keys": template_keys,
                    "callback_unknown_order_ids": (
                        list(callback_facts.order_refs)
                        if callback_facts.order_refs is not None
                        else None
                    ),
                    "callback_unknown_order_count": callback_facts.order_count,
                    "callback_unknown_unresolved": callback_facts.unresolved,
                    "callback_unknown_identity_incomplete": callback_facts.identity_incomplete,
                    "callback_unknown_overflow": callback_facts.overflow,
                }
            )

    def registered_sim_order_capacity_facts(self) -> Mapping[str, Any]:
        """Compatibility name for the count-only capacity projection."""

        return self.order_capacity_facts()

    def _finish_dispatch_ticket(
        self,
        ticket: _CtpNativeDispatchTicket,
        *,
        native_return_code: int | None = None,
        error_type: str | None = None,
    ) -> CtpNativeDispatchEvidence:
        if self._active_dispatch_tickets.get(id(ticket)) is not ticket:
            raise CtpNativeOrderAuthorityError("ctp_native_dispatch_ticket_not_active")
        identity = ticket._identity
        known = type(native_return_code) is int and native_return_code == 0 and error_type is None
        status = "KNOWN" if known else "UNKNOWN"
        evidence = CtpNativeDispatchEvidence(
            sequence=ticket._sequence,
            operation=identity["operation"],
            status=status,
            request_id=identity["request_id"],
            instrument_id=identity["instrument_id"],
            exchange_id=identity["exchange_id"],
            order_ref=identity["order_ref"],
            order_sys_id=identity["order_sys_id"],
            front_id=identity["front_id"],
            session_id=identity["session_id"],
            broker_id=identity["broker_id"],
            investor_id=identity["investor_id"],
            user_id=identity["user_id"],
            native_return_code=native_return_code,
            error_type=_bounded_reason(error_type) if error_type is not None else None,
            observed_at_utc=datetime.now(UTC).isoformat(),
        )
        self._dispatch_history.append(evidence)
        del self._dispatch_history[: -self._history_limit]
        if known:
            if identity["operation"] == "insert" and identity["order_ref"]:
                self._remember_order_state(identity["order_ref"], "active")
                self.track_order_ref(identity["order_ref"])
            return evidence

        self._unknown_dispatch = evidence
        self._remember_order_state(ticket._key, "unknown")
        self._freeze("native_{}_outcome_unknown".format(identity["operation"]))
        if self._capability is not None:
            try:
                self._disarm_locked(self._freeze_reason)
            except BaseException:
                # The local token is already discarded; uncertain native
                # revocation remains reflected by the frozen gate state.
                pass
        return evidence

    def _finish_pre_dispatch_ticket(self, ticket: _CtpNativeDispatchTicket) -> None:
        if self._active_dispatch_tickets.get(id(ticket)) is not ticket:
            raise CtpNativeOrderAuthorityError("ctp_native_dispatch_ticket_not_active")

    def _is_verified_pre_dispatch_rejection(
        self, ticket: _CtpNativeDispatchTicket, error: BaseException
    ) -> bool:
        identity = ticket._identity
        if identity["operation"] != "cancel":
            return False
        module_name = type(error).__module__
        if module_name != "bt_api_ctp.ctp.client":
            return False
        import sys

        sdk_module = sys.modules.get(module_name)
        gate_error = getattr(sdk_module, "CtpExecutionGateError", None) if sdk_module else None
        if (
            not isinstance(gate_error, type)
            or gate_error.__module__ != module_name
            or gate_error not in type(error).__mro__
            or not self._cancel_deadline_contract()
        ):
            return False
        getter = _canonical_bound_method(self._client, "get_order_action_evidence")
        if getter is None:
            return False
        try:
            evidence = getter(
                identity["request_id"],
                order_action_ref=identity["order_action_ref"],
            )
        except BaseException:
            return False
        return evidence is None

    def _cancel_deadline_contract(self) -> bool:
        submit = _canonical_bound_method(self._client, "submit_order_action")
        invoke = _canonical_bound_method(self._client, "_invoke_session_native_request")
        if submit is None or invoke is None:
            return False
        return _has_explicit_keyword(submit, "deadline_monotonic") and all(
            _has_explicit_keyword(invoke, name)
            for name in ("deadline_monotonic", "dispatch_outcome")
        )

    @staticmethod
    def _cancel_target_session_matches(target: Any, expected: CtpNativeSessionIdentity) -> bool:
        return all(
            getattr(target, target_name, None) == getattr(expected, session_name)
            for target_name, session_name in (
                ("account_fingerprint", "account_fingerprint"),
                ("connection_generation", "connection_generation"),
                ("trading_day", "trading_day"),
                ("front_id", "front_id"),
                ("session_id", "session_id"),
            )
        )

    def _claim_cancel_target_locked(
        self,
        target: Any,
        identity: Mapping[str, Any],
        *,
        instrument_id: str,
        exchange_id: str,
        request_id: int | None,
    ) -> int:
        target_type = _registered_sim_cancel_target_type()
        target_id = id(target)
        if (
            target_type is None
            or type(target) is not target_type
            or self._cancel_targets.get(target_id) is not target
            or self._active_cancel_target_id is not None
            or target._issuer is not self._cancel_target_issuer
            or target._seal is not self._cancel_target_seal
            or time.monotonic() >= target.source_expires_monotonic
            or not self._cancel_deadline_contract()
            or type(request_id) is not int
            or request_id <= 0
            or self._expected_session is None
            or not self._cancel_target_session_matches(target, self._expected_session)
            or target.instrument_id != instrument_id
            or target.exchange_id != exchange_id
            or not self._current_grant_matches((instrument_id, exchange_id))
        ):
            raise CtpNativeOrderAuthorityError("ctp_native_cancel_target_stale_or_unissued")
        expected_fields = {
            "order_ref": target.order_ref,
            "order_sys_id": target.order_sys_id,
            "instrument_id": target.instrument_id,
            "exchange_id": target.exchange_id,
            "front_id": target.front_id,
            "session_id": target.session_id,
            "broker_id": target.broker_id,
            "investor_id": target.investor_id,
            "order_action_ref": request_id,
            "action_flag": "0",
        }
        if any(identity.get(name) != value for name, value in expected_fields.items()):
            raise CtpNativeOrderAuthorityError("ctp_native_cancel_action_identity_mismatch")
        self._active_cancel_target_id = target_id
        return target_id

    def _discard_cancel_target_locked(self, target_id: int, target: Any) -> None:
        if self._cancel_targets.get(target_id) is target:
            self._cancel_targets.pop(target_id, None)
        if self._active_cancel_target_id == target_id:
            self._active_cancel_target_id = None


__all__ = [
    "CtpCallbackUnknownFacts",
    "CtpNativeDispatchEvidence",
    "CtpNativeOrderAuthorityError",
    "CtpNativeSessionIdentity",
    "CtpRegisteredSimNativeAuthority",
]
