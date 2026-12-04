"""Route-bound CTP adapters for instrument rules and order economics.

The existing order-economics capability composes an explicitly injected issuer
that owns the exact query service/session binding, margin and currency evidence,
and a current account-balance lease. Instrument-rules snapshots use a separate
optional capability on that same sealed runtime owner; it can retain verified
instrument and raw ByMoney/ByVolume facts when currency remains unavailable.
Both capabilities use the CTP native query certificate as a source join, run
only on the selected owner thread, and fail closed when their own evidence is
missing. A rules snapshot is not an order decision, reservation, or dispatch
permission. Economics decisions do not reserve cash or margin, and neither
capability makes the seven native reads an atomic exchange snapshot. There is
no default issuer.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from bt_api_base.execution_correlation_protocol import SelectedExecutionRoute
from bt_api_base.execution_economics_protocol import (
    EconomicsRevalidationStage,
    ExecutionEconomicsDecision,
    ExecutionEconomicsPort,
    ExecutionEconomicsProviderRegistryPort,
    ExecutionEconomicsRequest,
)
from bt_api_base.execution_rules_protocol import (
    InstrumentExecutionRulesSnapshot,
)
from bt_api_base.managed_execution_runtime_protocol import OwnerThreadCallError
from bt_api_base.market_protocol import MarketInstrumentKey

from .execution_economics_validation import (
    _CTP_FUTURE_ROUTE,
    _MAX_RETAINED_DECISIONS,
    _MAX_RETAINED_RULE_SNAPSHOTS,
    _RULES_HEDGE_CLASSES,
    CtpExecutionEconomicsEvidence,
    CtpExecutionEconomicsEvidenceIssuer,
    CtpExecutionRulesSnapshotError,
    CtpExecutionRulesSnapshotEvidence,
    CtpExecutionRulesSnapshotEvidenceIssuer,
    _decision_from_evidence,
    _economics_issuer_shape_is_valid,
    _issuer_shape_is_valid,
    _request_route_matches,
    _rules_instrument_matches_route,
    _rules_snapshot_issuer_shape_is_valid,
    _same_route_and_context,
    _unavailable_decision,
    _validate_evidence,
    _validate_rules_snapshot_evidence,
)
from .execution_economics_validation import (
    CtpExecutionEconomicsError as CtpExecutionEconomicsError,
)

__all__ = [
    "CtpExecutionEconomicsEvidence",
    "CtpExecutionEconomicsEvidenceIssuer",
    "CtpExecutionEconomicsOwner",
    "CtpExecutionRulesSnapshotError",
    "CtpExecutionRulesSnapshotEvidence",
    "CtpExecutionRulesSnapshotEvidenceIssuer",
    "register_ctp_execution_economics_provider",
]


@dataclass(frozen=True, repr=False)
class _IssuedDecision:
    request: ExecutionEconomicsRequest = field(repr=False, compare=False)
    decision: ExecutionEconomicsDecision = field(repr=False, compare=False)
    evidence: CtpExecutionEconomicsEvidence = field(repr=False, compare=False)


class _CtpExecutionRulesSnapshotReceipt:
    """Opaque token with no attributes that could expose private evidence."""

    __slots__ = ()


@dataclass(frozen=True, repr=False, eq=False)
class _IssuedRulesSnapshot:
    snapshot: InstrumentExecutionRulesSnapshot = field(repr=False, compare=False)
    instrument: MarketInstrumentKey = field(repr=False, compare=False)
    hedge_class: str
    evidence: CtpExecutionRulesSnapshotEvidence = field(repr=False, compare=False)
    receipt: _CtpExecutionRulesSnapshotReceipt = field(repr=False, compare=False)


class CtpExecutionEconomicsOwner:
    """CTP-owned adapter for optional rules and economics issuer capabilities.

    Construct this object in the trusted CTP dependency factory with the exact
    issuer placed in ``CtpOrderProviderRuntimeContext.execution_economics_issuer``.
    The issuer may implement order economics, instrument-rules snapshots, or
    both. Complete order economics additionally requires the issuer's exact
    ``economics_source_ready() is True`` marker, which must be backed by its
    required source evidence; method shape alone is not capability evidence.
    The provider registries bind this same owner to one exact selected route.
    Missing capability, invalid seal, callback timeout, or source uncertainty
    fails closed. No query is made on the caller thread.
    """

    def __init__(self, issuer: object) -> None:
        if not _issuer_shape_is_valid(issuer):
            raise TypeError("issuer must implement a supported CTP evidence capability")
        self._issuer = issuer
        self._supports_economics = _economics_issuer_shape_is_valid(issuer)
        self._supports_rules_snapshots = _rules_snapshot_issuer_shape_is_valid(issuer)
        self._lock = threading.RLock()
        self._route: SelectedExecutionRoute | None = None
        self._runtime_context: object | None = None
        self._issued: OrderedDict[str, _IssuedDecision] = OrderedDict()
        self._issued_rules: OrderedDict[int, _IssuedRulesSnapshot] = OrderedDict()

    def __repr__(self) -> str:
        return "<CTP execution economics owner>"

    def _bind_selected_route(
        self,
        route: SelectedExecutionRoute,
        runtime_context: object,
    ) -> bool:
        if type(route) is not SelectedExecutionRoute or route.exchange_name != _CTP_FUTURE_ROUTE:
            return False
        if not self._call_on_owner_thread(
            route,
            runtime_context,
            lambda: self._validate_runtime_context_on_owner_thread(route, runtime_context),
        ):
            return False
        with self._lock:
            if self._runtime_context is None:
                self._route = route
                self._runtime_context = runtime_context
                return True
            return _same_route_and_context(
                self._route,
                self._runtime_context,
                route,
                runtime_context,
            )

    def evaluate_order_economics(
        self,
        request: ExecutionEconomicsRequest,
    ) -> ExecutionEconomicsDecision:
        if type(request) is not ExecutionEconomicsRequest:
            raise TypeError("request must be an ExecutionEconomicsRequest")
        if not self._supports_economics:
            return _unavailable_decision(request, "CTP_ECONOMICS_EVIDENCE_UNAVAILABLE")
        route, context = self._bound_pair()
        if route is None or context is None:
            return _unavailable_decision(request, "CTP_ECONOMICS_RUNTIME_UNAVAILABLE")
        try:
            result = self._call_on_owner_thread(
                route,
                context,
                lambda: self._evaluate_on_owner_thread(request, route, context),
            )
        except Exception:
            return _unavailable_decision(request, "CTP_ECONOMICS_EVIDENCE_UNAVAILABLE")
        if type(result) is not ExecutionEconomicsDecision or result.request is not request:
            return _unavailable_decision(request, "CTP_ECONOMICS_EVIDENCE_UNAVAILABLE")
        return result

    def revalidate_order_economics(
        self,
        request: ExecutionEconomicsRequest,
        decision: ExecutionEconomicsDecision,
        *,
        stage: EconomicsRevalidationStage,
    ) -> bool:
        if (
            type(request) is not ExecutionEconomicsRequest
            or type(decision) is not ExecutionEconomicsDecision
            or decision.request is not request
            or type(stage) is not str
            or stage not in {"claim", "dispatch"}
            or decision.status != "accepted"
            or not self._supports_economics
        ):
            return False
        route, context = self._bound_pair()
        if route is None or context is None:
            return False
        try:
            result = self._call_on_owner_thread(
                route,
                context,
                lambda: self._revalidate_on_owner_thread(
                    request,
                    decision,
                    stage,
                    route,
                    context,
                ),
            )
        except Exception:
            return False
        return type(result) is bool and result is True

    def execution_rules_snapshot(
        self,
        instrument: MarketInstrumentKey,
        *,
        hedge_class: str,
    ) -> InstrumentExecutionRulesSnapshot:
        """Issue exact current neutral facts for one instrument and hedge class."""

        if (
            type(instrument) is not MarketInstrumentKey
            or type(hedge_class) is not str
            or hedge_class not in _RULES_HEDGE_CLASSES
        ):
            raise CtpExecutionRulesSnapshotError("rules_snapshot_request_invalid")
        if not self._supports_rules_snapshots:
            raise CtpExecutionRulesSnapshotError("rules_snapshot_unavailable")
        route, context = self._bound_pair()
        if route is None or context is None:
            raise CtpExecutionRulesSnapshotError("rules_snapshot_unavailable")
        result = self._call_on_owner_thread(
            route,
            context,
            lambda: self._execution_rules_snapshot_on_owner_thread(
                instrument,
                hedge_class,
                route,
                context,
            ),
        )
        if type(result) is CtpExecutionRulesSnapshotError:
            raise result
        if (
            type(result) is not InstrumentExecutionRulesSnapshot
            or result.facts.instrument is not instrument
            or result.facts.hedge_class != hedge_class
        ):
            raise CtpExecutionRulesSnapshotError("rules_snapshot_unavailable")
        return result

    def validate_execution_rules_snapshot(
        self,
        snapshot: InstrumentExecutionRulesSnapshot,
        *,
        now_utc: datetime,
    ) -> bool:
        """Validate this exact SDK-issued receipt using the provider's own clock."""

        if (
            type(snapshot) is not InstrumentExecutionRulesSnapshot
            or type(now_utc) is not datetime
            or now_utc.tzinfo is None
            or now_utc.utcoffset() != UTC.utcoffset(now_utc)
            or not self._supports_rules_snapshots
        ):
            return False
        route, context = self._bound_pair()
        if route is None or context is None:
            return False
        result = self._call_on_owner_thread(
            route,
            context,
            lambda: self._validate_execution_rules_snapshot_on_owner_thread(
                snapshot,
                now_utc,
                route,
                context,
            ),
        )
        return type(result) is bool and result is True

    def _execution_rules_snapshot_on_owner_thread(
        self,
        instrument: MarketInstrumentKey,
        hedge_class: str,
        route: SelectedExecutionRoute,
        runtime_context: object,
    ) -> object:
        if (
            self._supports_rules_snapshots is not True
            or self._validate_runtime_context_on_owner_thread(route, runtime_context) is not True
            or not _rules_instrument_matches_route(instrument, route)
        ):
            return CtpExecutionRulesSnapshotError("rules_snapshot_unavailable")
        try:
            evidence = self._issuer.collect_instrument_rules_snapshot(
                instrument,
                hedge_class=hedge_class,
                route=route,
                runtime_context=runtime_context,
            )
            if type(evidence) is not CtpExecutionRulesSnapshotEvidence:
                return CtpExecutionRulesSnapshotError("rules_snapshot_unavailable")
            observed_now = datetime.now(UTC)
            _validate_rules_snapshot_evidence(
                instrument,
                hedge_class,
                evidence,
                route,
                observed_now,
            )
            valid = self._issuer.validate_instrument_rules_snapshot(
                instrument,
                evidence,
                hedge_class=hedge_class,
                route=route,
                runtime_context=runtime_context,
                now_utc=observed_now,
            )
            if type(valid) is not bool or valid is not True:
                return CtpExecutionRulesSnapshotError("rules_snapshot_unavailable")
            if self._validate_runtime_context_on_owner_thread(route, runtime_context) is not True:
                return CtpExecutionRulesSnapshotError("rules_snapshot_unavailable")
            final_now = datetime.now(UTC)
            _validate_rules_snapshot_evidence(
                instrument,
                hedge_class,
                evidence,
                route,
                final_now,
            )
            snapshot = InstrumentExecutionRulesSnapshot(
                facts=evidence.facts,
                receipt=_CtpExecutionRulesSnapshotReceipt(),
            )
        except CtpExecutionRulesSnapshotError as exc:
            return exc
        except Exception:
            return CtpExecutionRulesSnapshotError("rules_snapshot_evidence_invalid")

        with self._lock:
            insertion_now = datetime.now(UTC)
            try:
                _validate_rules_snapshot_evidence(
                    instrument,
                    hedge_class,
                    evidence,
                    route,
                    insertion_now,
                )
            except Exception:
                return CtpExecutionRulesSnapshotError("rules_snapshot_unavailable")
            _purge_expired_rules(self._issued_rules, insertion_now)
            if len(self._issued_rules) >= _MAX_RETAINED_RULE_SNAPSHOTS:
                return CtpExecutionRulesSnapshotError("rules_snapshot_capacity_exhausted")
            self._issued_rules[id(snapshot)] = _IssuedRulesSnapshot(
                snapshot=snapshot,
                instrument=instrument,
                hedge_class=hedge_class,
                evidence=evidence,
                receipt=snapshot.receipt,
            )
        return snapshot

    def _validate_execution_rules_snapshot_on_owner_thread(
        self,
        snapshot: InstrumentExecutionRulesSnapshot,
        caller_now_utc: datetime,
        route: SelectedExecutionRoute,
        runtime_context: object,
    ) -> bool:
        del caller_now_utc  # Caller clocks cannot extend or shorten provider authority.
        if self._validate_runtime_context_on_owner_thread(route, runtime_context) is not True:
            return False
        with self._lock:
            issued = self._issued_rules.get(id(snapshot))
        if (
            issued is None
            or issued.snapshot is not snapshot
            or issued.receipt is not snapshot.receipt
            or issued.instrument is not snapshot.facts.instrument
            or issued.hedge_class != snapshot.facts.hedge_class
            or issued.evidence.facts is not snapshot.facts
        ):
            return False
        try:
            trusted_now = datetime.now(UTC)
            _validate_rules_snapshot_evidence(
                issued.instrument,
                issued.hedge_class,
                issued.evidence,
                route,
                trusted_now,
            )
            valid = self._issuer.validate_instrument_rules_snapshot(
                issued.instrument,
                issued.evidence,
                hedge_class=issued.hedge_class,
                route=route,
                runtime_context=runtime_context,
                now_utc=trusted_now,
            )
            if type(valid) is not bool or valid is not True:
                return False
            if self._validate_runtime_context_on_owner_thread(route, runtime_context) is not True:
                return False
            final_now = datetime.now(UTC)
            _validate_rules_snapshot_evidence(
                issued.instrument,
                issued.hedge_class,
                issued.evidence,
                route,
                final_now,
            )
        except Exception:
            return False
        return True

    def _bound_pair(self) -> tuple[SelectedExecutionRoute | None, object | None]:
        with self._lock:
            return self._route, self._runtime_context

    def _call_on_owner_thread(
        self,
        route: SelectedExecutionRoute,
        runtime_context: object,
        callback: Any,
    ) -> Any:
        invoker = getattr(runtime_context, "owner_thread_invoker", None)
        timeout = getattr(runtime_context, "owner_call_timeout_seconds", None)
        if invoker is None or type(timeout) not in (int, float) or isinstance(timeout, bool):
            return False

        def checked_callback() -> Any:
            if self._validate_runtime_context_on_owner_thread(route, runtime_context) is not True:
                return False
            return callback()

        try:
            return invoker.call_on_owner_thread(
                checked_callback,
                timeout_seconds=float(timeout),
            )
        except OwnerThreadCallError:
            # After-start timeout is uncertain. This operation is read-only;
            # never retry the callback or substitute its evidence.
            return False
        except Exception:
            return False

    def _validate_runtime_context_on_owner_thread(
        self,
        route: SelectedExecutionRoute,
        runtime_context: object,
    ) -> bool:
        try:
            from bt_api_ctp.ctp.client import TraderClient
            from bt_api_ctp.feeds.live_ctp_feed import (
                CtpRequestDataFuture,
                _CtpRuntimeOwnedRequestFeedBinding,
            )
            from bt_api_ctp.order_provider import CtpOrderProviderRuntimeContext

            feed = route.client
            if (
                route.exchange_name != _CTP_FUTURE_ROUTE
                or type(runtime_context) is not CtpOrderProviderRuntimeContext
                or type(feed) is not CtpRequestDataFuture
                or runtime_context.runtime_binding is None
                or type(runtime_context.runtime_binding) is not _CtpRuntimeOwnedRequestFeedBinding
                or runtime_context.execution_economics_owner is not self
                or runtime_context.execution_economics_issuer is not self._issuer
                or runtime_context.scope is None
                or route.environment != "demo"
                or getattr(runtime_context.scope, "environment", None) != "simulation"
                or feed._connected is not True
            ):
                return False
            trader = feed.trader_client
            if type(trader) is not TraderClient:
                return False
            if (
                runtime_context.runtime_binding.validate_provider_context(
                    runtime_context,
                    exchange_name=_CTP_FUTURE_ROUTE,
                    selected_feed=feed,
                    trader_client=trader,
                )
                is not True
            ):
                return False
            return (
                self._issuer.is_bound_to(
                    route=route,
                    runtime_context=runtime_context,
                )
                is True
            )
        except Exception:
            return False

    def _evaluate_on_owner_thread(
        self,
        request: ExecutionEconomicsRequest,
        route: SelectedExecutionRoute,
        runtime_context: object,
    ) -> ExecutionEconomicsDecision:
        if self._validate_runtime_context_on_owner_thread(route, runtime_context) is not True:
            return _unavailable_decision(request, "CTP_ECONOMICS_RUNTIME_UNAVAILABLE")
        if _request_route_matches(request, route) is not True:
            return _unavailable_decision(request, "CTP_ECONOMICS_REQUEST_ROUTE_MISMATCH")
        try:
            evidence = self._issuer.collect_evidence(
                request,
                route=route,
                runtime_context=runtime_context,
            )
        except Exception:
            evidence = None
        if type(evidence) is not CtpExecutionEconomicsEvidence:
            return _unavailable_decision(request, "CTP_ECONOMICS_EVIDENCE_UNAVAILABLE")
        try:
            # Capture the comparison time after all source reads have returned.
            # Native query completion and snapshot observation timestamps must
            # not be compared against a clock sampled before those reads.
            validation_now = datetime.now(UTC)
            _validate_evidence(request, evidence, route, validation_now)
            valid = self._issuer.validate_evidence(
                request,
                evidence,
                route=route,
                runtime_context=runtime_context,
            )
        except Exception:
            return _unavailable_decision(request, "CTP_ECONOMICS_EVIDENCE_UNAVAILABLE")
        if type(valid) is not bool or valid is not True:
            return _unavailable_decision(request, "CTP_ECONOMICS_EVIDENCE_UNAVAILABLE")
        if self._validate_runtime_context_on_owner_thread(route, runtime_context) is not True:
            return _unavailable_decision(request, "CTP_ECONOMICS_RUNTIME_UNAVAILABLE")

        try:
            decision_now = datetime.now(UTC)
            # The issuer's validation may itself take time. Recheck freshness
            # immediately before creating and retaining the returned decision.
            _validate_evidence(request, evidence, route, decision_now)
            decision = _decision_from_evidence(request, evidence, decision_now)
        except Exception:
            return _unavailable_decision(request, "CTP_ECONOMICS_EVIDENCE_UNAVAILABLE")
        if decision.status != "accepted":
            return decision

        lease_ref = decision.lease_ref
        if lease_ref is None:
            return _unavailable_decision(request, "CTP_ECONOMICS_EVIDENCE_UNAVAILABLE")
        with self._lock:
            _purge_expired(self._issued, decision_now)
            if len(self._issued) >= _MAX_RETAINED_DECISIONS:
                return _unavailable_decision(request, "CTP_ECONOMICS_CAPACITY_EXHAUSTED")
            if lease_ref in self._issued:
                return _unavailable_decision(request, "CTP_ECONOMICS_EVIDENCE_UNAVAILABLE")
            self._issued[lease_ref] = _IssuedDecision(request, decision, evidence)
        return decision

    def _revalidate_on_owner_thread(
        self,
        request: ExecutionEconomicsRequest,
        decision: ExecutionEconomicsDecision,
        stage: EconomicsRevalidationStage,
        route: SelectedExecutionRoute,
        runtime_context: object,
    ) -> bool:
        now = datetime.now(UTC)
        if self._validate_runtime_context_on_owner_thread(route, runtime_context) is not True:
            return False
        if _request_route_matches(request, route) is not True:
            return False
        lease_ref = decision.lease_ref
        if lease_ref is None:
            return False
        with self._lock:
            issued = self._issued.get(lease_ref)
        if (
            issued is None
            or issued.request is not request
            or issued.decision is not decision
            or decision.status != "accepted"
        ):
            return False
        try:
            _validate_evidence(request, issued.evidence, route, now)
            expected = _decision_from_evidence(request, issued.evidence, now)
            if expected != decision or expected.status != "accepted":
                return False
            valid = self._issuer.revalidate_evidence(
                request,
                decision,
                issued.evidence,
                stage=stage,
                route=route,
                runtime_context=runtime_context,
            )
        except Exception:
            return False
        if type(valid) is not bool or valid is not True:
            return False
        if self._validate_runtime_context_on_owner_thread(route, runtime_context) is not True:
            return False
        try:
            # A provider check can involve several current-source reads. Do
            # not let a lease that expired during that check return as valid.
            final_now = datetime.now(UTC)
            _validate_evidence(request, issued.evidence, route, final_now)
            final_expected = _decision_from_evidence(request, issued.evidence, final_now)
        except Exception:
            return False
        return final_expected == decision and final_expected.status == "accepted"


