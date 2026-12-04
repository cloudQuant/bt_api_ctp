"""Callback observation, evidence readback, and gate-state mixin for CTP managed order authority.

Split from ``managed_order_authority.py`` so callback UNKNOWN latching, native
evidence reads, and gate snapshot/freeze helpers stay in a focused module.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from .managed_order_authority_models import (
    _HASH_RE,
    _TRADING_DAY_RE,
    CtpCallbackUnknownFacts,
    CtpNativeOrderAuthorityError,
    CtpNativeSessionIdentity,
    _bounded_reason,
    _callback_positive_int,
    _callback_session_id,
    _callback_text,
    _canonical_bound_method,
    _canonical_trader_client_type,
    _exact_text,
    _native_evidence_account,
    _order_status_map,
    _terminal_order_statuses,
)


class _CtpRegisteredSimCallbackMixin:
    """Callback UNKNOWN latch, evidence inspection, and gate snapshot helpers."""

    def _remember_order_state(self, order_ref: str, state: str) -> None:
        if not order_ref:
            return
        current = self._order_state.get(order_ref)
        if current == "unknown" and state != "unknown":
            return
        if current == "terminal" and state == "active":
            return
        self._order_state[order_ref] = state
        self._order_state.move_to_end(order_ref)
        terminal = [key for key, value in self._order_state.items() if value == "terminal"]
        while len(terminal) > self._terminal_order_limit:
            self._order_state.pop(terminal.pop(0), None)

    def freeze_unknown_dispatch(self, reason: str = "native_dispatch_outcome_unknown") -> None:
        """Keep the native gate frozen after an ambiguous dispatch outcome."""

        self.freeze_registered_sim_execution(reason)

    def track_order_ref(self, order_ref: str) -> None:
        """Record a known native identity for callback session filtering only."""

        order_ref = _exact_text(order_ref, "OrderRef")
        with self._observation_lock:
            self._known_order_refs[order_ref] = None
            self._known_order_refs.move_to_end(order_ref)
            while len(self._known_order_refs) > self._known_order_ref_limit:
                self._known_order_refs.popitem(last=False)

    def remember_order_terminal(self, order_ref: str) -> None:
        """Retain an SDK-verified terminal callback status in the local projection."""

        order_ref = _exact_text(order_ref, "OrderRef")
        with self._lock:
            self._remember_order_state(order_ref, "terminal")

    def observe_order_callback(self, payload: Any) -> None:
        """Latch an in-scope UNKNOWN/invalid CTP ``OnRtnOrder`` status.

        The original payload is never retained. A positively identified
        callback from another front/session is ignored; missing or unreadable
        identity is retained as incomplete UNKNOWN evidence.
        """

        try:
            order_ref = _callback_text(payload, "OrderRef")
            status = _callback_text(payload, "OrderStatus").lower()
            front_id = _callback_positive_int(payload, "FrontID")
            session_id = _callback_session_id(payload)
            status_map = _order_status_map()
        except Exception:
            self._latch_callback_unknown(None, identity_incomplete=True)
            return
        if status != "a" and status in status_map:
            if not order_ref:
                return
            with self._observation_lock:
                order_is_known = order_ref in self._known_order_refs
                if order_is_known:
                    self._known_order_refs.move_to_end(order_ref)
            if not order_is_known:
                try:
                    current = self._current_session()
                except Exception:
                    return
                if (
                    front_id is not None
                    and session_id is not None
                    and current.front_id is not None
                    and current.session_id is not None
                    and (front_id != current.front_id or session_id != current.session_id)
                ):
                    return
            try:
                next_state = "terminal" if status in _terminal_order_statuses() else "active"
            except Exception:
                return
            with self._lock:
                self._remember_order_state(order_ref, next_state)
            return
        if (front_id is None) != (session_id is None):
            self._latch_callback_unknown(order_ref or None, identity_incomplete=True)
            return
        with self._observation_lock:
            order_is_known = bool(order_ref and order_ref in self._known_order_refs)
            if order_is_known:
                self._known_order_refs.move_to_end(order_ref)
        identity_incomplete = not bool(order_ref)
        if not order_is_known:
            try:
                current = self._current_session()
            except Exception:
                self._latch_callback_unknown(order_ref or None, identity_incomplete=True)
                return
            if front_id is not None and session_id is not None:
                if current.front_id is not None and current.session_id is not None:
                    if front_id != current.front_id or session_id != current.session_id:
                        return
                else:
                    identity_incomplete = True
            else:
                identity_incomplete = True
        self._latch_callback_unknown(order_ref or None, identity_incomplete=identity_incomplete)

    def callback_unknown_facts(self) -> CtpCallbackUnknownFacts:
        """Return the separate sticky callback-UNKNOWN ledger projection."""

        with self._observation_lock:
            return self._callback_unknown_projection

    def order_insert_evidence(
        self,
        request_id: int,
        order_ref: str,
        *,
        instrument_id: str,
        exchange_id: str,
    ) -> Any | None:
        """Read the SDK's exact insert callback evidence for this session.

        ``None`` means no matching evidence object was observed. It does not
        prove that no native call occurred. An unknown result after an
        ambiguous/failed native submission freezes this authority; a local
        return code of zero with the SDK's explicit ``awaiting_native_callback``
        reason remains dispatch evidence, not an order acknowledgement.
        """

        if type(request_id) is not int or request_id <= 0:
            raise CtpNativeOrderAuthorityError("ctp_native_insert_request_id_invalid")
        order_ref = _exact_text(order_ref, "OrderRef")
        instrument_id = _exact_text(instrument_id, "InstrumentID")
        exchange_id = _exact_text(exchange_id, "ExchangeID")
        getter = _canonical_bound_method(self._client, "get_order_insert_evidence")
        if getter is None:
            raise CtpNativeOrderAuthorityError("ctp_native_insert_evidence_unavailable")
        evidence = getter(request_id, order_ref=order_ref)
        if evidence is None:
            return None
        try:
            from bt_api_ctp.ctp.client import CtpOrderInsertEvidence
        except ImportError:
            raise CtpNativeOrderAuthorityError("ctp_native_insert_evidence_unavailable") from None
        if type(evidence) is not CtpOrderInsertEvidence:
            self._freeze_after_interruption("native_insert_evidence_untyped")
            raise CtpNativeOrderAuthorityError("ctp_native_insert_evidence_untyped")
        current = self._current_session()
        account_fingerprint = _native_evidence_account(current.account_fingerprint)
        if (
            evidence.request_id != request_id
            or evidence.order_ref != order_ref
            or evidence.instrument_id != instrument_id
            or evidence.exchange_id != exchange_id
            or evidence.account_fingerprint != account_fingerprint
            or evidence.connection_generation != current.connection_generation
            or evidence.trading_day != current.trading_day
        ):
            self._freeze_after_interruption("native_insert_evidence_session_mismatch")
            raise CtpNativeOrderAuthorityError("ctp_native_insert_evidence_session_mismatch")
        if evidence.status == "unknown" and (
            evidence.submit_code != 0
            or evidence.reason != "awaiting_native_callback"
            or evidence.callback_received is True
            or evidence.evidence_received is True
        ):
            self._freeze_after_interruption("native_insert_outcome_unknown")
        return evidence

    def order_action_evidence(
        self,
        request_id: int,
        order_action_ref: str,
        *,
        order_ref: str,
        instrument_id: str,
        exchange_id: str,
    ) -> Any | None:
        """Read exact cancellation callback evidence without claiming cancel."""

        if type(request_id) is not int or request_id <= 0:
            raise CtpNativeOrderAuthorityError("ctp_native_action_request_id_invalid")
        order_action_ref = _exact_text(order_action_ref, "OrderActionRef")
        order_ref = _exact_text(order_ref, "OrderRef")
        instrument_id = _exact_text(instrument_id, "InstrumentID")
        exchange_id = _exact_text(exchange_id, "ExchangeID")
        getter = _canonical_bound_method(self._client, "get_order_action_evidence")
        if getter is None:
            raise CtpNativeOrderAuthorityError("ctp_native_action_evidence_unavailable")
        evidence = getter(request_id, order_action_ref=order_action_ref)
        if evidence is None:
            return None
        try:
            from bt_api_ctp.order_action import CtpOrderActionEvidence
        except ImportError:
            raise CtpNativeOrderAuthorityError("ctp_native_action_evidence_unavailable") from None
        if type(evidence) is not CtpOrderActionEvidence:
            self._freeze_after_interruption("native_action_evidence_untyped")
            raise CtpNativeOrderAuthorityError("ctp_native_action_evidence_untyped")
        current = self._current_session()
        account_fingerprint = _native_evidence_account(current.account_fingerprint)
        if (
            evidence.request_id != request_id
            or evidence.order_action_ref != order_action_ref
            or evidence.order_ref != order_ref
            or evidence.instrument_id != instrument_id
            or evidence.exchange_id != exchange_id
            or evidence.account_fingerprint != account_fingerprint
            or evidence.connection_generation != current.connection_generation
            or evidence.trading_day != current.trading_day
        ):
            self._freeze_after_interruption("native_action_evidence_session_mismatch")
            raise CtpNativeOrderAuthorityError("ctp_native_action_evidence_session_mismatch")
        if evidence.status == "unknown" and (
            evidence.submit_code != 0
            or evidence.reason != "awaiting_native_callback"
            or evidence.callback_received is True
            or evidence.evidence_received is True
        ):
            self._freeze_after_interruption("native_action_outcome_unknown")
        return evidence

    def registered_sim_callback_unknown_facts(self) -> Mapping[str, Any]:
        """Return detached compatibility-shaped callback UNKNOWN facts."""

        facts = self.callback_unknown_facts()
        return MappingProxyType(
            {
                "observed": True,
                "callback_unknown_order_ids": (
                    list(facts.order_refs) if facts.order_refs is not None else None
                ),
                "callback_unknown_order_count": facts.order_count,
                "callback_unknown_unresolved": facts.unresolved,
                "callback_unknown_identity_incomplete": facts.identity_incomplete,
                "callback_unknown_overflow": facts.overflow,
            }
        )

    def arm_history(self) -> tuple[Mapping[str, Any], ...]:
        """Return bounded detached history without capability material."""

        with self._lock:
            return tuple(MappingProxyType(dict(item)) for item in self._arm_history)

    def status(self) -> Mapping[str, Any]:
        """Return a finite gate observation without exposing opaque authority."""

        with self._lock:
            try:
                state = self._read_gate_state()
                observed = isinstance(state, Mapping)
                armed = state.get("armed") if observed else None
                reason = state.get("revocation_reason") if observed else None
            except Exception:
                observed, armed, reason = False, None, None
            facts = self.callback_unknown_facts()
            return MappingProxyType(
                {
                    "observed": observed,
                    "allow_writes": self._allow_writes,
                    "armed": armed if type(armed) is bool else None,
                    "instrument": self._armed_key[0] if self._armed_key else None,
                    "exchange_id": self._armed_key[1] if self._armed_key else None,
                    "frozen": self._frozen,
                    "freeze_reason": self._freeze_reason,
                    "revocation_reason": reason if type(reason) is str else None,
                    "callback_unknown_unresolved": facts.unresolved,
                }
            )

    def _current_session(self) -> CtpNativeSessionIdentity:
        return self.capture_session(self._client)

    @staticmethod
    def _require_session_match(
        current: CtpNativeSessionIdentity,
        expected: CtpNativeSessionIdentity | None,
        *,
        require_trading_ready: bool,
    ) -> None:
        if current.read_only_ready is not True or (
            require_trading_ready and current.trading_ready is not True
        ):
            raise CtpNativeOrderAuthorityError("ctp_native_session_not_ready")
        if expected is None:
            return
        fields = (
            "account_fingerprint",
            "connection_generation",
            "trading_day",
        )
        if any(getattr(current, name) != getattr(expected, name) for name in fields):
            raise CtpNativeOrderAuthorityError("ctp_native_session_changed")
        if expected.front_id is not None and (
            current.front_id != expected.front_id or current.session_id != expected.session_id
        ):
            raise CtpNativeOrderAuthorityError("ctp_native_session_ids_changed")

    def _read_gate_state(self) -> Any:
        getter = _canonical_bound_method(self._client, "get_execution_gate_state")
        if getter is None:
            return None
        return getter()

    def _gate_snapshot(self, state: Any, key: tuple[str, str]) -> Mapping[str, Any] | None:
        if not isinstance(state, Mapping):
            return None
        trader_type = _canonical_trader_client_type()
        if trader_type is None or type(self._client) is not trader_type:
            return None
        try:
            from bt_api_ctp.ctp.client import canonical_ctp_instrument

            sdk_instrument = canonical_ctp_instrument(key[0], key[1])
        except Exception:
            return None
        proof = state.get("proof_sha256")
        profile = state.get("environment_profile")
        if (
            not sdk_instrument
            or state.get("managed") is not True
            or state.get("armed") is not True
            or state.get("instrument") != sdk_instrument
            or type(state.get("connection_generation")) is not int
            or state.get("connection_generation") <= 0
            or type(state.get("trading_day")) is not str
            or _TRADING_DAY_RE.fullmatch(state.get("trading_day", "")) is None
            or type(proof) is not str
            or _HASH_RE.fullmatch(proof) is None
            or type(profile) is not str
            or not profile
            or "revocation_reason" not in state
            or state.get("revocation_reason") is not None
        ):
            return None
        return MappingProxyType(
            {
                "instrument": key[0],
                "exchange_id": key[1],
                "sdk_instrument": sdk_instrument,
                "connection_generation": state["connection_generation"],
                "trading_day": state["trading_day"],
                "environment_profile": profile,
                "proof_sha256": proof,
            }
        )

    @staticmethod
    def _gate_matches_session(
        snapshot: Mapping[str, Any], current: CtpNativeSessionIdentity
    ) -> bool:
        return bool(
            snapshot.get("connection_generation") == current.connection_generation
            and snapshot.get("trading_day") == current.trading_day
        )

    def _current_grant_matches(self, key: tuple[str, str] | None) -> bool:
        if (
            key is None
            or self._capability is None
            or self._armed_key != key
            or self._last_arm_snapshot is None
        ):
            return False
        try:
            state = self._read_gate_state()
            snapshot = self._gate_snapshot(state, key)
            current = self._current_session()
        except Exception:
            return False
        expected = self._expected_session
        try:
            self._require_session_match(current, expected, require_trading_ready=True)
        except CtpNativeOrderAuthorityError:
            return False
        return bool(
            snapshot == self._last_arm_snapshot
            and self._gate_matches_session(snapshot or {}, current)
        )

    def _require_armable(self) -> None:
        if not self._allow_writes:
            raise CtpNativeOrderAuthorityError("ctp_native_writes_disabled")
        if self._unknown_dispatch is not None:
            raise CtpNativeOrderAuthorityError("ctp_native_dispatch_unknown_unresolved")
        if self._frozen:
            raise CtpNativeOrderAuthorityError("ctp_native_gate_frozen")
        if self.callback_unknown_facts().unresolved:
            raise CtpNativeOrderAuthorityError("ctp_native_callback_unknown_unresolved")

    def _append_arm_history(self, instrument: str, exchange: str) -> None:
        self._arm_history.append(
            {"instrument": instrument, "exchange_id": exchange, "at_epoch": time.time()}
        )
        del self._arm_history[: -self._history_limit]

    def _disarm_locked(self, reason: str) -> dict[str, Any]:
        client = self._client
        capability = self._capability
        self._capability = None
        self._armed_key = None
        self._gate_state = None
        self._last_arm_snapshot = None
        if capability is None:
            return {"disarmed": True, "reason": reason, "native": False}
        disarm = _canonical_bound_method(client, "disarm_execution_gate")
        if disarm is None:
            self._freeze("native_disarm_unavailable")
            raise CtpNativeOrderAuthorityError("ctp_native_disarm_unavailable")
        try:
            state = disarm(capability, reason)
        except BaseException as exc:
            self._freeze("native_disarm_failed")
            if not isinstance(exc, Exception):
                raise
            raise CtpNativeOrderAuthorityError("ctp_native_disarm_failed") from None
        if not isinstance(state, Mapping) or state.get("armed") is not False:
            self._freeze("native_disarm_unobserved")
            raise CtpNativeOrderAuthorityError("ctp_native_disarm_unobserved")
        return {"disarmed": True, "reason": reason, "native": True, "state": dict(state)}

    def _freeze(self, reason: str) -> None:
        if not self._frozen:
            self._frozen = True
            self._freeze_reason = _bounded_reason(reason)

    def _freeze_after_interruption(self, reason: str) -> None:
        with self._lock:
            self._freeze(reason)
            if self._capability is not None:
                try:
                    self._disarm_locked(self._freeze_reason)
                except Exception:
                    pass

    def _latch_callback_unknown(self, order_ref: str | None, *, identity_incomplete: bool) -> None:
        with self._observation_lock:
            changed = False
            if (
                order_ref is None or identity_incomplete
            ) and not self._callback_unknown_identity_incomplete:
                self._callback_unknown_identity_incomplete = True
                changed = True
            if order_ref is None and not self._callback_unknown_missing_order_ref:
                self._callback_unknown_missing_order_ref = True
                changed = True
            if (
                order_ref not in self._callback_unknown_orders
                and not self._callback_unknown_overflow
            ):
                if len(self._callback_unknown_orders) >= self._callback_unknown_limit:
                    self._callback_unknown_overflow = True
                    changed = True
                else:
                    self._callback_unknown_orders[order_ref] = None
                    changed = True
            if not changed:
                return
            complete = (
                not self._callback_unknown_overflow and not self._callback_unknown_missing_order_ref
            )
            entries = tuple(value for value in self._callback_unknown_orders if type(value) is str)
            self._callback_unknown_projection = CtpCallbackUnknownFacts(
                entries if complete else None,
                len(self._callback_unknown_orders) if complete else None,
                bool(self._callback_unknown_orders) or self._callback_unknown_overflow,
                self._callback_unknown_identity_incomplete,
                self._callback_unknown_overflow,
                self._callback_unknown_missing_order_ref,
            )
