"""Pure, structural CTP close planning.

This module deliberately sits below the SDK execution session.  It consumes a
snapshot shaped like the strict CTP position evidence and produces a bounded
set of close actions.  A caller supplied snapshot is useful for deterministic
planning tests, but it is not an issuer capability and can never make the
result execution eligible.

The implementation has no clock, environment, filesystem, network, account,
or journal access.  Both current clock readings are explicit arguments so a
session can validate the same plan against its own source immediately before
any future integration is attempted.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from types import MappingProxyType
from typing import Any

from .ctp_close_plan_validation import (
    _ACTION_KEYS,
    _DIRECTION_TO_SIDE,
    _PLAN_KEYS,
    EXECUTION_BLOCK_REASON,
    MAX_ACTIONS,
    MAX_LEGS,
    PLANNER_CAPABILITY,
    SCHEMA_VERSION,
    CtpClosePlanError,
    _clock_ns,
    _error,
    _extract_evidence,
    _format_utc,
    _normalize_request,
    _parse_utc,
    _policy_digest,
    _PositionRow,
    _request_digest,
    _validate_context,
    _validate_freeze,
    _validate_policy,
    canonical_ctp_close_plan_json,
)
from .ctp_close_plan_validation import (
    _GENERIC_EXCHANGES as _GENERIC_EXCHANGES,
)
from .ctp_close_plan_validation import (
    _SPLIT_EXCHANGES as _SPLIT_EXCHANGES,
)
from .ctp_close_plan_validation import (
    MAX_SOURCE_TTL_SECONDS as MAX_SOURCE_TTL_SECONDS,
)


def _action_without_id(
    *,
    leg: Mapping[str, Any],
    row_keys: tuple[tuple[str, Any], ...],
    source_hash: str,
    policy_id: str,
    policy_version: str,
    policy_sha: str,
    request: Mapping[str, Any],
    offset: str,
    quantity: int,
    age_allocation: Mapping[str, Any],
    expiry_utc: str,
    expiry_mono: int,
) -> dict[str, Any]:
    return {
        "leg_id": leg["leg_id"],
        "InstrumentID": leg["InstrumentID"],
        "ExchangeID": leg["ExchangeID"],
        "HedgeFlag": leg["HedgeFlag"],
        "side": _DIRECTION_TO_SIDE[leg["position_side"]][1],
        "position_side": leg["position_side"],
        "offset": offset,
        "quantity": quantity,
        "quantity_unit": "contracts",
        "source_row_keys": row_keys,
        "source_hash": source_hash,
        "policy_id": policy_id,
        "policy_version": policy_version,
        "policy_sha256": policy_sha,
        "candidate_id": request["candidate_id"],
        "candidate_sha256": request["candidate_sha256"],
        "cycle_id": request["cycle_id"],
        "execution_role": request["execution_role"],
        "age_allocation": MappingProxyType(dict(age_allocation)),
        "expires_at_utc": expiry_utc,
        "expires_monotonic_ns": expiry_mono,
    }


@dataclass(frozen=True, slots=True)
class CtpCloseAction(Mapping[str, Any]):
    """One immutable close action in a structural plan."""

    action_id: str
    leg_id: str
    InstrumentID: str
    ExchangeID: str
    HedgeFlag: str
    side: str
    position_side: str
    offset: str
    quantity: int
    quantity_unit: str
    source_row_keys: tuple[tuple[str, Any], ...]
    source_hash: str
    policy_id: str
    policy_version: str
    policy_sha256: str
    candidate_id: str
    candidate_sha256: str
    cycle_id: str
    execution_role: str
    age_allocation: Mapping[str, Any]
    expires_at_utc: str
    expires_monotonic_ns: int

    def __getitem__(self, key: str) -> Any:
        if key not in _ACTION_KEYS:
            raise KeyError(key)
        return getattr(self, key)

    def __iter__(self) -> Iterator[str]:
        return iter(_ACTION_KEYS)

    def __len__(self) -> int:
        return len(_ACTION_KEYS)

    def as_dict(self) -> dict[str, Any]:
        return {key: _plain(getattr(self, key)) for key in _ACTION_KEYS}


@dataclass(frozen=True, slots=True)
class CtpClosePlan(Mapping[str, Any]):
    """Immutable structural close plan; never an execution authorization."""

    schema_version: str
    status: str
    planner_capability: str
    execution_eligible: bool
    execution_block_reason: str
    source_binding: Mapping[str, Any]
    policy_binding: Mapping[str, Any]
    request_binding: Mapping[str, Any]
    effective_expiry: Mapping[str, Any]
    limits: Mapping[str, int]
    actions: tuple[CtpCloseAction, ...]
    fee_roles_required: tuple[str, ...]
    plan_sha256: str

    @property
    def digest(self) -> str:
        return self.plan_sha256

    @property
    def capability(self) -> str:
        return self.planner_capability

    @property
    def execution_fee_roles_required(self) -> tuple[str, ...]:
        """Compatibility spelling used by the generic-age contract."""

        return self.fee_roles_required

    def __getitem__(self, key: str) -> Any:
        if key == "capability":
            return self.planner_capability
        if key in {"execution_fee_roles_required", "fee_roles"}:
            return self.fee_roles_required
        if key == "digest":
            return self.plan_sha256
        if key not in _PLAN_KEYS:
            raise KeyError(key)
        return getattr(self, key)

    def __iter__(self) -> Iterator[str]:
        return iter(_PLAN_KEYS)

    def __len__(self) -> int:
        return len(_PLAN_KEYS)

    def as_dict(self) -> dict[str, Any]:
        return {key: _plain(getattr(self, key)) for key in _PLAN_KEYS}


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if type(value) is tuple:
        return [_plain(item) for item in value]
    return value


def _make_action(data: Mapping[str, Any], action_id: str) -> CtpCloseAction:
    return CtpCloseAction(
        action_id=action_id,
        leg_id=data["leg_id"],
        InstrumentID=data["InstrumentID"],
        ExchangeID=data["ExchangeID"],
        HedgeFlag=data["HedgeFlag"],
        side=data["side"],
        position_side=data["position_side"],
        offset=data["offset"],
        quantity=data["quantity"],
        quantity_unit=data["quantity_unit"],
        source_row_keys=tuple(data["source_row_keys"]),
        source_hash=data["source_hash"],
        policy_id=data["policy_id"],
        policy_version=data["policy_version"],
        policy_sha256=data["policy_sha256"],
        candidate_id=data["candidate_id"],
        candidate_sha256=data["candidate_sha256"],
        cycle_id=data["cycle_id"],
        execution_role=data["execution_role"],
        age_allocation=MappingProxyType(dict(data["age_allocation"])),
        expires_at_utc=data["expires_at_utc"],
        expires_monotonic_ns=data["expires_monotonic_ns"],
    )


def _validate_deadlines(
    evidence_meta: Mapping[str, Any],
    request: Mapping[str, Any],
    context: Mapping[str, Any],
    policy: Mapping[str, Any],
    *,
    now_utc: Any,
    monotonic_now: Any,
) -> tuple[datetime, int, datetime, int]:
    now = _parse_utc(now_utc, "validation now")
    now_mono = _clock_ns(monotonic_now, "validation monotonic", seconds=True)
    completed = evidence_meta["completed_at_utc"]
    completed_mono = evidence_meta["completed_monotonic_ns"]
    if now < completed or now_mono < completed_mono:
        _error("O3B_CLOCK_INVALID", "validation time precedes query completion")
    source_expiry = evidence_meta["expires_at_utc"]
    source_expiry_mono = evidence_meta["expires_monotonic_ns"]
    request_expiry = request["expires_at_utc"]
    request_expiry_mono = request["expires_monotonic_ns"]
    context_expiry = context["expires_at_utc"]
    context_expiry_mono = context["expires_monotonic_ns"]
    policy_has_expiry = "expires_at_utc" in policy
    if policy_has_expiry != ("expires_monotonic_ns" in policy):
        _error(
            "O3B_POLICY_INVALID_OR_MISMATCH",
            "policy deadline is not normalized as a pair",
        )
    for label, deadline_utc, deadline_mono in (
        ("request", request_expiry, request_expiry_mono),
        ("current context", context_expiry, context_expiry_mono),
    ):
        if deadline_utc <= completed or deadline_mono <= completed_mono:
            _error("O3B_CLOCK_INVALID", f"{label} deadline precedes completion")
        utc_delta = (deadline_utc - completed).total_seconds()
        mono_delta = (deadline_mono - completed_mono) / 1_000_000_000
        if abs(utc_delta - mono_delta) > 1e-6:
            _error("O3B_CLOCK_INVALID", f"{label} deadline clocks are not paired")
    deadlines_utc = [source_expiry, request_expiry, context_expiry]
    deadlines_mono = [source_expiry_mono, request_expiry_mono, context_expiry_mono]
    if policy_has_expiry:
        policy_expiry = policy["expires_at_utc"]
        policy_expiry_mono = policy["expires_monotonic_ns"]
        if policy_expiry <= completed or policy_expiry_mono <= completed_mono:
            _error("O3B_SOURCE_EXPIRED", "policy deadline has elapsed")
        utc_delta = (policy_expiry - completed).total_seconds()
        mono_delta = (policy_expiry_mono - completed_mono) / 1_000_000_000
        if abs(utc_delta - mono_delta) > 1e-6:
            _error("O3B_CLOCK_INVALID", "policy deadline clocks are not paired")
        deadlines_utc.append(policy_expiry)
        deadlines_mono.append(policy_expiry_mono)
    effective_utc = min(deadlines_utc)
    effective_mono = min(deadlines_mono)
    if effective_utc <= completed or effective_mono <= completed_mono:
        _error("O3B_SOURCE_EXPIRED", "effective deadline has elapsed")
    effective_ttl = (effective_utc - completed).total_seconds()
    effective_mono_ttl = (effective_mono - completed_mono) / 1_000_000_000
    if abs(effective_ttl - effective_mono_ttl) > 1e-6:
        _error("O3B_CLOCK_INVALID", "effective deadline clocks are not paired")
    if now >= effective_utc or now_mono >= effective_mono:
        _error("O3B_SOURCE_EXPIRED", "source or request deadline has elapsed")
    return effective_utc, effective_mono, now, now_mono


def _split_actions(
    leg: Mapping[str, Any],
    rows: Sequence[_PositionRow],
    request: Mapping[str, Any],
    *,
    source_hash: str,
    policy_id: str,
    policy_version: str,
    policy_sha: str,
    expiry_utc: str,
    expiry_mono: int,
) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    target = (
        leg["InstrumentID"],
        leg["ExchangeID"],
        _DIRECTION_TO_SIDE[leg["position_side"]][0],
        leg["HedgeFlag"],
    )
    matches = [
        row for row in rows if (row.instrument, row.exchange, row.direction, row.hedge) == target
    ]
    if not matches:
        if not rows:
            _error(
                "O3B_CLOSE_EXCEEDS_POSITION",
                "empty complete query has no closable position",
            )
        _error("O3B_TARGET_NOT_IN_SOURCE", "requested raw identity is absent")
    for row in matches:
        if row.position_date == "1" and row.today_position != row.position:
            _error("O3B_POSITION_ROW_INVALID", "today split row is inconsistent")
        if row.position_date == "2" and row.today_position != 0:
            _error("O3B_POSITION_ROW_INVALID", "history split row is inconsistent")
    _validate_freeze(matches)
    by_date = {row.position_date: row for row in matches}
    quantity = leg["quantity"]
    available = sum(row.position for row in matches)
    if quantity > available:
        _error("O3B_CLOSE_EXCEEDS_POSITION", "requested quantity exceeds current position")
    order = ("2", "1") if request["priority"] == "yesterday_first" else ("1", "2")
    actions: list[dict[str, Any]] = []
    remaining = quantity
    for position_date in order:
        row = by_date.get(position_date)
        if row is None:
            continue
        take = min(remaining, row.position)
        if not take:
            continue
        offset = "close_yesterday" if position_date == "2" else "close_today"
        actions.append(
            _action_without_id(
                leg=leg,
                row_keys=row.source_row_keys,
                source_hash=source_hash,
                policy_id=policy_id,
                policy_version=policy_version,
                policy_sha=policy_sha,
                request=request,
                offset=offset,
                quantity=take,
                age_allocation={
                    "today": take if position_date == "1" else 0,
                    "history": take if position_date == "2" else 0,
                },
                expiry_utc=expiry_utc,
                expiry_mono=expiry_mono,
            )
        )
        remaining -= take
    if remaining:
        _error("O3B_CLOSE_EXCEEDS_POSITION", "position split could not satisfy request")
    return actions, tuple(action["offset"] for action in actions)


def _generic_actions(
    leg: Mapping[str, Any],
    rows: Sequence[_PositionRow],
    request: Mapping[str, Any],
    *,
    source_hash: str,
    policy_id: str,
    policy_version: str,
    policy_sha: str,
    expiry_utc: str,
    expiry_mono: int,
) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    target = (
        leg["InstrumentID"],
        leg["ExchangeID"],
        _DIRECTION_TO_SIDE[leg["position_side"]][0],
        leg["HedgeFlag"],
    )
    matches = [
        row for row in rows if (row.instrument, row.exchange, row.direction, row.hedge) == target
    ]
    if not matches:
        if not rows:
            _error(
                "O3B_CLOSE_EXCEEDS_POSITION",
                "empty complete query has no closable position",
            )
        _error("O3B_TARGET_NOT_IN_SOURCE", "requested raw identity is absent")
    if len(matches) != 1 or matches[0].position_date != "1":
        _error("O3B_POSITION_ROW_INVALID", "generic policy requires one combined row")
    row = matches[0]
    _validate_freeze((row,))
    total = row.position
    today = row.today_position
    history = total - today
    quantity = leg["quantity"]
    if quantity > total:
        _error("O3B_CLOSE_EXCEEDS_POSITION", "requested quantity exceeds current position")
    today_min = max(0, quantity - history)
    today_max = min(quantity, today)
    age_request = request["generic_age_request"]
    if age_request == "only_today" and not (today_min == today_max == quantity):
        _error("O3B_GENERIC_AGE_NOT_GUARANTEED")
    if age_request == "only_yesterday" and not (today_min == today_max == 0):
        _error("O3B_GENERIC_AGE_NOT_GUARANTEED")
    allocation = {
        "today_min": today_min,
        "today_max": today_max,
        "history_equals_quantity_minus_today": True,
    }
    actions = [
        _action_without_id(
            leg=leg,
            row_keys=row.source_row_keys,
            source_hash=source_hash,
            policy_id=policy_id,
            policy_version=policy_version,
            policy_sha=policy_sha,
            request=request,
            offset="close",
            quantity=quantity,
            age_allocation=allocation,
            expiry_utc=expiry_utc,
            expiry_mono=expiry_mono,
        )
    ]
    # A generic close is always needed; a possible today allocation requires
    # its distinct fee role.  The actual venue allocation is intentionally
    # left for the later session/transport owner.
    fees = ("close", "close_today") if today_max else ("close",)
    return actions, fees


def build_ctp_close_plan(
    evidence: Any,
    request: Any,
    policy: Any,
    *,
    current_context: Mapping[str, Any],
    now_utc: Any,
    monotonic_now: Any,
) -> CtpClosePlan:
    """Build a bounded, immutable synthetic CTP close plan.

    The function intentionally accepts structural evidence mappings as well as
    O3a objects exposing the same public fields.  It never upgrades either one
    to trusted provenance, and therefore every successful result remains
    ``execution_eligible=False`` with ``STRUCTURAL_ONLY`` capability.
    """

    validated_context = _validate_context(evidence, current_context)
    validated_policy, row_model, supported_exchanges = _validate_policy(policy)
    if validated_context["native_profile"] != validated_policy["native_profile"]:
        _error("O3B_CURRENT_SCOPE_MISMATCH", "context native profile differs from policy")
    evidence_meta, rows = _extract_evidence(
        evidence, validated_context, supported_exchanges, row_model
    )
    normalized_request = _normalize_request(request, validated_context)
    for leg in normalized_request["legs"]:
        if leg["ExchangeID"] not in supported_exchanges:
            _error("O3B_POLICY_INVALID_OR_MISMATCH", "leg exchange is outside policy")
    effective_utc, effective_mono, _, _ = _validate_deadlines(
        evidence_meta,
        normalized_request,
        validated_context,
        validated_policy,
        now_utc=now_utc,
        monotonic_now=monotonic_now,
    )

    policy_sha = _policy_digest(validated_policy)
    request_sha = _request_digest(normalized_request)
    source_hash = evidence_meta["source_hash"]
    policy_version = validated_policy["version"]
    expiry_utc = _format_utc(effective_utc)
    raw_actions: list[dict[str, Any]] = []
    fee_roles: list[str] = []
    for leg in normalized_request["legs"]:
        if row_model == "split_by_position_date":
            actions, fees = _split_actions(
                leg,
                rows,
                normalized_request,
                source_hash=source_hash,
                policy_id=validated_policy["policy_id"],
                policy_version=policy_version,
                policy_sha=policy_sha,
                expiry_utc=expiry_utc,
                expiry_mono=effective_mono,
            )
        else:
            actions, fees = _generic_actions(
                leg,
                rows,
                normalized_request,
                source_hash=source_hash,
                policy_id=validated_policy["policy_id"],
                policy_version=policy_version,
                policy_sha=policy_sha,
                expiry_utc=expiry_utc,
                expiry_mono=effective_mono,
            )
        raw_actions.extend(actions)
        for fee in fees:
            if fee not in fee_roles:
                fee_roles.append(fee)
    if not raw_actions or len(raw_actions) > MAX_ACTIONS:
        _error("O3B_ACTION_LIMIT_EXCEEDED", "bounded action set violated")

    source_binding = MappingProxyType(
        {
            "source_hash": source_hash,
            "request_id": evidence_meta["request_id"],
            "account_fingerprint": validated_context["account_fingerprint"],
            "trading_day": validated_context["trading_day"],
            "connection_generation": validated_context["connection_generation"],
            "clock_domain_id": validated_context["clock_domain_id"],
            "session_binding_id": validated_context["session_binding_id"],
        }
    )
    policy_binding = MappingProxyType(
        {
            "policy_id": validated_policy["policy_id"],
            "policy_version": policy_version,
            "policy_sha256": policy_sha,
            "execution_policy_verified": False,
        }
    )
    request_binding = MappingProxyType(
        {
            "candidate_id": normalized_request["candidate_id"],
            "candidate_sha256": normalized_request["candidate_sha256"],
            "cycle_id": normalized_request["cycle_id"],
            "execution_role": normalized_request["execution_role"],
            "request_sha256": request_sha,
        }
    )
    effective_expiry = MappingProxyType(
        {
            "expires_at_utc": expiry_utc,
            "expires_monotonic_ns": effective_mono,
        }
    )
    limits = MappingProxyType({"legs_max": MAX_LEGS, "actions_max": MAX_ACTIONS})
    digest_actions = [dict(action) for action in raw_actions]
    digest_payload = {
        "schema_version": SCHEMA_VERSION,
        "execution_eligible": False,
        "source_binding": source_binding,
        "policy_binding": policy_binding,
        "request_binding": request_binding,
        "effective_expiry": effective_expiry,
        "limits": limits,
        "actions_without_action_id": digest_actions,
    }
    try:
        plan_sha = sha256(canonical_ctp_close_plan_json(digest_payload)).hexdigest()
    except CtpClosePlanError as exc:
        _error("O3B_CANONICAL_VALUE_INVALID", str(exc))
    close_actions = tuple(
        _make_action(
            raw,
            sha256(f"{plan_sha}:{index}".encode()).hexdigest(),
        )
        for index, raw in enumerate(raw_actions)
    )
    return CtpClosePlan(
        schema_version=SCHEMA_VERSION,
        status="PLANNED",
        planner_capability=PLANNER_CAPABILITY,
        execution_eligible=False,
        execution_block_reason=EXECUTION_BLOCK_REASON,
        source_binding=source_binding,
        policy_binding=policy_binding,
        request_binding=request_binding,
        effective_expiry=effective_expiry,
        limits=limits,
        actions=close_actions,
        fee_roles_required=tuple(fee_roles),
        plan_sha256=plan_sha,
    )


__all__ = [
    "CtpCloseAction",
    "CtpClosePlan",
    "CtpClosePlanError",
    "EXECUTION_BLOCK_REASON",
    "PLANNER_CAPABILITY",
    "SCHEMA_VERSION",
    "build_ctp_close_plan",
    "canonical_ctp_close_plan_json",
]
