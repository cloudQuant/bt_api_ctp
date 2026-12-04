"""Execution-gate models, write authorizations, and managed cancel validators.

Split from ``ctp/client.py`` so execution-gate proof checks, SimNow credential
bindings, authorization tokens, and public API views live in a dedicated module.
"""

from __future__ import annotations

import hashlib
import json
import re
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from typing import Any

from bt_api_ctp.execution_instrument import (
    canonical_ctp_bundle_instrument,
    canonical_ctp_instrument,
)
from bt_api_ctp.execution_instrument import (
    canonical_ctp_bundle_wire_instrument as _canonical_ctp_bundle_wire_instrument,
)
from bt_api_ctp.native_session_id import is_ctp_session_id

from ._client_compat import client_attr as _client_attr
from .client_native_lifecycle import CTP_REQUEST_COUNT_KEYS
from .client_runtime_query_models import (
    _managed_order_action_field_snapshot,
    _ManagedOrderActionFieldSnapshot,
)

_CTP_EXECUTION_GATE_PROOF_FIELDS = (
    "account_fingerprint",
    "trading_day",
    "instrument",
    "connection_generation",
    "environment_profile",
    "preflight_sha256",
    "receipt_sha256",
    "native_sha256",
    "ctp_package_sha256",
    "source_hashes_sha256",
    "dependency_hashes_sha256",
)
_CTP_EXECUTION_GATE_BUNDLE_SCOPE_VERSION = "ctp-contract-bundle-v1"
_CTP_EXECUTION_GATE_BUNDLE_PROOF_FIELDS = (
    *_CTP_EXECUTION_GATE_PROOF_FIELDS,
    "scope_version",
    "authorized_instruments",
)
_CTP_EXECUTION_GATE_HASH_FIELDS = (
    "preflight_sha256",
    "receipt_sha256",
    "native_sha256",
    "ctp_package_sha256",
    "source_hashes_sha256",
    "dependency_hashes_sha256",
)
_CTP_GATE_REASON_RE = re.compile(r"^[a-z][a-z0-9_]{0,127}$")
_CTP_MANAGED_RUNTIME_ORDER_ID_RE = re.compile(r"^bt-managed-v1:[0-9a-f]{64}$")
_CTP_MANAGED_INTENT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_CTP_MANAGED_ACTION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_CTP_MANAGED_ORDER_REF_RE = re.compile(r"^[0-9]{12}$")
_CTP_MANAGED_ORDER_SYS_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_CTP_MANAGED_NATIVE_ACTION_REF_RE = re.compile(r"^[0-9]{1,12}$")
_CTP_MANAGED_SIMNOW_PROFILES = frozenset({"config_front_pair"})
# The public API view is intentionally much narrower than the SWIG object.
# Raw lifecycle calls can change the effective native connection while leaving
# the Python-side immutable front binding unchanged.  Keep the tiny allowlist
# to pure observation methods; typed query methods are handled separately.
_CTP_PUBLIC_NATIVE_READ_CALLS = frozenset({"GetApiVersion", "GetTradingDay"})


