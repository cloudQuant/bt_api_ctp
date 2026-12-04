"""Native CTP session lifecycle, join tracking, and stop-receipt custody.

Split from ``ctp/client.py`` so module-level retired-session tracking, native
Join/Release fencing, and stop-receipt builders live in a focused module.
"""

from __future__ import annotations

import logging
import math
import threading
import time
import weakref
from contextlib import contextmanager, suppress
from typing import Any

from ._client_compat import client_attr as _client_attr
from ._client_values import (
    CtpNativeJoinObservation,
    CtpNativeJoinWaitResult,
    CtpNativeStopReceipt,
)

_logger = logging.getLogger("bt_api_ctp.ctp.client")


@contextmanager
def _gateway_partial_source_change(coordinator):
    """Invalidate one partial source writer without holding a CTP state lock."""
    if coordinator is None:
        yield
        return
    try:
        token = coordinator.begin_change("session_source")
    except Exception:
        # A native disconnect must still clear the existing direct-session
        # state even if coordination is already closed or poisoned.
        try:
            coordinator.poison_domain("session_source")
        except Exception:
            with suppress(Exception):
                coordinator.close()
        yield
        return
    try:
        yield
    except BaseException:
        # A failed source operation is not a coordination fault: the epoch
        # already moved, so end UNAVAILABLE and let the next successful
        # change publish again. Only failing to finish closes the domain.
        try:
            coordinator.finish_change(token, "UNAVAILABLE")
        except Exception:
            try:
                coordinator.poison_domain("session_source")
            except Exception:
                with suppress(Exception):
                    coordinator.close()
        raise
    else:
        try:
            # READY only after the owner composition sealed coverage; the
            # provider still rechecks its session under its lock natively.
            finish = getattr(coordinator, "finish_change_current", None)
            if callable(finish):
                finish(token)
            else:
                coordinator.finish_change(token, "UNAVAILABLE")
        except Exception:
            try:
                coordinator.poison_domain("session_source")
            except Exception:
                with suppress(Exception):
                    coordinator.close()


_TRADER_ORDER_CALLBACK_FIELDS = (
    "BrokerID",
    "InvestorID",
    "UserID",
    "InstrumentID",
    "ExchangeID",
    "OrderRef",
    "OrderSysID",
    "FrontID",
    "SessionID",
    "RequestID",
    "SequenceNo",
    "NotifySequence",
    "OrderStatus",
    "OrderSubmitStatus",
    "TradingDay",
)
_TRADER_ORDER_ACTION_CALLBACK_FIELDS = (
    "BrokerID",
    "InvestorID",
    "UserID",
    "InstrumentID",
    "ExchangeID",
    "OrderRef",
    "OrderSysID",
    "FrontID",
    "SessionID",
    "OrderActionRef",
    "RequestID",
    "ActionFlag",
    "ActionLocalID",
    "OrderActionStatus",
    "StatusMsg",
    "ActionDate",
    "ActionTime",
    "SessionReqSeq",
    "InvestUnitID",
)
_TRADER_CALLBACK_RSP_INFO_FIELDS = ("ErrorID", "ErrorMsg")

CTP_REQUEST_COUNT_KEYS = (
    "authenticate",
    "login",
    "settlement_confirm",
    "order_insert",
    "order_action",
    "query_account",
    "query_positions",
    "query_orders",
    "query_trades",
    "query_products",
    "query_instruments",
    "query_margin_rate",
    "query_commission_rate",
    "query_depth_market_data",
    "query_option_trade_cost",
    "query_option_commission_rate",
    "query_settlement_confirmation",
    "query_investor",
    "query_trading_code",
)

_QUERY_FILTER_UNSET = object()
_TRADER_LOGIN_IDENTITY_SEAL = object()
_TRADER_LOGIN_CLOCK_SEAL = object()

# Environment-neutral admission profile recorded when bt_api_py write
# admission (iteration 62, D62-01) authorized writes for the bound session.
SDK_ADMITTED_PROFILE = "sdk-admitted"
_MAX_QUERY_RECORDS = 100_000


