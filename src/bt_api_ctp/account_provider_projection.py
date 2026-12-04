"""Execution observation staging and account snapshot projection for CTP account sessions.

Split from ``account_provider.py`` so pure row/position/order/margin projection and
bounded execution observation staging stay separated from session connection lifecycle.
"""

from __future__ import annotations

import sys
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from math import isfinite
from types import MappingProxyType
from typing import Any

from bt_api_base.account_protocol import (
    AccountBalance,
    AccountKey,
    AccountObservation,
    AccountOpenOrder,
    AccountPosition,
    AccountValuation,
)
from bt_api_base.execution_correlation_protocol import ManagedOrderObservationIssuer
from bt_api_base.execution_query_protocol import ExecutionOrderRecord, ExecutionTradeRecord
from bt_api_base.execution_row_observation_protocol import (
    AccountExecutionOrderObservation,
    AccountExecutionTradeObservation,
    execution_observation_fact_digest,
    execution_observation_fact_id,
)
from bt_api_base.market_protocol import MarketInstrumentKey

from bt_api_ctp.account_resource_coverage import CTP_ACCOUNT_RESOURCE_COVERAGE
from bt_api_ctp.ctp.client import CtpNativeStopReceipt
from bt_api_ctp.query import QueryResult, _query_records_digest

(_RESOURCE,) = CTP_ACCOUNT_RESOURCE_COVERAGE
_ACTIVE_ORDER_STATUS = frozenset({"1", "3", "b", "c"})
_TERMINAL_ORDER_STATUS = frozenset({"0", "2", "4", "5"})
_UTC = UTC
_CHINA = timezone(timedelta(hours=8))
_MAX_EXECUTION_INSTRUMENTS = 256
_MAX_EXECUTION_TRACKED = 32768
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


def _effective_max_execution_tracked() -> int:
    module = sys.modules.get("bt_api_ctp.account_provider")
    if module is not None:
        return int(getattr(module, "_MAX_EXECUTION_TRACKED", _MAX_EXECUTION_TRACKED))
    return _MAX_EXECUTION_TRACKED


class CtpAccountSessionProviderError(RuntimeError):
    """Finite, value-free error from a read-only CTP account session."""

    _CODES = frozenset(
        {
            "INVALID_PROVIDER_CONFIGURATION",
            "INVALID_ACCOUNT_KEY",
            "SESSION_NOT_CONNECTED",
            "SESSION_SCOPE_UNTRUSTED",
            "QUERY_METHOD_UNAVAILABLE",
            "QUERY_FAILED",
            "QUERY_INCOMPLETE",
            "QUERY_PENDING",
            "QUERY_REQUEST_UNKNOWN",
            "QUERY_SOURCE_UNTRUSTED",
            "QUERY_SCOPE_CHANGED",
            "QUERY_ROW_INVALID",
            "ORDER_OBSERVATION_IDENTITY_UNAVAILABLE",
            "QUERY_BUDGET_EXCEEDED",
            "OWNER_THREAD_REQUIRED",
            "NATIVE_CUSTODY_UNCERTAIN",
            "EXECUTION_OBSERVATIONS_UNAVAILABLE",
            "EXECUTION_GENERATION_STALE",
            "EXECUTION_LIMIT_INVALID",
            "EXECUTION_CONFIRM_INVALID",
            "EXECUTION_QUERY_TOO_LARGE",
            "EXECUTION_CAPACITY_EXCEEDED",
        }
    )

    def __init__(self, code: str) -> None:
        if type(code) is not str or code not in self._CODES:
            code = "CTP_ACCOUNT_PROVIDER_FAILED"
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class _ExecutionSettings:
    issuer: object
    instruments: tuple[MarketInstrumentKey, ...]
    catalog: Mapping[tuple[str, str], str]
    order_resolver: Callable[[str, MarketInstrumentKey], object] | None
    scope_ref: str | None
    query_interval: float