class CtpExecutionGateError(RuntimeError):
    """Credential-free, deterministic rejection from the managed CTP write gate."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class _CtpNativeRequestDeadlineExpired(CtpExecutionGateError):
    """A native request was definitely not entered because its deadline elapsed."""


@dataclass
class _CtpNativeRequestDispatchOutcome:
    """Internal call-boundary fact used to distinguish pre-dispatch rejection."""

    native_call_started: bool = False


@dataclass(frozen=True)
class CtpRuntimeSimNowCredentialBinding:
    """Owner-bound approval handle for one configured SimNow TD/MD pair.

    The handle contains no credential material or native execution capability.
    An installed verifier must refresh the exact pair and approval before
    every native write.
    """

    owner: object = dataclass_field(repr=False, compare=False)
    approval_context: object = dataclass_field(repr=False, compare=False)
    approval: object = dataclass_field(repr=False, compare=False)
    credential_binding_verifier: object = dataclass_field(repr=False, compare=False)
    td_front: str = dataclass_field(repr=False)
    md_front: str = dataclass_field(repr=False)
    environment_profile: str
    write_intent_verifier: Callable[[Mapping[str, Any]], object] | None = dataclass_field(
        default=None, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        for name in ("td_front", "md_front", "environment_profile"):
            value = getattr(self, name)
            if type(value) is not str or not value or value != value.strip():
                raise ValueError("invalid CTP SimNow credential binding")


_CTP_SIMNOW_WRITE_AUTHORIZATION_SEAL = object()
_CTP_DIRECT_NATIVE_WRITE_AUTHORIZATION_SEAL = object()


class _CtpRuntimeSimNowWriteAuthorization:
    """One-native-call SimNow grant minted after the installed verifier passes.

    The grant is intentionally private and carries only the exact session and
    managed intent identity.  It is created and consumed while the client's
    request lock is held, immediately before the typed native request.
    """

    __slots__ = (
        "_seal",
        "_client_ref",
        "_capability",
        "_operation",
        "_td_front",
        "_md_front",
        "_environment_profile",
        "_account_fingerprint",
        "_trading_day",
        "_connection_generation",
        "_instrument_id",
        "_exchange_id",
        "_runtime_order_id",
        "_managed_intent_id",
        "_runtime_action_id",
        "_managed_cancel_intent_id",
        "_preflight_epoch",
        "_used",
    )

    def __init__(
        self,
        *,
        client: object,
        capability: object,
        operation: str,
        binding: CtpRuntimeSimNowCredentialBinding,
        instrument_id: str,
        exchange_id: str,
        runtime_order_id: str,
        managed_intent_id: str,
        runtime_action_id: str | None,
        managed_cancel_intent_id: str | None,
        preflight_epoch: int,
    ) -> None:
        self._seal = _CTP_SIMNOW_WRITE_AUTHORIZATION_SEAL
        self._client_ref = weakref.ref(client)
        self._capability = capability
        self._operation = operation
        self._td_front = binding.td_front
        self._md_front = (
            client._bound_md_front if client._bound_md_front is not None else binding.md_front
        )
        self._environment_profile = (
            client.ctp_env_profile
            if client.ctp_env_profile is not None
            else binding.environment_profile
        )
        self._account_fingerprint = f"acct_{client._account_fingerprint}"
        self._trading_day = client._trading_day
        self._connection_generation = client._connection_generation
        self._instrument_id = instrument_id
        self._exchange_id = exchange_id
        self._runtime_order_id = runtime_order_id
        self._managed_intent_id = managed_intent_id
        self._runtime_action_id = runtime_action_id
        self._managed_cancel_intent_id = managed_cancel_intent_id
        self._preflight_epoch = preflight_epoch
        self._used = False


class _CtpDirectNativeWriteAuthorization:
    """One-use snapshot binding direct ReqOrder writes to the admitted session."""

    __slots__ = (
        "_seal",
        "_client_ref",
        "_capability",
        "_api",
        "_proof",
        "_proof_sha256",
        "_preflight_epoch",
        "_operation",
        "_instrument_id",
        "_exchange_id",
        "_request_id",
        "_native_field",
        "_field_identity",
        "_user_id",
        "_connection_generation",
        "_native_api_generation",
        "_account_fingerprint",
        "_trading_day",
        "_bound_front",
        "_bound_md_front",
        "_session_native_front",
        "_direct_sim_admission_profile",
        "_environment_profile",
        "_ctp_environment_profile",
        "_runtime_simnow_credential_binding",
        "_used",
    )

    def __init__(
        self,
        *,
        client: object,
        capability: object,
        api: Any,
        operation: str,
        instrument_id: str,
        exchange_id: str,
        request_id: int,
        native_field: Any,
        field_identity: Any,
        user_id: str,
    ) -> None:
        self._seal = _CTP_DIRECT_NATIVE_WRITE_AUTHORIZATION_SEAL
        self._client_ref = weakref.ref(client)
        self._capability = capability
        self._api = api
        self._proof = client._execution_gate_proof
        self._proof_sha256 = client._execution_gate_proof_sha256
        self._preflight_epoch = client._execution_preflight_epoch
        self._operation = operation
        self._instrument_id = instrument_id
        self._exchange_id = exchange_id
        self._request_id = request_id
        self._native_field = native_field
        self._field_identity = field_identity
        self._user_id = user_id
        self._connection_generation = client._connection_generation
        self._native_api_generation = client._native_api_generation
        self._account_fingerprint = client._account_fingerprint
        self._trading_day = client._trading_day
        self._bound_front = client._bound_front
        self._bound_md_front = client._bound_md_front
        self._session_native_front = client._session_native_front
        self._direct_sim_admission_profile = client._direct_sim_admission_profile
        self._environment_profile = client._execution_gate_environment_profile
        self._ctp_environment_profile = client.ctp_env_profile
        self._runtime_simnow_credential_binding = client._runtime_simnow_credential_binding
        self._used = False


def _parse_utc_timestamp(value: Any) -> datetime:
    """Parse a canonical UTC timestamp from a reviewed CTP approval."""

    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("approval timestamp invalid")
    parsed = _client_attr("datetime", datetime).fromisoformat(value[:-1] + "+00:00")
    if parsed.utcoffset() != UTC.utcoffset(parsed):
        raise ValueError("approval timestamp not UTC")
    return parsed


def _validate_managed_cancel_identity(
    *,
    runtime_order_id: Any,
    managed_intent_id: Any,
    runtime_action_id: Any,
    managed_cancel_intent_id: Any,
) -> bool:
    """Recognize and validate the explicit managed-cancel opt-in tuple.

    Calls that omit all four values keep the legacy cancellation contract.
    Supplying any value opts into the stricter managed contract, so partial
    identities never fall back to the legacy target alternatives.
    """

    values = (
        runtime_order_id,
        managed_intent_id,
        runtime_action_id,
        managed_cancel_intent_id,
    )
    if all(value is None for value in values):
        return False
    if any(value is None for value in values):
        raise CtpExecutionGateError("ctp_execution_gate_managed_cancel_identity_incomplete")
    if (
        type(runtime_order_id) is not str
        or _CTP_MANAGED_RUNTIME_ORDER_ID_RE.fullmatch(runtime_order_id) is None
        or type(managed_intent_id) is not str
        or _CTP_MANAGED_INTENT_ID_RE.fullmatch(managed_intent_id) is None
        or type(runtime_action_id) is not str
        or _CTP_MANAGED_ACTION_ID_RE.fullmatch(runtime_action_id) is None
        or type(managed_cancel_intent_id) is not str
        or _CTP_MANAGED_ACTION_ID_RE.fullmatch(managed_cancel_intent_id) is None
    ):
        raise CtpExecutionGateError("ctp_execution_gate_managed_cancel_identity_invalid")
    if runtime_action_id != managed_cancel_intent_id:
        raise CtpExecutionGateError("ctp_execution_gate_managed_cancel_action_mismatch")
    if managed_cancel_intent_id == managed_intent_id:
        raise CtpExecutionGateError("ctp_execution_gate_managed_cancel_intent_reused")
    return True


def _validate_managed_cancel_target_values(
    *,
    order_ref: Any,
    order_sys_id: Any,
    exchange_id: Any,
    front_id: Any,
    session_id: Any,
) -> None:
    """Validate the I9 cancel target tuple before allocating a request ID."""

    if (
        type(order_ref) is not str
        or _CTP_MANAGED_ORDER_REF_RE.fullmatch(order_ref) is None
        or type(order_sys_id) is not str
        or _CTP_MANAGED_ORDER_SYS_ID_RE.fullmatch(order_sys_id) is None
        or type(exchange_id) is not str
        or not exchange_id
        or exchange_id != exchange_id.strip()
        or not exchange_id.isascii()
        or type(front_id) is not int
        or front_id <= 0
        or not is_ctp_session_id(session_id)
    ):
        raise CtpExecutionGateError("ctp_execution_gate_managed_cancel_target_incomplete")


def _validate_managed_cancel_native_fields(
    snapshot: _ManagedOrderActionFieldSnapshot,
    request_id: int,
) -> None:
    """Require the complete SDK native-field target consumed by the I9 mapper."""

    identity = snapshot.identity
    if (
        type(snapshot.request_id_value) is not int
        or snapshot.request_id_value != request_id
        or identity.field_request_id != request_id
        or type(snapshot.front_id_value) is not int
        or identity.front_id is None
        or identity.front_id <= 0
        or type(snapshot.session_id_value) is not int
        or not is_ctp_session_id(identity.session_id)
        or type(snapshot.order_action_ref_value) is not int
        or snapshot.order_action_ref_value != request_id
        or _CTP_MANAGED_ORDER_REF_RE.fullmatch(identity.order_ref) is None
        or _CTP_MANAGED_ORDER_SYS_ID_RE.fullmatch(identity.order_sys_id) is None
        or not identity.exchange_id
        or identity.exchange_id != identity.exchange_id.strip()
        or not identity.exchange_id.isascii()
        or not identity.instrument_id
        or identity.action_flag != "0"
        or _CTP_MANAGED_NATIVE_ACTION_REF_RE.fullmatch(identity.order_action_ref) is None
        or identity.order_action_ref != str(request_id)
    ):
        raise CtpExecutionGateError("ctp_execution_gate_managed_cancel_target_invalid")


def _copy_managed_order_action_field(
    template: Any,
    snapshot: _ManagedOrderActionFieldSnapshot,
) -> Any:
    """Build a detached native field exclusively from the validated snapshot."""

    identity = snapshot.identity
    try:
        detached = type(template)()
        if detached is template:
            raise TypeError("native field constructor did not create a distinct object")
        values = {
            "BrokerID": identity.broker_id,
            "InvestorID": identity.investor_id,
            "UserID": snapshot.user_id,
            "InstrumentID": identity.instrument_id,
            "ExchangeID": identity.exchange_id,
            "OrderRef": identity.order_ref,
            "OrderSysID": identity.order_sys_id,
            "FrontID": snapshot.front_id_value,
            "SessionID": snapshot.session_id_value,
            "RequestID": snapshot.request_id_value,
            "OrderActionRef": snapshot.order_action_ref_value,
            "ActionFlag": identity.action_flag,
        }
        for name, value in values.items():
            setattr(detached, name, value)
    except Exception as exc:
        raise CtpExecutionGateError(
            "ctp_execution_gate_managed_cancel_native_snapshot_unavailable"
        ) from exc
    if _managed_order_action_field_snapshot(detached) != snapshot:
        raise CtpExecutionGateError("ctp_execution_gate_managed_cancel_native_snapshot_mismatch")
    return detached


class CtpNativeCallbackConsumerError(RuntimeError):
    """Fail-closed rejection from the source callback-event consumer lease."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class _NativeCallbackEventConsumerToken:
    """Identity-only capability for one source callback queue consumer."""

    __slots__ = ("__weakref__",)


