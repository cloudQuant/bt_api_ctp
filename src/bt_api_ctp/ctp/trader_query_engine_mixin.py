"""Blocking query slot, callback aggregation, and core account/position/order/trade queries.

Split from ``ctp/client.py``.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from bt_api_ctp.instrument import normalize_ctp_instrument
from bt_api_ctp.query import (
    QueryResult,
    _query_records_digest,
    native_account_query_filters,
)

from ._client_compat import client_attr as _client_attr
from .client_native_lifecycle import (
    _CTP_QUERY_SLOT_POLL_SECONDS,
    _CTP_STOP_POLL_SECONDS,
    _MAX_QUERY_RECORDS,
)
from .client_runtime_query_models import (
    _progressive_query_wait_limits,
    _query_filter_items,
    _query_lock_until,
    _query_parameter_items,
    _QueryAccumulator,
    _read_native_query_filter_items,
    _read_native_query_parameter_items,
    _restrict_query_record,
    _rsp_error,
    _snapshot_query_record,
)
from .ctp_structs_query import (
    CThostFtdcQryInvestorPositionField,
    CThostFtdcQryOrderField,
    CThostFtdcQryTradeField,
    CThostFtdcQryTradingAccountField,
)

_logger = logging.getLogger("bt_api_ctp.ctp.client")


class _TraderQueryEngineMixin:
    """Blocking query slot, callback aggregation, and core account/position/order/trade queries."""

    def _new_query_accumulator(
        self,
        request_type: str,
        request_filters: Mapping[str, str] | None = None,
        explicit_request_filters: tuple[str, ...] = (),
        *,
        request_intent_filters: Mapping[str, str] | None = None,
        request_parameters: Mapping[str, float] | None = None,
        request_intent_parameters: Mapping[str, float] | None = None,
        record_limit: int | None = None,
    ) -> _QueryAccumulator:
        request_id = self._next_request_id()
        filter_items = _query_filter_items(request_filters)
        intent_items = (
            filter_items
            if request_intent_filters is None
            else _query_filter_items(request_intent_filters)
        )
        if intent_items != filter_items:
            raise ValueError("native query filter readback does not match request intent")
        parameter_items = _query_parameter_items(request_parameters)
        parameter_intent_items = (
            parameter_items
            if request_intent_parameters is None
            else _query_parameter_items(request_intent_parameters)
        )
        if parameter_intent_items != parameter_items:
            raise ValueError("native query parameter readback does not match request intent")
        if (
            type(explicit_request_filters) is not tuple
            or any(type(name) is not str for name in explicit_request_filters)
            or len(explicit_request_filters) != len(set(explicit_request_filters))
            or any(name not in dict(filter_items) for name in explicit_request_filters)
        ):
            raise TypeError("explicit query filter names must identify captured filters")
        with self._query_state_lock:
            source_tags = self._query_source_tags_locked()
        accumulator = _QueryAccumulator(
            request_type=request_type,
            request_id=request_id,
            connection_generation=self._connection_generation,
            account_fingerprint=self._account_fingerprint,
            started_at_utc=_client_attr("datetime", datetime).now(UTC),
            source_issuer=self._query_evidence_issuer,
            request_intent_filters=intent_items,
            request_intent_parameters=parameter_intent_items,
            trading_day=self._trading_day,
            broker_id=self._bound_broker_id,
            investor_id=self._bound_user_id,
            request_filters=filter_items,
            request_parameters=parameter_items,
            explicit_request_filters=tuple(sorted(explicit_request_filters)),
            started_monotonic=_client_attr("time", time).monotonic(),
            source_tags=source_tags,
            record_limit=record_limit,
        )
        with self._query_state_lock:
            self._query_history[request_id] = accumulator
            while len(self._query_history) > 256:
                oldest_request_id = next(iter(self._query_history))
                oldest = self._query_history[oldest_request_id]
                if not oldest.sealed:
                    break
                self._query_history.pop(oldest_request_id, None)
        return accumulator

    def _local_query_failure(
        self,
        request_type: str,
        message: str,
        *,
        unsupported: bool = False,
        timed_out: bool = False,
        include_query_source: bool = True,
        completion_origin: str = "local_preflight",
    ) -> QueryResult[Any]:
        accumulator = self._new_query_accumulator(request_type)
        if not include_query_source:
            accumulator.source_issuer = None
        accumulator.error_code = -3 if unsupported else -1
        accumulator.error_message = message
        accumulator.unsupported = unsupported
        accumulator.timed_out = timed_out
        accumulator.record_completion_origin(completion_origin)
        accumulator.completed_at_utc = _client_attr("datetime", datetime).now(UTC)
        accumulator.completed_monotonic = _client_attr("time", time).monotonic()
        accumulator.sealed = True
        accumulator.event.set()
        return accumulator.result()

    def _query_slot_blocking_locked(self) -> bool:
        """Return whether this session's outstanding native ReqQry* is still pending."""
        slot = self._query_native_inflight
        if slot is None:
            return False
        if slot[2] != self._connection_generation:
            # A new connection generation has no vendor request from the old one.
            self._query_native_inflight = None
            return False
        state = self._callback_ingress
        # A poisoned managed source rejects every Req before native code; let
        # that gate report the failure instead of waiting for the slot.
        return state is None or not state.poisoned

    def _release_query_slot_locked(self, request_id: int, request_type: str) -> None:
        """Clear the tracked native query once its own terminal packet is observed."""
        slot = self._query_native_inflight
        if (
            slot is not None
            and slot[0] == request_id
            and (slot[1] == request_type or request_type == "unknown")
        ):
            self._query_native_inflight = None

    def _wait_for_query_slot(
        self,
        request_type: str,
        timeout: Any,
        issue_deadline: float | None,
        should_stop: Callable[[], bool] | None,
    ) -> QueryResult[Any] | None:
        """Wait on the query lane for a pending native query; ``None`` means submit.

        The wait is bounded by this query's own timeout and absolute deadline
        and polls ``should_stop``. ``_query_state_lock`` is never held across
        a sleep, so the terminal callback that clears the slot is not blocked.
        """
        with self._query_state_lock:
            if not self._query_slot_blocking_locked():
                return None
        try:
            budget = float(timeout)
        except (TypeError, ValueError, OverflowError):
            budget = 0.0
        if not budget > 0 or getattr(self._native_callback_thread_state, "depth", 0) > 0:
            # On the SPI callback thread the packet that frees the slot is
            # delivered by this same thread, so waiting cannot succeed.
            budget = 0.0
        slot_deadline = _client_attr("time", time).monotonic() + budget
        if issue_deadline is not None:
            slot_deadline = min(slot_deadline, issue_deadline)
        if not math.isfinite(slot_deadline):
            # An unbounded wait is refused rather than invented.
            slot_deadline = _client_attr("time", time).monotonic()
        while True:
            if should_stop is not None and should_stop():
                return self._local_query_failure(
                    request_type, "query_cancelled", completion_origin="local_cancel"
                )
            with self._query_state_lock:
                if not self._query_slot_blocking_locked():
                    break
            remaining = slot_deadline - _client_attr("time", time).monotonic()
            if remaining <= 0:
                return self._local_query_failure(
                    request_type,
                    "query_slot_busy",
                    timed_out=True,
                    completion_origin="query_slot_busy",
                )
            _client_attr("time", time).sleep(min(_CTP_QUERY_SLOT_POLL_SECONDS, remaining))
        if not self.is_read_only_ready:
            # The slot may have been cleared by a disconnect or stop.
            return self._local_query_failure(request_type, "trader_not_logged_in")
        return None

    def _handle_query_callback(
        self,
        request_type: str,
        record: Any,
        rsp_info: Any,
        request_id: int,
        is_last: bool,
        *,
        completion_origin: str = "query_response",
    ) -> None:
        error_code, error_message = _rsp_error(rsp_info)
        terminal_callback_at_utc = None
        terminal_callback_monotonic = None
        if is_last or error_code not in (None, 0):
            terminal_callback_at_utc = _client_attr("datetime", datetime).now(UTC)
            terminal_callback_monotonic = _client_attr("time", time).monotonic()
        with self._query_state_lock:
            if terminal_callback_monotonic is not None:
                # A terminal packet ends the vendor request even when it is late
                # for a locally sealed (timed-out) accumulator; rows stay late.
                self._release_query_slot_locked(int(request_id), request_type)
            accumulator = self._query_history.get(int(request_id))
            if accumulator is None or accumulator.request_type != request_type:
                self._orphan_query_callbacks.append(
                    {
                        "request_type": request_type,
                        "request_id": request_id,
                        "connection_generation": self._connection_generation,
                        "is_last": bool(is_last),
                        "error_code": error_code,
                    }
                )
                del self._orphan_query_callbacks[:-256]
                return
            same_generation = accumulator.connection_generation == self._connection_generation
            if not same_generation:
                accumulator.late_callback_count += 1
                self._orphan_query_callbacks.append(
                    {
                        "request_type": request_type,
                        "request_id": request_id,
                        "connection_generation": self._connection_generation,
                        "is_last": bool(is_last),
                        "error_code": error_code,
                    }
                )
                del self._orphan_query_callbacks[:-256]
                return
            if (
                accumulator.sealed
                or accumulator.is_last_seen
                or accumulator.error_code not in (None, 0)
            ):
                accumulator.late_callback_count += 1
                return
            # Retain callback progress even when a valid response packet has
            # no row (for example, an empty nonterminal response). Progressive
            # waits read this timestamp under the same lock before timing out.
            accumulator.last_callback_monotonic = _client_attr("time", time).monotonic()
            if record is not None:
                if (
                    accumulator.record_limit is not None
                    and len(accumulator.records) >= accumulator.record_limit
                ):
                    # Seal on the first over-limit row before snapshotting or
                    # appending it. The partial rows remain diagnostic only;
                    # this result can never prove a complete catalog.
                    accumulator.record_limit_exceeded = True
                    accumulator.record_limit_callback_pending = False
                    accumulator.error_message = "query_record_limit_exceeded"
                    if error_code not in (None, 0):
                        accumulator.error_code = error_code
                    if is_last:
                        accumulator.is_last_seen = True
                    accumulator.record_completion_origin("record_limit")
                    accumulator.completed_at_utc = (
                        terminal_callback_at_utc
                        if terminal_callback_at_utc is not None
                        else _client_attr("datetime", datetime).now(UTC)
                    )
                    accumulator.completed_monotonic = (
                        terminal_callback_monotonic
                        if terminal_callback_monotonic is not None
                        else _client_attr("time", time).monotonic()
                    )
                    try:
                        accumulator.source_records_sha256 = _query_records_digest(
                            tuple(accumulator.records)
                        )
                    except (TypeError, ValueError):
                        accumulator.source_records_sha256 = None
                    accumulator.sealed = True
                    if accumulator.gateway_order_cut is not None:
                        accumulator.gateway_order_cut.invalid = True
                    accumulator.event.set()
                    return
                snapshot = _restrict_query_record(request_type, _snapshot_query_record(record))
                if request_type == "instruments":
                    snapshot.update(normalize_ctp_instrument(snapshot))
                    # InstrumentField proves ExpireDate but carries neither an
                    # exchange trading calendar nor a prior-day market ranking.
                    snapshot.setdefault("expiry_date", snapshot.get("ExpireDate") or None)
                    snapshot.setdefault("trading_days_to_expiry", None)
                    snapshot.setdefault("remaining_trading_days", None)
                    snapshot.setdefault("trading_calendar_evidence_complete", False)
                    snapshot.setdefault("ranking_trading_day", None)
                    snapshot.setdefault("prior_trading_day_volume", None)
                    snapshot.setdefault("prior_trading_day_open_interest", None)
                    snapshot.setdefault("prior_day_ranking_evidence_complete", False)
                accumulator.records.append(snapshot)
            if error_code not in (None, 0):
                accumulator.error_code = error_code
                accumulator.error_message = error_message
            if is_last:
                accumulator.is_last_seen = True
            if is_last or error_code not in (None, 0):
                terminal_origin = completion_origin
                if completion_origin == "query_response" and error_code in (None, 0):
                    terminal_origin = "success"
                accumulator.record_completion_origin(terminal_origin)
                # The terminal callback is the authoritative completion
                # boundary.  Capture both clocks and the raw-row digest before
                # releasing the state lock; a slow native return or a later
                # adapter conversion must not renew or mutate this evidence.
                if accumulator.completed_at_utc is None:
                    accumulator.completed_at_utc = terminal_callback_at_utc
                    accumulator.completed_monotonic = terminal_callback_monotonic
                if accumulator.source_records_sha256 is None:
                    try:
                        accumulator.source_records_sha256 = _query_records_digest(
                            tuple(accumulator.records)
                        )
                    except (TypeError, ValueError):
                        # A malformed native row remains visible to legacy
                        # callers, but cannot be promoted by the strict
                        # evidence consumer without a bound digest.
                        accumulator.source_records_sha256 = None
                if accumulator.gateway_order_cut is not None:
                    try:
                        if terminal_origin == "success":
                            accumulator.gateway_order_cut.end_locked(self, accumulator)
                        else:
                            accumulator.gateway_order_cut.invalid = True
                    except Exception:
                        accumulator.gateway_order_cut.invalid = True
                accumulator.event.set()

    def _handle_query_error(self, rsp_info: Any, request_id: int, is_last: bool) -> None:
        with self._query_state_lock:
            accumulator = self._query_history.get(int(request_id))
            request_type = accumulator.request_type if accumulator is not None else "unknown"
        self._handle_query_callback(
            request_type,
            None,
            rsp_info,
            request_id,
            is_last,
            completion_origin="response_error",
        )

    def _execute_query(
        self,
        request_type: str,
        submit: Callable[[int], Any] | None,
        timeout: float,
        *,
        request_filter_field: Any | None = None,
        request_intent_filters: Mapping[str, str] | None = None,
        request_intent_parameters: Mapping[str, float] | None = None,
        explicit_request_filters: tuple[str, ...] = (),
        should_stop: Callable[[], bool] | None = None,
        max_duration: float | None = None,
        deadline_monotonic: float | None = None,
        max_records: int | None = None,
    ) -> QueryResult[Any]:
        if max_records is not None and (
            type(max_records) is not int or max_records < 1 or max_records > _MAX_QUERY_RECORDS
        ):
            raise ValueError("max_records must be an exact integer from 1 to 100000")
        issue_deadline: float | None = None
        if deadline_monotonic is not None:
            if type(deadline_monotonic) not in (int, float):
                return self._local_query_failure(
                    request_type,
                    "query_deadline_invalid",
                    unsupported=True,
                    include_query_source=False,
                )
            try:
                issue_deadline = float(deadline_monotonic)
            except (OverflowError, ValueError):
                return self._local_query_failure(
                    request_type,
                    "query_deadline_invalid",
                    unsupported=True,
                    include_query_source=False,
                )
            if not math.isfinite(issue_deadline):
                return self._local_query_failure(
                    request_type,
                    "query_deadline_invalid",
                    unsupported=True,
                    include_query_source=False,
                )
        progressive_idle_timeout, progressive_max_duration = _progressive_query_wait_limits(
            timeout, max_duration
        )
        if issue_deadline is not None and _client_attr("time", time).monotonic() >= issue_deadline:
            return self._local_query_failure(
                request_type,
                "query_deadline_exceeded",
                timed_out=True,
                completion_origin="deadline",
            )
        if should_stop is not None and should_stop():
            return self._local_query_failure(
                request_type, "query_cancelled", completion_origin="local_cancel"
            )
        if not self.is_read_only_ready:
            return self._local_query_failure(request_type, "trader_not_logged_in")
        if not callable(submit):
            return self._local_query_failure(
                request_type,
                "native_query_unsupported",
                unsupported=True,
            )
        with _query_lock_until(self._query_lock, issue_deadline) as lock_acquired:
            if not lock_acquired:
                return self._local_query_failure(
                    request_type,
                    "query_deadline_exceeded",
                    timed_out=True,
                    completion_origin="deadline",
                )
            if (
                issue_deadline is not None
                and _client_attr("time", time).monotonic() >= issue_deadline
            ):
                return self._local_query_failure(
                    request_type,
                    "query_deadline_exceeded",
                    timed_out=True,
                    completion_origin="deadline",
                )
            slot_failure = self._wait_for_query_slot(
                request_type, timeout, issue_deadline, should_stop
            )
            if slot_failure is not None:
                return slot_failure
            elapsed = _client_attr("time", time).monotonic() - self._last_query_submitted_at
            wait_time = self._query_interval - elapsed
            if wait_time > 0:
                if should_stop is None and issue_deadline is None:
                    _client_attr("time", time).sleep(wait_time)
                else:
                    stop_wait = threading.Event()
                    wait_deadline = _client_attr("time", time).monotonic() + wait_time
                    while True:
                        if should_stop is not None and should_stop():
                            return self._local_query_failure(
                                request_type,
                                "query_cancelled",
                                completion_origin="local_cancel",
                            )
                        now = _client_attr("time", time).monotonic()
                        remaining = wait_deadline - now
                        if issue_deadline is not None:
                            remaining = min(remaining, issue_deadline - now)
                            if remaining <= 0 and now >= issue_deadline:
                                return self._local_query_failure(
                                    request_type,
                                    "query_deadline_exceeded",
                                    timed_out=True,
                                    completion_origin="deadline",
                                )
                        if remaining <= 0:
                            break
                        stop_wait.wait(min(_CTP_STOP_POLL_SECONDS, remaining))
            if (
                issue_deadline is not None
                and _client_attr("time", time).monotonic() >= issue_deadline
            ):
                return self._local_query_failure(
                    request_type,
                    "query_deadline_exceeded",
                    timed_out=True,
                    completion_origin="deadline",
                )
            try:
                request_intent_items = _query_filter_items(request_intent_filters)
                request_filter_items = _read_native_query_filter_items(
                    request_filter_field,
                    request_intent_items,
                )
            except (TypeError, ValueError) as exc:
                return self._local_query_failure(
                    request_type,
                    f"native_query_filter_readback_failed:{exc}",
                    unsupported=True,
                    include_query_source=False,
                )
            try:
                request_intent_parameter_items = _query_parameter_items(request_intent_parameters)
                request_parameter_items = _read_native_query_parameter_items(
                    request_filter_field,
                    request_intent_parameter_items,
                )
            except (TypeError, ValueError) as exc:
                return self._local_query_failure(
                    request_type,
                    f"native_query_parameter_readback_failed:{exc}",
                    unsupported=True,
                    include_query_source=False,
                )
            if should_stop is not None and should_stop():
                return self._local_query_failure(
                    request_type, "query_cancelled", completion_origin="local_cancel"
                )
            if (
                issue_deadline is not None
                and _client_attr("time", time).monotonic() >= issue_deadline
            ):
                return self._local_query_failure(
                    request_type,
                    "query_deadline_exceeded",
                    timed_out=True,
                    completion_origin="deadline",
                )
            accumulator = self._new_query_accumulator(
                request_type,
                dict(request_filter_items),
                explicit_request_filters=explicit_request_filters,
                request_intent_filters=dict(request_intent_items),
                request_parameters=dict(request_parameter_items),
                request_intent_parameters=dict(request_intent_parameter_items),
                record_limit=max_records,
            )
            with self._query_state_lock:
                # Reserve the slot before releasing the lane so a concurrent
                # query cannot submit between this decision and the native call.
                self._query_native_inflight = (
                    accumulator.request_id,
                    request_type,
                    accumulator.connection_generation,
                )
            self._last_query_submitted_at = _client_attr("time", time).monotonic()

        # Release the query-rate lock before entering native code. A vendor
        # Req may synchronously invoke a callback on this thread or wait for a
        # callback thread that must acquire SDK state locks.
        if should_stop is not None and should_stop():
            with self._query_state_lock:
                self._release_query_slot_locked(accumulator.request_id, request_type)
                if not accumulator.event.is_set() and not accumulator.is_last_seen:
                    accumulator.record_completion_origin("local_cancel")
                    accumulator.error_code = -1
                    accumulator.error_message = "query_cancelled"
                    accumulator.completed_at_utc = _client_attr("datetime", datetime).now(UTC)
                    accumulator.completed_monotonic = _client_attr("time", time).monotonic()
                    accumulator.sealed = True
                    accumulator.event.set()
                return accumulator.result()
        if issue_deadline is not None and _client_attr("time", time).monotonic() >= issue_deadline:
            with self._query_state_lock:
                self._release_query_slot_locked(accumulator.request_id, request_type)
            return self._mark_query_deadline_exceeded(accumulator)
        self._record_request(f"query_{request_type}")
        if issue_deadline is not None and _client_attr("time", time).monotonic() >= issue_deadline:
            with self._query_state_lock:
                self._release_query_slot_locked(accumulator.request_id, request_type)
            return self._mark_query_deadline_exceeded(accumulator)
        try:
            ret = submit(accumulator.request_id)
        except Exception as exc:
            with self._query_state_lock:
                # Keep liveness: a failed submit is not tracked as outstanding.
                self._release_query_slot_locked(accumulator.request_id, request_type)
                accumulator.record_completion_origin("submit_exception")
                accumulator.error_code = -4
                accumulator.error_message = f"query_submit_exception:{type(exc).__name__}"
                accumulator.completed_at_utc = _client_attr("datetime", datetime).now(UTC)
                accumulator.completed_monotonic = _client_attr("time", time).monotonic()
                accumulator.sealed = True
                accumulator.event.set()
                return accumulator.result()
        accumulator.submit_code = None if ret is None else int(ret)
        if ret not in (None, 0):
            # A rejected Req (-1/-2/-3) never became a vendor-side request.
            with self._query_state_lock:
                self._release_query_slot_locked(accumulator.request_id, request_type)
        if issue_deadline is not None and _client_attr("time", time).monotonic() >= issue_deadline:
            return self._mark_query_deadline_exceeded(accumulator)
        if ret not in (None, 0):
            with self._query_state_lock:
                accumulator.record_completion_origin("submit_rejected")
                accumulator.error_code = int(ret)
                accumulator.error_message = "query_submit_rejected"
                accumulator.completed_at_utc = _client_attr("datetime", datetime).now(UTC)
                accumulator.completed_monotonic = _client_attr("time", time).monotonic()
                accumulator.sealed = True
                accumulator.event.set()
                return accumulator.result()
        cancelled = False
        if progressive_idle_timeout is not None and progressive_max_duration is not None:
            # The idle timeout bounds silence between response packets; valid
            # callback progress extends it, while the total duration remains
            # a hard cap measured from the query's native submission window.
            hard_deadline = accumulator.started_monotonic + progressive_max_duration
            if issue_deadline is not None:
                hard_deadline = min(hard_deadline, issue_deadline)
            idle_deadline = accumulator.started_monotonic + progressive_idle_timeout
            last_progress: float | None = None
            while True:
                if accumulator.event.is_set():
                    observed = True
                    break
                if should_stop is not None and should_stop():
                    cancelled = True

                with self._query_state_lock:
                    terminal_observed = (
                        accumulator.event.is_set()
                        or accumulator.is_last_seen
                        or accumulator.error_code not in (None, 0)
                    )
                    if terminal_observed:
                        observed = True
                        break

                    callback_at = accumulator.last_callback_monotonic
                    now = _client_attr("time", time).monotonic()
                    if callback_at is not None and (
                        last_progress is None or callback_at > last_progress
                    ):
                        last_progress = callback_at
                        idle_deadline = min(
                            callback_at + progressive_idle_timeout,
                            hard_deadline,
                        )

                    if cancelled:
                        accumulator.record_completion_origin("local_cancel")
                        accumulator.error_code = -1
                        accumulator.error_message = "query_cancelled"
                        accumulator.completed_at_utc = _client_attr("datetime", datetime).now(UTC)
                        accumulator.completed_monotonic = now
                        accumulator.sealed = True
                        accumulator.event.set()
                        return accumulator.result()

                    deadline = min(idle_deadline, hard_deadline)
                    remaining = deadline - now
                    if remaining <= 0:
                        # Reaching this decision while holding the callback
                        # lock seals the request atomically against later
                        # packets. A terminal callback already recorded above
                        # still wins the deadline race.
                        accumulator.timed_out = True
                        if issue_deadline is not None and now >= issue_deadline:
                            accumulator.record_completion_origin("deadline")
                            accumulator.error_message = "query_deadline_exceeded"
                        else:
                            accumulator.record_completion_origin("timeout")
                            accumulator.error_message = "query_timeout"
                        accumulator.completed_at_utc = _client_attr("datetime", datetime).now(UTC)
                        accumulator.completed_monotonic = now
                        accumulator.sealed = True
                        accumulator.event.set()
                        return accumulator.result()

                accumulator.event.wait(min(_CTP_STOP_POLL_SECONDS, remaining))
        elif should_stop is None:
            wait_deadline = _client_attr("time", time).monotonic() + max(float(timeout), 0.0)
            if issue_deadline is not None:
                wait_deadline = min(wait_deadline, issue_deadline)
            observed = accumulator.event.wait(
                max(wait_deadline - _client_attr("time", time).monotonic(), 0.0)
            )
        else:
            wait_deadline = _client_attr("time", time).monotonic() + max(float(timeout), 0.0)
            if issue_deadline is not None:
                wait_deadline = min(wait_deadline, issue_deadline)
            while True:
                if accumulator.event.is_set():
                    observed = True
                    break
                if should_stop():
                    observed = False
                    cancelled = True
                    break
                remaining = wait_deadline - _client_attr("time", time).monotonic()
                if remaining <= 0:
                    observed = False
                    break
                accumulator.event.wait(min(_CTP_STOP_POLL_SECONDS, remaining))
        with self._query_state_lock:
            # If a terminal callback acquired the state lock at the timeout
            # or cancellation boundary, its result wins the race.
            terminal_observed = (
                accumulator.event.is_set()
                or accumulator.is_last_seen
                or accumulator.error_code not in (None, 0)
            )
            deadline_callback_late = (
                issue_deadline is not None
                and accumulator.completed_monotonic is not None
                and accumulator.completed_monotonic > issue_deadline
            )
            if deadline_callback_late:
                accumulator.record_completion_origin("deadline")
                accumulator.timed_out = True
                accumulator.error_message = "query_deadline_exceeded"
                terminal_observed = False
            if not observed and not terminal_observed:
                if cancelled:
                    accumulator.record_completion_origin("local_cancel")
                    accumulator.error_code = -1
                    accumulator.error_message = "query_cancelled"
                else:
                    accumulator.timed_out = True
                    if (
                        issue_deadline is not None
                        and _client_attr("time", time).monotonic() >= issue_deadline
                    ):
                        accumulator.record_completion_origin("deadline")
                        accumulator.error_message = "query_deadline_exceeded"
                    else:
                        accumulator.record_completion_origin("timeout")
                        accumulator.error_message = "query_timeout"
            if accumulator.completed_at_utc is None:
                accumulator.completed_at_utc = _client_attr("datetime", datetime).now(UTC)
                accumulator.completed_monotonic = _client_attr("time", time).monotonic()
            accumulator.sealed = True
            accumulator.event.set()
            return accumulator.result()

    def _mark_query_deadline_exceeded(self, accumulator: _QueryAccumulator) -> QueryResult[Any]:
        with self._query_state_lock:
            accumulator.record_completion_origin("deadline")
            accumulator.timed_out = True
            accumulator.error_message = "query_deadline_exceeded"
            if accumulator.completed_at_utc is None:
                accumulator.completed_at_utc = _client_attr("datetime", datetime).now(UTC)
                accumulator.completed_monotonic = _client_attr("time", time).monotonic()
            accumulator.sealed = True
            accumulator.event.set()
            return accumulator.result()

    def get_query_result(self, request_id: int) -> QueryResult[Any] | None:
        """Return current evidence, including callbacks arriving after timeout."""
        with self._query_state_lock:
            accumulator = self._query_history.get(int(request_id))
            return accumulator.result() if accumulator is not None else None

    def query_account_result(
        self,
        timeout=5,
        *,
        deadline_monotonic: float | None = None,
    ) -> QueryResult[Any]:
        field = _client_attr("CThostFtdcQryTradingAccountField", CThostFtdcQryTradingAccountField)()
        try:
            intent_filters = native_account_query_filters(
                "account", broker_id=self._bound_broker_id, investor_id=self._bound_user_id
            )
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "account",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQryTradingAccount", None) if api is not None else None
        return self._execute_query(
            "account",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryTradingAccount", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            deadline_monotonic=deadline_monotonic,
        )

    def query_account(self, timeout=5):
        """Compatibility view; incomplete queries return ``None``."""
        return self.query_account_result(timeout=timeout).first

    def query_positions_result(
        self,
        timeout=5,
        *,
        instrument_id: str = "",
        exchange_id: str = "",
        deadline_monotonic: float | None = None,
    ) -> QueryResult[Any]:
        """Read investor positions; no filter arguments means the whole account.

        ``instrument_id``/``exchange_id`` (D62-11a) are written into the native
        ``CThostFtdcQryInvestorPositionField`` and read back as request
        evidence.  A filtered result only covers the requested instrument and
        the venue may still return other rows; callers must drop them and must
        never treat a filtered (or empty filtered) result as whole-account
        evidence.  Without filter arguments the request is unchanged.
        """
        if type(instrument_id) is not str or type(exchange_id) is not str:
            return self._local_query_failure(
                "positions",
                "native_position_filter_invalid",
                unsupported=True,
                include_query_source=False,
            )
        field = _client_attr(
            "CThostFtdcQryInvestorPositionField", CThostFtdcQryInvestorPositionField
        )()
        try:
            intent_filters = native_account_query_filters(
                "positions",
                broker_id=self._bound_broker_id,
                investor_id=self._bound_user_id,
                instrument_id=instrument_id,
                exchange_id=exchange_id,
            )
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "positions",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQryInvestorPosition", None) if api is not None else None
        return self._execute_query(
            "positions",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryInvestorPosition", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            deadline_monotonic=deadline_monotonic,
        )

    def query_positions(self, timeout=5):
        result = self.query_positions_result(timeout=timeout)
        return list(result.records) if result.complete else []

    def query_orders_result(
        self,
        instrument_id="",
        exchange_id="",
        order_sys_id="",
        timeout=5,
        *,
        deadline_monotonic: float | None = None,
        max_records: int | None = None,
    ) -> QueryResult[Any]:
        field = _client_attr("CThostFtdcQryOrderField", CThostFtdcQryOrderField)()
        try:
            intent_filters = native_account_query_filters(
                "orders",
                broker_id=self._bound_broker_id,
                investor_id=self._bound_user_id,
                instrument_id=str(instrument_id or ""),
                exchange_id=str(exchange_id or ""),
                order_sys_id=str(order_sys_id or ""),
            )
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "orders",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQryOrder", None) if api is not None else None
        return self._execute_query(
            "orders",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryOrder", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            deadline_monotonic=deadline_monotonic,
            max_records=max_records,
        )

    def query_orders(self, instrument_id="", exchange_id="", order_sys_id="", timeout=5):
        result = self.query_orders_result(
            instrument_id=instrument_id,
            exchange_id=exchange_id,
            order_sys_id=order_sys_id,
            timeout=timeout,
        )
        return list(result.records) if result.complete else []

    def query_trades_result(
        self,
        instrument_id="",
        exchange_id="",
        trade_id="",
        start_time="",
        end_time="",
        timeout=5,
        *,
        deadline_monotonic: float | None = None,
        max_records: int | None = None,
    ) -> QueryResult[Any]:
        field = _client_attr("CThostFtdcQryTradeField", CThostFtdcQryTradeField)()
        intent_filters = {
            "BrokerID": self._bound_broker_id,
            "InvestorID": self._bound_user_id,
            "InstrumentID": str(instrument_id or ""),
            "ExchangeID": str(exchange_id or ""),
            "TradeID": str(trade_id or ""),
            "TradeTimeStart": str(start_time or ""),
            "TradeTimeEnd": str(end_time or ""),
        }
        try:
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "trades",
                f"native_trade_filter_unsupported:{name}",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQryTrade", None) if api is not None else None
        return self._execute_query(
            "trades",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryTrade", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            deadline_monotonic=deadline_monotonic,
            max_records=max_records,
        )

    def query_trades(self, **kwargs: Any) -> list[Any]:
        result = self.query_trades_result(**kwargs)
        return list(result.records) if result.complete else []