def _execution_settings(
    issuer: object,
    instruments: object,
    order_resolver: object,
    scope_ref: object,
    query_interval: object,
) -> _ExecutionSettings | None:
    if (
        isinstance(query_interval, bool)
        or not isinstance(query_interval, (int, float))
        or not isfinite(query_interval)
        or not 0.0 <= float(query_interval) <= 60.0
    ):
        raise CtpAccountSessionProviderError("INVALID_PROVIDER_CONFIGURATION")
    if issuer is None and instruments is None and order_resolver is None and scope_ref is None:
        return None
    if (
        issuer is None
        or instruments is None
        or not isinstance(issuer, ManagedOrderObservationIssuer)
        or type(instruments) is not tuple
        or not 1 <= len(instruments) <= _MAX_EXECUTION_INSTRUMENTS
        or (order_resolver is None) != (scope_ref is None)
        or (order_resolver is not None and not callable(order_resolver))
        or (
            scope_ref is not None
            and (
                type(scope_ref) is not str
                or not scope_ref
                or scope_ref != scope_ref.strip()
                or len(scope_ref) > 256
            )
        )
    ):
        raise CtpAccountSessionProviderError("INVALID_PROVIDER_CONFIGURATION")
    catalog: dict[tuple[str, str], str] = {}
    for key in instruments:
        if (
            type(key) is not MarketInstrumentKey
            or key.provider != "ctp"
            or key.product_type not in _EXECUTION_PRODUCT_TYPES
            or key.native_symbol != key.instrument_id
            or (key.venue, key.instrument_id) in catalog
        ):
            raise CtpAccountSessionProviderError("INVALID_PROVIDER_CONFIGURATION")
        catalog[(key.venue, key.instrument_id)] = key.product_type
    return _ExecutionSettings(
        issuer=issuer,
        instruments=instruments,
        catalog=MappingProxyType(catalog),
        order_resolver=order_resolver,  # type: ignore[arg-type]
        scope_ref=scope_ref,  # type: ignore[arg-type]
        query_interval=float(query_interval),
    )


class _ExecutionGeneration:
    """Bounded execution state of one provider generation (never persisted)."""

    __slots__ = (
        "generation",
        "projector",
        "pending",
        "offered",
        "next_query",
        "facts",
        "order_progress",
        "rows",
        "conflicted",
        "noted",
    )

    def __init__(self, generation: str) -> None:
        self.generation = generation
        self.projector: Any = None
        # Queued, not yet confirmed observations, oldest first.
        self.pending: list[AccountExecutionOrderObservation | AccountExecutionTradeObservation] = []
        self.offered = 0
        self.next_query: float | None = None
        # Published fact id -> fact digest, and order id -> (terminal, filled).
        self.facts: dict[str, str] = {}
        self.order_progress: dict[str, tuple[bool, Decimal]] = {}
        # (kind, native row digest) -> projection or refusal code.
        self.rows: dict[tuple[str, str], _ProjectedExecutionRow | str] = {}
        self.conflicted: set[tuple[str, str]] = set()
        self.noted: set[tuple[str, tuple[str, str]]] = set()


@dataclass(frozen=True)
class _ProjectedExecutionRow:
    observation: AccountExecutionOrderObservation | AccountExecutionTradeObservation
    identity: str
    fact_id: str
    fact_digest: str
    attribution_refused: bool


def _execution_observed_at(results: Mapping[str, QueryResult[Any]], utc_now: object) -> str:
    if type(utc_now) is not datetime or utc_now.utcoffset() != timedelta(0):
        raise CtpAccountSessionProviderError("QUERY_ROW_INVALID")
    completed = [result.completed_at_utc for result in results.values()]
    if (
        any(
            not isinstance(value, datetime) or value.utcoffset() != timedelta(0)
            for value in completed
        )
        or max(completed) > utc_now
    ):
        raise CtpAccountSessionProviderError("QUERY_ROW_INVALID")
    return _utc_text(max(completed))