@dataclass
class _NativeCallbackEventConsumerLease:
    token: _NativeCallbackEventConsumerToken
    source_instance_id: str
    native_client_epoch: str
    native_api_source_id: str
    native_api_generation: int
    queue_generation: int
    waiting: bool = False
    revoked: bool = False


# These objects deliberately have no public construction or retrieval API.
# A bare ``object()`` (or a mapping reconstructed from session-state fields)
# must never become a CTP write credential.  The parent SDK receives an owner
# capability through its private feed handshake and uses it only to install
# the managed gate.  The two one-shot grants below carry the mutable proof
# state; the capability itself is intentionally insufficient to arm orders or
# confirm settlement.
_CTP_CORE_EXECUTION_AUTHORITY_SEAL = object()
_CTP_EXECUTION_AUTHORIZATION_SEAL = object()


class _CtpCoreExecutionAuthority:
    """Opaque owner capability accepted only by the managed CTP boundary."""

    __slots__ = ("_seal", "_test_only")

    def __init__(self, seal: object, *, test_only: bool = False) -> None:
        if seal is not _CTP_CORE_EXECUTION_AUTHORITY_SEAL:
            raise CtpExecutionGateError("ctp_execution_gate_capability_required")
        self._seal = seal
        self._test_only = test_only


def _issue_ctp_execution_authority_for_core() -> object:
    """Private core/test seam; it is not part of the public feed contract.

    Production callers have no public route to this function.  It exists so
    the owning SDK can install a process-local capability before it exposes a
    CTP feed and so offline contract tests can exercise the native boundary.
    """

    return _CtpCoreExecutionAuthority(_CTP_CORE_EXECUTION_AUTHORITY_SEAL)


