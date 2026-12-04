"""Data models, error type, and pure helpers for CTP managed order authority.

Split from ``managed_order_authority.py`` so immutable evidence/session types and
identity normalization helpers stay separated from the authority state machine.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from bt_api_ctp.native_session_id import is_ctp_session_id, parse_ctp_session_id

if TYPE_CHECKING:
    from .managed_order_authority import CtpRegisteredSimNativeAuthority

_HASH_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_TRADING_DAY_RE = re.compile(r"^[0-9]{8}$", re.ASCII)
_CALLBACK_UNKNOWN_LIMIT = 1_024


class CtpNativeOrderAuthorityError(RuntimeError):
    """Finite failure from the SDK-owned CTP native-order gate."""

    def __init__(self, code: str, *, evidence: CtpNativeDispatchEvidence | None = None) -> None:
        if type(code) is not str or not code or code != code.strip():
            code = "ctp_native_order_authority_failed"
        self.code = code
        self.evidence = evidence
        super().__init__(code)


@dataclass(frozen=True)
class CtpNativeSessionIdentity:
    """A detached observation of one CTP client login/session generation."""

    account_fingerprint: str = field(repr=False)
    connection_generation: int
    trading_day: str
    read_only_ready: bool
    trading_ready: bool
    front_id: int | None
    session_id: int | None

    def __post_init__(self) -> None:
        if type(self.account_fingerprint) is not str or not self.account_fingerprint:
            raise CtpNativeOrderAuthorityError("ctp_native_session_account_invalid")
        if type(self.connection_generation) is not int or self.connection_generation <= 0:
            raise CtpNativeOrderAuthorityError("ctp_native_session_generation_invalid")
        if type(self.trading_day) is not str or _TRADING_DAY_RE.fullmatch(self.trading_day) is None:
            raise CtpNativeOrderAuthorityError("ctp_native_session_trading_day_invalid")
        if type(self.read_only_ready) is not bool or type(self.trading_ready) is not bool:
            raise CtpNativeOrderAuthorityError("ctp_native_session_readiness_invalid")
        if (self.front_id is None) != (self.session_id is None):
            raise CtpNativeOrderAuthorityError("ctp_native_session_ids_incomplete")
        if self.front_id is not None and (
            type(self.front_id) is not int
            or self.front_id <= 0
            or not is_ctp_session_id(self.session_id)
        ):
            raise CtpNativeOrderAuthorityError("ctp_native_session_ids_invalid")


@dataclass(frozen=True)
class CtpCallbackUnknownFacts:
    """Bounded sticky projection of unresolved CTP order-status callbacks."""

    order_refs: tuple[str, ...] | None
    order_count: int | None
    unresolved: bool
    identity_incomplete: bool
    overflow: bool
    missing_order_ref: bool


@dataclass(frozen=True)
class CtpNativeDispatchEvidence:
    """Detached evidence about one CTP native call boundary.

    ``KNOWN`` means only that the exact SDK method returned its documented
    integer zero.  It is dispatch evidence, never an order acknowledgement or
    fill.  A missing/ambiguous result is sticky ``UNKNOWN`` and is never
    automatically replayable.
    """

    sequence: int
    operation: str
    status: str
    request_id: int
    instrument_id: str
    exchange_id: str
    order_ref: str | None
    order_sys_id: str | None
    front_id: int | None
    session_id: int | None
    broker_id: str | None
    investor_id: str | None
    user_id: str | None
    native_return_code: int | None
    error_type: str | None
    observed_at_utc: str

    @property
    def resend_permitted(self) -> bool:
        """A native request is never replayed automatically."""

        return False


class _CtpNativeDispatchTicket:
    """One-use local observer for the result of a native call boundary."""

    __slots__ = ("_authority", "_identity", "_key", "_sequence", "_finished")

    def __init__(
        self,
        authority: CtpRegisteredSimNativeAuthority,
        identity: Mapping[str, Any],
        key: str,
        sequence: int,
    ) -> None:
        self._authority = authority
        self._identity = identity
        self._key = key
        self._sequence = sequence
        self._finished = False

    def record_native_return(self, value: Any) -> CtpNativeDispatchEvidence:
        """Record the exact SDK return value; nonzero or non-int is UNKNOWN."""

        if self._finished:
            raise CtpNativeOrderAuthorityError("ctp_native_dispatch_ticket_reused")
        self._finished = True
        evidence = self._authority._finish_dispatch_ticket(
            self, native_return_code=value if type(value) is int else None
        )
        if evidence.status != "KNOWN":
            raise CtpNativeOrderAuthorityError(
                "ctp_native_dispatch_outcome_unknown", evidence=evidence
            )
        return evidence

    def record_pre_dispatch_rejection(self, error: BaseException) -> bool:
        """Close only a canonical CTP cancel-gate rejection with absent evidence."""

        if self._finished:
            raise CtpNativeOrderAuthorityError("ctp_native_dispatch_ticket_reused")
        accepted = self._authority._is_verified_pre_dispatch_rejection(self, error)
        if accepted:
            self._finished = True
            self._authority._finish_pre_dispatch_ticket(self)
        return accepted


def _canonical_trader_client_type() -> type | None:
    try:
        from bt_api_ctp.ctp.client import TraderClient
    except ImportError:
        return None
    return TraderClient if type(TraderClient) is type else None


def _canonical_bound_method(client: Any, name: str) -> Any | None:
    """Return a method only when it is the unshadowed SDK implementation."""

    trader_type = _canonical_trader_client_type()
    if trader_type is None or type(client) is not trader_type:
        return None
    expected = getattr(trader_type, name, None)
    method = getattr(client, name, None)
    if not callable(expected) or getattr(method, "__func__", None) is not expected:
        return None
    return method


def _exact_text(value: Any, name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{name} must be non-empty trimmed text")
    return value


def _exact_hash(value: Any, name: str) -> str:
    text = _exact_text(value, name)
    if _HASH_RE.fullmatch(text) is None:
        raise ValueError(f"{name} must be lowercase SHA-256")
    return text


def _bounded_reason(value: Any) -> str:
    if type(value) is not str or not value or value != value.strip():
        return "ctp_native_gate_revoked"
    safe = "".join(
        char if char.isascii() and (char.isalnum() or char in "._:-") else "_" for char in value
    )
    return safe[:128] or "ctp_native_gate_revoked"


def _native_evidence_account(account_fingerprint: str) -> str:
    return (
        account_fingerprint
        if account_fingerprint.startswith("acct_")
        else "acct_" + account_fingerprint
    )


def _callback_text(payload: Any, name: str) -> str:
    try:
        value = payload.get(name) if isinstance(payload, Mapping) else getattr(payload, name)
    except Exception:
        return ""
    return value.strip() if type(value) is str else ""


def _callback_session_id(payload: Any) -> int | None:
    """CTP SessionID is signed; accept any nonzero 32-bit value."""
    try:
        value = (
            payload.get("SessionID")
            if isinstance(payload, Mapping)
            else getattr(payload, "SessionID")
        )
    except Exception:
        return None
    return parse_ctp_session_id(value)


def _callback_positive_int(payload: Any, name: str) -> int | None:
    try:
        value = payload.get(name) if isinstance(payload, Mapping) else getattr(payload, name)
    except Exception:
        return None
    if type(value) is int and value > 0:
        return value
    if type(value) is str and value.isascii() and value.isdigit():
        parsed = int(value)
        return parsed if parsed > 0 else None
    return None


def _order_status_map() -> Mapping[str, str]:
    from bt_api_ctp.fields import ORDER_STATUS_MAP

    return ORDER_STATUS_MAP


def _terminal_order_statuses() -> frozenset[str]:
    from bt_api_ctp.status import TERMINAL_ORDER_STATUSES

    return TERMINAL_ORDER_STATUSES


def _public_gate_projection(state: Any) -> Mapping[str, Any] | None:
    """Copy only non-secret SDK gate observations for compatibility facts."""

    if not isinstance(state, Mapping):
        return None
    authorized = state.get("authorized_instruments")
    if isinstance(authorized, (tuple, list)) and all(type(item) is str for item in authorized):
        authorized = tuple(authorized)
    else:
        authorized = None
    return MappingProxyType(
        {
            "managed": state.get("managed") if type(state.get("managed")) is bool else None,
            "armed": state.get("armed") if type(state.get("armed")) is bool else None,
            "instrument": state.get("instrument") if type(state.get("instrument")) is str else None,
            "connection_generation": (
                state.get("connection_generation")
                if type(state.get("connection_generation")) is int
                else None
            ),
            "trading_day": (
                state.get("trading_day") if type(state.get("trading_day")) is str else None
            ),
            "authorized_instruments": authorized,
        }
    )


def _registered_sim_cancel_target_type() -> type | None:
    try:
        from bt_api_ctp.receipts import RegisteredSimCancelTarget
    except ImportError:
        return None
    return RegisteredSimCancelTarget if type(RegisteredSimCancelTarget) is type else None


def _has_explicit_keyword(method: Any, keyword: str) -> bool:
    try:
        parameters = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return False
    parameter = parameters.get(keyword)
    return parameter is not None and parameter.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


def _normalize_dispatch_identity(
    value: Mapping[str, Any] | None,
    *,
    operation: str,
    request_id: int | None,
    instrument_id: str,
    exchange_id: str,
    order_ref: str | None,
) -> Mapping[str, Any]:
    if operation not in {"insert", "cancel"}:
        raise CtpNativeOrderAuthorityError("ctp_native_dispatch_operation_invalid")
    if type(request_id) is not int or request_id <= 0:
        raise CtpNativeOrderAuthorityError("ctp_native_dispatch_request_id_invalid")
    if not isinstance(value, Mapping):
        raise CtpNativeOrderAuthorityError("ctp_native_dispatch_identity_untyped")
    allowed = {
        "order_ref",
        "order_sys_id",
        "instrument_id",
        "exchange_id",
        "front_id",
        "session_id",
        "broker_id",
        "investor_id",
        "user_id",
        "order_action_ref",
        "action_flag",
    }
    if any(type(name) is not str or name not in allowed for name in value):
        raise CtpNativeOrderAuthorityError("ctp_native_dispatch_identity_fields_invalid")
    try:
        observed_instrument = _exact_text(value.get("instrument_id"), "InstrumentID")
        observed_exchange = _exact_text(value.get("exchange_id"), "ExchangeID")
    except ValueError:
        raise CtpNativeOrderAuthorityError("ctp_native_dispatch_route_invalid") from None
    if observed_instrument != instrument_id or observed_exchange != exchange_id:
        raise CtpNativeOrderAuthorityError("ctp_native_dispatch_route_mismatch")
    observed_order_ref = value.get("order_ref")
    if observed_order_ref is not None:
        try:
            observed_order_ref = _exact_text(observed_order_ref, "OrderRef")
        except ValueError:
            raise CtpNativeOrderAuthorityError("ctp_native_dispatch_order_ref_invalid") from None
    if order_ref is not None and observed_order_ref != order_ref:
        raise CtpNativeOrderAuthorityError("ctp_native_dispatch_order_ref_mismatch")
    if operation == "insert" and observed_order_ref is None:
        raise CtpNativeOrderAuthorityError("ctp_native_insert_order_ref_missing")

    normalized: dict[str, Any] = {
        "operation": operation,
        "request_id": request_id,
        "instrument_id": instrument_id,
        "exchange_id": exchange_id,
        "order_ref": observed_order_ref,
        "order_sys_id": None,
        "front_id": None,
        "session_id": None,
        "broker_id": None,
        "investor_id": None,
        "user_id": None,
        "order_action_ref": None,
        "action_flag": None,
    }
    for name in ("order_sys_id", "broker_id", "investor_id", "user_id"):
        raw = value.get(name)
        if raw is not None:
            try:
                normalized[name] = _exact_text(raw, name)
            except ValueError:
                raise CtpNativeOrderAuthorityError(
                    "ctp_native_dispatch_identity_field_invalid"
                ) from None
    for name in ("front_id", "session_id"):
        raw = value.get(name)
        if raw is not None:
            if type(raw) is not int or raw <= 0:
                raise CtpNativeOrderAuthorityError("ctp_native_dispatch_identity_field_invalid")
            normalized[name] = raw
    if operation == "cancel":
        action_ref = value.get("order_action_ref")
        if type(action_ref) is not int or action_ref != request_id:
            raise CtpNativeOrderAuthorityError("ctp_native_cancel_action_ref_mismatch")
        action_flag = value.get("action_flag")
        if type(action_flag) is not str or action_flag != "0":
            raise CtpNativeOrderAuthorityError("ctp_native_cancel_action_flag_invalid")
        normalized["order_action_ref"] = action_ref
        normalized["action_flag"] = action_flag
    return MappingProxyType(normalized)