def _project_execution_row(
    kind: str,
    row: Any,
    projector: Any,
    account_key: AccountKey,
    settings: _ExecutionSettings,
    observed_at: str,
) -> _ProjectedExecutionRow | str:
    """One native query row -> one observation, or a finite refusal code."""

    try:
        investor_id = _text(_field(row, "InvestorID"))
        broker_id = _text(_field(row, "BrokerID"))
    except Exception:
        return "FOREIGN_ACCOUNT_ROW"
    if investor_id != account_key.account_id or broker_id != account_key.subaccount_id:
        return "FOREIGN_ACCOUNT_ROW"
    try:
        venue = _text(_field(row, "ExchangeID"))
        instrument_id = _text(_field(row, "InstrumentID"))
    except Exception:
        return "ROW_UNPROJECTABLE"
    if (venue, instrument_id) not in settings.catalog:
        return "FOREIGN_INSTRUMENT_ROW"
    project = projector.project_orders if kind == "order" else projector.project_trades
    try:
        records, blockers = project(
            (row,), observed_at=observed_at, catalog_types=settings.catalog, filters={}
        )
    except Exception:
        return "ROW_UNPROJECTABLE"
    if len(records) != 1:
        if any(str(code).endswith("trading_day_mismatch") for code in blockers):
            return "TRADING_DAY_MISMATCH"
        return "ROW_UNPROJECTABLE"
    try:
        observation: AccountExecutionOrderObservation | AccountExecutionTradeObservation
        if kind == "order":
            observation = AccountExecutionOrderObservation(
                account_key, ExecutionOrderRecord.from_dict(records[0])
            )
            if observation.order.status == "unknown":
                # Not yet acknowledged by the venue: no order fact to publish.
                return "ORDER_STATE_UNCONFIRMED"
            identity = observation.order.order_id
        else:
            # CTP trade rows carry no fee: the observation has none (unknown).
            observation = AccountExecutionTradeObservation(
                account_key, ExecutionTradeRecord.from_dict(records[0])
            )
            identity = observation.trade.trade_id
        fact_id = execution_observation_fact_id(observation)
        fact_digest = execution_observation_fact_digest(observation)
    except Exception:
        return "ROW_UNPROJECTABLE"
    return _ProjectedExecutionRow(
        observation, identity, fact_id, fact_digest, attribution_refused=bool(blockers)
    )


def _stage_execution_poll(
    state: _ExecutionGeneration,
    account_key: AccountKey,
    settings: _ExecutionSettings,
    counters: dict[str, int],
    *,
    order_rows: tuple[Any, ...],
    trade_rows: tuple[Any, ...],
    observed_at: str,
) -> None:
    """Stage one poll and commit it only when it fits the generation bounds.

    Facts are keyed by Base fact id, so duplicated or reordered rows give the
    same facts. A row whose identity has conflicting rows, whose fact id was
    published with another digest, or whose order state regresses is refused
    (fail closed) instead of queued. A trade waits until an observation of
    its order has been queued, so it always follows its order's route.
    """

    new_rows: dict[tuple[str, str], _ProjectedExecutionRow | str] = {}
    new_conflicts: dict[tuple[str, str], str] = {}
    new_notes: set[tuple[str, tuple[str, str]]] = set()

    def note(code: str, key: tuple[str, str]) -> None:
        if (code, key) not in state.noted:
            new_notes.add((code, key))

    def refuse(code: str, key: tuple[str, str]) -> None:
        if key not in state.conflicted:
            new_conflicts.setdefault(key, code)

    def collect(
        kind: str, rows: tuple[Any, ...]
    ) -> list[tuple[tuple[str, str], _ProjectedExecutionRow]]:
        groups: dict[str, list[tuple[tuple[str, str], _ProjectedExecutionRow]]] = {}
        for row in rows:
            try:
                key = (kind, _query_records_digest((row,)))
            except Exception:
                raise CtpAccountSessionProviderError("QUERY_ROW_INVALID") from None
            projected = state.rows.get(key)
            if projected is None:
                projected = new_rows.get(key)
            if projected is None:
                projected = _project_execution_row(
                    kind, row, state.projector, account_key, settings, observed_at
                )
                new_rows[key] = projected
                if type(projected) is _ProjectedExecutionRow and projected.attribution_refused:
                    note("ORDER_ATTRIBUTION_REFUSED", key)
            if type(projected) is not _ProjectedExecutionRow:
                continue
            if key in state.conflicted or key in new_conflicts:
                continue
            groups.setdefault(projected.identity, []).append((key, projected))
        accepted: list[tuple[tuple[str, str], _ProjectedExecutionRow]] = []
        for members in groups.values():
            first_key, first = members[0]
            if any(
                item.fact_id != first.fact_id or item.fact_digest != first.fact_digest
                for _key, item in members[1:]
            ):
                for key, _item in members:
                    refuse("CONFLICTING_DUPLICATE_ROW", key)
                continue
            for key, _item in members[1:]:
                note("DUPLICATE_ROW_MERGED", key)
            accepted.append((first_key, first))
        return accepted

    orders = collect("order", order_rows)
    trades = collect("trade", trade_rows)
    staged_facts: dict[str, str] = {}
    staged_progress: dict[str, tuple[bool, Decimal]] = {}
    queued: list[AccountExecutionOrderObservation | AccountExecutionTradeObservation] = []

    def known_digest(fact_id: str) -> str | None:
        digest = state.facts.get(fact_id)
        return staged_facts.get(fact_id) if digest is None else digest

    for key, item in orders:
        known = known_digest(item.fact_id)
        if known is not None:
            if known != item.fact_digest:
                refuse("FACT_CONFLICT", key)
            continue
        order = item.observation.order  # type: ignore[union-attr]
        filled = Decimal(order.filled_quantity)
        previous = state.order_progress.get(order.order_id)
        if previous is not None and (previous[0] or filled < previous[1]):
            # A new state after a terminal one, or a lower cumulative fill.
            refuse("ORDER_STATE_REGRESSED", key)
            continue
        staged_facts[item.fact_id] = item.fact_digest
        staged_progress[order.order_id] = (order.status in _TERMINAL_EXECUTION_STATUSES, filled)
        queued.append(item.observation)
    for key, item in trades:
        known = known_digest(item.fact_id)
        if known is not None:
            if known != item.fact_digest:
                refuse("FACT_CONFLICT", key)
            continue
        order_id = item.observation.trade.order_id  # type: ignore[union-attr]
        if (
            order_id is not None
            and order_id not in state.order_progress
            and order_id not in staged_progress
        ):
            note("TRADE_ORDER_UNOBSERVED", key)
            continue
        staged_facts[item.fact_id] = item.fact_digest
        queued.append(item.observation)
    if (
        len(state.rows) + len(new_rows) > _effective_max_execution_tracked()
        or len(state.facts) + len(staged_facts) > _effective_max_execution_tracked()
    ):
        raise CtpAccountSessionProviderError("EXECUTION_CAPACITY_EXCEEDED")
    # Commit: nothing above mutated the generation state.
    for key, projected in new_rows.items():
        state.rows[key] = projected
        if type(projected) is str:
            counters[projected] = counters.get(projected, 0) + 1
    for key, code in new_conflicts.items():
        state.conflicted.add(key)
        counters[code] = counters.get(code, 0) + 1
    for code, key in new_notes:
        state.noted.add((code, key))
        counters[code] = counters.get(code, 0) + 1
    state.facts.update(staged_facts)
    state.order_progress.update(staged_progress)
    state.pending.extend(queued)