def _issue_ctp_execution_authority_for_test() -> object:
    """Private offline-test seam for exercising managed native transitions.

    This is intentionally separate from the parent/core issuer.  Only this
    marker permits compatibility construction of a one-shot token from a
    fixture mapping; a production core capability never does.
    """

    return _CtpCoreExecutionAuthority(_CTP_CORE_EXECUTION_AUTHORITY_SEAL, test_only=True)


def _is_ctp_core_execution_authority(value: object) -> bool:
    return bool(
        type(value) is _CtpCoreExecutionAuthority
        and getattr(value, "_seal", None) is _CTP_CORE_EXECUTION_AUTHORITY_SEAL
    )


def _is_ctp_test_execution_authority(value: object) -> bool:
    return bool(
        _is_ctp_core_execution_authority(value) and getattr(value, "_test_only", False) is True
    )


class _CtpExecutionAuthorization:
    """Native one-shot order-arm authorization, owned by one TraderClient."""

    __slots__ = (
        "_seal",
        "_client_ref",
        "_capability",
        "_proof",
        "_environment_profile",
        "_strategy_identity_sha256",
        "_execution_cycle_id",
        "_preflight_epoch",
        "_used",
    )

    def __init__(
        self,
        *,
        client: object,
        capability: object,
        proof: Mapping[str, Any],
        environment_profile: str,
        strategy_identity_sha256: str,
        execution_cycle_id: str,
        preflight_epoch: int,
    ) -> None:
        self._seal = _CTP_EXECUTION_AUTHORIZATION_SEAL
        self._client_ref = weakref.ref(client)
        self._capability = capability
        self._proof = dict(proof)
        self._environment_profile = environment_profile
        self._strategy_identity_sha256 = strategy_identity_sha256
        self._execution_cycle_id = execution_cycle_id
        self._preflight_epoch = preflight_epoch
        self._used = False