# The CTP vendor API owns a native callback thread after ``Init()``.  On the
# macOS framework, calling ``Release()`` while a separate Python thread is
# blocked in ``Join()`` is unsafe.  A live native API still owns only a raw
# pointer to its SWIG director, however, so dropping ``_spi`` first turns the
# next callback into a use-after-free crash.  Keep a detached session alive
# after unregistering its callback from the native API.  The Join observer
# releases it once the vendor reports that its native thread has stopped.
#
# This registry is deliberately module-scoped rather than stored on a client:
# callers commonly discard a stopped feed/client before interpreter shutdown,
# while the vendor Join thread can still be alive.  There is no documented
# asynchronous CTP shutdown primitive that can safely replace this deferred
# lifetime on the audited macOS framework.  Entries must nevertheless be
# removed once Join returns so reconnects cannot retain completed sessions.
_RETIRED_CTP_NATIVE_SESSIONS_LOCK = threading.Lock()
_RETIRED_CTP_NATIVE_SESSIONS: list[tuple[Any, Any, threading.Thread | None]] = []
_RELEASING_CTP_NATIVE_SESSION_API_IDS: set[int] = set()
# IDs remain claimed while the API is alive so a repeated observer request can
# never issue Join twice. A successful Release removes the claim.
_CLAIMED_CTP_NATIVE_JOIN_API_IDS: set[int] = set()
_RETURNED_CTP_NATIVE_JOIN_API_IDS: set[int] = set()
# A failed native Release has an unknown partial outcome. Keep the session
# retained and permanently fence further Release calls for that API: a second
# attempt could double-free resources that the first call already freed.
_POISONED_CTP_NATIVE_SESSION_API_IDS: set[int] = set()
_RELEASED_CTP_NATIVE_SESSION_APIS: weakref.WeakSet[Any] = weakref.WeakSet()
_RELEASED_CTP_NATIVE_SESSION_API_IDS: set[int] = set()
_MD_NATIVE_REQUEST_NOT_STARTED = object()
_MAX_NATIVE_JOIN_WAIT_SECONDS = 60.0
_MAX_CTP_STOP_WAIT_SECONDS = 30.0
_CTP_STOP_POLL_SECONDS = 0.1
_CTP_QUERY_SLOT_POLL_SECONDS = 0.01
_NO_EXPECTED_NATIVE_API = object()


class _CtpNativeJoinTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._finished = threading.Event()
        self._observation = CtpNativeJoinObservation("not_started")

    def begin(self) -> None:
        with self._lock:
            self._observation = CtpNativeJoinObservation("pending")
            self._finished.clear()

    def returned(self, result: Any) -> None:
        return_code = result if isinstance(result, int) and not isinstance(result, bool) else None
        with self._lock:
            self._observation = CtpNativeJoinObservation("returned", return_code=return_code)
            self._finished.set()

    def failed(self, error: BaseException) -> None:
        with self._lock:
            self._observation = CtpNativeJoinObservation("failed", error_type=type(error).__name__)
            self._finished.set()

    def wait(self, timeout: float) -> CtpNativeJoinWaitResult:
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout < 0
            or timeout > _MAX_NATIVE_JOIN_WAIT_SECONDS
        ):
            raise ValueError("ctp_native_join_wait_timeout_out_of_range")
        join_call_finished = self._finished.wait(timeout)
        with self._lock:
            observation = self._observation
        return CtpNativeJoinWaitResult(join_call_finished, observation)


def _ctp_native_deferred_owner_cleanup_pending(client: Any, api: Any, lock: Any) -> bool:
    """Whether this exact API still has an owner-side deferred cleanup record."""

    with lock:
        for attribute in (
            "_deferred_native_release",
            "_callback_ingress_deferred_cleanup",
        ):
            pending = getattr(client, attribute, None)
            if isinstance(pending, tuple) and pending and pending[0] is api:
                return True
        startup_cleanups = getattr(client, "_deferred_startup_cleanups", None)
        if isinstance(startup_cleanups, dict):
            pending = startup_cleanups.get(id(api))
            if isinstance(pending, tuple) and pending and pending[0] is api:
                return True
    return False