def _issued_by(trader: object, issuer: object) -> bool:
    """Exact issuer identity: the trader itself, or its private evidence issuer.

    A real ``TraderClient`` seals its scopes and query sources with a private
    issuer object (``issued_query_evidence``); requiring ``issuer is trader``
    refused every real client (``SESSION_SCOPE_UNTRUSTED``). Both forms are
    object-identity checks against objects the trader owns.
    """

    if issuer is trader:
        return True
    check = getattr(type(trader), "issued_query_evidence", None)
    if not callable(check):
        return False
    try:
        return check(trader, issuer) is True
    except Exception:
        return False


def _native_stop_confirmed(receipt: object, *, expected_generation: int | None) -> bool:
    return bool(
        type(receipt) is CtpNativeStopReceipt
        and type(receipt.connection_generation) is int
        and receipt.connection_generation > 0
        and (expected_generation is None or receipt.connection_generation == expected_generation)
        and receipt.complete is True
        and receipt.native_released is True
        and receipt.thread_alive is False
        and receipt.timed_out is False
        and (receipt.join_required is False or receipt.join_completed is True)
    )


def _same_session_scope(left: object, right: object) -> bool:
    return all(
        getattr(left, field, None) == getattr(right, field, None)
        for field in (
            "issuer",
            "account_fingerprint",
            "connection_generation",
            "trading_day",
            "broker_id",
            "investor_id",
            "read_only_ready",
        )
    )