class _CtpSettlementAuthorization:
    """Native one-shot settlement-confirm authorization with a fixed budget."""

    __slots__ = (
        "_seal",
        "_client_ref",
        "_capability",
        "_account_fingerprint",
        "_trading_day",
        "_connection_generation",
        "_environment_profile",
        "_scope",
        "_budget",
        "_used",
        "_native_api",
        "_native_spi",
        "_native_entered",
        "_observation_check",
        "_observation_consume",
    )

    def __init__(
        self,
        *,
        client: object,
        capability: object,
        account_fingerprint: str,
        trading_day: str,
        connection_generation: int,
        environment_profile: str,
        scope: str,
        budget: int,
        observation_check: Callable[[], None] | None = None,
        observation_consume: Callable[[], None] | None = None,
    ) -> None:
        self._seal = _CTP_EXECUTION_AUTHORIZATION_SEAL
        self._client_ref = weakref.ref(client)
        self._capability = capability
        self._account_fingerprint = account_fingerprint
        self._trading_day = trading_day
        self._connection_generation = connection_generation
        self._environment_profile = environment_profile
        self._scope = scope
        self._budget = budget
        self._used = False
        self._native_api = client._api
        self._native_spi = client._spi
        self._native_entered = False
        self._observation_check = observation_check
        self._observation_consume = observation_consume


class _ManagedTraderApiView:
    """Dynamically expose the current native API through the managed gate."""

    def __init__(self, client: Any) -> None:
        # Keep no native API reference here.  A caller may cache this view or a
        # Req* callable before the SDK configures the gate; every invocation
        # must still observe the client's current API and gate state.
        self.__client_ref = weakref.ref(client)

    def __getattr__(self, name: str) -> Any:
        client = self.__client_ref()
        if client is None:
            raise CtpExecutionGateError("ctp_execution_gate_client_unavailable")
        if name.startswith("Req"):

            def invoke(*args: Any, **kwargs: Any) -> Any:
                current = self.__client_ref()
                if current is None:
                    raise CtpExecutionGateError("ctp_execution_gate_client_unavailable")
                return current._invoke_public_api_request(name, args, kwargs)

            return invoke
        value = client._get_public_api_attribute(name)
        if callable(value):

            def invoke(*args: Any, **kwargs: Any) -> Any:
                current = self.__client_ref()
                if current is None:
                    raise CtpExecutionGateError("ctp_execution_gate_client_unavailable")
                return current._invoke_public_api_callable(name, args, kwargs)

            return invoke
        return value


def _is_execution_gate_bundle(proof: Any) -> bool:
    return bool(
        isinstance(proof, Mapping)
        and proof.get("scope_version") == _CTP_EXECUTION_GATE_BUNDLE_SCOPE_VERSION
        and isinstance(proof.get("authorized_instruments"), (list, tuple))
    )


def _execution_gate_instruments(proof: Mapping[str, Any] | None) -> tuple[str, ...]:
    if not isinstance(proof, Mapping):
        return ()
    if _is_execution_gate_bundle(proof):
        return tuple(proof["authorized_instruments"])
    instrument = proof.get("instrument")
    return (instrument,) if isinstance(instrument, str) else ()