def _make_ctp_native_stop_receipt(
    client: Any,
    timeout: float,
    *,
    lock: Any,
    api_attribute: str,
) -> CtpNativeStopReceipt:
    """Stop one client and observe its exact Join/Release lifecycle boundedly."""

    if type(timeout) not in (int, float):
        raise ValueError("invalid CTP native stop timeout")
    try:
        timeout_seconds = float(timeout)
    except (OverflowError, ValueError):
        raise ValueError("invalid CTP native stop timeout") from None
    if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
        raise ValueError("invalid CTP native stop timeout")
    wait_seconds = min(timeout_seconds, _MAX_CTP_STOP_WAIT_SECONDS)

    with lock:
        api = getattr(client, api_attribute)
        connection_generation = int(client._connection_generation)
        thread = client._thread
        tracker = client._native_join_tracker
        if api is None:
            api = client._last_stopped_native_api
            connection_generation = (
                client._last_stopped_connection_generation
                if api is not None
                else connection_generation
            )
            join_required = client._last_stop_join_required
            thread = client._last_stop_join_thread
            tracker = client._last_stop_join_tracker
        else:
            native_may_be_live = client._native_init_started or client._join_active
            join_required = bool(
                native_may_be_live
                and (client._join_active or (thread is not None and thread.is_alive()))
            ) or _client_attr("_ctp_native_join_claimed", _ctp_native_join_claimed)(api)
        policy_entry = getattr(client, "_join_observer_policy_by_api_id", {}).get(id(api))
        no_join_policy = (
            policy_entry is not None and policy_entry[0] is api and policy_entry[1] is False
        )
        callback_state = getattr(client, "_native_callback_thread_state", None)
        called_from_callback = bool(
            callback_state is not None and getattr(callback_state, "depth", 0) > 0
        )

    if api is None:
        return CtpNativeStopReceipt(
            connection_generation=connection_generation,
            join_required=False,
            join_completed=True,
            native_released=True,
            thread_alive=False,
            timed_out=False,
        )

    with lock:
        active_api = getattr(client, api_attribute)
    if active_api is api:
        # The expected API is checked by the same client lock that detaches it,
        # so a concurrent restart cannot make this receipt stop a newer API.
        client._stop_native_session(expected_api=api)

    if not join_required:
        native_released = _ctp_native_api_release_confirmed(api)
        release_poisoned = _ctp_native_api_release_poisoned(api)
        timed_out = False
        owner_cleanup_pending = (
            _ctp_native_deferred_owner_cleanup_pending(client, api, lock)
            if no_join_policy
            else False
        )
        if (
            no_join_policy
            and not release_poisoned
            and (not native_released or owner_cleanup_pending)
        ):
            if called_from_callback:
                # A callback cannot wait for its own callback lease to drain.
                # Leave Release to the deferred owner and report incomplete.
                timed_out = True
            else:
                deadline = _client_attr("time", time).monotonic() + wait_seconds
                while not release_poisoned and (not native_released or owner_cleanup_pending):
                    remaining = deadline - _client_attr("time", time).monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    _client_attr("time", time).sleep(min(0.01, remaining))
                    native_released = _ctp_native_api_release_confirmed(api)
                    release_poisoned = _ctp_native_api_release_poisoned(api)
                    owner_cleanup_pending = _ctp_native_deferred_owner_cleanup_pending(
                        client, api, lock
                    )
        return CtpNativeStopReceipt(
            connection_generation=connection_generation,
            join_required=False,
            join_completed=True,
            native_released=native_released,
            thread_alive=False,
            timed_out=timed_out,
        )

    deadline = _client_attr("time", time).monotonic() + wait_seconds
    while True:
        result = tracker.wait(0.0) if tracker is not None else None
        observation = result.observation if result is not None else None
        join_completed = observation is not None and observation.state == "returned"
        join_failed = observation is not None and observation.state == "failed"
        native_released = _ctp_native_api_release_confirmed(api)
        release_poisoned = _ctp_native_api_release_poisoned(api)

        if thread is None:
            # This receipt reports the Python Join-observer thread, not the
            # native Join state. No observer was installed, so that thread is
            # definitively absent; tracker.join_completed remains the separate
            # evidence that prevents an active synchronous Join from being
            # reported complete.
            thread_alive = False
        elif thread is threading.current_thread():
            thread_alive = True
        else:
            remaining = max(0.0, deadline - _client_attr("time", time).monotonic())
            if thread.is_alive() and remaining > 0:
                try:
                    thread.join(remaining)
                except (AttributeError, RuntimeError):
                    pass
            thread_alive = thread.is_alive()

        native_released = _ctp_native_api_release_confirmed(api)
        if native_released and join_completed and thread_alive is False:
            return CtpNativeStopReceipt(
                connection_generation=connection_generation,
                join_required=True,
                join_completed=True,
                native_released=True,
                thread_alive=False,
                timed_out=False,
            )
        if release_poisoned and join_completed and (thread is None or thread_alive is False):
            return CtpNativeStopReceipt(
                connection_generation=connection_generation,
                join_required=True,
                join_completed=True,
                native_released=False,
                thread_alive=thread_alive,
                timed_out=False,
            )
        if join_failed and thread_alive is False:
            return CtpNativeStopReceipt(
                connection_generation=connection_generation,
                join_required=True,
                join_completed=False,
                native_released=False,
                thread_alive=False,
                timed_out=False,
            )

        remaining = deadline - _client_attr("time", time).monotonic()
        if remaining <= 0:
            return CtpNativeStopReceipt(
                connection_generation=connection_generation,
                join_required=True,
                join_completed=join_completed,
                native_released=native_released,
                thread_alive=thread_alive,
                timed_out=not join_failed,
            )
        _client_attr("time", time).sleep(min(0.01, remaining))


