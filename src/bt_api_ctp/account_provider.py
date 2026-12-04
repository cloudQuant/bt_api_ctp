"""Read-only CTP account snapshots for the service-v2 account provider port.

The provider owns one ``CtpRequestDataFuture`` instance on its caller thread.
It accepts only complete, source-bound account/positions/orders query results
from the current TraderClient generation.  It does not expose order,
cancellation, settlement, or execution methods.

Optional Gateway execution observations (iteration 60): when constructed with
an observation issuer and the authorized instruments, the provider also offers
``read_execution_observations`` / ``confirm_execution_observations`` for
``GatewayAccountSessionWorker``. Per-fill observations come only from the
source-sealed trade query and order observations only from the source-sealed
order query, both projected by ``CtpExecutionQueryProjector`` (opaque issuer
ids, never native identities). CTP trade rows carry no fee, so a fill is
published without one (unknown, never zero); no fill is derived from an
order's cumulative quantity. A client order id is ``verified`` only through a
trusted resolver whose correlation the issuer validates and binds.
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from math import isfinite
from types import MappingProxyType
from typing import Any

from bt_api_base.account_protocol import (
    AccountKey,
    AccountObservation,
    account_venue_contains_instrument_venue,
)
from bt_api_base.execution_row_observation_protocol import (
    AccountExecutionOrderObservation,
    AccountExecutionTradeObservation,
)
from bt_api_base.market_protocol import MarketInstrumentKey

from bt_api_ctp.account_resource_coverage import CTP_ACCOUNT_RESOURCE_COVERAGE
from bt_api_ctp.ctp.client import (
    CtpNativeStartupAttempt,
    CtpNativeStartupStopReceipt,
    CtpNativeStopReceipt,
)
from bt_api_ctp.query import (
    _QUERY_EVIDENCE_MAX_TTL_SECONDS,
    _QUERY_MONOTONIC_CLOCK_DOMAIN,
    _QUERY_SOURCE_SEAL,
    QueryResult,
    _query_records_digest,
    _QuerySessionScope,
    _QuerySource,
    native_account_query_filters,
)

from .account_provider_projection import (
    CtpAccountSessionProviderError,
    _build_observation,
    _execution_settings,
    _ExecutionGeneration,
    _ExecutionSettings,
    _issued_by,
    _native_stop_confirmed,
    _same_session_scope,
    _stage_execution_poll,
)
from .account_provider_projection import (
    _ctp_datetime_utc as _ctp_datetime_utc,
)
from .account_provider_projection import (
    _ctp_margin_locked_text as _ctp_margin_locked_text,
)
from .account_provider_projection import (
    _decimal_text as _decimal_text,
)
from .account_provider_projection import (
    _execution_observed_at as _execution_observed_at,
)
from .account_provider_projection import (
    _field as _field,
)
from .account_provider_projection import (
    _integer as _integer,
)
from .account_provider_projection import (
    _optional_text as _optional_text,
)
from .account_provider_projection import (
    _project_execution_row as _project_execution_row,
)
from .account_provider_projection import (
    _project_open_orders as _project_open_orders,
)
from .account_provider_projection import (
    _project_positions as _project_positions,
)
from .account_provider_projection import (
    _ProjectedExecutionRow as _ProjectedExecutionRow,
)
from .account_provider_projection import (
    _text as _text,
)
from .account_provider_projection import (
    _utc_text as _utc_text,
)

(_RESOURCE,) = CTP_ACCOUNT_RESOURCE_COVERAGE
_QUERY_METHODS = {
    "account": "query_account_result",
    "positions": "query_positions_result",
    "orders": "query_orders_result",
}
_ACTIVE_ORDER_STATUS = frozenset({"1", "3", "b", "c"})
_TERMINAL_ORDER_STATUS = frozenset({"0", "2", "4", "5"})
_UTC = UTC
_CHINA = timezone(timedelta(hours=8))
# Gateway execution observations (iteration 60). Trades are queried before
# orders: an order row exists before any of its trades, so every trade of the
# trade result has its order in the later order result.
_EXECUTION_QUERY_METHODS = (("trades", "query_trades_result"), ("orders", "query_orders_result"))
_MAX_EXECUTION_INSTRUMENTS = 256
_MAX_EXECUTION_QUERY_ROWS = 8192
# Per provider generation: distinct projected rows and published facts.
_MAX_EXECUTION_TRACKED = 32768
_MAX_EXECUTION_PAGE = 10_000
_EXECUTION_PRODUCT_TYPES = frozenset({"future", "option"})
_TERMINAL_EXECUTION_STATUSES = frozenset(
    {
        "filled",
        "canceled",
        "rejected",
        "partially_filled_terminal",
        "partially_filled_canceled",
        "terminal_unfilled",
    }
)
#: Finite refusal codes of execution query rows, counted once per distinct
#: row and provider generation (``execution_observation_counters``).
EXECUTION_ROW_REFUSAL_CODES = frozenset(
    {
        "FOREIGN_ACCOUNT_ROW",
        "FOREIGN_INSTRUMENT_ROW",
        "TRADING_DAY_MISMATCH",
        "ROW_UNPROJECTABLE",
        "CONFLICTING_DUPLICATE_ROW",
        "FACT_CONFLICT",
        "ORDER_STATE_REGRESSED",
        "ORDER_STATE_UNCONFIRMED",
    }
)
#: Non-refusal execution counters (also once per distinct row and generation):
#: merged duplicate rows of one fact, orders whose client attribution was
#: refused (published as ``unresolved``), and trades held back until an
#: observation of their order is published.
EXECUTION_NOTE_CODES = frozenset(
    {"DUPLICATE_ROW_MERGED", "ORDER_ATTRIBUTION_REFUSED", "TRADE_ORDER_UNOBSERVED"}
)


def _is_exact_prestart_ctp_request_feed(feed: object) -> bool:
    """Whether the exact loaded CTP feed failed before retaining its trader."""

    try:
        module = sys.modules.get("bt_api_ctp.feeds.live_ctp_feed")
        feed_type = vars(module).get("CtpRequestDataFuture") if module is not None else None
        return (
            feed_type is not None
            and type(feed) is feed_type
            and object.__getattribute__(feed, "_trader") is None
        )
    except BaseException:
        # Failure to establish the fixed feed's pre-start state is uncertain.
        return False


def _native_feed_connect_detail(feed: object) -> str:
    """Accept only fixed local categories from the exact provider feed."""
    try:
        module = sys.modules.get("bt_api_ctp.feeds.live_ctp_feed")
        feed_type = vars(module).get("CtpRequestDataFuture") if module is not None else None
        if feed_type is None or type(feed) is not feed_type:
            return "UNKNOWN"
        detail = object.__getattribute__(feed, "_gateway_connect_failure_detail")
        if type(detail) is str and detail in {
            "FEED_PREFLIGHT_FAILED",
            "NATIVE_START_FAILED",
            "NATIVE_WAIT_FAILED",
            "READINESS_FALSE",
        }:
            return detail
    except BaseException:
        pass
    return "UNKNOWN"


@dataclass(frozen=True, slots=True, eq=False)
class CtpAccountReadRequest:
    """Opaque handle of one ``begin_read_account``; the read's state stays in the provider."""

    generation: str


