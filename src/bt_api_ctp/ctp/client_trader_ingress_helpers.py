"""Trader callback-ingress state, managed native leases, and payload normalization.

Split from ``ctp/client.py`` so managed native call lease validation, binding
payload extraction, and trader observation DTOs stay separated from SPI dispatch.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from decimal import Decimal, InvalidOperation
from typing import Any

from bt_api_ctp.native_session_id import is_ctp_session_id

from .client_auth_models import CtpExecutionGateError


@dataclass(frozen=True)
class _TraderLoginIdentityObservation:
    """Fenced native identity accepted for one login request and generation."""

    _seal: object
    broker_id: str
    user_id: str
    trading_day: str
    connection_generation: int
    request_id: int


@dataclass(frozen=True)
class _TraderLoginClockObservation:
    """Immutable native clock fields captured with one accepted TD login."""

    _seal: object
    login: _TraderLoginIdentityObservation
    exchange_times: tuple[tuple[str, str], ...]
    local_received_ns: int | None
    local_monotonic_ns: int | None


@dataclass(frozen=True)
class _TraderSessionRetryBinding:
    """Private read-only identity for one scheduled same-session retry."""

    timer: Any
    token: object
    generation: int
    step: str
    api: Any
    spi: Any


@dataclass
class _TraderCallbackIngressState:
    """Process-local side of a durable, opt-in Trader callback owner."""

    owner_handle: Any
    owner_intent_id: str
    append_sink: Any
    session_binder: Callable[..., Any]
    command_binding_verifier: Callable[..., Any]
    poison_sink: Callable[..., Any] | None = None
    phase: str = "PRE_START"
    sequence: int = 0
    prelogin_front_seen: bool = False
    active_session: Any = None
    login_bind_pending: bool = False
    pending_login_callback: tuple[Callable[..., Any], Any] | None = None
    poisoned: bool = False
    poison_reason: str | None = None
    native_call_refs: int = 0
    callback_refs: int = 0
    command_lease: Any = None
    current_source_tags: tuple[str, str, str, str, int, int] | None = None
    current_source_tags_object: Any = None
    used_command_ids: set[str] = dataclass_field(default_factory=set)
    retired_sources: list[tuple[Any, Any]] = dataclass_field(default_factory=list)


@dataclass(frozen=True)
class CtpManagedNativeCallLeaseV2:
    """Opaque one-shot pin for a V2 Store-claimed managed native request."""

    _seal: object
    _owner_handle: Any
    _binding: Any
    _api: Any
    _spi: Any
    _active_session: Any
    _source_tags: tuple[str, str, str, str, int, int]
    _source_sequence: int
    _method_name: str
    _nonce: str
    _binding_payload_json: str
    _logical_request_payload_json: str
    _native_request_payload_json: str


_CTP_MANAGED_NATIVE_CALL_LEASE_SEAL = object()
_CTP_MANAGED_BINDING_PAYLOAD_KEYS = frozenset(
    {
        "binding_type",
        "owner_intent_id",
        "account_key",
        "scope_key",
        "command_id",
        "operation",
        "trading_day",
        "request_payload_json",
        "request_payload_sha256",
        "native_request_payload_json",
        "native_request_payload_sha256",
        "reservation_managed_intent_id",
        "managed_action_id",
        "runtime_order_id",
        "order_ref",
        "native_request_id",
        "native_action_ref",
        "cancel_target_order_ref",
        "cancel_target_exchange_id",
        "cancel_target_order_sys_id",
        "cancel_target_front_id",
        "cancel_target_session_id",
        "session_binding_sha256",
        "session_generation_id",
        "dispatch_front_id",
        "dispatch_session_id",
        "writer_owner_id",
        "writer_fencing_token",
        "expires_at_ns",
    }
)
_CTP_MANAGED_SUBMIT_REQUIRED_FIELDS = frozenset(
    {
        "InstrumentID",
        "OrderRef",
        "Direction",
        "CombOffsetFlag",
        "CombHedgeFlag",
        "OrderPriceType",
        "LimitPrice",
        "VolumeTotalOriginal",
        "TimeCondition",
        "ExchangeID",
    }
)
_CTP_MANAGED_SUBMIT_OPTIONAL_FIELDS = frozenset(
    {
        "BrokerID",
        "InvestorID",
        "UserID",
        "GTDDate",
        "VolumeCondition",
        "MinVolume",
        "ContingentCondition",
        "StopPrice",
        "ForceCloseReason",
        "IsAutoSuspend",
        "UserForceClose",
        "IsSwapOrder",
        "BusinessUnit",
        "InvestUnitID",
        "AccountID",
        "RequestID",
    }
)
_CTP_MANAGED_CANCEL_REQUIRED_FIELDS = frozenset(
    {
        "InstrumentID",
        "OrderRef",
        "ExchangeID",
        "OrderSysID",
        "FrontID",
        "SessionID",
        "ActionFlag",
        "LimitPrice",
        "VolumeChange",
    }
)
_CTP_MANAGED_CANCEL_OPTIONAL_FIELDS = frozenset(
    {
        "BrokerID",
        "InvestorID",
        "UserID",
        "InvestUnitID",
        "AccountID",
        "RequestID",
        "OrderActionRef",
    }
)
_CTP_MANAGED_PRICE_FIELDS = frozenset({"LimitPrice", "StopPrice"})
_CTP_MANAGED_INTEGER_FIELDS = frozenset(
    {
        "FrontID",
        "SessionID",
        "RequestID",
        "OrderActionRef",
        "VolumeTotalOriginal",
        "MinVolume",
        "IsAutoSuspend",
        "UserForceClose",
        "IsSwapOrder",
        "VolumeChange",
    }
)
_CTP_INGRESS_SAFE_REQUEST_METHODS = frozenset(
    {
        "ReqAuthenticate",
        "ReqUserLogin",
        "ReqQryTradingAccount",
        "ReqQryInvestorPosition",
        "ReqQryOrder",
        "ReqQryTrade",
        "ReqQryProduct",
        "ReqQryInstrument",
        "ReqQryInstrumentMarginRate",
        "ReqQryInstrumentCommissionRate",
        "ReqQryOptionInstrTradeCost",
        "ReqQryOptionInstrCommRate",
        "ReqQryDepthMarketData",
        "ReqQrySettlementInfoConfirm",
        "ReqSettlementInfoConfirm",
        "ReqQryInvestor",
        "ReqQryTradingCode",
    }
)


def _managed_native_binding_payload(
    binding: Any, owner_intent_id: str
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Validate the logical and Store-generated native payload of a V2 binding."""

    if type(binding).__name__ != "CtpManagedNativeCallBindingV2":
        raise CtpExecutionGateError("ctp_managed_native_binding_untyped")
    to_payload = getattr(binding, "to_payload", None)
    if not callable(to_payload):
        raise CtpExecutionGateError("ctp_managed_native_binding_untyped")
    try:
        envelope = to_payload()
    except Exception as exc:
        raise CtpExecutionGateError("ctp_managed_native_binding_unreadable") from exc
    if type(envelope) is not dict or set(envelope) != _CTP_MANAGED_BINDING_PAYLOAD_KEYS:
        raise CtpExecutionGateError("ctp_managed_native_binding_schema_invalid")
    if (
        envelope.get("binding_type") != "ctp_managed_native_call_binding.v2"
        or envelope.get("owner_intent_id") != owner_intent_id
        or envelope.get("operation") not in {"SUBMIT", "CANCEL"}
    ):
        raise CtpExecutionGateError("ctp_managed_native_binding_identity_invalid")
    if (
        type(envelope.get("managed_action_id")) is not str
        or not envelope["managed_action_id"].strip()
    ):
        raise CtpExecutionGateError("ctp_managed_native_binding_action_invalid")
    for name in (
        "owner_intent_id",
        "account_key",
        "scope_key",
        "command_id",
        "trading_day",
        "request_payload_json",
        "request_payload_sha256",
        "native_request_payload_json",
        "native_request_payload_sha256",
        "reservation_managed_intent_id",
        "managed_action_id",
        "runtime_order_id",
        "order_ref",
        "session_binding_sha256",
        "session_generation_id",
        "writer_owner_id",
    ):
        value = envelope.get(name)
        if type(value) is not str or not value or value != value.strip():
            raise CtpExecutionGateError("ctp_managed_native_binding_text_invalid")
    for name in (
        "native_request_id",
        "dispatch_front_id",
        "dispatch_session_id",
        "writer_fencing_token",
        "expires_at_ns",
    ):
        if type(envelope.get(name)) is not int or envelope[name] <= 0:
            raise CtpExecutionGateError("ctp_managed_native_binding_integer_invalid")
    if envelope["native_request_id"] > 2_147_483_647:
        raise CtpExecutionGateError("ctp_managed_native_binding_integer_invalid")

    def read_canonical_payload(text_key: str, digest_key: str) -> dict[str, Any]:
        digest = envelope[digest_key]
        if type(digest) is not str or re.fullmatch(r"[0-9a-f]{64}", digest, re.ASCII) is None:
            raise CtpExecutionGateError("ctp_managed_native_binding_digest_invalid")
        payload_text = envelope[text_key]
        try:
            payload = json.loads(payload_text)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise CtpExecutionGateError("ctp_managed_native_request_payload_invalid") from exc
        if type(payload) is not dict or any(type(key) is not str for key in payload):
            raise CtpExecutionGateError("ctp_managed_native_request_payload_invalid")
        canonical_payload = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        if (
            canonical_payload != payload_text
            or hashlib.sha256(payload_text.encode("utf-8")).hexdigest() != digest
        ):
            raise CtpExecutionGateError("ctp_managed_native_request_payload_digest_mismatch")
        return payload

    payload = read_canonical_payload("request_payload_json", "request_payload_sha256")
    native_payload = read_canonical_payload(
        "native_request_payload_json", "native_request_payload_sha256"
    )

    if envelope["operation"] == "SUBMIT":
        allowed = _CTP_MANAGED_SUBMIT_REQUIRED_FIELDS | _CTP_MANAGED_SUBMIT_OPTIONAL_FIELDS
        required = _CTP_MANAGED_SUBMIT_REQUIRED_FIELDS
    else:
        allowed = _CTP_MANAGED_CANCEL_REQUIRED_FIELDS | _CTP_MANAGED_CANCEL_OPTIONAL_FIELDS
        required = _CTP_MANAGED_CANCEL_REQUIRED_FIELDS
    if not required.issubset(payload) or set(payload) - allowed:
        raise CtpExecutionGateError("ctp_managed_native_request_payload_fields_invalid")
    if "OrderActionRef" in payload:
        raise CtpExecutionGateError("ctp_managed_native_logical_action_ref_forbidden")
    if envelope["operation"] == "CANCEL":
        action_ref = envelope.get("native_action_ref")
        if type(action_ref) is not int or not (1 <= action_ref <= 2_147_483_647):
            raise CtpExecutionGateError("ctp_managed_native_binding_action_ref_invalid")
        expected_native_payload = dict(payload)
        expected_native_payload["OrderActionRef"] = action_ref
        expected_native_text = json.dumps(
            expected_native_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        if envelope["native_request_payload_json"] != expected_native_text:
            raise CtpExecutionGateError("ctp_managed_native_payload_action_ref_mismatch")
        target_fields = {
            "OrderRef": envelope.get("cancel_target_order_ref"),
            "ExchangeID": envelope.get("cancel_target_exchange_id"),
            "OrderSysID": envelope.get("cancel_target_order_sys_id"),
            "FrontID": envelope.get("cancel_target_front_id"),
            "SessionID": envelope.get("cancel_target_session_id"),
            "ActionFlag": "0",
        }
        if (
            type(envelope.get("cancel_target_front_id")) is not int
            or envelope["cancel_target_front_id"] <= 0
            or not is_ctp_session_id(envelope.get("cancel_target_session_id"))
            or envelope.get("order_ref") != envelope.get("cancel_target_order_ref")
            or any(
                type(envelope.get(name)) is not str
                or not envelope[name]
                or envelope[name] != envelope[name].strip()
                or not envelope[name].isascii()
                for name in (
                    "cancel_target_order_ref",
                    "cancel_target_exchange_id",
                    "cancel_target_order_sys_id",
                )
            )
            or any(
                _managed_payload_scalar(key, payload.get(key))
                != _managed_payload_scalar(key, value)
                for key, value in target_fields.items()
            )
            or (
                "RequestID" in payload
                and (
                    type(payload["RequestID"]) is not int
                    or payload["RequestID"] != envelope["native_request_id"]
                )
            )
            or payload.get("LimitPrice") not in (0, 0.0)
            or payload.get("VolumeChange") != 0
            or type(payload.get("VolumeChange")) is not int
        ):
            raise CtpExecutionGateError("ctp_managed_native_cancel_binding_mismatch")
    else:
        if envelope.get("native_action_ref") is not None:
            raise CtpExecutionGateError("ctp_managed_native_submit_binding_mismatch")
        if envelope["native_request_payload_json"] != envelope["request_payload_json"]:
            raise CtpExecutionGateError("ctp_managed_native_submit_payload_mismatch")
        if (
            envelope.get("order_ref") != payload.get("OrderRef")
            or any(
                envelope.get(name) is not None
                for name in (
                    "cancel_target_order_ref",
                    "cancel_target_exchange_id",
                    "cancel_target_order_sys_id",
                    "cancel_target_front_id",
                    "cancel_target_session_id",
                )
            )
            or (
                "RequestID" in payload
                and (
                    type(payload["RequestID"]) is not int
                    or payload["RequestID"] != envelope["native_request_id"]
                )
            )
        ):
            raise CtpExecutionGateError("ctp_managed_native_submit_binding_mismatch")
    return envelope, payload, native_payload


def _managed_native_field_scalar(name: str, value: Any) -> Any:
    """Normalize one allowlisted CTP getter without weakening its type."""

    if name in _CTP_MANAGED_PRICE_FIELDS:
        if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
            raise CtpExecutionGateError("ctp_managed_native_field_numeric_invalid")
        try:
            normalized = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise CtpExecutionGateError("ctp_managed_native_field_numeric_invalid") from exc
        if not normalized.is_finite():
            raise CtpExecutionGateError("ctp_managed_native_field_numeric_invalid")
        return normalized
    if name in _CTP_MANAGED_INTEGER_FIELDS:
        if type(value) is not int:
            raise CtpExecutionGateError("ctp_managed_native_field_integer_invalid")
        return value
    if type(value) is not str or not value.isascii() or value != value.strip():
        raise CtpExecutionGateError("ctp_managed_native_field_text_invalid")
    return value


def _managed_payload_scalar(name: str, value: Any) -> Any:
    if name in _CTP_MANAGED_PRICE_FIELDS:
        if type(value) not in (int, float, str) or (
            type(value) is float and not math.isfinite(value)
        ):
            raise CtpExecutionGateError("ctp_managed_native_payload_numeric_invalid")
        try:
            normalized = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise CtpExecutionGateError("ctp_managed_native_payload_numeric_invalid") from exc
        if not normalized.is_finite():
            raise CtpExecutionGateError("ctp_managed_native_payload_numeric_invalid")
        return normalized
    if name in _CTP_MANAGED_INTEGER_FIELDS:
        if type(value) is not int:
            raise CtpExecutionGateError("ctp_managed_native_payload_integer_invalid")
        return value
    if type(value) is not str or not value.isascii() or value != value.strip():
        raise CtpExecutionGateError("ctp_managed_native_payload_text_invalid")
    return value


def _copy_managed_native_field(
    field: Any,
    payload: dict[str, Any],
    *,
    extra_values: Mapping[str, Any] | None = None,
) -> Any:
    """Detach, set and getter-verify precisely the fields in the Store payload."""

    values = dict(payload)
    if extra_values:
        for name, value in extra_values.items():
            if name in values and values[name] != value:
                raise CtpExecutionGateError("ctp_managed_native_field_extra_mismatch")
            values[name] = value
    normalized = {name: _managed_payload_scalar(name, value) for name, value in values.items()}
    try:
        source_snapshot = {
            name: _managed_native_field_scalar(name, getattr(field, name)) for name in normalized
        }
        if source_snapshot != normalized:
            raise CtpExecutionGateError("ctp_managed_native_field_binding_mismatch")
        detached = type(field)()
        if detached is field:
            raise TypeError("native field constructor reused caller field")
        for name, value in values.items():
            setter_value = (
                float(_managed_payload_scalar(name, value))
                if name in _CTP_MANAGED_PRICE_FIELDS
                else value
            )
            setattr(detached, name, setter_value)
        actual = {
            name: _managed_native_field_scalar(name, getattr(detached, name)) for name in values
        }
    except CtpExecutionGateError:
        raise
    except Exception as exc:
        raise CtpExecutionGateError("ctp_managed_native_field_snapshot_unavailable") from exc
    if actual != normalized:
        raise CtpExecutionGateError("ctp_managed_native_field_snapshot_mismatch")
    return detached


def _is_callback_ingress_poison_receipt(receipt: Any, owner_id: str, sequence: int) -> bool:
    """Accept only the typed, committed poison acknowledgement from the fixed sink."""

    return (
        type(receipt).__name__ == "CtpTraderCallbackIngressPoisonAckV2"
        and getattr(receipt, "owner_intent_id", None) == owner_id
        and getattr(receipt, "durable_state", None) == "POISONED"
        and type(getattr(receipt, "last_source_sequence", None)) is int
        and getattr(receipt, "last_source_sequence", None) == sequence
        and getattr(receipt, "committed", None) is True
    )


@dataclass(frozen=True)
class _TraderLoginError:
    """Sanitized login identity failure passed to the legacy error callback."""

    ErrorID: int
    ErrorMsg: str