def _retain_live_ctp_native_session(
    api: Any, spi: Any, join_thread: threading.Thread | None
) -> None:
    """Retain a live CTP API and its SWIG director after logical disconnect."""

    if api is None:
        return
    with _RETIRED_CTP_NATIVE_SESSIONS_LOCK:
        if any(existing_api is api for existing_api, _, _ in _RETIRED_CTP_NATIVE_SESSIONS):
            return
        _RETIRED_CTP_NATIVE_SESSIONS.append((api, spi, join_thread))


def _poison_ctp_native_session_after_detach_failure(api: Any, spi: Any) -> None:
    """Keep an uncertain no-Join session permanently fenced and retained."""

    api_id = id(api)
    with _RETIRED_CTP_NATIVE_SESSIONS_LOCK:
        _POISONED_CTP_NATIVE_SESSION_API_IDS.add(api_id)
        if not any(existing_api is api for existing_api, _, _ in _RETIRED_CTP_NATIVE_SESSIONS):
            _RETIRED_CTP_NATIVE_SESSIONS.append((api, spi, None))


def _ctp_native_api_released_locked(api: Any) -> bool:
    if id(api) in _RELEASED_CTP_NATIVE_SESSION_API_IDS:
        return True
    try:
        return api in _RELEASED_CTP_NATIVE_SESSION_APIS
    except TypeError:
        return False


def _ctp_native_api_release_confirmed(api: Any) -> bool:
    with _RETIRED_CTP_NATIVE_SESSIONS_LOCK:
        return _ctp_native_api_released_locked(api)


def _ctp_native_api_release_poisoned(api: Any) -> bool:
    with _RETIRED_CTP_NATIVE_SESSIONS_LOCK:
        return id(api) in _POISONED_CTP_NATIVE_SESSION_API_IDS


def _register_ctp_native_api(api: Any) -> None:
    """Clear a recycled ID fallback when a factory returns a new API object."""

    with _RETIRED_CTP_NATIVE_SESSIONS_LOCK:
        _RELEASED_CTP_NATIVE_SESSION_API_IDS.discard(id(api))