def _create_ctp_execution_economics_owner(
    route: SelectedExecutionRoute,
) -> ExecutionEconomicsPort | None:
    """Return only the runtime-sealed owner already held by this CTP route."""

    if type(route) is not SelectedExecutionRoute or route.exchange_name != _CTP_FUTURE_ROUTE:
        return None
    try:
        from bt_api_ctp.order_provider import CtpOrderProviderRuntimeContext

        context = route.execution_context
        if type(context) is not CtpOrderProviderRuntimeContext:
            return None
        owner = context.execution_economics_owner
        issuer = context.execution_economics_issuer
        if (
            type(owner) is not CtpExecutionEconomicsOwner
            or owner._issuer is not issuer
            or owner._bind_selected_route(route, context) is not True
        ):
            return None
        return owner
    except Exception:
        return None


def register_ctp_execution_economics_provider(
    registry: ExecutionEconomicsProviderRegistryPort,
) -> None:
    """Register the CTP economics owner factory for the exact futures route."""

    if not isinstance(registry, ExecutionEconomicsProviderRegistryPort):
        raise TypeError("registry must satisfy ExecutionEconomicsProviderRegistryPort")
    registry.register(_CTP_FUTURE_ROUTE, _create_ctp_execution_economics_owner)


def _purge_expired(issued: OrderedDict[str, _IssuedDecision], now: datetime) -> None:
    for lease_ref, record in tuple(issued.items()):
        expiry = record.decision.expires_at_utc
        if expiry is None or now >= expiry:
            issued.pop(lease_ref, None)


def _purge_expired_rules(
    issued: OrderedDict[int, _IssuedRulesSnapshot],
    now: datetime,
) -> None:
    for snapshot_id, record in tuple(issued.items()):
        expiry = record.snapshot.facts.expires_at_utc
        if expiry is None or now >= expiry:
            issued.pop(snapshot_id, None)
