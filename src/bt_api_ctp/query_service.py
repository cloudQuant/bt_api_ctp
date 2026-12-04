"""Provider-neutral query snapshots over one sealed CTP trader session.

This service owns the CTP request-family mapping, response validation,
normalization into published ``bt_api_base`` records, and snapshot freshness
leases. Provider-native rows and session identities never cross its boundary.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from bt_api_base.execution_correlation_protocol import (
    ManagedOrderObservationIssuer,
    OrderCorrelation,
)
from bt_api_base.market_protocol import MarketInstrumentKey
from bt_api_base.query_protocol import (
    ProviderQueryPort,
    QueryBatchReceipt,
    QueryCompleteness,
    QueryRequest,
    QuerySnapshot,
    QuerySnapshotLease,
)

# CTP-Q02-03: stateless request/filter validation moved to
# ``bt_api_ctp._query_validation``; the same objects are bound here under the
# old names so callers keep working.  The service still owns the RLock, batch
# ordering, lease and snapshot projection.
from bt_api_ctp._query_validation import (
    _valid_filter_text as _valid_filter_text,
)
from bt_api_ctp._query_validation import (
    _valid_text_sequence as _valid_text_sequence,
)
from bt_api_ctp._query_validation import (
    _validate_futures_filter_shape as _validate_futures_filter_shape,
)
from bt_api_ctp._query_validation import (
    _validate_requests as _validate_requests,
)
from bt_api_ctp.ctp.client import TraderClient
from bt_api_ctp.execution_query_projection import (
    CtpExecutionQueryProjector,
)
from bt_api_ctp.query import (
    QueryResult,
)
from bt_api_ctp.registered_sim_session import (
    CtpQuerySessionBinding,
    CtpQuerySessionBindingError,
    capture_query_session,
    validate_query_session,
)

from .query_service_projection import (
    _CTP_FUTURE_ROUTE,
    _MAX_RETAINED_LEASES,
    _UTC,
    CtpProviderQueryError,
    _CtpProviderQueryProjectionMixin,
    _LeaseEvidence,
    _ReceiptEvidence,
    _require_utc,
    _SnapshotEvidence,
)
from .query_service_projection import (
    _FUTURES_FAMILIES as _FUTURES_FAMILIES,
)
from .query_service_projection import (
    _family_for_native_type as _family_for_native_type,
)
from .query_service_projection import (
    _finite_number as _finite_number,
)
from .query_service_projection import (
    _instrument_types as _instrument_types,
)
from .query_service_projection import (
    _native_filter_map_matches as _native_filter_map_matches,
)
from .query_service_projection import (
    _optional_filter_text as _optional_filter_text,
)
from .query_service_projection import (
    _PreparedQuery as _PreparedQuery,
)
from .query_service_projection import (
    _row_matches_session as _row_matches_session,
)
from .query_service_projection import (
    _text_alias as _text_alias,
)
from .query_service_projection import (
    _utc_datetime as _utc_datetime,
)


class CtpProviderQueryService(_CtpProviderQueryProjectionMixin, ProviderQueryPort):
    """Read-only query port bound to one exact, current CTP trader session.

    ``session_binding`` must be issued by ``capture_query_session`` from a
    trusted SDK/facade environment configuration. It is not constructed from
    a Backtrader request or strategy parameter.
    """

    def __init__(
        self,
        client: TraderClient,
        session_binding: CtpQuerySessionBinding,
        *,
        selected_feed: object | None = None,
        execution_context: object | None = None,
        order_observation_issuer: object | None = None,
    ) -> None:
        if type(client) is not TraderClient:
            raise CtpProviderQueryError("query_client_not_canonical")
        if type(session_binding) is not CtpQuerySessionBinding:
            raise CtpProviderQueryError("query_session_binding_invalid")
        if not validate_query_session(client, session_binding, now_monotonic=time.monotonic()):
            raise CtpProviderQueryError("query_session_not_current")
        self._client = client
        self._session = session_binding
        self._selected_feed: object | None = None
        self._execution_context: object | None = None
        self._observation_issuer: ManagedOrderObservationIssuer | None = None
        self._execution_scope: object | None = None
        self._managed_identity_store: object | None = None
        self._ledger_environment: str | None = None
        self._account_ref: str | None = None
        self._scope_ref: str | None = None
        self._observation_route_ready = self._bind_order_observation_route(
            selected_feed,
            execution_context,
            order_observation_issuer,
        )
        self._execution_query_projector = CtpExecutionQueryProjector(
            session_binding,
            observation_issuer=self._observation_issuer,
            ledger_environment=self._ledger_environment,
            account_ref=self._account_ref,
            scope_ref=self._scope_ref,
            managed_order_resolver=(
                self._resolve_managed_order_reference
                if self._managed_identity_store is not None
                else None
            ),
        )
        self._lock = threading.RLock()
        self._snapshots: OrderedDict[str, _SnapshotEvidence] = OrderedDict()
        self._receipts: OrderedDict[str, _ReceiptEvidence] = OrderedDict()
        self._leases: OrderedDict[str, _LeaseEvidence] = OrderedDict()

    @classmethod
    def from_trusted_runtime(
        cls,
        client: TraderClient,
        *,
        environment: str | None,
        selected_feed: object | None = None,
        execution_context: object | None = None,
        order_observation_issuer: object | None = None,
    ) -> CtpProviderQueryService:
        """Create the service using the runtime's already trusted environment."""

        try:
            binding = capture_query_session(client, environment=environment)
        except CtpQuerySessionBindingError as exc:
            raise CtpProviderQueryError("query_session_not_current") from exc
        return cls(
            client,
            binding,
            selected_feed=selected_feed,
            execution_context=execution_context,
            order_observation_issuer=order_observation_issuer,
        )

    def query_batch(
        self,
        requests: Sequence[QueryRequest],
        *,
        deadline: datetime,
    ) -> QueryBatchReceipt:
        """Read a bounded ordered set of neutral families before ``deadline``."""

        request_tuple = _validate_requests(requests)
        _require_utc(deadline, "deadline")
        with self._lock:
            self._prune(time.monotonic())
            started_at = datetime.now(_UTC)
            started_monotonic = time.monotonic()
            deadline_monotonic = started_monotonic + max(
                0.0, (deadline - started_at).total_seconds()
            )
            if not self._session_current(started_monotonic):
                return self._blocked_receipt(
                    request_tuple,
                    started_at,
                    datetime.now(_UTC),
                    blocker="query_session_not_current",
                )

            prepared = tuple(self._prepare(request) for request in request_tuple)
            futures_items_by_family: dict[str, list[_PreparedQuery]] = {}
            for item in prepared:
                if item.request.family in _FUTURES_FAMILIES:
                    futures_items_by_family.setdefault(item.request.family, []).append(item)
            duplicate_futures_families = {
                family for family, items in futures_items_by_family.items() if len(items) > 1
            }
            needs_instrument_catalog = any(
                item.blocker is None
                and item.request.family
                in {
                    "positions",
                    "open_orders",
                    "orders",
                    "trades",
                    "commission_rates",
                    "margin_rates",
                }
                for item in prepared
            ) or any(
                family in {"futures_catalog", "futures_quotes", "futures_depth"}
                and family not in duplicate_futures_families
                and any(item.blocker is None for item in items)
                for family, items in futures_items_by_family.items()
            )
            catalog_item = next(
                (
                    item
                    for item in prepared
                    if item.blocker is None
                    and item.request.family == "instruments"
                    and not item.request.filters
                ),
                None,
            )
            catalog_result: QueryResult[Any] | None = None
            catalog_blocker: str | None = None
            catalog_types: dict[tuple[str, str], str] = {}
            result_by_ref: dict[str, QueryResult[Any] | None] = {}
            issue_by_ref: dict[str, tuple[QueryCompleteness, str]] = {}
            catalog_expected = {"InstrumentID": ""}
            depth_expected = {"InstrumentID": "", "ExchangeID": ""}
            product_universe_expected = {
                "ProductClass": "1",
                "ExchangeID": "",
                "ProductID": "",
            }

            account_items_by_family: dict[str, list[_PreparedQuery]] = {}
            for item in prepared:
                if item.request.family in {"account", "account_valuation"}:
                    account_items_by_family.setdefault(item.request.family, []).append(item)
            duplicate_account_families = {
                family for family, items in account_items_by_family.items() if len(items) > 1
            }
            for family in duplicate_account_families:
                for item in account_items_by_family[family]:
                    issue_by_ref[item.request.request_ref] = (
                        QueryCompleteness.UNAVAILABLE,
                        "duplicate_account_family_request_unsupported",
                    )

            account_items = [
                item
                for family, items in account_items_by_family.items()
                if family not in duplicate_account_families
                for item in items
                if item.blocker is None
            ]
            account_result: QueryResult[Any] | None = None
            account_blocker: str | None = None
            if account_items:
                account_item = account_items[0]
                account_result, account_blocker = self._query_native(
                    "query_account_result",
                    account_item.arguments,
                    deadline_monotonic,
                )
                if account_result is not None and account_blocker is None:
                    if (
                        self._validate_native_result(
                            account_result,
                            family="account",
                            expected_filters=account_item.native_filters,
                            deadline_monotonic=deadline_monotonic,
                        )
                        is None
                    ):
                        account_blocker = "query_source_untrusted"
                for item in account_items:
                    request_ref = item.request.request_ref
                    result_by_ref[request_ref] = account_result
                    if account_blocker is not None:
                        issue_by_ref[request_ref] = (
                            self._failure_completeness(account_result, account_blocker),
                            account_blocker,
                        )

            for family in duplicate_futures_families:
                for item in futures_items_by_family[family]:
                    if item.blocker is None:
                        issue_by_ref[item.request.request_ref] = (
                            QueryCompleteness.UNAVAILABLE,
                            "duplicate_family_request_unsupported",
                        )

            if needs_instrument_catalog:
                if catalog_item is None:
                    catalog_result, catalog_blocker = self._query_native(
                        "query_instruments_result",
                        {"instrument_id": "", "exchange_id": "", "product_id": ""},
                        deadline_monotonic,
                    )
                else:
                    catalog_result, catalog_blocker = self._query_native(
                        catalog_item.method_name or "",
                        catalog_item.arguments,
                        deadline_monotonic,
                    )
                    result_by_ref[catalog_item.request.request_ref] = catalog_result
                    if catalog_blocker is not None:
                        issue_by_ref[catalog_item.request.request_ref] = (
                            self._failure_completeness(catalog_result, catalog_blocker),
                            catalog_blocker,
                        )
                if catalog_result is not None and catalog_blocker is None:
                    facts = self._validate_native_result(
                        catalog_result,
                        family="instruments",
                        expected_filters=catalog_expected,
                        deadline_monotonic=deadline_monotonic,
                    )
                    if facts is None:
                        catalog_blocker = "query_source_untrusted"
                    else:
                        catalog_types = _instrument_types(catalog_result.records)

            needs_futures_depth = any(
                family in {"futures_quotes", "futures_depth"}
                and family not in duplicate_futures_families
                and any(item.blocker is None for item in items)
                for family, items in futures_items_by_family.items()
            )
            futures_depth_result: QueryResult[Any] | None = None
            futures_depth_blocker: str | None = None
            if needs_futures_depth:
                futures_depth_result, futures_depth_blocker = self._query_native(
                    "query_depth_market_data_result",
                    {"instrument_id": "", "exchange_id": ""},
                    deadline_monotonic,
                )

            needs_product_universe = (
                len(futures_items_by_family.get("futures_product_universe", ())) == 1
                and "futures_product_universe" not in duplicate_futures_families
                and futures_items_by_family["futures_product_universe"][0].blocker is None
            )
            product_universe_result: QueryResult[Any] | None = None
            product_universe_blocker: str | None = None
            if needs_product_universe:
                product_universe_result, product_universe_blocker = self._query_native(
                    "query_products_result",
                    {"product_class": "1", "exchange_id": "", "product_id": ""},
                    deadline_monotonic,
                )

            for family, items in futures_items_by_family.items():
                if len(items) != 1:
                    continue
                item = items[0]
                request_ref = item.request.request_ref
                if item.blocker is not None:
                    issue_by_ref[request_ref] = (
                        QueryCompleteness.UNAVAILABLE,
                        item.blocker,
                    )
                elif family == "futures_session":
                    continue
                elif family == "futures_catalog":
                    result_by_ref[request_ref] = catalog_result
                    if catalog_blocker is not None:
                        issue_by_ref[request_ref] = (
                            self._failure_completeness(catalog_result, catalog_blocker),
                            catalog_blocker,
                        )
                elif family in {"futures_quotes", "futures_depth"}:
                    result_by_ref[request_ref] = futures_depth_result
                    if futures_depth_blocker is not None:
                        issue_by_ref[request_ref] = (
                            self._failure_completeness(
                                futures_depth_result,
                                futures_depth_blocker,
                            ),
                            futures_depth_blocker,
                        )
                elif family == "futures_product_universe":
                    result_by_ref[request_ref] = product_universe_result
                    if product_universe_blocker is not None:
                        issue_by_ref[request_ref] = (
                            self._failure_completeness(
                                product_universe_result,
                                product_universe_blocker,
                            ),
                            product_universe_blocker,
                        )

            for item in prepared:
                request_ref = item.request.request_ref
                if item.blocker is not None:
                    issue_by_ref[request_ref] = (QueryCompleteness.UNAVAILABLE, item.blocker)
                    continue
                if request_ref in issue_by_ref:
                    continue
                if request_ref in result_by_ref:
                    continue
                if item.request.family in _FUTURES_FAMILIES:
                    # The session row is derived from the sealed binding;
                    # futures catalog/depth data was collected once above.
                    continue
                if (
                    needs_instrument_catalog
                    and catalog_item is not None
                    and item.request.family == "instruments"
                    and not item.request.filters
                ):
                    result_by_ref[request_ref] = catalog_result
                    if catalog_blocker is not None:
                        issue_by_ref[request_ref] = (
                            self._failure_completeness(catalog_result, catalog_blocker),
                            catalog_blocker,
                        )
                    continue
                if item.request.family in {
                    "positions",
                    "open_orders",
                    "orders",
                    "trades",
                    "commission_rates",
                    "margin_rates",
                }:
                    if self._session.environment is None:
                        issue_by_ref[request_ref] = (
                            QueryCompleteness.UNAVAILABLE,
                            "neutral_environment_unavailable",
                        )
                        continue
                    if catalog_blocker is not None:
                        issue_by_ref[request_ref] = (
                            QueryCompleteness.UNAVAILABLE,
                            "instrument_reference_unavailable",
                        )
                        continue
                if item.request.family == "instruments" and self._session.environment is None:
                    issue_by_ref[request_ref] = (
                        QueryCompleteness.UNAVAILABLE,
                        "neutral_environment_unavailable",
                    )
                    continue
                result, blocker = self._query_native(
                    item.method_name or "",
                    item.arguments,
                    deadline_monotonic,
                )
                result_by_ref[request_ref] = result
                if blocker is not None:
                    issue_by_ref[request_ref] = (
                        self._failure_completeness(result, blocker),
                        blocker,
                    )

            future_requests_by_family: dict[str, QueryRequest] = {}
            for family, items in futures_items_by_family.items():
                if len(items) == 1 and items[0].blocker is None:
                    if items[0].request.request_ref not in issue_by_ref:
                        future_requests_by_family[family] = items[0].request

            future_projection_by_family: Mapping[str, Any] = {}
            if future_requests_by_family:
                catalog_source_valid = (
                    catalog_result is not None
                    and catalog_blocker is None
                    and self._validate_native_result(
                        catalog_result,
                        family="instruments",
                        expected_filters=catalog_expected,
                        deadline_monotonic=deadline_monotonic,
                    )
                    is not None
                )
                futures_depth_source_valid = (
                    futures_depth_result is not None
                    and futures_depth_blocker is None
                    and self._validate_native_result(
                        futures_depth_result,
                        family="futures_quotes",
                        expected_filters=depth_expected,
                        deadline_monotonic=deadline_monotonic,
                    )
                    is not None
                )
                product_universe_source_valid = (
                    product_universe_result is not None
                    and product_universe_blocker is None
                    and self._validate_native_result(
                        product_universe_result,
                        family="futures_product_universe",
                        expected_filters=product_universe_expected,
                        deadline_monotonic=deadline_monotonic,
                    )
                    is not None
                )
                if (
                    "futures_product_universe" in future_requests_by_family
                    and product_universe_result is not None
                    and product_universe_blocker is None
                    and not product_universe_source_valid
                ):
                    request = future_requests_by_family["futures_product_universe"]
                    issue_by_ref[request.request_ref] = (
                        QueryCompleteness.UNKNOWN,
                        "query_source_untrusted",
                    )
                if (
                    catalog_result is not None
                    and catalog_blocker is None
                    and not catalog_source_valid
                ):
                    for family in ("futures_catalog", "futures_quotes", "futures_depth"):
                        request = future_requests_by_family.get(family)
                        if request is not None:
                            issue_by_ref[request.request_ref] = (
                                QueryCompleteness.UNKNOWN,
                                "query_source_untrusted",
                            )
                elif catalog_blocker is not None:
                    catalog_status = self._failure_completeness(
                        catalog_result,
                        catalog_blocker,
                    )
                    for family in ("futures_catalog", "futures_quotes", "futures_depth"):
                        request = future_requests_by_family.get(family)
                        if request is not None and family != "futures_session":
                            issue_by_ref[request.request_ref] = (
                                catalog_status,
                                "instrument_reference_unavailable",
                            )
                if (
                    futures_depth_result is not None
                    and futures_depth_blocker is None
                    and not futures_depth_source_valid
                ):
                    for family in ("futures_quotes", "futures_depth"):
                        request = future_requests_by_family.get(family)
                        if request is not None:
                            issue_by_ref[request.request_ref] = (
                                QueryCompleteness.UNKNOWN,
                                "query_source_untrusted",
                            )
                future_requests_by_family = {
                    family: request
                    for family, request in future_requests_by_family.items()
                    if request.request_ref not in issue_by_ref
                }
                futures_results_by_family: dict[str, QueryResult[Any] | None] = {}
                for family in future_requests_by_family:
                    if family == "futures_session":
                        futures_results_by_family[family] = None
                    elif family == "futures_product_universe":
                        futures_results_by_family[family] = (
                            product_universe_result if product_universe_source_valid else None
                        )
                    elif family == "futures_catalog":
                        futures_results_by_family[family] = (
                            catalog_result if catalog_source_valid else None
                        )
                    elif family in {"futures_quotes", "futures_depth"}:
                        futures_results_by_family[family] = (
                            futures_depth_result if futures_depth_source_valid else None
                        )
                # Quotes/depth need a full instrument catalog even if the
                # caller requests only one of those families. This is an
                # internal evidence dependency, not an extra neutral snapshot.
                if any(
                    family in {"futures_quotes", "futures_depth"}
                    for family in future_requests_by_family
                ):
                    futures_results_by_family["futures_catalog"] = (
                        catalog_result if catalog_source_valid else None
                    )
                try:
                    from bt_api_ctp.futures_market_projection import (
                        CtpFuturesFamilyProjection,
                        project_futures_market_batch,
                    )

                    projected = project_futures_market_batch(
                        future_requests_by_family,
                        futures_results_by_family,
                        self._session,
                    )
                    if not isinstance(projected, Mapping):
                        raise TypeError("future projection result must be a mapping")
                    future_projection_by_family = projected
                    for family, request in future_requests_by_family.items():
                        projection = projected.get(family)
                        if type(projection) is not CtpFuturesFamilyProjection:
                            issue_by_ref[request.request_ref] = (
                                QueryCompleteness.UNKNOWN,
                                "futures_projection_result_untrusted",
                            )
                except Exception:
                    for request in future_requests_by_family.values():
                        issue_by_ref[request.request_ref] = (
                            QueryCompleteness.UNKNOWN,
                            "futures_projection_failed",
                        )

            now_monotonic = time.monotonic()
            session_still_current = self._session_current(now_monotonic)
            completed_at = datetime.now(_UTC)
            batch_blockers: list[str] = []
            if not session_still_current:
                batch_blockers.append("query_session_changed")
            if now_monotonic >= deadline_monotonic or completed_at > deadline:
                batch_blockers.append("query_batch_deadline_exceeded")

            snapshots: list[QuerySnapshot] = []
            snapshot_evidence: list[_SnapshotEvidence] = []
            for item in prepared:
                request = item.request
                request_ref = request.request_ref
                if not session_still_current:
                    snapshot = self._unknown_snapshot(request, "query_session_changed")
                    snapshots.append(snapshot)
                    continue
                issue = issue_by_ref.get(request_ref)
                if issue is not None:
                    status, code = issue
                    snapshot = self._empty_snapshot(request, status, code)
                    snapshots.append(snapshot)
                    continue
                if request.family in _FUTURES_FAMILIES:
                    projection = future_projection_by_family.get(request.family)
                    if projection is None:
                        snapshot = self._empty_snapshot(
                            request,
                            QueryCompleteness.UNAVAILABLE,
                            "futures_projection_unavailable",
                        )
                        snapshots.append(snapshot)
                        continue
                    if request.family == "futures_session":
                        dependencies: tuple[tuple[QueryResult[Any], Mapping[str, str]], ...] = ()
                    elif request.family == "futures_catalog":
                        dependencies = (
                            ((catalog_result, catalog_expected),)
                            if catalog_result is not None
                            else ()
                        )
                    elif request.family == "futures_product_universe":
                        dependencies = (
                            ((product_universe_result, product_universe_expected),)
                            if product_universe_result is not None
                            else ()
                        )
                    else:
                        dependency_rows: list[tuple[QueryResult[Any], Mapping[str, str]]] = []
                        if futures_depth_result is not None:
                            dependency_rows.append((futures_depth_result, depth_expected))
                        if catalog_result is not None:
                            dependency_rows.append((catalog_result, catalog_expected))
                        dependencies = tuple(dependency_rows)

                    native_valid = all(
                        self._validate_native_result(
                            dependency,
                            family=_family_for_native_type(dependency.request_type),
                            expected_filters=expected,
                            deadline_monotonic=deadline_monotonic,
                        )
                        is not None
                        for dependency, expected in dependencies
                    )
                    if not native_valid:
                        snapshot = self._unknown_snapshot(
                            request,
                            "query_source_untrusted",
                        )
                        snapshots.append(snapshot)
                        continue
                    snapshot, evidence = self._project_futures_snapshot(
                        request,
                        projection,
                        dependencies,
                        started_at=started_at,
                        completed_at=completed_at,
                    )
                    snapshots.append(snapshot)
                    if evidence is not None:
                        snapshot_evidence.append(evidence)
                    continue
                result = result_by_ref.get(request_ref)
                if result is None:
                    snapshot = self._empty_snapshot(
                        request, QueryCompleteness.UNAVAILABLE, "query_not_dispatched"
                    )
                    snapshots.append(snapshot)
                    continue

                dependencies: tuple[tuple[QueryResult[Any], Mapping[str, str]], ...]
                if request.family in {
                    "positions",
                    "open_orders",
                    "orders",
                    "trades",
                    "commission_rates",
                    "margin_rates",
                }:
                    if catalog_result is None:
                        snapshot = self._empty_snapshot(
                            request,
                            QueryCompleteness.UNAVAILABLE,
                            "instrument_reference_unavailable",
                        )
                        snapshots.append(snapshot)
                        continue
                    dependencies = (
                        (result, item.native_filters),
                        (catalog_result, catalog_expected),
                    )
                else:
                    dependencies = ((result, item.native_filters),)

                native_valid = all(
                    self._validate_native_result(
                        dependency,
                        family=(
                            ("orders" if request.family == "open_orders" else request.family)
                            if dependency is result
                            else _family_for_native_type(dependency.request_type)
                        ),
                        expected_filters=expected,
                        deadline_monotonic=deadline_monotonic,
                        expected_explicit_filters=(
                            ("HedgeFlag",)
                            if request.family == "margin_rates" and dependency is result
                            else ()
                        ),
                    )
                    is not None
                    for dependency, expected in dependencies
                )
                if not native_valid:
                    snapshot = self._unknown_snapshot(request, "query_source_untrusted")
                    snapshots.append(snapshot)
                    continue

                snapshot, evidence = self._project_snapshot(
                    request,
                    result,
                    dependencies,
                    catalog_types,
                )
                snapshots.append(snapshot)
                if evidence is not None:
                    snapshot_evidence.append(evidence)

            if not session_still_current:
                snapshot_evidence.clear()
            receipt = QueryBatchReceipt(
                batch_ref="ctp-query-batch:" + uuid.uuid4().hex,
                source_ref=self._session.source_ref,
                generation=self._session.generation,
                started_at=started_at,
                completed_at=max(started_at, completed_at),
                requests=request_tuple,
                snapshots=tuple(snapshots),
                blockers=tuple(batch_blockers),
            )
            for evidence in snapshot_evidence:
                if evidence.snapshot.completeness is QueryCompleteness.COMPLETE:
                    self._remember_snapshot(evidence)
            self._remember_receipt(receipt)
            return receipt

    def acquire_snapshot_lease(
        self,
        receipt: QueryBatchReceipt,
        *,
        purpose: str,
        expires_at: datetime,
    ) -> QuerySnapshotLease:
        """Lease only complete snapshots issued by this current CTP port."""

        if type(receipt) is not QueryBatchReceipt:
            raise TypeError("receipt must be a QueryBatchReceipt")
        _require_utc(expires_at, "expires_at")
        if type(purpose) is not str or not purpose or purpose != purpose.strip():
            raise ValueError("purpose must be non-empty trimmed text")
        with self._lock:
            now_utc = datetime.now(_UTC)
            now_monotonic = time.monotonic()
            self._prune(now_monotonic)
            evidence = self._receipts.get(receipt.receipt_digest)
            if (
                evidence is None
                or receipt != evidence.receipt
                or not receipt.complete
                or receipt.source_ref != self._session.source_ref
                or receipt.generation != self._session.generation
                or not self._session_current(now_monotonic)
            ):
                raise ValueError("query_receipt_not_current_or_complete")
            refs = receipt.complete_snapshot_refs
            if not refs or refs != evidence.snapshot_refs:
                raise ValueError("query_receipt_snapshot_set_invalid")
            snapshots = [self._snapshots.get(ref) for ref in refs]
            if any(snapshot is None for snapshot in snapshots):
                raise ValueError("query_snapshot_evidence_expired")
            typed_snapshots = [snapshot for snapshot in snapshots if snapshot is not None]
            if any(
                not self._evidence_current(snapshot, now_monotonic) for snapshot in typed_snapshots
            ):
                raise ValueError("query_snapshot_evidence_expired")
            receipt_snapshots = {
                snapshot.snapshot_ref: snapshot
                for snapshot in receipt.snapshots
                if snapshot.snapshot_ref is not None
            }
            if any(
                receipt_snapshots.get(snapshot.snapshot.snapshot_ref) != snapshot.snapshot
                for snapshot in typed_snapshots
            ):
                raise ValueError("query_receipt_snapshot_evidence_mismatch")
            min_expiry = min(snapshot.expires_at_utc for snapshot in typed_snapshots)
            if expires_at <= now_utc or expires_at > min_expiry:
                raise ValueError("query_lease_expiry_outside_evidence_window")
            lease = QuerySnapshotLease(
                lease_ref="ctp-query-lease:" + uuid.uuid4().hex,
                receipt_digest=receipt.receipt_digest,
                source_ref=self._session.source_ref,
                generation=self._session.generation,
                snapshot_refs=refs,
                issued_at=now_utc,
                expires_at=expires_at,
                purpose=purpose,
            )
            self._leases[lease.lease_ref] = _LeaseEvidence(lease, receipt, refs)
            while len(self._leases) > _MAX_RETAINED_LEASES:
                self._leases.popitem(last=False)
            return lease

    def validate_lease(
        self,
        lease: QuerySnapshotLease,
        receipt: QueryBatchReceipt,
        *,
        now: datetime,
    ) -> bool:
        """Revalidate provider receipt identity, query seals, session and expiry."""

        if type(lease) is not QuerySnapshotLease or type(receipt) is not QueryBatchReceipt:
            raise TypeError("lease and receipt must use the published query protocol types")
        _require_utc(now, "now")
        with self._lock:
            now_monotonic = time.monotonic()
            self._prune(now_monotonic)
            evidence = self._leases.get(lease.lease_ref)
            receipt_evidence = self._receipts.get(receipt.receipt_digest)
            if (
                evidence is None
                or evidence.lease != lease
                or evidence.receipt != receipt
                or receipt_evidence is None
                or receipt_evidence.receipt != receipt
                or not receipt.complete
                or now < lease.issued_at
                or now >= lease.expires_at
                or lease.receipt_digest != receipt.receipt_digest
                or lease.source_ref != self._session.source_ref
                or lease.generation != self._session.generation
                or lease.snapshot_refs != receipt.complete_snapshot_refs
                or not self._session_current(now_monotonic)
            ):
                return False
            for ref in lease.snapshot_refs:
                snapshot = self._snapshots.get(ref)
                if snapshot is None or not self._evidence_current(snapshot, now_monotonic):
                    return False
                if not any(
                    item.snapshot_ref == ref and item == snapshot.snapshot
                    for item in receipt.snapshots
                ):
                    return False
                if snapshot.expires_at_utc < lease.expires_at:
                    return False
            return True

    def _bind_order_observation_route(
        self,
        selected_feed: object | None,
        execution_context: object | None,
        observation_issuer: object | None,
    ) -> bool:
        """Retain only an exact SDK runtime scope and neutral observation issuer."""

        try:
            from bt_api_execution.contracts import ExecutionScope
            from bt_api_execution.store import SqliteExecutionStore

            from bt_api_ctp.feeds.live_ctp_feed import (
                CtpRequestDataFuture,
                _CtpRuntimeOwnedRequestFeedBinding,
            )
            from bt_api_ctp.order_provider import CtpOrderProviderRuntimeContext
        except Exception:
            return False
        if (
            type(selected_feed) is not CtpRequestDataFuture
            or selected_feed.trader_client is not self._client
            or type(execution_context) is not CtpOrderProviderRuntimeContext
            or not isinstance(observation_issuer, ManagedOrderObservationIssuer)
            or execution_context.owner_thread_invoker is None
            or type(execution_context.runtime_binding) is not _CtpRuntimeOwnedRequestFeedBinding
        ):
            return False
        scope = execution_context.scope
        if (
            type(scope) is not ExecutionScope
            or scope.provider != "ctp"
            or type(scope.environment) is not str
            or not scope.environment
            or type(scope.account_ref) is not str
            or not scope.account_ref
            or type(scope.key) is not str
            or not scope.key
            or type(scope.trading_day) is not str
            or scope.trading_day != self._session.trading_day
        ):
            return False
        store = execution_context.execution_store
        if store is not None and type(store) is not SqliteExecutionStore:
            store = None
        self._selected_feed = selected_feed
        self._execution_context = execution_context
        self._observation_issuer = observation_issuer
        self._execution_scope = scope
        self._managed_identity_store = store
        self._ledger_environment = scope.environment
        self._account_ref = scope.account_ref
        self._scope_ref = scope.key
        return True

    def _assert_execution_route_current(self) -> None:
        context = self._execution_context
        feed = self._selected_feed
        scope = self._execution_scope
        if (
            not self._observation_route_ready
            or context is None
            or feed is None
            or scope is None
            or context.scope is not scope
            or context.owner_thread_invoker is None
        ):
            raise RuntimeError("query_execution_route_unavailable")
        try:
            from bt_api_ctp.feeds.live_ctp_feed import _CtpRuntimeOwnedRequestFeedBinding

            runtime_binding = context.runtime_binding
            valid = (
                type(runtime_binding) is _CtpRuntimeOwnedRequestFeedBinding
                and feed._connected is True
                and feed.trader_client is self._client
                and runtime_binding.validate_provider_context(
                    context,
                    exchange_name=_CTP_FUTURE_ROUTE,
                    selected_feed=feed,
                    trader_client=self._client,
                )
            )
        except Exception:
            valid = False
        if type(valid) is not bool or valid is not True:
            raise RuntimeError("query_execution_route_changed")
        if not self._session_current(time.monotonic()):
            raise RuntimeError("query_session_changed")

    def _call_execution_owner(self, callback: Any) -> Any:
        context = self._execution_context
        if context is None or context.owner_thread_invoker is None:
            raise RuntimeError("query_execution_owner_unavailable")

        def checked() -> Any:
            self._assert_execution_route_current()
            return callback()

        return context.owner_thread_invoker.call_on_owner_thread(
            checked,
            timeout_seconds=float(context.owner_call_timeout_seconds),
        )

    def _resolve_managed_order_reference(
        self,
        order_ref: str,
        instrument: MarketInstrumentKey,
    ) -> tuple[OrderCorrelation, object] | None:
        store = self._managed_identity_store
        scope = self._execution_scope
        issuer = self._observation_issuer
        environment = self._ledger_environment
        account_ref = self._account_ref
        scope_ref = self._scope_ref
        if (
            store is None
            or scope is None
            or issuer is None
            or environment is None
            or account_ref is None
            or scope_ref is None
        ):
            return None
        if (
            type(order_ref) is not str
            or len(order_ref) != 12
            or not order_ref.isascii()
            or not order_ref.isdigit()
        ):
            return None

        def resolve() -> tuple[OrderCorrelation, object] | None:
            self._assert_execution_route_current()
            identity = store.read_ctp_order_identity_by_order_ref(scope, order_ref)
            if identity is None:
                return None
            from bt_api_execution.store import CtpOrderIdentityReservation

            if (
                type(identity) is not CtpOrderIdentityReservation
                or identity.account_key != scope.account_key
                or identity.trading_day != scope.trading_day
                or identity.trading_day != self._session.trading_day
                or identity.scope_key != scope_ref
                or identity.order_ref != order_ref
                or type(identity.managed_intent_id) is not str
                or not identity.managed_intent_id
                or type(identity.runtime_order_id) is not str
                or not identity.runtime_order_id
            ):
                raise RuntimeError("query_managed_order_identity_invalid")
            resolved = issuer.resolve_provider_order_reference(
                identity.managed_intent_id,
                provider_name=_CTP_FUTURE_ROUTE,
                environment=environment,
                account_ref=account_ref,
                scope_ref=scope_ref,
            )
            if resolved is None:
                raise RuntimeError("query_managed_order_reference_unresolved")
            if (
                type(resolved) is not tuple
                or len(resolved) != 2
                or type(resolved[0]) is not OrderCorrelation
                or resolved[0].exchange_name != _CTP_FUTURE_ROUTE
                or resolved[0].symbol != instrument.instrument_id
            ):
                raise RuntimeError("query_managed_order_reference_invalid")
            return resolved

        return self._call_execution_owner(resolve)


def create_ctp_provider_query_service(
    client: TraderClient,
    *,
    environment: str | None,
    selected_feed: object | None = None,
    execution_context: object | None = None,
    order_observation_issuer: object | None = None,
) -> CtpProviderQueryService:
    """Trusted runtime factory for the CTP implementation of ProviderQueryPort."""

    return CtpProviderQueryService.from_trusted_runtime(
        client,
        environment=environment,
        selected_feed=selected_feed,
        execution_context=execution_context,
        order_observation_issuer=order_observation_issuer,
    )


__all__ = [
    "CtpProviderQueryError",
    "CtpProviderQueryService",
    "create_ctp_provider_query_service",
]