def _ctp_native_join_observer_policy(policies: dict[int, tuple[Any, bool]], api: Any) -> bool:
    """Return the immutable policy captured for this exact API generation."""

    entry = policies.get(id(api))
    return entry[1] if entry is not None and entry[0] is api else True


def _clear_ctp_native_join_observer_policy(policies: dict[int, tuple[Any, bool]], api: Any) -> None:
    entry = policies.get(id(api))
    if entry is not None and entry[0] is api:
        policies.pop(id(api), None)


def _set_retired_ctp_native_session_join_thread(api: Any, join_thread: threading.Thread) -> bool:
    """Claim one Join observer for a retained native session."""

    with _RETIRED_CTP_NATIVE_SESSIONS_LOCK:
        api_id = id(api)
        if (
            api_id in _CLAIMED_CTP_NATIVE_JOIN_API_IDS
            or api_id in _RELEASING_CTP_NATIVE_SESSION_API_IDS
            or api_id in _POISONED_CTP_NATIVE_SESSION_API_IDS
            or _ctp_native_api_released_locked(api)
        ):
            return False
        for index, (existing_api, spi, existing_thread) in enumerate(_RETIRED_CTP_NATIVE_SESSIONS):
            if existing_api is api:
                if existing_thread is not None:
                    return False
                _CLAIMED_CTP_NATIVE_JOIN_API_IDS.add(api_id)
                _RETIRED_CTP_NATIVE_SESSIONS[index] = (api, spi, join_thread)
                return True
    return False


def _claim_ctp_native_join(api: Any) -> bool:
    """Atomically claim the sole Join call permitted for this native API."""

    with _RETIRED_CTP_NATIVE_SESSIONS_LOCK:
        api_id = id(api)
        if (
            api_id in _CLAIMED_CTP_NATIVE_JOIN_API_IDS
            or api_id in _RELEASING_CTP_NATIVE_SESSION_API_IDS
            or api_id in _POISONED_CTP_NATIVE_SESSION_API_IDS
            or _ctp_native_api_released_locked(api)
        ):
            return False
        _CLAIMED_CTP_NATIVE_JOIN_API_IDS.add(api_id)
        return True


def _mark_ctp_native_join_returned(api: Any) -> None:
    with _RETIRED_CTP_NATIVE_SESSIONS_LOCK:
        api_id = id(api)
        if api_id in _CLAIMED_CTP_NATIVE_JOIN_API_IDS:
            _RETURNED_CTP_NATIVE_JOIN_API_IDS.add(api_id)


def _ctp_native_join_claimed(api: Any) -> bool:
    with _RETIRED_CTP_NATIVE_SESSIONS_LOCK:
        return id(api) in _CLAIMED_CTP_NATIVE_JOIN_API_IDS


def _ctp_native_join_returned(api: Any) -> bool:
    with _RETIRED_CTP_NATIVE_SESSIONS_LOCK:
        return id(api) in _RETURNED_CTP_NATIVE_JOIN_API_IDS