def _build_observation(
    account_key: AccountKey,
    results: Mapping[str, QueryResult[Any]],
    utc_clock: datetime,
    *,
    projector: Any = None,
    catalog: Mapping[tuple[str, str], str] | None = None,
    trading_day: str,
) -> AccountObservation:
    if type(utc_clock) is not datetime or utc_clock.utcoffset() != timedelta(0):
        raise CtpAccountSessionProviderError("QUERY_ROW_INVALID")
    try:
        account_rows = tuple(results["account"].records)
        position_rows = tuple(results["positions"].records)
        order_rows = tuple(results["orders"].records)
        if (
            not account_rows
            or len(account_rows) > 64
            or len(position_rows) > 2048
            or len(order_rows) > 2048
        ):
            raise ValueError
        started = min(result.started_at_utc for result in results.values())
        completed = max(result.completed_at_utc for result in results.values())
        if (
            not isinstance(started, datetime)
            or not isinstance(completed, datetime)
            or started.utcoffset() != timedelta(0)
            or completed.utcoffset() != timedelta(0)
            or completed < started
            or completed > utc_clock
        ):
            raise ValueError
        started_text = _utc_text(started)
        completed_text = _utc_text(completed)
        observed_at = completed_text
        balances: list[AccountBalance] = []
        currencies: set[str] = set()
        for row in account_rows:
            if _text(_field(row, "AccountID")) != account_key.account_id:
                raise ValueError
            if _text(_field(row, "BrokerID")) != account_key.subaccount_id:
                raise ValueError
            currency = _text(_field(row, "CurrencyID"))
            if currency in currencies:
                raise ValueError
            currencies.add(currency)
            locked = _ctp_margin_locked_text(row)
            balances.append(
                AccountBalance(
                    resource=_RESOURCE,
                    currency=currency,
                    total=_decimal_text(_field(row, "Balance")),
                    available=_decimal_text(_field(row, "Available")),
                    locked=locked,
                    observed_at_utc=observed_at,
                )
            )
        if not balances:
            raise ValueError
        for row in (*position_rows, *order_rows):
            if (
                _text(_field(row, "InvestorID")) != account_key.account_id
                or _text(_field(row, "BrokerID")) != account_key.subaccount_id
            ):
                raise ValueError
        for row in order_rows:
            if _text(_field(row, "TradingDay")) != trading_day:
                raise ValueError
        positions = _project_positions(position_rows, observed_at)
        open_orders = _project_open_orders(order_rows, observed_at, projector, catalog, trading_day)
        valuation = None
        if len(account_rows) == 1:
            row = account_rows[0]
            valuation = AccountValuation(
                currency=_text(_field(row, "CurrencyID")),
                available_cash=_decimal_text(_field(row, "Available")),
                equity=_decimal_text(_field(row, "Balance")),
                observed_at_utc=observed_at,
            )
        observation_id = "ctp-" + uuid.uuid4().hex
        return AccountObservation(
            account_key=account_key,
            observation_id=observation_id,
            coverage=(_RESOURCE,),
            balances=tuple(balances),
            positions=positions,
            valuation=valuation,
            started_at_utc=started_text,
            completed_at_utc=completed_text,
            consistency="multi_query",
            balances_complete=True,
            positions_complete=True,
            open_orders=open_orders,
            open_orders_complete=True,
        )
    except CtpAccountSessionProviderError:
        raise
    except Exception:
        raise CtpAccountSessionProviderError("QUERY_ROW_INVALID") from None


def _project_positions(rows: tuple[Any, ...], observed_at: str) -> tuple[AccountPosition, ...]:
    totals: dict[tuple[str, str, str], int] = defaultdict(int)
    today_totals: dict[tuple[str, str, str], int] = defaultdict(int)
    unknown_split: set[tuple[str, str, str]] = set()
    for row in rows:
        instrument_id = _text(_field(row, "InstrumentID"))
        exchange_id = _text(_field(row, "ExchangeID"))
        side_code = _text(_field(row, "PosiDirection"))
        side = {"1": "net", "2": "long", "3": "short"}.get(side_code)
        if side is None:
            raise ValueError
        quantity = _integer(_field(row, "Position"))
        if quantity < 0:
            raise ValueError
        if quantity:
            totals[(exchange_id, instrument_id, side)] += quantity
            # D62-22: CTP reports today's part per row (SHFE/INE split today
            # and history rows; other venues report both on one row).  A row
            # without the field leaves the split unknown, never zero.
            try:
                raw_today = _field(row, "TodayPosition")
            except (ValueError, AttributeError):
                raw_today = None
            key = (exchange_id, instrument_id, side)
            if raw_today is None:
                unknown_split.add(key)
            else:
                today = _integer(raw_today)
                if today < 0 or today > quantity:
                    raise ValueError
                today_totals[key] += today
    if len(totals) > 2048:
        raise ValueError
    projected: list[AccountPosition] = []
    for (exchange_id, instrument_id, side), quantity in sorted(totals.items()):
        split_known = (exchange_id, instrument_id, side) not in unknown_split
        today_quantity = today_totals.get((exchange_id, instrument_id, side), 0)
        instrument = MarketInstrumentKey(
            provider="ctp",
            venue=exchange_id,
            environment="simnow",
            product_type="future",
            instrument_id=instrument_id,
            native_symbol=instrument_id,
        )
        projected.append(
            AccountPosition(
                resource=_RESOURCE,
                instrument=instrument,
                side=side,
                quantity=str(quantity),
                qty_unit="contract",
                average_price=None,
                price_currency=None,
                observed_at_utc=observed_at,
                today_quantity=str(today_quantity) if split_known else None,
                yesterday_quantity=str(quantity - today_quantity) if split_known else None,
            )
        )
    return tuple(projected)


