"""Non-blocking async instrument query and generic non-blocking query lane.

Split from ``ctp/client.py``.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from datetime import UTC, datetime
from typing import Any

from bt_api_ctp.query import (
    QueryResult,
    native_account_query_filters,
)

from ._client_compat import client_attr as _client_attr
from .client_auth_models import (
    CtpExecutionGateError,
)
from .client_native_lifecycle import (
    _MAX_QUERY_RECORDS,
)
from .client_runtime_query_models import (
    _NONBLOCKING_QUERY_KINDS,
    CtpInstrumentQueryHandle,
    CtpQueryHandle,
    _AsyncInstrumentQuery,
    _NonblockingQuery,
    _query_filter_items,
    _QueryAccumulator,
    _read_native_query_filter_items,
    _read_native_query_parameter_items,
)
from .ctp_structs_query import (
    CThostFtdcQryInstrumentField,
    CThostFtdcQryInvestorPositionField,
    CThostFtdcQryOrderField,
    CThostFtdcQryTradeField,
    CThostFtdcQryTradingAccountField,
)

_logger = logging.getLogger("bt_api_ctp.ctp.client")


class _TraderQueryNonblockingMixin:
    """Non-blocking async instrument query and generic non-blocking query lane."""

    def _async_instrument_session_current_locked(self, state: _AsyncInstrumentQuery) -> bool:
        return (
            self._api is state.api
            and self._spi is state.spi
            and self._session_native_api is state.session_api
            and self._connection_generation == state.generation
            and self._account_fingerprint == state.fingerprint
            and self._trading_day == state.trading_day
            and self._current_login_identity_locked() is state.login
            and self._query_source_tags_locked() == state.source_tags
        )

    def _async_instrument_owned(self, handle: CtpInstrumentQueryHandle) -> _AsyncInstrumentQuery:
        if type(handle) is not CtpInstrumentQueryHandle:
            raise ValueError("ctp_async_query_handle_invalid")
        state = self._async_instrument_queries.get(handle)
        if state is None:
            raise ValueError("ctp_async_query_handle_invalid")
        if state.pid != os.getpid() or state.thread is not threading.current_thread():
            raise RuntimeError("ctp_async_query_owner_mismatch")
        return state

    def begin_instruments_query(
        self, *, instrument_id: str, exchange_id: str, timeout: float = 5.0, max_records: int = 2
    ) -> CtpInstrumentQueryHandle:
        """Reserve a local owner-bound query, without entering native code.

        Polls never sleep or wait for the query-rate lane. A vendor Req entered
        by a later poll cannot be interrupted and may itself block in native code.
        """
        for value in (instrument_id, exchange_id):
            if (
                type(value) is not str
                or not value
                or value != value.strip()
                or not value.isascii()
                or not value.isprintable()
                or len(value) > 128
            ):
                raise ValueError("ctp_async_query_filter_invalid")
        if type(timeout) not in (int, float):
            raise ValueError("ctp_async_query_timeout_invalid")
        try:
            timeout = float(timeout)
        except (OverflowError, ValueError):
            raise ValueError("ctp_async_query_timeout_invalid") from None
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("ctp_async_query_timeout_invalid")
        if type(max_records) is not int or not 1 <= max_records <= _MAX_QUERY_RECORDS:
            raise ValueError("ctp_async_query_record_limit_invalid")
        deadline = _client_attr("time", time).monotonic() + float(timeout)
        if not math.isfinite(deadline):
            raise ValueError("ctp_async_query_timeout_invalid")
        if not self._query_state_lock.acquire(blocking=False):
            raise RuntimeError("ctp_async_query_state_busy")
        try:
            if len(self._async_instrument_queries) >= 64:
                raise RuntimeError("ctp_async_query_capacity")
            login = self._current_login_identity_locked()
            api, spi = self._api, self._spi
            if login is None or api is None or spi is None or self._session_native_api is not api:
                raise RuntimeError("ctp_async_query_session_unavailable")
            handle = CtpInstrumentQueryHandle()
            self._async_instrument_queries[handle] = _AsyncInstrumentQuery(
                os.getpid(),
                threading.current_thread(),
                api,
                spi,
                self._session_native_api,
                login,
                self._connection_generation,
                self._account_fingerprint,
                self._trading_day,
                self._query_source_tags_locked(),
                deadline,
                instrument_id,
                exchange_id,
                max_records,
            )
            return handle
        finally:
            self._query_state_lock.release()

    def _async_instrument_finish_locked(
        self,
        state: _AsyncInstrumentQuery,
        *,
        origin: str | None = None,
        message: str = "",
        error_code: int | None = None,
        timed_out: bool = False,
        unsupported: bool = False,
    ) -> QueryResult[Any]:
        accumulator = state.accumulator
        if accumulator is None:
            # No vendor request exists: keep this local failure out of the
            # shared callback history, whose bound applies to actual Req ids.
            accumulator = _QueryAccumulator(
                request_type="instruments",
                request_id=self._next_request_id(),
                connection_generation=state.generation,
                account_fingerprint=state.fingerprint,
                started_at_utc=_client_attr("datetime", datetime).now(UTC),
                record_limit=state.max_records,
            )
            state.accumulator = accumulator
        # The base result contract requires an overflow to retain its
        # record_limit origin, even if submission subsequently times out or
        # raises after synchronous callbacks have already sealed the query.
        if accumulator.record_limit_exceeded:
            accumulator.timed_out = accumulator.timed_out or timed_out
            origin = None
        if origin is not None:
            accumulator.record_completion_origin(origin)
            accumulator.error_code = error_code
            accumulator.error_message = message
            accumulator.timed_out = timed_out
            accumulator.unsupported = unsupported
        if accumulator.completed_at_utc is None:
            accumulator.completed_at_utc = _client_attr("datetime", datetime).now(UTC)
        if accumulator.completed_monotonic is None:
            accumulator.completed_monotonic = _client_attr("time", time).monotonic()
        accumulator.sealed = True
        accumulator.event.set()
        state.result = accumulator.result()
        return state.result

    def _async_instrument_existing_locked(
        self, state: _AsyncInstrumentQuery
    ) -> QueryResult[Any] | None:
        accumulator = state.accumulator
        if state.submit_status is not None:
            status, code = state.submit_status, state.submit_code
            state.submit_status = None
            if accumulator is None:
                raise RuntimeError("ctp_async_query_state_invalid")
            if status in {"deadline", "session", "exception", "invalid"}:
                if not state.native_may_have_entered:
                    self._release_query_slot_locked(accumulator.request_id, "instruments")
                if status == "deadline":
                    return self._async_instrument_finish_locked(
                        state, origin="deadline", message="query_deadline_exceeded", timed_out=True
                    )
                return self._async_instrument_finish_locked(
                    state,
                    origin="submit_exception",
                    message="query_submit_exception",
                    error_code=-4,
                )
            accumulator.submit_code = code
            if (
                status == "accepted"
                and state.submit_finished is not None
                and state.submit_finished >= state.deadline
            ):
                return self._async_instrument_finish_locked(
                    state, origin="deadline", message="query_deadline_exceeded", timed_out=True
                )
            if status == "rejected":
                self._release_query_slot_locked(accumulator.request_id, "instruments")
                return self._async_instrument_finish_locked(
                    state,
                    origin="submit_rejected",
                    message="query_submit_rejected",
                    error_code=code,
                )
        if not self._async_instrument_session_current_locked(state):
            if accumulator is not None and accumulator.sealed and not accumulator.result().complete:
                return self._async_instrument_finish_locked(state)
            return self._async_instrument_finish_locked(
                state, origin="front_disconnected", message="connection_lost", error_code=-2
            )
        now = _client_attr("time", time).monotonic()
        if accumulator is not None:
            if accumulator.record_limit_exceeded:
                return self._async_instrument_finish_locked(state)
            for row in accumulator.records:
                if (
                    type(row.get("InstrumentID")) is not str
                    or type(row.get("ExchangeID")) is not str
                    or row.get("InstrumentID") != state.instrument_id
                    or row.get("ExchangeID") != state.exchange_id
                ):
                    return self._async_instrument_finish_locked(
                        state,
                        origin="query_response",
                        message="instrument_query_scope_mismatch",
                        error_code=-1,
                    )
            if (
                accumulator.event.is_set()
                or accumulator.is_last_seen
                or accumulator.error_code not in (None, 0)
            ):
                if (
                    accumulator.completed_monotonic is not None
                    and accumulator.completed_monotonic > state.deadline
                ):
                    return self._async_instrument_finish_locked(
                        state, origin="deadline", message="query_deadline_exceeded", timed_out=True
                    )
                return self._async_instrument_finish_locked(state)
        if now >= state.deadline:
            return self._async_instrument_finish_locked(
                state, origin="deadline", message="query_deadline_exceeded", timed_out=True
            )
        return None

    def poll_instruments_query(self, handle: CtpInstrumentQueryHandle) -> QueryResult[Any] | None:
        """Advance one query without waiting for rate, slot or callbacks.

        The underlying native Req may synchronously block; it cannot be
        preempted. A pending result is ``None`` and never means an empty catalog.
        """
        state = self._async_instrument_owned(handle)
        if state.result is not None:
            return state.result
        if not self._query_state_lock.acquire(blocking=False):
            return None
        try:
            result = self._async_instrument_existing_locked(state)
            if result is not None or state.accumulator is not None:
                return result
        finally:
            self._query_state_lock.release()
        if getattr(self._native_callback_thread_state, "depth", 0) > 0:
            return None
        if not self._query_lock.acquire(blocking=False):
            return None
        try:
            if not self._query_state_lock.acquire(blocking=False):
                return None
            try:
                result = self._async_instrument_existing_locked(state)
                if result is not None or state.accumulator is not None:
                    return result
                if self._query_slot_blocking_locked():
                    return None
                if (
                    _client_attr("time", time).monotonic() - self._last_query_submitted_at
                    < self._query_interval
                ):
                    return None
                try:
                    field = _client_attr(
                        "CThostFtdcQryInstrumentField", CThostFtdcQryInstrumentField
                    )()
                    field.InstrumentID = state.instrument_id
                    field.ExchangeID = state.exchange_id
                    filters = {"InstrumentID": state.instrument_id, "ExchangeID": state.exchange_id}
                    intended = _query_filter_items(filters)
                    readback = _read_native_query_filter_items(field, intended)
                    if not callable(getattr(state.api, "ReqQryInstrument", None)):
                        raise ValueError("unsupported")
                except Exception:
                    return self._async_instrument_finish_locked(
                        state,
                        origin="local_preflight",
                        message="native_query_filter_unavailable",
                        error_code=-3,
                        unsupported=True,
                    )
                if _client_attr("time", time).monotonic() >= state.deadline:
                    return self._async_instrument_finish_locked(
                        state, origin="deadline", message="query_deadline_exceeded", timed_out=True
                    )
                protected = {
                    id(item.accumulator)
                    for item in self._async_instrument_queries.values()
                    if item.accumulator is not None
                }
                for request_id, prior in tuple(self._query_history.items()):
                    if len(self._query_history) < 256:
                        break
                    slot = self._query_native_inflight
                    if (
                        prior.sealed
                        and id(prior) not in protected
                        and (slot is None or slot[0] != request_id)
                    ):
                        del self._query_history[request_id]
                if len(self._query_history) >= 256:
                    return self._async_instrument_finish_locked(
                        state,
                        origin="local_preflight",
                        message="query_history_capacity",
                        error_code=-1,
                    )
                accumulator = self._new_query_accumulator(
                    "instruments",
                    dict(readback),
                    explicit_request_filters=("InstrumentID", "ExchangeID"),
                    request_intent_filters=dict(intended),
                    record_limit=state.max_records,
                )
                state.accumulator = accumulator
                self._query_native_inflight = (
                    accumulator.request_id,
                    "instruments",
                    state.generation,
                )
                self._last_query_submitted_at = _client_attr("time", time).monotonic()
                try:
                    self._record_request("query_instruments")
                except Exception:
                    self._release_query_slot_locked(accumulator.request_id, "instruments")
                    return self._async_instrument_finish_locked(
                        state,
                        origin="local_preflight",
                        message="query_pre_dispatch_failed",
                        error_code=-1,
                    )
            finally:
                self._query_state_lock.release()
        finally:
            self._query_lock.release()
        try:
            submitted = self._invoke_session_native_request(
                state.api,
                "ReqQryInstrument",
                field,
                accumulator.request_id,
                query_session_binding=state,
            )
        except Exception as exc:
            if (
                type(exc) is CtpExecutionGateError
                and exc.code == "ctp_async_query_deadline_expired"
            ):
                state.submit_status = "deadline"
            elif (
                type(exc) is CtpExecutionGateError and exc.code == "ctp_async_query_session_changed"
            ):
                state.submit_status = "session"
            else:
                state.submit_status = "exception"
        else:
            if submitted is not None and type(submitted) is not int:
                state.submit_status = "invalid"
            elif submitted not in (None, 0):
                state.submit_status, state.submit_code = "rejected", submitted
            else:
                state.submit_status, state.submit_code = "accepted", submitted
        state.submit_finished = _client_attr("time", time).monotonic()
        if not self._query_state_lock.acquire(blocking=False):
            return None
        try:
            return self._async_instrument_existing_locked(state)
        finally:
            self._query_state_lock.release()

    def cancel_instruments_query(self, handle: CtpInstrumentQueryHandle) -> bool:
        """Seal locally; False means the state lock was busy and must be retried.

        No vendor cancellation is asserted. A submitted slot stays reserved
        until its own terminal callback or the owning session disconnects.
        """
        state = self._async_instrument_owned(handle)
        if state.result is not None:
            return True
        if not self._query_state_lock.acquire(blocking=False):
            return False
        try:
            existing = self._async_instrument_existing_locked(state)
            if existing is None:
                self._async_instrument_finish_locked(
                    state, origin="local_cancel", message="query_cancelled", error_code=-1
                )
            return True
        finally:
            self._query_state_lock.release()

    def release_instruments_query(self, handle: CtpInstrumentQueryHandle) -> bool:
        """Retire a terminal local handle without altering the native slot."""
        state = self._async_instrument_owned(handle)
        if state.result is None or not self._query_state_lock.acquire(blocking=False):
            return False
        try:
            del self._async_instrument_queries[handle]
            return True
        finally:
            self._query_state_lock.release()

    def query_lane_idle(self) -> bool:
        """Whether a query sent now would leave at once (I63-E130).

        True when no thread holds this Trader's query lane, no native query of
        the current connection is outstanding and the query interval has passed
        since the last send. Local state only; never waits or sends.
        """
        if self._query_lock.locked() or not self._query_state_lock.acquire(blocking=False):
            return False
        try:
            return (
                not self._query_slot_blocking_locked()
                and _client_attr("time", time).monotonic() - self._last_query_submitted_at
                >= self._query_interval
            )
        finally:
            self._query_state_lock.release()

    def _nonblocking_request(self, kind: str) -> tuple[Any, str, dict[str, str]]:
        """Native field, method and filters of the unfiltered ``query_<kind>_result``."""
        broker_id, investor_id = self._bound_broker_id, self._bound_user_id
        if kind == "account":
            field, method = (
                _client_attr(
                    "CThostFtdcQryTradingAccountField", CThostFtdcQryTradingAccountField
                )(),
                "ReqQryTradingAccount",
            )
            intent = native_account_query_filters(
                "account", broker_id=broker_id, investor_id=investor_id
            )
        elif kind == "positions":
            field, method = (
                _client_attr(
                    "CThostFtdcQryInvestorPositionField", CThostFtdcQryInvestorPositionField
                )(),
                "ReqQryInvestorPosition",
            )
            intent = native_account_query_filters(
                "positions",
                broker_id=broker_id,
                investor_id=investor_id,
                instrument_id="",
                exchange_id="",
            )
        elif kind == "orders":
            field, method = (
                _client_attr("CThostFtdcQryOrderField", CThostFtdcQryOrderField)(),
                "ReqQryOrder",
            )
            intent = native_account_query_filters(
                "orders",
                broker_id=broker_id,
                investor_id=investor_id,
                instrument_id="",
                exchange_id="",
                order_sys_id="",
            )
        else:
            field, method = (
                _client_attr("CThostFtdcQryTradeField", CThostFtdcQryTradeField)(),
                "ReqQryTrade",
            )
            intent = {
                "BrokerID": broker_id,
                "InvestorID": investor_id,
                "InstrumentID": "",
                "ExchangeID": "",
                "TradeID": "",
                "TradeTimeStart": "",
                "TradeTimeEnd": "",
            }
        for name, value in intent.items():
            setattr(field, name, value)
        return field, method, intent

    def _nonblocking_session_current_locked(self, state: _NonblockingQuery) -> bool:
        return (
            self._api is state.api
            and self._spi is state.spi
            and self._session_native_api is state.session_api
            and self._connection_generation == state.generation
            and self._account_fingerprint == state.fingerprint
            and self._trading_day == state.trading_day
            and self._current_login_identity_locked() is state.login
            and self._query_source_tags_locked() == state.source_tags
        )

    def _nonblocking_owned(self, handle: CtpQueryHandle) -> _NonblockingQuery | None:
        state = self._nonblocking_queries.get(handle) if type(handle) is CtpQueryHandle else None
        if state is not None and (
            state.pid != os.getpid() or state.thread is not threading.current_thread()
        ):
            raise RuntimeError("ctp_query_owner_mismatch")
        return state

    def _nonblocking_finish_locked(
        self,
        handle: CtpQueryHandle,
        state: _NonblockingQuery,
        *,
        origin: str | None = None,
        error_code: int | None = None,
        message: str = "",
        timed_out: bool = False,
        unsupported: bool = False,
        force: bool = False,
    ) -> QueryResult[Any]:
        """Seal and retire a query (``_query_state_lock`` held).

        A received final packet keeps its own outcome unless ``force``; a query
        that never reached the venue stays out of the shared callback history.
        """
        self._nonblocking_queries.pop(handle, None)
        accumulator = state.accumulator
        if accumulator is None:
            accumulator = _QueryAccumulator(
                request_type=state.kind,
                request_id=self._next_request_id(),
                connection_generation=state.generation,
                account_fingerprint=state.fingerprint,
                started_at_utc=_client_attr("datetime", datetime).now(UTC),
                started_monotonic=_client_attr("time", time).monotonic(),
                record_limit=state.record_limit,
            )
            state.accumulator = accumulator
            force = True
        terminal = (
            accumulator.event.is_set()
            or accumulator.is_last_seen
            or accumulator.error_code not in (None, 0)
        )
        if origin is not None and (force or not terminal):
            accumulator.record_completion_origin(origin)
            if error_code is not None:
                accumulator.error_code = error_code
            accumulator.error_message = message
            accumulator.timed_out = timed_out
            accumulator.unsupported = unsupported
        if accumulator.completed_at_utc is None:
            accumulator.completed_at_utc = _client_attr("datetime", datetime).now(UTC)
            accumulator.completed_monotonic = _client_attr("time", time).monotonic()
        accumulator.sealed = True
        accumulator.event.set()
        result = accumulator.result()
        if state.gateway_order_cut is not None and not result.complete:
            state.gateway_order_cut.invalid = True
        return result

    def begin_query(
        self, kind: str, *, timeout: float, max_records: int | None = None
    ) -> CtpQueryHandle:
        """Reserve one unfiltered whole-account query without native I/O or any wait.

        ``kind`` is ``account``, ``positions``, ``orders`` or ``trades``: the
        native request and filters of ``query_<kind>_result`` called without
        filter arguments. ``poll_query`` sends it once this session has no
        native query outstanding and its query interval has passed (the lane and
        spacing every query of this Trader shares; a busy lane is retried by a
        later poll, never waited for), then watches for the answer. A query
        that cannot be sent within ``timeout`` plus one query interval, or is
        not answered within ``timeout`` after it was sent, ends failed as the
        blocking query does (I63-E130). Owner-bound to the calling thread.
        """
        if type(kind) is not str or kind not in _NONBLOCKING_QUERY_KINDS:
            raise ValueError("ctp_query_kind_invalid")
        if (
            type(timeout) not in (int, float)
            or not math.isfinite(timeout)
            or not 0 < timeout <= 300
        ):
            raise ValueError("ctp_query_timeout_invalid")
        if max_records is not None and (
            type(max_records) is not int or not 1 <= max_records <= _MAX_QUERY_RECORDS
        ):
            raise ValueError("ctp_query_record_limit_invalid")
        with self._query_state_lock:
            login = self._current_login_identity_locked()
            api, spi = self._api, self._spi
            if login is None or api is None or spi is None or self._session_native_api is not api:
                raise RuntimeError("ctp_query_session_unavailable")
            if len(self._nonblocking_queries) >= 16:
                raise RuntimeError("ctp_query_capacity")
            handle = CtpQueryHandle()
            self._nonblocking_queries[handle] = _NonblockingQuery(
                os.getpid(),
                threading.current_thread(),
                kind,
                api,
                spi,
                self._session_native_api,
                login,
                self._connection_generation,
                self._account_fingerprint,
                self._trading_day,
                self._query_source_tags_locked(),
                float(timeout),
                _client_attr("time", time).monotonic() + float(timeout) + self._query_interval,
                max_records,
            )
        return handle

    def poll_query(self, handle: CtpQueryHandle) -> QueryResult[Any] | None:
        """Advance a query begun by ``begin_query``; never sleeps or waits (I63-E130).

        ``None``: not sent yet or not answered yet. Otherwise the sealed result,
        trusted only by its own checks, and the handle is retired. A changed
        session ends the query as disconnected; a vendor Req entered by a poll
        cannot be interrupted and may itself block in native code.
        """
        state = self._nonblocking_owned(handle)
        if state is None:
            raise ValueError("ctp_query_handle_invalid")
        if state.accumulator is None:
            if _client_attr("time", time).monotonic() >= state.send_by:
                with self._query_state_lock:
                    return self._nonblocking_finish_locked(
                        handle,
                        state,
                        origin="query_slot_busy",
                        message="query_slot_busy",
                        timed_out=True,
                    )
            if getattr(self._native_callback_thread_state, "depth", 0) > 0:
                return None
            if not self._query_lock.acquire(blocking=False):
                return None
            try:
                if not self._query_state_lock.acquire(blocking=False):
                    return None
                try:
                    if not self._nonblocking_session_current_locked(state):
                        return self._nonblocking_finish_locked(
                            handle,
                            state,
                            origin="front_disconnected",
                            error_code=-2,
                            message="connection_lost",
                        )
                    if (
                        self._query_slot_blocking_locked()
                        or _client_attr("time", time).monotonic() - self._last_query_submitted_at
                        < self._query_interval
                    ):
                        return None
                    api = state.api
                    try:
                        field, method, intent = self._nonblocking_request(state.kind)
                        intent_items = _query_filter_items(intent)
                        filter_items = _read_native_query_filter_items(field, intent_items)
                        parameter_items = _read_native_query_parameter_items(field, ())
                        if not callable(getattr(api, method, None)):
                            raise ValueError("native_query_unsupported")
                    except Exception:
                        return self._nonblocking_finish_locked(
                            handle,
                            state,
                            origin="local_preflight",
                            error_code=-3,
                            message="native_query_fields_unsupported",
                            unsupported=True,
                        )
                    accumulator = self._new_query_accumulator(
                        state.kind,
                        dict(filter_items),
                        request_intent_filters=dict(intent_items),
                        request_parameters=dict(parameter_items),
                        request_intent_parameters={},
                        record_limit=state.record_limit,
                    )
                    # Reserve the lane before releasing it, as the blocking query does.
                    self._query_native_inflight = (
                        accumulator.request_id,
                        state.kind,
                        accumulator.connection_generation,
                    )
                    self._last_query_submitted_at = _client_attr("time", time).monotonic()
                    state.accumulator = accumulator
                    if state.gateway_order_cut is not None:
                        accumulator.gateway_order_cut = state.gateway_order_cut
                        try:
                            state.gateway_order_cut.begin_locked(self, accumulator)
                        except Exception:
                            state.gateway_order_cut.invalid = True
                        if state.gateway_order_cut.invalid:
                            self._release_query_slot_locked(accumulator.request_id, state.kind)
                            return self._nonblocking_finish_locked(
                                handle,
                                state,
                                origin="local_preflight",
                                error_code=-1,
                                message="gateway_order_cut_unavailable",
                            )
                finally:
                    self._query_state_lock.release()
            finally:
                self._query_lock.release()
            # Native code runs with every SDK lock released; a fake or vendor
            # Req may deliver its callbacks synchronously on this thread.
            try:
                self._record_request(f"query_{state.kind}")
                sent = self._invoke_session_native_request(
                    api, method, field, accumulator.request_id
                )
                if sent is not None and type(sent) is not int:
                    raise TypeError("native query return code invalid")
            except Exception:
                with self._query_state_lock:
                    # A failed send is not tracked as outstanding.
                    self._release_query_slot_locked(accumulator.request_id, state.kind)
                    return self._nonblocking_finish_locked(
                        handle,
                        state,
                        origin="submit_exception",
                        error_code=-4,
                        message="query_submit_exception",
                    )
            accumulator.submit_code = sent
            if sent not in (None, 0):
                # A rejected Req (-1/-2/-3) never became a vendor-side request.
                with self._query_state_lock:
                    self._release_query_slot_locked(accumulator.request_id, state.kind)
                    return self._nonblocking_finish_locked(
                        handle,
                        state,
                        origin="submit_rejected",
                        error_code=sent,
                        message="query_submit_rejected",
                    )
            state.answer_by = _client_attr("time", time).monotonic() + state.timeout
        with self._query_state_lock:
            accumulator = state.accumulator
            if not self._nonblocking_session_current_locked(state):
                # An answer of a replaced session is never offered as current.
                return self._nonblocking_finish_locked(
                    handle,
                    state,
                    origin="front_disconnected",
                    error_code=-2,
                    message="connection_lost",
                    force=True,
                )
            if (
                accumulator.event.is_set()
                or accumulator.is_last_seen
                or accumulator.error_code not in (None, 0)
            ):
                return self._nonblocking_finish_locked(handle, state)
            if _client_attr("time", time).monotonic() < state.answer_by:
                return None
            # Sealed under the callback lock: a later packet only counts as late.
            return self._nonblocking_finish_locked(
                handle, state, origin="timeout", message="query_timeout", timed_out=True
            )

    def cancel_query(self, handle: CtpQueryHandle) -> None:
        """Discard a query begun by ``begin_query``; a sent one is sealed locally.

        CTP has no query cancel: the session keeps its query lane reserved until
        the venue's last packet or a new connection, as after a local timeout.
        A finished or unknown handle is ignored.
        """
        state = self._nonblocking_owned(handle)
        if state is None:
            return
        with self._query_state_lock:
            if state.accumulator is None:
                self._nonblocking_queries.pop(handle, None)
                return
            self._nonblocking_finish_locked(
                handle, state, origin="local_cancel", error_code=-1, message="query_cancelled"
            )