def _release_ctp_native_api_once(
    api: Any,
    *,
    spi: Any = None,
    join_thread: threading.Thread | None = None,
    after_join: bool = False,
    after_no_join: bool = False,
) -> bool:
    """Detach and release one CTP API through the shared lifecycle fence.

    Immediate cleanup is valid only when no Join is active. Deferred cleanup
    is valid only for a retained API whose sole Join claim has completed. The
    same reservation protects the immediate detach call and Release call from
    duplicate concurrent cleanup. Any failed Release poisons and retains the
    API because its native state may have been partially freed.
    """

    retained: tuple[Any, Any, threading.Thread | None] | None = None
    api_id = id(api)
    with _RETIRED_CTP_NATIVE_SESSIONS_LOCK:
        if (
            api_id in _RELEASING_CTP_NATIVE_SESSION_API_IDS
            or api_id in _POISONED_CTP_NATIVE_SESSION_API_IDS
            or _ctp_native_api_released_locked(api)
        ):
            return False
        for entry in _RETIRED_CTP_NATIVE_SESSIONS:
            if entry[0] is api:
                retained = entry
                break
        if after_join and after_no_join:
            return False
        if after_join:
            if (
                api_id not in _CLAIMED_CTP_NATIVE_JOIN_API_IDS
                or api_id not in _RETURNED_CTP_NATIVE_JOIN_API_IDS
                or retained is None
            ):
                return False
        elif after_no_join:
            if (
                api_id in _CLAIMED_CTP_NATIVE_JOIN_API_IDS
                or retained is None
                or retained[2] is not None
            ):
                return False
        elif api_id in _CLAIMED_CTP_NATIVE_JOIN_API_IDS or retained is not None:
            return False
        _RELEASING_CTP_NATIVE_SESSION_API_IDS.add(api_id)

    if not after_join and not after_no_join:
        with suppress(Exception):
            api.RegisterSpi(None)

    # A failed Release has an unknown partial outcome, so keep both Python
    # owners alive and fence every later attempt.
    release_succeeded = False
    try:
        api.Release()
        release_succeeded = True
    except Exception as exc:
        _logger.error(
            "CTP native API Release failed (error_type=%s)",
            type(exc).__name__,
        )
    finally:
        with _RETIRED_CTP_NATIVE_SESSIONS_LOCK:
            if not release_succeeded:
                _POISONED_CTP_NATIVE_SESSION_API_IDS.add(api_id)
                if retained is None and not any(
                    entry[0] is api for entry in _RETIRED_CTP_NATIVE_SESSIONS
                ):
                    _RETIRED_CTP_NATIVE_SESSIONS.append((api, spi, join_thread))
            _RELEASING_CTP_NATIVE_SESSION_API_IDS.discard(api_id)
            if release_succeeded:
                _CLAIMED_CTP_NATIVE_JOIN_API_IDS.discard(api_id)
                _RETURNED_CTP_NATIVE_JOIN_API_IDS.discard(api_id)
                try:
                    _RELEASED_CTP_NATIVE_SESSION_APIS.add(api)
                except TypeError:
                    _RELEASED_CTP_NATIVE_SESSION_API_IDS.add(api_id)
                _RETIRED_CTP_NATIVE_SESSIONS[:] = [
                    entry for entry in _RETIRED_CTP_NATIVE_SESSIONS if entry[0] is not api
                ]
    return release_succeeded


def _release_retired_ctp_native_session_after_join(api: Any) -> bool:
    """Release a retained native API only after its Join returned."""

    with _RETIRED_CTP_NATIVE_SESSIONS_LOCK:
        retained = next((entry for entry in _RETIRED_CTP_NATIVE_SESSIONS if entry[0] is api), None)
    if retained is None:
        return False
    return _client_attr("_release_ctp_native_api_once", _release_ctp_native_api_once)(
        api,
        spi=retained[1],
        join_thread=retained[2],
        after_join=True,
    )


def _release_retired_ctp_native_session_without_join(api: Any) -> bool:
    """Release a retained session after callback detach and lease drain."""

    with _RETIRED_CTP_NATIVE_SESSIONS_LOCK:
        retained = next((entry for entry in _RETIRED_CTP_NATIVE_SESSIONS if entry[0] is api), None)
    if retained is None:
        return False
    return _client_attr("_release_ctp_native_api_once", _release_ctp_native_api_once)(
        api,
        spi=retained[1],
        join_thread=None,
        after_no_join=True,
    )


def _release_ctp_native_api_immediately(
    api: Any,
    spi: Any,
    *,
    state_lock: Any,
    pending_api_ids: set[int],
) -> bool:
    """Detach and release a non-joined API, fencing restart on uncertainty."""

    api_id = id(api)
    with state_lock:
        pending_api_ids.add(api_id)
    released = _client_attr("_release_ctp_native_api_once", _release_ctp_native_api_once)(
        api, spi=spi
    )
    if released or _ctp_native_api_release_confirmed(api):
        with state_lock:
            pending_api_ids.discard(api_id)
    return released