def _project_open_orders(
    rows: tuple[Any, ...],
    observed_at: str,
    projector: Any,
    catalog: Mapping[tuple[str, str], str] | None,
    trading_day: str,
) -> tuple[AccountOpenOrder, ...]:
    if projector is None:
        if not rows:
            return ()
        from bt_api_ctp.execution_query_projection import _snapshot_order_status

        for row in rows:
            status = _text(_field(row, "OrderStatus"))
            if status in _ACTIVE_ORDER_STATUS:
                raise CtpAccountSessionProviderError("ORDER_OBSERVATION_IDENTITY_UNAVAILABLE")
            if status not in _TERMINAL_ORDER_STATUS:
                raise ValueError
            _snapshot_order_status(row, trading_day)
        return ()
    records, blockers = projector.project_open_orders(
        rows, observed_at=observed_at, catalog_types=catalog, filters={}
    )
    if blockers:
        raise ValueError
    result = tuple(AccountOpenOrder.from_dict(record) for record in records)
    if (
        len(result) > 2048
        or len({order.order_id for order in result}) != len(result)
        or any(
            order.resource != _RESOURCE
            or order.instrument.product_type != "future"
            or order.client_order_id is not None
            for order in result
        )
    ):
        raise ValueError
    return result


def _field(row: Any, name: str) -> Any:
    if isinstance(row, Mapping):
        if name not in row:
            raise ValueError
        return row[name]
    return getattr(row, name)


def _text(value: Any) -> str:
    if type(value) is bytes:
        value = value.decode("gbk", errors="strict")
    if type(value) not in (str, int) or not str(value).strip():
        raise ValueError
    result = str(value).strip()
    if not result.isprintable() or len(result.encode("utf-8")) > 256:
        raise ValueError
    return result


def _optional_text(value: Any) -> str | None:
    if value is None or (type(value) is str and not value) or (type(value) is bytes and not value):
        return None
    return _text(value)


def _ctp_margin_locked_text(row: Any) -> str | None:
    """Project real CTP occupied + frozen margin (``CurrMargin`` + optional ``FrozenMargin``).

    Returns ``None`` when ``CurrMargin`` is absent so rows without margin fields
    stay explicitly unknown instead of fabricating zero.
    """
    raw_curr = (
        row.get("CurrMargin") if isinstance(row, Mapping) else getattr(row, "CurrMargin", None)
    )
    if raw_curr is None:
        return None
    total_margin = Decimal(_decimal_text(raw_curr))
    if total_margin < 0:
        raise ValueError
    raw_frozen = (
        row.get("FrozenMargin") if isinstance(row, Mapping) else getattr(row, "FrozenMargin", None)
    )
    if raw_frozen is not None:
        frozen_margin = Decimal(_decimal_text(raw_frozen))
        if frozen_margin < 0:
            raise ValueError
        total_margin += frozen_margin
    return _decimal_text(total_margin)


def _decimal_text(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        raise ValueError
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValueError from None
    if not number.is_finite():
        raise ValueError
    if number == 0:
        return "0"
    return format(number.normalize(), "f")


def _integer(value: Any) -> int:
    number = Decimal(_decimal_text(value))
    if number != number.to_integral_value():
        raise ValueError
    return int(number)


def _ctp_datetime_utc(date_value: Any, time_value: Any) -> str:
    date_text = _text(date_value)
    time_text = _text(time_value)
    created = datetime.strptime(date_text + time_text, "%Y%m%d%H:%M:%S").replace(tzinfo=_CHINA)
    return _utc_text(created.astimezone(_UTC))


def _utc_text(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError
    return value.astimezone(_UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


__all__ = ["CtpAccountSessionProviderError"]