@dataclass(slots=True, eq=False)
class _PendingAccountRead:
    request: CtpAccountReadRequest
    feed: object
    trader: Any
    account_key: AccountKey
    service_generation: str
    baseline_scope: Any
    deadline: float
    index: int = 0
    # Handle of the Trader query in flight (``TraderClient.begin_query``).
    query: object | None = None
    results: dict[str, QueryResult[Any]] = field(default_factory=dict)


class CtpReadOnlyAccountSessionProvider:
    """Adapt the real CTP request feed into a complete AccountObservation.

    ``request_feed_factory`` is trusted application code.  It creates one
    fresh, unconnected ``CtpRequestDataFuture`` with the locally authorized
    account/front pair.  The feed must own its direct native trader; wrappers
    borrowing another request feed or an already-created trader are rejected
    before ``connect``. Credentials remain in that closure and are never
    accepted from a request or serialized observation.

    Execution observations are off unless ``execution_observation_issuer``
    (a durable ``ManagedOrderObservationIssuer``: its opaque ids must be the
    same after a reconnect or process restart for idempotent redelivery) and
    ``execution_instruments`` (the authorized ``MarketInstrumentKey`` set) are
    both supplied. ``execution_order_resolver`` (trusted application code,
    with ``execution_scope_ref``) maps a native order reference to an issued
    ``OrderCorrelation``; without it every order stays ``unresolved``.
    ``account_observation_issuer`` and ``account_observation_instruments``
    instead enable snapshot order IDs only: no execution queue is created,
    and same-trader session refresh remains available. When both configurations
    are present the account-specific one supplies snapshot IDs.
    """

    def __init__(
        self,
        request_feed_factory: Callable[[], object],
        *,
        stop_timeout_seconds: float = 3.0,
        monotonic_clock: Callable[[], float] | None = None,
        utc_clock: Callable[[], datetime] | None = None,
        execution_observation_issuer: object | None = None,
        execution_instruments: tuple[MarketInstrumentKey, ...] | None = None,
        execution_order_resolver: Callable[[str, MarketInstrumentKey], object] | None = None,
        execution_scope_ref: str | None = None,
        execution_query_interval_seconds: float = 1.0,
        account_observation_issuer: object | None = None,
        account_observation_instruments: tuple[MarketInstrumentKey, ...] | None = None,
    ) -> None:
        if not callable(request_feed_factory):
            raise CtpAccountSessionProviderError("INVALID_PROVIDER_CONFIGURATION")
        self._execution_settings = _execution_settings(
            execution_observation_issuer,
            execution_instruments,
            execution_order_resolver,
            execution_scope_ref,
            execution_query_interval_seconds,
        )
        self._account_observation_settings = _execution_settings(
            account_observation_issuer, account_observation_instruments, None, None, 1.0
        )
        self._execution: _ExecutionGeneration | None = None
        self._execution_counters: dict[str, int] = {}
        if (
            isinstance(stop_timeout_seconds, bool)
            or not isinstance(stop_timeout_seconds, (int, float))
            or not isfinite(stop_timeout_seconds)
            or not 0.05 <= float(stop_timeout_seconds) <= 30.0
        ):
            raise CtpAccountSessionProviderError("INVALID_PROVIDER_CONFIGURATION")
        self._request_feed_factory = request_feed_factory
        self._stop_timeout_seconds = float(stop_timeout_seconds)
        if monotonic_clock is None:
            monotonic_clock = time.monotonic
        self._monotonic = monotonic_clock
        self._utc_clock = utc_clock or (lambda: datetime.now(_UTC))
        self._owner_thread_id: int | None = None
        self._request_feed: object | None = None
        self._trader: object | None = None
        self._account_key: AccountKey | None = None
        self._service_generation: str | None = None
        self._session_scope: object | None = None
        # These fields describe only the current/most recently closed provider
        # generation. None means startup may have allocated native resources
        # but no complete session scope or stop receipt proved their identity.
        self._native_owner_created: bool | None = False
        self._native_connection_generation: int | None = None
        self._last_native_stop_receipt: CtpNativeStopReceipt | None = None
        self._startup_attempt: CtpNativeStartupAttempt | None = None
        self._last_native_startup_stop_receipt: CtpNativeStartupStopReceipt | None = None
        # The one read begun by ``begin_read_account`` and not ended (I63-E130).
        self._account_read: _PendingAccountRead | None = None

    @property
    def native_owner_created(self) -> bool:
        """Whether this provider generation created a CTP native owner.

        An interrupted startup is deliberately reported as uncertain until a
        typed stop receipt resolves it; callers must not turn that state into
        a no-native close acknowledgement.
        """

        self._check_owner(allow_unbound=True)
        if type(self._native_owner_created) is not bool:
            raise CtpAccountSessionProviderError("NATIVE_CUSTODY_UNCERTAIN")
        return self._native_owner_created

    @property
    def native_connection_generation(self) -> int | None:
        """Return the exact positive CTP generation, or None when no owner exists."""

        self._check_owner(allow_unbound=True)
        if type(self._native_owner_created) is not bool:
            raise CtpAccountSessionProviderError("NATIVE_CUSTODY_UNCERTAIN")
        generation = self._native_connection_generation
        if not self._native_owner_created:
            if generation is not None:
                raise CtpAccountSessionProviderError("NATIVE_CUSTODY_UNCERTAIN")
            return None
        if type(generation) is not int or generation <= 0:
            raise CtpAccountSessionProviderError("NATIVE_CUSTODY_UNCERTAIN")
        return generation

    @property
    def last_native_stop_receipt(self) -> CtpNativeStopReceipt | None:
        """Return only the exact complete receipt accepted for this generation."""

        self._check_owner(allow_unbound=True)
        receipt = self._last_native_stop_receipt
        if receipt is not None and (
            type(receipt) is not CtpNativeStopReceipt
            or receipt.complete is not True
            or self._native_owner_created is not True
            or receipt.connection_generation != self._native_connection_generation
        ):
            raise CtpAccountSessionProviderError("NATIVE_CUSTODY_UNCERTAIN")
        return receipt

    @property
    def native_startup_attempt(self) -> CtpNativeStartupAttempt | None:
        """Return only the immutable attempt captured from this provider's trader."""

        self._check_owner(allow_unbound=True)
        return self._startup_attempt

    @property
    def last_native_startup_stop_receipt(self) -> CtpNativeStartupStopReceipt | None:
        """Return only a complete generation-zero cleanup proof for that attempt."""

        self._check_owner(allow_unbound=True)
        receipt = self._last_native_startup_stop_receipt
        attempt = self._startup_attempt
        if receipt is not None and (
            type(receipt) is not CtpNativeStartupStopReceipt
            or type(attempt) is not CtpNativeStartupAttempt
            or receipt.api_attempt_id != attempt.api_attempt_id
            or receipt._client_binding is not attempt._client_binding
            or receipt.complete is not True
        ):
            raise CtpAccountSessionProviderError("NATIVE_CUSTODY_UNCERTAIN")
        return receipt

    @property
    def read_execution_observations(self) -> Callable[..., tuple[object, ...]] | None:
        """Optional Gateway capability; ``None`` unless execution is configured.

        ``GatewayAccountSessionWorker`` refuses an execution publisher for a
        provider without this callable, so an unconfigured provider fails at
        composition rather than on every drain.
        """

        if self._execution_settings is None:
            return None
        return self._read_execution_observations

    @property
    def confirm_execution_observations(self) -> Callable[..., None] | None:
        """Optional Gateway capability paired with ``read_execution_observations``."""

        if self._execution_settings is None:
            return None
        return self._confirm_execution_observations

    @property
    def execution_observation_counters(self) -> Mapping[str, int]:
        """Value-free refusal/note counts (finite codes) of execution rows."""

        return MappingProxyType(dict(self._execution_counters))

    def connect(self, *, account_key: Any, generation: str, timeout: float) -> None:
        self._gateway_connect_failure_detail = "UNKNOWN"
        if type(account_key) is not AccountKey:
            raise CtpAccountSessionProviderError("INVALID_ACCOUNT_KEY")
        if (
            account_key.provider != "ctp"
            or account_key.venue != "simnow"
            or account_key.environment != "simnow"
            or type(generation) is not str
            or not generation
            or isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or timeout <= 0
            or not isfinite(timeout)
        ):
            raise CtpAccountSessionProviderError("INVALID_ACCOUNT_KEY")
        if self._request_feed is not None:
            raise CtpAccountSessionProviderError("SESSION_NOT_CONNECTED")
        settings = self._execution_settings
        configured = tuple(
            item for item in (settings, self._account_observation_settings) if item is not None
        )
        if any(
            key.environment != account_key.environment
            or not account_venue_contains_instrument_venue(account_key, key.venue)
            for item in configured
            for key in item.instruments
        ):
            # An authorized instrument outside this account realm can never
            # produce a valid observation; refuse before any native work.
            raise CtpAccountSessionProviderError("INVALID_PROVIDER_CONFIGURATION")
        # Every generation starts with a fresh execution queue; unconfirmed
        # observations of an earlier generation are re-derived from queries.
        self._execution = None
        self._account_read = None
        # GatewayAccountSessionWorker reuses the provider after an explicit
        # close-and-reconnect recovery. Reopening is safe only after close has
        # detached the exact old feed/trader above.
        self._owner_thread_id = threading.get_ident()
        self._account_key = account_key
        self._service_generation = generation
        self._native_owner_created = False
        self._native_connection_generation = None
        self._last_native_stop_receipt = None
        self._startup_attempt = None
        self._last_native_startup_stop_receipt = None
        try:
            feed = self._request_feed_factory()
        except Exception:
            self._gateway_connect_failure_detail = "FEED_FACTORY_FAILED"
            raise CtpAccountSessionProviderError("QUERY_FAILED") from None
        if feed is None or not callable(getattr(feed, "connect", None)):
            self._gateway_connect_failure_detail = "FEED_PREFLIGHT_FAILED"
            raise CtpAccountSessionProviderError("INVALID_PROVIDER_CONFIGURATION")
        try:
            nested_feed = getattr(feed, "_request_feed", None)
            existing_trader = getattr(feed, "_trader", None)
        except Exception:
            self._gateway_connect_failure_detail = "FEED_PREFLIGHT_FAILED"
            raise CtpAccountSessionProviderError("INVALID_PROVIDER_CONFIGURATION") from None
        if nested_feed is not None or existing_trader is not None:
            # We have not called into this feed, so any nested/existing native
            # owner belongs to its creator.  Never adopt or stop that object.
            self._gateway_connect_failure_detail = "FEED_PREFLIGHT_FAILED"
            raise CtpAccountSessionProviderError("INVALID_PROVIDER_CONFIGURATION")
        # Keep the feed before calling into native code.  Gateway cleanup can
        # then retry against the exact TraderClient if startup is interrupted.
        self._request_feed = feed
        try:
            feed.connect()
            trader = getattr(feed, "_trader", None)
            state_reader = getattr(feed, "get_session_state", None)
            scope_reader = getattr(feed, "get_query_session_scope", None)
            if trader is None or not callable(state_reader) or not callable(scope_reader):
                self._gateway_connect_failure_detail = "SCOPE_UNTRUSTED"
                raise CtpAccountSessionProviderError("SESSION_SCOPE_UNTRUSTED")
            state = state_reader()
            state_is_mapping = isinstance(state, Mapping)
            read_only_ready = state.get("read_only_ready") if state_is_mapping else None
            if (
                not state_is_mapping
                or read_only_ready is not True
                or state.get("auto_settlement_confirm") is not False
            ):
                detail = _native_feed_connect_detail(feed)
                if detail == "UNKNOWN" and read_only_ready is False:
                    detail = "READINESS_FALSE"
                self._gateway_connect_failure_detail = detail
                raise CtpAccountSessionProviderError("SESSION_NOT_CONNECTED")
            scope = scope_reader()
            try:
                self._validate_scope(scope, trader, account_key)
            except CtpAccountSessionProviderError:
                self._gateway_connect_failure_detail = "SCOPE_UNTRUSTED"
                raise
            self._trader = trader
            self._session_scope = scope
            self._native_owner_created = True
            self._native_connection_generation = scope.connection_generation
            if getattr(feed, "_allow_implicit_connect", None) is True:
                feed._allow_implicit_connect = False
            if settings is not None:
                self._execution = _ExecutionGeneration(generation)
        except CtpAccountSessionProviderError:
            self._capture_native_startup_attempt(feed)
            self._native_owner_created = self._startup_owner_state_after_failure(feed)
            raise
        except Exception:
            try:
                if self._gateway_connect_failure_detail == "UNKNOWN":
                    self._gateway_connect_failure_detail = _native_feed_connect_detail(feed)
            except BaseException:
                pass
            self._capture_native_startup_attempt(feed)
            self._native_owner_created = self._startup_owner_state_after_failure(feed)
            raise CtpAccountSessionProviderError("SESSION_NOT_CONNECTED") from None
        except BaseException:
            self._capture_native_startup_attempt(feed)
            self._native_owner_created = self._startup_owner_state_after_failure(feed)
            raise

    def _startup_owner_state_after_failure(self, feed: object) -> bool | None:
        attempt = self._startup_attempt
        if type(attempt) is CtpNativeStartupAttempt:
            if attempt.phase == "preflight_no_owner" and attempt.api_attempt_id is None:
                return False
            if attempt.phase in {"factory_uncertain", "api_created"}:
                return None
            return None
        return False if _is_exact_prestart_ctp_request_feed(feed) else None

    def _capture_native_startup_attempt(self, feed: object) -> None:
        try:
            trader = getattr(feed, "_trader", None)
            attempt = getattr(trader, "native_startup_attempt", None)
        except BaseException:
            return
        if type(attempt) is CtpNativeStartupAttempt:
            self._startup_attempt = attempt

    def read_account(self, *, generation: str, timeout: float) -> AccountObservation:
        self._check_owner()
        if self._account_read is not None:
            # One read at a time; the outstanding one keeps the query lane.
            raise CtpAccountSessionProviderError("QUERY_PENDING")
        if (
            self._request_feed is None
            or self._trader is None
            or self._account_key is None
            or self._service_generation is None
            or generation != self._service_generation
        ):
            raise CtpAccountSessionProviderError("SESSION_NOT_CONNECTED")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or timeout <= 0
            or not isfinite(timeout)
        ):
            raise CtpAccountSessionProviderError("QUERY_BUDGET_EXCEEDED")
        started = self._monotonic()
        deadline = started + float(timeout)
        if not isfinite(started) or not isfinite(deadline):
            raise CtpAccountSessionProviderError("QUERY_BUDGET_EXCEEDED")
        feed = self._request_feed
        account_key = self._account_key
        service_generation = self._service_generation
        baseline_scope = self._session_scope
        results: dict[str, QueryResult[Any]] = {}
        for query_name, method_name in _QUERY_METHODS.items():
            now = self._monotonic()
            if not isfinite(now):
                raise CtpAccountSessionProviderError("QUERY_BUDGET_EXCEEDED")
            remaining = deadline - now
            if remaining <= 0:
                raise CtpAccountSessionProviderError("QUERY_BUDGET_EXCEEDED")
            method = getattr(feed, method_name, None)
            if not callable(method):
                raise CtpAccountSessionProviderError("QUERY_METHOD_UNAVAILABLE")
            try:
                result = method(timeout=remaining)
            except Exception:
                raise CtpAccountSessionProviderError("QUERY_FAILED") from None
            self._accept_account_query(result, query_name, baseline_scope, deadline)
            results[query_name] = result
        return self._complete_account_read(
            feed, account_key, service_generation, baseline_scope, results, deadline
        )

    def _accept_account_query(
        self, result: object, query_name: str, scope: object, deadline: float
    ) -> None:
        """Check one finished query of an account read, as soon as it ended."""
        query_finished = self._monotonic()
        if not isfinite(query_finished) or query_finished > deadline:
            raise CtpAccountSessionProviderError("QUERY_BUDGET_EXCEEDED")
        self._validate_query_result(
            result,
            query_name=query_name,
            trader=self._trader,
            scope=scope,
            now_monotonic=query_finished,
        )
        self._validate_account_query_scope(result, query_name, scope)

    def _complete_account_read(
        self,
        feed: object,
        account_key: AccountKey,
        service_generation: str,
        baseline_scope: Any,
        results: dict[str, QueryResult[Any]],
        deadline: float,
    ) -> AccountObservation:
        """The final checks and projection of an account read whose queries all ended."""
        finished = self._monotonic()
        if not isfinite(finished) or finished > deadline:
            raise CtpAccountSessionProviderError("QUERY_BUDGET_EXCEEDED")
        scope_reader = getattr(feed, "get_query_session_scope", None)
        if not callable(scope_reader):
            raise CtpAccountSessionProviderError("SESSION_SCOPE_UNTRUSTED")
        try:
            final_scope = scope_reader()
        except Exception:
            raise CtpAccountSessionProviderError("SESSION_SCOPE_UNTRUSTED") from None
        self._validate_scope(final_scope, self._trader, account_key)
        if not _same_session_scope(baseline_scope, final_scope):
            raise CtpAccountSessionProviderError("QUERY_SCOPE_CHANGED")
        if service_generation != self._service_generation:
            raise CtpAccountSessionProviderError("QUERY_SCOPE_CHANGED")
        settings = self._account_observation_settings or self._execution_settings
        projector = (
            self._execution_projector(
                baseline_scope, account_key, managed_correlation=False, settings=settings
            )
            if settings is not None
            else None
        )
        return _build_observation(
            account_key,
            results,
            self._utc_clock(),
            projector=projector,
            catalog=settings.catalog if settings is not None else None,
            trading_day=baseline_scope.trading_day,
        )

    # -- the same account read as request and response (I63-E130) -------------

    @property
    def account_read_pending(self) -> bool:
        """Whether a read begun by ``begin_read_account`` has not ended (owner state)."""
        self._check_owner(allow_unbound=True)
        return self._account_read is not None

    def begin_read_account(self, *, generation: str, timeout: float) -> CtpAccountReadRequest:
        """Start the account read of ``read_account`` without native I/O or any wait.

        ``poll_read_account`` sends its three queries (account, positions,
        orders) one after the other through the Trader's query lane, whose
        one-query-per-session rule and query spacing it shares with every
        other query of the session, and applies to each answer and to the
        whole read exactly the checks of ``read_account``, with the same
        budget: every answer must arrive within ``timeout`` of this call. One
        read exists at a time; ``read_account`` refuses while it is outstanding.
        """
        self._check_owner()
        if self._account_read is not None:
            raise CtpAccountSessionProviderError("QUERY_PENDING")
        if (
            self._request_feed is None
            or self._trader is None
            or self._account_key is None
            or self._service_generation is None
            or generation != self._service_generation
        ):
            raise CtpAccountSessionProviderError("SESSION_NOT_CONNECTED")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or timeout <= 0
            or not isfinite(timeout)
        ):
            raise CtpAccountSessionProviderError("QUERY_BUDGET_EXCEEDED")
        started = self._monotonic()
        deadline = started + float(timeout)
        if not isfinite(started) or not isfinite(deadline):
            raise CtpAccountSessionProviderError("QUERY_BUDGET_EXCEEDED")
        request = CtpAccountReadRequest(generation)
        self._account_read = _PendingAccountRead(
            request,
            self._request_feed,
            self._trader,
            self._account_key,
            self._service_generation,
            self._session_scope,
            deadline,
        )
        return request

    def poll_read_account(self, request: CtpAccountReadRequest) -> AccountObservation | None:
        """Advance a read begun by ``begin_read_account``; never sleeps or waits.

        ``None``: still outstanding. Otherwise the observation ``read_account``
        would have built. A failed read raises the finite error ``read_account``
        raises for the same cause and is discarded: a read that ran out of its
        budget, or whose session, scope or generation changed meanwhile, ends
        failed and none of its answers is ever used.
        """
        self._check_owner()
        pending = self._account_read
        if pending is None or pending.request is not request:
            raise CtpAccountSessionProviderError("QUERY_REQUEST_UNKNOWN")
        try:
            observation = self._advance_account_read(pending)
        except BaseException:
            self._discard_account_read()
            raise
        if observation is not None:
            self._account_read = None
        return observation

    def cancel_read_account(self, request: CtpAccountReadRequest) -> None:
        """Discard a read begun by ``begin_read_account``; another handle is ignored.

        A query already sent is sealed locally; CTP has no query cancel, so the
        session's query lane stays reserved until the venue's last packet.
        """
        self._check_owner()
        pending = self._account_read
        if pending is not None and pending.request is request:
            self._discard_account_read()

    def _discard_account_read(self) -> None:
        pending, self._account_read = self._account_read, None
        if pending is not None and pending.query is not None:
            query, pending.query = pending.query, None
            pending.trader.cancel_query(query)

    def _advance_account_read(self, pending: _PendingAccountRead) -> AccountObservation | None:
        names = tuple(_QUERY_METHODS)
        while pending.index < len(names):
            # The provider still serves the exact session the read began on.
            if (
                self._request_feed is not pending.feed
                or self._trader is not pending.trader
                or self._account_key is not pending.account_key
                or self._service_generation != pending.service_generation
                or not _same_session_scope(pending.baseline_scope, self._session_scope)
            ):
                raise CtpAccountSessionProviderError("QUERY_SCOPE_CHANGED")
            now = self._monotonic()
            if not isfinite(now) or now >= pending.deadline:
                raise CtpAccountSessionProviderError("QUERY_BUDGET_EXCEEDED")
            query_name = names[pending.index]
            trader = pending.trader
            if pending.query is None:
                begin = getattr(trader, "begin_query", None)
                if not callable(begin):
                    raise CtpAccountSessionProviderError("QUERY_METHOD_UNAVAILABLE")
                try:
                    pending.query = begin(query_name, timeout=pending.deadline - now)
                except Exception:
                    raise CtpAccountSessionProviderError("QUERY_FAILED") from None
            try:
                result = trader.poll_query(pending.query)
            except Exception:
                raise CtpAccountSessionProviderError("QUERY_FAILED") from None
            if result is None:
                return None  # the next poll checks the budget first
            # The Trader retired the finished query's handle.
            pending.query = None
            self._accept_account_query(result, query_name, pending.baseline_scope, pending.deadline)
            pending.results[query_name] = result
            pending.index += 1
        return self._complete_account_read(
            pending.feed,
            pending.account_key,
            pending.service_generation,
            pending.baseline_scope,
            pending.results,
            pending.deadline,
        )

    def borrow_request_feed(self) -> object:
        """Borrow the exact current feed after source and account revalidation.

        This never connects or creates a replacement trader. A changed native
        session must first pass ``refresh_session`` on the owner thread.
        """
        self._check_owner()
        from bt_api_ctp.ctp.client import TraderClient
        from bt_api_ctp.feeds.live_ctp_feed import CtpRequestDataFuture

        feed, trader, account = self._request_feed, self._trader, self._account_key
        if (
            type(feed) is not CtpRequestDataFuture
            or type(trader) is not TraderClient
            or type(account) is not AccountKey
            or feed.trader_client is not trader
        ):
            raise CtpAccountSessionProviderError("SESSION_SCOPE_UNTRUSTED")
        feed._allow_implicit_connect = False
        scope = feed.get_query_session_scope()
        self._validate_scope(scope, trader, account)
        if not _same_session_scope(self._session_scope, scope):
            raise CtpAccountSessionProviderError("QUERY_SCOPE_CHANGED")
        return feed

    def refresh_session(self) -> None:
        """Bind future reads to a freshly validated session of the same trader."""
        self._check_owner()
        from bt_api_ctp.ctp.client import TraderClient
        from bt_api_ctp.feeds.live_ctp_feed import CtpRequestDataFuture

        feed, trader, account = self._request_feed, self._trader, self._account_key
        if (
            type(feed) is not CtpRequestDataFuture
            or type(trader) is not TraderClient
            or type(account) is not AccountKey
            or feed.trader_client is not trader
            or self._execution_settings is not None
        ):
            raise CtpAccountSessionProviderError("SESSION_SCOPE_UNTRUSTED")
        feed._allow_implicit_connect = False
        scope = feed.get_query_session_scope()
        self._validate_scope(scope, trader, account)
        previous = self._session_scope
        if (
            type(previous) is not _QuerySessionScope
            or scope.issuer is not previous.issuer
            or scope.account_fingerprint != previous.account_fingerprint
            or scope.broker_id != previous.broker_id
            or scope.investor_id != previous.investor_id
            or scope.connection_generation < previous.connection_generation
        ):
            raise CtpAccountSessionProviderError("QUERY_SCOPE_CHANGED")
        self._session_scope = scope
        self._native_connection_generation = scope.connection_generation

    def close(self) -> bool:
        """Stop the exact native trader; false leaves its reference in custody."""

        self._check_owner(allow_unbound=True)
        # An outstanding request/response read never completes after a close.
        self._discard_account_read()
        feed = self._request_feed
        try:
            feed_trader = None if feed is None else getattr(feed, "_trader", None)
        except Exception:
            return False
        trader = self._trader if self._trader is not None else feed_trader
        if self._trader is not None and feed_trader is not self._trader:
            return False
        if trader is None:
            if type(self._native_owner_created) is not bool:
                # Unknown startup custody is not a no-native close proof.
                return False
            if self._native_owner_created is True:
                # A previously confirmed stop is idempotent. A missing
                # receipt for a claimed owner is not enough to release it.
                if self.last_native_stop_receipt is not None:
                    return True
                try:
                    startup_receipt = self.last_native_startup_stop_receipt
                except CtpAccountSessionProviderError:
                    return False
                return (
                    type(startup_receipt) is CtpNativeStartupStopReceipt
                    and startup_receipt.complete is True
                    and startup_receipt.outcome == "api_created_released"
                )
            if (
                self._native_connection_generation is not None
                or self._last_native_stop_receipt is not None
            ):
                return False
            self._request_feed = None
            self._trader = None
            self._session_scope = None
            self._service_generation = None
            self._execution = None
            self._account_key = None
            return True
        attempt = self._startup_attempt
        if type(attempt) is CtpNativeStartupAttempt and attempt.phase == "factory_uncertain":
            # A retained factory attempt may resolve, but must remain the same
            # exact client and attempt before a later receipt can release it.
            try:
                current_attempt = trader.native_startup_attempt
            except Exception:
                return False
            if (
                type(current_attempt) is CtpNativeStartupAttempt
                and current_attempt.phase == "api_created"
                and current_attempt.api_attempt_id == attempt.api_attempt_id
                and current_attempt._client_binding is attempt._client_binding
            ):
                attempt = current_attempt
                self._startup_attempt = attempt
        if type(attempt) is CtpNativeStartupAttempt:
            # Generation-zero cleanup is an additive startup-specific API.
            # Keep the established stop_and_wait() return contract for every
            # existing active-session caller.
            stop_and_wait = getattr(trader, "stop_startup_and_wait", None)
        else:
            stop_and_wait = getattr(trader, "stop_and_wait", None)
        if not callable(stop_and_wait):
            return False
        # A reconnect may advance the same native trader's generation after
        # the initial scope. Bind the stop to the current exact client before
        # issuing it; the old query scope is never relabeled.
        expected_stop_generation = self._native_connection_generation
        from bt_api_ctp.ctp.client import TraderClient

        if type(trader) is TraderClient and attempt is None and self._native_owner_created is True:
            try:
                current_generation = trader.connection_generation
            except Exception:
                return False
            if (
                type(current_generation) is not int
                or current_generation <= 0
                or (
                    expected_stop_generation is not None
                    and current_generation < expected_stop_generation
                )
            ):
                return False
            expected_stop_generation = current_generation
        try:
            receipt = stop_and_wait(timeout=self._stop_timeout_seconds)
        except Exception:
            return False
        if type(receipt) is CtpNativeStartupStopReceipt:
            if (
                type(attempt) is not CtpNativeStartupAttempt
                or receipt.api_attempt_id != attempt.api_attempt_id
                or receipt._client_binding is not attempt._client_binding
                or receipt.complete is not True
            ):
                return False
            if (
                receipt.outcome == "preflight_no_owner"
                and attempt.phase == "preflight_no_owner"
                and attempt.api_attempt_id is None
            ):
                self._native_owner_created = False
                self._native_connection_generation = None
            elif (
                receipt.outcome == "api_created_released"
                and attempt.phase == "api_created"
                and type(attempt.api_attempt_id) is str
                and attempt.api_attempt_id == receipt.api_attempt_id
            ):
                # Startup cleanup closes an API attempt, not an active session;
                # keep its zero connection generation out of the active slot.
                self._native_owner_created = True
                self._native_connection_generation = None
            else:
                return False
            self._last_native_startup_stop_receipt = receipt
            if feed is not None and getattr(feed, "_trader", None) is trader:
                feed._trader = None
                feed._connected = False
            self._trader = None
            self._request_feed = None
            self._session_scope = None
            self._service_generation = None
            self._execution = None
            self._account_key = None
            return True
        scope_generation = (
            self._session_scope.connection_generation
            if type(self._session_scope) is _QuerySessionScope
            else None
        )
        expected_generation = expected_stop_generation or scope_generation
        if not _native_stop_confirmed(receipt, expected_generation=expected_generation):
            return False
        self._native_connection_generation = receipt.connection_generation
        self._native_owner_created = True
        self._last_native_stop_receipt = receipt
        if feed is not None and getattr(feed, "_trader", None) is trader:
            # The exact native stop receipt succeeded.  Detach the already
            # stopped client so a later read cannot reconnect implicitly.
            feed._trader = None
            feed._connected = False
        self._trader = None
        self._request_feed = None
        self._session_scope = None
        self._service_generation = None
        self._execution = None
        self._account_key = None
        return True

    def _validate_scope(self, scope: object, trader: object, account_key: AccountKey) -> None:
        if (
            type(scope) is not _QuerySessionScope
            or not _issued_by(trader, scope.issuer)
            or scope.read_only_ready is not True
            or type(scope.connection_generation) is not int
            or scope.connection_generation <= 0
            or type(scope.account_fingerprint) is not str
            or not scope.account_fingerprint
            or type(scope.investor_id) is not str
            or not scope.investor_id
            or type(scope.broker_id) is not str
            or not scope.broker_id
            or type(scope.trading_day) is not str
            or not scope.trading_day
            or scope.investor_id != account_key.account_id
            or scope.broker_id != account_key.subaccount_id
        ):
            raise CtpAccountSessionProviderError("SESSION_SCOPE_UNTRUSTED")

    def _validate_query_result(
        self,
        result: object,
        *,
        query_name: str,
        trader: object,
        scope: object,
        now_monotonic: float,
    ) -> None:
        if (
            type(result) is not QueryResult
            or type(scope) is not _QuerySessionScope
            or result.request_type != query_name
            or result.complete is not True
            or result.is_last_seen is not True
            or result.timed_out is not False
            or result.unsupported is not False
            or not (
                result.error_code is None
                or (type(result.error_code) is int and result.error_code == 0)
            )
            or result.connection_generation != scope.connection_generation
            or result.account_fingerprint != scope.account_fingerprint
            or type(result.query_source) is not _QuerySource
        ):
            raise CtpAccountSessionProviderError("QUERY_INCOMPLETE")
        source = result.query_source
        if (
            source._seal is not _QUERY_SOURCE_SEAL
            or not _issued_by(trader, source.issuer)
            or source.request_type != query_name
            or type(result.request_id) is not int
            or result.request_id <= 0
            or type(source.request_id) is not int
            or source.request_id != result.request_id
            or source.connection_generation != scope.connection_generation
            or source.account_fingerprint != scope.account_fingerprint
            or source.trading_day != scope.trading_day
            or source.broker_id != scope.broker_id
            or source.investor_id != scope.investor_id
            or source.records_sha256 is None
            or source.started_at_utc != result.started_at_utc
            or source.completed_at_utc != result.completed_at_utc
            or source.clock_domain_id != _QUERY_MONOTONIC_CLOCK_DOMAIN
            or type(source.started_monotonic) not in (int, float)
            or isinstance(source.started_monotonic, bool)
            or not isfinite(source.started_monotonic)
            or type(source.completed_monotonic) not in (int, float)
            or isinstance(source.completed_monotonic, bool)
            or not isfinite(source.completed_monotonic)
            or source.completed_monotonic < source.started_monotonic
            or source.completed_monotonic > now_monotonic
            or now_monotonic - source.completed_monotonic > _QUERY_EVIDENCE_MAX_TTL_SECONDS
            or type(source.trusted_expires_monotonic) not in (int, float)
            or not isfinite(source.trusted_expires_monotonic)
            or source.trusted_expires_monotonic
            != (source.completed_monotonic + _QUERY_EVIDENCE_MAX_TTL_SECONDS)
            or now_monotonic > source.trusted_expires_monotonic
        ):
            raise CtpAccountSessionProviderError("QUERY_SOURCE_UNTRUSTED")
        try:
            current_digest = _query_records_digest(result.records)
        except Exception:
            raise CtpAccountSessionProviderError("QUERY_SOURCE_UNTRUSTED") from None
        if current_digest != source.records_sha256:
            raise CtpAccountSessionProviderError("QUERY_SOURCE_UNTRUSTED")

    @staticmethod
    def _validate_account_query_scope(
        result: QueryResult[Any], query_name: str, scope: _QuerySessionScope
    ) -> None:
        """Require native default scope evidence for this account snapshot.

        This covers the reader's future/futures view; CTP default business and
        currency semantics are not themselves proof of venue-wide coverage.
        """
        try:
            filters = native_account_query_filters(
                query_name, broker_id=scope.broker_id, investor_id=scope.investor_id
            )
        except (TypeError, ValueError):
            raise CtpAccountSessionProviderError("QUERY_SOURCE_UNTRUSTED")
        expected = tuple(sorted(filters.items()))
        source = result.query_source
        if (
            source.request_intent_filters != expected
            or source.request_filters != expected
            or source.request_intent_parameters != ()
            or source.request_parameters != ()
            or source.explicit_request_filters != ()
            or source.record_limit is not None
            or source.record_limit_exceeded is not False
        ):
            raise CtpAccountSessionProviderError("QUERY_SOURCE_UNTRUSTED")

    def _check_owner(self, *, allow_unbound: bool = False) -> None:
        owner = self._owner_thread_id
        if owner is None and allow_unbound:
            return
        if owner is None or threading.get_ident() != owner:
            raise CtpAccountSessionProviderError("OWNER_THREAD_REQUIRED")

    # -- Gateway execution observations (iteration 60) -------------------------

    def _execution_for(self, generation: object) -> _ExecutionGeneration:
        self._check_owner()
        if self._execution_settings is None:
            raise CtpAccountSessionProviderError("EXECUTION_OBSERVATIONS_UNAVAILABLE")
        state = self._execution
        if (
            self._request_feed is None
            or self._trader is None
            or self._account_key is None
            or self._service_generation is None
            or state is None
        ):
            raise CtpAccountSessionProviderError("SESSION_NOT_CONNECTED")
        if (
            type(generation) is not str
            or generation != self._service_generation
            or generation != state.generation
        ):
            raise CtpAccountSessionProviderError("EXECUTION_GENERATION_STALE")
        return state

    def _read_execution_observations(
        self, *, generation: str, timeout: float, limit: int
    ) -> tuple[AccountExecutionOrderObservation | AccountExecutionTradeObservation, ...]:
        """Return up to ``limit`` pending observations of ``generation``.

        Nothing is removed: the same objects are returned again until
        ``confirm_execution_observations`` removes them. New facts are read
        only when nothing is pending and the query interval has elapsed, so
        Gateway maintenance does not exceed the CTP query rate.
        """

        state = self._execution_for(generation)
        if type(limit) is not int or not 1 <= limit <= _MAX_EXECUTION_PAGE:
            raise CtpAccountSessionProviderError("EXECUTION_LIMIT_INVALID")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or timeout <= 0
            or not isfinite(timeout)
        ):
            raise CtpAccountSessionProviderError("QUERY_BUDGET_EXCEEDED")
        if not state.pending:
            now = self._monotonic()
            if not isfinite(now):
                raise CtpAccountSessionProviderError("QUERY_BUDGET_EXCEEDED")
            settings = self._execution_settings
            if settings is None:
                raise CtpAccountSessionProviderError("EXECUTION_OBSERVATIONS_UNAVAILABLE")
            if state.next_query is None or now >= state.next_query:
                state.next_query = now + settings.query_interval
                self._poll_execution(state, float(timeout))
        page = tuple(state.pending[:limit])
        state.offered = len(page)
        return page

    def _confirm_execution_observations(self, *, generation: str, count: int) -> None:
        """Remove the first ``count`` observations returned by the last read."""

        state = self._execution_for(generation)
        if type(count) is not int or not 0 <= count <= state.offered:
            raise CtpAccountSessionProviderError("EXECUTION_CONFIRM_INVALID")
        del state.pending[:count]
        state.offered -= count
        return None

    def _poll_execution(self, state: _ExecutionGeneration, timeout: float) -> None:
        """Query trades then orders once and queue only new, consistent facts.

        The whole poll is staged first: any query, source, scope or capacity
        failure raises a finite error and leaves the queue unchanged.
        """

        started = self._monotonic()
        deadline = started + timeout
        if not isfinite(started) or not isfinite(deadline):
            raise CtpAccountSessionProviderError("QUERY_BUDGET_EXCEEDED")
        feed = self._request_feed
        trader = self._trader
        account_key = self._account_key
        service_generation = self._service_generation
        baseline_scope = self._session_scope
        settings = self._execution_settings
        if account_key is None or settings is None:
            raise CtpAccountSessionProviderError("SESSION_NOT_CONNECTED")
        results: dict[str, QueryResult[Any]] = {}
        for query_name, method_name in _EXECUTION_QUERY_METHODS:
            now = self._monotonic()
            if not isfinite(now) or deadline - now <= 0:
                raise CtpAccountSessionProviderError("QUERY_BUDGET_EXCEEDED")
            method = getattr(feed, method_name, None)
            if not callable(method):
                raise CtpAccountSessionProviderError("QUERY_METHOD_UNAVAILABLE")
            try:
                result = method(timeout=deadline - now)
            except Exception:
                raise CtpAccountSessionProviderError("QUERY_FAILED") from None
            query_finished = self._monotonic()
            if not isfinite(query_finished) or query_finished > deadline:
                raise CtpAccountSessionProviderError("QUERY_BUDGET_EXCEEDED")
            self._validate_query_result(
                result,
                query_name=query_name,
                trader=trader,
                scope=baseline_scope,
                now_monotonic=query_finished,
            )
            results[query_name] = result
        scope_reader = getattr(feed, "get_query_session_scope", None)
        if not callable(scope_reader):
            raise CtpAccountSessionProviderError("SESSION_SCOPE_UNTRUSTED")
        try:
            final_scope = scope_reader()
        except Exception:
            raise CtpAccountSessionProviderError("SESSION_SCOPE_UNTRUSTED") from None
        self._validate_scope(final_scope, trader, account_key)
        if not _same_session_scope(baseline_scope, final_scope):
            raise CtpAccountSessionProviderError("QUERY_SCOPE_CHANGED")
        if service_generation != self._service_generation or state is not self._execution:
            raise CtpAccountSessionProviderError("QUERY_SCOPE_CHANGED")
        trade_rows = tuple(results["trades"].records)
        order_rows = tuple(results["orders"].records)
        if (
            len(trade_rows) > _MAX_EXECUTION_QUERY_ROWS
            or len(order_rows) > _MAX_EXECUTION_QUERY_ROWS
        ):
            raise CtpAccountSessionProviderError("EXECUTION_QUERY_TOO_LARGE")
        observed_at = _execution_observed_at(results, self._utc_clock())
        if state.projector is None:
            state.projector = self._execution_projector(baseline_scope, account_key)
        _stage_execution_poll(
            state,
            account_key,
            settings,
            self._execution_counters,
            order_rows=order_rows,
            trade_rows=trade_rows,
            observed_at=observed_at,
        )

    def _execution_projector(
        self,
        scope: object,
        account_key: AccountKey,
        *,
        managed_correlation: bool = True,
        settings: _ExecutionSettings | None = None,
    ) -> Any:
        from bt_api_ctp.execution_query_projection import CtpExecutionQueryProjector
        from bt_api_ctp.registered_sim_session import (
            CtpQuerySessionBindingError,
            _bind_validated_query_scope,
        )

        if settings is None:
            settings = self._execution_settings
        if settings is None:
            raise CtpAccountSessionProviderError("EXECUTION_OBSERVATIONS_UNAVAILABLE")
        try:
            session = _bind_validated_query_scope(scope, environment=account_key.environment)
        except CtpQuerySessionBindingError:
            raise CtpAccountSessionProviderError("SESSION_SCOPE_UNTRUSTED") from None
        try:
            return CtpExecutionQueryProjector(
                session,
                observation_issuer=settings.issuer,
                ledger_environment=account_key.environment,
                account_ref=account_key.account_key_id,
                scope_ref=settings.scope_ref if managed_correlation else None,
                managed_order_resolver=settings.order_resolver if managed_correlation else None,
            )
        except (TypeError, ValueError):
            raise CtpAccountSessionProviderError("INVALID_PROVIDER_CONFIGURATION") from None


__all__ = ["CtpAccountSessionProviderError", "CtpReadOnlyAccountSessionProvider"]