def _canonical_execution_gate_instrument(
    proof: Mapping[str, Any] | None,
    value: Any,
    exchange_id: Any = None,
    *,
    native_wire: bool = False,
) -> str:
    if _is_execution_gate_bundle(proof):
        if native_wire:
            return _canonical_ctp_bundle_wire_instrument(value, exchange_id)
        return canonical_ctp_bundle_instrument(value, exchange_id)
    return canonical_ctp_instrument(value, exchange_id)


def _execution_gate_proof(value: Any) -> tuple[dict[str, Any], str]:
    fields = set(value) if isinstance(value, Mapping) else set()
    is_bundle = fields == set(_CTP_EXECUTION_GATE_BUNDLE_PROOF_FIELDS)
    if fields == set(_CTP_EXECUTION_GATE_PROOF_FIELDS):
        proof = {field: value[field] for field in _CTP_EXECUTION_GATE_PROOF_FIELDS}
    elif is_bundle:
        proof = {field: value[field] for field in _CTP_EXECUTION_GATE_BUNDLE_PROOF_FIELDS}
    else:
        raise CtpExecutionGateError("ctp_execution_gate_invalid_proof")
    for field in (
        "account_fingerprint",
        "trading_day",
        "instrument",
        "environment_profile",
    ):
        item = proof[field]
        if not isinstance(item, str) or not item or item != item.strip():
            raise CtpExecutionGateError("ctp_execution_gate_invalid_proof")
    account_fingerprint = proof["account_fingerprint"]
    account_digest = account_fingerprint.removeprefix("acct_")
    if (
        account_fingerprint != account_fingerprint.lower()
        or not account_fingerprint.startswith("acct_")
        or len(account_digest) != 16
        or any(char not in "0123456789abcdef" for char in account_digest)
    ):
        raise CtpExecutionGateError("ctp_execution_gate_invalid_proof")
    canonical_instrument = (
        canonical_ctp_bundle_instrument(proof["instrument"])
        if is_bundle
        else canonical_ctp_instrument(proof["instrument"])
    )
    if not canonical_instrument or canonical_instrument != proof["instrument"]:
        raise CtpExecutionGateError("ctp_execution_gate_invalid_proof")
    if is_bundle:
        authorized = proof["authorized_instruments"]
        if (
            proof.get("scope_version") != _CTP_EXECUTION_GATE_BUNDLE_SCOPE_VERSION
            or not isinstance(authorized, (list, tuple))
            or not 2 <= len(authorized) <= 3
            or any(not isinstance(item, str) for item in authorized)
        ):
            raise CtpExecutionGateError("ctp_execution_gate_invalid_proof")
        canonical_authorized = tuple(canonical_ctp_bundle_instrument(item) for item in authorized)
        if (
            any(not item for item in canonical_authorized)
            or tuple(authorized) != canonical_authorized
            or tuple(sorted(canonical_authorized)) != canonical_authorized
            or len(set(canonical_authorized)) != len(canonical_authorized)
            or len({item.partition(".")[0] for item in canonical_authorized}) != 1
            or proof["instrument"] not in canonical_authorized
        ):
            raise CtpExecutionGateError("ctp_execution_gate_invalid_proof")
        proof["authorized_instruments"] = list(canonical_authorized)
    generation = proof["connection_generation"]
    if type(generation) is not int or generation <= 0:
        raise CtpExecutionGateError("ctp_execution_gate_invalid_proof")
    try:
        parsed_day = _client_attr("datetime", datetime).strptime(proof["trading_day"], "%Y%m%d")
    except ValueError:
        raise CtpExecutionGateError("ctp_execution_gate_invalid_proof") from None
    if parsed_day.strftime("%Y%m%d") != proof["trading_day"]:
        raise CtpExecutionGateError("ctp_execution_gate_invalid_proof")
    for field in _CTP_EXECUTION_GATE_HASH_FIELDS:
        digest = proof[field]
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or digest != digest.lower()
            or any(char not in "0123456789abcdef" for char in digest)
        ):
            raise CtpExecutionGateError("ctp_execution_gate_invalid_proof")
    serialized = json.dumps(
        proof, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    return proof, hashlib.sha256(serialized).hexdigest()


def _execution_gate_reason(value: Any) -> str:
    reason = str(value or "execution_arm_revoked").strip().lower()
    return reason if _CTP_GATE_REASON_RE.fullmatch(reason) else "execution_arm_revoked"


def empty_ctp_request_counts() -> dict[str, int]:
    """Return the closed request-count schema used by strict read-only gates."""

    return dict.fromkeys(CTP_REQUEST_COUNT_KEYS, 0)
