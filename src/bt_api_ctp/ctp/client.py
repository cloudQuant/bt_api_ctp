"""
高层封装 / High-level CTP Client Wrappers

提供简洁的 API，减少样板代码。3 行即可收行情或完成交易登录。

用法 / Usage:

    # 行情客户端
    from bt_api_ctp.ctp.client import MdClient

    def on_tick(data):
        print(data.InstrumentID, data.LastPrice)

    client = MdClient("tcp://182.254.243.31:30011", "9999", "user", "pass")
    client.on_tick = on_tick
    client.subscribe(["IF2603", "IC2603"])
    client.start()  # 阻塞

    # 交易客户端
    from bt_api_ctp.ctp.client import TraderClient

    client = TraderClient("tcp://182.254.243.31:30001", "9999", "user", "pass",
                          app_id="simnow_client_test", auth_code="0000000000000000")
    client.start()
    client.wait_ready(timeout=15)
    print(client.query_account())
"""

from __future__ import annotations

import hashlib
import importlib.machinery
import json
import logging
import math
import os
import queue
import re
import sys
import tempfile
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import urlsplit

from bt_api_ctp.ctp_env_selector import (
    is_official_simnow_td_front,
    official_simnow_profile_for_td_front,
    registered_broker_sim_profile_for_td_front,
)
from bt_api_ctp.execution_instrument import (
    canonical_ctp_bundle_instrument,
    canonical_ctp_instrument,
)
from bt_api_ctp.execution_instrument import (
    canonical_ctp_bundle_wire_instrument as _canonical_ctp_bundle_wire_instrument,
)
from bt_api_ctp.instrument import normalize_ctp_instrument
from bt_api_ctp.md_diagnostics import (
    MdLoginBrokerIdShape,
    MdLoginCallbackDiagnostic,
    MdLoginCallbackDisposition,
    MdLoginNativeFieldShape,
    MdLoginRequestIdRelation,
    MdLoginResponseErrorStatus,
    MdLoginTradingDayShape,
    MdLoginUserIdShape,
    identity_shape,
    request_id_relation,
    response_error_status,
    source_text,
    trading_day_shape,
)
from bt_api_ctp.md_identity import MdIdentityObservation
from bt_api_ctp.native_session_id import is_ctp_session_id
from bt_api_ctp.order_action import CtpOrderActionEvidence
from bt_api_ctp.query import (
    QUERY_COMPLETION_ORIGINS,
    QueryResult,
    _attach_query_source,
    _new_query_session_scope,
    _new_query_source,
    _query_records_digest,
    _QuerySessionScope,
    native_account_query_filters,
)
from bt_api_ctp.trusted_flow import flow_binding, trusted_flow

from . import _ctp_base
from ._ctp_base import (
    CtpNativeAbiError,
)
from ._ctp_base import (
    get_ctp_native_diagnostics as _get_vendored_ctp_native_diagnostics,
)
from ._ctp_base import (
    is_ctp_native_loaded as _is_vendored_ctp_native_loaded,
)
from .callback_events import CtpTraderCallbackSourceEvent, snapshot_exact_fields
from .callback_ingress import SKIP_ORIGINAL_CALLBACK as _CALLBACK_INGRESS_SKIP_ORIGINAL
from .ctp_md_api import CThostFtdcMdApi, CThostFtdcMdSpi
from .ctp_structs_common import (
    CThostFtdcReqAuthenticateField,
    CThostFtdcReqUserLoginField,
    CThostFtdcSettlementInfoConfirmField,
)
from .ctp_structs_query import (
    CThostFtdcQryDepthMarketDataField,
    CThostFtdcQryInstrumentCommissionRateField,
    CThostFtdcQryInstrumentField,
    CThostFtdcQryInstrumentMarginRateField,
    CThostFtdcQryInvestorField,
    CThostFtdcQryInvestorPositionField,
    CThostFtdcQryOptionInstrCommRateField,
    CThostFtdcQryOptionInstrTradeCostField,
    CThostFtdcQryOrderField,
    CThostFtdcQryProductField,
    CThostFtdcQrySettlementInfoConfirmField,
    CThostFtdcQryTradeField,
    CThostFtdcQryTradingAccountField,
    CThostFtdcQryTradingCodeField,
)
from .ctp_trader_api import CThostFtdcTraderApi, CThostFtdcTraderSpi
from .session_relogin import (
    LoginRefusal,
    relogin_delay,
    should_log_refusal,
    transient_provider_refusal,
    transient_submit_code,
)

_logger = logging.getLogger(__name__)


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


@dataclass(frozen=True)
class CtpNativeJoinObservation:
    """Typed observation of the vendor ``Join`` call only.

    ``returned`` means Join returned its interface-thread exit code. It does
    not by itself certify that ``Release`` succeeded or that the process has
    no remaining native threads.
    """

    state: Literal["not_started", "pending", "returned", "failed"]
    return_code: int | None = None
    error_type: str | None = None


@dataclass(frozen=True)
class CtpNativeJoinWaitResult:
    """Result of one bounded wait for a native ``Join`` call to finish."""

    join_call_finished: bool
    observation: CtpNativeJoinObservation


@dataclass(frozen=True)
class CtpNativeStopReceipt:
    """Bounded observation of one exact native API stop attempt."""

    connection_generation: int
    join_required: bool
    join_completed: bool
    native_released: bool
    thread_alive: bool | None
    timed_out: bool

    @property
    def complete(self) -> bool:
        return (
            self.native_released is True
            and (self.join_required is False or self.join_completed is True)
            and self.thread_alive is False
            and self.timed_out is False
        )


@dataclass(frozen=True)
class CtpNativeStartupAttempt:
    """Finite identity and phase for one failed-start API factory attempt."""

    api_attempt_id: str | None
    phase: Literal["preflight_no_owner", "factory_uncertain", "api_created"]
    _client_binding: object = dataclass_field(repr=False, compare=False)


@dataclass(frozen=True)
class CtpNativeStartupStopReceipt:
    """A generation-zero startup cleanup result, separate from session stops."""

    api_attempt_id: str | None
    outcome: Literal[
        "preflight_no_owner",
        "factory_uncertain",
        "api_created_unconfirmed",
        "api_created_released",
    ]
    connection_generation: int
    native_released: bool | None
    join_required: bool
    join_completed: bool
    thread_alive: bool | None
    timed_out: bool
    _client_binding: object = dataclass_field(repr=False, compare=False)

    @property
    def complete(self) -> bool:
        if type(self.connection_generation) is not int or self.connection_generation != 0:
            return False
        if (
            type(self.outcome) is not str
            or type(self.api_attempt_id) not in (str, type(None))
            or type(self.native_released) not in (bool, type(None))
            or type(self.join_required) is not bool
            or type(self.join_completed) is not bool
            or type(self.thread_alive) not in (bool, type(None))
            or type(self.timed_out) is not bool
            or type(self._client_binding) is not object
        ):
            return False
        if self.outcome == "preflight_no_owner":
            return (
                self.api_attempt_id is None
                and self.native_released is None
                and self.join_required is False
                and self.join_completed is True
                and self.thread_alive is False
                and self.timed_out is False
            )
        if self.outcome == "api_created_released":
            return (
                type(self.api_attempt_id) is str
                and re.fullmatch(r"[0-9a-f]{32}", self.api_attempt_id, re.ASCII) is not None
                and type(self.native_released) is bool
                and self.native_released is True
                and (self.join_required is False or self.join_completed is True)
                and self.thread_alive is False
                and self.timed_out is False
            )
        return False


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
            ) or _ctp_native_join_claimed(api)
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
                deadline = time.monotonic() + wait_seconds
                while not release_poisoned and (not native_released or owner_cleanup_pending):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    time.sleep(min(0.01, remaining))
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

    deadline = time.monotonic() + wait_seconds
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
            remaining = max(0.0, deadline - time.monotonic())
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

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return CtpNativeStopReceipt(
                connection_generation=connection_generation,
                join_required=True,
                join_completed=join_completed,
                native_released=native_released,
                thread_alive=thread_alive,
                timed_out=not join_failed,
            )
        time.sleep(min(0.01, remaining))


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
    return _release_ctp_native_api_once(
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
    return _release_ctp_native_api_once(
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
    released = _release_ctp_native_api_once(api, spi=spi)
    if released or _ctp_native_api_release_confirmed(api):
        with state_lock:
            pending_api_ids.discard(api_id)
    return released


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
    parsed = datetime.fromisoformat(value[:-1] + "+00:00")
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
        parsed_day = datetime.strptime(proof["trading_day"], "%Y%m%d")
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


def _select_ctp_runtime_source() -> str:
    """Use only bt_api_ctp's bundled native extension at runtime.

    Switching a stateful CTP session between unrelated Python bindings changes
    callback ownership and native ABI assumptions.  The package therefore owns
    its runtime rather than accepting external ``ctp`` or ``openctp_ctp``
    process overrides.
    """
    return "vendored_bt_api_py"


_CTP_RUNTIME_SOURCE = _select_ctp_runtime_source()


def _is_native_extension_path(path: Path) -> bool:
    path_text = str(path)
    return any(path_text.endswith(suffix) for suffix in importlib.machinery.EXTENSION_SUFFIXES)


def _sha256_file(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _is_vendored_native_trader_api(api: Any) -> bool:
    if _CTP_RUNTIME_SOURCE != "vendored_bt_api_py":
        return False
    try:
        return isinstance(api, CThostFtdcTraderApi)
    except TypeError:
        return False


def _submit_trader_user_login(api: Any, field: CThostFtdcReqUserLoginField, request_id: int) -> Any:
    """Submit Trader login through the shared public ABI guard."""

    if not _is_vendored_native_trader_api(api):
        return api.ReqUserLogin(field, request_id)
    return _ctp_base._submit_public_trader_user_login(api, field, request_id)


def _ctp_python_package_identity(
    package_root: Path | None = None,
) -> tuple[list[dict[str, str]], str]:
    """Hash every controlled Python source under the installed CTP package."""

    manifest, package_sha256, _read_status = _ctp_python_package_identity_report(package_root)
    return manifest, package_sha256


def _ctp_python_package_identity_report(
    package_root: Path | None = None,
) -> tuple[list[dict[str, str]], str, dict[str, Any]]:
    """Package manifest, its digest and how completely the files were read.

    Never raises on a file-system error (iteration 62, defect 25: an unreadable
    package directory must not break a diagnostics caller).  A file whose
    content cannot be read keeps its path with ``sha256 == ""``; a directory
    or entry that cannot be listed makes the listing incomplete.  The status
    holds ``unreadable_files``, ``listing_complete`` and ``read_error`` (the
    first error's class name, or ``""``); never a path or an error text.
    """

    if package_root is None:
        import bt_api_ctp

        package_root = Path(bt_api_ctp.__file__).resolve().parent
    else:
        package_root = Path(package_root).resolve()
    errors: list[str] = []
    listing_complete = True

    def listing_failed(exc: OSError) -> None:
        nonlocal listing_complete
        listing_complete = False
        errors.append(type(exc).__name__)

    paths: list[Path] = []
    for directory, dirnames, filenames in os.walk(package_root, onerror=listing_failed):
        dirnames[:] = [name for name in dirnames if name != "__pycache__"]
        for name in filenames:
            if not name.endswith(".py"):
                continue
            path = Path(directory) / name
            try:
                if path.is_file():
                    paths.append(path)
            except OSError as exc:
                listing_failed(exc)
    paths.sort(key=lambda path: path.relative_to(package_root).as_posix())
    manifest: list[dict[str, str]] = []
    unreadable_files = 0
    for path in paths:
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            digest = ""
            unreadable_files += 1
            errors.append(type(exc).__name__)
        manifest.append({"path": path.relative_to(package_root).as_posix(), "sha256": digest})
    read_status = {
        "unreadable_files": unreadable_files,
        "listing_complete": listing_complete,
        "read_error": errors[0] if errors else "",
    }
    serialized = json.dumps(
        manifest,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return manifest, hashlib.sha256(serialized).hexdigest(), read_status


def _runtime_module_prefix() -> str:
    return "bt_api_ctp.ctp"


def _selected_runtime_modules() -> dict[str, str]:
    prefix = _runtime_module_prefix()
    paths: dict[str, str] = {}
    for module_name, module in tuple(sys.modules.items()):
        if module_name != prefix and not module_name.startswith(f"{prefix}."):
            continue
        origin = str(getattr(module, "__file__", "") or "")
        if origin:
            paths[module_name] = str(Path(origin).resolve())
    return dict(sorted(paths.items()))


def get_ctp_native_diagnostics() -> dict[str, Any]:
    """Report exact native binaries loaded for the selected CTP runtime."""
    if _CTP_RUNTIME_SOURCE == "vendored_bt_api_py":
        diagnostics: dict[str, Any] = dict(_get_vendored_ctp_native_diagnostics())
    else:
        diagnostics = {}

    package_manifest, package_sha256, package_read = _ctp_python_package_identity_report()
    runtime_modules = _selected_runtime_modules()
    native_modules = {
        module_name: module_path
        for module_name, module_path in runtime_modules.items()
        if _is_native_extension_path(Path(module_path))
    }
    native_hashes = {
        module_path: _sha256_file(Path(module_path))
        for module_path in sorted(set(native_modules.values()))
    }
    native_hashes = {path: digest for path, digest in native_hashes.items() if digest}
    binding_classes = {
        name: {
            "module": cls.__module__,
            "module_path": runtime_modules.get(cls.__module__, ""),
        }
        for name, cls in (
            ("CThostFtdcMdApi", CThostFtdcMdApi),
            ("CThostFtdcMdSpi", CThostFtdcMdSpi),
            ("CThostFtdcTraderApi", CThostFtdcTraderApi),
            ("CThostFtdcTraderSpi", CThostFtdcTraderSpi),
        )
    }
    native_loaded = _is_vendored_ctp_native_loaded()
    loaded_paths = sorted(set(native_modules.values()))
    selected_path = loaded_paths[0] if loaded_paths else ""
    diagnostics_override = {
        "runtime_source": _CTP_RUNTIME_SOURCE,
        "native_loaded": native_loaded,
        "reason": (
            "native_loaded" if native_loaded else "selected_runtime_has_no_native_extension"
        ),
        "runtime_module_paths": runtime_modules,
        "native_module_paths": native_modules,
        "native_module_sha256": native_hashes,
        "binding_classes": binding_classes,
        "ctp_package_manifest": package_manifest,
        "ctp_package_sha256": package_sha256,
        # An unreadable file has sha256 "" in the manifest; the package
        # identity is then unproven (counts and an error class only).
        "ctp_package_unreadable_files": package_read["unreadable_files"],
        "ctp_package_listing_complete": package_read["listing_complete"],
        "ctp_package_read_error": package_read["read_error"],
        "loaded_module_path": selected_path,
        "loaded_module_sha256": native_hashes.get(selected_path, ""),
    }
    diagnostics.update(diagnostics_override)
    return diagnostics


def is_ctp_native_loaded() -> bool:
    """Return whether the selected runtime has a verified loaded native binary."""
    return bool(get_ctp_native_diagnostics()["native_loaded"])


def _format_selected_native_diagnostics(diagnostics: dict[str, Any]) -> str:
    if diagnostics["native_loaded"]:
        return (
            f"CTP runtime {diagnostics['runtime_source']} loaded native module "
            f"{diagnostics['loaded_module_path']}"
        )
    detail = str(diagnostics.get("import_error") or diagnostics.get("reason") or "unknown")
    return f"CTP runtime {diagnostics['runtime_source']} has no verified native extension: {detail}"


def _check_native_module():
    """Raise ImportError early if the selected CTP native runtime is unavailable.

    Decided by the in-memory loaded-module check alone, so a start reads no
    package file (iteration 62, defect 25: an MD replacement start failed
    before Init while the package directory could not be read).  The full
    diagnostics are built only to explain the failure.
    """
    if _is_vendored_ctp_native_loaded():
        return
    diagnostics = get_ctp_native_diagnostics()
    raise ImportError(
        f"{_format_selected_native_diagnostics(diagnostics)}. "
        "Install a native extension matching this OS, Python ABI, and selected CTP runtime."
    )


def get_ctp_runtime_source() -> str:
    return _CTP_RUNTIME_SOURCE


def _flow_dir(prefix):
    """Create a temp directory for CTP flow files."""
    h = hashlib.md5(prefix.encode("utf-8"), usedforsecurity=False).hexdigest()
    path = os.path.join(tempfile.gettempdir(), "ctp_client", h) + os.sep
    os.makedirs(path, exist_ok=True)
    return path


def _snapshot_ctp_field(field):
    """Create a plain dict snapshot from a SWIG field.

    Order / trade callbacks arrive on CTP's background thread. Converting the
    field to a plain dict inside the callback avoids leaking thread-bound SWIG
    objects to other threads or test assertions.
    """
    if field is None:
        return {}

    result = {}
    for attr in dir(field):
        if attr.startswith("_") or attr in {"this", "thisown"}:
            continue
        try:
            value = getattr(field, attr)
        except Exception:
            continue
        if not callable(value):
            result[attr] = value
    return result


def _native_text_field(field: Any, name: str) -> str:
    value = _native_field_value(field, name, "")
    return _native_text_value(value)


def _native_field_value(field: Any, name: str, default: Any = None) -> Any:
    try:
        return getattr(field, name, default) if field is not None else default
    except Exception:
        return default


def _native_text_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _native_callback_flag(value: Any) -> bool | None:
    """Normalize SWIG callback flags without accepting coercible strings."""
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    return None


def _native_int_field(field: Any, name: str) -> int | None:
    return _native_int_value(_native_field_value(field, name, 0))


def _native_int_value(value: Any) -> int | None:
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class _OrderActionIdentity:
    broker_id: str
    investor_id: str
    order_action_ref: str
    order_ref: str
    field_request_id: int | None
    front_id: int | None
    session_id: int | None
    exchange_id: str
    order_sys_id: str
    action_flag: str
    instrument_id: str


@dataclass(frozen=True)
class _ManagedOrderActionFieldSnapshot:
    """One read of caller-owned fields plus the normalized callback identity."""

    identity: _OrderActionIdentity
    user_id: str
    request_id_value: Any
    front_id_value: Any
    session_id_value: Any
    order_action_ref_value: Any


def _managed_order_action_field_snapshot(field: Any) -> _ManagedOrderActionFieldSnapshot:
    """Read every field used by managed validation exactly once."""

    raw = {
        name: _native_field_value(field, name, default)
        for name, default in (
            ("BrokerID", ""),
            ("InvestorID", ""),
            ("UserID", ""),
            ("OrderActionRef", ""),
            ("OrderRef", ""),
            ("RequestID", 0),
            ("FrontID", 0),
            ("SessionID", 0),
            ("ExchangeID", ""),
            ("OrderSysID", ""),
            ("ActionFlag", ""),
            ("InstrumentID", ""),
        )
    }
    identity = _OrderActionIdentity(
        broker_id=_native_text_value(raw["BrokerID"]),
        investor_id=_native_text_value(raw["InvestorID"]),
        order_action_ref=_native_text_value(raw["OrderActionRef"]),
        order_ref=_native_text_value(raw["OrderRef"]),
        field_request_id=_native_int_value(raw["RequestID"]),
        front_id=_native_int_value(raw["FrontID"]),
        session_id=_native_int_value(raw["SessionID"]),
        exchange_id=_native_text_value(raw["ExchangeID"]),
        order_sys_id=_native_text_value(raw["OrderSysID"]),
        action_flag=_native_text_value(raw["ActionFlag"]),
        instrument_id=_native_text_value(raw["InstrumentID"]),
    )
    return _ManagedOrderActionFieldSnapshot(
        identity=identity,
        user_id=_native_text_value(raw["UserID"]),
        request_id_value=raw["RequestID"],
        front_id_value=raw["FrontID"],
        session_id_value=raw["SessionID"],
        order_action_ref_value=raw["OrderActionRef"],
    )


def _order_action_identity(field: Any) -> _OrderActionIdentity:
    return _OrderActionIdentity(
        broker_id=_native_text_field(field, "BrokerID"),
        investor_id=_native_text_field(field, "InvestorID"),
        order_action_ref=_native_text_field(field, "OrderActionRef"),
        order_ref=_native_text_field(field, "OrderRef"),
        field_request_id=_native_int_field(field, "RequestID"),
        front_id=_native_int_field(field, "FrontID"),
        session_id=_native_int_field(field, "SessionID"),
        exchange_id=_native_text_field(field, "ExchangeID"),
        order_sys_id=_native_text_field(field, "OrderSysID"),
        action_flag=_native_text_field(field, "ActionFlag"),
        instrument_id=_native_text_field(field, "InstrumentID"),
    )


@dataclass(frozen=True)
class _OrderInsertIdentity:
    broker_id: str
    investor_id: str
    user_id: str
    instrument_id: str
    exchange_id: str
    order_ref: str
    field_request_id: int | None


def _order_insert_identity(field: Any) -> _OrderInsertIdentity:
    return _OrderInsertIdentity(
        broker_id=_native_text_field(field, "BrokerID"),
        investor_id=_native_text_field(field, "InvestorID"),
        user_id=_native_text_field(field, "UserID"),
        instrument_id=_native_text_field(field, "InstrumentID"),
        exchange_id=_native_text_field(field, "ExchangeID"),
        order_ref=_native_text_field(field, "OrderRef"),
        field_request_id=_native_int_field(field, "RequestID"),
    )


@dataclass(frozen=True)
class CtpOrderInsertEvidence:
    """Immutable evidence from one native CTP order-insert callback.

    ``accepted`` records a successful, exact ``OnRspOrderInsert`` response
    only. It is not an exchange order acknowledgement or fill; callers must
    use native order/trade readback for those facts. A local ReqOrderInsert
    return code without a matching callback remains ``unknown``.
    """

    request_id: int
    order_ref: str
    status: str
    account_fingerprint: str = dataclass_field(repr=False)
    trading_day: str
    connection_generation: int
    instrument_id: str
    exchange_id: str
    evidence_source: str
    callback_received: bool
    evidence_received: bool
    error_code: int | None
    error_message: str
    reason: str
    submitted_at_utc: datetime
    observed_at_utc: datetime | None
    submit_code: int | None

    @property
    def is_known(self) -> bool:
        """Whether an exact callback produced a non-UNKNOWN result."""

        return self.evidence_received and self.status != "unknown"

    def as_dict(self, *, include_error_message: bool = False) -> dict[str, Any]:
        """Return a detached JSON-friendly snapshot with secrets redacted."""

        result = {
            "request_id": self.request_id,
            "order_ref": self.order_ref,
            "status": self.status,
            "account_fingerprint": "<redacted>",
            "trading_day": self.trading_day,
            "connection_generation": self.connection_generation,
            "instrument_id": self.instrument_id,
            "exchange_id": self.exchange_id,
            "evidence_source": self.evidence_source,
            "callback_received": self.callback_received,
            "evidence_received": self.evidence_received,
            "error_code": self.error_code,
            "error_message": self.error_message if include_error_message else "",
            "reason": self.reason,
            "submitted_at_utc": self.submitted_at_utc.isoformat(),
            "observed_at_utc": (
                self.observed_at_utc.isoformat() if self.observed_at_utc is not None else None
            ),
            "submit_code": self.submit_code,
            "is_known": self.is_known,
        }
        return result


class _QueryRecordSnapshot(dict[str, Any]):
    """Detached CTP query row retaining legacy attribute-style reads."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _snapshot_query_record(record: Any) -> _QueryRecordSnapshot:
    if isinstance(record, dict):
        return _QueryRecordSnapshot(record)
    return _QueryRecordSnapshot(_snapshot_ctp_field(record))


# Query kinds whose native rows carry personal data (CThostFtdcInvestorField:
# name, identity document, telephone, address ...) keep only these fields;
# every other query kind keeps its full native row as before.
_QUERY_RECORD_FIELD_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "investor": (
        "BrokerID",
        "InvestorID",
        "InvestorGroupID",
        "IsActive",
        "CommModelID",
        "MarginModelID",
        "IsOrderFreq",
        "IsOpenVolLimit",
    ),
    "trading_code": (
        "BrokerID",
        "InvestorID",
        "ExchangeID",
        "ClientID",
        "IsActive",
        "ClientIDType",
        "BranchID",
        "BizType",
        "InvestUnitID",
    ),
}


def _restrict_query_record(
    request_type: str, snapshot: _QueryRecordSnapshot
) -> _QueryRecordSnapshot:
    allowed = _QUERY_RECORD_FIELD_ALLOWLIST.get(request_type)
    if allowed is None:
        return snapshot
    return _QueryRecordSnapshot({name: snapshot[name] for name in allowed if name in snapshot})


def _rsp_error(rsp_info: Any) -> tuple[int | None, str]:
    if rsp_info is None:
        return None, ""
    try:
        error_id = int(getattr(rsp_info, "ErrorID", 0) or 0)
    except (TypeError, ValueError):
        error_id = -1
    return error_id, str(getattr(rsp_info, "ErrorMsg", "") or "")


def _query_filter_items(filters: Mapping[str, str] | None) -> tuple[tuple[str, str], ...]:
    if filters is None:
        return ()
    if not isinstance(filters, Mapping):
        raise TypeError("query request intent filters must be a mapping")
    if any(type(name) is not str or type(value) is not str for name, value in filters.items()):
        raise TypeError("query request intent filters must contain exact strings")
    return tuple(sorted(filters.items()))


def _read_native_query_filter_items(
    field: Any,
    request_intent_items: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str], ...]:
    """Read back only intended filter fields from the populated native request.

    Missing getters, non-string wrapper results and any setter normalization
    reject the request before a native query API is called. Unset fields are
    not added to the returned evidence.
    """
    if field is None:
        raise TypeError("native query filter field is required")
    readback: list[tuple[str, str]] = []
    for name, intended_value in request_intent_items:
        try:
            actual_value = getattr(field, name)
        except Exception as exc:
            raise ValueError(f"native query filter getter unavailable:{name}") from exc
        if type(actual_value) is not str:
            raise TypeError(f"native query filter getter type invalid:{name}")
        # In the pinned CTP headers ProductClass is a single char, unlike the
        # string-array filters on this request. SWIG stores an assigned empty
        # string as '\\0'; normalize only that exact encoding for this exact
        # request field while retaining the original empty intent separately.
        if (
            type(field) is CThostFtdcQryProductField
            and name == "ProductClass"
            and intended_value == ""
            and actual_value == "\x00"
        ):
            actual_value = ""
        if actual_value != intended_value:
            raise ValueError(f"native query filter readback mismatch:{name}")
        readback.append((name, actual_value))
    return tuple(readback)


def _query_parameter_items(
    parameters: Mapping[str, float] | None,
) -> tuple[tuple[str, float], ...]:
    """Validate typed numeric query inputs without mixing them into filters."""
    if parameters is None:
        return ()
    if not isinstance(parameters, Mapping):
        raise TypeError("query request intent parameters must be a mapping")
    if any(
        type(name) is not str or type(value) is not float or not math.isfinite(value)
        for name, value in parameters.items()
    ):
        raise TypeError("query request intent parameters must contain finite floats")
    return tuple(sorted(parameters.items()))


def _progressive_query_wait_limits(
    timeout: Any,
    max_duration: Any,
) -> tuple[float | None, float | None]:
    """Validate the opt-in idle timeout and total query duration."""
    if max_duration is None:
        return None, None
    if type(timeout) not in (int, float):
        raise ValueError("invalid progressive CTP query idle timeout")
    if type(max_duration) not in (int, float):
        raise ValueError("invalid progressive CTP query maximum duration")
    try:
        idle_timeout = float(timeout)
        hard_duration = float(max_duration)
    except (OverflowError, ValueError):
        raise ValueError("invalid progressive CTP query wait limits") from None
    if not math.isfinite(idle_timeout) or idle_timeout <= 0:
        raise ValueError("invalid progressive CTP query idle timeout")
    if not math.isfinite(hard_duration) or hard_duration <= 0:
        raise ValueError("invalid progressive CTP query maximum duration")
    return idle_timeout, hard_duration


@contextmanager
def _query_lock_until(lock: Any, deadline_monotonic: float | None):
    """Acquire one query lane without spending past its caller's deadline."""
    if deadline_monotonic is None:
        with lock:
            yield True
        return
    remaining = deadline_monotonic - time.monotonic()
    acquired = remaining > 0 and lock.acquire(timeout=remaining)
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


def _read_native_query_parameter_items(
    field: Any,
    request_intent_items: tuple[tuple[str, float], ...],
) -> tuple[tuple[str, float], ...]:
    """Read back numeric request parameters before submission, exactly typed."""
    if field is None:
        raise TypeError("native query parameter field is required")
    readback: list[tuple[str, float]] = []
    for name, intended_value in request_intent_items:
        try:
            actual_value = getattr(field, name)
        except Exception as exc:
            raise ValueError(f"native query parameter getter unavailable:{name}") from exc
        if type(actual_value) is not float or not math.isfinite(actual_value):
            raise TypeError(f"native query parameter getter type invalid:{name}")
        if actual_value != intended_value:
            raise ValueError(f"native query parameter readback mismatch:{name}")
        readback.append((name, actual_value))
    return tuple(readback)


@dataclass
class _QueryAccumulator:
    request_type: str
    request_id: int
    connection_generation: int
    account_fingerprint: str
    started_at_utc: datetime
    event: threading.Event = dataclass_field(default_factory=threading.Event)
    records: list[Any] = dataclass_field(default_factory=list)
    completed_at_utc: datetime | None = None
    is_last_seen: bool = False
    error_code: int | None = None
    error_message: str = ""
    timed_out: bool = False
    sealed: bool = False
    late_callback_count: int = 0
    unsupported: bool = False
    submit_code: int | None = None
    source_issuer: object | None = None
    request_intent_filters: tuple[tuple[str, str], ...] = ()
    request_filters: tuple[tuple[str, str], ...] = ()
    request_intent_parameters: tuple[tuple[str, float], ...] = ()
    request_parameters: tuple[tuple[str, float], ...] = ()
    explicit_request_filters: tuple[str, ...] = ()
    trading_day: str = ""
    broker_id: str = ""
    investor_id: str = ""
    started_monotonic: float = 0.0
    last_callback_monotonic: float | None = None
    completed_monotonic: float | None = None
    source_records_sha256: str | None = None
    source_tags: tuple[str, str, str, str, int, int] | None = None
    first_completion_origin: str = "unknown"
    completion_origin: str = "unknown"
    record_limit: int | None = None
    record_limit_exceeded: bool = False
    record_limit_callback_pending: bool = False
    callback_dispatch_lock: Any = dataclass_field(default_factory=threading.RLock, repr=False)
    gateway_order_cut: Any = dataclass_field(default=None, repr=False)

    def record_completion_origin(self, origin: str) -> None:
        if type(origin) is not str or origin not in QUERY_COMPLETION_ORIGINS:
            raise ValueError("invalid query completion origin")
        if self.first_completion_origin == "unknown":
            self.first_completion_origin = origin
        self.completion_origin = origin

    def result(self) -> QueryResult[Any]:
        complete = (
            self.sealed
            and self.is_last_seen
            and not self.timed_out
            and not self.unsupported
            and not self.record_limit_exceeded
            and self.error_code in (None, 0)
        )
        result = QueryResult(
            request_type=self.request_type,
            request_id=self.request_id,
            connection_generation=self.connection_generation,
            account_fingerprint=self.account_fingerprint,
            started_at_utc=self.started_at_utc,
            completed_at_utc=self.completed_at_utc,
            is_last_seen=self.is_last_seen,
            error_code=self.error_code,
            error_message=self.error_message,
            timed_out=self.timed_out,
            complete=complete,
            records=tuple(self.records),
            late_callback_count=self.late_callback_count,
            unsupported=self.unsupported,
            submit_code=self.submit_code,
            first_completion_origin=self.first_completion_origin,
            completion_origin=self.completion_origin,
            record_limit=self.record_limit,
            record_limit_exceeded=self.record_limit_exceeded,
        )
        if self.source_issuer is None:
            return result
        return _attach_query_source(
            result,
            _new_query_source(
                issuer=self.source_issuer,
                request_type=self.request_type,
                request_id=self.request_id,
                account_fingerprint=self.account_fingerprint,
                connection_generation=self.connection_generation,
                trading_day=self.trading_day,
                broker_id=self.broker_id,
                investor_id=self.investor_id,
                request_intent_filters=self.request_intent_filters,
                started_at_utc=self.started_at_utc,
                completed_at_utc=self.completed_at_utc,
                started_monotonic=self.started_monotonic,
                completed_monotonic=self.completed_monotonic,
                records_sha256=self.source_records_sha256,
                request_filters=self.request_filters,
                request_intent_parameters=self.request_intent_parameters,
                request_parameters=self.request_parameters,
                explicit_request_filters=self.explicit_request_filters,
                source_tags=self.source_tags,
                record_limit=self.record_limit,
                record_limit_exceeded=self.record_limit_exceeded,
            ),
        )


class CtpInstrumentQueryHandle:
    """Opaque instance-bound token; ownership and state stay in TraderClient."""

    __slots__ = ()


@dataclass
class _AsyncInstrumentQuery:
    pid: int
    thread: threading.Thread
    api: Any
    spi: Any
    session_api: Any
    login: Any
    generation: int
    fingerprint: str
    trading_day: str
    source_tags: Any
    deadline: float
    instrument_id: str
    exchange_id: str
    max_records: int
    accumulator: _QueryAccumulator | None = None
    result: QueryResult[Any] | None = None
    native_may_have_entered: bool = False
    submit_status: str | None = None
    submit_code: int | None = None
    submit_finished: float | None = None


class CtpQueryHandle:
    """Opaque owner-bound token of one request/response query (I63-E130)."""

    __slots__ = ()


# Unfiltered whole-account queries that ``TraderClient.begin_query`` offers.
_NONBLOCKING_QUERY_KINDS = frozenset({"account", "positions", "orders", "trades"})


@dataclass
class _NonblockingQuery:
    """One whole-account query sent and answered over several owner polls."""

    pid: int
    thread: threading.Thread
    kind: str
    api: Any
    spi: Any
    session_api: Any
    login: Any
    generation: int
    fingerprint: str
    trading_day: str
    source_tags: Any
    timeout: float
    send_by: float
    record_limit: int | None
    answer_by: float = 0.0
    accumulator: _QueryAccumulator | None = None
    gateway_order_cut: Any = None


# ===========================================================================
#  MdClient - 行情客户端
# ===========================================================================


@dataclass(frozen=True)
class _MdLoginError:
    ErrorID: int
    ErrorMsg: str


def _fence_md_spi_callback(callback):
    @wraps(callback)
    def guarded(self, *args, **kwargs):
        client = self._c
        with client._state_lock:
            client._callback_inflight_refs += 1
            current = self._is_current_locked()
        callback_state = client._native_callback_thread_state
        previous_depth = getattr(callback_state, "depth", 0)
        if current:
            callback_state.depth = previous_depth + 1
        try:
            if not current:
                return None
            return callback(self, *args, **kwargs)
        finally:
            if current:
                callback_state.depth = previous_depth
            with client._state_lock:
                client._callback_inflight_refs = max(0, client._callback_inflight_refs - 1)
                client._maybe_finish_deferred_native_release_locked()

    return guarded


class _MdSpi(CThostFtdcMdSpi):
    def __init__(self, client, native_api=None):
        super().__init__()
        self._c = client
        self._native_api = native_api

    def _is_current_locked(self) -> bool:
        if self._native_api is None:
            # Offline unit tests can construct an unbound SPI directly.
            return True
        return self._c._spi is self and self._c._api is self._native_api

    def _is_current(self) -> bool:
        with self._c._state_lock:
            return self._is_current_locked()

    @_fence_md_spi_callback
    def OnFrontConnected(self):
        with self._c._gateway_md_connection_change(), self._c._state_lock:
            if not self._is_current_locked():
                return
            self._c._connection_generation += 1
            self._c._reset_md_login_diagnostic_locked()
            self._c._connected = True
            self._c._loggedin = False
            self._c._clear_active_md_identity_locked()
            generation = self._c._connection_generation
            # A new connection supersedes any retry armed for the previous one;
            # its first login is sent at once and its refusals count afresh.
            self._c._front_link_generation = generation
            self._c._cancel_relogin_locked()
            self._c._relogin_generation = generation
            self._c._relogin_failures = 0
            front = self._c._bound_front
            request_id = self._c._begin_md_login_request_locked(generation)
            field = self._c._md_login_field()
            api = self._c._api
        # 连接代次是断线/重连的唯一权威标识，必须留痕，否则无人值守时断线不可见。
        _logger.info("CTP market-data front connected (generation=%s, front=%s)", generation, front)
        if request_id is None:
            _logger.error(
                "CTP market-data login request ID space exhausted (generation=%s)", generation
            )
            return
        if api is not None:
            self._c._submit_md_login(api, self, generation, request_id, field)

    @_fence_md_spi_callback
    def OnFrontDisconnected(self, nReason):
        with self._c._gateway_md_connection_change(), self._c._state_lock:
            if not self._is_current_locked():
                return
            self._c._connected = False
            self._c._loggedin = False
            self._c._clear_active_md_identity_locked()
            self._c._login_request_pending = False
            self._c._login_request_id = None
            self._c._login_request_generation = None
            # The link is gone: a pending same-connection retry is void.  The
            # native API reconnects by itself and the next OnFrontConnected
            # logs in again.
            self._c._front_link_generation = None
            self._c._cancel_relogin_locked()
            generation = self._c._connection_generation
            callback = self._c.on_disconnect
            generation_callback = self._c.on_disconnect_with_generation
        # 常见原因码：0x1001 网络读失败、0x2001 接收心跳超时、0x2003 收到错误报文。
        _logger.warning(
            "CTP market-data front disconnected (reason=%s, generation=%s)", nReason, generation
        )
        if generation_callback is not None:
            generation_callback(nReason, generation)
        elif callback is not None:
            callback(nReason)

    @_fence_md_spi_callback
    def OnRspUserLogin(self, pRspUserLogin, pRspInfo, nRequestID, bIsLast):

        subscribe = None
        callback = None
        error_callback = None
        error_info = None
        failure_callback = None
        refusal = None
        retry_in = None
        refusal_count = 0
        previous_day = None
        login_ok = False
        trading_day = ""
        pending = 0
        generation = None
        with self._c._gateway_md_connection_change(), self._c._state_lock:
            self._c._login_callback_count += 1
            self._c._login_callback_request_id_relation = MdLoginRequestIdRelation.NOT_OBSERVED
            self._c._login_callback_response_error_status = MdLoginResponseErrorStatus.NOT_OBSERVED
            self._c._login_callback_disposition = MdLoginCallbackDisposition.NONE
            if not self._is_current_locked():
                self._c._login_callback_disposition = MdLoginCallbackDisposition.STALE_SPI
                return
            generation = self._c._connection_generation
            expected = self._c._login_request_id
            self._c._login_callback_request_id_relation = request_id_relation(nRequestID, expected)
            status, error_id = response_error_status(pRspInfo)
            self._c._login_callback_response_error_status = status
            broker_id, broker_readable = source_text(pRspUserLogin, "BrokerID")
            user_id, user_readable = source_text(pRspUserLogin, "UserID")
            trading_day, day_readable = source_text(pRspUserLogin, "TradingDay")
            self._c._login_callback_broker_id_shape = identity_shape(
                broker_id, broker_readable, self._c._bound_broker_id, MdLoginBrokerIdShape
            )
            self._c._login_callback_user_id_shape = identity_shape(
                user_id, user_readable, self._c._bound_user_id, MdLoginUserIdShape
            )
            self._c._login_callback_trading_day_shape = trading_day_shape(trading_day, day_readable)
            if (
                not self._c._connected
                or type(generation) is not int
                or generation <= 0
                or not self._c._login_request_pending
                or self._c._login_request_generation != generation
                or type(expected) is not int
            ):
                self._c._login_callback_disposition = MdLoginCallbackDisposition.GENERATION_MISMATCH
                return
            terminal = bIsLast is True
            zero_response = (
                type(nRequestID) is int and nRequestID == 0 and self._c._allow_zero_login_response
            )
            current_request = (
                type(nRequestID) is int
                and self._c._login_request_pending
                and (self._c._login_request_id == nRequestID or zero_response)
                and self._c._login_request_generation == generation
            )
            if type(nRequestID) is not int:
                self._c._login_callback_disposition = (
                    MdLoginCallbackDisposition.REQUEST_ID_TYPE_INVALID
                )
                return
            if not current_request:
                self._c._login_callback_disposition = MdLoginCallbackDisposition.REQUEST_ID_MISMATCH
                return
            if not terminal:
                self._c._login_callback_disposition = MdLoginCallbackDisposition.NONTERMINAL
                return
            self._c._login_request_pending = False
            if status is MdLoginResponseErrorStatus.ZERO:
                if not broker_readable or (
                    broker_id != self._c._bound_broker_id
                    and not (zero_response and broker_id == "")
                ):
                    failure_reason = "broker_id_mismatch"
                elif not user_readable or (
                    user_id != self._c._bound_user_id and not (zero_response and user_id == "")
                ):
                    failure_reason = "user_id_mismatch"
                elif (
                    not day_readable
                    or trading_day_shape(trading_day, True) is not MdLoginTradingDayShape.VALID
                ):
                    failure_reason = "trading_day_invalid"
                else:
                    failure_reason = ""
                if failure_reason:
                    self._c._loggedin = False
                    self._c._clear_active_md_identity_locked()
                    self._c._login_callback_disposition = (
                        MdLoginCallbackDisposition.IDENTITY_REJECTED
                    )
                    error_callback = self._c.on_error
                    error_info = _MdLoginError(-1, f"login_identity_rejected:{failure_reason}")
                    # An empty or unreadable identity field, or an invalid
                    # trading day, is a front that is not ready; a field that
                    # names another broker or user stays a final rejection.
                    if failure_reason == "broker_id_mismatch":
                        retryable = self._c._login_callback_broker_id_shape in (
                            MdLoginBrokerIdShape.EMPTY,
                            MdLoginBrokerIdShape.UNREADABLE,
                        )
                    elif failure_reason == "user_id_mismatch":
                        retryable = self._c._login_callback_user_id_shape in (
                            MdLoginUserIdShape.EMPTY,
                            MdLoginUserIdShape.UNREADABLE,
                        )
                    else:
                        retryable = True
                    refusal = LoginRefusal(
                        reason=failure_reason,
                        retryable=retryable,
                        connection_generation=generation,
                        error_id=None,
                    )
                else:
                    self._c._loggedin = True
                    login_ok = True
                    self._c._cancel_relogin_locked()
                    self._c._relogin_failures = 0
                    previous_day = self._c._login_trading_day
                    self._c._login_trading_day = trading_day
                    self._c._login_callback_disposition = (
                        MdLoginCallbackDisposition.READ_ONLY_ACCEPTED
                        if zero_response
                        else MdLoginCallbackDisposition.ACCEPTED
                    )
                    if zero_response:
                        # Some MD fronts do not echo the request ID. Allow
                        # quote collection only; this is not a correlated
                        # identity observation for execution authorization.
                        self._c._clear_active_md_identity_locked()
                    else:
                        self._c._active_md_identity = MdIdentityObservation(
                            front=self._c._bound_front,
                            broker_id=broker_id,
                            user_id=user_id,
                            connection_generation=generation,
                            request_id=nRequestID,
                            trading_day=trading_day,
                            authenticated=True,
                        )
                        self._c._active_md_identity_api = (
                            self._native_api if self._native_api is not None else self._c._api
                        )
                        self._c._active_md_identity_spi = self
                    pending = len(self._c._pending_instruments)
                    if self._c._pending_instruments and self._c.auto_resubscribe_on_login:
                        subscribe = (self._c._api, list(self._c._pending_instruments))
                    callback = self._c.on_login
            else:
                self._c._loggedin = False
                self._c._clear_active_md_identity_locked()
                self._c._login_callback_disposition = MdLoginCallbackDisposition.PROVIDER_REJECTED
                error_callback = self._c.on_error
                error_info = _MdLoginError(
                    error_id if error_id not in (None, 0) else -1, "provider_login_rejected"
                )
                # Only "not ready" venue codes are retried; a missing or
                # unreadable ErrorID is no credential refusal either.
                refusal = LoginRefusal(
                    reason="provider_login_rejected",
                    retryable=(
                        status is not MdLoginResponseErrorStatus.NONZERO
                        or transient_provider_refusal(error_id)
                    ),
                    connection_generation=generation,
                    error_id=error_id,
                )
            if refusal is not None:
                retry_in = self._c._schedule_relogin_locked(generation, refusal.retryable)
                refusal_count = self._c._relogin_failures
                if self._c.on_login_failure is not None:
                    # A bound refusal callback replaces the legacy error
                    # callback for login refusals (OnRspError is unchanged).
                    failure_callback = self._c.on_login_failure
                    error_callback = None
        if login_ok:
            if zero_response:
                _logger.info(
                    "CTP market-data read-only login compatibility: response_id=0; "
                    "correlated identity unavailable"
                )
            _logger.info(
                "CTP market-data login ok (generation=%s, trading_day=%s, pending=%d, "
                "trading_day_changed=%s)",
                generation,
                trading_day,
                pending,
                previous_day is not None and previous_day != trading_day,
            )
        else:
            # Fixed reason tokens only; the venue message stays redacted.
            _logger.log(
                logging.WARNING if should_log_refusal(max(refusal_count, 1)) else logging.DEBUG,
                "CTP market-data login failed (generation=%s, error_id=%s, error_msg=%s, "
                "reason=%s, retryable=%s, attempt=%s, retry_in=%s)",
                generation,
                error_id,
                "[redacted]",
                refusal.reason if refusal is not None else "unknown",
                refusal.retryable if refusal is not None else False,
                refusal_count,
                retry_in,
            )
        if subscribe is not None and subscribe[0] is not None:
            self._c._invoke_native_request(subscribe[0], "SubscribeMarketData", subscribe[1])
        if callback is not None:
            callback(pRspUserLogin)
        if failure_callback is not None:
            failure_callback(refusal)
        if error_callback is not None:
            error_callback(error_info)

    @staticmethod
    def _source_identity_text(value):
        """Keep only exact nonempty callback strings; never synthesize fields."""

        return value if type(value) is str and value else None

    @_fence_md_spi_callback
    def OnRtnDepthMarketData(self, pDepthMarketData):
        with self._c._state_lock:
            if not self._is_current_locked():
                return
            callback = self._c.on_tick
            generation_callback = self._c.on_tick_with_generation
            connection_generation = self._c._connection_generation
        if generation_callback is not None:
            generation_callback(pDepthMarketData, connection_generation)
        elif callback is not None:
            callback(pDepthMarketData)

    @_fence_md_spi_callback
    def OnRspSubMarketData(self, pSpecificInstrument, pRspInfo, nRequestID, bIsLast):
        with self._c._state_lock:
            if not self._is_current_locked():
                return
            callback = self._c.on_subscribe
            response_callback = self._c.on_subscribe_response
            connection_generation = self._c._connection_generation
        if callback is not None:
            callback(pSpecificInstrument, pRspInfo)
        if response_callback is not None:
            response_callback(
                pSpecificInstrument,
                pRspInfo,
                nRequestID,
                bIsLast,
                connection_generation,
            )

    @_fence_md_spi_callback
    def OnRspError(self, pRspInfo, nRequestID, bIsLast):
        with self._c._state_lock:
            if not self._is_current_locked():
                return
            callback = self._c.on_error
        if callback is not None:
            callback(pRspInfo)


class MdClient:
    """行情客户端封装

    Args:
        front: 前置地址，如 "tcp://182.254.243.31:30011"
        broker_id: 经纪商代码
        user_id: 投资者代码
        password: 密码
        allow_zero_login_response: 行情采集兼容返回编号 0、账号字段为空的前置；
            成功时仅开放行情订阅，不生成可供执行授权使用的已关联身份。
            非空账号字段必须匹配。默认严格匹配请求编号和账号字段。
    """

    def __init__(
        self,
        front,
        broker_id,
        user_id,
        password,
        *,
        allow_zero_login_response=False,
        trusted_flow_root=None,
        flow_account_scope=None,
    ):
        if type(allow_zero_login_response) is not bool:
            raise ValueError("allow_zero_login_response must be an exact bool")
        self._trusted_flow = trusted_flow(trusted_flow_root, flow_account_scope)
        self.front = front
        self.broker_id = broker_id
        self.user_id = user_id
        self.password = password
        # Constructor-bound identity is independent of mutable legacy fields.
        self.__bound_front = front if type(front) is str else None
        self.__bound_broker_id = broker_id if type(broker_id) is str else None
        self.__bound_user_id = user_id if type(user_id) is str else None
        self.__allow_zero_login_response = allow_zero_login_response

        self.on_tick = None  # callback(CThostFtdcDepthMarketDataField)
        # Generation-aware consumers bind this alternative callback.  The SPI
        # captures the generation under its state lock and calls only one
        # callback for each event; the legacy one-argument callback remains
        # unchanged for existing users.
        self.on_tick_with_generation = None  # callback(payload, connection_generation)
        self.on_login = None  # callback(CThostFtdcRspUserLoginField)
        self.on_error = None  # callback(CThostFtdcRspInfoField)
        # callback(CThostFtdcSpecificInstrumentField, CThostFtdcRspInfoField)
        self.on_subscribe = None
        # Managed consumers may bind a richer callback to validate the exact
        # response request/final marker and the client generation. The legacy
        # two-argument callback above remains unchanged.
        self.on_subscribe_response = None
        # callback(nReason) - 前置断开通知，用于把断线时间窗写进完整性报告
        self.on_disconnect = None
        # callback(nReason, connection_generation), for consumers that must
        # bind disconnect evidence to the exact SPI generation.
        self.on_disconnect_with_generation = None
        # callback(LoginRefusal): a refused login, delivered instead of
        # ``on_error`` when bound (OnRspError keeps using ``on_error``).
        self.on_login_failure = None
        # Retry a transient login refusal on the same connection with bounded
        # backoff (iteration 62, continuity-7).  Off for direct MdClient users;
        # the managed CtpMarketStream turns it on.
        self.login_retry_enabled = False

        # Only selected native MD callbacks participate, never a coverage proof.
        self._gateway_md_dispatch_coordinator = None
        self._connected = False
        self._loggedin = False
        self._pending_instruments = []
        # Same-connection re-login state (guarded by ``_state_lock``): the
        # generation whose link is up, the armed timer/token, and the refusals
        # counted on that connection.  The factory is a test seam.
        self._front_link_generation: int | None = None
        self._relogin_timer: Any = None
        self._relogin_token: object | None = None
        self._relogin_timer_factory: Callable[..., Any] = threading.Timer
        self._relogin_generation: int | None = None
        self._relogin_failures = 0
        self._login_trading_day: str | None = None
        # True = 登录回调内直接全量重订阅（历史行为，向后兼容）；
        # False = 调用方自行异步分批重订阅，避免阻塞 CTP 原生回调线程。
        self.auto_resubscribe_on_login = True
        self._connection_generation = 0
        self._login_request_counter = 0
        self._login_request_id = None
        self._login_request_generation = None
        self._login_request_pending = False
        self._active_md_identity = None
        self._active_md_identity_api = None
        self._active_md_identity_spi = None
        self._login_callback_count = 0
        self._reset_md_login_diagnostic_locked()
        self._api = None
        self._spi = None
        self._thread = None
        self._join_active = False
        self._native_init_started = False
        self._join_observer_policy_by_api_id: dict[int, tuple[Any, bool]] = {}
        # Native startup calls must run without ``_state_lock`` because a CTP
        # registration call may synchronously wait for a callback thread that
        # also needs this lock.  Keep a per-API in-flight count so stop can
        # detach/release only after the call has returned.
        self._startup_native_call_refs: dict[int, int] = {}
        self._deferred_startup_cleanups: dict[int, tuple[Any, Any, bool, bool]] = {}
        self._native_request_inflight_refs = 0
        self._callback_inflight_refs = 0
        self._native_callback_thread_state = threading.local()
        self._deferred_native_release: tuple[Any, Any] | None = None
        self._deferred_native_release_scheduled = False
        self._native_join_tracker = _CtpNativeJoinTracker()
        self._pending_native_join_api_ids: set[int] = set()
        self._last_stopped_native_api = None
        self._last_stopped_connection_generation = 0
        self._last_stop_join_required = False
        self._last_stop_join_thread: threading.Thread | None = None
        self._last_stop_join_tracker: _CtpNativeJoinTracker | None = None
        self._lifecycle_generation = 0
        self._starting_generation: int | None = None
        self._startup_cancel_event = threading.Event()
        self._state_lock = threading.RLock()

    @property
    def _bound_front(self):
        return self.__bound_front

    @property
    def _bound_broker_id(self):
        return self.__bound_broker_id

    @property
    def _bound_user_id(self):
        return self.__bound_user_id

    @property
    def _allow_zero_login_response(self):
        return self.__allow_zero_login_response

    @property
    def active_md_identity(self):
        """Atomic current login fact, not a feed/profile proof."""

        with self._state_lock:
            identity = self._active_md_identity
            if (
                identity is None
                or type(identity) is not MdIdentityObservation
                or not self._connected
                or not self._loggedin
                or self._login_request_pending
                or type(self._login_request_id) is not int
                or type(self._login_request_generation) is not int
                or type(self._connection_generation) is not int
                or identity.request_id != self._login_request_id
                or identity.connection_generation != self._login_request_generation
                or identity.connection_generation != self._connection_generation
                or identity.front != self._bound_front
                or identity.authenticated is not True
                or self._active_md_identity_api is not self._api
                or self._active_md_identity_spi is not self._spi
            ):
                return None
            return identity

    @property
    def login_callback_diagnostic(self) -> MdLoginCallbackDiagnostic:
        with self._state_lock:
            return MdLoginCallbackDiagnostic(
                callback_count=self._login_callback_count,
                disposition=self._login_callback_disposition,
                request_id_relation=self._login_callback_request_id_relation,
                response_error_status=self._login_callback_response_error_status,
                broker_id_shape=self._login_callback_broker_id_shape,
                user_id_shape=self._login_callback_user_id_shape,
                trading_day_shape=self._login_callback_trading_day_shape,
                native_broker_id_shape=self._login_callback_native_broker_id_shape,
                native_user_id_shape=self._login_callback_native_user_id_shape,
            )

    def _reset_md_login_diagnostic_locked(self) -> None:
        self._login_callback_count = 0
        self._login_callback_disposition = MdLoginCallbackDisposition.NONE
        self._login_callback_request_id_relation = MdLoginRequestIdRelation.NOT_OBSERVED
        self._login_callback_response_error_status = MdLoginResponseErrorStatus.NOT_OBSERVED
        self._login_callback_broker_id_shape = MdLoginBrokerIdShape.NOT_OBSERVED
        self._login_callback_user_id_shape = MdLoginUserIdShape.NOT_OBSERVED
        self._login_callback_trading_day_shape = MdLoginTradingDayShape.NOT_OBSERVED
        self._login_callback_native_broker_id_shape = MdLoginNativeFieldShape.NOT_OBSERVED
        self._login_callback_native_user_id_shape = MdLoginNativeFieldShape.NOT_OBSERVED

    def _begin_md_login_request_locked(self, generation):
        """Record the exact request/generation pair before sending login."""

        if self._login_request_counter >= 2_147_483_647:
            self._login_request_id = None
            self._login_request_generation = None
            self._login_request_pending = False
            self._loggedin = False
            self._clear_active_md_identity_locked()
            return None
        self._login_request_counter += 1
        self._login_request_id = self._login_request_counter
        self._login_request_generation = generation
        self._login_request_pending = True
        return self._login_request_id

    def _bind_gateway_md_dispatch_coordinator(
        self, coordinator, *, account_scope, service_generation
    ):
        """Bind partial native MD callback invalidation; this cannot enable dispatch."""
        from bt_api_py.gateway_dispatch_claim import GatewayDispatchClaimCoordinator

        if type(
            coordinator
        ) is not GatewayDispatchClaimCoordinator or not coordinator.matches_owner(
            account_scope, service_generation
        ):
            raise ValueError("ctp_gateway_dispatch_owner_mismatch")
        with self._state_lock:
            if self._gateway_md_dispatch_coordinator is not None:
                raise ValueError("ctp_gateway_dispatch_coordinator_already_bound")
            self._gateway_md_dispatch_coordinator = coordinator

    def _gateway_md_connection_change(self):
        return _gateway_partial_source_change(
            getattr(self, "_gateway_md_dispatch_coordinator", None)
        )

    def _clear_active_md_identity_locked(self):
        self._active_md_identity = None
        self._active_md_identity_api = None
        self._active_md_identity_spi = None

    # -- login and same-connection re-login ---------------------------------
    def _md_login_field(self) -> CThostFtdcReqUserLoginField:
        field = CThostFtdcReqUserLoginField()
        field.BrokerID = self._bound_broker_id
        field.UserID = self._bound_user_id
        field.Password = self.password
        return field

    def _submit_md_login(
        self, api: Any, spi: Any, generation: int, request_id: int, field: Any
    ) -> None:
        """Send one login request; a refused submit may arm a bounded retry."""

        try:
            result = self._invoke_native_request(api, "ReqUserLogin", field, request_id)
        except Exception:
            result = -1
        if result is None or (type(result) is int and result == 0):
            return
        if result is _MD_NATIVE_REQUEST_NOT_STARTED:
            return
        retry_in = None
        error_callback = None
        failure_callback = None
        refusal = LoginRefusal(
            reason="login_request_rejected",
            retryable=transient_submit_code(result),
            connection_generation=generation,
            error_id=None,
        )
        with self._gateway_md_connection_change(), self._state_lock:
            if (
                spi._is_current_locked()
                and self._login_request_id == request_id
                and self._login_request_generation == generation
            ):
                self._login_request_pending = False
                self._login_request_id = None
                self._login_request_generation = None
                self._loggedin = False
                self._connected = False
                self._clear_active_md_identity_locked()
                retry_in = self._schedule_relogin_locked(generation, refusal.retryable)
                if self.on_login_failure is not None:
                    failure_callback = self.on_login_failure
                else:
                    error_callback = self.on_error
        _logger.warning(
            "CTP market-data login request rejected "
            "(generation=%s, request_id=%s, result=%s, retry_in=%s)",
            generation,
            request_id,
            result,
            retry_in,
        )
        if failure_callback is not None:
            failure_callback(refusal)
        if error_callback is not None:
            error_callback(_MdLoginError(-1, "login_request_rejected"))

    def _schedule_relogin_locked(self, generation: Any, retryable: bool) -> float | None:
        """Count one refusal and arm at most one retry for this link (lock held).

        Returns the delay in seconds, or ``None`` when no retry was armed: not
        retryable, retry disabled, the link is gone, or the per-connection cap
        was reached.  A new connection resets the count in OnFrontConnected.
        """

        if self._relogin_generation != generation:
            self._relogin_generation = generation
            self._relogin_failures = 0
        self._relogin_failures += 1
        if (
            retryable is not True
            or self.login_retry_enabled is not True
            or type(generation) is not int
            or self._front_link_generation != generation
            or self._connection_generation != generation
            or self._api is None
            or self._spi is None
        ):
            return None
        delay = relogin_delay(self._relogin_failures)
        if delay is None:
            return None
        self._cancel_relogin_locked()
        token = object()
        timer = self._relogin_timer_factory(
            delay, self._relogin_due, args=(token, generation, self._api, self._spi)
        )
        timer.daemon = True
        self._relogin_timer = timer
        self._relogin_token = token
        timer.start()
        return delay

    def _cancel_relogin_locked(self) -> None:
        timer = self._relogin_timer
        self._relogin_timer = None
        self._relogin_token = None
        if timer is not None:
            timer.cancel()

    def _relogin_due(self, token: object, generation: int, api: Any, spi: Any) -> None:
        """Timer callback: resend the login if the same link is still waiting."""

        with self._gateway_md_connection_change(), self._state_lock:
            if self._relogin_token is not token:
                return
            self._relogin_timer = None
            self._relogin_token = None
            if (
                self._api is not api
                or self._spi is not spi
                or self._front_link_generation != generation
                or self._connection_generation != generation
                or self._loggedin
                or self._login_request_pending
            ):
                return
            request_id = self._begin_md_login_request_locked(generation)
            if request_id is None:
                return
            # The link was never reported down (_front_link_generation), so a
            # refused submit's "not connected" mark is lifted for the resend.
            self._connected = True
            attempt = self._relogin_failures + 1
            field = self._md_login_field()
        _logger.info("CTP market-data login retry (generation=%s, attempt=%s)", generation, attempt)
        self._submit_md_login(api, spi, generation, request_id, field)

    @property
    def login_trading_day(self) -> str | None:
        """Trading day of the current login (``None`` while not logged in)."""

        with self._state_lock:
            return self._login_trading_day if self._loggedin else None

    def _reserve_start_generation(self) -> int:
        """Reserve one startup generation before creating the native API."""

        with self._gateway_md_connection_change(), self._state_lock:
            if self._pending_native_join_api_ids:
                raise RuntimeError("ctp_md_client_native_join_pending")
            if self._api is not None or self._starting_generation is not None:
                raise RuntimeError("ctp_md_client_already_started")
            self._cancel_relogin_locked()
            self._front_link_generation = None
            self._lifecycle_generation += 1
            generation = self._lifecycle_generation
            self._starting_generation = generation
            self._startup_cancel_event.clear()
            self._connected = False
            self._loggedin = False
            self._clear_active_md_identity_locked()
            self._login_request_id = None
            self._login_request_generation = None
            self._login_request_pending = False
            return generation

    def _clear_start_reservation(self, generation: int) -> None:
        with self._state_lock:
            if self._starting_generation == generation:
                self._starting_generation = None

    def _join_observer_for_api_locked(self, api: Any) -> bool:
        return _ctp_native_join_observer_policy(self._join_observer_policy_by_api_id, api)

    def _release_native_api_immediately(self, api: Any, spi: Any) -> bool:
        released = _release_ctp_native_api_immediately(
            api,
            spi,
            state_lock=self._state_lock,
            pending_api_ids=self._pending_native_join_api_ids,
        )
        if released or _ctp_native_api_release_confirmed(api):
            with self._state_lock:
                _clear_ctp_native_join_observer_policy(self._join_observer_policy_by_api_id, api)
        return released

    def _maybe_finish_deferred_native_release_locked(self) -> None:
        pending = self._deferred_native_release
        if pending is None or self._deferred_native_release_scheduled:
            return
        api, _spi = pending
        if (
            self._startup_native_call_refs.get(id(api), 0) != 0
            or self._native_request_inflight_refs != 0
            or self._callback_inflight_refs != 0
        ):
            return
        if self._join_observer_for_api_locked(api):
            return
        self._deferred_native_release_scheduled = True
        cleanup = threading.Thread(
            target=self._finish_deferred_native_release,
            args=(api,),
            name="bt-api-ctp-md-no-join-release",
            daemon=True,
        )
        try:
            cleanup.start()
        except BaseException:
            # Keep the exact retained API/SPI and never fall back to Join.
            pass

    def _finish_deferred_native_release(self, api: Any) -> None:
        with self._state_lock:
            pending = self._deferred_native_release
            if pending is None or pending[0] is not api:
                return
            if (
                self._startup_native_call_refs.get(id(api), 0) != 0
                or self._native_request_inflight_refs != 0
                or self._callback_inflight_refs != 0
            ):
                self._deferred_native_release_scheduled = False
                return
            _api, spi = pending

        if _ctp_native_join_claimed(api):
            # Another lifecycle owner has claimed Join; this path never waits
            # for it or releases an API while it is claimed.
            return
        try:
            api.RegisterSpi(None)
        except BaseException:
            _poison_ctp_native_session_after_detach_failure(api, spi)
            return

        with self._state_lock:
            pending = self._deferred_native_release
            if pending is None or pending[0] is not api:
                return
            if (
                self._startup_native_call_refs.get(id(api), 0) != 0
                or self._native_request_inflight_refs != 0
                or self._callback_inflight_refs != 0
            ):
                self._deferred_native_release_scheduled = False
                return

        released = _release_retired_ctp_native_session_without_join(api)
        if released or _ctp_native_api_release_confirmed(api):
            with self._state_lock:
                pending = self._deferred_native_release
                if pending is not None and pending[0] is api:
                    self._deferred_native_release = None
                self._deferred_native_release_scheduled = False
                self._pending_native_join_api_ids.discard(id(api))
                _clear_ctp_native_join_observer_policy(self._join_observer_policy_by_api_id, api)

    def _invoke_native_request(self, api: Any, method: str, *args: Any) -> Any:
        with self._state_lock:
            if api is None:
                return _MD_NATIVE_REQUEST_NOT_STARTED
            join_observer = self._join_observer_for_api_locked(api)
            if join_observer:
                # Keep the default generation's historical direct native-call
                # path. Request leases are needed only when Release may race
                # an opt-in no-Join generation.
                track_request = False
            elif self._api is not api:
                return _MD_NATIVE_REQUEST_NOT_STARTED
            else:
                track_request = True
                self._native_request_inflight_refs += 1
        if not track_request:
            return getattr(api, method)(*args)
        try:
            return getattr(api, method)(*args)
        finally:
            with self._state_lock:
                self._native_request_inflight_refs = max(0, self._native_request_inflight_refs - 1)
                self._maybe_finish_deferred_native_release_locked()

    def _is_start_current_locked(self, api: Any, spi: Any, generation: int) -> bool:
        return (
            self._lifecycle_generation == generation
            and self._starting_generation == generation
            and self._api is api
            and self._spi is spi
            and not self._startup_cancel_event.is_set()
        )

    def _run_startup_call(
        self,
        api: Any,
        spi: Any,
        generation: int,
        callback: Callable[[], Any],
        *,
        starts_native_thread: bool = False,
    ) -> tuple[bool, bool]:
        """Run one native startup call outside the lifecycle lock.

        The generation check and in-flight reference are changed atomically,
        but vendor code runs unlocked so a synchronous callback can take the
        same lifecycle lock.  A concurrent stop records deferred cleanup and
        cancels all subsequent startup calls; the final reference performs
        that cleanup after the active native call returns.
        """
        with self._state_lock:
            if not self._is_start_current_locked(api, spi, generation):
                return False, False
            if starts_native_thread:
                # A re-entrant stop from Init() must treat the API as live
                # before the vendor is allowed to create its callback thread.
                self._native_init_started = True
                self._join_active = self._join_observer_for_api_locked(api)
            # stop() sets its event before it waits for this lock.  Repeat the
            # precondition immediately before entering native code so a stop
            # that arrived during the preceding bookkeeping cancels this step.
            if not self._is_start_current_locked(api, spi, generation):
                if starts_native_thread:
                    self._native_init_started = False
                    self._join_active = False
                return False, False
            api_id = id(api)
            self._startup_native_call_refs[api_id] = (
                self._startup_native_call_refs.get(api_id, 0) + 1
            )

        callback_error: BaseException | None = None
        try:
            callback()
        except BaseException as exc:
            callback_error = exc
            raise
        finally:
            deferred_cleanup = None
            with self._state_lock:
                ref_count = self._startup_native_call_refs.get(api_id, 0)
                if ref_count <= 1:
                    self._startup_native_call_refs.pop(api_id, None)
                    deferred_cleanup = self._deferred_startup_cleanups.pop(api_id, None)
                else:
                    self._startup_native_call_refs[api_id] = ref_count - 1
                active_after_call = self._is_start_current_locked(api, spi, generation)

            if deferred_cleanup is not None:
                try:
                    self._complete_deferred_startup_cleanup(*deferred_cleanup)
                except BaseException:
                    # Preserve the original startup exception.  The cleanup
                    # path has already retained/poisoned the native API where
                    # possible, so replacing the vendor exception would lose
                    # the failure that triggered the fail-closed path.
                    if callback_error is None:
                        raise
                    _logger.exception(
                        "CTP MD deferred startup cleanup failed while preserving startup error"
                    )

        return True, active_after_call

    def _complete_deferred_startup_cleanup(
        self, api: Any, spi: Any, native_may_be_live: bool, join_observer: bool
    ) -> None:
        """Finish stop cleanup after the last in-flight startup call returns."""

        if not native_may_be_live:
            if not join_observer:
                _retain_live_ctp_native_session(api, spi, None)
                with self._state_lock:
                    self._deferred_native_release = (api, spi)
                    self._maybe_finish_deferred_native_release_locked()
                return
            self._release_native_api_immediately(api, spi)
            return

        _retain_live_ctp_native_session(api, spi, None)
        if not join_observer:
            with self._state_lock:
                self._deferred_native_release = (api, spi)
                self._maybe_finish_deferred_native_release_locked()
            return
        detach_error: BaseException | None = None
        try:
            api.RegisterSpi(None)
        except BaseException as exc:
            detach_error = exc

        try:
            if _ctp_native_join_claimed(api):
                if _ctp_native_join_returned(api):
                    if _release_retired_ctp_native_session_after_join(api):
                        with self._state_lock:
                            self._pending_native_join_api_ids.discard(id(api))
            else:
                self._start_join_observer(api)
        except BaseException:
            if detach_error is None:
                raise
            _logger.exception(
                "CTP MD Join observer setup failed after deferred callback detach failure"
            )

        if detach_error is not None:
            raise detach_error

    def _abort_startup(
        self,
        api: Any,
        spi: Any,
        generation: int,
        *,
        native_init_may_be_live: bool = False,
    ) -> bool:
        """Clean up a failed startup only while this generation owns it."""

        release_now = False
        observe_join = False
        defer_no_join_release = False
        with self._gateway_md_connection_change(), self._state_lock:
            if not self._is_start_current_locked(api, spi, generation):
                return False
            native_live = native_init_may_be_live or self._native_init_started
            join_observer = self._join_observer_for_api_locked(api)
            if native_live:
                self._pending_native_join_api_ids.add(id(api))
                _retain_live_ctp_native_session(api, spi, self._thread if join_observer else None)
                if join_observer:
                    observe_join = True
                else:
                    self._deferred_native_release = (api, spi)
                    defer_no_join_release = True
            else:
                self._pending_native_join_api_ids.add(id(api))
                if join_observer:
                    release_now = True
                else:
                    _retain_live_ctp_native_session(api, spi, None)
                    self._deferred_native_release = (api, spi)
                    defer_no_join_release = True
            self._api = None
            self._spi = None
            self._thread = None
            self._join_active = False
            self._native_init_started = False
            self._starting_generation = None
            self._lifecycle_generation += 1
            self._connected = False
            self._loggedin = False
            self._clear_active_md_identity_locked()
            self._login_request_id = None
            self._login_request_generation = None
            self._login_request_pending = False
            self._front_link_generation = None
            self._cancel_relogin_locked()

        if observe_join:
            detach_error: BaseException | None = None
            try:
                api.RegisterSpi(None)
            except BaseException as exc:
                detach_error = exc
            try:
                self._start_join_observer(api)
            except BaseException:
                if detach_error is None:
                    raise
                _logger.exception("CTP MD Join observer setup failed after startup detach failure")
            if detach_error is not None:
                raise detach_error
        elif defer_no_join_release:
            with self._state_lock:
                self._maybe_finish_deferred_native_release_locked()
        elif release_now:
            self._release_native_api_immediately(api, spi)
        return True

    def _join_native_api(self, api: Any, *, _already_claimed: bool = False) -> None:
        if not _already_claimed and not _claim_ctp_native_join(api):
            return
        tracker = self._native_join_tracker
        tracker.begin()
        join_returned = False
        try:
            join_result = api.Join()
            join_returned = True
            tracker.returned(join_result)
            _mark_ctp_native_join_returned(api)
        except BaseException as exc:
            tracker.failed(exc)
            raise
        finally:
            if join_returned:
                with self._state_lock:
                    if self._api is api:
                        self._join_active = False
                        self._native_init_started = False
                    if self._thread is threading.current_thread():
                        self._thread = None
                retired_session_released = _release_retired_ctp_native_session_after_join(api)
                if retired_session_released:
                    with self._state_lock:
                        self._pending_native_join_api_ids.discard(id(api))
                        _clear_ctp_native_join_observer_policy(
                            self._join_observer_policy_by_api_id, api
                        )
                        pending = self._deferred_native_release
                        if pending is not None and pending[0] is api:
                            self._deferred_native_release = None
                            self._deferred_native_release_scheduled = False

    def wait_native_join(self, timeout: float) -> CtpNativeJoinWaitResult:
        """Wait at most ``timeout`` seconds for the latest native Join call.

        ``timeout`` must be finite and between zero and 60 seconds. The typed
        result reports whether Join returned or raised; a returned Join does
        not certify a successful ``Release`` or an empty process.
        """

        return self._native_join_tracker.wait(timeout)

    def _start_join_observer(self, api: Any) -> bool:
        """Start one Join observer for either the current or retired session."""

        with self._state_lock:
            if not self._join_observer_for_api_locked(api):
                return False

        thread = threading.Thread(
            target=self._join_native_api,
            args=(api,),
            kwargs={"_already_claimed": True},
            daemon=True,
        )
        with self._state_lock:
            if self._api is api:
                if self._thread is not None or not _claim_ctp_native_join(api):
                    return False
                self._thread = thread
                self._join_active = True
            elif not _set_retired_ctp_native_session_join_thread(api, thread):
                return False
        thread.start()
        return True

    def subscribe(self, instruments):
        """订阅合约列表（可在 start 前或后调用）"""
        with self._gateway_md_connection_change():
            with self._state_lock:
                self._pending_instruments = list(instruments)
                api = self._api if self._loggedin else None
                pending_instruments = list(self._pending_instruments)
            if api is not None:
                self._invoke_native_request(api, "SubscribeMarketData", pending_instruments)

    def subscribe_additional(self, instruments):
        """Add exact instruments without replacing reconnect subscriptions."""

        requested = list(instruments)
        if any(type(item) is not str or not item or item != item.strip() for item in requested):
            raise ValueError("invalid CTP market instrument")
        with self._gateway_md_connection_change():
            with self._state_lock:
                additions = [item for item in requested if item not in self._pending_instruments]
                api = self._api if self._loggedin else None
            if api is not None and additions:
                result = self._invoke_native_request(api, "SubscribeMarketData", additions)
                if result is _MD_NATIVE_REQUEST_NOT_STARTED:
                    return ()
                if type(result) is int and result != 0:
                    raise RuntimeError("ctp_md_subscribe_rejected")
            with self._state_lock:
                for item in additions:
                    if item not in self._pending_instruments:
                        self._pending_instruments.append(item)
            return tuple(additions)

    def unsubscribe(self, instruments):
        """Remove exact instruments from the native subscription set.

        The return value reports whether the native API accepted the request;
        it does not claim exchange-side delivery or quote freshness.
        """

        requested = list(instruments)
        if any(type(item) is not str or not item or item != item.strip() for item in requested):
            raise ValueError("invalid CTP market instrument")
        with self._gateway_md_connection_change():
            with self._state_lock:
                removals = [item for item in requested if item in self._pending_instruments]
                api = self._api if self._loggedin else None
            if api is not None and removals:
                native_unsubscribe = getattr(api, "UnSubscribeMarketData", None)
                if not callable(native_unsubscribe):
                    return False
                try:
                    result = self._invoke_native_request(api, "UnSubscribeMarketData", removals)
                except Exception:
                    return False
                if result is _MD_NATIVE_REQUEST_NOT_STARTED:
                    return False
                if type(result) is int and result != 0:
                    return False
            with self._state_lock:
                self._pending_instruments = [
                    item for item in self._pending_instruments if item not in removals
                ]
            return True

    def subscribe_batched(self, instruments, *, batch_size=100, interval_sec=0.1, should_stop=None):
        """分批订阅合约列表（可在 start 前或后调用）

        与 :meth:`subscribe` 的差异：

        - ``_pending_instruments`` 始终保存 **全量** 合约，因此断线重连后
          ``OnRspUserLogin`` 仍会重订阅全部合约，不会漏订；
        - 已登录时按 ``batch_size`` 分批提交，避免单次订阅过大；
        - 未登录时只记录待订阅全集，登录成功后统一订阅。

        Args:
            instruments: 合约代码列表
            batch_size: 每批订阅数量，必须 >= 1
            interval_sec: 批次之间的间隔秒数，0 表示不等待
            should_stop: 可选谓词，每批提交前调用；返回 True 时立即停止。
                供调用方在退出/关闭时中断一次长时间分批（例如重连后的全量
                重订阅），避免客户端已经 ``stop()`` 而本循环仍在调用原生接口。

        Returns:
            实际提交的批次数；未登录/无待订阅/被 ``should_stop`` 提前终止时为 0。
        """
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        pending = list(instruments)
        with self._gateway_md_connection_change():
            with self._state_lock:
                self._pending_instruments = pending
                api = self._api if self._loggedin else None
            if api is None or not pending:
                return 0
            submitted = 0
            for start in range(0, len(pending), batch_size):
                if should_stop is not None and should_stop():
                    return submitted
                result = self._invoke_native_request(
                    api, "SubscribeMarketData", pending[start : start + batch_size]
                )
                if result is _MD_NATIVE_REQUEST_NOT_STARTED:
                    return submitted
                submitted += 1
                if interval_sec > 0 and start + batch_size < len(pending):
                    time.sleep(interval_sec)
            return submitted

    def start(self, block=True, *, join_observer=True):
        """启动连接

        Args:
            block: True=阻塞直到断开, False=后台线程运行
            join_observer: False opts this generation out of the native Join
                observer; callback/request leases still govern Release.
        """
        if type(join_observer) is not bool:
            raise ValueError("join_observer must be an exact bool")
        if block and not join_observer:
            raise ValueError("join_observer=False cannot be combined with block=True")
        _check_native_module()
        generation = self._reserve_start_generation()
        try:
            flow = self._native_flow_dir()
            api = CThostFtdcMdApi.CreateFtdcMdApi(flow)
            _register_ctp_native_api(api)
            with self._state_lock:
                self._join_observer_policy_by_api_id[id(api)] = (api, join_observer)
        except BaseException:
            self._clear_start_reservation(generation)
            raise
        try:
            spi = self._create_md_spi(api)
        except BaseException:
            # SPI construction happens before publication and before Init.
            # The factory-created API is still this start generation's exact
            # uninitialized owner and must be released once, without Join.
            self._release_native_api_immediately(api, None)
            self._clear_start_reservation(generation)
            raise
        with self._gateway_md_connection_change(), self._state_lock:
            if (
                self._starting_generation != generation
                or self._lifecycle_generation != generation
                or self._startup_cancel_event.is_set()
            ):
                cancelled_before_registration = True
            else:
                cancelled_before_registration = False
                self._api = api
                self._spi = spi
                self._native_init_started = False
                self._join_active = False
                self._native_join_tracker = _CtpNativeJoinTracker()
        if cancelled_before_registration:
            self._release_native_api_immediately(api, spi)
            return

        init_invoked = False

        def init_native_api() -> None:
            nonlocal init_invoked
            init_invoked = True
            api.Init()

        try:
            invoked, active = self._run_startup_call(
                api, spi, generation, lambda: api.RegisterSpi(spi)
            )
            if not invoked or not active:
                self._abort_startup(api, spi, generation)
                return
            invoked, active = self._run_startup_call(
                api, spi, generation, lambda: api.RegisterFront(self._bound_front)
            )
            if not invoked or not active:
                self._abort_startup(api, spi, generation)
                return
            invoked, active = self._run_startup_call(
                api,
                spi,
                generation,
                init_native_api,
                starts_native_thread=True,
            )
            if not invoked:
                self._abort_startup(api, spi, generation)
                return
            if not active:
                # stop() detached this API while Init was running. The exact
                # generation's policy owns its already-scheduled cleanup.
                if join_observer:
                    self._start_join_observer(api)
                return
        except BaseException:
            # Init is a void vendor call. Preserve the exact generation's
            # selected cleanup policy when it raises after entry.
            try:
                handled = self._abort_startup(
                    api,
                    spi,
                    generation,
                    native_init_may_be_live=init_invoked,
                )
                if init_invoked and not handled:
                    # A concurrent stop may have set the cancellation fence
                    # while Init raised.  Attach the observer whether it
                    # already retained the session or is about to do so.
                    if join_observer:
                        self._start_join_observer(api)
            except BaseException:
                _logger.exception("CTP MD startup cleanup failed while preserving startup error")
            raise

        if block:
            with self._state_lock:
                current = self._is_start_current_locked(api, spi, generation)
            if not current:
                self._start_join_observer(api)
                return
            try:
                self._join_native_api(api)
            except KeyboardInterrupt:
                pass
            finally:
                self.stop()
            return

        if join_observer:
            self._start_join_observer(api)

    def _create_md_spi(self, api: Any) -> _MdSpi:
        return _MdSpi(self, api)

    @property
    def trusted_flow_binding(self):
        return flow_binding(self._trusted_flow)

    def _native_flow_dir(self) -> str:
        if self._trusted_flow is not None:
            return self._trusted_flow.native_path("md")
        return _flow_dir(f"md_{self._bound_broker_id}_{self._bound_user_id}")

    def wait_ready(self, timeout=15, *, should_stop: Callable[[], bool] | None = None):
        """等待登录就绪"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if should_stop is not None and should_stop():
                return False
            with self._state_lock:
                if self._loggedin:
                    return True
            remaining = max(0.0, deadline - time.monotonic())
            interval = _CTP_STOP_POLL_SECONDS if should_stop is not None else 0.2
            time.sleep(min(interval, remaining))
        if should_stop is not None and should_stop():
            return False
        with self._state_lock:
            return self._loggedin

    def _stop_native_session(self, *, expected_api: Any = _NO_EXPECTED_NATIVE_API) -> bool:
        """Stop a CTP market-data session without freeing a live SWIG director.

        An in-flight startup call is allowed to return before callback
        unregistration or Release. If Init may have started native threads,
        retain the API and director until the sole Join returns; the Join
        observer then releases the retained session.
        """

        # Set this before waiting for a native registration call's lock.  It
        # is the post-call fence that prevents RegisterFront/Init from running
        # when stop races RegisterSpi on another thread.
        defer_no_join_release = False
        with self._gateway_md_connection_change():
            if expected_api is _NO_EXPECTED_NATIVE_API:
                self._startup_cancel_event.set()
            with self._state_lock:
                api = self._api
                if expected_api is not _NO_EXPECTED_NATIVE_API and (
                    api is None or api is not expected_api
                ):
                    return False
                if expected_api is not _NO_EXPECTED_NATIVE_API:
                    self._startup_cancel_event.set()
                # A stop issued while CreateFtdc* is still running must cancel the
                # reserved generation before start() can register it.
                self._lifecycle_generation += 1
                self._starting_generation = None
                self._loggedin = False
                self._connected = False
                self._clear_active_md_identity_locked()
                self._login_request_id = None
                self._login_request_generation = None
                self._login_request_pending = False
                self._front_link_generation = None
                self._cancel_relogin_locked()
                spi = self._spi
                join_thread = self._thread
                native_may_be_live = self._native_init_started or self._join_active
                join_active = native_may_be_live and (
                    self._join_active or (join_thread is not None and join_thread.is_alive())
                )
                if api is None:
                    return False
                join_claimed = _ctp_native_join_claimed(api)
                join_observer = self._join_observer_for_api_locked(api)
                join_required = bool(join_active or join_claimed)
                self._last_stopped_native_api = api
                self._last_stopped_connection_generation = self._connection_generation
                self._last_stop_join_required = join_required
                self._last_stop_join_thread = join_thread
                self._last_stop_join_tracker = self._native_join_tracker
                if join_active or join_claimed:
                    self._pending_native_join_api_ids.add(id(api))
                    _retain_live_ctp_native_session(api, spi, join_thread)
                else:
                    self._pending_native_join_api_ids.add(id(api))
                self._api = None
                self._spi = None
                self._thread = None
                self._join_active = False
                self._native_init_started = False

                # A native startup call may still be inside vendor code.  Keep the
                # API/SPI alive and defer both callback detachment and Release
                # until that call returns; releasing concurrently with Init is
                # unsafe, and detaching concurrently with RegisterSpi can race the
                # vendor's own callback registration.
                startup_call_active = self._startup_native_call_refs.get(id(api), 0) > 0
            if startup_call_active:
                prior = self._deferred_startup_cleanups.get(id(api))
                self._deferred_startup_cleanups[id(api)] = (
                    api,
                    spi,
                    native_may_be_live or bool(prior and prior[2]),
                    join_observer and (prior[3] if prior is not None else True),
                )
                if native_may_be_live:
                    _retain_live_ctp_native_session(api, spi, join_thread)
            elif not join_observer:
                # No-Join generations are retained before detachment so an
                # exact once-only Release can be authorized after every
                # startup, request, and callback lease drains.
                _retain_live_ctp_native_session(api, spi, None)
                self._deferred_native_release = (api, spi)
                defer_no_join_release = True

        if startup_call_active:
            return True

        if defer_no_join_release:
            with self._state_lock:
                self._maybe_finish_deferred_native_release_locked()
            return True

        if join_active:
            # RegisterSpi(None) is the vendor's documented callback
            # registration API; retaining ``spi`` above also protects a
            # callback already in flight while the registration is changed.
            with suppress(Exception):
                api.RegisterSpi(None)
            return True

        if join_claimed:
            with suppress(Exception):
                api.RegisterSpi(None)
            if _ctp_native_join_returned(api):
                if _release_retired_ctp_native_session_after_join(api):
                    with self._state_lock:
                        self._pending_native_join_api_ids.discard(id(api))
                        _clear_ctp_native_join_observer_policy(
                            self._join_observer_policy_by_api_id, api
                        )
            return True

        self._release_native_api_immediately(api, spi)
        return True

    def stop(self):
        self._stop_native_session()

    def stop_and_wait(self, timeout: float = 2.0) -> CtpNativeStopReceipt:
        """Stop this market-data API and return a bounded lifecycle receipt."""

        return _make_ctp_native_stop_receipt(
            self,
            timeout,
            lock=self._state_lock,
            api_attribute="_api",
        )

    @property
    def is_ready(self):
        with self._state_lock:
            return self._connected and self._loggedin

    @property
    def connection_generation(self):
        with self._state_lock:
            return self._connection_generation


def _one_shot_md_callback(callback):
    @wraps(callback)
    def guarded(self, *args, **kwargs):
        client = self._c
        client._enter_diagnostic_callback()
        try:
            return callback(self, *args, **kwargs)
        except Exception:
            client._fail_diagnostic("spi_callback_failed")
            return None
        finally:
            client._leave_diagnostic_callback()

    return guarded


class _OneShotMdDiagnosticSpi(_MdSpi):
    """One front connection, one exact zero-ID login, one acknowledged tick."""

    def _fail(self, reason, disposition=MdLoginCallbackDisposition.TERMINAL):
        callback = self._c._fail_diagnostic(reason, disposition)
        self._c._deliver_diagnostic_callback(callback, _MdLoginError(-1, reason))

    @_one_shot_md_callback
    def OnFrontConnected(self):
        with self._c._state_lock:
            if self._c._diagnostic_terminal or not self._is_current_locked():
                return
            if self._c._diagnostic_front_seen:
                duplicate = True
            else:
                duplicate = False
                self._c._diagnostic_front_seen = True
                self._c._connection_generation += 1
                self._c._connected = True
                self._c._loggedin = False
                self._c._clear_active_md_identity_locked()
                self._c._reset_md_login_diagnostic_locked()
                self._c._login_request_id = 0
                self._c._login_request_generation = self._c._connection_generation
                self._c._login_request_pending = True
                self._c._diagnostic_login_submitted = True
                field = CThostFtdcReqUserLoginField()
                field.BrokerID = self._c._bound_broker_id
                field.UserID = self._c._bound_user_id
                field.Password = self._c.password
                api = self._native_api
        if duplicate:
            self._fail("duplicate_front_connected", MdLoginCallbackDisposition.GENERATION_MISMATCH)
        elif api is None:
            self._fail("login_api_missing")
        else:
            self._c._submit_diagnostic_request(
                api, self, lambda: api.ReqUserLogin(field, 0), "login"
            )

    @_one_shot_md_callback
    def OnFrontDisconnected(self, nReason):
        with self._c._state_lock:
            if self._c._diagnostic_terminal or not self._is_current_locked():
                return
            callback = self._c.on_disconnect
            self._c._terminalize_diagnostic_locked("front_disconnected")
        self._c._schedule_diagnostic_stop()
        self._c._deliver_diagnostic_callback(callback, nReason)

    @_one_shot_md_callback
    def OnRspUserLogin(self, pRspUserLogin, pRspInfo, nRequestID, bIsLast):
        failure = None
        callback = None
        with self._c._state_lock:
            if self._c._diagnostic_terminal:
                return
            self._c._login_callback_count += 1
            self._c._login_callback_request_id_relation = MdLoginRequestIdRelation.NOT_OBSERVED
            self._c._login_callback_response_error_status = MdLoginResponseErrorStatus.NOT_OBSERVED
            self._c._login_callback_broker_id_shape = MdLoginBrokerIdShape.NOT_OBSERVED
            self._c._login_callback_user_id_shape = MdLoginUserIdShape.NOT_OBSERVED
            self._c._login_callback_trading_day_shape = MdLoginTradingDayShape.NOT_OBSERVED
            if not self._is_current_locked():
                self._c._login_callback_disposition = MdLoginCallbackDisposition.STALE_SPI
                return
            if (
                self._c._diagnostic_login_completed
                or not self._c._connected
                or not self._c._diagnostic_login_submitted
                or not self._c._login_request_pending
                or self._c._login_request_generation != self._c._connection_generation
            ):
                failure = (
                    "unexpected_login_callback",
                    MdLoginCallbackDisposition.GENERATION_MISMATCH,
                )
            elif type(nRequestID) is not int:
                self._c._login_callback_request_id_relation = MdLoginRequestIdRelation.INVALID
                failure = (
                    "login_request_id_type_invalid",
                    MdLoginCallbackDisposition.REQUEST_ID_TYPE_INVALID,
                )
            elif nRequestID != 0:
                self._c._login_callback_request_id_relation = (
                    MdLoginRequestIdRelation.LOWER
                    if nRequestID < 0
                    else MdLoginRequestIdRelation.HIGHER
                )
                failure = (
                    "login_request_id_mismatch",
                    MdLoginCallbackDisposition.REQUEST_ID_MISMATCH,
                )
            else:
                self._c._login_callback_request_id_relation = MdLoginRequestIdRelation.ZERO
                status, error_id = response_error_status(pRspInfo)
                self._c._login_callback_response_error_status = status
                if bIsLast is not True:
                    failure = ("login_response_nonterminal", MdLoginCallbackDisposition.NONTERMINAL)
                elif status is not MdLoginResponseErrorStatus.ZERO:
                    reason = (
                        "provider_login_rejected"
                        if error_id not in (None, 0)
                        else "login_response_invalid"
                    )
                    failure = (reason, MdLoginCallbackDisposition.PROVIDER_REJECTED)
                else:
                    broker, broker_readable = source_text(pRspUserLogin, "BrokerID")
                    user, user_readable = source_text(pRspUserLogin, "UserID")
                    day, day_readable = source_text(pRspUserLogin, "TradingDay")
                    if not self._is_current_locked() or self._c._diagnostic_terminal:
                        self._c._login_callback_disposition = MdLoginCallbackDisposition.STALE_SPI
                        return
                    if self._c._login_request_generation != self._c._connection_generation:
                        self._c._login_callback_disposition = (
                            MdLoginCallbackDisposition.GENERATION_MISMATCH
                        )
                        return
                    self._c._login_callback_broker_id_shape = identity_shape(
                        broker, broker_readable, self._c._bound_broker_id, MdLoginBrokerIdShape
                    )
                    self._c._login_callback_user_id_shape = identity_shape(
                        user, user_readable, self._c._bound_user_id, MdLoginUserIdShape
                    )
                    self._c._login_callback_trading_day_shape = trading_day_shape(day, day_readable)
                    if broker != self._c._bound_broker_id or not broker_readable:
                        failure = (
                            "broker_id_mismatch",
                            MdLoginCallbackDisposition.IDENTITY_REJECTED,
                        )
                    elif user != self._c._bound_user_id or not user_readable:
                        failure = ("user_id_mismatch", MdLoginCallbackDisposition.IDENTITY_REJECTED)
                    elif (
                        self._c._login_callback_trading_day_shape
                        is not MdLoginTradingDayShape.VALID
                    ):
                        failure = (
                            "trading_day_invalid",
                            MdLoginCallbackDisposition.IDENTITY_REJECTED,
                        )
                    else:
                        self._c._diagnostic_login_completed = True
                        self._c._login_request_pending = False
                        self._c._loggedin = True
                        self._c._login_callback_disposition = MdLoginCallbackDisposition.ACCEPTED
                        self._c._active_md_identity = MdIdentityObservation(
                            front=self._c._bound_front,
                            broker_id=broker,
                            user_id=user,
                            connection_generation=self._c._connection_generation,
                            request_id=0,
                            trading_day=day,
                            authenticated=True,
                        )
                        self._c._active_md_identity_api = self._native_api
                        self._c._active_md_identity_spi = self
                        callback = self._c.on_login
        if failure is not None:
            self._fail(*failure)
        else:
            self._c._deliver_diagnostic_callback(callback, pRspUserLogin)

    @_one_shot_md_callback
    def OnRspSubMarketData(self, pSpecificInstrument, pRspInfo, nRequestID, bIsLast):
        failure = None
        callback = None
        with self._c._state_lock:
            if self._c._diagnostic_terminal or not self._is_current_locked():
                return
            instrument, readable = source_text(pSpecificInstrument, "InstrumentID")
            status, _ = response_error_status(pRspInfo)
            if not self._c._loggedin or not self._c._diagnostic_subscription_submitted:
                failure = "unexpected_subscription_callback"
            elif self._c._diagnostic_subscription_acknowledged:
                failure = "duplicate_subscription_callback"
            elif (
                type(nRequestID) is not int
                or bIsLast is not True
                or status is not MdLoginResponseErrorStatus.ZERO
            ):
                failure = "subscription_response_invalid"
            elif not readable or instrument != self._c._diagnostic_subscription_instrument:
                failure = "subscription_instrument_mismatch"
            else:
                self._c._diagnostic_subscription_acknowledged = True
                callback = self._c.on_subscribe
        if failure is not None:
            self._fail(failure, MdLoginCallbackDisposition.PROVIDER_REJECTED)
        else:
            self._c._deliver_diagnostic_callback(callback, pSpecificInstrument, pRspInfo)

    @_one_shot_md_callback
    def OnRtnDepthMarketData(self, pDepthMarketData):
        failure = None
        callback = None
        with self._c._state_lock:
            if self._c._diagnostic_terminal or not self._is_current_locked():
                return
            instrument, readable = source_text(pDepthMarketData, "InstrumentID")
            if not self._c._diagnostic_subscription_acknowledged:
                failure = "tick_before_subscription_ack"
            elif not readable or instrument != self._c._diagnostic_subscription_instrument:
                failure = "tick_instrument_mismatch"
            else:
                self._c._diagnostic_first_tick_received = True
                callback = self._c.on_tick
                self._c._terminalize_diagnostic_locked("diagnostic_complete")
        if failure is not None:
            self._fail(failure, MdLoginCallbackDisposition.IDENTITY_REJECTED)
        else:
            self._c._schedule_diagnostic_stop()
            self._c._deliver_diagnostic_callback(callback, pDepthMarketData)

    @_one_shot_md_callback
    def OnRspError(self, pRspInfo, nRequestID, bIsLast):
        with self._c._state_lock:
            if self._c._diagnostic_terminal or not self._is_current_locked():
                return
        self._fail("unexpected_provider_error", MdLoginCallbackDisposition.PROVIDER_REJECTED)


class OneShotMdDiagnosticClient(MdClient):
    """Disposable MD probe; zero-ID login and at most one subscribed tick."""

    def __init__(self, front, broker_id, user_id, password):
        super().__init__(front, broker_id, user_id, password)
        self.auto_resubscribe_on_login = False
        self._diagnostic_submit_lock = threading.RLock()
        self._diagnostic_callback_local = threading.local()
        self._diagnostic_callbacks_idle = threading.Event()
        self._diagnostic_callbacks_idle.set()
        self._diagnostic_callbacks_active = 0
        self._diagnostic_submit_depth = 0
        self._diagnostic_terminal = False
        self._diagnostic_terminal_reason = None
        self._diagnostic_start_claimed = False
        self._diagnostic_front_seen = False
        self._diagnostic_login_submitted = False
        self._diagnostic_login_completed = False
        self._diagnostic_subscription_instrument = None
        self._diagnostic_subscription_submitted = False
        self._diagnostic_subscription_acknowledged = False
        self._diagnostic_first_tick_received = False
        self._diagnostic_stop_started = False
        self._diagnostic_stop_scheduled = False
        self._diagnostic_flow_directory = None

    def _create_md_spi(self, api: Any) -> _OneShotMdDiagnosticSpi:
        return _OneShotMdDiagnosticSpi(self, api)

    def _native_flow_dir(self) -> str:
        if self._diagnostic_flow_directory is None:
            self._diagnostic_flow_directory = tempfile.TemporaryDirectory(prefix="ctp-md-one-shot-")
        return self._diagnostic_flow_directory.name + os.sep

    def _terminalize_diagnostic_locked(
        self,
        reason: str,
        disposition: MdLoginCallbackDisposition = MdLoginCallbackDisposition.TERMINAL,
    ) -> None:
        if self._diagnostic_terminal:
            return
        self._diagnostic_terminal = True
        self._diagnostic_terminal_reason = reason
        self._connected = False
        self._loggedin = False
        self._clear_active_md_identity_locked()
        self._login_request_pending = False
        self._pending_instruments.clear()
        self._login_callback_disposition = disposition

    def _fail_diagnostic(
        self,
        reason: str,
        disposition: MdLoginCallbackDisposition = MdLoginCallbackDisposition.TERMINAL,
    ):
        with self._state_lock:
            if self._diagnostic_terminal:
                return None
            self._terminalize_diagnostic_locked(reason, disposition)
            callback = self.on_error
        self._schedule_diagnostic_stop()
        return callback

    def _deliver_diagnostic_callback(self, callback, *args) -> None:
        if callback is None:
            return
        try:
            callback(*args)
        except Exception:
            self._fail_diagnostic("callback_failed")

    def _enter_diagnostic_callback(self) -> None:
        self._diagnostic_callback_local.depth = (
            getattr(self._diagnostic_callback_local, "depth", 0) + 1
        )
        with self._state_lock:
            self._diagnostic_callbacks_active += 1
            self._diagnostic_callbacks_idle.clear()

    def _leave_diagnostic_callback(self) -> None:
        self._diagnostic_callback_local.depth = max(
            0, getattr(self._diagnostic_callback_local, "depth", 1) - 1
        )
        with self._state_lock:
            self._diagnostic_callbacks_active -= 1
            if self._diagnostic_callbacks_active == 0:
                self._diagnostic_callbacks_idle.set()

    def _schedule_diagnostic_stop(self) -> None:
        self._startup_cancel_event.set()
        with self._state_lock:
            if self._diagnostic_stop_scheduled or self._diagnostic_stop_started:
                return
            self._diagnostic_stop_scheduled = True

        def finish():
            self._diagnostic_callbacks_idle.wait()
            self.stop()

        threading.Thread(target=finish, name="ctp-md-diagnostic-stop", daemon=True).start()

    def _submit_diagnostic_request(self, api, spi, submit, name):
        with self._diagnostic_submit_lock:
            with self._state_lock:
                if (
                    self._diagnostic_terminal
                    or self._startup_cancel_event.is_set()
                    or self._api is not api
                    or self._spi is not spi
                ):
                    return None
                self._diagnostic_submit_depth += 1
            try:
                result = submit()
            except Exception:
                result = -1
            finally:
                with self._state_lock:
                    self._diagnostic_submit_depth -= 1
        if result is not None and (type(result) is not int or result != 0):
            reason = f"{name}_request_rejected"
            callback = self._fail_diagnostic(reason)
            self._deliver_diagnostic_callback(callback, _MdLoginError(-1, reason))
        return result

    @property
    def diagnostic_terminal(self) -> bool:
        with self._state_lock:
            return self._diagnostic_terminal

    @property
    def diagnostic_terminal_reason(self) -> str | None:
        with self._state_lock:
            return self._diagnostic_terminal_reason

    @property
    def diagnostic_callbacks_active(self) -> int:
        with self._state_lock:
            return self._diagnostic_callbacks_active

    @property
    def diagnostic_subscription_acknowledged(self) -> bool:
        with self._state_lock:
            return self._diagnostic_subscription_acknowledged

    @property
    def diagnostic_first_tick_received(self) -> bool:
        with self._state_lock:
            return self._diagnostic_first_tick_received

    def start(self, block: bool = False):
        with self._state_lock:
            if self._diagnostic_start_claimed or self._diagnostic_terminal:
                raise RuntimeError("ctp_md_diagnostic_client_single_use")
            self._diagnostic_start_claimed = True
        try:
            return super().start(block=block)
        except Exception:
            self._fail_diagnostic("startup_failed")
            raise

    def subscribe(self, instruments):
        requested = [instruments] if isinstance(instruments, str) else list(instruments)
        if (
            len(requested) != 1
            or type(requested[0]) is not str
            or not requested[0]
            or not requested[0].isascii()
            or requested[0] != requested[0].strip()
            or "\x00" in requested[0]
        ):
            raise ValueError("ctp_md_diagnostic_requires_one_ascii_instrument")
        instrument = requested[0]
        with self._state_lock:
            if self._diagnostic_terminal:
                raise RuntimeError("ctp_md_diagnostic_terminal")
            if not self._loggedin or not self._connected or self._api is None:
                raise RuntimeError("ctp_md_diagnostic_login_not_ready")
            if self._diagnostic_subscription_submitted:
                duplicate = True
                self._terminalize_diagnostic_locked("duplicate_subscription_request")
            else:
                duplicate = False
                self._diagnostic_subscription_submitted = True
                self._diagnostic_subscription_instrument = instrument
                api, spi = self._api, self._spi
        if duplicate:
            self._schedule_diagnostic_stop()
            raise RuntimeError("ctp_md_diagnostic_single_subscription")
        return self._submit_diagnostic_request(
            api, spi, lambda: api.SubscribeMarketData([instrument]), "subscription"
        )

    def subscribe_batched(self, *args, **kwargs):
        raise RuntimeError("ctp_md_diagnostic_single_subscription_only")

    def stop(self):
        self._startup_cancel_event.set()
        with self._state_lock:
            self._terminalize_diagnostic_locked("client_stopped")
            if self._diagnostic_stop_started:
                return None
            if self._diagnostic_callbacks_active or self._diagnostic_submit_depth:
                defer = True
            else:
                defer = False
                self._diagnostic_stop_started = True
        if defer:
            self._schedule_diagnostic_stop()
            return None
        with self._diagnostic_submit_lock:
            return super().stop()

    def stop_and_wait(self, timeout: float = 2.0) -> CtpNativeStopReceipt:
        self.stop()
        if getattr(self._diagnostic_callback_local, "depth", 0):
            return CtpNativeStopReceipt(self.connection_generation, True, False, False, True, True)
        if not self._diagnostic_callbacks_idle.wait(timeout):
            return CtpNativeStopReceipt(self.connection_generation, True, False, False, True, True)
        return super().stop_and_wait(timeout)


# ===========================================================================
#  TraderClient - 交易客户端
# ===========================================================================


def _error_capture_scoped(callback):
    """Finish captured error leases even if later handler work fails."""

    @wraps(callback)
    def scoped(owner, *args, **kwargs):
        client = owner._c if isinstance(owner, _TraderSpi) else owner
        with client._error_capture_scope():
            return callback(owner, *args, **kwargs)

    return scoped


def _direct_login_capture_scoped(callback):
    """Track direct login capture until the original callback actually returns."""

    @wraps(callback)
    def scoped(spi, *args, **kwargs):
        with spi._c._direct_login_capture_scope():
            return callback(spi, *args, **kwargs)

    return scoped


def _fence_trader_spi_callback(callback):
    is_trade_return = callback.__name__ == "OnRtnTrade"
    return_callbacks = {
        "OnRtnOrder": ("order", ("pOrder",)),
        "OnRtnTrade": ("trade", ("pTrade",)),
        "OnRspOrderInsert": (
            "insert_response",
            ("pInputOrder", "pRspInfo", "nRequestID", "bIsLast"),
        ),
        "OnErrRtnOrderInsert": ("insert_error", ("pInputOrder", "pRspInfo")),
        "OnRspOrderAction": (
            "action_response",
            ("pInputOrderAction", "pRspInfo", "nRequestID", "bIsLast"),
        ),
        "OnErrRtnOrderAction": ("action_error", ("pOrderAction", "pRspInfo")),
    }
    return_spec = return_callbacks.get(callback.__name__)
    return_kind = return_spec[0] if return_spec else None

    @wraps(callback)
    def guarded(self, *args, **kwargs):
        client = self._c
        with client._query_state_lock:
            client._callback_inflight_refs += 1
            current = self._is_current_locked()
            trade_scope = client._trade_callback_scope_locked() if current and return_kind else None
            if return_kind and client._gateway_return_buffer is not None:
                names = return_spec[1]
                try:
                    if (
                        len(args) > len(names)
                        or any(name not in names for name in kwargs)
                        or any(name in kwargs for name in names[: len(args)])
                    ):
                        raise ValueError("callback_arguments")
                    normalized = args + tuple(kwargs[name] for name in names[len(args) :])
                except (KeyError, ValueError):
                    client._gateway_return_buffer._mark_gap("source_failure")
                else:
                    client._capture_gateway_return_locked(
                        self, return_kind, normalized, trade_scope, current
                    )
        callback_state = client._native_callback_thread_state
        previous_depth = getattr(callback_state, "depth", 0)
        if current:
            callback_state.depth = previous_depth + 1
        try:
            if not current:
                return None
            # Callback bodies take the state lock only while mutating SDK
            # state. User callbacks may synchronously start a typed query.
            if is_trade_return:
                kwargs["_callback_scope"] = trade_scope
            return callback(self, *args, **kwargs)
        finally:
            if current:
                callback_state.depth = previous_depth
            with client._query_state_lock:
                client._callback_inflight_refs = max(0, client._callback_inflight_refs - 1)
                client._maybe_finish_deferred_native_release_locked()

    if return_kind not in ("order", "trade"):
        return guarded

    @wraps(callback)
    def admission_guarded(self, *args, **kwargs):
        client = self._c
        stack = getattr(client._order_trade_spi_admission_local, "stack", None)
        if (
            stack
            and stack[-1].outer_unclaimed
            and stack[-1].spi is self
            and stack[-1].kind == return_kind
        ):
            stack[-1].outer_unclaimed = False
            return guarded(self, *args, **kwargs)
        with client._order_trade_spi_admission_scope(self, return_kind, args, kwargs):
            return guarded(self, *args, **kwargs)

    return admission_guarded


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


class _TraderSpi(CThostFtdcTraderSpi):
    def __init__(self, client, native_api=None):
        super().__init__()
        self._c = client
        self._native_api = native_api
        self._native_spi_source_id = uuid.uuid4().hex
        self._native_api_generation: int | None = None
        self._native_client_epoch: str | None = None
        self._native_api_source_id: str | None = None
        self._callback_source_tags: Any = None

    def _is_current_locked(self) -> bool:
        if self._native_api is None:
            # Offline unit tests construct an unbound SPI directly.
            return True
        return self._c._spi is self and self._c._api is self._native_api

    def _is_current(self) -> bool:
        with self._c._query_state_lock:
            return self._is_current_locked()

    @_fence_trader_spi_callback
    def OnFrontConnected(self):
        with self._c._gateway_td_connection_change(), self._c._query_state_lock:
            if not self._is_current_locked():
                return
            self._c._on_front_connected()
            field, request_id, generation = self._c._begin_authenticate_locked()
            api = self._c._api
        _logger.info("CTP trader front connected (generation=%s)", generation)
        self._c._submit_authenticate(api, generation, request_id, field)

    @_fence_trader_spi_callback
    def OnFrontDisconnected(self, nReason):
        with self._c._gateway_td_connection_change(), self._c._query_state_lock:
            if not self._is_current_locked():
                return
            self._c._on_front_disconnected(nReason)

    @_fence_trader_spi_callback
    @_error_capture_scoped
    def OnRspAuthenticate(self, pRspAuthenticateField, pRspInfo, nRequestID, bIsLast):
        error_callback = None
        login_submission = None
        auth_failed = False
        with self._c._gateway_td_connection_change(), self._c._query_state_lock:
            accepted = (
                self._is_current_locked()
                and self._c._authentication_state == "authenticating"
                and self._c._authentication_request_id == int(nRequestID)
                and self._c._authentication_connection_generation == self._c._connection_generation
            )
            if not accepted:
                self._c._authentication_late_callback_count += 1
                return
            if _native_callback_flag(bIsLast) is not True:
                return
            self._c._authentication_request_id = None
            self._c._authentication_connection_generation = None
            error_id, _ = _rsp_error(pRspInfo)
            generation = self._c._connection_generation
            retry_in = None
            if error_id not in (None, 0):
                self._c._authentication_state = "failed"
                self._c._login_identity_observation = None
                self._c._trading_day = ""
                self._c._last_session_error = _snapshot_ctp_field(pRspInfo)
                error_callback = self._c._capture_error_callback_locked(pRspInfo, self._c.on_error)
                auth_failed = True
                # Only "not ready" codes; a client-authentication refusal
                # (63, 4060, ...) is never repeated on the same link.
                retry_in = self._c._schedule_session_retry_locked(
                    generation, transient_provider_refusal(error_id), "authenticate"
                )
            else:
                self._c._authentication_state = "authenticated"
                self._c._login_identity_observation = None
                self._c._trading_day = ""
                field, request_id, generation = self._c._begin_user_login_locked()
                login_submission = (self._c._api, field, request_id, generation)
        if auth_failed:
            _logger.warning(
                "CTP trader authentication failed (generation=%s, error_id=%s, "
                "error_msg=[redacted], retry_in=%s)",
                generation,
                error_id,
                retry_in,
            )
            if error_callback is not None:
                error_callback(pRspInfo)
            return
        if login_submission is None:
            return
        api, field, request_id, generation = login_submission
        self._c._submit_user_login(api, generation, request_id, field)

    @_fence_trader_spi_callback
    @_error_capture_scoped
    @_direct_login_capture_scoped
    def OnRspUserLogin(self, pRspUserLogin, pRspInfo, nRequestID, bIsLast):
        login_callback = None
        error_callback = None
        error_info = pRspInfo
        login_logged = None
        with self._c._gateway_td_connection_change(), self._c._query_state_lock:
            try:
                request_id = int(nRequestID)
            except (TypeError, ValueError, OverflowError):
                request_id = -1
            accepted = (
                self._is_current_locked()
                and self._c._login_state == "logging_in"
                and self._c._login_request_id == request_id
                and self._c._login_connection_generation == self._c._connection_generation
            )
            if not accepted:
                self._c._login_late_callback_count += 1
                return
            if _native_callback_flag(bIsLast) is not True:
                return
            generation = self._c._connection_generation
            self._c._login_request_id = None
            self._c._login_connection_generation = None
            error_id, _ = _rsp_error(pRspInfo)
            broker_id = _native_text_field(pRspUserLogin, "BrokerID").strip()
            user_id = _native_text_field(pRspUserLogin, "UserID").strip()
            trading_day = _native_text_field(pRspUserLogin, "TradingDay").strip()
            failure_reason = ""
            if error_id not in (None, 0):
                failure_reason = "provider_login_rejected"
            elif not broker_id or broker_id != self._c._bound_broker_id:
                failure_reason = "broker_id_mismatch"
            elif not user_id or user_id != self._c._bound_user_id:
                failure_reason = "user_id_mismatch"
            elif len(trading_day) != 8 or not trading_day.isascii() or not trading_day.isdigit():
                failure_reason = "trading_day_invalid"
            else:
                try:
                    datetime.strptime(trading_day, "%Y%m%d")
                except ValueError:
                    failure_reason = "trading_day_invalid"

            if not failure_reason:
                self._c._login_state = "logged_in"
                self._c._front_id = getattr(pRspUserLogin, "FrontID", 0)
                self._c._session_id = getattr(pRspUserLogin, "SessionID", 0)
                self._c._trading_day = trading_day
                # A new trading day at a re-login of the same broker/user is a
                # valid login: the day is adopted here and the switch is left to
                # the consumer (R-3).  Identity is still checked above.
                previous_day = self._c._last_login_trading_day
                self._c._last_login_trading_day = trading_day
                self._c._cancel_session_retry_locked()
                self._c._session_retry_failures = 0
                login_logged = (
                    "ok",
                    generation,
                    trading_day,
                    previous_day is not None and previous_day != trading_day,
                )
                # Tests may substitute ``time``; never let clock capture
                # break the login path.
                wall_ns = getattr(time, "time_ns", None)
                mono_ns = getattr(time, "monotonic_ns", None)
                self._c._login_local_received_ns = wall_ns() if callable(wall_ns) else None
                self._c._login_local_monotonic_ns = mono_ns() if callable(mono_ns) else None
                self._c._login_exchange_times = {
                    venue: _native_text_field(pRspUserLogin, f"{venue}Time").strip()
                    for venue in ("SHFE", "DCE", "CZCE", "FFEX", "INE", "GFEX")
                }
                self._c._login_identity_observation = _TraderLoginIdentityObservation(
                    _seal=_TRADER_LOGIN_IDENTITY_SEAL,
                    broker_id=broker_id,
                    user_id=user_id,
                    trading_day=trading_day,
                    connection_generation=generation,
                    request_id=request_id,
                )
                self._c._login_clock_observation = _TraderLoginClockObservation(
                    _seal=_TRADER_LOGIN_CLOCK_SEAL,
                    login=self._c._login_identity_observation,
                    exchange_times=tuple(sorted(self._c._login_exchange_times.items())),
                    local_received_ns=self._c._login_local_received_ns,
                    local_monotonic_ns=self._c._login_local_monotonic_ns,
                )
                with suppress(TypeError, ValueError):
                    self._c._max_order_ref = max(
                        self._c._max_order_ref,
                        int(getattr(pRspUserLogin, "MaxOrderRef", "") or 0),
                    )
                self._c._ready = False
                self._c._settlement_readback_verified = False
                self._c._settlement_proof_source = "none"
                self._c._settlement_proof_query_request_id = None
                # Settlement confirmation is a real terminal write.  Do not
                # synthesize an authorization from ``auto_settlement_confirm``
                # during login: an SDK-managed, explicit confirmation with its
                # opaque capability is required before this session can trade.
                # Keeping the logged-in session read-only remains sufficient
                # for account, position, instrument and quote discovery.
                self._c._settlement_state = "not_requested"
                if self._c._managed_login_capture_registration is None:
                    login_callback = self._c._capture_direct_login_locked(
                        self, pRspUserLogin, self._c.on_login
                    )
                else:
                    login_callback = self._c._capture_managed_login_locked(
                        self, pRspUserLogin, self._c.on_login
                    )
            else:
                self._c._login_state = "failed"
                self._c._login_identity_observation = None
                self._c._trading_day = ""
                self._c._ready = False
                self._c._last_session_error = {
                    "error": "login_identity_rejected",
                    "reason": failure_reason,
                }
                candidate = self._c.on_error
                error_callback = self._c._capture_error_callback_locked(error_info, candidate)
                if candidate is not None and error_id == 0:
                    error_info = _TraderLoginError(ErrorID=-1, ErrorMsg=failure_reason)
                    self._c._replace_current_error_capture_field_locked(error_info)
                # Retried on the same link only when the front is not ready:
                # a "not ready" venue code, an invalid trading day, or an empty
                # identity field.  A response naming another broker/user and
                # any credential refusal stay final (no lockout by repetition).
                if failure_reason == "provider_login_rejected":
                    retryable = transient_provider_refusal(error_id)
                elif failure_reason == "broker_id_mismatch":
                    retryable = not broker_id
                elif failure_reason == "user_id_mismatch":
                    retryable = not user_id
                else:
                    retryable = True
                retry_in = self._c._schedule_session_retry_locked(generation, retryable, "login")
                login_logged = (
                    "failed",
                    generation,
                    error_id,
                    failure_reason,
                    retryable,
                    retry_in,
                    self._c._session_retry_failures,
                )
        if login_logged is not None and login_logged[0] == "ok":
            _logger.info(
                "CTP trader login ok (generation=%s, trading_day=%s, trading_day_changed=%s)",
                *login_logged[1:],
            )
        elif login_logged is not None:
            _logger.log(
                logging.WARNING if should_log_refusal(max(login_logged[6], 1)) else logging.DEBUG,
                "CTP trader login failed (generation=%s, error_id=%s, error_msg=[redacted], "
                "reason=%s, retryable=%s, retry_in=%s, attempt=%s)",
                *login_logged[1:],
            )
        if login_callback is not None:
            ingress = self._c._callback_ingress
            if ingress is None:
                login_callback(pRspUserLogin)
                self._c._mark_direct_login_capture_delivered()
            else:
                if self._c._current_direct_login_capture_pending():
                    raise RuntimeError("ctp_direct_login_capture_ingress_changed")
                if self._c._managed_login_capture_registration is None:
                    with self._c._query_state_lock:
                        ingress.pending_login_callback = (login_callback, pRspUserLogin)
                else:
                    self._c._transfer_managed_login_capture(ingress, login_callback, pRspUserLogin)
        if error_callback is not None:
            error_callback(error_info)

    @staticmethod
    def _source_identity_text(value):
        """Keep only exact nonempty callback strings; never synthesize fields."""

        return value if type(value) is str and value else None

    @_fence_trader_spi_callback
    @_error_capture_scoped
    def OnRspSettlementInfoConfirm(self, pSettlementInfoConfirm, pRspInfo, nRequestID, bIsLast):
        error_callback = None
        with self._c._gateway_td_connection_change(), self._c._query_state_lock:
            if not self._is_current_locked():
                return
            if not self._c._accept_settlement_callback(nRequestID, pSettlementInfoConfirm):
                return
            self._c._settlement_observation_epoch += 1
            error_id, _ = _rsp_error(pRspInfo)
            if error_id in (None, 0):
                self._c._settlement_state = "confirmed"
                self._c._ready = False
                self._c._settlement_readback_verified = False
                self._c._settlement_proof_source = "direct_confirmation"
                self._c._settlement_proof_query_request_id = None
                self._c._revoke_execution_gate_locked(
                    "ctp_execution_gate_settlement_direct_confirmation_requires_readback"
                )
            else:
                self._c._settlement_state = "failed"
                self._c._ready = False
                self._c._settlement_readback_verified = False
                self._c._last_session_error = _snapshot_ctp_field(pRspInfo)
                error_callback = self._c._capture_error_callback_locked(pRspInfo, self._c.on_error)
            self._c._settlement_done.set()
        if error_callback is not None:
            error_callback(pRspInfo)

    @_fence_trader_spi_callback
    def OnRspQryTradingAccount(self, pTradingAccount, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("account", pTradingAccount, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRspQryInvestorPosition(self, pPos, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("positions", pPos, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRspQryOrder(self, pOrder, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("orders", pOrder, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRspQryTrade(self, pTrade, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("trades", pTrade, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRspQryProduct(self, pProduct, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("products", pProduct, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRspQryInstrument(self, pInstrument, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("instruments", pInstrument, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRspQryDepthMarketData(self, pDepthMarketData, pRspInfo, nRequestID, bIsLast):
        self._c._handle_query_callback(
            "depth_market_data", pDepthMarketData, pRspInfo, nRequestID, bIsLast
        )

    @_fence_trader_spi_callback
    def OnRspQryOptionInstrTradeCost(self, pOptionInstrTradeCost, pRspInfo, nRequestID, bIsLast):
        self._c._handle_query_callback(
            "option_trade_cost", pOptionInstrTradeCost, pRspInfo, nRequestID, bIsLast
        )

    @_fence_trader_spi_callback
    def OnRspQryOptionInstrCommRate(self, pOptionInstrCommRate, pRspInfo, nRequestID, bIsLast):
        self._c._handle_query_callback(
            "option_commission_rate",
            pOptionInstrCommRate,
            pRspInfo,
            nRequestID,
            bIsLast,
        )

    @_fence_trader_spi_callback
    def OnRspQryInstrumentMarginRate(self, pInstrumentMarginRate, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback(
            "margin_rate", pInstrumentMarginRate, pRspInfo, nRequestID, bIsLast
        )

    @_fence_trader_spi_callback
    def OnRspQryInstrumentCommissionRate(
        self, pInstrumentCommissionRate, pRspInfo, nRequestID, bIsLast
    ):
        if not self._is_current():
            return
        self._c._handle_query_callback(
            "commission_rate",
            pInstrumentCommissionRate,
            pRspInfo,
            nRequestID,
            bIsLast,
        )

    @_fence_trader_spi_callback
    def OnRspQrySettlementInfoConfirm(self, pSettlementInfoConfirm, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback(
            "settlement_confirmation",
            pSettlementInfoConfirm,
            pRspInfo,
            nRequestID,
            bIsLast,
        )

    @_fence_trader_spi_callback
    def OnRspQryInvestor(self, pInvestor, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("investor", pInvestor, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRspQryTradingCode(self, pTradingCode, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_callback("trading_code", pTradingCode, pRspInfo, nRequestID, bIsLast)

    @_fence_trader_spi_callback
    def OnRtnOrder(self, pOrder):
        admission = self._c._current_order_trade_spi_admission(self, "order", pOrder)
        if admission is None:
            self._c._handle_order_return(pOrder, origin_api=self._native_api, origin_spi=self)
        else:
            self._c._handle_order_return(
                pOrder, origin_api=self._native_api, origin_spi=self, _spi_admission=admission
            )

    @_fence_trader_spi_callback
    def OnRspOrderAction(self, pInputOrderAction, pRspInfo, nRequestID, bIsLast):
        self._c._handle_order_action_callback(
            source="OnRspOrderAction",
            field=pInputOrderAction,
            rsp_info=pRspInfo,
            request_id=nRequestID,
            is_last=bIsLast,
            origin_api=self._native_api,
            origin_spi=self,
        )

    @_fence_trader_spi_callback
    def OnErrRtnOrderAction(self, pOrderAction, pRspInfo):
        self._c._handle_order_action_callback(
            source="OnErrRtnOrderAction",
            field=pOrderAction,
            rsp_info=pRspInfo,
            request_id=None,
            is_last=None,
            origin_api=self._native_api,
            origin_spi=self,
        )

    @_fence_trader_spi_callback
    def OnRtnTrade(self, pTrade, *, _callback_scope):
        admission = self._c._current_order_trade_spi_admission(self, "trade", pTrade)
        if admission is None:
            self._c._push_trade_event(
                pTrade, origin_api=self._native_api, origin_spi=self, callback_scope=_callback_scope
            )
        else:
            self._c._push_trade_event(
                pTrade,
                origin_api=self._native_api,
                origin_spi=self,
                callback_scope=_callback_scope,
                _spi_admission=admission,
            )

    @_fence_trader_spi_callback
    def OnRtnInstrumentStatus(self, pInstrumentStatus):
        self._c._handle_instrument_status_return(
            pInstrumentStatus, origin_api=self._native_api, origin_spi=self
        )

    @_fence_trader_spi_callback
    def OnRspOrderInsert(self, pInputOrder, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_order_insert_response(
            pInputOrder,
            pRspInfo,
            nRequestID,
            bIsLast,
            origin_api=self._native_api,
            origin_spi=self,
        )
        self._c._push_error_event(
            event_type="order_insert_response",
            rsp_info=pRspInfo,
            field=pInputOrder,
            request_id=nRequestID,
        )

    @_fence_trader_spi_callback
    def OnErrRtnOrderInsert(self, pInputOrder, pRspInfo):
        if not self._is_current():
            return
        self._c._handle_order_insert_error(
            pInputOrder,
            pRspInfo,
            origin_api=self._native_api,
            origin_spi=self,
        )
        self._c._push_error_event(
            event_type="order_insert_error",
            rsp_info=pRspInfo,
            field=pInputOrder,
        )

    @_fence_trader_spi_callback
    def OnRspError(self, pRspInfo, nRequestID, bIsLast):
        if not self._is_current():
            return
        self._c._handle_query_error(pRspInfo, nRequestID, bIsLast)
        self._c._push_error_event(
            event_type="response_error",
            rsp_info=pRspInfo,
            request_id=nRequestID,
        )


def _dispatch_trader_spi_callback(
    spi: _TraderSpi,
    callback_name: str,
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
    original: Callable[..., Any],
) -> Any:
    """Class-level dispatcher shared by managed and ordinary Trader clients."""

    client = getattr(spi, "_c", None)
    if client is None:
        return None
    kind = {"OnRtnOrder": "order", "OnRtnTrade": "trade"}.get(callback_name)
    if kind is None:
        return client._dispatch_callback_ingress(spi, callback_name, args, kwargs, original)
    with client._order_trade_spi_admission_scope(spi, kind, args, kwargs, outer=True):
        return client._dispatch_callback_ingress(spi, callback_name, args, kwargs, original)


def _ctp_query_callback_name(request_type: str) -> str | None:
    """Map each SDK query accumulator kind to its one exact callback family."""

    return {
        "account": "OnRspQryTradingAccount",
        "positions": "OnRspQryInvestorPosition",
        "orders": "OnRspQryOrder",
        "trades": "OnRspQryTrade",
        "products": "OnRspQryProduct",
        "instruments": "OnRspQryInstrument",
        "depth_market_data": "OnRspQryDepthMarketData",
        "option_trade_cost": "OnRspQryOptionInstrTradeCost",
        "option_commission_rate": "OnRspQryOptionInstrCommRate",
        "margin_rate": "OnRspQryInstrumentMarginRate",
        "commission_rate": "OnRspQryInstrumentCommissionRate",
        "settlement_confirmation": "OnRspQrySettlementInfoConfirm",
        "investor": "OnRspQryInvestor",
        "trading_code": "OnRspQryTradingCode",
    }.get(request_type)


def _validate_explicit_ctp_front(front: Any) -> None:
    """Validate a configured TCP endpoint without attempting a network probe."""

    if type(front) is not str or not front or front != front.strip():
        raise ValueError("invalid configured CTP front")
    try:
        parsed = urlsplit(front)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid configured CTP front") from exc
    if (
        parsed.scheme != "tcp"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or port is None
        or not 1 <= port <= 65535
        or any(char.isspace() or ord(char) < 32 for char in front)
    ):
        raise ValueError("invalid configured CTP front")


# Keep an opt-in capture owner alive while its outcome remains uncertain.
# The only lock order is the owning Trader's query lock followed by this lock.
_ORDER_TRADE_CAPTURE_CUSTODY_LOCK = threading.Lock()
_ORDER_TRADE_CAPTURE_CUSTODY: set[Any] = set()


def _retain_order_trade_capture(registration: Any) -> None:
    with _ORDER_TRADE_CAPTURE_CUSTODY_LOCK:
        _ORDER_TRADE_CAPTURE_CUSTODY.add(registration)


def _release_order_trade_capture_if_complete(registration: Any) -> None:
    if (
        registration.sealed
        and not registration.conflict
        and not registration.pending
        and not registration.failed
    ):
        with _ORDER_TRADE_CAPTURE_CUSTODY_LOCK:
            _ORDER_TRADE_CAPTURE_CUSTODY.discard(registration)


@dataclass(frozen=True)
class _OrderTradeCaptureStatus:
    """Local capture observation, not a native producer-stop receipt."""

    sealed: bool
    captured: int
    completed: int
    pending: int
    failed: int
    conflict: bool

    @property
    def complete(self) -> bool:
        return self.sealed and not self.conflict and self.pending == 0 and self.failed == 0


@dataclass
class _OrderTradeSpiAdmission:
    registration: Any
    spi: Any
    native_api: Any
    kind: str
    callback: Any
    args: Any
    kwargs: Any
    field: Any
    generation: int
    native_generation: int
    transferred: bool = False
    outer_unclaimed: bool = False


class _OrderTradeCaptureRegistration:
    """Exact callbacks and retained, unresolved capture leases for one client."""

    def __init__(self, client: Any, order: Callable[..., Any], trade: Callable[..., Any]):
        self.client = client
        self.token = object()
        self.order = order
        self.trade = trade
        self.sealed = False
        self.conflict = False
        self.captured = 0
        self.completed = 0
        self.pending: dict[object, tuple[Any, Any]] = {}
        self.failed: dict[object, tuple[Any, Any]] = {}
        self.spi_admission_enabled = False
        self.spi_admission_pending: dict[object, _OrderTradeSpiAdmission] = {}
        self.spi_admission_failed: dict[object, _OrderTradeSpiAdmission] = {}


_ERROR_CAPTURE_CUSTODY_LOCK = threading.Lock()
_ERROR_CAPTURE_CUSTODY: set[Any] = set()


@dataclass(frozen=True)
class _ErrorCaptureStatus:
    """A local error-capture observation, not a producer-stop receipt."""

    sealed: bool
    captured: int
    completed: int
    pending: int
    failed: int
    conflict: bool

    @property
    def complete(self) -> bool:
        return self.sealed and not self.conflict and self.pending == 0 and self.failed == 0


class _ErrorCaptureRegistration:
    def __init__(self, client: Any, callback: Callable[..., Any]):
        self.client = client
        self.token = object()
        self.callback = callback
        self.sealed = False
        self.conflict = False
        self.captured = 0
        self.completed = 0
        self.pending: dict[object, tuple[Any, Any]] = {}
        self.failed: dict[object, tuple[Any, Any]] = {}


def _retain_error_capture(registration: Any) -> None:
    with _ERROR_CAPTURE_CUSTODY_LOCK:
        _ERROR_CAPTURE_CUSTODY.add(registration)


def _release_error_capture_if_complete(registration: Any) -> None:
    if (
        registration.sealed
        and not registration.conflict
        and not registration.pending
        and not registration.failed
    ):
        with _ERROR_CAPTURE_CUSTODY_LOCK:
            _ERROR_CAPTURE_CUSTODY.discard(registration)


_DIRECT_LOGIN_CAPTURE_CUSTODY_LOCK = threading.Lock()
_DIRECT_LOGIN_CAPTURE_CUSTODY: set[Any] = set()


@dataclass(frozen=True)
class _DirectLoginCaptureSource:
    client: Any
    spi: Any
    native_api: Any
    connection_generation: int
    native_api_generation: int
    login_observation: Any


@dataclass(frozen=True)
class _DirectLoginCaptureStatus:
    """Local callback capture only; not a native producer-stop receipt."""

    sealed: bool
    captured: int
    completed: int
    pending: int
    failed: int
    conflict: bool

    @property
    def complete(self) -> bool:
        return self.sealed and not self.conflict and self.pending == 0 and self.failed == 0


class _DirectLoginCaptureRegistration:
    def __init__(self, client: Any, callback: Callable[..., Any]):
        self.client = client
        self.token = object()
        self.callback = callback
        self.sealed = False
        self.conflict = False
        self.captured = 0
        self.completed = 0
        self.pending: dict[object, tuple[Any, Any, Any, bool]] = {}
        self.failed: dict[object, tuple[Any, Any, Any]] = {}


def _retain_direct_login_capture(registration: Any) -> None:
    with _DIRECT_LOGIN_CAPTURE_CUSTODY_LOCK:
        _DIRECT_LOGIN_CAPTURE_CUSTODY.add(registration)


def _release_direct_login_capture_if_complete(registration: Any) -> None:
    if (
        registration.sealed
        and not registration.conflict
        and not registration.pending
        and not registration.failed
    ):
        with _DIRECT_LOGIN_CAPTURE_CUSTODY_LOCK:
            _DIRECT_LOGIN_CAPTURE_CUSTODY.discard(registration)


_MANAGED_LOGIN_CAPTURE_CUSTODY_LOCK = threading.Lock()
_MANAGED_LOGIN_CAPTURE_CUSTODY: set[Any] = set()


@dataclass(frozen=True)
class _ManagedLoginCaptureSource:
    client: Any
    ingress: Any
    owner: Any
    owner_intent_id: str
    spi: Any
    native_api: Any
    connection_generation: int
    native_api_generation: int
    login_observation: Any
    source_tags: Any
    source_tag_values: Any


@dataclass(frozen=True)
class _ManagedLoginCaptureStatus:
    """Local managed callback capture only; not producer quiescence."""

    sealed: bool
    captured: int
    completed: int
    pending: int
    failed: int
    conflict: bool

    @property
    def complete(self) -> bool:
        return self.sealed and not self.conflict and self.pending == 0 and self.failed == 0


class _ManagedLoginCaptureRegistration:
    def __init__(self, client: Any, state: Any, callback: Callable[..., Any]):
        self.client = client
        self.state = state
        self.owner = state.owner_handle
        self.callback = callback
        self.token = object()
        self.sealed = False
        self.conflict = False
        self.captured = 0
        self.completed = 0
        self.pending: dict[object, tuple[Any, Any, Any, Any]] = {}
        self.failed: dict[object, tuple[Any, Any, Any]] = {}


def _retain_managed_login_capture(registration: Any) -> None:
    with _MANAGED_LOGIN_CAPTURE_CUSTODY_LOCK:
        _MANAGED_LOGIN_CAPTURE_CUSTODY.add(registration)


def _release_managed_login_capture_if_complete(registration: Any) -> None:
    if (
        registration.sealed
        and not registration.conflict
        and not registration.pending
        and not registration.failed
    ):
        with _MANAGED_LOGIN_CAPTURE_CUSTODY_LOCK:
            _MANAGED_LOGIN_CAPTURE_CUSTODY.discard(registration)


class TraderClient:
    """交易客户端封装

    Args:
        front: 交易前置地址
        broker_id: 经纪商代码
        user_id: 投资者代码
        password: 密码
        app_id: 客户端 AppID
        auth_code: 认证码
    """

    @property
    def trusted_flow_binding(self):
        return flow_binding(self._trusted_flow)

    def __init__(
        self,
        front,
        broker_id,
        user_id,
        password,
        app_id="simnow_client_test",
        auth_code="0000000000000000",
        auto_settlement_confirm=False,
        *,
        md_front: str | None = None,
        ctp_env_profile: str | None = None,
        trusted_flow_root=None,
        flow_account_scope=None,
    ):
        self._trusted_flow = trusted_flow(trusted_flow_root, flow_account_scope)
        if (md_front is None) != (ctp_env_profile is None):
            raise ValueError("explicit CTP front pair and profile must be supplied together")
        if ctp_env_profile is not None:
            if (
                type(ctp_env_profile) is not str
                or not ctp_env_profile
                or ctp_env_profile != ctp_env_profile.strip()
            ):
                raise ValueError("invalid CTP environment profile")
            _validate_explicit_ctp_front(front)
            _validate_explicit_ctp_front(md_front)
        # Keep the identity and TD front that created this client separate
        # from the historically public compatibility attributes below.  A
        # caller can mutate ``broker_id``/``user_id``/``front`` on a Python
        # object, but that must not retarget a session whose preflight proof
        # was bound to the original account and native front.
        self._bound_front = str(front or "").strip()
        self.__bound_md_front = md_front
        self.__bound_ctp_env_profile = ctp_env_profile
        self._bound_broker_id = str(broker_id or "").strip()
        self._bound_user_id = str(user_id or "").strip()
        self.front = front
        self.md_front = md_front
        self.broker_id = broker_id
        self.user_id = user_id
        self.password = password
        self.app_id = app_id
        self.auth_code = auth_code
        self.auto_settlement_confirm = bool(auto_settlement_confirm)
        self._account_fingerprint = hashlib.sha256(
            f"{self._bound_broker_id}:{self._bound_user_id}".encode()
        ).hexdigest()[:16]

        self.on_login = None  # callback(CThostFtdcRspUserLoginField)
        self.on_order = None  # callback(CThostFtdcOrderField)
        self.on_trade = None  # callback(CThostFtdcTradeField)
        self.on_error = None  # callback(CThostFtdcRspInfoField)

        self._connected = False
        # Selected TD callbacks and submit-refusal paths only; this is not a
        # complete session-source coverage capability.
        self._gateway_td_dispatch_coordinator = None
        self._ready = False
        self._authentication_state = "disconnected"
        self._login_state = "disconnected"
        self._settlement_state = "unknown"
        self._settlement_observation_epoch = 0
        self._trading_day = ""
        self._last_session_error: dict[str, Any] = {}
        self._connection_generation = 0
        self._req_id = 0
        self._front_id = 0
        self._session_id = 0
        self._api_view = _ManagedTraderApiView(self)
        self._native_api_generation = 0
        self._native_client_epoch: str | None = None
        self._native_api_source_id: str | None = None
        self._api = None
        self._session_native_api = None
        self._session_native_front: str | None = None
        # Retry a transient authentication/login refusal on the same
        # connection with bounded backoff (iteration 62, continuity-7).  Off by
        # default; the CTP request feed's own session turns it on.
        self.session_retry_enabled = False
        self._session_retry_timer: Any = None
        self._session_retry_token: object | None = None
        self._session_retry_binding: _TraderSessionRetryBinding | None = None
        self._session_retry_timer_factory: Callable[..., Any] = threading.Timer
        self._session_retry_generation: int | None = None
        self._session_retry_failures = 0
        self._last_login_trading_day: str | None = None
        self._spi = None
        self._thread = None
        self._join_active = False
        self._native_init_started = False
        self._native_join_tracker = _CtpNativeJoinTracker()
        self._pending_native_join_api_ids: set[int] = set()
        self._last_stopped_native_api = None
        self._last_stopped_connection_generation = 0
        self._last_stop_join_required = False
        self._last_stop_join_thread: threading.Thread | None = None
        self._last_stop_join_tracker: _CtpNativeJoinTracker | None = None
        self._startup_api_attempt_id: str | None = None
        self._startup_api_phase: Literal[
            "preflight_no_owner", "factory_uncertain", "api_created"
        ] = "preflight_no_owner"
        self._startup_native_api: Any | None = None
        self._startup_api_client_binding = object()
        self._startup_base_connection_generation = 0
        self._lifecycle_generation = 0
        self._starting_generation: int | None = None
        self._startup_cancel_event = threading.Event()
        self._settlement_done = threading.Event()
        self._settlement_request_id: int | None = None
        self._settlement_connection_generation: int | None = None
        self._settlement_account_fingerprint: str | None = None
        self._settlement_trading_day: str | None = None
        self._settlement_late_callback_count = 0
        self._settlement_proof_source = "none"
        self._settlement_proof_query_request_id: int | None = None
        self._settlement_readback_verified = False
        self._authentication_request_id: int | None = None
        self._authentication_connection_generation: int | None = None
        self._authentication_late_callback_count = 0
        self._login_request_id: int | None = None
        self._login_connection_generation: int | None = None
        self._login_late_callback_count = 0
        self._login_identity_observation: _TraderLoginIdentityObservation | None = None
        self._query_done = threading.Event()
        self._last_account = None
        self._last_positions = []
        self._last_orders = []
        self._last_instrument = None
        self._last_margin_rate = None
        self._last_commission_rate = None
        self._query_lock = threading.Lock()
        self._query_state_lock = threading.RLock()
        self._order_trade_capture_registration: _OrderTradeCaptureRegistration | None = None
        self._order_trade_spi_admission_local = threading.local()
        self._legacy_order_callback_inflight = 0
        self._error_capture_registration: _ErrorCaptureRegistration | None = None
        self._legacy_error_callback_inflight = 0
        self._error_capture_local = threading.local()
        self._direct_login_capture_registration: _DirectLoginCaptureRegistration | None = None
        self._direct_login_capture_local = threading.local()
        self._managed_login_capture_registration: _ManagedLoginCaptureRegistration | None = None
        self._managed_login_capture_local = threading.local()
        self._gateway_return_buffer = None
        self._gateway_return_environment = None
        self._query_history: dict[int, _QueryAccumulator] = {}
        self._async_instrument_queries: dict[CtpInstrumentQueryHandle, _AsyncInstrumentQuery] = {}
        self._nonblocking_queries: dict[CtpQueryHandle, _NonblockingQuery] = {}
        # The vendor keeps one outstanding ReqQry* per session until its
        # terminal packet, even after a local timeout sealed the accumulator.
        # ``(request_id, request_type, connection_generation)`` or ``None``.
        self._query_native_inflight: tuple[int, str, int] | None = None
        self._order_action_history: dict[tuple[int, str], CtpOrderActionEvidence] = {}
        self._order_insert_history: dict[tuple[int, str], CtpOrderInsertEvidence] = {}
        self._order_insert_identities: dict[tuple[int, str], _OrderInsertIdentity] = {}
        self._order_insert_late_callback_count = 0
        self._order_action_identities: dict[tuple[int, str], _OrderActionIdentity] = {}
        self._managed_cancel_actions_seen: set[str] = set()
        self._order_action_late_callback_count = 0
        # Every typed query source and session scope from this client share an
        # opaque issuer.  Equal account strings from a different object or a
        # hand-built mapping can therefore never certify the same query.
        self._query_evidence_issuer = object()
        self._orphan_query_callbacks: list[dict[str, Any]] = []
        self._request_counts: dict[str, int] = empty_ctp_request_counts()
        self._execution_gate_capability: object | None = None
        self._execution_gate_proof: dict[str, Any] | None = None
        self._execution_gate_proof_sha256: str | None = None
        self._execution_gate_environment_profile: str | None = None
        self._execution_gate_strategy_identity_sha256: str | None = None
        self._execution_gate_cycle_id: str | None = None
        self._execution_gate_revocation_reason: str | None = None
        self._execution_gate_native_api = None
        self._runtime_simnow_credential_binding: CtpRuntimeSimNowCredentialBinding | None = None
        # Records the frozen simulation profile admitted through
        # ``arm_execution_for_registered_sim``.  It is revalidated against the
        # bound TD front on every use, so a mutated or rebound client cannot
        # ride a stale admission.
        self._direct_sim_admission_profile: str | None = None
        # Iteration 62 (D62-01/02): the SDK decides write admission.  When it
        # admits writes for this session it records the bound TD front here;
        # ``_direct_sim_admission_is_current_locked`` accepts the
        # ``SDK_ADMITTED_PROFILE`` sentinel only while that front is still bound.
        self._sdk_admitted_front: str | None = None
        # Exchange clocks reported by the login response, with the local
        # receive instants, for SDK clock cross-checks (D62-21).
        self._login_exchange_times: dict[str, str] = {}
        self._login_local_received_ns: int | None = None
        self._login_local_monotonic_ns: int | None = None
        self._login_clock_observation: _TraderLoginClockObservation | None = None
        # Private/public flow resume type (THOST_TERT_*): 0 RESTART, 1 RESUME,
        # 2 QUICK.  Defaults keep the historical QUICK; direct hosts may ask
        # for RESTART (I62-01) before connecting.
        self.private_topic_resume_type = 2
        self.public_topic_resume_type = 2
        # Additional observers of native order/trade/error returns.  Each is
        # called on the SPI thread with ``(kind, snapshot)`` and must not block.
        self._execution_listeners: list[Any] = []
        # Iteration 67.06: read-only observers of the exact
        # OnRtnInstrumentStatus ingress payload.  They never see raw native
        # objects and are called after the callback record (when one exists)
        # was built; the direct provider feeds its neutral ledger from here.
        self._instrument_status_listeners: list[Any] = []
        self._instrument_status_provider_listeners: dict[int, tuple[Any, Any]] = {}
        self._instrument_status_source_sequence = 0
        self._instrument_status_source_id = uuid.uuid4().hex
        self._instrument_status_unavailable_scope = None
        # A settlement confirmation deliberately invalidates every arm proof
        # issued before it.  It is a terminal account write, so a subsequent
        # order arm must be based on a fresh preflight rather than a cached
        # public session snapshot.
        self._execution_preflight_epoch = 0
        self._last_query_submitted_at = 0.0
        try:
            self._query_interval = max(
                0.0, float(os.environ.get("BT_API_PY_CTP_QUERY_INTERVAL_SEC") or 1.05)
            )
        except ValueError:
            self._query_interval = 1.05
        self._max_order_ref = 0
        self._order_ref_lock = threading.Lock()
        self._order_events = queue.Queue()
        self._trade_events = queue.Queue()
        self._error_events = queue.Queue()
        self._callback_source_instance_id = uuid.uuid4().hex
        self._callback_source_sequence = 0
        self._native_callback_queue_generation = 0
        self._native_callback_events = queue.Queue()
        self._native_callback_event_condition = threading.Condition(self._query_state_lock)
        self._native_callback_consumer_lease: _NativeCallbackEventConsumerLease | None = None
        self._native_callback_legacy_waiters = 0
        self._native_callback_released_consumer_tokens = weakref.WeakSet()
        self._callback_ingress: _TraderCallbackIngressState | None = None
        self._managed_native_call_leases: dict[str, CtpManagedNativeCallLeaseV2] = {}
        self._managed_callback_thread_state = threading.local()
        self._join_observer_policy_by_api_id: dict[int, tuple[Any, bool]] = {}
        self._callback_ingress_deferred_cleanup: tuple[Any, Any, bool, bool, bool] | None = None
        self._callback_ingress_cleanup_scheduled = False
        self._native_stop_in_progress = False
        self._native_request_inflight_refs = 0
        self._callback_inflight_refs = 0
        self._native_callback_thread_state = threading.local()

    @property
    def _bound_md_front(self) -> str | None:
        return self.__bound_md_front

    @property
    def ctp_env_profile(self) -> str | None:
        return self.__bound_ctp_env_profile

    @property
    def _api(self) -> Any:
        return getattr(self, "_TraderClient__native_api", None)

    def _poison_callback_ingress_locked(
        self,
        reason_code: str,
        *,
        source_tags: tuple[str, str, str, str, int, int] | None = None,
    ) -> None:
        """Latch a one-way managed-source fence while the lifecycle lock is held."""

        state = getattr(self, "_callback_ingress", None)
        if state is None or state.poisoned:
            return
        allowed_reasons = {
            "owner_stop",
            "source_replaced",
            "disconnect",
            "lifecycle_transition",
            "source_gap",
            "queue_overflow",
            "unknown_source",
            "unsupported_financial",
            "capture_incomplete",
            "callback_handler_error",
            "append_failure",
            "append_commit_unknown",
            "native_call_ambiguous",
            "native_call_receipt_mismatch",
            "native_call_lease_failure",
            "source_identity_mismatch",
        }
        if reason_code not in allowed_reasons:
            reason_code = "source_gap"
        state.poisoned = True
        state.phase = "POISONED"
        state.poison_reason = reason_code
        state.active_session = None
        state.login_bind_pending = False
        managed_leases = getattr(self, "_managed_native_call_leases", {})
        for nonce, lease in tuple(managed_leases.items()):
            if state.command_lease is lease:
                managed_leases.pop(nonce, None)
                state.command_lease = None
                state.native_call_refs = max(0, state.native_call_refs - 1)
        if getattr(self, "_execution_gate_capability", None) is not None:
            self._revoke_execution_gate_locked(f"ctp_callback_ingress_{reason_code}")
        poison_sink = state.poison_sink
        if poison_sink is None:
            return
        source_tags = source_tags or state.current_source_tags
        try:
            receipt = poison_sink(
                state.owner_handle,
                reason_code,
                source_tags=source_tags,
                last_sequence=state.sequence,
            )
        except BaseException:
            # The durable owner intent is itself a permanent restart fence.
            # Keep this process poisoned when its additional poison write is
            # absent or ambiguous.
            return
        if not _is_callback_ingress_poison_receipt(receipt, state.owner_intent_id, state.sequence):
            state.poison_reason = "append_commit_unknown"

    @_api.setter
    def _api(self, value: Any) -> None:
        current = getattr(self, "_TraderClient__native_api", None)
        if current is value:
            return
        lock = getattr(self, "_query_state_lock", None)
        if lock is None:
            self.__native_api = value
            if current is not None and hasattr(self, "_login_identity_observation"):
                self._login_identity_observation = None
            self._native_api_generation = getattr(self, "_native_api_generation", 0) + 1
            self._native_callback_queue_generation = (
                getattr(self, "_native_callback_queue_generation", 0) + 1
            )
            self._native_client_epoch = uuid.uuid4().hex if value is not None else None
            self._native_api_source_id = uuid.uuid4().hex if value is not None else None
            return
        # Lifecycle paths already holding this lock perform invalidation at
        # their lock-free entry. A direct setter reached while the caller
        # already owns the lock remains an explicit coverage gap; invoking the
        # coordinator there would reverse the lock order.
        if (
            getattr(self, "_gateway_td_dispatch_coordinator", None) is not None
            and not lock._is_owned()
        ):
            with self._gateway_td_connection_change():
                self._replace_native_api_locked(value, current, lock)
            return
        self._replace_native_api_locked(value, current, lock)

    def _replace_native_api_locked(self, value: Any, current: Any, lock: Any) -> None:
        with lock:
            ingress = getattr(self, "_callback_ingress", None)
            if ingress is not None and current is not None and current is not value:
                self._poison_callback_ingress_locked(
                    "owner_stop" if value is None else "source_replaced"
                )
                if not getattr(self, "_native_stop_in_progress", False):
                    spi = getattr(self, "_spi", None)
                    join_thread = getattr(self, "_thread", None)
                    join_claimed = _ctp_native_join_claimed(current)
                    join_observer = _ctp_native_join_observer_policy(
                        self._join_observer_policy_by_api_id, current
                    )
                    join_required = bool(
                        getattr(self, "_join_active", False)
                        or join_claimed
                        or (join_thread is not None and join_thread.is_alive())
                    )
                    if join_required or not join_observer:
                        # A replacement can race an active Join just like
                        # stop(). Keep the exact old director alive in the
                        # retired-session registry until Join proves return;
                        # the deferred cleanup tuple only spans callback/Req
                        # reference drain and may be cleared earlier.
                        _retain_live_ctp_native_session(
                            current, spi, join_thread if join_required else None
                        )
                    self._callback_ingress_deferred_cleanup = (
                        current,
                        spi,
                        join_required,
                        join_claimed,
                        join_observer,
                    )
                    self._maybe_finish_deferred_native_release_locked()
            self._revoke_native_callback_event_consumer_locked(
                "ctp_native_callback_consumer_native_api_changed"
            )
            if getattr(self, "_execution_gate_capability", None) is not None:
                self._revoke_execution_gate_locked("ctp_execution_gate_native_api_changed")
            if hasattr(self, "_execution_preflight_epoch"):
                self._execution_preflight_epoch += 1
            self._session_native_api = None
            self._session_native_front = None
            if current is not None and hasattr(self, "_login_identity_observation"):
                self._login_identity_observation = None
            # Any callbacks from the previous SPI become stale immediately.
            self._spi = None
            self.__native_api = value
            self._native_api_generation = getattr(self, "_native_api_generation", 0) + 1
            self._native_callback_queue_generation = (
                getattr(self, "_native_callback_queue_generation", 0) + 1
            )
            self._native_client_epoch = uuid.uuid4().hex if value is not None else None
            self._native_api_source_id = uuid.uuid4().hex if value is not None else None
            condition = getattr(self, "_native_callback_event_condition", None)
            if condition is not None:
                condition.notify_all()

    def install_callback_ingress_sink(
        self,
        owner_handle: Any,
        append_sink: Any,
        session_binder: Callable[..., Any],
        command_binding_verifier: Callable[..., Any],
    ) -> None:
        """Install the fixed durable callback owner before any native start.

        The caller must first persist a one-shot Store owner intent. The SDK
        keeps the exact sink, binder, and verifier objects for this client;
        none can be replaced after installation.
        """

        owner_intent_id = getattr(owner_handle, "owner_intent_id", None)
        if (
            type(owner_intent_id) is not str
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", owner_intent_id, re.ASCII)
            is None
        ):
            raise CtpExecutionGateError("ctp_callback_ingress_owner_handle_invalid")
        if not callable(getattr(append_sink, "append", None)) or not callable(
            getattr(append_sink, "poison_ingress", None)
        ):
            raise CtpExecutionGateError("ctp_callback_ingress_sink_invalid")
        if not callable(session_binder) or not callable(command_binding_verifier):
            raise CtpExecutionGateError("ctp_callback_ingress_binding_invalid")

        with self._query_state_lock:
            if self._direct_login_capture_registration is not None:
                raise CtpExecutionGateError("ctp_callback_ingress_direct_login_capture_present")
            if self._callback_ingress is not None:
                raise CtpExecutionGateError("ctp_callback_ingress_already_installed")
            if (
                self._api is not None
                or self._starting_generation is not None
                or self._native_api_generation != 0
                or self._callback_source_sequence != 0
                or self._connected
                or self._login_identity_observation is not None
                or self._native_callback_consumer_lease is not None
                or self._native_callback_legacy_waiters != 0
                or not self._native_callback_events.empty()
                or not self._order_events.empty()
                or not self._trade_events.empty()
                or not self._error_events.empty()
                or self._pending_native_join_api_ids
                or self._query_history
            ):
                raise CtpExecutionGateError("ctp_callback_ingress_cutover_not_clean")

            state = _TraderCallbackIngressState(
                owner_handle=owner_handle,
                owner_intent_id=owner_intent_id,
                append_sink=append_sink,
                session_binder=session_binder,
                command_binding_verifier=command_binding_verifier,
                poison_sink=append_sink.poison_ingress,
            )
            # Install the same code-owned dispatcher on every generated SPI
            # method. The helper checks exact inventory equality and is
            # idempotent only for this dispatcher.
            from .callback_ingress import install_trader_spi_callback_dispatch

            install_trader_spi_callback_dispatch(_TraderSpi, _dispatch_trader_spi_callback)
            self._callback_ingress = state

    def bind_active_callback_session(self, owner_handle: Any) -> Any:
        """Bind the installed owner after this SDK accepts terminal login."""

        with self._query_state_lock:
            state = self._callback_ingress
            observation = self._login_identity_observation
            spi = self._spi
            api = self._api
            if (
                state is None
                or owner_handle is not state.owner_handle
                or state.owner_intent_id != getattr(owner_handle, "owner_intent_id", None)
                or state.poisoned
                or state.active_session is not None
                or state.phase != "LOGIN_BIND_PENDING"
                or not state.login_bind_pending
                or observation is None
                or observation._seal is not _TRADER_LOGIN_IDENTITY_SEAL
                or self._current_login_identity_locked() is not observation
                or spi is None
                or api is None
                or spi._native_api is not api
                or spi._native_api_source_id != self._native_api_source_id
                or spi._native_api_generation != self._native_api_generation
                or spi._native_client_epoch != self._native_client_epoch
                or self._session_native_api is not api
            ):
                self._poison_callback_ingress_locked("lifecycle_transition")
                raise CtpExecutionGateError("ctp_callback_ingress_login_binding_invalid")

            tags = spi._callback_source_tags
            tag_values = (
                getattr(tags, "source_instance_id", None),
                getattr(tags, "native_client_epoch", None),
                getattr(tags, "native_api_source_id", None),
                getattr(tags, "native_spi_source_id", None),
                getattr(tags, "native_api_generation", None),
                getattr(tags, "connection_generation", None),
            )
            if (
                tags is not state.current_source_tags_object
                or tag_values != state.current_source_tags
            ):
                self._poison_callback_ingress_locked("source_identity_mismatch")
                raise CtpExecutionGateError("ctp_callback_ingress_source_identity_mismatch")
            try:
                session = state.session_binder(
                    owner_handle,
                    observation=observation,
                    source_tags=tags,
                    high_watermark=state.sequence,
                )
            except BaseException as exc:
                self._poison_callback_ingress_locked("lifecycle_transition")
                raise CtpExecutionGateError("ctp_callback_ingress_session_bind_failed") from exc
            expected_tags = (
                tags.source_instance_id,
                tags.native_client_epoch,
                tags.native_api_source_id,
                tags.native_spi_source_id,
                tags.native_api_generation,
                tags.connection_generation,
            )
            session_identity_matches = (
                type(session).__name__ == "CtpCallbackSessionBindingV1"
                and type(getattr(session, "source_high_watermark", None)) is int
                and type(getattr(session, "source_connection_generation", None)) is int
                and type(getattr(session, "connection_generation", None)) is int
                and type(getattr(session, "native_api_generation", None)) is int
                and type(getattr(session, "dispatch_front_id", None)) is int
                and type(getattr(session, "dispatch_session_id", None)) is int
                and all(
                    type(getattr(session, name, None)) is str and bool(getattr(session, name, None))
                    for name in (
                        "owner_intent_id",
                        "account_key",
                        "scope_key",
                        "trading_day",
                        "session_generation_id",
                        "source_instance_id",
                        "native_client_epoch",
                        "native_api_source_id",
                        "native_spi_source_id",
                        "session_binding_sha256",
                    )
                )
                and getattr(session, "owner_intent_id", None) == state.owner_intent_id
                and getattr(session, "source_instance_id", None) == tags.source_instance_id
                and getattr(session, "native_client_epoch", None) == tags.native_client_epoch
                and getattr(session, "native_api_source_id", None) == tags.native_api_source_id
                and getattr(session, "native_spi_source_id", None) == tags.native_spi_source_id
                and getattr(session, "native_api_generation", None) == tags.native_api_generation
                and getattr(session, "connection_generation", None)
                == observation.connection_generation
                and getattr(session, "source_high_watermark", None) == state.sequence
                and getattr(session, "trading_day", None) == observation.trading_day
                and getattr(session, "dispatch_front_id", None) == self._front_id
                and getattr(session, "dispatch_session_id", None) == self._session_id
                and type(getattr(session, "session_binding_sha256", None)) is str
                and re.fullmatch(
                    r"[0-9a-f]{64}",
                    getattr(session, "session_binding_sha256", ""),
                    re.ASCII,
                )
                is not None
            )
            if not session_identity_matches:
                self._poison_callback_ingress_locked("lifecycle_transition")
                raise CtpExecutionGateError("ctp_callback_ingress_session_bind_unconfirmed")
            source_tags_tuple = expected_tags
            if (
                tuple(
                    getattr(session, name, None)
                    for name in (
                        "source_instance_id",
                        "native_client_epoch",
                        "native_api_source_id",
                        "native_spi_source_id",
                        "native_api_generation",
                        "source_connection_generation",
                    )
                )
                != source_tags_tuple
            ):
                self._poison_callback_ingress_locked("source_identity_mismatch")
                raise CtpExecutionGateError("ctp_callback_ingress_session_source_mismatch")
            state.active_session = session
            state.phase = "ACTIVE"
            state.login_bind_pending = False
            return session

    def _invoke_session_native_request(
        self,
        api: Any,
        method_name: str,
        *args: Any,
        request_submitter: Callable[[Any, tuple[Any, ...]], Any] | None = None,
        settlement_authorization: Any = None,
        simnow_write_authorization: _CtpRuntimeSimNowWriteAuthorization | None = None,
        direct_write_authorization: _CtpDirectNativeWriteAuthorization | None = None,
        deadline_monotonic: float | None = None,
        dispatch_outcome: _CtpNativeRequestDispatchOutcome | None = None,
        pre_dispatch: Callable[[], None] | None = None,
        query_session_binding: _AsyncInstrumentQuery | None = None,
    ) -> Any:
        """Invoke a pinned session Req with every SDK lock released.

        This internal lease is limited to authentication, login, and read-only
        queries. Managed order/action sends use their Store-issued one-shot
        `CtpManagedNativeCallLeaseV2` instead. Direct ReqOrderInsert/Action
        calls revalidate their typed session authorization under the final
        state-lock gate. A direct ReqOrderAction may also carry an absolute
        monotonic deadline; after SDK state-lock validation, it is checked
        immediately before entering the native method. The SDK lock is not
        held across native code. OS scheduling can still pause the thread
        between the final checks and method entry, and an entered native call
        cannot be interrupted.
        """

        if not method_name.startswith("Req"):
            raise CtpExecutionGateError("ctp_managed_native_request_kind_blocked")
        if deadline_monotonic is not None:
            if (
                method_name != "ReqOrderAction"
                or request_submitter is not None
                or pre_dispatch is not None
            ):
                raise CtpExecutionGateError("ctp_execution_gate_cancel_deadline_scope_mismatch")
            if (
                type(deadline_monotonic) is not float
                or not math.isfinite(deadline_monotonic)
                or deadline_monotonic < 0.0
            ):
                raise CtpExecutionGateError("ctp_execution_gate_cancel_deadline_invalid")
        if dispatch_outcome is not None and (
            type(dispatch_outcome) is not _CtpNativeRequestDispatchOutcome
            or method_name not in {"ReqOrderInsert", "ReqOrderAction"}
            or dispatch_outcome.native_call_started is not False
        ):
            raise CtpExecutionGateError("ctp_native_request_dispatch_outcome_scope_mismatch")
        with self._query_state_lock:
            state = self._callback_ingress
            if query_session_binding is not None and (
                method_name != "ReqQryInstrument"
                or type(query_session_binding) is not _AsyncInstrumentQuery
                or not self._async_instrument_session_current_locked(query_session_binding)
            ):
                raise CtpExecutionGateError("ctp_async_query_session_changed")
            if (
                query_session_binding is not None
                and time.monotonic() >= query_session_binding.deadline
            ):
                raise CtpExecutionGateError("ctp_async_query_deadline_expired")
            if api is None or self._api is not api or (state is not None and self._spi is None):
                if state is not None:
                    self._poison_callback_ingress_locked("source_identity_mismatch")
                raise CtpExecutionGateError("ctp_managed_native_request_source_mismatch")
            if method_name in {"ReqOrderInsert", "ReqOrderAction"}:
                if state is not None:
                    if (
                        simnow_write_authorization is not None
                        or direct_write_authorization is not None
                    ):
                        raise CtpExecutionGateError("ctp_simnow_write_authorization_scope_mismatch")
                elif (
                    self._is_simnow_write_restricted_locked()
                    and not self._direct_sim_admission_is_current_locked()
                ):
                    authorization = simnow_write_authorization
                    if (
                        type(authorization) is not _CtpRuntimeSimNowWriteAuthorization
                        or direct_write_authorization is not None
                    ):
                        raise CtpExecutionGateError("ctp_simnow_write_authorization_required")
                    if len(args) != 2:
                        raise CtpExecutionGateError("ctp_simnow_write_authorization_scope_mismatch")
                    self._consume_runtime_simnow_write_authorization_locked(
                        authorization,
                        capability=authorization._capability,
                        operation=("insert" if method_name == "ReqOrderInsert" else "cancel"),
                        native_field=args[0],
                        request_id=args[1],
                        instrument_id=authorization._instrument_id,
                        exchange_id=authorization._exchange_id,
                        runtime_order_id=authorization._runtime_order_id,
                        managed_intent_id=authorization._managed_intent_id,
                        runtime_action_id=authorization._runtime_action_id,
                        managed_cancel_intent_id=authorization._managed_cancel_intent_id,
                    )
                else:
                    if simnow_write_authorization is not None:
                        raise CtpExecutionGateError("ctp_simnow_write_authorization_scope_mismatch")
                    if len(args) != 2:
                        raise CtpExecutionGateError(
                            "ctp_execution_gate_direct_write_authorization_scope_mismatch"
                        )
                    self._consume_direct_native_write_authorization_locked(
                        direct_write_authorization,
                        api=api,
                        method_name=method_name,
                        native_field=args[0],
                        request_id=args[1],
                    )
            elif simnow_write_authorization is not None or direct_write_authorization is not None:
                if simnow_write_authorization is not None:
                    raise CtpExecutionGateError("ctp_simnow_write_authorization_scope_mismatch")
                raise CtpExecutionGateError(
                    "ctp_execution_gate_direct_write_authorization_scope_mismatch"
                )
            if method_name == "ReqSettlementInfoConfirm":
                authorization = settlement_authorization
                if (
                    type(authorization) is not _CtpSettlementAuthorization
                    or authorization._seal is not _CTP_EXECUTION_AUTHORIZATION_SEAL
                    or authorization._client_ref() is not self
                    or authorization._used is not True
                    or authorization._native_entered is not False
                    or authorization._native_api is not api
                    or authorization._native_spi is not self._spi
                    or self._session_native_api is not api
                    or authorization._account_fingerprint != f"acct_{self._account_fingerprint}"
                    or authorization._trading_day != self._trading_day
                    or authorization._connection_generation != self._connection_generation
                    or self._settlement_state != "confirming"
                    or len(args) != 2
                    or type(args[1]) is not int
                    or args[1] != self._settlement_request_id
                    or getattr(args[0], "BrokerID", None) != self._bound_broker_id
                    or getattr(args[0], "InvestorID", None) != self._bound_user_id
                ):
                    raise CtpExecutionGateError("ctp_settlement_authorization_required")
                if authorization._observation_consume is not None:
                    authorization._observation_consume()
                authorization._native_entered = True
                self._settlement_observation_epoch += 1
            elif settlement_authorization is not None:
                raise CtpExecutionGateError("ctp_settlement_authorization_required")
            if state is not None:
                if state.poisoned or state.phase not in {"PRE_LOGIN", "ACTIVE"}:
                    raise CtpExecutionGateError("ctp_callback_ingress_owner_poisoned")
                if method_name not in _CTP_INGRESS_SAFE_REQUEST_METHODS:
                    self._poison_callback_ingress_locked("unsupported_financial")
                    raise CtpExecutionGateError("ctp_callback_ingress_native_request_unsupported")
                if method_name in {"ReqAuthenticate", "ReqUserLogin"}:
                    if state.phase != "PRE_LOGIN" or state.active_session is not None:
                        self._poison_callback_ingress_locked("lifecycle_transition")
                        raise CtpExecutionGateError(
                            "ctp_callback_ingress_lifecycle_request_invalid"
                        )
                elif state.phase != "ACTIVE" or state.active_session is None:
                    self._poison_callback_ingress_locked("lifecycle_transition")
                    raise CtpExecutionGateError("ctp_callback_ingress_query_before_active")
                if method_name.startswith("ReqQry") and (
                    state.command_lease is not None or state.native_call_refs > 0
                ):
                    raise CtpExecutionGateError("ctp_native_request_inflight")
                if method_name == "ReqSettlementInfoConfirm":
                    if state.command_lease is not None:
                        raise CtpExecutionGateError("ctp_native_request_inflight")
                    state.command_lease = settlement_authorization
                spi = self._spi
                if (
                    spi._native_api is not api
                    or spi._callback_source_tags is None
                    or spi._callback_source_tags.native_api_generation
                    != self._native_api_generation
                    or spi._callback_source_tags.native_api_source_id != self._native_api_source_id
                ):
                    self._poison_callback_ingress_locked("source_identity_mismatch")
                    raise CtpExecutionGateError("ctp_callback_ingress_source_identity_mismatch")
            else:
                spi = self._spi
            method = None
            if request_submitter is None:
                try:
                    method = getattr(api, method_name, None)
                except BaseException:
                    if state is not None:
                        self._poison_callback_ingress_locked("native_call_lease_failure")
                    raise
                if not callable(method):
                    if state is not None:
                        self._poison_callback_ingress_locked("native_call_lease_failure")
                    raise CtpExecutionGateError("ctp_native_request_method_unavailable")
            elif not callable(request_submitter):
                if state is not None:
                    self._poison_callback_ingress_locked("native_call_lease_failure")
                raise CtpExecutionGateError("ctp_native_request_submitter_unavailable")
            if pre_dispatch is not None:
                if method_name not in {"ReqOrderInsert", "ReqOrderAction"} or not callable(
                    pre_dispatch
                ):
                    raise CtpExecutionGateError("ctp_native_request_dispatch_hook_invalid")
                pre_dispatch()
            if state is not None:
                state.native_call_refs += 1
            self._native_request_inflight_refs += 1

        call_failed = False
        invalid_return_type = False
        native_call_started = False
        result = None
        try:
            if request_submitter is None:
                if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                    raise _CtpNativeRequestDeadlineExpired(
                        "ctp_execution_gate_cancel_deadline_expired"
                    )
                if query_session_binding is not None:
                    if time.monotonic() >= query_session_binding.deadline:
                        raise CtpExecutionGateError("ctp_async_query_deadline_expired")
                    query_session_binding.native_may_have_entered = True
                native_call_started = True
                if dispatch_outcome is not None:
                    dispatch_outcome.native_call_started = True
                result = method(*args)
            else:
                native_call_started = True
                if dispatch_outcome is not None:
                    dispatch_outcome.native_call_started = True
                result = request_submitter(api, args)
        except BaseException:
            call_failed = native_call_started
            raise
        finally:
            with self._query_state_lock:
                self._native_request_inflight_refs = max(0, self._native_request_inflight_refs - 1)
                if state is not None:
                    state.native_call_refs -= 1
                    if state.command_lease is settlement_authorization:
                        state.command_lease = None
                    if call_failed:
                        self._poison_callback_ingress_locked("native_call_ambiguous")
                    elif native_call_started and type(result) is not int:
                        invalid_return_type = True
                        self._poison_callback_ingress_locked("native_call_ambiguous")
                    elif (
                        native_call_started
                        and result != 0
                        and method_name in {"ReqAuthenticate", "ReqUserLogin"}
                    ):
                        self._poison_callback_ingress_locked("lifecycle_transition")
                self._maybe_finish_deferred_native_release_locked()
        if invalid_return_type:
            raise CtpExecutionGateError("ctp_callback_ingress_native_request_result_invalid")
        return result

    def acquire_managed_native_call_lease(
        self,
        owner_handle: Any,
        binding: Any,
    ) -> CtpManagedNativeCallLeaseV2:
        """Pin the exact active API/SPI for one Store-claimed command call."""

        with self._query_state_lock:
            state = self._callback_ingress
            if (
                state is None
                or owner_handle is not state.owner_handle
                or state.poisoned
                or state.phase != "ACTIVE"
                or state.active_session is None
                or state.command_lease is not None
                or state.native_call_refs != 0
                or self._native_request_inflight_refs != 0
                or any(
                    not accumulator.sealed
                    and accumulator.connection_generation == self._connection_generation
                    for accumulator in self._query_history.values()
                )
            ):
                raise CtpExecutionGateError("ctp_managed_native_call_owner_unavailable")
            api = self._api
            spi = self._spi
            tags = getattr(spi, "_callback_source_tags", None) if spi is not None else None
            if (
                api is None
                or spi is None
                or spi._native_api is not api
                or tags is None
                or tags != state.current_source_tags_object
                or self._session_native_api is not api
            ):
                self._poison_callback_ingress_locked("source_identity_mismatch")
                raise CtpExecutionGateError("ctp_managed_native_call_source_mismatch")

            try:
                verified = state.command_binding_verifier(owner_handle, binding)
            except BaseException as exc:
                self._poison_callback_ingress_locked("native_call_lease_failure")
                raise CtpExecutionGateError("ctp_managed_native_call_binding_rejected") from exc
            if verified is not binding:
                self._poison_callback_ingress_locked("native_call_lease_failure")
                raise CtpExecutionGateError("ctp_managed_native_call_binding_rejected")
            source_sequence = state.sequence
            try:
                envelope, _payload, _native_payload = _managed_native_binding_payload(
                    binding,
                    state.owner_intent_id,
                )
            except Exception as exc:
                self._poison_callback_ingress_locked("native_call_lease_failure")
                if isinstance(exc, CtpExecutionGateError):
                    raise
                raise CtpExecutionGateError("ctp_managed_native_call_binding_invalid") from exc
            session = state.active_session
            session_values = {
                "account_key": getattr(session, "account_key", None),
                "scope_key": getattr(session, "scope_key", None),
                "trading_day": getattr(session, "trading_day", None),
                "session_binding_sha256": getattr(session, "session_binding_sha256", None),
                "session_generation_id": getattr(session, "session_generation_id", None),
                "dispatch_front_id": getattr(session, "dispatch_front_id", None),
                "dispatch_session_id": getattr(session, "dispatch_session_id", None),
            }
            if (
                any(envelope.get(name) != value for name, value in session_values.items())
                or envelope["expires_at_ns"] <= time.time_ns()
                or envelope["operation"] not in {"SUBMIT", "CANCEL"}
                or (envelope["operation"] == "SUBMIT" and envelope["native_action_ref"] is not None)
                or (
                    envelope["operation"] == "CANCEL"
                    and (
                        type(envelope["managed_action_id"]) is not str
                        or not envelope["managed_action_id"]
                    )
                )
            ):
                self._poison_callback_ingress_locked("native_call_lease_failure")
                raise CtpExecutionGateError("ctp_managed_native_call_binding_session_mismatch")

            source_tag_tuple = (
                tags.source_instance_id,
                tags.native_client_epoch,
                tags.native_api_source_id,
                tags.native_spi_source_id,
                tags.native_api_generation,
                tags.connection_generation,
            )
            if (
                getattr(session, "source_instance_id", None) != source_tag_tuple[0]
                or getattr(session, "native_client_epoch", None) != source_tag_tuple[1]
                or getattr(session, "native_api_source_id", None) != source_tag_tuple[2]
                or getattr(session, "native_spi_source_id", None) != source_tag_tuple[3]
                or getattr(session, "native_api_generation", None) != source_tag_tuple[4]
                or getattr(session, "source_connection_generation", None) != source_tag_tuple[5]
                or getattr(session, "connection_generation", None) != self._connection_generation
                or type(getattr(session, "source_high_watermark", None)) is not int
                or session.source_high_watermark > state.sequence
            ):
                self._poison_callback_ingress_locked("source_identity_mismatch")
                raise CtpExecutionGateError("ctp_managed_native_call_session_source_mismatch")

            used_commands = getattr(state, "used_command_ids", None)
            if used_commands is None:
                state.used_command_ids = set()
                used_commands = state.used_command_ids
            command_id = envelope["command_id"]
            if command_id in used_commands:
                self._poison_callback_ingress_locked("native_call_lease_failure")
                raise CtpExecutionGateError("ctp_managed_native_call_binding_reused")
            operation = envelope["operation"]
            method_name = "ReqOrderInsert" if operation == "SUBMIT" else "ReqOrderAction"
            lease = CtpManagedNativeCallLeaseV2(
                _seal=_CTP_MANAGED_NATIVE_CALL_LEASE_SEAL,
                _owner_handle=owner_handle,
                _binding=binding,
                _api=api,
                _spi=spi,
                _active_session=session,
                _source_tags=source_tag_tuple,
                _source_sequence=source_sequence,
                _method_name=method_name,
                _nonce=uuid.uuid4().hex,
                _binding_payload_json=json.dumps(
                    envelope,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                    allow_nan=False,
                ),
                _logical_request_payload_json=envelope["request_payload_json"],
                _native_request_payload_json=envelope["native_request_payload_json"],
            )
            used_commands.add(command_id)
            state.command_lease = lease
            state.native_call_refs += 1
            self._managed_native_call_leases[lease._nonce] = lease
            return lease

    def release_managed_native_call_lease(self, lease: CtpManagedNativeCallLeaseV2) -> None:
        """Poison and retire an acquired lease that was not sent."""

        with self._query_state_lock:
            state = self._callback_ingress
            current = self._managed_native_call_leases.get(getattr(lease, "_nonce", ""))
            if (
                state is None
                or current is not lease
                or lease._seal is not _CTP_MANAGED_NATIVE_CALL_LEASE_SEAL
            ):
                raise CtpExecutionGateError("ctp_managed_native_call_lease_invalid")
            self._managed_native_call_leases.pop(lease._nonce, None)
            state.command_lease = None
            state.native_call_refs = max(0, state.native_call_refs - 1)
            self._poison_callback_ingress_locked("native_call_lease_failure")
            self._maybe_finish_deferred_native_release_locked()

    def _submit_with_managed_native_call_lease(
        self,
        lease: CtpManagedNativeCallLeaseV2,
        field: Any,
        request_id: int,
        *,
        method_name: str,
        runtime_action_id: str | None = None,
        managed_cancel_intent_id: str | None = None,
    ) -> Any:
        managed_cancel_tuple_supplied = (
            runtime_action_id is not None or managed_cancel_intent_id is not None
        )
        with self._query_state_lock:
            state = self._callback_ingress
            current = self._managed_native_call_leases.get(getattr(lease, "_nonce", ""))
            if (
                state is None
                or current is not lease
                or state.command_lease is not lease
                or lease._seal is not _CTP_MANAGED_NATIVE_CALL_LEASE_SEAL
                or lease._owner_handle is not state.owner_handle
                or state.poisoned
                or state.phase != "ACTIVE"
                or state.active_session is not lease._active_session
                or self._api is not lease._api
                or self._spi is not lease._spi
                or getattr(lease._spi, "_callback_source_tags", None) is None
                or (
                    getattr(lease._spi, "_callback_source_tags", None)
                    != getattr(state, "current_source_tags_object", None)
                )
                or lease._source_tags
                != (
                    getattr(lease._spi._callback_source_tags, "source_instance_id", None),
                    getattr(lease._spi._callback_source_tags, "native_client_epoch", None),
                    getattr(lease._spi._callback_source_tags, "native_api_source_id", None),
                    getattr(lease._spi._callback_source_tags, "native_spi_source_id", None),
                    getattr(lease._spi._callback_source_tags, "native_api_generation", None),
                    getattr(lease._spi._callback_source_tags, "connection_generation", None),
                )
            ):
                if state is not None and current is lease:
                    self._managed_native_call_leases.pop(lease._nonce, None)
                    if state.command_lease is lease:
                        state.command_lease = None
                    state.native_call_refs = max(0, state.native_call_refs - 1)
                    self._poison_callback_ingress_locked("source_identity_mismatch")
                    self._maybe_finish_deferred_native_release_locked()
                raise CtpExecutionGateError("ctp_managed_native_call_lease_invalid")

            if state.sequence != lease._source_sequence:
                self._managed_native_call_leases.pop(lease._nonce, None)
                state.command_lease = None
                state.native_call_refs = max(0, state.native_call_refs - 1)
                self._maybe_finish_deferred_native_release_locked()
                raise CtpExecutionGateError("ctp_managed_native_call_source_sequence_changed")

            self._managed_native_call_leases.pop(lease._nonce, None)
            state.command_lease = None
            self._native_request_inflight_refs += 1
            try:
                binding = lease._binding
                envelope, payload, native_payload = _managed_native_binding_payload(
                    binding,
                    state.owner_intent_id,
                )
                if envelope["operation"] == "SUBMIT" and managed_cancel_tuple_supplied:
                    raise CtpExecutionGateError("ctp_managed_native_cancel_identity_on_submit")
                if (
                    envelope["operation"]
                    != ("SUBMIT" if method_name == "ReqOrderInsert" else "CANCEL")
                    or method_name != lease._method_name
                    or envelope["expires_at_ns"] <= time.time_ns()
                    or json.dumps(
                        envelope,
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=True,
                        allow_nan=False,
                    )
                    != lease._binding_payload_json
                    or envelope["request_payload_json"] != lease._logical_request_payload_json
                    or envelope["native_request_payload_json"] != lease._native_request_payload_json
                    or type(request_id) is not int
                    or request_id != envelope["native_request_id"]
                ):
                    raise CtpExecutionGateError("ctp_managed_native_call_binding_changed")
                sdk_admitted = self._direct_sim_admission_is_current_locked()
                if (
                    self._is_simnow_write_restricted_locked()
                    and self._runtime_simnow_credential_binding is None
                    # Iteration 62 (I62-10, D62-01/02): bt_api_py write admission
                    # replaces the SimNow credential binding; the armed native
                    # gate is still revalidated below on every write.
                    and not sdk_admitted
                ):
                    raise CtpExecutionGateError("ctp_simnow_execution_not_admitted")
                detached_extras: dict[str, Any] = {}
                if envelope["operation"] == "CANCEL" or self._is_simnow_write_restricted_locked():
                    detached_extras["RequestID"] = envelope["native_request_id"]
                for field_name, expected_identity in (
                    ("BrokerID", self._bound_broker_id),
                    ("InvestorID", self._bound_user_id),
                    ("UserID", self._bound_user_id),
                ):
                    if field_name in payload and payload[field_name] != expected_identity:
                        raise CtpExecutionGateError("ctp_managed_native_field_account_mismatch")
                detached = _copy_managed_native_field(
                    field,
                    native_payload,
                    extra_values=detached_extras,
                )
                if envelope["operation"] == "CANCEL":
                    if (
                        _managed_native_field_scalar("RequestID", detached.RequestID)
                        != envelope["native_request_id"]
                        or _managed_native_field_scalar("OrderActionRef", detached.OrderActionRef)
                        != envelope["native_action_ref"]
                        or payload.get("OrderRef") != envelope["cancel_target_order_ref"]
                        or payload.get("ExchangeID") != envelope["cancel_target_exchange_id"]
                        or payload.get("OrderSysID") != envelope["cancel_target_order_sys_id"]
                        or payload.get("FrontID") != envelope["cancel_target_front_id"]
                        or payload.get("SessionID") != envelope["cancel_target_session_id"]
                        or payload.get("ActionFlag") != "0"
                    ):
                        raise CtpExecutionGateError("ctp_managed_native_cancel_field_mismatch")
                    if managed_cancel_tuple_supplied:
                        _validate_managed_cancel_identity(
                            runtime_order_id=envelope["runtime_order_id"],
                            managed_intent_id=envelope["reservation_managed_intent_id"],
                            runtime_action_id=runtime_action_id,
                            managed_cancel_intent_id=managed_cancel_intent_id,
                        )
                        if managed_cancel_intent_id != envelope["managed_action_id"]:
                            raise CtpExecutionGateError(
                                "ctp_managed_native_cancel_identity_mismatch"
                            )
                if self._is_simnow_write_restricted_locked():
                    self._require_native_field_identity_locked(detached, require_user_id=True)
                    if envelope["operation"] == "SUBMIT":
                        insert_identity = _order_insert_identity(detached)
                        if (
                            insert_identity.order_ref != envelope["order_ref"]
                            or insert_identity.field_request_id != request_id
                        ):
                            raise CtpExecutionGateError("ctp_managed_native_insert_field_mismatch")
                        authorization = self._require_execution_write_locked(
                            self._execution_gate_capability,
                            insert_identity.instrument_id,
                            insert_identity.exchange_id,
                            operation="insert",
                            runtime_order_id=envelope["runtime_order_id"],
                            managed_intent_id=envelope["reservation_managed_intent_id"],
                        )
                        self._consume_runtime_simnow_write_authorization_locked(
                            authorization,
                            capability=self._execution_gate_capability,
                            operation="insert",
                            native_field=detached,
                            request_id=request_id,
                            instrument_id=insert_identity.instrument_id,
                            exchange_id=insert_identity.exchange_id,
                            runtime_order_id=envelope["runtime_order_id"],
                            managed_intent_id=envelope["reservation_managed_intent_id"],
                            runtime_action_id=None,
                            managed_cancel_intent_id=None,
                        )
                    else:
                        if not managed_cancel_tuple_supplied and not sdk_admitted:
                            # Never infer runtime cancellation authority from
                            # the managed intent or Store action identifier.
                            # (Under SDK admission no SimNow cancel grant is
                            # consumed; the armed gate is revalidated instead.)
                            raise CtpExecutionGateError("ctp_simnow_runtime_action_id_required")
                        cancel_identity = _order_action_identity(detached)
                        instrument_id = cancel_identity.instrument_id
                        exchange_id = cancel_identity.exchange_id
                        if not instrument_id or not exchange_id:
                            raise CtpExecutionGateError("ctp_managed_native_cancel_field_mismatch")
                        authorization = self._require_execution_write_locked(
                            self._execution_gate_capability,
                            instrument_id,
                            exchange_id,
                            operation="cancel",
                            runtime_order_id=envelope["runtime_order_id"],
                            managed_intent_id=envelope["reservation_managed_intent_id"],
                            runtime_action_id=runtime_action_id,
                            managed_cancel_intent_id=managed_cancel_intent_id,
                        )
                        self._consume_runtime_simnow_write_authorization_locked(
                            authorization,
                            capability=self._execution_gate_capability,
                            operation="cancel",
                            native_field=detached,
                            request_id=request_id,
                            instrument_id=instrument_id,
                            exchange_id=exchange_id,
                            runtime_order_id=envelope["runtime_order_id"],
                            managed_intent_id=envelope["reservation_managed_intent_id"],
                            runtime_action_id=runtime_action_id,
                            managed_cancel_intent_id=managed_cancel_intent_id,
                        )
                native_method = getattr(lease._api, method_name, None)
                if not callable(native_method):
                    raise CtpExecutionGateError("ctp_managed_native_call_method_unavailable")
            except BaseException:
                state.native_call_refs = max(0, state.native_call_refs - 1)
                self._native_request_inflight_refs = max(0, self._native_request_inflight_refs - 1)
                self._poison_callback_ingress_locked("native_call_lease_failure")
                self._maybe_finish_deferred_native_release_locked()
                raise

        call_failed = False
        invalid_result = False
        lifecycle_invalid = False
        try:
            result = native_method(detached, request_id)
        except BaseException:
            call_failed = True
            raise
        finally:
            with self._query_state_lock:
                state.native_call_refs = max(0, state.native_call_refs - 1)
                self._native_request_inflight_refs = max(0, self._native_request_inflight_refs - 1)
                invalid_result = not call_failed and (type(result) is not int or result != 0)
                lifecycle_invalid = (
                    self._callback_ingress is not state
                    or state.poisoned
                    or state.phase != "ACTIVE"
                    or state.owner_handle is not lease._owner_handle
                    or state.active_session is not lease._active_session
                    or self._api is not lease._api
                    or self._spi is not lease._spi
                    or getattr(lease._spi, "_callback_source_tags", None)
                    != getattr(state, "current_source_tags_object", None)
                )
                if call_failed or invalid_result or lifecycle_invalid:
                    self._poison_callback_ingress_locked("native_call_ambiguous")
                self._maybe_finish_deferred_native_release_locked()
        if invalid_result or lifecycle_invalid:
            raise CtpExecutionGateError("ctp_managed_native_call_result_ambiguous")
        return result

    def submit_order_insert_with_lease(
        self,
        lease: CtpManagedNativeCallLeaseV2,
        field: Any,
        request_id: int,
    ) -> Any:
        """Invoke exactly one pinned ReqOrderInsert without holding SDK locks."""

        return self._submit_with_managed_native_call_lease(
            lease,
            field,
            request_id,
            method_name="ReqOrderInsert",
        )

    def submit_order_action_with_lease(
        self,
        lease: CtpManagedNativeCallLeaseV2,
        field: Any,
        request_id: int,
        *,
        runtime_action_id: str | None = None,
        managed_cancel_intent_id: str | None = None,
    ) -> Any:
        """Invoke one pinned ReqOrderAction with an explicit cancel identity tuple.

        The tuple is optional for backward-compatible non-SimNow V2 calls.
        Restricted SimNow writes require it and never infer it from the Store
        managed action identifier.
        """

        return self._submit_with_managed_native_call_lease(
            lease,
            field,
            request_id,
            method_name="ReqOrderAction",
            runtime_action_id=runtime_action_id,
            managed_cancel_intent_id=managed_cancel_intent_id,
        )

    def _handle_instrument_status_return(
        self, field: Any, *, origin_api: Any, origin_spi: _TraderSpi
    ) -> None:
        """Publish one direct-mode ``OnRtnInstrumentStatus`` ingress payload.

        A managed callback owner already built and persisted the exact record;
        in that mode ``_dispatch_callback_ingress`` publishes that same payload
        and this handler returns so one native callback is observed once.  In
        direct mode, the payload is built with the same bounded builder from
        the current source tags and a dedicated per-client status sequence.
        An incomplete capture, unknown source or absent login facts publish
        nothing; they never become an invented status.
        """

        from .callback_ingress import (
            CtpTraderCallbackPhase,
            CtpTraderCallbackSourceTagsV2,
            build_callback_ingress_record_v2,
        )

        with self._query_state_lock:
            if origin_spi._native_api is not origin_api or not origin_spi._is_current_locked():
                return
            if self._callback_ingress is not None:
                return  # the managed owner publishes its own record payload
            if not self._instrument_status_listeners:
                return
            source_tags = getattr(origin_spi, "_callback_source_tags", None)
            if type(source_tags) is not CtpTraderCallbackSourceTagsV2:
                self._instrument_status_fail_locked(
                    origin_spi, self._connection_generation, self._trading_day
                )
                return
            self._instrument_status_source_sequence += 1
            sequence = self._instrument_status_source_sequence
            generation = self._connection_generation
            trading_day = self._trading_day
            phase = (
                CtpTraderCallbackPhase.ACTIVE
                if self._connected and self._trading_day
                else CtpTraderCallbackPhase.PRE_LOGIN
            )
            owner_intent_id = "ctp-status-" + self._instrument_status_source_id
        try:
            record = build_callback_ingress_record_v2(
                owner_intent_id=owner_intent_id,
                callback_name="OnRtnInstrumentStatus",
                source_phase=phase,
                source_tags=source_tags,
                connection_generation=generation,
                source_sequence=sequence,
                callback_monotonic_ns=time.monotonic_ns(),
                args=(field,),
            )
        except BaseException:
            with self._query_state_lock:
                self._instrument_status_fail_locked(origin_spi, generation, trading_day)
            try:
                _logger.debug("ctp instrument status callback capture was unusable")
            except BaseException:
                pass
            return
        try:
            if record.capture_complete:
                self._emit_instrument_status_payload(
                    record.to_payload(),
                    source_generation=generation,
                    source_trading_day=trading_day,
                    origin_spi=origin_spi,
                )
            else:
                with self._query_state_lock:
                    self._instrument_status_fail_locked(origin_spi, generation, trading_day)
        except BaseException:
            with self._query_state_lock:
                self._instrument_status_fail_locked(origin_spi, generation, trading_day)

    def _dispatch_callback_ingress(
        self,
        spi: _TraderSpi,
        callback_name: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
        original: Callable[..., Any],
    ) -> Any:
        """Append one exact-origin callback before invoking its old handler."""

        from .callback_ingress import (
            CtpTraderCallbackClass,
            CtpTraderCallbackDisposition,
            CtpTraderCallbackIngressAckV2,
            CtpTraderCallbackPhase,
            CtpTraderCallbackSourceTagsV2,
            build_callback_ingress_record_v2,
            callback_ingress_disposition,
            validate_expected_prelogin_step,
        )

        with self._query_state_lock:
            state = self._callback_ingress
            if state is not None:
                state.callback_refs += 1
        if state is None:
            original(spi, *args, **dict(kwargs))
            return _CALLBACK_INGRESS_SKIP_ORIGINAL

        query_dispatch_lock = None
        query_dispatch_lock_acquired = False

        record = None
        disposition = CtpTraderCallbackDisposition.POISON
        call_original_on_poison = callback_name == "OnFrontDisconnected"
        callback_failed = False
        try:
            if (
                callback_name
                in {
                    "OnRspQryProduct",
                    "OnRspQryInstrument",
                    "OnRspQryDepthMarketData",
                }
                and len(args) > 2
                and type(args[2]) is int
            ):
                with self._query_state_lock:
                    limited_query = self._query_history.get(args[2])
                    if (
                        limited_query is not None
                        and limited_query.connection_generation == self._connection_generation
                        and _ctp_query_callback_name(limited_query.request_type) == callback_name
                        and limited_query.record_limit is not None
                    ):
                        query_dispatch_lock = limited_query.callback_dispatch_lock
            if query_dispatch_lock is not None:
                # Serialize only this capped query's callback capture/handler pair.
                # The global query-state lock is released before waiting here and
                # before invoking the handler, so other requests and lifecycle
                # operations remain independent. This makes a row's accumulator
                # append visible before the next callback reserves the one bounded
                # overflow witness.
                query_dispatch_lock.acquire()
                query_dispatch_lock_acquired = True

            with self._query_state_lock:
                if self._callback_ingress is not state or state.poisoned:
                    if callback_name == "OnRtnInstrumentStatus":
                        self._instrument_status_fail_locked(
                            spi, self._connection_generation, self._trading_day
                        )
                    return _CALLBACK_INGRESS_SKIP_ORIGINAL
                state = self._callback_ingress
                if state is None:
                    callback_without_ingress = True
                    source_tags = None
                else:
                    callback_without_ingress = False
                    if (
                        callback_name
                        in {
                            "OnRspQryProduct",
                            "OnRspQryInstrument",
                            "OnRspQryDepthMarketData",
                        }
                        and len(args) > 2
                        and type(args[2]) is int
                    ):
                        limited_query = self._query_history.get(args[2])
                        if (
                            limited_query is not None
                            and limited_query.connection_generation == self._connection_generation
                            and _ctp_query_callback_name(limited_query.request_type)
                            == callback_name
                            and limited_query.record_limit is not None
                        ):
                            if (
                                limited_query.record_limit_exceeded
                                or limited_query.record_limit_callback_pending
                                or limited_query.sealed
                                or limited_query.is_last_seen
                                or limited_query.error_code not in (None, 0)
                            ):
                                # After the first over-limit row, or any
                                # accepted terminal response, later rows for
                                # this capped request are counted as late
                                # without growing its journal or accumulator.
                                limited_query.late_callback_count += 1
                                if (len(args) > 3 and args[3]) or _rsp_error(
                                    args[1] if len(args) > 1 else None
                                )[0] not in (None, 0):
                                    # Its terminal packet still ends the
                                    # vendor-side request for the query slot.
                                    self._release_query_slot_locked(
                                        args[2], limited_query.request_type
                                    )
                                return _CALLBACK_INGRESS_SKIP_ORIGINAL
                            if (
                                len(args) > 0
                                and args[0] is not None
                                and len(limited_query.records) >= limited_query.record_limit
                            ):
                                # Reserve the single bounded overflow witness
                                # before releasing this lock to build ingress.
                                # A concurrent callback must not grow the
                                # durable journal while the first row seals.
                                limited_query.record_limit_callback_pending = True
                    source_tags = getattr(spi, "_callback_source_tags", None)
                if callback_without_ingress:
                    pass
                elif type(source_tags) is not CtpTraderCallbackSourceTagsV2:
                    if callback_name == "OnRtnInstrumentStatus":
                        self._instrument_status_fail_locked(
                            spi, self._connection_generation, self._trading_day
                        )
                    self._poison_callback_ingress_locked("source_identity_mismatch")
                    return _CALLBACK_INGRESS_SKIP_ORIGINAL
                else:
                    if state.poisoned or state.phase == "POISONED":
                        phase = CtpTraderCallbackPhase.POISONED
                    elif state.phase == "ACTIVE":
                        phase = CtpTraderCallbackPhase.ACTIVE
                    else:
                        phase = CtpTraderCallbackPhase.PRE_LOGIN

                    state.sequence += 1
                    try:
                        record = build_callback_ingress_record_v2(
                            owner_intent_id=state.owner_intent_id,
                            callback_name=callback_name,
                            source_phase=phase,
                            source_tags=source_tags,
                            source_sequence=state.sequence,
                            callback_monotonic_ns=time.monotonic_ns(),
                            connection_generation=self._connection_generation,
                            args=args,
                            kwargs=kwargs,
                        )
                    except BaseException:
                        if callback_name == "OnRtnInstrumentStatus":
                            self._instrument_status_fail_locked(
                                spi, self._connection_generation, self._trading_day
                            )
                        self._poison_callback_ingress_locked("capture_incomplete")
                        return _CALLBACK_INGRESS_SKIP_ORIGINAL

                    if not record.capture_complete:
                        if callback_name == "OnRtnInstrumentStatus":
                            self._instrument_status_fail_locked(
                                spi, self._connection_generation, self._trading_day
                            )
                        self._poison_callback_ingress_locked("capture_incomplete")
                        return _CALLBACK_INGRESS_SKIP_ORIGINAL

                    origin_tags = (
                        source_tags.source_instance_id,
                        source_tags.native_client_epoch,
                        source_tags.native_api_source_id,
                        source_tags.native_spi_source_id,
                        source_tags.native_api_generation,
                        source_tags.connection_generation,
                    )
                    current_origin = (
                        self._callback_source_instance_id,
                        self._native_client_epoch,
                        self._native_api_source_id,
                        getattr(self._spi, "_native_spi_source_id", None),
                        self._native_api_generation,
                        getattr(
                            getattr(self._spi, "_callback_source_tags", None),
                            "connection_generation",
                            None,
                        ),
                    )
                    poison_reason = None
                    if (
                        origin_tags != current_origin
                        or spi._native_api is not self._api
                        or spi is not self._spi
                        or origin_tags != state.current_source_tags
                    ):
                        poison_reason = "source_identity_mismatch"

                    active_query_request_id = None
                    active_query_kind = None
                    if phase is CtpTraderCallbackPhase.ACTIVE:
                        request_id_slot = 1 if callback_name == "OnRspError" else 2
                        raw_request_id = record.scalar_argument(request_id_slot)
                        accumulator = None
                        if type(raw_request_id) is int:
                            accumulator = self._query_history.get(raw_request_id)
                        if accumulator is not None:
                            active_query_request_id = raw_request_id
                            active_query_kind = _ctp_query_callback_name(accumulator.request_type)
                        if callback_name != "OnRspError" and active_query_kind != callback_name:
                            active_query_request_id = None
                            active_query_kind = None

                    disposition = callback_ingress_disposition(
                        record,
                        active_query_request_id=active_query_request_id,
                        active_query_kind=active_query_kind,
                    )
                    expected_prelogin = False
                    if phase is CtpTraderCallbackPhase.PRE_LOGIN:
                        if callback_name == "OnFrontConnected":
                            expected_prelogin = (
                                not state.prelogin_front_seen
                                and self._connection_generation == 0
                                and self._connected is False
                            )
                        elif callback_name == "OnRspAuthenticate":
                            expected_prelogin = (
                                state.prelogin_front_seen
                                and self._authentication_state == "authenticating"
                                and self._authentication_request_id == record.scalar_argument(2)
                                and self._authentication_connection_generation
                                == self._connection_generation
                                and validate_expected_prelogin_step(
                                    record,
                                    expected_callback_name=callback_name,
                                    expected_request_id=self._authentication_request_id,
                                    bound_broker_id=self._bound_broker_id,
                                    bound_user_id=self._bound_user_id,
                                )
                            )
                        elif callback_name == "OnRspUserLogin":
                            expected_prelogin = (
                                state.prelogin_front_seen
                                and self._authentication_state == "authenticated"
                                and self._login_state == "logging_in"
                                and self._login_request_id == record.scalar_argument(2)
                                and self._login_connection_generation == self._connection_generation
                                and validate_expected_prelogin_step(
                                    record,
                                    expected_callback_name=callback_name,
                                    expected_request_id=self._login_request_id,
                                    bound_broker_id=self._bound_broker_id,
                                    bound_user_id=self._bound_user_id,
                                )
                            )
                        if not expected_prelogin:
                            disposition = CtpTraderCallbackDisposition.POISON
                        elif callback_name == "OnFrontConnected":
                            state.prelogin_front_seen = True
                        elif callback_name == "OnRspUserLogin":
                            state.phase = "LOGIN_BIND_PENDING"
                            state.login_bind_pending = True
                        elif callback_name == "OnRspAuthenticate":
                            state.phase = "PRE_LOGIN"

                    try:
                        ack = state.append_sink.append(record)
                        if type(ack) is not CtpTraderCallbackIngressAckV2:
                            raise TypeError(
                                "callback ingress sink returned an untyped acknowledgement"
                            )
                        ack.validate_for(record)
                    except BaseException:
                        if callback_name == "OnRtnInstrumentStatus":
                            self._instrument_status_fail_locked(
                                spi, self._connection_generation, self._trading_day
                            )
                        self._poison_callback_ingress_locked("append_commit_unknown")
                        return _CALLBACK_INGRESS_SKIP_ORIGINAL

                    if poison_reason is not None:
                        disposition = CtpTraderCallbackDisposition.POISON
                    if (
                        disposition is not CtpTraderCallbackDisposition.POISON
                        and callback_name == "OnRtnInstrumentStatus"
                    ):
                        # The managed owner persisted the exact record; publish
                        # the same bounded payload to read-only observers so a
                        # direct provider ledger and a managed owner never see
                        # two different records for one native callback.
                        try:
                            self._emit_instrument_status_payload(
                                record.to_payload(),
                                source_generation=record.connection_generation,
                                source_trading_day=self._trading_day,
                                origin_spi=spi,
                            )
                        except BaseException:
                            self._instrument_status_fail_locked(
                                spi, self._connection_generation, self._trading_day
                            )
                    if disposition is CtpTraderCallbackDisposition.POISON:
                        if callback_name == "OnRtnInstrumentStatus":
                            self._instrument_status_fail_locked(
                                spi, self._connection_generation, self._trading_day
                            )
                        reason = poison_reason or (
                            "disconnect"
                            if callback_name == "OnFrontDisconnected"
                            else "unsupported_financial"
                            if record.callback_class is CtpTraderCallbackClass.UNSUPPORTED_FINANCIAL
                            else "lifecycle_transition"
                        )
                        self._poison_callback_ingress_locked(reason, source_tags=origin_tags)
                        call_original_on_poison = callback_name == "OnFrontDisconnected"

            if disposition is CtpTraderCallbackDisposition.POISON and not call_original_on_poison:
                return _CALLBACK_INGRESS_SKIP_ORIGINAL

            with self._managed_login_dispatch_scope(state, spi, callback_name) as managed_scope:
                try:
                    original(spi, *args, **dict(kwargs))
                except BaseException:
                    with self._query_state_lock:
                        registration = self._managed_login_capture_registration
                        if registration is not None and registration.state is state:
                            self._poison_managed_login_capture_locked(registration)
                        else:
                            self._poison_callback_ingress_locked("callback_handler_error")
                    callback_failed = True
                    return _CALLBACK_INGRESS_SKIP_ORIGINAL

                pending_login_callback = None
                registration = self._managed_login_capture_registration
                if callback_name == "OnRspUserLogin" and registration is not None:
                    if registration.conflict:
                        with self._query_state_lock:
                            self._poison_managed_login_capture_locked(registration)
                        callback_failed = True
                        return _CALLBACK_INGRESS_SKIP_ORIGINAL
                    if managed_scope["leases"]:
                        return self._dispatch_managed_login_capture(state, managed_scope)
                    with self._query_state_lock:
                        if state.pending_login_callback is not None:
                            registration.conflict = True
                            _retain_managed_login_capture(registration)
                            self._poison_managed_login_capture_locked(registration)
                            callback_failed = True
                            return _CALLBACK_INGRESS_SKIP_ORIGINAL
                if callback_name == "OnRspUserLogin" and state.login_bind_pending:
                    try:
                        self.bind_active_callback_session(state.owner_handle)
                    except BaseException:
                        callback_failed = True
                        return _CALLBACK_INGRESS_SKIP_ORIGINAL
                    with self._query_state_lock:
                        pending_login_callback = state.pending_login_callback
                        state.pending_login_callback = None
                    if pending_login_callback is not None:
                        callback, field = pending_login_callback
                        try:
                            callback(field)
                        except BaseException:
                            with self._query_state_lock:
                                self._poison_callback_ingress_locked("callback_handler_error")
                            callback_failed = True
                            return _CALLBACK_INGRESS_SKIP_ORIGINAL
                return _CALLBACK_INGRESS_SKIP_ORIGINAL
        finally:
            try:
                with self._query_state_lock:
                    current_state = self._callback_ingress
                    registration = self._managed_login_capture_registration
                    if registration is not None and registration.state is state:
                        state.callback_refs = max(0, state.callback_refs - 1)
                        if current_state is not state:
                            registration.conflict = True
                            _retain_managed_login_capture(registration)
                        else:
                            if callback_failed:
                                self._poison_managed_login_capture_locked(registration)
                            self._maybe_finish_deferred_native_release_locked()
                    elif current_state is not None:
                        current_state.callback_refs = max(0, current_state.callback_refs - 1)
                        if callback_failed:
                            self._poison_callback_ingress_locked("callback_handler_error")
                        self._maybe_finish_deferred_native_release_locked()
            finally:
                if query_dispatch_lock_acquired:
                    query_dispatch_lock.release()

    def _maybe_finish_deferred_native_release_locked(self) -> None:
        state = self._callback_ingress
        if (
            (state is not None and state.native_call_refs != 0)
            or (state is not None and state.callback_refs != 0)
            or self._callback_ingress_deferred_cleanup is None
            or self._callback_ingress_cleanup_scheduled
            or self._native_request_inflight_refs != 0
            or self._callback_inflight_refs != 0
        ):
            return
        self._callback_ingress_cleanup_scheduled = True
        thread = threading.Thread(
            target=self._finish_deferred_native_release,
            name="bt-api-ctp-ingress-release",
            daemon=True,
        )
        try:
            thread.start()
        except BaseException:
            # This can run from a native callback's finally block. Keep the
            # exact pending custody and do not let scheduler failure escape
            # through the SDK callback or fall back to Join/Release here.
            pass

    def _finish_deferred_native_release(self) -> None:
        with self._query_state_lock:
            state = self._callback_ingress
            pending = self._callback_ingress_deferred_cleanup
            if (
                pending is None
                or (state is not None and state.native_call_refs != 0)
                or (state is not None and state.callback_refs != 0)
                or self._native_request_inflight_refs != 0
                or self._callback_inflight_refs != 0
            ):
                self._callback_ingress_cleanup_scheduled = False
                return
            api, spi, join_required, join_claimed, join_observer = pending
            if join_observer:
                self._callback_ingress_deferred_cleanup = None
                self._callback_ingress_cleanup_scheduled = False

        # Native lifecycle operations run without SDK locks. The retained
        # exact API/SPI pair remains pinned until both callback and request
        # references have drained.
        if not join_observer:
            if _ctp_native_join_claimed(api):
                # A Join claim is an absolute Release fence, even if an
                # unexpected external owner claimed this no-Join generation.
                return
            try:
                api.RegisterSpi(None)
            except BaseException:
                _poison_ctp_native_session_after_detach_failure(api, spi)
                return
            with self._query_state_lock:
                state = self._callback_ingress
                if (
                    (state is not None and state.native_call_refs != 0)
                    or (state is not None and state.callback_refs != 0)
                    or self._native_request_inflight_refs != 0
                    or self._callback_inflight_refs != 0
                ):
                    self._callback_ingress_cleanup_scheduled = False
                    return
            released = _release_retired_ctp_native_session_without_join(api)
            if released or _ctp_native_api_release_confirmed(api):
                with self._query_state_lock:
                    current = self._callback_ingress_deferred_cleanup
                    if current is not None and current[0] is api:
                        self._callback_ingress_deferred_cleanup = None
                    self._callback_ingress_cleanup_scheduled = False
                    self._pending_native_join_api_ids.discard(id(api))
                    _clear_ctp_native_join_observer_policy(
                        self._join_observer_policy_by_api_id, api
                    )
            return
        if join_required or join_claimed:
            with suppress(Exception):
                api.RegisterSpi(None)
            if _ctp_native_join_returned(api):
                if not _release_retired_ctp_native_session_after_join(api):
                    self._release_native_api_immediately(api, spi)
            return
        self._release_native_api_immediately(api, spi)

    def _bound_identity_is_current(self, *, require_active_front: bool = False) -> bool:
        """Check that public compatibility attributes still name this session.

        This predicate deliberately has no side effects because readiness
        readers use it.  Mutating a public feed/client field may never switch
        the account or front used by an already authenticated managed session.
        """

        current_fingerprint = hashlib.sha256(
            f"{str(self.broker_id or '').strip()}:{str(self.user_id or '').strip()}".encode()
        ).hexdigest()[:16]
        if (
            str(self.front or "").strip() != self._bound_front
            or self.md_front != self._bound_md_front
            or str(self.broker_id or "").strip() != self._bound_broker_id
            or str(self.user_id or "").strip() != self._bound_user_id
            or current_fingerprint != self._account_fingerprint
        ):
            return False
        return not require_active_front or self._session_native_front == self._bound_front

    def _is_simnow_write_restricted_locked(self) -> bool:
        return (
            is_official_simnow_td_front(self._bound_front)
            or self.ctp_env_profile == "config_front_pair"
            or self._runtime_simnow_credential_binding is not None
        )

    def _reject_official_simnow_write_locked(self) -> None:
        if (
            self._is_simnow_write_restricted_locked()
            and not self._direct_sim_admission_is_current_locked()
        ):
            raise CtpExecutionGateError("ctp_simnow_execution_not_admitted")

    def _direct_sim_admission_is_current_locked(self) -> bool:
        """True while an admitted frozen simulation front is still bound.

        ``arm_execution_for_registered_sim`` records the exact profile after
        the bound TD front matched a frozen simulation registry (a registered
        broker simulation or the official SimNow whitelist).  Production
        fronts can never match either registry; the admission is revalidated
        here on every use instead of trusting a stale flag.
        """
        profile = self._direct_sim_admission_profile
        if not profile:
            return False
        if profile == SDK_ADMITTED_PROFILE:
            # D62-01: SDK admission is environment-neutral; it stays current
            # only while the TD front it was granted for is still bound.
            front = self._sdk_admitted_front
            return bool(front) and front == self._bound_front
        expected = registered_broker_sim_profile_for_td_front(
            self._bound_front
        ) or official_simnow_profile_for_td_front(self._bound_front)
        return bool(expected) and expected == profile

    def _mint_direct_native_write_authorization_locked(
        self,
        *,
        capability: object,
        api: Any,
        operation: str,
        instrument_id: str,
        exchange_id: str,
        request_id: int,
        native_field: Any,
        field_identity: Any,
        user_id: str,
    ) -> _CtpDirectNativeWriteAuthorization:
        """Bind a direct write's initial admission to its final dispatch gate."""

        if (
            api is None
            or self._api is not api
            or self._session_native_api is not api
            or self._execution_gate_native_api is not api
            or self._execution_gate_proof is None
            or self._execution_gate_proof_sha256 is None
        ):
            raise CtpExecutionGateError("ctp_execution_gate_direct_write_session_mismatch")
        return _CtpDirectNativeWriteAuthorization(
            client=self,
            capability=capability,
            api=api,
            operation=operation,
            instrument_id=instrument_id,
            exchange_id=exchange_id,
            request_id=request_id,
            native_field=native_field,
            field_identity=field_identity,
            user_id=user_id,
        )

    def _consume_direct_native_write_authorization_locked(
        self,
        authorization: _CtpDirectNativeWriteAuthorization | None,
        *,
        api: Any,
        method_name: str,
        native_field: Any,
        request_id: Any,
    ) -> None:
        """Recheck the exact direct-write admission at the final locked gate."""

        if (
            type(authorization) is not _CtpDirectNativeWriteAuthorization
            or authorization._seal is not _CTP_DIRECT_NATIVE_WRITE_AUTHORIZATION_SEAL
            or authorization._client_ref() is not self
            or authorization._used
        ):
            raise CtpExecutionGateError("ctp_execution_gate_direct_write_authorization_required")
        authorization._used = True
        operation = "insert" if method_name == "ReqOrderInsert" else "cancel"
        if (
            authorization._operation != operation
            or authorization._api is not api
            or authorization._native_field is not native_field
            or type(request_id) is not int
            or authorization._request_id != request_id
        ):
            raise CtpExecutionGateError(
                "ctp_execution_gate_direct_write_authorization_scope_mismatch"
            )
        try:
            current_identity = (
                _order_insert_identity(native_field)
                if operation == "insert"
                else _order_action_identity(native_field)
            )
            current_user_id = str(getattr(native_field, "UserID", "") or "")
            current_proof_sha256 = (
                _execution_gate_proof(self._execution_gate_proof)[1]
                if self._execution_gate_proof is not None
                else None
            )
        except (CtpExecutionGateError, AttributeError, TypeError, ValueError):
            raise CtpExecutionGateError(
                "ctp_execution_gate_direct_write_authorization_scope_mismatch"
            ) from None
        if (
            current_identity != authorization._field_identity
            or authorization._instrument_id != current_identity.instrument_id
            or authorization._exchange_id != current_identity.exchange_id
            or current_user_id != authorization._user_id
        ):
            raise CtpExecutionGateError(
                "ctp_execution_gate_direct_write_authorization_scope_mismatch"
            )
        if (
            authorization._capability is not self._execution_gate_capability
            or authorization._proof is not self._execution_gate_proof
            or authorization._proof_sha256 != self._execution_gate_proof_sha256
            or authorization._proof_sha256 != current_proof_sha256
            or authorization._preflight_epoch != self._execution_preflight_epoch
            or authorization._connection_generation != self._connection_generation
            or authorization._native_api_generation != self._native_api_generation
            or authorization._api is not self._api
            or authorization._api is not self._session_native_api
            or authorization._api is not self._execution_gate_native_api
            or authorization._account_fingerprint != self._account_fingerprint
            or authorization._trading_day != self._trading_day
            or authorization._bound_front != self._bound_front
            or authorization._bound_md_front != self._bound_md_front
            or authorization._session_native_front != self._session_native_front
            or authorization._environment_profile != self._execution_gate_environment_profile
            or authorization._ctp_environment_profile != self.ctp_env_profile
            or authorization._direct_sim_admission_profile != self._direct_sim_admission_profile
            or authorization._runtime_simnow_credential_binding
            is not self._runtime_simnow_credential_binding
            or not self._bound_identity_is_current(require_active_front=True)
            or self.auto_settlement_confirm is not False
            or not self.is_trading_ready
            or (
                self._is_simnow_write_restricted_locked()
                and not self._direct_sim_admission_is_current_locked()
            )
            or (
                authorization._direct_sim_admission_profile
                and not self._direct_sim_admission_is_current_locked()
            )
        ):
            raise CtpExecutionGateError("ctp_execution_gate_direct_write_session_mismatch")

    def _require_bound_identity_locked(self, *, require_active_front: bool = False) -> None:
        """Fail closed before a managed native write can use mutable identity."""

        if not self._bound_identity_is_current(require_active_front=False):
            self._revoke_execution_gate_locked("ctp_execution_gate_account_identity_changed")
            raise CtpExecutionGateError("ctp_execution_gate_account_identity_changed")
        if require_active_front and self._session_native_front != self._bound_front:
            self._revoke_execution_gate_locked("ctp_execution_gate_front_profile_mismatch")
            raise CtpExecutionGateError("ctp_execution_gate_front_profile_mismatch")

    def _require_native_field_identity_locked(
        self,
        field: Any,
        *,
        require_user_id: bool,
    ) -> str:
        """Bind each typed order field to the immutable authenticated account."""

        self._require_bound_identity_locked(require_active_front=True)
        broker_id = str(getattr(field, "BrokerID", "") or "")
        investor_id = str(getattr(field, "InvestorID", "") or "")
        user_id = str(getattr(field, "UserID", "") or "")
        if (
            broker_id != self._bound_broker_id
            or investor_id != self._bound_user_id
            or (require_user_id and user_id != self._bound_user_id)
            or (not require_user_id and user_id and user_id != self._bound_user_id)
        ):
            self._revoke_execution_gate_locked("ctp_execution_gate_native_field_identity_mismatch")
            raise CtpExecutionGateError("ctp_execution_gate_native_field_identity_mismatch")
        return user_id

    def _require_native_field_identity_snapshot_locked(
        self,
        snapshot: _ManagedOrderActionFieldSnapshot,
        *,
        require_user_id: bool,
    ) -> None:
        """Validate account fields from the same detached read as the target."""

        self._require_bound_identity_locked(require_active_front=True)
        identity = snapshot.identity
        if (
            identity.broker_id != self._bound_broker_id
            or identity.investor_id != self._bound_user_id
            or (require_user_id and snapshot.user_id != self._bound_user_id)
            or (
                not require_user_id and snapshot.user_id and snapshot.user_id != self._bound_user_id
            )
        ):
            self._revoke_execution_gate_locked("ctp_execution_gate_native_field_identity_mismatch")
            raise CtpExecutionGateError("ctp_execution_gate_native_field_identity_mismatch")

    def _invoke_public_api_request(
        self,
        name: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        """Resolve a cached public Req* callable at invocation time."""

        with self._query_state_lock:
            if self._callback_ingress is not None:
                raise CtpExecutionGateError("ctp_callback_ingress_typed_request_required")
            is_read_query = name.startswith(("ReqQry", "ReqQuery"))
            if not is_read_query:
                # Never expose native request writes through the public API
                # view.  A caller could otherwise cache ``ReqOrderInsert``
                # before the SDK installs its capability, then bypass the
                # typed final-gate check entirely.  Authentication/login
                # requests are internal lifecycle operations for the same
                # reason.
                raise CtpExecutionGateError("ctp_execution_gate_native_write_blocked")
            if self._execution_gate_capability is not None:
                # Managed callers must use the typed query methods so request
                # IDs, generation fencing and the one-query-at-a-time lock
                # cannot be bypassed through a cached native Req* handle.
                raise CtpExecutionGateError("ctp_execution_gate_raw_request_blocked")
            api = self._api
            if api is None:
                raise CtpExecutionGateError("ctp_execution_gate_native_api_unavailable")
            target = getattr(api, name)
        return target(*args, **kwargs)

    def _get_public_api_attribute(self, name: str) -> Any:
        """Resolve a non-request native attribute without storing it in the view."""

        with self._query_state_lock:
            api = self._api
            if api is None:
                raise AttributeError(name)
            return getattr(api, name)

    def _invoke_public_api_callable(
        self,
        name: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        """Fence cached non-request native callables after gate installation."""

        if name not in _CTP_PUBLIC_NATIVE_READ_CALLS:
            # This guard applies before a managed capability is installed as
            # well.  Otherwise a caller could cache/use RegisterFront, Init
            # or Release on an unmanaged API, then promote that altered native
            # session into a managed execution session later.
            raise CtpExecutionGateError("ctp_execution_gate_native_lifecycle_blocked")
        with self._query_state_lock:
            api = self._api
            if api is None:
                raise CtpExecutionGateError("ctp_execution_gate_native_api_unavailable")
            target = getattr(api, name)
            if not callable(target):
                raise TypeError(f"native API attribute {name!r} is not callable")
        return target(*args, **kwargs)

    def _execution_gate_state_locked(self) -> dict[str, Any]:
        proof = self._execution_gate_proof
        return {
            "managed": self._execution_gate_capability is not None,
            "armed": proof is not None,
            "connection_generation": (
                proof.get("connection_generation") if proof is not None else None
            ),
            "trading_day": proof.get("trading_day") if proof is not None else None,
            "instrument": proof.get("instrument") if proof is not None else None,
            "scope_version": proof.get("scope_version") if proof is not None else None,
            "authorized_instruments": (
                list(proof["authorized_instruments"]) if _is_execution_gate_bundle(proof) else None
            ),
            "environment_profile": self._execution_gate_environment_profile,
            "proof_sha256": self._execution_gate_proof_sha256,
            "revocation_reason": self._execution_gate_revocation_reason,
            "runtime_simnow_credential_binding_configured": (
                self._runtime_simnow_credential_binding is not None
            ),
            "runtime_simnow_write_verifier_configured": bool(
                self._runtime_simnow_credential_binding is not None
                and callable(self._runtime_simnow_credential_binding.write_intent_verifier)
            ),
            # Iteration 62: bt_api_py write admission recorded for the bound
            # front (environment-neutral; revalidated on every write).
            "sdk_write_admission": bool(
                self._direct_sim_admission_profile == SDK_ADMITTED_PROFILE
                and self._direct_sim_admission_is_current_locked()
            ),
        }

    def get_execution_gate_state(self) -> dict[str, Any]:
        """Return the managed native-order gate without exposing its capability."""

        with self._query_state_lock:
            return self._execution_gate_state_locked()

    def configure_runtime_simnow_credential_binding(
        self,
        capability: object,
        binding: CtpRuntimeSimNowCredentialBinding,
    ) -> dict[str, Any]:
        """Install a reviewed verifier handle for this exact runtime front pair."""

        if type(binding) is not CtpRuntimeSimNowCredentialBinding:
            raise CtpExecutionGateError("ctp_simnow_credential_binding_required")
        with self._query_state_lock:
            if (
                not _is_ctp_core_execution_authority(capability)
                or capability is not self._execution_gate_capability
            ):
                raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            if self._execution_gate_proof is not None:
                raise CtpExecutionGateError("ctp_simnow_credential_binding_requires_disarmed_gate")
            if binding.environment_profile not in _CTP_MANAGED_SIMNOW_PROFILES:
                raise CtpExecutionGateError("ctp_simnow_bounded_profile_required")
            self._validate_runtime_simnow_credential_binding_locked(binding)
            self._runtime_simnow_credential_binding = binding
            return {
                "configured": True,
                "environment_profile": binding.environment_profile,
                "connection_generation": self._connection_generation,
            }

    def _validate_runtime_simnow_credential_binding_locked(
        self,
        binding: CtpRuntimeSimNowCredentialBinding,
    ) -> None:
        """Refresh the SDK-sealed approval context and bind it to this client."""

        try:
            from bt_api_py.ctp_gate_approval_validation import (
                validate_ctp_gate_approval,
                validate_ctp_gate_selected_front,
            )

            if (
                binding.environment_profile not in _CTP_MANAGED_SIMNOW_PROFILES
                or binding.td_front != self._bound_front
                or (
                    binding.environment_profile == "config_front_pair"
                    and (
                        self._bound_md_front is None or self.ctp_env_profile != "config_front_pair"
                    )
                )
                or (self._bound_md_front is not None and binding.md_front != self._bound_md_front)
                or (
                    self.ctp_env_profile is not None
                    and binding.environment_profile != self.ctp_env_profile
                )
            ):
                raise ValueError("binding identity rejected")
            current, payload, captured, binding_fields = validate_ctp_gate_approval(
                binding,
                now_utc=lambda: datetime.now(UTC),
                parse_utc_timestamp=_parse_utc_timestamp,
            )

            expected_account = f"acct_{self._account_fingerprint}"
            expected_account_sha256 = hashlib.sha256(
                f"{self._bound_broker_id}:{self._bound_user_id}".encode("utf-8", "strict")
            ).hexdigest()
            if (
                current.get("environment_profile") != binding.environment_profile
                or current.get("account_fingerprint") != expected_account
                or expected_account_sha256[:16] != self._account_fingerprint
                or current.get("trading_day") != self._trading_day
                or current.get("connection_generation") != self._connection_generation
                or self.auto_settlement_confirm is not False
                or self._connected is not True
                or self._session_native_api is None
                or self._session_native_api is not self._api
                or self._current_login_identity_locked() is None
                or self._bound_identity_is_current(require_active_front=True) is not True
                or self._session_native_front != binding.td_front
            ):
                raise ValueError("live CTP identity changed")

            feeds = getattr(binding.owner, "exchange_feeds", None)
            if not isinstance(feeds, Mapping):
                raise ValueError("approval owner feed unavailable")
            matched_feeds = []
            for name, feed in feeds.items():
                if str(name).partition("___")[0].upper() != "CTP":
                    continue
                native_trader = getattr(feed, "_trader", None)
                if native_trader is None:
                    native_trader = getattr(feed, "trader_client", None)
                if native_trader is self:
                    matched_feeds.append((str(name), feed))
            if len(matched_feeds) != 1:
                raise ValueError("approval owner is not bound to this trader")
            exchange_name, feed = matched_feeds[0]
            test_verifier = bool(
                getattr(
                    binding.credential_binding_verifier,
                    "_is_controlled_test_verifier",
                    False,
                )
            )
            if captured.get("exchange_name") != exchange_name and not test_verifier:
                raise ValueError("approval context is bound to a different CTP feed")

            # Bind both configured fronts to the currently active feed pair.
            # The SDK address registry is not the authority for custom fronts;
            # the owner-bound verifier below authenticates the exact pair and
            # its environment/configuration at this native client boundary.
            if test_verifier:
                trader = getattr(feed, "_trader", None)
                if trader is None:
                    trader = getattr(feed, "trader_client", None)
                md_client = getattr(feed, "_md_client", None)
                front_scope = {
                    "td_front": str(getattr(trader, "front", "") or "").strip(),
                    "md_front": str(getattr(md_client, "front", "") or "").strip(),
                    "md_connection_generation": getattr(md_client, "connection_generation", None),
                    "md_stream_generation": getattr(feed, "_md_stream_generation", None),
                }
                if (
                    front_scope["td_front"]
                    != str(getattr(trader, "_bound_front", "") or "").strip()
                    or front_scope["td_front"]
                    != str(getattr(feed, "_execution_bound_td_front", "") or "").strip()
                    or front_scope["md_front"]
                    != str(getattr(feed, "_execution_bound_md_front", "") or "").strip()
                ):
                    raise ValueError("test front scope mismatch")
            else:
                front_reader = getattr(binding.owner, "_ctp_credential_binding_fronts", None)
                if not callable(front_reader):
                    raise ValueError("runtime front proof unavailable")
                front_scope = front_reader(
                    exchange_name,
                    feed,
                    current,
                    binding.credential_binding_verifier,
                    operation="configure_runtime_simnow_credential_binding",
                )
            if (
                not isinstance(front_scope, Mapping)
                or front_scope.get("td_front") != binding.td_front
                or front_scope.get("md_front") != binding.md_front
                or binding.td_front != self._bound_front
            ):
                raise ValueError("runtime-selected front pair mismatch")

            validate_ctp_gate_selected_front(
                binding,
                current=current,
                payload=payload,
                expected_account_sha256=expected_account_sha256,
                front_scope=front_scope,
                binding_fields=binding_fields,
            )
        except CtpExecutionGateError:
            raise
        except Exception as exc:
            raise CtpExecutionGateError("ctp_simnow_credential_binding_rejected") from exc

    def _require_runtime_simnow_credential_binding_locked(
        self,
        *,
        instrument_id: str,
        exchange_id: str,
        runtime_order_id: str | None = None,
        managed_intent_id: str | None = None,
        runtime_action_id: str | None = None,
        managed_cancel_intent_id: str | None = None,
    ) -> None:
        """Revalidate SimNow approval scope/HMAC at the last Python boundary."""

        binding = self._runtime_simnow_credential_binding
        if binding is None:
            raise CtpExecutionGateError("ctp_simnow_execution_not_admitted")
        try:
            if (
                not isinstance(runtime_order_id, str)
                or not runtime_order_id.startswith("bt-managed-v1:")
                or len(runtime_order_id) != len("bt-managed-v1:") + 64
                or any(char not in "0123456789abcdef" for char in runtime_order_id[14:])
                or not isinstance(managed_intent_id, str)
                or not managed_intent_id
                or managed_intent_id != managed_intent_id.strip()
                or len(managed_intent_id) > 256
                or not managed_intent_id.isascii()
                or any(not (char.isalnum() or char in "._:-") for char in managed_intent_id)
                or (
                    runtime_action_id is not None
                    and (
                        not isinstance(runtime_action_id, str)
                        or not runtime_action_id
                        or runtime_action_id != runtime_action_id.strip()
                        or len(runtime_action_id) > 256
                        or not runtime_action_id.isascii()
                        or any(not (char.isalnum() or char in "._:-") for char in runtime_action_id)
                    )
                )
                or (
                    managed_cancel_intent_id is not None
                    and (
                        not isinstance(managed_cancel_intent_id, str)
                        or not managed_cancel_intent_id
                        or managed_cancel_intent_id != managed_cancel_intent_id.strip()
                        or len(managed_cancel_intent_id) > 256
                        or not managed_cancel_intent_id.isascii()
                        or any(
                            not (char.isalnum() or char in "._:-")
                            for char in managed_cancel_intent_id
                        )
                    )
                )
            ):
                raise ValueError("managed CTP identity invalid")
            self._validate_runtime_simnow_credential_binding_locked(binding)
            from bt_api_py.ctp_gate_approval_validation import validate_ctp_gate_write_scope

            validate_ctp_gate_write_scope(
                binding,
                instrument_id=instrument_id,
                exchange_id=exchange_id,
                runtime_action_id=runtime_action_id,
                managed_cancel_intent_id=managed_cancel_intent_id,
                now_utc=lambda: datetime.now(UTC),
                parse_utc_timestamp=_parse_utc_timestamp,
            )
        except CtpExecutionGateError:
            self._revoke_execution_gate_locked("ctp_simnow_credential_binding_rejected")
            raise
        except Exception as exc:
            self._revoke_execution_gate_locked("ctp_simnow_credential_binding_rejected")
            raise CtpExecutionGateError("ctp_simnow_credential_binding_rejected") from exc

    def _consume_runtime_simnow_write_authorization_locked(
        self,
        authorization: _CtpRuntimeSimNowWriteAuthorization | None,
        *,
        capability: object,
        operation: str,
        native_field: Any,
        request_id: int,
        instrument_id: str,
        exchange_id: str,
        runtime_order_id: str | None,
        managed_intent_id: str | None,
        runtime_action_id: str | None,
        managed_cancel_intent_id: str | None,
    ) -> None:
        """Consume a SimNow grant at the final typed native request boundary."""

        if (
            not self._is_simnow_write_restricted_locked()
            or self._direct_sim_admission_is_current_locked()
        ):
            if authorization is not None:
                raise CtpExecutionGateError("ctp_simnow_write_authorization_scope_mismatch")
            return
        if (
            type(authorization) is not _CtpRuntimeSimNowWriteAuthorization
            or authorization._seal is not _CTP_SIMNOW_WRITE_AUTHORIZATION_SEAL
            or authorization._client_ref() is not self
            or authorization._capability is not capability
            or authorization._used
        ):
            raise CtpExecutionGateError("ctp_simnow_write_authorization_required")
        binding = self._runtime_simnow_credential_binding
        if (
            binding is None
            or authorization._preflight_epoch != self._execution_preflight_epoch
            or authorization._operation != operation
            or authorization._td_front != self._bound_front
            or authorization._td_front != binding.td_front
            or authorization._md_front != binding.md_front
            or authorization._environment_profile != binding.environment_profile
            or binding.environment_profile not in _CTP_MANAGED_SIMNOW_PROFILES
            or authorization._account_fingerprint != f"acct_{self._account_fingerprint}"
            or authorization._trading_day != self._trading_day
            or authorization._connection_generation != self._connection_generation
            or authorization._instrument_id != instrument_id
            or authorization._exchange_id != exchange_id
            or authorization._runtime_order_id != (runtime_order_id or "")
            or authorization._managed_intent_id != (managed_intent_id or "")
            or authorization._runtime_action_id != runtime_action_id
            or authorization._managed_cancel_intent_id != managed_cancel_intent_id
            or capability is not self._execution_gate_capability
            or not self._bound_identity_is_current(require_active_front=True)
            or not self.is_trading_ready
            or self.auto_settlement_confirm is not False
            or self._api is None
            or self._api is not self._session_native_api
        ):
            authorization._used = True
            self._revoke_execution_gate_locked("ctp_simnow_write_authorization_scope_mismatch")
            raise CtpExecutionGateError("ctp_simnow_write_authorization_scope_mismatch")
        verifier = binding.write_intent_verifier
        if not callable(verifier):
            authorization._used = True
            raise CtpExecutionGateError("ctp_simnow_write_verifier_required")

        try:
            self._validate_runtime_simnow_credential_binding_locked(binding)
            if operation == "insert":
                identity = _order_insert_identity(native_field)
                raw_volume = getattr(native_field, "VolumeTotalOriginal", None)
                if isinstance(raw_volume, bool) or type(raw_volume) is not int or raw_volume <= 0:
                    raise ValueError("native order volume invalid")
                try:
                    price = Decimal(str(getattr(native_field, "LimitPrice", "")))
                except (InvalidOperation, TypeError, ValueError):
                    raise ValueError("native limit price invalid") from None
                if not price.is_finite() or price <= 0:
                    raise ValueError("native limit price invalid")
                direction = _native_text_field(native_field, "Direction")
                offset = _native_text_field(native_field, "CombOffsetFlag")
                hedge = _native_text_field(native_field, "CombHedgeFlag")
                order_price_type = _native_text_field(native_field, "OrderPriceType")
                time_condition = _native_text_field(native_field, "TimeCondition")
                volume_condition = _native_text_field(native_field, "VolumeCondition")
                if (
                    direction not in {"0", "1"}
                    or offset not in {"0", "1", "2", "3", "4", "5", "6"}
                    or hedge not in {"1", "2", "3", "5", "6", "7"}
                    or order_price_type != "2"
                    or time_condition != "3"
                    or volume_condition != "1"
                    or identity.instrument_id != instrument_id
                    or identity.exchange_id != exchange_id
                    or identity.field_request_id != request_id
                ):
                    raise ValueError("native order fields invalid")
                operation_scope: dict[str, Any] = {
                    "order_ref": identity.order_ref,
                    "direction": direction,
                    "offset_flag": offset,
                    "hedge_flag": hedge,
                    "volume_total_original": raw_volume,
                    "limit_price": format(price.normalize(), "f"),
                    "order_price_type": order_price_type,
                    "time_condition": time_condition,
                    "volume_condition": volume_condition,
                }
            else:
                identity = _order_action_identity(native_field)
                if (
                    identity.action_flag != "0"
                    or not identity.order_action_ref
                    or not (
                        (identity.order_ref and identity.front_id and identity.session_id)
                        or (identity.order_sys_id and identity.exchange_id)
                    )
                ):
                    raise ValueError("native cancel target invalid")
                operation_scope = {
                    "order_action_ref": identity.order_action_ref,
                    "action_flag": identity.action_flag,
                    "target_order_ref": identity.order_ref,
                    "target_front_id": identity.front_id or 0,
                    "target_session_id": identity.session_id or 0,
                    "target_order_sys_id": identity.order_sys_id,
                }
            scope = MappingProxyType(
                {
                    "schema_version": "ctp-simnow-managed-write-v1",
                    "operation": operation,
                    "td_front": authorization._td_front,
                    "md_front": authorization._md_front,
                    "environment_profile": authorization._environment_profile,
                    "account_fingerprint": authorization._account_fingerprint,
                    "trading_day": authorization._trading_day,
                    "connection_generation": authorization._connection_generation,
                    "instrument_id": authorization._instrument_id,
                    "exchange_id": authorization._exchange_id,
                    "runtime_order_id": authorization._runtime_order_id,
                    "managed_intent_id": authorization._managed_intent_id,
                    "runtime_action_id": authorization._runtime_action_id,
                    "managed_cancel_intent_id": authorization._managed_cancel_intent_id,
                    "request_id": request_id,
                    "approval_id": str(binding.approval.approval_id),
                    "approval_nonce": str(binding.approval.nonce),
                    "approval_payload_sha256": str(binding.approval.payload_sha256),
                    **operation_scope,
                }
            )
            approved = verifier(scope)
        except CtpExecutionGateError:
            authorization._used = True
            raise
        except Exception as exc:
            authorization._used = True
            raise CtpExecutionGateError("ctp_simnow_write_verifier_rejected") from exc
        if approved is not True:
            authorization._used = True
            raise CtpExecutionGateError("ctp_simnow_write_verifier_rejected")
        try:
            # The risk callback is trusted application code but may take time.
            # Refresh the signed environment/account/front binding once more
            # after it returns, immediately before native dispatch.
            self._validate_runtime_simnow_credential_binding_locked(binding)
        except CtpExecutionGateError:
            authorization._used = True
            raise
        authorization._used = True

    def configure_execution_gate(self, capability: object) -> dict[str, Any]:
        """Install the SDK-owned opaque capability and start disarmed."""

        if not _is_ctp_core_execution_authority(capability):
            raise CtpExecutionGateError("ctp_execution_gate_capability_required")
        with self._query_state_lock:
            installed = self._execution_gate_capability
            if installed is not None and installed is not capability:
                raise CtpExecutionGateError("ctp_execution_gate_already_configured")
            if installed is None:
                self._execution_gate_capability = capability
                self._execution_gate_proof = None
                self._execution_gate_proof_sha256 = None
                self._execution_gate_environment_profile = None
                self._execution_gate_strategy_identity_sha256 = None
                self._execution_gate_cycle_id = None
                self._execution_gate_revocation_reason = None
            return self._execution_gate_state_locked()

    def _issue_execution_authorization_for_core(
        self,
        capability: object,
        proof: Mapping[str, Any],
        *,
        environment_profile: str,
        environment_verified: bool,
        strategy_identity_sha256: str,
        execution_cycle_id: str,
    ) -> object:
        """Create one native arm grant after the core has checked preflight.

        This intentionally private method is the only mapping-to-grant bridge.
        ``arm_execution_gate`` itself accepts the returned opaque grant, never
        a caller-provided proof mapping.  The grant is consumed by its first
        arm attempt, including a failed context check.
        """

        with self._query_state_lock:
            self._reject_official_simnow_write_locked()
            if not _is_ctp_core_execution_authority(capability):
                raise CtpExecutionGateError("ctp_execution_gate_capability_required")
            if capability is not self._execution_gate_capability:
                raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            self._require_bound_identity_locked(require_active_front=True)
            normalized, _proof_sha256 = _execution_gate_proof(proof)
            profile = str(environment_profile or "").strip()
            if self.auto_settlement_confirm is not False:
                raise CtpExecutionGateError("ctp_execution_gate_auto_settlement_confirm_enabled")
            if not self.is_trading_ready:
                raise CtpExecutionGateError("ctp_execution_gate_session_not_trading_ready")
            if (
                environment_verified is not True
                or not profile
                or profile != normalized["environment_profile"]
                or normalized["connection_generation"] != self._connection_generation
                or normalized["account_fingerprint"] != f"acct_{self._account_fingerprint}"
                or normalized["trading_day"] != self._trading_day
                or self._api is None
                or self._api is not self._session_native_api
            ):
                raise CtpExecutionGateError("ctp_execution_gate_authorization_context_mismatch")
            if (
                not isinstance(strategy_identity_sha256, str)
                or len(strategy_identity_sha256) != 64
                or any(char not in "0123456789abcdef" for char in strategy_identity_sha256)
                or not isinstance(execution_cycle_id, str)
                or not execution_cycle_id
                or execution_cycle_id != execution_cycle_id.strip()
                or len(execution_cycle_id) > 128
            ):
                raise CtpExecutionGateError("ctp_execution_gate_authorization_identity_invalid")
            return _CtpExecutionAuthorization(
                client=self,
                capability=capability,
                proof=normalized,
                environment_profile=profile,
                strategy_identity_sha256=strategy_identity_sha256,
                execution_cycle_id=execution_cycle_id,
                preflight_epoch=self._execution_preflight_epoch,
            )

    def _issue_settlement_authorization_for_core(
        self,
        capability: object,
        *,
        environment_profile: str,
        environment_verified: bool,
        scope: str = "settlement_confirmation",
        budget: int = 1,
        observation_check: Callable[[], None] | None = None,
        observation_consume: Callable[[], None] | None = None,
    ) -> object:
        """Create one independent, account/day/generation-bound write grant."""

        with self._query_state_lock:
            self._reject_official_simnow_write_locked()
            if not _is_ctp_core_execution_authority(capability):
                raise CtpExecutionGateError("ctp_execution_gate_capability_required")
            if capability is not self._execution_gate_capability:
                raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            self._require_bound_identity_locked(require_active_front=True)
            profile = str(environment_profile or "").strip()
            if self.auto_settlement_confirm is not False:
                raise CtpExecutionGateError("ctp_execution_gate_auto_settlement_confirm_enabled")
            if (
                environment_verified is not True
                or not profile
                or self._execution_gate_proof is not None
                or not self.is_read_only_ready
                or self._connection_generation <= 0
                or not self._trading_day
                or self._api is None
                or self._api is not self._session_native_api
                or scope != "settlement_confirmation"
                or type(budget) is not int
                or budget != 1
                or ((observation_check is None) != (observation_consume is None))
                or (profile == SDK_ADMITTED_PROFILE and observation_check is None)
                or (observation_check is not None and not callable(observation_check))
                or (observation_consume is not None and not callable(observation_consume))
            ):
                raise CtpExecutionGateError("ctp_settlement_authorization_context_mismatch")
            if observation_check is not None:
                observation_check()
            return _CtpSettlementAuthorization(
                client=self,
                capability=capability,
                account_fingerprint=f"acct_{self._account_fingerprint}",
                trading_day=self._trading_day,
                connection_generation=self._connection_generation,
                environment_profile=profile,
                scope=scope,
                budget=budget,
                observation_check=observation_check,
                observation_consume=observation_consume,
            )

    def _issue_execution_authorization_for_test(
        self,
        capability: object,
        proof: Mapping[str, Any],
        *,
        strategy_identity_sha256: str = "0" * 64,
        execution_cycle_id: str = "controlled-test-cycle",
    ) -> object:
        """Explicit offline-only issuer for native contract tests.

        It remains private and requires the separately marked test authority.
        ``arm_execution_gate`` itself never accepts a proof mapping, including
        in tests, so production and fixture call paths exercise the same
        opaque one-shot consumption boundary.
        """

        if not _is_ctp_test_execution_authority(capability):
            raise CtpExecutionGateError("ctp_execution_gate_authorization_required")
        profile = str(proof.get("environment_profile") or "").strip()
        return self._issue_execution_authorization_for_core(
            capability,
            proof,
            environment_profile=profile,
            environment_verified=True,
            strategy_identity_sha256=strategy_identity_sha256,
            execution_cycle_id=execution_cycle_id,
        )

    def _issue_settlement_authorization_for_test(
        self,
        capability: object,
        *,
        environment_profile: str = "controlled-test-environment",
    ) -> object:
        """Explicit offline-only issuer for a single settlement write."""

        if not _is_ctp_test_execution_authority(capability):
            raise CtpExecutionGateError("ctp_settlement_authorization_required")
        return self._issue_settlement_authorization_for_core(
            capability,
            environment_profile=environment_profile,
            environment_verified=True,
        )

    def _revoke_execution_gate_locked(self, reason: Any) -> None:
        if self._execution_gate_capability is None:
            return
        # A revocation must invalidate every independently issued, unconsumed
        # arm grant from this native preflight.  The issuer permits more than
        # one opaque grant for controlled core workflows, so clearing only the
        # currently armed proof would otherwise leave a sibling grant usable
        # on the same account/day/generation.
        self._execution_preflight_epoch = getattr(self, "_execution_preflight_epoch", 0) + 1
        self._execution_gate_proof = None
        self._execution_gate_proof_sha256 = None
        self._execution_gate_environment_profile = None
        self._execution_gate_strategy_identity_sha256 = None
        self._execution_gate_cycle_id = None
        self._execution_gate_native_api = None
        self._runtime_simnow_credential_binding = None
        self._execution_gate_revocation_reason = _execution_gate_reason(reason)

    def _require_execution_write_locked(
        self,
        capability: object | None,
        instrument: Any,
        exchange_id: Any = None,
        *,
        operation: str | None = None,
        runtime_order_id: str | None = None,
        managed_intent_id: str | None = None,
        runtime_action_id: str | None = None,
        managed_cancel_intent_id: str | None = None,
    ) -> _CtpRuntimeSimNowWriteAuthorization | None:
        if (
            self._execution_gate_environment_profile == SDK_ADMITTED_PROFILE
            or self._direct_sim_admission_is_current_locked()
        ) and any(
            value is not None
            for value in (
                runtime_order_id,
                managed_intent_id,
                runtime_action_id,
                managed_cancel_intent_id,
            )
        ):
            raise CtpExecutionGateError("ctp_sdk_managed_identity_forbidden")
        if (
            self._is_simnow_write_restricted_locked()
            and not self._direct_sim_admission_is_current_locked()
        ):
            if operation not in {"insert", "cancel"}:
                raise CtpExecutionGateError("ctp_simnow_managed_operation_required")
            if operation == "insert" and (
                runtime_action_id is not None or managed_cancel_intent_id is not None
            ):
                raise CtpExecutionGateError("ctp_simnow_managed_operation_scope_mismatch")
            if operation == "cancel" and (not runtime_action_id or not managed_cancel_intent_id):
                raise CtpExecutionGateError("ctp_simnow_managed_operation_scope_mismatch")
            installed = self._execution_gate_capability
            if (
                not _is_ctp_core_execution_authority(capability)
                or installed is None
                or capability is not installed
            ):
                raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            self._require_bound_identity_locked(require_active_front=True)
            if (
                self.auto_settlement_confirm is not False
                or not self.is_trading_ready
                or self._api is None
                or self._api is not self._session_native_api
            ):
                raise CtpExecutionGateError("ctp_execution_gate_session_not_trading_ready")
            self._require_runtime_simnow_credential_binding_locked(
                instrument_id=str(instrument or ""),
                exchange_id=str(exchange_id or ""),
                runtime_order_id=runtime_order_id,
                managed_intent_id=managed_intent_id,
                runtime_action_id=runtime_action_id,
                managed_cancel_intent_id=managed_cancel_intent_id,
            )
            binding = self._runtime_simnow_credential_binding
            if binding is None:
                raise CtpExecutionGateError("ctp_simnow_execution_not_admitted")
            canonical_instrument = canonical_ctp_instrument(instrument, exchange_id)
            if not canonical_instrument:
                raise CtpExecutionGateError("ctp_execution_gate_instrument_mismatch")
            return _CtpRuntimeSimNowWriteAuthorization(
                client=self,
                capability=capability,
                operation=operation,
                binding=binding,
                instrument_id=str(instrument or ""),
                exchange_id=str(exchange_id or ""),
                runtime_order_id=str(runtime_order_id or ""),
                managed_intent_id=str(managed_intent_id or ""),
                runtime_action_id=runtime_action_id,
                managed_cancel_intent_id=managed_cancel_intent_id,
                preflight_epoch=self._execution_preflight_epoch,
            )
        installed = self._execution_gate_capability
        if installed is None:
            raise CtpExecutionGateError("ctp_execution_gate_capability_required")
        if capability is not installed:
            raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
        self._require_bound_identity_locked(require_active_front=True)
        proof = self._execution_gate_proof
        if proof is None:
            raise CtpExecutionGateError("ctp_execution_gate_unarmed")
        mismatches = (
            (
                self._api is None
                or self._api is not self._execution_gate_native_api
                or self._api is not self._session_native_api,
                "ctp_execution_gate_native_api_mismatch",
            ),
            (
                self._connection_generation != proof["connection_generation"],
                "ctp_execution_gate_connection_generation_mismatch",
            ),
            (
                f"acct_{self._account_fingerprint}" != proof["account_fingerprint"],
                "ctp_execution_gate_account_fingerprint_mismatch",
            ),
            (
                self._trading_day != proof["trading_day"],
                "ctp_execution_gate_trading_day_mismatch",
            ),
            (
                not self.is_trading_ready,
                "ctp_execution_gate_session_not_trading_ready",
            ),
            (
                _canonical_execution_gate_instrument(
                    proof,
                    instrument,
                    exchange_id,
                    native_wire=True,
                )
                not in _execution_gate_instruments(proof),
                "ctp_execution_gate_instrument_mismatch",
            ),
        )
        for mismatched, code in mismatches:
            if mismatched:
                self._revoke_execution_gate_locked(code)
                raise CtpExecutionGateError(code)

    def require_execution_write(
        self,
        capability: object | None,
        instrument: Any,
        exchange_id: Any = None,
    ) -> None:
        """Reject a managed order write before request IDs or native calls change."""

        with self._query_state_lock:
            self._require_execution_write_locked(capability, instrument, exchange_id)

    def arm_execution_gate(
        self,
        capability: object,
        authorization: object,
        *,
        _environment_profile: object | None = None,
        _environment_verified: object = False,
    ) -> dict[str, Any]:
        """Consume one core-issued grant to bind native order writes.

        A proof mapping is intentionally rejected here.  Public session state
        and its hashes are evidence only; they cannot establish a native write
        permission without the private, one-shot authorization created by the
        core-owned issuer above.
        """

        with self._query_state_lock:
            self._reject_official_simnow_write_locked()
            if (
                not _is_ctp_core_execution_authority(capability)
                or capability is not self._execution_gate_capability
            ):
                raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            try:
                if (
                    type(authorization) is not _CtpExecutionAuthorization
                    or authorization._seal is not _CTP_EXECUTION_AUTHORIZATION_SEAL
                    or authorization._client_ref() is not self
                    or authorization._capability is not capability
                    or authorization._used
                ):
                    raise CtpExecutionGateError("ctp_execution_gate_authorization_required")
                self._require_bound_identity_locked(require_active_front=True)
                normalized, proof_sha256 = _execution_gate_proof(authorization._proof)
                profile = authorization._environment_profile
                if (
                    authorization._preflight_epoch != self._execution_preflight_epoch
                    or not profile
                    or profile != normalized["environment_profile"]
                    or _environment_verified is not True
                    or str(_environment_profile or "").strip() != profile
                ):
                    raise CtpExecutionGateError("ctp_execution_gate_environment_profile_mismatch")
                if self.auto_settlement_confirm is not False:
                    raise CtpExecutionGateError(
                        "ctp_execution_gate_auto_settlement_confirm_enabled"
                    )
                if normalized["connection_generation"] != self._connection_generation:
                    raise CtpExecutionGateError("ctp_execution_gate_connection_generation_mismatch")
                if normalized["account_fingerprint"] != f"acct_{self._account_fingerprint}":
                    raise CtpExecutionGateError("ctp_execution_gate_account_fingerprint_mismatch")
                if normalized["trading_day"] != self._trading_day:
                    raise CtpExecutionGateError("ctp_execution_gate_trading_day_mismatch")
                if self._api is None or self._api is not self._session_native_api:
                    raise CtpExecutionGateError("ctp_execution_gate_native_api_mismatch")
                if not self.is_trading_ready:
                    raise CtpExecutionGateError("ctp_execution_gate_session_not_trading_ready")
                if self._execution_gate_proof is not None:
                    raise CtpExecutionGateError("ctp_execution_gate_already_armed")
            except CtpExecutionGateError as exc:
                if type(authorization) is _CtpExecutionAuthorization:
                    authorization._used = True
                self._revoke_execution_gate_locked(exc.code)
                raise
            authorization._used = True
            self._execution_gate_proof = normalized
            self._execution_gate_proof_sha256 = proof_sha256
            self._execution_gate_environment_profile = profile
            self._execution_gate_strategy_identity_sha256 = authorization._strategy_identity_sha256
            self._execution_gate_cycle_id = authorization._execution_cycle_id
            self._execution_gate_native_api = self._api
            self._execution_gate_revocation_reason = None
            return self._execution_gate_state_locked()

    def disarm_execution_gate(
        self,
        capability: object,
        reason: str = "execution_arm_revoked",
    ) -> dict[str, Any]:
        """Idempotently revoke managed native order writes."""

        with self._query_state_lock:
            if capability is not self._execution_gate_capability:
                raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            bounded_reason = _execution_gate_reason(reason)
            if self._execution_gate_proof is not None:
                self._revoke_execution_gate_locked(bounded_reason)
            else:
                # An explicit disarm is also a revocation boundary when no
                # proof is currently armed: sibling opaque grants may still
                # exist and must require a new preflight.
                self._execution_preflight_epoch = getattr(self, "_execution_preflight_epoch", 0) + 1
                if self._execution_gate_revocation_reason is None:
                    self._execution_gate_revocation_reason = bounded_reason
            return self._execution_gate_state_locked()

    def arm_execution_for_registered_sim(
        self,
        *,
        instrument_id: str,
        exchange_id: str = "",
        md_front: str = "",
        strategy_identity_sha256: str,
        execution_cycle_id: str,
        preflight_sha256: str,
        settlement_timeout: float = 15.0,
    ) -> tuple[object, dict[str, Any]]:
        """Arm native order writes for a frozen simulation front.

        This is the typed admission entry for direct (non-SDK-managed) CTP
        callers that run against a *simulation* front whose endpoint pair is
        frozen in ``ctp_env_selector``: either a registered broker simulation
        or an official SimNow whitelist pair.  It grants the same invariants
        the SimNow demo path grants — bound identity, settlement-confirm
        disabled, a trading-ready session, a one-shot arm, and per-write
        revalidation — and can never arm a production front because the
        session's TD front must match a frozen registry entry exactly.

        Sequence (each step fail-closed):
          1. prove bound identity + registered front pair (disarmed);
          2. install the core capability;
          3. if the session is not trading-ready yet, submit the explicitly
             authorized settlement confirmation and verify the server
             readback (settlement grants require a disarmed gate);
          4. issue the one-shot execution authorization and arm.

        Returns ``(capability, gate_state)``; the opaque capability must be
        passed to ``submit_order_insert``/``submit_order_action``.  Arming is
        idempotent while the current arm already authorizes the instrument.
        """
        from bt_api_ctp.ctp_env_selector import (
            official_simnow_profile_for_td_front,
            registered_broker_sim_profile_for_td_front,
            verify_official_simnow_profile,
            verify_registered_broker_sim_profile,
        )

        def _require_hash(value: Any, code: str) -> str:
            text = str(value or "").strip().lower()
            if len(text) != 64 or any(char not in "0123456789abcdef" for char in text):
                raise CtpExecutionGateError(code)
            return text

        # ---- Phase 1: identity/environment proof, capability, idempotency ----
        with self._query_state_lock:
            self._require_bound_identity_locked(require_active_front=True)
            profile = registered_broker_sim_profile_for_td_front(self._bound_front)
            official_simnow = False
            if not profile:
                profile = official_simnow_profile_for_td_front(self._bound_front)
                official_simnow = bool(profile)
            if not profile:
                raise CtpExecutionGateError("ctp_execution_gate_environment_unverified")
            if md_front:
                pair_ok = (
                    verify_official_simnow_profile(self._bound_front, md_front, profile)
                    if official_simnow
                    else verify_registered_broker_sim_profile(self._bound_front, md_front, profile)
                )
                if not pair_ok:
                    raise CtpExecutionGateError("ctp_execution_gate_environment_unverified")
            self._direct_sim_admission_profile = profile
            if self.auto_settlement_confirm is not False:
                raise CtpExecutionGateError("ctp_execution_gate_auto_settlement_confirm_enabled")

            instrument = canonical_ctp_instrument(instrument_id, exchange_id)
            if not instrument:
                raise CtpExecutionGateError("ctp_execution_gate_invalid_proof")

            capability = self._execution_gate_capability
            if capability is None:
                capability = _issue_ctp_execution_authority_for_core()
                self.configure_execution_gate(capability)
            if (
                self._execution_gate_proof is not None
                and self._execution_gate_revocation_reason is None
                and self._execution_gate_environment_profile == profile
                and instrument in _execution_gate_instruments(self._execution_gate_proof)
            ):
                return capability, dict(self._execution_gate_state_locked())

        # ---- Phase 2: settlement confirmation (needs a disarmed gate) ----
        # Both calls wait on server callbacks, so they must not run under the
        # query lock.
        if not self.is_trading_ready:
            with self._query_state_lock:
                settlement_authorization = self._issue_settlement_authorization_for_core(
                    capability,
                    environment_profile=profile,
                    environment_verified=True,
                )
            confirmed = self.confirm_settlement(
                max(float(settlement_timeout), 0.0),
                _execution_capability=capability,
                _settlement_authorization=settlement_authorization,
                _settlement_environment_profile=profile,
                _settlement_environment_verified=True,
            )
            if confirmed:
                self.verify_settlement_confirmation(timeout=max(float(settlement_timeout), 0.0))
            if not self.is_trading_ready:
                raise CtpExecutionGateError("ctp_execution_gate_settlement_not_confirmed")

        # ---- Phase 3: one-shot execution authorization + arm ----
        with self._query_state_lock:
            self._require_bound_identity_locked(require_active_front=True)
            resolved_profile = registered_broker_sim_profile_for_td_front(self._bound_front)
            if not resolved_profile:
                resolved_profile = official_simnow_profile_for_td_front(self._bound_front)
            if resolved_profile != profile:
                raise CtpExecutionGateError("ctp_execution_gate_environment_unverified")
            if not self.is_trading_ready:
                raise CtpExecutionGateError("ctp_execution_gate_session_not_trading_ready")

            preflight = _require_hash(preflight_sha256, "ctp_execution_gate_invalid_proof")
            strategy_identity = _require_hash(
                strategy_identity_sha256,
                "ctp_execution_gate_authorization_identity_invalid",
            )
            cycle_id = str(execution_cycle_id or "").strip()
            if not cycle_id or cycle_id != execution_cycle_id or len(cycle_id) > 128:
                raise CtpExecutionGateError("ctp_execution_gate_authorization_identity_invalid")

            native_digest = self._registered_sim_file_digest(
                "bt_api_ctp.ctp._ctp", "ctp_execution_gate_sim_measurement_unavailable"
            )
            package_digest = self._registered_sim_file_digest(
                "bt_api_ctp.ctp.client", "ctp_execution_gate_sim_measurement_unavailable"
            )
            source_digest = self._registered_sim_file_digest(
                "bt_api_ctp.ctp_env_selector",
                "ctp_execution_gate_sim_measurement_unavailable",
            )
            receipt = hashlib.sha256(
                "|".join(
                    (
                        "registered-sim",
                        strategy_identity,
                        cycle_id,
                        profile,
                        instrument,
                        str(self._trading_day),
                        str(self._connection_generation),
                    )
                ).encode("utf-8")
            ).hexdigest()
            dependency_digest = hashlib.sha256(
                (native_digest + package_digest + source_digest).encode("ascii")
            ).hexdigest()
            proof = {
                "account_fingerprint": f"acct_{self._account_fingerprint}",
                "trading_day": self._trading_day,
                "instrument": instrument,
                "connection_generation": self._connection_generation,
                "environment_profile": profile,
                "preflight_sha256": preflight,
                "receipt_sha256": receipt,
                "native_sha256": native_digest,
                "ctp_package_sha256": package_digest,
                "source_hashes_sha256": source_digest,
                "dependency_hashes_sha256": dependency_digest,
            }
            authorization = self._issue_execution_authorization_for_core(
                capability,
                proof,
                environment_profile=profile,
                environment_verified=True,
                strategy_identity_sha256=strategy_identity,
                execution_cycle_id=cycle_id,
            )
            state = self.arm_execution_gate(
                capability,
                authorization,
                _environment_profile=profile,
                _environment_verified=True,
            )
            return capability, dict(state)

    # ------------------------------------------------------------------
    # Iteration 62: SDK write admission (environment-neutral, D62-01/02)
    # ------------------------------------------------------------------

    def record_sdk_write_admission(self) -> None:
        """Record that bt_api_py write admission admitted writes for this session.

        The SDK made the admission decision; this provider only records the
        bound TD front it applies to.  No front registry is consulted: the
        same code path serves simulation and production accounts (D62-01).
        The record is revalidated on every write against the bound front.
        """

        with self._query_state_lock:
            self._require_bound_identity_locked(require_active_front=True)
            if self.auto_settlement_confirm is not False:
                raise CtpExecutionGateError("ctp_execution_gate_auto_settlement_confirm_enabled")
            self._sdk_admitted_front = self._bound_front
            self._direct_sim_admission_profile = SDK_ADMITTED_PROFILE

    def clear_sdk_write_admission(self) -> None:
        with self._query_state_lock:
            if self._direct_sim_admission_profile == SDK_ADMITTED_PROFILE:
                self._direct_sim_admission_profile = None
            self._sdk_admitted_front = None

    def login_clock_observation(self) -> dict[str, Any]:
        """Exchange clocks from the last login response plus local receive instants."""

        with self._query_state_lock:
            return {
                "exchange_times": dict(self._login_exchange_times),
                "local_received_ns": self._login_local_received_ns,
                "local_monotonic_ns": self._login_local_monotonic_ns,
                "trading_day": self._trading_day,
                "connection_generation": self._connection_generation,
            }

    def confirm_settlement_for_sdk_admission(
        self,
        capability: object,
        *,
        observation_check: Callable[[], None],
        observation_consume: Callable[[], None],
        timeout: float = 15.0,
    ) -> bool:
        """Confirm today's settlement after SDK admission (D62-20).

        Requires :meth:`record_sdk_write_admission` and a disarmed gate holding
        ``capability``.  Returns True only after the server readback shows the
        confirmation for this account and trading day.
        """

        with self._query_state_lock:
            if not self._direct_sim_admission_is_current_locked():
                raise CtpExecutionGateError("ctp_execution_gate_environment_unverified")
            if not callable(observation_check) or not callable(observation_consume):
                raise CtpExecutionGateError("ctp_settlement_authorization_required")
            observation_check()
            original_scope = (
                self._connection_generation,
                self._account_fingerprint,
                self._trading_day,
                self._api,
                self._spi,
            )
            settlement_authorization = self._issue_settlement_authorization_for_core(
                capability,
                environment_profile=SDK_ADMITTED_PROFILE,
                environment_verified=True,
                observation_check=observation_check,
                observation_consume=observation_consume,
            )
            if (
                self._settlement_state == "confirmed"
                and not self._has_current_settlement_readback_locked()
            ):
                self._settlement_state = "not_requested"
        confirmed = self.confirm_settlement(
            max(float(timeout), 0.0),
            _execution_capability=capability,
            _settlement_authorization=settlement_authorization,
            _settlement_environment_profile=SDK_ADMITTED_PROFILE,
            _settlement_environment_verified=True,
        )
        if confirmed:
            with self._query_state_lock:
                if (
                    (self._connection_generation, self._account_fingerprint, self._trading_day)
                    != original_scope[:3]
                    or self._api is not original_scope[3]
                    or self._spi is not original_scope[4]
                ):
                    return False
            readback = self._read_direct_settlement_status(timeout=max(float(timeout), 0.0))
            with self._query_state_lock:
                return bool(
                    readback == "confirmed"
                    and (self._connection_generation, self._account_fingerprint, self._trading_day)
                    == original_scope[:3]
                    and self._api is original_scope[3]
                    and self._spi is original_scope[4]
                    and self.is_trading_ready
                )
        return False

    def arm_execution_for_sdk_admission(
        self,
        *,
        capability: object,
        instrument_id: str,
        exchange_id: str,
        strategy_identity_sha256: str,
        execution_cycle_id: str,
        preflight_sha256: str,
    ) -> dict[str, Any]:
        """Arm native writes for one instrument after SDK admission.

        Same native invariants as :meth:`arm_execution_for_registered_sim`
        (bound identity, trading-ready session, one-shot authorization,
        per-write revalidation) without any front registry decision: the SDK
        already decided admission.  Settlement must be confirmed beforehand
        (:meth:`confirm_settlement_for_sdk_admission`).
        """

        def _require_hash(value: Any, code: str) -> str:
            text = str(value or "").strip().lower()
            if len(text) != 64 or any(char not in "0123456789abcdef" for char in text):
                raise CtpExecutionGateError(code)
            return text

        with self._query_state_lock:
            self._require_bound_identity_locked(require_active_front=True)
            if not self._direct_sim_admission_is_current_locked():
                raise CtpExecutionGateError("ctp_execution_gate_environment_unverified")
            if self.auto_settlement_confirm is not False:
                raise CtpExecutionGateError("ctp_execution_gate_auto_settlement_confirm_enabled")
            instrument = canonical_ctp_instrument(instrument_id, exchange_id)
            if not instrument:
                raise CtpExecutionGateError("ctp_execution_gate_invalid_proof")
            if self._execution_gate_capability is not capability:
                raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            if (
                self._execution_gate_proof is not None
                and self._execution_gate_revocation_reason is None
                and self._execution_gate_environment_profile == SDK_ADMITTED_PROFILE
                and instrument in _execution_gate_instruments(self._execution_gate_proof)
            ):
                return dict(self._execution_gate_state_locked())
            if not self.is_trading_ready:
                raise CtpExecutionGateError("ctp_execution_gate_session_not_trading_ready")
            preflight = _require_hash(preflight_sha256, "ctp_execution_gate_invalid_proof")
            strategy_identity = _require_hash(
                strategy_identity_sha256,
                "ctp_execution_gate_authorization_identity_invalid",
            )
            cycle_id = str(execution_cycle_id or "").strip()
            if not cycle_id or cycle_id != execution_cycle_id or len(cycle_id) > 128:
                raise CtpExecutionGateError("ctp_execution_gate_authorization_identity_invalid")
            native_digest = self._registered_sim_file_digest(
                "bt_api_ctp.ctp._ctp", "ctp_execution_gate_sim_measurement_unavailable"
            )
            package_digest = self._registered_sim_file_digest(
                "bt_api_ctp.ctp.client", "ctp_execution_gate_sim_measurement_unavailable"
            )
            source_digest = self._registered_sim_file_digest(
                "bt_api_ctp.ctp_env_selector",
                "ctp_execution_gate_sim_measurement_unavailable",
            )
            receipt = hashlib.sha256(
                "|".join(
                    (
                        SDK_ADMITTED_PROFILE,
                        strategy_identity,
                        cycle_id,
                        instrument,
                        str(self._trading_day),
                        str(self._connection_generation),
                    )
                ).encode("utf-8")
            ).hexdigest()
            dependency_digest = hashlib.sha256(
                (native_digest + package_digest + source_digest).encode("ascii")
            ).hexdigest()
            proof = {
                "account_fingerprint": f"acct_{self._account_fingerprint}",
                "trading_day": self._trading_day,
                "instrument": instrument,
                "connection_generation": self._connection_generation,
                "environment_profile": SDK_ADMITTED_PROFILE,
                "preflight_sha256": preflight,
                "receipt_sha256": receipt,
                "native_sha256": native_digest,
                "ctp_package_sha256": package_digest,
                "source_hashes_sha256": source_digest,
                "dependency_hashes_sha256": dependency_digest,
            }
            authorization = self._issue_execution_authorization_for_core(
                capability,
                proof,
                environment_profile=SDK_ADMITTED_PROFILE,
                environment_verified=True,
                strategy_identity_sha256=strategy_identity,
                execution_cycle_id=cycle_id,
            )
            state = self.arm_execution_gate(
                capability,
                authorization,
                _environment_profile=SDK_ADMITTED_PROFILE,
                _environment_verified=True,
            )
            return dict(state)

    @staticmethod
    def _registered_sim_file_digest(module_name: str, error_code: str) -> str:
        """Measure one shipped module file for the registered-sim proof."""
        module = sys.modules.get(module_name)
        if module is None:
            import importlib

            try:
                module = importlib.import_module(module_name)
            except Exception as exc:  # pragma: no cover - measurement is optional at import time
                raise CtpExecutionGateError(error_code) from exc
        path = getattr(module, "__file__", "")
        if not path or not os.path.isfile(path):
            raise CtpExecutionGateError(error_code)
        digest = hashlib.sha256()
        try:
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(chunk)
        except OSError as exc:
            raise CtpExecutionGateError(error_code) from exc
        return digest.hexdigest()

    def submit_order_insert(
        self,
        field: Any,
        request_id: int,
        *,
        execution_capability: object | None = None,
        runtime_order_id: str | None = None,
        managed_intent_id: str | None = None,
        _prepared_place_pre_dispatch: Callable[[], None] | None = None,
        _prepared_place_dispatch_outcome: _CtpNativeRequestDispatchOutcome | None = None,
    ) -> Any:
        """Submit one order and retain its exact native callback evidence."""

        if (_prepared_place_pre_dispatch is None) != (_prepared_place_dispatch_outcome is None):
            raise CtpExecutionGateError("ctp_prepared_place_hook_invalid")
        if _prepared_place_pre_dispatch is not None and (
            not callable(_prepared_place_pre_dispatch)
            or type(_prepared_place_dispatch_outcome) is not _CtpNativeRequestDispatchOutcome
            or _prepared_place_dispatch_outcome.native_call_started is not False
        ):
            raise CtpExecutionGateError("ctp_prepared_place_hook_invalid")

        with self._query_state_lock:
            if self._callback_ingress is not None:
                raise CtpExecutionGateError("ctp_managed_native_call_lease_required")
            authorization = self._require_execution_write_locked(
                execution_capability,
                getattr(field, "InstrumentID", ""),
                getattr(field, "ExchangeID", ""),
                operation="insert",
                runtime_order_id=runtime_order_id,
                managed_intent_id=managed_intent_id,
            )
            native_field_user_id = self._require_native_field_identity_locked(
                field, require_user_id=True
            )
            api = self._api
            if api is None:
                raise CtpExecutionGateError("ctp_execution_gate_native_api_unavailable")
            if type(request_id) is not int or request_id <= 0:
                raise CtpExecutionGateError("ctp_execution_gate_order_insert_request_id_invalid")
            if type(getattr(field, "RequestID", None)) is not int:
                raise CtpExecutionGateError(
                    "ctp_execution_gate_order_insert_field_request_id_invalid"
                )
            identity = _order_insert_identity(field)
            if identity.field_request_id != request_id:
                raise CtpExecutionGateError(
                    "ctp_execution_gate_order_insert_field_request_id_mismatch"
                )
            if not identity.order_ref:
                raise CtpExecutionGateError("ctp_execution_gate_order_insert_order_ref_missing")
            if not all(
                (
                    identity.broker_id,
                    identity.investor_id,
                    identity.user_id,
                    identity.instrument_id,
                    identity.exchange_id,
                )
            ):
                raise CtpExecutionGateError(
                    "ctp_execution_gate_order_insert_native_identity_incomplete"
                )
            if (
                type(self._connection_generation) is not int
                or self._connection_generation <= 0
                or type(self._trading_day) is not str
                or len(self._trading_day) != 8
                or not self._trading_day.isascii()
                or not self._trading_day.isdigit()
            ):
                raise CtpExecutionGateError(
                    "ctp_execution_gate_order_insert_session_identity_incomplete"
                )
            key = (request_id, identity.order_ref)
            if key in self._order_insert_history:
                raise CtpExecutionGateError(
                    "ctp_execution_gate_order_insert_request_identity_reused"
                )
            if any(
                known_request_id == request_id for known_request_id, _ in self._order_insert_history
            ):
                raise CtpExecutionGateError("ctp_execution_gate_order_insert_request_id_reused")
            direct_authorization = (
                None
                if authorization is not None
                else self._mint_direct_native_write_authorization_locked(
                    capability=execution_capability,
                    api=api,
                    operation="insert",
                    instrument_id=identity.instrument_id,
                    exchange_id=identity.exchange_id,
                    request_id=request_id,
                    native_field=field,
                    field_identity=identity,
                    user_id=native_field_user_id,
                )
            )
        dispatch_outcome = (
            _CtpNativeRequestDispatchOutcome()
            if _prepared_place_dispatch_outcome is None
            else _prepared_place_dispatch_outcome
        )
        attempt_evidence: CtpOrderInsertEvidence | None = None
        attempt_count_recorded = False

        def record_dispatch() -> None:
            nonlocal attempt_evidence, attempt_count_recorded
            # Called under the final native-request lock only after the
            # SimNow verifier has accepted the exact outgoing field.
            if key in self._order_insert_history or any(
                known_request_id == request_id for known_request_id, _ in self._order_insert_history
            ):
                raise CtpExecutionGateError("ctp_execution_gate_order_insert_request_id_reused")
            if _prepared_place_pre_dispatch is not None:
                _prepared_place_pre_dispatch()
            evidence = CtpOrderInsertEvidence(
                request_id=request_id,
                order_ref=identity.order_ref,
                status="unknown",
                account_fingerprint=f"acct_{self._account_fingerprint}",
                trading_day=self._trading_day,
                connection_generation=self._connection_generation,
                instrument_id=identity.instrument_id,
                exchange_id=identity.exchange_id,
                evidence_source="",
                callback_received=False,
                evidence_received=False,
                error_code=None,
                error_message="",
                reason="awaiting_native_callback",
                submitted_at_utc=datetime.now(UTC),
                observed_at_utc=None,
                submit_code=None,
            )
            self._order_insert_history[key] = evidence
            attempt_evidence = evidence
            self._order_insert_identities[key] = identity
            self._record_request("order_insert")
            attempt_count_recorded = True

        try:
            result = self._invoke_session_native_request(
                api,
                "ReqOrderInsert",
                field,
                request_id,
                simnow_write_authorization=authorization,
                direct_write_authorization=direct_authorization,
                dispatch_outcome=dispatch_outcome,
                pre_dispatch=record_dispatch,
            )
        except BaseException:
            with self._query_state_lock:
                if (
                    not dispatch_outcome.native_call_started
                    and attempt_evidence is not None
                    and self._order_insert_history.get(key) is attempt_evidence
                ):
                    self._order_insert_history.pop(key, None)
                    self._order_insert_identities.pop(key, None)
                    if attempt_count_recorded:
                        self._request_counts["order_insert"] = max(
                            0, self._request_counts.get("order_insert", 0) - 1
                        )
                elif dispatch_outcome.native_call_started and attempt_evidence is not None:
                    if self._order_insert_history.get(key) is attempt_evidence:
                        self._order_insert_history[key] = replace(
                            attempt_evidence, reason="native_submit_exception"
                        )
            raise
        with self._query_state_lock:
            if key in self._order_insert_history:
                self._order_insert_history[key] = replace(
                    self._order_insert_history[key],
                    submit_code=result if type(result) is int else None,
                )
        return result

    def get_order_insert_evidence(
        self,
        request_id: int,
        *,
        order_ref: str | int | None = None,
    ) -> CtpOrderInsertEvidence | None:
        """Return the immutable evidence snapshot for one insert request.

        ``None`` means this client has no matching recorded request. A
        recorded request without a matched native callback returns an explicit
        ``unknown`` snapshot.
        """

        try:
            normalized_request_id = int(request_id)
        except (TypeError, ValueError, OverflowError):
            return None
        with self._query_state_lock:
            if order_ref is None:
                matches = [
                    evidence
                    for (known_request_id, _), evidence in self._order_insert_history.items()
                    if known_request_id == normalized_request_id
                ]
                return matches[0] if len(matches) == 1 else None
            key = (normalized_request_id, str(order_ref))
            return self._order_insert_history.get(key)

    def _record_order_insert_callback(
        self,
        *,
        source: str,
        field: Any,
        rsp_info: Any,
        request_id: int | None,
        is_last: bool | None,
        origin_api: Any = None,
        origin_spi: _TraderSpi | None = None,
    ) -> None:
        identity = _order_insert_identity(field)
        error_code, error_message = _rsp_error(rsp_info)
        with self._query_state_lock:
            # The SPI decorator fences callback entry, but API replacement can
            # happen after that check and before this recorder acquires the
            # lock. Revalidate the originating SPI/API atomically with the
            # evidence mutation so a stale callback cannot resolve a request.
            if (
                origin_spi is None
                or origin_spi._native_api is not origin_api
                or not origin_spi._is_current_locked()
            ):
                return
            if error_code not in (None, 0) and self._execution_listeners:
                insert_listeners = list(self._execution_listeners)
                insert_payload = self._execution_listener_payload_locked(
                    _snapshot_ctp_field(field),
                    _error_code=error_code,
                    _error_message=error_message,
                    _source=source,
                )
            else:
                insert_listeners = []
                insert_payload = {}
        if insert_listeners:
            self._emit_execution_listeners(insert_listeners, "order_insert_error", insert_payload)
        with self._query_state_lock:
            if (
                origin_spi is None
                or origin_spi._native_api is not origin_api
                or not origin_spi._is_current_locked()
            ):
                return

            if source == "OnRspOrderInsert":
                candidates = [
                    key
                    for key in self._order_insert_history
                    if request_id is not None and key[0] == request_id
                ]
                if len(candidates) != 1:
                    candidates = [key for key in candidates if key[1] == identity.order_ref]
            else:
                candidates = [
                    key for key in self._order_insert_history if key[1] == identity.order_ref
                ]
                if identity.field_request_id not in (None, 0):
                    candidates = [key for key in candidates if key[0] == identity.field_request_id]
                exact_candidates = [
                    key for key in candidates if self._order_insert_identities[key] == identity
                ]
                if exact_candidates:
                    candidates = exact_candidates

            if len(candidates) != 1:
                self._order_insert_late_callback_count += 1
                return

            key = candidates[0]
            evidence = self._order_insert_history[key]
            expected_identity = self._order_insert_identities[key]
            observed_at = datetime.now(UTC)
            identity_matches = expected_identity == identity
            scope_matches = (
                evidence.account_fingerprint == f"acct_{self._account_fingerprint}"
                and evidence.connection_generation == self._connection_generation
                and evidence.trading_day == self._trading_day
            )
            identity_present = bool(
                identity.order_ref
                and identity.broker_id
                and identity.investor_id
                and identity.user_id
                and identity.instrument_id
                and identity.exchange_id
            )
            if evidence.status != "unknown" and (not identity_matches or not scope_matches):
                self._order_insert_late_callback_count += 1
                return
            callback_evidence = replace(
                evidence,
                evidence_source=source,
                callback_received=True,
                evidence_received=identity_matches and scope_matches,
                error_code=error_code,
                error_message=error_message,
                observed_at_utc=observed_at,
            )
            if not identity_matches:
                reason = "callback_identity_mismatch"
                status = "unknown"
            elif identity.field_request_id != evidence.request_id:
                reason = "native_request_id_mismatch"
                status = "unknown"
                callback_evidence = replace(callback_evidence, evidence_received=False)
            elif not scope_matches:
                reason = "callback_session_scope_mismatch"
                status = "unknown"
                callback_evidence = replace(callback_evidence, evidence_received=False)
            elif not identity_present:
                reason = "native_order_identity_incomplete"
                status = "unknown"
                callback_evidence = replace(callback_evidence, evidence_received=False)
            elif error_code is None:
                reason = "native_response_info_missing"
                status = "unknown"
            elif source == "OnRspOrderInsert" and is_last is not True:
                reason = "native_response_not_terminal"
                status = "unknown"
            elif error_code != 0:
                reason = "native_order_insert_rejected"
                status = "rejected"
            elif source == "OnErrRtnOrderInsert":
                reason = "native_error_return_without_error_code"
                status = "unknown"
            else:
                reason = "order_insert_request_accepted"
                status = "accepted"

            # A later matching error return may downgrade request acceptance
            # to rejection. Unmatched callbacks cannot replace known evidence.
            if evidence.status == "rejected" and status == "accepted":
                status = "rejected"
                reason = evidence.reason
            elif evidence.status == "accepted" and status == "unknown":
                status = evidence.status
                reason = evidence.reason
            self._order_insert_history[key] = replace(
                callback_evidence,
                status=status,
                reason=reason,
            )

    def _handle_order_insert_response(
        self,
        field: Any,
        rsp_info: Any,
        request_id: Any,
        is_last: Any,
        *,
        origin_api: Any = None,
        origin_spi: _TraderSpi | None = None,
    ) -> None:
        try:
            normalized_request_id = int(request_id)
        except (TypeError, ValueError, OverflowError):
            normalized_request_id = None
        self._record_order_insert_callback(
            source="OnRspOrderInsert",
            field=field,
            rsp_info=rsp_info,
            request_id=normalized_request_id,
            is_last=is_last if type(is_last) is bool else None,
            origin_api=origin_api,
            origin_spi=origin_spi,
        )

    def _handle_order_insert_error(
        self,
        field: Any,
        rsp_info: Any,
        *,
        origin_api: Any = None,
        origin_spi: _TraderSpi | None = None,
    ) -> None:
        self._record_order_insert_callback(
            source="OnErrRtnOrderInsert",
            field=field,
            rsp_info=rsp_info,
            request_id=_native_int_field(field, "RequestID"),
            is_last=None,
            origin_api=origin_api,
            origin_spi=origin_spi,
        )

    def submit_order_action(
        self,
        field: Any,
        request_id: int,
        *,
        execution_capability: object | None = None,
        deadline_monotonic: float | None = None,
        runtime_order_id: str | None = None,
        managed_intent_id: str | None = None,
        runtime_action_id: str | None = None,
        managed_cancel_intent_id: str | None = None,
        _prepared_cancel_pre_dispatch: Callable[[], None] | None = None,
        _prepared_cancel_dispatch_outcome: _CtpNativeRequestDispatchOutcome | None = None,
    ) -> Any:
        """Submit one gated cancellation and retain its exact callback target.

        Supplying the managed identity tuple opts into the strict I9 target
        contract. Calls that omit it preserve the legacy OrderRef/OrderSysID
        target alternatives for existing public callers. ``deadline_monotonic``
        is an optional absolute ``time.monotonic()`` deadline. It is checked
        before admission work and again immediately before native
        ``ReqOrderAction`` after SDK state-lock waits.
        """

        if deadline_monotonic is not None:
            if (
                type(deadline_monotonic) is not float
                or not math.isfinite(deadline_monotonic)
                or deadline_monotonic < 0.0
            ):
                raise CtpExecutionGateError("ctp_execution_gate_cancel_deadline_invalid")
            if time.monotonic() >= deadline_monotonic:
                raise CtpExecutionGateError("ctp_execution_gate_cancel_deadline_expired")
        if (_prepared_cancel_pre_dispatch is None) != (_prepared_cancel_dispatch_outcome is None):
            raise CtpExecutionGateError("ctp_prepared_cancel_hook_invalid")
        if _prepared_cancel_pre_dispatch is not None and (
            not callable(_prepared_cancel_pre_dispatch)
            or type(_prepared_cancel_dispatch_outcome) is not _CtpNativeRequestDispatchOutcome
            or _prepared_cancel_dispatch_outcome.native_call_started is not False
        ):
            raise CtpExecutionGateError("ctp_prepared_cancel_hook_invalid")
        dispatch_outcome = (
            _CtpNativeRequestDispatchOutcome()
            if _prepared_cancel_dispatch_outcome is None
            else _prepared_cancel_dispatch_outcome
        )
        request_count_recorded = False

        managed_cancel = _validate_managed_cancel_identity(
            runtime_order_id=runtime_order_id,
            managed_intent_id=managed_intent_id,
            runtime_action_id=runtime_action_id,
            managed_cancel_intent_id=managed_cancel_intent_id,
        )

        with self._query_state_lock:
            if self._callback_ingress is not None:
                raise CtpExecutionGateError("ctp_managed_native_call_lease_required")
            if type(request_id) is not int or request_id <= 0:
                raise CtpExecutionGateError("ctp_execution_gate_cancel_request_id_invalid")
            if managed_cancel:
                snapshot = _managed_order_action_field_snapshot(field)
                identity = snapshot.identity
                authorization = self._require_execution_write_locked(
                    execution_capability,
                    identity.instrument_id,
                    identity.exchange_id,
                    operation="cancel",
                    runtime_order_id=runtime_order_id,
                    managed_intent_id=managed_intent_id,
                    runtime_action_id=runtime_action_id,
                    managed_cancel_intent_id=managed_cancel_intent_id,
                )
                self._require_native_field_identity_snapshot_locked(
                    snapshot,
                    require_user_id=False,
                )
                native_field_user_id = snapshot.user_id
                api = self._api
                if api is None:
                    raise CtpExecutionGateError("ctp_execution_gate_native_api_unavailable")
                _validate_managed_cancel_native_fields(snapshot, request_id)
                request_field = _copy_managed_order_action_field(field, snapshot)
            else:
                authorization = self._require_execution_write_locked(
                    execution_capability,
                    getattr(field, "InstrumentID", ""),
                    getattr(field, "ExchangeID", ""),
                    operation="cancel",
                    runtime_order_id=runtime_order_id,
                    managed_intent_id=managed_intent_id,
                    runtime_action_id=runtime_action_id,
                    managed_cancel_intent_id=managed_cancel_intent_id,
                )
                native_field_user_id = self._require_native_field_identity_locked(
                    field, require_user_id=False
                )
                api = self._api
                if api is None:
                    raise CtpExecutionGateError("ctp_execution_gate_native_api_unavailable")
                identity = _order_action_identity(field)
                request_field = field
            key = (request_id, identity.order_action_ref)
            order_identity_present = bool(
                (identity.order_ref and identity.front_id and identity.session_id)
                or (identity.order_sys_id and identity.exchange_id)
            )
            if (
                identity.field_request_id != request_id
                or not identity.order_action_ref
                or identity.action_flag != "0"
                or not order_identity_present
                or self._connection_generation <= 0
                or not self._trading_day
            ):
                raise CtpExecutionGateError("ctp_execution_gate_cancel_request_invalid")
            if key in self._order_action_history:
                raise CtpExecutionGateError("ctp_execution_gate_cancel_request_identity_reused")
            if any(
                known_request_id == request_id for known_request_id, _ in self._order_action_history
            ):
                raise CtpExecutionGateError("ctp_execution_gate_cancel_request_id_reused")
            if managed_cancel and managed_cancel_intent_id in self._managed_cancel_actions_seen:
                raise CtpExecutionGateError("ctp_execution_gate_managed_cancel_action_reused")
            direct_authorization = (
                None
                if authorization is not None
                else self._mint_direct_native_write_authorization_locked(
                    capability=execution_capability,
                    api=api,
                    operation="cancel",
                    instrument_id=identity.instrument_id,
                    exchange_id=identity.exchange_id,
                    request_id=request_id,
                    native_field=request_field,
                    field_identity=identity,
                    user_id=native_field_user_id,
                )
            )

            now = datetime.now(UTC)
            self._order_action_history[key] = CtpOrderActionEvidence(
                request_id=request_id,
                order_action_ref=identity.order_action_ref,
                status="unknown",
                account_fingerprint=f"acct_{self._account_fingerprint}",
                trading_day=self._trading_day,
                connection_generation=self._connection_generation,
                order_ref=identity.order_ref,
                order_sys_id=identity.order_sys_id,
                front_id=identity.front_id or 0,
                session_id=identity.session_id or 0,
                instrument_id=identity.instrument_id,
                exchange_id=identity.exchange_id,
                action_flag=identity.action_flag,
                evidence_source="",
                callback_received=False,
                evidence_received=False,
                error_code=None,
                error_message="",
                reason="awaiting_native_callback",
                submitted_at_utc=now,
                observed_at_utc=None,
                submit_code=None,
            )
            self._order_action_identities[key] = identity
            if managed_cancel:
                # Reserve before native dispatch: an exception can mean the
                # provider saw the request, so this action ID is never retried.
                self._managed_cancel_actions_seen.add(managed_cancel_intent_id)
            self._record_request("order_action")
            request_count_recorded = True
        try:
            ret = self._invoke_session_native_request(
                api,
                "ReqOrderAction",
                request_field,
                request_id,
                simnow_write_authorization=authorization,
                direct_write_authorization=direct_authorization,
                deadline_monotonic=deadline_monotonic,
                dispatch_outcome=dispatch_outcome,
                pre_dispatch=_prepared_cancel_pre_dispatch,
            )
        except BaseException:
            with self._query_state_lock:
                if key in self._order_action_history:
                    if not dispatch_outcome.native_call_started:
                        if request_count_recorded:
                            self._request_counts["order_action"] = max(
                                0, self._request_counts.get("order_action", 0) - 1
                            )
                        self._order_action_history.pop(key, None)
                        self._order_action_identities.pop(key, None)
                        if managed_cancel:
                            self._managed_cancel_actions_seen.discard(managed_cancel_intent_id)
                    else:
                        self._order_action_history[key] = replace(
                            self._order_action_history[key], reason="native_submit_exception"
                        )
            raise
        try:
            submit_code = int(ret) if ret is not None else None
        except (TypeError, ValueError, OverflowError):
            submit_code = None
        with self._query_state_lock:
            if key in self._order_action_history:
                self._order_action_history[key] = replace(
                    self._order_action_history[key], submit_code=submit_code
                )
        return ret

    def get_order_action_evidence(
        self,
        request_id: int,
        *,
        order_action_ref: str | int | None = None,
    ) -> CtpOrderActionEvidence | None:
        try:
            normalized_request_id = int(request_id)
        except (TypeError, ValueError, OverflowError):
            return None
        with self._query_state_lock:
            if order_action_ref is None:
                matches = [
                    value
                    for (known_request_id, _), value in self._order_action_history.items()
                    if known_request_id == normalized_request_id
                ]
                return matches[0] if len(matches) == 1 else None
            return self._order_action_history.get((normalized_request_id, str(order_action_ref)))

    def add_execution_listener(self, listener: Any) -> None:
        """Register an extra observer of native order/trade/error returns.

        ``listener(kind, snapshot)`` runs on the SPI thread after the native
        return was recorded; ``kind`` is one of ``order``, ``trade``,
        ``order_insert_error`` or ``order_action_error``.  Snapshots carry the
        native field values plus ``_login_front_id``/``_login_session_id``/
        ``_trading_day``/``_connection_generation`` of the receiving session.
        """

        if not callable(listener):
            raise TypeError("execution listener must be callable")
        with self._query_state_lock:
            if listener not in self._execution_listeners:
                self._execution_listeners.append(listener)

    def remove_execution_listener(self, listener: Any) -> None:
        with self._query_state_lock:
            if listener in self._execution_listeners:
                self._execution_listeners.remove(listener)

    def add_instrument_status_listener(self, listener: Any) -> None:
        """Register an observer of the exact ``OnRtnInstrumentStatus`` payload.

        ``listener(payload)`` runs on the SPI thread with the same bounded,
        scalar-only mapping as the callback ingress record
        (``ctp_trader_callback_ingress.v2``); it must not block, raise into
        the native callback, or treat the payload as a trading permission.
        """

        if not callable(listener):
            raise TypeError("instrument status listener must be callable")
        with self._query_state_lock:
            if listener not in self._instrument_status_listeners:
                self._instrument_status_listeners.append(listener)

    def remove_instrument_status_listener(self, listener: Any) -> None:
        with self._query_state_lock:
            private = self._instrument_status_provider_listeners.get(id(listener))
            if private is not None and private[0] is listener:
                try:
                    private[1](self._connection_generation, self._trading_day, self._spi)
                except BaseException:
                    pass
            if listener in self._instrument_status_listeners:
                self._instrument_status_listeners.remove(listener)
            if private is not None and private[0] is listener:
                del self._instrument_status_provider_listeners[id(listener)]

    def _add_instrument_status_provider_listener(self, listener: Any, failure: Any) -> None:
        """Register the local direct provider's internal source-failure hook."""
        if not callable(listener) or not callable(failure):
            raise TypeError("instrument status listener must be callable")
        with self._query_state_lock:
            if not any(item is listener for item in self._instrument_status_listeners):
                self._instrument_status_listeners.append(listener)
            self._instrument_status_provider_listeners[id(listener)] = (listener, failure)

    def _instrument_status_fail_locked(self, spi: Any, generation: int, trading_day: Any) -> None:
        """Invalidate only the current native callback source's current scope."""
        if (
            self._instrument_status_listeners
            and self._connected
            and self._trading_day
            and type(generation) is int
            and generation == self._connection_generation
            and type(trading_day) is str
            and trading_day == self._trading_day
            and spi._native_api is self._api
            and spi._is_current_locked()
        ):
            self._instrument_status_unavailable_scope = (generation, self._trading_day, spi)
            for listener, failure in tuple(self._instrument_status_provider_listeners.values()):
                try:
                    if any(item is listener for item in self._instrument_status_listeners):
                        failure(generation, trading_day, spi)
                except BaseException:
                    pass

    def instrument_status_listener_state(self, listener: Any) -> tuple[int, Any, bool, bool, Any]:
        """Sample local listener registration and status capture health only."""
        with self._query_state_lock:
            generation, day = self._connection_generation, self._trading_day
            spi = self._spi
            failed = self._instrument_status_unavailable_scope
            unavailable = (
                type(failed) is tuple
                and len(failed) == 3
                and failed[:2] == (generation, day)
                and failed[2] is spi
            )
            ingress_poisoned = self._callback_ingress is not None and bool(
                getattr(self._callback_ingress, "poisoned", False)
            )
            spi_current = (
                spi is not None and spi._native_api is self._api and spi._is_current_locked()
            )
            healthy = (
                bool(self._connected)
                and type(generation) is int
                and generation >= 0
                and type(day) is str
                and bool(day)
                and spi_current
                and not unavailable
                and not ingress_poisoned
            )
            return (
                generation,
                day,
                any(item is listener for item in self._instrument_status_listeners),
                healthy,
                spi,
            )

    def _emit_instrument_status_payload(
        self, payload: Any, *, source_generation: int, source_trading_day: Any, origin_spi: Any
    ) -> None:
        """Deliver one validated ingress payload to every current listener."""

        with self._query_state_lock:
            if (
                source_generation != self._connection_generation
                or source_trading_day != self._trading_day
                or origin_spi._native_api is not self._api
                or not origin_spi._is_current_locked()
            ):
                return
            listeners = [
                (listener, self._instrument_status_provider_listeners.get(id(listener)))
                for listener in self._instrument_status_listeners
            ]
        for listener, private in listeners:
            try:
                if private is not None and private[0] is listener:
                    result = listener(
                        payload,
                        _source_generation=source_generation,
                        _source_trading_day=source_trading_day,
                        _source_spi=origin_spi,
                    )
                    if result is False:
                        with self._query_state_lock:
                            self._instrument_status_fail_locked(
                                origin_spi, source_generation, source_trading_day
                            )
                else:
                    listener(payload)
            except BaseException:
                with self._query_state_lock:
                    self._instrument_status_fail_locked(
                        origin_spi, source_generation, source_trading_day
                    )
                try:
                    _logger.debug("ctp instrument status listener failed")
                except BaseException:
                    pass

    def _execution_listener_payload_locked(
        self, snapshot: Mapping[str, Any] | None, **extra: Any
    ) -> dict[str, Any]:
        payload = dict(snapshot or {})
        payload["_login_front_id"] = self._front_id
        payload["_login_session_id"] = self._session_id
        payload["_trading_day"] = self._trading_day
        payload["_connection_generation"] = self._connection_generation
        payload.update(extra)
        return payload

    def _register_managed_login_capture(
        self, owner: Any, *, on_login: Callable[..., Any]
    ) -> object:
        """Capture an installed managed owner's login callback, before start only."""
        if not callable(on_login):
            raise ValueError("ctp_managed_login_capture_callback_invalid")
        with self._query_state_lock:
            state = self._callback_ingress
            if (
                state is None
                or owner is not state.owner_handle
                or state.poisoned
                or state.phase != "PRE_START"
                or state.pending_login_callback is not None
                or self._api is not None
                or self._starting_generation is not None
                or self._native_api_generation != 0
                or state.callback_refs != 0
                or self.on_login is not None
                or self._direct_login_capture_registration is not None
                or self._managed_login_capture_registration is not None
            ):
                raise RuntimeError("ctp_managed_login_capture_slot_unavailable")
            registration = _ManagedLoginCaptureRegistration(self, state, on_login)
            _retain_managed_login_capture(registration)
            self._managed_login_capture_registration = registration
            self.on_login = on_login
            return registration.token

    def _managed_login_capture_status(self, token: object) -> _ManagedLoginCaptureStatus:
        with self._query_state_lock:
            registration = self._managed_login_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_managed_login_capture_registration_invalid")
            expected = None if registration.sealed else registration.callback
            state = registration.state
            if (
                self.on_login is not expected
                or self._callback_ingress is not state
                or state.owner_handle is not registration.owner
                or state.poisoned
                or (state.login_bind_pending and not registration.pending)
                or (
                    state.pending_login_callback is not None
                    and not any(
                        entry[3] is state.pending_login_callback
                        for entry in registration.pending.values()
                    )
                )
            ):
                registration.conflict = True
            if registration.conflict:
                _retain_managed_login_capture(registration)
            _release_managed_login_capture_if_complete(registration)
            return _ManagedLoginCaptureStatus(
                registration.sealed,
                registration.captured,
                registration.completed,
                len(registration.pending),
                len(registration.failed),
                registration.conflict,
            )

    def _seal_managed_login_capture(self, token: object) -> _ManagedLoginCaptureStatus:
        with self._query_state_lock:
            registration = self._managed_login_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_managed_login_capture_registration_invalid")
            if not registration.sealed:
                if self.on_login is not registration.callback:
                    registration.conflict = True
                if self.on_login is registration.callback:
                    self.on_login = None
                registration.sealed = True
            return self._managed_login_capture_status(token)

    @contextmanager
    def _managed_login_dispatch_scope(self, state: Any, spi: Any, callback_name: str):
        stack = getattr(self._managed_login_capture_local, "stack", None)
        if stack is None:
            stack = []
            self._managed_login_capture_local.stack = stack
        scope = {"state": state, "spi": spi, "callback_name": callback_name, "leases": []}
        stack.append(scope)
        try:
            yield scope
        finally:
            stack.pop()
            with self._query_state_lock:
                for registration, lease in scope["leases"]:
                    entry = registration.pending.pop(lease, None)
                    if entry is not None:
                        registration.failed[lease] = entry[:3]
                        _retain_managed_login_capture(registration)
                registration = self._managed_login_capture_registration
                if registration is not None and (
                    self._callback_ingress is not registration.state or registration.state.poisoned
                ):
                    registration.conflict = True
                    _retain_managed_login_capture(registration)

    def _capture_managed_login_locked(self, spi: Any, field: Any, callback: Any):
        registration = self._managed_login_capture_registration
        state = self._callback_ingress
        if registration.sealed and self.on_login is None and not registration.conflict:
            return None
        source = _ManagedLoginCaptureSource(
            self,
            state,
            registration.owner,
            state.owner_intent_id,
            spi,
            spi._native_api,
            self._connection_generation,
            self._native_api_generation,
            self._login_identity_observation,
            getattr(spi, "_callback_source_tags", None),
            getattr(state, "current_source_tags", None),
        )
        stack = getattr(self._managed_login_capture_local, "stack", None)
        scope = stack[-1] if stack else None
        if (
            registration.sealed
            or self.on_login is not registration.callback
            or callback is not registration.callback
            or state is not registration.state
            or state is None
            or state.poisoned
            or not state.login_bind_pending
            or state.owner_handle is not registration.owner
            or scope is None
            or not self._managed_login_capture_source_matches_locked(registration, source)
            or scope["state"] is not state
            or scope["spi"] is not spi
            or scope["callback_name"] != "OnRspUserLogin"
        ):
            registration.conflict = True
        lease = object()
        registration.captured += 1
        if registration.conflict:
            registration.failed[lease] = (registration.callback, field, source)
            _retain_managed_login_capture(registration)
            return None
        registration.pending[lease] = (registration.callback, field, source, None)
        scope["leases"].append((registration, lease))
        return registration.callback

    def _transfer_managed_login_capture(self, state: Any, callback: Any, field: Any) -> None:
        stack = getattr(self._managed_login_capture_local, "stack", None)
        scope = stack[-1] if stack else None
        with self._query_state_lock:
            registration = self._managed_login_capture_registration
            if scope is None or not scope["leases"]:
                raise RuntimeError("ctp_managed_login_capture_missing")
            captured_registration, lease = scope["leases"][-1]
            entry = captured_registration.pending.get(lease)
            if (
                registration is not captured_registration
                or entry is None
                or registration.conflict
                or state is not registration.state
                or self._callback_ingress is not state
                or state.poisoned
                or not state.login_bind_pending
                or state.phase != "LOGIN_BIND_PENDING"
                or state.owner_handle is not registration.owner
                or state.pending_login_callback is not None
                or entry[0] is not callback
                or entry[1] is not field
                or entry[2].spi is not scope["spi"]
                or self.on_login is not (None if registration.sealed else registration.callback)
                or not self._managed_login_capture_source_matches_locked(registration, entry[2])
            ):
                registration.conflict = True
                _retain_managed_login_capture(registration)
                raise RuntimeError("ctp_managed_login_capture_transfer_unconfirmed")
            held = (callback, field)
            state.pending_login_callback = held
            registration.pending[lease] = (entry[0], entry[1], entry[2], held)

    def _managed_login_capture_source_matches_locked(self, registration: Any, source: Any) -> bool:
        state = registration.state
        return (
            self._callback_ingress is state
            and not state.poisoned
            and state.owner_handle is registration.owner
            and state.owner_intent_id == source.owner_intent_id
            and source.client is self
            and source.ingress is state
            and source.owner is registration.owner
            and self._spi is source.spi
            and self._api is source.native_api
            and source.spi._native_api is source.native_api
            and self._session_native_api is source.native_api
            and self._connection_generation == source.connection_generation
            and self._native_api_generation == source.native_api_generation
            and self._login_identity_observation is source.login_observation
            and getattr(source.spi, "_callback_source_tags", None) is source.source_tags
            and state.current_source_tags_object is source.source_tags
            and state.current_source_tags is source.source_tag_values
            and tuple(
                getattr(source.source_tags, name, None)
                for name in (
                    "source_instance_id",
                    "native_client_epoch",
                    "native_api_source_id",
                    "native_spi_source_id",
                    "native_api_generation",
                    "connection_generation",
                )
            )
            == source.source_tag_values
        )

    def _poison_managed_login_capture_locked(
        self, registration: _ManagedLoginCaptureRegistration
    ) -> None:
        if self._callback_ingress is registration.state:
            self._poison_callback_ingress_locked("callback_handler_error")
        else:
            registration.conflict = True
            _retain_managed_login_capture(registration)

    def _dispatch_managed_login_capture(self, state: Any, scope: Any) -> Any:
        registration, lease = scope["leases"][-1]
        try:
            with self._query_state_lock:
                entry = registration.pending.get(lease)
                if (
                    entry is None
                    or entry[3] is None
                    or state is not registration.state
                    or registration.conflict
                    or state.pending_login_callback is not entry[3]
                    or not self._managed_login_capture_source_matches_locked(registration, entry[2])
                    or not state.login_bind_pending
                ):
                    registration.conflict = True
                    _retain_managed_login_capture(registration)
                    self._poison_managed_login_capture_locked(registration)
                    return _CALLBACK_INGRESS_SKIP_ORIGINAL
            session = self.bind_active_callback_session(state.owner_handle)
            with self._query_state_lock:
                entry = registration.pending.get(lease)
                expected = None if registration.sealed else registration.callback
                if (
                    entry is None
                    or entry[3] is None
                    or registration.conflict
                    or state.pending_login_callback is not entry[3]
                    or not self._managed_login_capture_source_matches_locked(registration, entry[2])
                    or state.active_session is not session
                    or state.phase != "ACTIVE"
                    or self.on_login is not expected
                ):
                    registration.conflict = True
                    _retain_managed_login_capture(registration)
                    self._poison_managed_login_capture_locked(registration)
                    return _CALLBACK_INGRESS_SKIP_ORIGINAL
                state.pending_login_callback = None
                callback, field, source, _held = entry
                registration.pending[lease] = (callback, field, source, None)
            callback(field)
            with self._query_state_lock:
                expected = None if registration.sealed else registration.callback
                if (
                    registration.conflict
                    or state.pending_login_callback is not None
                    or not self._managed_login_capture_source_matches_locked(registration, source)
                    or state.active_session is not session
                    or state.phase != "ACTIVE"
                    or self.on_login is not expected
                ):
                    registration.conflict = True
                    _retain_managed_login_capture(registration)
                    self._poison_managed_login_capture_locked(registration)
                    return _CALLBACK_INGRESS_SKIP_ORIGINAL
                registration.pending.pop(lease)
                registration.completed += 1
                _release_managed_login_capture_if_complete(registration)
        except BaseException:
            with self._query_state_lock:
                self._poison_managed_login_capture_locked(registration)
            return _CALLBACK_INGRESS_SKIP_ORIGINAL
        return _CALLBACK_INGRESS_SKIP_ORIGINAL

    def _register_direct_login_capture(self, *, on_login: Callable[..., Any]) -> object:
        """Capture direct login callbacks only; managed ingress is excluded."""
        if not callable(on_login):
            raise ValueError("ctp_direct_login_capture_callback_invalid")
        with self._query_state_lock:
            if (
                self._direct_login_capture_registration is not None
                or self._callback_ingress is not None
                or self.on_login is not None
            ):
                raise RuntimeError("ctp_direct_login_capture_slot_unavailable")
            registration = _DirectLoginCaptureRegistration(self, on_login)
            _retain_direct_login_capture(registration)
            self._direct_login_capture_registration = registration
            self.on_login = on_login
            return registration.token

    def _direct_login_capture_status(self, token: object) -> _DirectLoginCaptureStatus:
        with self._query_state_lock:
            registration = self._direct_login_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_direct_login_capture_registration_invalid")
            expected = None if registration.sealed else registration.callback
            if self.on_login is not expected or self._callback_ingress is not None:
                registration.conflict = True
            if registration.conflict:
                _retain_direct_login_capture(registration)
            _release_direct_login_capture_if_complete(registration)
            return _DirectLoginCaptureStatus(
                registration.sealed,
                registration.captured,
                registration.completed,
                len(registration.pending),
                len(registration.failed),
                registration.conflict,
            )

    def _seal_direct_login_capture(self, token: object) -> _DirectLoginCaptureStatus:
        with self._query_state_lock:
            registration = self._direct_login_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_direct_login_capture_registration_invalid")
            if not registration.sealed:
                if self.on_login is not registration.callback or self._callback_ingress is not None:
                    registration.conflict = True
                if self.on_login is registration.callback:
                    self.on_login = None
                registration.sealed = True
            return self._direct_login_capture_status(token)

    @contextmanager
    def _direct_login_capture_scope(self):
        stack = getattr(self._direct_login_capture_local, "stack", None)
        if stack is None:
            stack = []
            self._direct_login_capture_local.stack = stack
        captured = []
        stack.append(captured)
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            stack.pop()
            for registration, lease in captured:
                with self._query_state_lock:
                    callback, field, source, delivered = registration.pending.pop(lease)
                    expected = None if registration.sealed else registration.callback
                    source_changed = (
                        self._connection_generation != source.connection_generation
                        or self._native_api_generation != source.native_api_generation
                        or self._login_identity_observation is not source.login_observation
                        or (
                            source.native_api is not None
                            and (self._api is not source.native_api or self._spi is not source.spi)
                        )
                    )
                    changed = (
                        self.on_login is not expected
                        or self._callback_ingress is not None
                        or source_changed
                    )
                    if changed:
                        registration.conflict = True
                        _retain_direct_login_capture(registration)
                    if succeeded and delivered and not changed:
                        registration.completed += 1
                    else:
                        registration.failed[lease] = (callback, field, source)
                    _release_direct_login_capture_if_complete(registration)

    def _capture_direct_login_locked(self, spi: Any, field: Any, callback: Any):
        registration = self._direct_login_capture_registration
        if registration is None:
            return callback
        if registration.sealed and self.on_login is None and self._callback_ingress is None:
            return None
        source = _DirectLoginCaptureSource(
            self,
            spi,
            spi._native_api,
            self._connection_generation,
            self._native_api_generation,
            self._login_identity_observation,
        )
        if (
            registration.sealed
            or self.on_login is not registration.callback
            or callback is not registration.callback
            or self._callback_ingress is not None
        ):
            registration.conflict = True
        lease = object()
        registration.captured += 1
        stack = getattr(self._direct_login_capture_local, "stack", None)
        if registration.conflict or not stack:
            _retain_direct_login_capture(registration)
            registration.failed[lease] = (registration.callback, field, source)
            return None
        registration.pending[lease] = (registration.callback, field, source, False)
        stack[-1].append((registration, lease))
        return registration.callback

    def _current_direct_login_capture_pending(self) -> bool:
        stack = getattr(self._direct_login_capture_local, "stack", None)
        return bool(stack and stack[-1])

    def _mark_direct_login_capture_delivered(self) -> None:
        stack = getattr(self._direct_login_capture_local, "stack", None)
        if not stack or not stack[-1]:
            return
        registration, lease = stack[-1][-1]
        with self._query_state_lock:
            callback, field, source, _delivered = registration.pending[lease]
            registration.pending[lease] = (callback, field, source, True)

    def _register_error_capture(self, *, on_error: Callable[..., Any]) -> object:
        """Register a private local error-capture observer, not a stop proof."""
        if not callable(on_error):
            raise ValueError("ctp_error_capture_callback_invalid")
        with self._query_state_lock:
            if (
                self._error_capture_registration is not None
                or self._legacy_error_callback_inflight != 0
                or self.on_error is not None
            ):
                raise RuntimeError("ctp_error_capture_slot_unavailable")
            registration = _ErrorCaptureRegistration(self, on_error)
            _retain_error_capture(registration)
            self._error_capture_registration = registration
            self.on_error = on_error
            return registration.token

    def _error_capture_status(self, token: object) -> _ErrorCaptureStatus:
        with self._query_state_lock:
            registration = self._error_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_error_capture_registration_invalid")
            expected = None if registration.sealed else registration.callback
            if self.on_error is not expected:
                registration.conflict = True
            if registration.conflict:
                _retain_error_capture(registration)
            _release_error_capture_if_complete(registration)
            return _ErrorCaptureStatus(
                registration.sealed,
                registration.captured,
                registration.completed,
                len(registration.pending),
                len(registration.failed),
                registration.conflict,
            )

    def _seal_error_capture(self, token: object) -> _ErrorCaptureStatus:
        with self._query_state_lock:
            registration = self._error_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_error_capture_registration_invalid")
            if not registration.sealed:
                if self.on_error is not registration.callback:
                    registration.conflict = True
                if self.on_error is registration.callback:
                    self.on_error = None
                registration.sealed = True
            return self._error_capture_status(token)

    @contextmanager
    def _error_capture_scope(self):
        stack = getattr(self._error_capture_local, "stack", None)
        if stack is None:
            stack = []
            self._error_capture_local.stack = stack
        captured = []
        stack.append(captured)
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            stack.pop()
            for registration, lease, pending in captured:
                if not pending:
                    continue
                with self._query_state_lock:
                    entry = registration.pending.pop(lease)
                    if succeeded:
                        registration.completed += 1
                    else:
                        registration.failed[lease] = entry
                    expected = None if registration.sealed else registration.callback
                    if self.on_error is not expected:
                        registration.conflict = True
                        _retain_error_capture(registration)
                    _release_error_capture_if_complete(registration)

    def _capture_error_callback_locked(self, field: Any, callback: Any):
        registration = self._error_capture_registration
        if registration is None:
            return callback
        if registration.sealed and self.on_error is None:
            return None
        if (
            self.on_error is not registration.callback
            or callback is not registration.callback
            or registration.sealed
        ):
            registration.conflict = True
        lease = object()
        registration.captured += 1
        stack = getattr(self._error_capture_local, "stack", None)
        if registration.conflict or not stack:
            _retain_error_capture(registration)
            registration.failed[lease] = (registration.callback, field)
            if stack:
                stack[-1].append((registration, lease, False))
            return None
        registration.pending[lease] = (registration.callback, field)
        stack[-1].append((registration, lease, True))
        return registration.callback

    def _replace_current_error_capture_field_locked(self, field: Any) -> None:
        """Record the synthesized login error actually passed to the callback."""
        stack = getattr(self._error_capture_local, "stack", None)
        if not stack or not stack[-1]:
            return
        registration, lease, pending = stack[-1][-1]
        entries = registration.pending if pending else registration.failed
        callback, _previous = entries[lease]
        entries[lease] = (callback, field)

    def _register_order_trade_capture(
        self, *, on_order: Callable[..., Any], on_trade: Callable[..., Any]
    ) -> object:
        """Opt into exact callback capture; other callback slots are unaffected.

        This private, local contract does not establish native or stream shutdown.
        Direct writes to callback slots do not participate and are detected only
        if still visible during capture or seal.
        """
        if not callable(on_order) or not callable(on_trade):
            raise ValueError("ctp_order_trade_capture_callback_invalid")
        with self._query_state_lock:
            if (
                self._order_trade_capture_registration is not None
                or self._legacy_order_callback_inflight != 0
                or self.on_order is not None
                or self.on_trade is not None
            ):
                raise RuntimeError("ctp_order_trade_capture_slot_unavailable")
            registration = _OrderTradeCaptureRegistration(self, on_order, on_trade)
            _retain_order_trade_capture(registration)
            self._order_trade_capture_registration = registration
            self.on_order = on_order
            self.on_trade = on_trade
            return registration.token

    def _enable_order_trade_spi_admission(self, token: object) -> None:
        """Opt in before native startup; observes Python SPI admission only."""
        with self._query_state_lock:
            registration = self._order_trade_capture_registration
            if (
                registration is None
                or token is not registration.token
                or registration.sealed
                or registration.conflict
                or registration.spi_admission_enabled
                or self._api is not None
                or self._native_api_generation != 0
                or self._native_init_started
                or self._starting_generation is not None
                or self._callback_inflight_refs
                or self.on_order is not registration.order
                or self.on_trade is not registration.trade
            ):
                raise RuntimeError("ctp_order_trade_spi_admission_unavailable")
            registration.spi_admission_enabled = True

    def _begin_order_trade_spi_admission_locked(self, spi, kind, args, kwargs):
        registration = self._order_trade_capture_registration
        if (
            registration is None
            or not registration.spi_admission_enabled
            or not spi._is_current_locked()
        ):
            return None
        callback = registration.order if kind == "order" else registration.trade
        field_name = "pOrder" if kind == "order" else "pTrade"
        if len(args) == 1 and not kwargs:
            field = args[0]
        elif not args and len(kwargs) == 1 and field_name in kwargs:
            field = kwargs[field_name]
        else:
            field = None
        admission = _OrderTradeSpiAdmission(
            registration,
            spi,
            spi._native_api,
            kind,
            callback,
            args,
            dict(kwargs),
            field,
            self._connection_generation,
            self._native_api_generation,
        )
        registration.spi_admission_pending[id(admission)] = admission
        self._callback_inflight_refs += 1
        if registration.sealed:
            registration.conflict = True
            _retain_order_trade_capture(registration)
        return admission

    @contextmanager
    def _order_trade_spi_admission_scope(self, spi, kind, args, kwargs, *, outer=False):
        with self._query_state_lock:
            admission = self._begin_order_trade_spi_admission_locked(spi, kind, args, kwargs)
            if admission is not None:
                admission.outer_unclaimed = outer
        if admission is None:
            yield
            return
        stack = None
        pushed = False
        callback_state = None
        previous_depth = None
        depth_set = False
        try:
            callback_state = self._native_callback_thread_state
            previous_depth = getattr(callback_state, "depth", 0)
            callback_state.depth = previous_depth + 1
            depth_set = True
            stack = getattr(self._order_trade_spi_admission_local, "stack", None)
            if stack is None:
                stack = []
                self._order_trade_spi_admission_local.stack = stack
            stack.append(admission)
            pushed = True
            yield
        finally:
            try:
                if pushed:
                    stack.pop()
            finally:
                try:
                    if depth_set:
                        callback_state.depth = previous_depth
                finally:
                    with self._query_state_lock:
                        self._finish_order_trade_spi_admission_locked(admission)

    def _current_order_trade_spi_admission(self, spi, kind, field):
        stack = getattr(self._order_trade_spi_admission_local, "stack", None)
        if not stack:
            return None
        admission = stack[-1]
        if admission.spi is spi and admission.kind == kind and admission.field is field:
            return admission
        return None

    def _order_trade_spi_admission_matches_locked(self, admission, spi, kind, field):
        if admission is None:
            return True
        registration = admission.registration
        return (
            admission.spi is spi
            and admission.kind == kind
            and admission.field is field
            and self._order_trade_capture_registration is registration
            and registration.spi_admission_pending.get(id(admission)) is admission
            and self._spi is spi
            and self._api is admission.native_api
            and spi._native_api is admission.native_api
            and self._connection_generation == admission.generation
            and self._native_api_generation == admission.native_generation
        )

    def _transfer_order_trade_spi_admission_locked(self, admission, spi, kind, field, capture):
        if admission is None or capture is None:
            return
        if capture[0] is admission.registration and self._order_trade_spi_admission_matches_locked(
            admission, spi, kind, field
        ):
            admission.transferred = True

    def _finish_order_trade_spi_admission_locked(self, admission):
        registration = admission.registration
        registration.spi_admission_pending.pop(id(admission), None)
        if not admission.transferred or self._order_trade_capture_registration is not registration:
            registration.spi_admission_failed[id(admission)] = admission
            registration.conflict = True
            _retain_order_trade_capture(registration)
        if self._callback_inflight_refs <= 0:
            registration.spi_admission_failed[id(admission)] = admission
            registration.conflict = True
            _retain_order_trade_capture(registration)
        else:
            self._callback_inflight_refs -= 1
        self._maybe_finish_deferred_native_release_locked()

    def _order_trade_capture_status(self, token: object) -> _OrderTradeCaptureStatus:
        """Observe only callbacks captured by this registration before seal."""
        with self._query_state_lock:
            registration = self._order_trade_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_order_trade_capture_registration_invalid")
            if registration.sealed:
                if self.on_order is not None or self.on_trade is not None:
                    registration.conflict = True
            elif self.on_order is not registration.order or self.on_trade is not registration.trade:
                registration.conflict = True
            if registration.conflict:
                _retain_order_trade_capture(registration)
            _release_order_trade_capture_if_complete(registration)
            return _OrderTradeCaptureStatus(
                sealed=registration.sealed,
                captured=registration.captured,
                completed=registration.completed,
                pending=len(registration.pending),
                failed=len(registration.failed),
                conflict=registration.conflict,
            )

    def _seal_order_trade_capture(self, token: object) -> _OrderTradeCaptureStatus:
        """Stop new captures, preserving any captured callback until it returns."""
        with self._query_state_lock:
            registration = self._order_trade_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_order_trade_capture_registration_invalid")
            if not registration.sealed:
                if any(
                    not entry.transferred for entry in registration.spi_admission_pending.values()
                ):
                    raise RuntimeError("ctp_order_trade_spi_admission_pending")
                if (
                    self.on_order is not registration.order
                    or self.on_trade is not registration.trade
                ):
                    registration.conflict = True
                if self.on_order is registration.order:
                    self.on_order = None
                if self.on_trade is registration.trade:
                    self.on_trade = None
                registration.sealed = True
            return self._order_trade_capture_status(token)

    def _capture_order_trade_callback_locked(self, kind: str, field: Any):
        """Capture one registered callback with its field while holding the lock."""
        registration = self._order_trade_capture_registration
        callback = self.on_order if kind == "order" else self.on_trade
        if registration is None:
            return callback, None
        expected = registration.order if kind == "order" else registration.trade
        if registration.sealed:
            if self.on_order is not None or self.on_trade is not None:
                registration.conflict = True
                _retain_order_trade_capture(registration)
                lease = object()
                registration.captured += 1
                registration.failed[lease] = (expected, field)
            return None, None
        if self.on_order is not registration.order or self.on_trade is not registration.trade:
            registration.conflict = True
        lease = object()
        registration.captured += 1
        if registration.conflict:
            # Keep the exact event and original callback for separate recovery;
            # a replacement callback is not an authority for this registration.
            registration.failed[lease] = (expected, field)
            return None, None
        registration.pending[lease] = (expected, field)
        return expected, (registration, lease)

    def _finish_order_trade_capture(self, captured: Any, *, succeeded: bool) -> None:
        if captured is None:
            return
        registration, lease = captured
        with self._query_state_lock:
            entry = registration.pending.pop(lease)
            if succeeded:
                registration.completed += 1
            else:
                registration.failed[lease] = entry
            if registration.sealed:
                changed = self.on_order is not None or self.on_trade is not None
            else:
                changed = (
                    self.on_order is not registration.order
                    or self.on_trade is not registration.trade
                )
            if changed:
                registration.conflict = True
                _retain_order_trade_capture(registration)
            _release_order_trade_capture_if_complete(registration)

    def _emit_execution_listeners(
        self, listeners: list[Any], kind: str, payload: dict[str, Any]
    ) -> None:
        for listener in listeners:
            try:
                listener(kind, payload)
            except Exception:
                _logger.debug("ctp execution listener failed for %s", kind, exc_info=True)

    def _handle_order_return(
        self, field: Any, *, origin_api: Any, origin_spi: _TraderSpi, _spi_admission=None
    ) -> None:
        callback = None
        listeners: list[Any] = []
        payload: dict[str, Any] = {}
        with self._query_state_lock:
            if (
                origin_spi._native_api is not origin_api
                or not origin_spi._is_current_locked()
                or not self._order_trade_spi_admission_matches_locked(
                    _spi_admission, origin_spi, "order", field
                )
            ):
                return
            if origin_api is not None:
                if _spi_admission is None:
                    self._record_native_callback_event(
                        origin_spi,
                        event_type="OnRtnOrder",
                        native_field=field,
                        field_names=_TRADER_ORDER_CALLBACK_FIELDS,
                    )
                else:
                    self._record_native_callback_event(
                        origin_spi,
                        event_type="OnRtnOrder",
                        native_field=field,
                        field_names=_TRADER_ORDER_CALLBACK_FIELDS,
                        _spi_admission=_spi_admission,
                    )
            if not self._order_trade_spi_admission_matches_locked(
                _spi_admission, origin_spi, "order", field
            ):
                return
            snapshot = _snapshot_ctp_field(field)
            if not self._order_trade_spi_admission_matches_locked(
                _spi_admission, origin_spi, "order", field
            ):
                return
            if snapshot:
                self._order_events.put(snapshot)
                if self._execution_listeners:
                    listeners = list(self._execution_listeners)
                    payload = self._execution_listener_payload_locked(snapshot)
            callback, capture = self._capture_order_trade_callback_locked("order", field)
            self._transfer_order_trade_spi_admission_locked(
                _spi_admission, origin_spi, "order", field, capture
            )
        succeeded = False
        try:
            if listeners:
                self._emit_execution_listeners(listeners, "order", payload)
            if callback is not None:
                callback(field)
            succeeded = True
        finally:
            self._finish_order_trade_capture(capture, succeeded=succeeded)

    @_error_capture_scoped
    def _handle_order_action_callback(
        self,
        *,
        source: str,
        field: Any,
        rsp_info: Any,
        request_id: Any,
        is_last: Any,
        origin_api: Any,
        origin_spi: _TraderSpi,
    ) -> None:
        if type(is_last) is not bool:
            is_last = None

        error_callback = None
        action_listeners: list[Any] = []
        action_payload: dict[str, Any] = {}
        with self._query_state_lock:
            if origin_spi._native_api is not origin_api or not origin_spi._is_current_locked():
                return
            peek_code, peek_message = _rsp_error(rsp_info)
            if peek_code not in (None, 0) and self._execution_listeners:
                action_listeners = list(self._execution_listeners)
                action_payload = self._execution_listener_payload_locked(
                    _snapshot_ctp_field(field),
                    _error_code=peek_code,
                    _error_message=peek_message,
                    _source=source,
                )
        if action_listeners:
            self._emit_execution_listeners(action_listeners, "order_action_error", action_payload)
        with self._query_state_lock:
            if origin_spi._native_api is not origin_api or not origin_spi._is_current_locked():
                return

            identity = _order_action_identity(field)
            error_code, error_message = _rsp_error(rsp_info)
            request_value = (
                _native_int_field(field, "RequestID")
                if source == "OnErrRtnOrderAction" and request_id is None
                else request_id
            )
            try:
                normalized_request_id = int(request_value)
            except (TypeError, ValueError, OverflowError):
                normalized_request_id = None

            # Both source provenance and the typed target result are recorded
            # before releasing the API-generation lock. A replacement cannot
            # split one callback across two generations.
            if origin_api is not None:
                self._record_native_callback_event(
                    origin_spi,
                    event_type=source,
                    native_field=field,
                    field_names=_TRADER_ORDER_ACTION_CALLBACK_FIELDS,
                    rsp_info=rsp_info,
                    callback_fields=(
                        (("nRequestID", request_id), ("bIsLast", is_last))
                        if source == "OnRspOrderAction"
                        else ()
                    ),
                )

            if source == "OnRspOrderAction":
                candidates = [
                    key
                    for key in self._order_action_history
                    if normalized_request_id is not None and key[0] == normalized_request_id
                ]
                if len(candidates) != 1:
                    candidates = [key for key in candidates if key[1] == identity.order_action_ref]
            else:
                candidates = [
                    key for key in self._order_action_history if key[1] == identity.order_action_ref
                ]
                if identity.field_request_id not in (None, 0):
                    candidates = [key for key in candidates if key[0] == identity.field_request_id]
                exact_candidates = [
                    key for key in candidates if self._order_action_identities[key] == identity
                ]
                if exact_candidates:
                    candidates = exact_candidates

            if len(candidates) == 1:
                key = candidates[0]
                evidence = self._order_action_history[key]
                expected_identity = self._order_action_identities[key]
                identity_matches = expected_identity == identity
                scope_matches = (
                    evidence.account_fingerprint == f"acct_{self._account_fingerprint}"
                    and evidence.connection_generation == self._connection_generation
                    and evidence.trading_day == self._trading_day
                )
                order_identity_present = bool(
                    (identity.order_ref and identity.front_id and identity.session_id)
                    or (identity.order_sys_id and identity.exchange_id)
                )
                if evidence.status != "unknown" and (not identity_matches or not scope_matches):
                    self._order_action_late_callback_count += 1
                else:
                    updated = replace(
                        evidence,
                        evidence_source=source,
                        callback_received=True,
                        evidence_received=identity_matches and scope_matches,
                        error_code=error_code,
                        error_message=error_message,
                        observed_at_utc=datetime.now(UTC),
                    )
                    if not identity_matches:
                        reason, status = "callback_identity_mismatch", "unknown"
                    elif identity.field_request_id != evidence.request_id:
                        reason, status = "native_request_id_mismatch", "unknown"
                        updated = replace(updated, evidence_received=False)
                    elif not scope_matches:
                        reason, status = "callback_session_scope_mismatch", "unknown"
                        updated = replace(updated, evidence_received=False)
                    elif not order_identity_present:
                        reason, status = "native_order_identity_incomplete", "unknown"
                        updated = replace(updated, evidence_received=False)
                    elif identity.action_flag != "0":
                        reason, status = "action_flag_not_cancel", "unknown"
                        updated = replace(updated, evidence_received=False)
                    elif error_code is None:
                        reason, status = "native_response_info_missing", "unknown"
                    elif source == "OnRspOrderAction" and is_last is not True:
                        reason, status = "native_response_not_terminal", "unknown"
                    elif error_code != 0:
                        reason, status = "native_cancel_rejected", "rejected"
                    elif source == "OnErrRtnOrderAction":
                        reason, status = "native_error_return_without_error_code", "unknown"
                    else:
                        reason, status = "cancel_request_accepted", "accepted"
                    if evidence.status == "rejected" and status == "accepted":
                        reason, status = evidence.reason, "rejected"
                    elif evidence.status == "accepted" and status == "unknown":
                        reason, status = evidence.reason, "accepted"
                    self._order_action_history[key] = replace(updated, status=status, reason=reason)
            else:
                self._order_action_late_callback_count += 1

            error_payload = {
                "event": "order_action_response"
                if source == "OnRspOrderAction"
                else "order_action_error",
                "request_id": normalized_request_id,
                "error_id": error_code if error_code is not None else 0,
                "error_msg": error_message,
                "field": _snapshot_ctp_field(field),
            }
            self._error_events.put(error_payload)
            error_callback = (
                self._capture_error_callback_locked(rsp_info, self.on_error)
                if rsp_info is not None
                else None
            )
        if error_callback is not None:
            error_callback(rsp_info)

    def _next_request_id(self) -> int:
        with self._query_state_lock:
            self._req_id += 1
            return self._req_id

    def _record_request(self, request_type: str) -> None:
        with self._query_state_lock:
            self._request_counts[request_type] = self._request_counts.get(request_type, 0) + 1

    def _clear_settlement_readback_locked(
        self,
        reason: str,
        *,
        request_id: int | None = None,
    ) -> None:
        """Invalidate server-readback proof and revoke any native write grant."""

        self._settlement_observation_epoch += 1
        self._ready = False
        self._settlement_readback_verified = False
        self._settlement_proof_source = "none"
        self._settlement_proof_query_request_id = None
        self._last_session_error = {
            "error": reason,
            "query_request_id": request_id,
        }
        self._revoke_execution_gate_locked(reason)

    def _has_current_settlement_readback_locked(self) -> bool:
        return (
            self._settlement_readback_verified
            and self._settlement_proof_source == "confirmation_query"
            and self._settlement_proof_query_request_id is not None
            and self._settlement_connection_generation == self._connection_generation
            and self._settlement_account_fingerprint == self._account_fingerprint
            and self._settlement_trading_day == self._trading_day
        )

    def _bind_gateway_td_dispatch_coordinator(
        self, coordinator, *, account_scope, service_generation
    ):
        """Bind the owner-local coordinator for selected TD callback paths.

        Other session and clock writers do not yet participate, and MD has a
        separate partial binding. This cannot establish complete coverage or
        enable dispatch.
        """
        from bt_api_py.gateway_dispatch_claim import GatewayDispatchClaimCoordinator

        if type(
            coordinator
        ) is not GatewayDispatchClaimCoordinator or not coordinator.matches_owner(
            account_scope, service_generation
        ):
            raise ValueError("ctp_gateway_dispatch_owner_mismatch")
        with self._query_state_lock:
            if self._gateway_td_dispatch_coordinator is not None:
                raise ValueError("ctp_gateway_dispatch_coordinator_already_bound")
            self._gateway_td_dispatch_coordinator = coordinator

    def _gateway_td_connection_change(self):
        """Invalidate selected TD source writers, without CTP lock inversion."""
        return _gateway_partial_source_change(
            getattr(self, "_gateway_td_dispatch_coordinator", None)
        )

    def _on_front_connected(self) -> None:
        with self._query_state_lock:
            self._revoke_execution_gate_locked("ctp_execution_gate_connection_generation_changed")
            self._session_native_api = self._api
            # The registered front is fixed by start(); a reconnect does not
            # accept a mutable public ``front`` replacement.
            self._session_native_front = self._bound_front
            # A new connection supersedes a retry armed for the previous one;
            # it authenticates at once and its refusals count afresh.
            self._cancel_session_retry_locked()
            self._session_retry_generation = self._connection_generation + 1
            self._session_retry_failures = 0
            self._connection_generation += 1
            self._execution_preflight_epoch += 1
            self._connected = True
            self._ready = False
            self._authentication_state = "authenticating"
            self._login_state = "not_started"
            self._login_identity_observation = None
            self._trading_day = ""
            self._authentication_request_id = None
            self._authentication_connection_generation = None
            self._login_request_id = None
            self._login_connection_generation = None
            self._settlement_state = "unknown"
            self._settlement_request_id = None
            self._settlement_connection_generation = None
            self._settlement_account_fingerprint = None
            self._settlement_trading_day = None
            self._settlement_proof_source = "none"
            self._settlement_proof_query_request_id = None
            self._settlement_readback_verified = False
            self._last_session_error = {}

    def _on_front_disconnected(
        self, reason: Any, *, query_completion_origin: str = "front_disconnected"
    ) -> None:
        with self._query_state_lock:
            self._settlement_observation_epoch += 1
            # The link is gone: a pending same-connection retry is void; the
            # native API reconnects by itself and authenticates again.
            self._cancel_session_retry_locked()
            if query_completion_origin == "front_disconnected":
                _logger.warning(
                    "CTP trader front disconnected (reason=%s, generation=%s)",
                    reason,
                    self._connection_generation,
                )
            self._revoke_execution_gate_locked("ctp_execution_gate_disconnected")
            self._session_native_api = None
            self._session_native_front = None
            self._execution_preflight_epoch += 1
            self._connected = False
            self._ready = False
            self._authentication_state = "disconnected"
            self._login_state = "disconnected"
            self._login_identity_observation = None
            self._trading_day = ""
            self._authentication_request_id = None
            self._authentication_connection_generation = None
            self._login_request_id = None
            self._login_connection_generation = None
            self._settlement_state = "unknown"
            self._settlement_request_id = None
            self._settlement_connection_generation = None
            self._settlement_account_fingerprint = None
            self._settlement_trading_day = None
            self._settlement_proof_source = "none"
            self._settlement_proof_query_request_id = None
            self._settlement_readback_verified = False
            self._last_session_error = {"disconnect_reason": reason}
            # The vendor session that owned an outstanding ReqQry* is gone.
            self._query_native_inflight = None
            for accumulator in self._query_history.values():
                if accumulator.sealed:
                    continue
                accumulator.record_completion_origin(query_completion_origin)
                accumulator.error_code = -2
                accumulator.error_message = "connection_lost"
                accumulator.completed_at_utc = datetime.now(UTC)
                accumulator.sealed = True
                accumulator.event.set()

    # -- authentication, login and same-connection retry ---------------------
    def _begin_authenticate_locked(self) -> tuple[Any, int, int]:
        """Record one authentication request of the current link (lock held)."""

        field = CThostFtdcReqAuthenticateField()
        field.BrokerID = self._bound_broker_id
        field.UserID = self._bound_user_id
        field.AppID = self.app_id
        field.AuthCode = self.auth_code
        request_id = self._next_request_id()
        generation = self._connection_generation
        self._authentication_state = "authenticating"
        self._authentication_request_id = request_id
        self._authentication_connection_generation = generation
        self._record_request("authenticate")
        return field, request_id, generation

    def _submit_authenticate(self, api: Any, generation: int, request_id: int, field: Any) -> None:
        """Send one authentication request; a refused submit may arm a retry."""

        try:
            ret = self._invoke_session_native_request(api, "ReqAuthenticate", field, request_id)
        except Exception as exc:
            error = {"error": "authentication_submit_failed", "detail": type(exc).__name__}
            code: Any = -1
        else:
            if ret in (None, 0):
                return
            error = {"error": "authentication_submit_rejected", "submit_code": ret}
            code = ret
        retry_in = None
        with self._gateway_td_connection_change(), self._query_state_lock:
            if (
                self._authentication_request_id == request_id
                and self._authentication_connection_generation == generation
                and self._connection_generation == generation
            ):
                self._authentication_state = "failed"
                self._last_session_error = error
                retry_in = self._schedule_session_retry_locked(
                    generation, transient_submit_code(code), "authenticate"
                )
        _logger.warning(
            "CTP trader authentication request rejected (generation=%s, result=%s, retry_in=%s)",
            generation,
            code,
            retry_in,
        )

    def _begin_user_login_locked(self) -> tuple[Any, int, int]:
        """Record one login request of the current link (lock held)."""

        field = CThostFtdcReqUserLoginField()
        field.BrokerID = self._bound_broker_id
        field.UserID = self._bound_user_id
        field.Password = self.password
        request_id = self._next_request_id()
        generation = self._connection_generation
        self._login_state = "logging_in"
        self._login_request_id = request_id
        self._login_connection_generation = generation
        self._record_request("login")
        return field, request_id, generation

    def _submit_user_login(self, api: Any, generation: int, request_id: int, field: Any) -> None:
        """Send one login request; a refused submit may arm a retry."""

        try:
            ret = self._invoke_session_native_request(
                api,
                "ReqUserLogin",
                field,
                request_id,
                request_submitter=lambda pinned_api, request_args: _submit_trader_user_login(
                    pinned_api, *request_args
                ),
            )
        except Exception as exc:
            error = {
                "error": "login_submit_failed",
                "detail": (exc.code if isinstance(exc, CtpNativeAbiError) else type(exc).__name__),
            }
            code: Any = -1
        else:
            if ret in (None, 0):
                return
            error = {"error": "login_submit_rejected", "submit_code": ret}
            code = ret
        retry_in = None
        with self._gateway_td_connection_change(), self._query_state_lock:
            if (
                self._login_request_id == request_id
                and self._login_connection_generation == generation
                and self._connection_generation == generation
            ):
                self._login_state = "failed"
                self._login_identity_observation = None
                self._trading_day = ""
                self._last_session_error = error
                retry_in = self._schedule_session_retry_locked(
                    generation, transient_submit_code(code), "login"
                )
        _logger.warning(
            "CTP trader login request rejected (generation=%s, result=%s, retry_in=%s)",
            generation,
            code,
            retry_in,
        )

    def _schedule_session_retry_locked(
        self, generation: Any, retryable: bool, step: str
    ) -> float | None:
        """Count one refusal and arm at most one retry of ``step`` (lock held).

        ``step`` is ``"authenticate"`` or ``"login"``.  Returns the delay, or
        ``None`` when no retry was armed (not retryable, disabled, the link is
        gone, or the per-connection cap was reached).
        """

        if self._session_retry_generation != generation:
            self._session_retry_generation = generation
            self._session_retry_failures = 0
        self._session_retry_failures += 1
        if (
            retryable is not True
            or self.session_retry_enabled is not True
            or step not in ("authenticate", "login")
            or type(generation) is not int
            or self._connection_generation != generation
            or not self._connected
            or self._api is None
            or self._spi is None
            or self._session_native_api is not self._api
        ):
            return None
        delay = relogin_delay(self._session_retry_failures)
        if delay is None:
            return None
        self._cancel_session_retry_locked()
        token = object()
        timer = self._session_retry_timer_factory(
            delay, self._session_retry_due, args=(token, generation, step, self._api, self._spi)
        )
        timer.daemon = True
        self._session_retry_timer = timer
        self._session_retry_token = token
        self._session_retry_binding = _TraderSessionRetryBinding(
            timer, token, generation, step, self._api, self._spi
        )
        try:
            timer.start()
        except BaseException:
            self._session_retry_timer = None
            self._session_retry_token = None
            self._session_retry_binding = None
            timer.cancel()
            raise
        return delay

    def _cancel_session_retry_locked(self) -> None:
        timer = self._session_retry_timer
        self._session_retry_timer = None
        self._session_retry_token = None
        self._session_retry_binding = None
        if timer is not None:
            timer.cancel()

    def _session_retry_current_locked(self, *, api: Any, spi: Any) -> bool:
        """Check a genuinely pending built-in timer, without scheduling or I/O."""
        binding = self._session_retry_binding
        if (
            type(binding) is not _TraderSessionRetryBinding
            or type(binding.timer) is not threading.Timer
            or binding.timer is not self._session_retry_timer
            or binding.token is not self._session_retry_token
            or binding.api is not api
            or binding.spi is not spi
            or self._api is not api
            or self._spi is not spi
            or self._session_native_api is not api
            or self._connected is not True
            or self.session_retry_enabled is not True
            or type(binding.generation) is not int
            or binding.generation != self._connection_generation
            or binding.generation != self._session_retry_generation
            or binding.step not in ("authenticate", "login")
            or binding.timer.finished.is_set()
            or not binding.timer._started.is_set()
        ):
            return False
        function = binding.timer.function
        if (
            getattr(function, "__self__", None) is not self
            or getattr(function, "__func__", None) is not TraderClient._session_retry_due
            or type(binding.timer.args) is not tuple
            or len(binding.timer.args) != 5
            or binding.timer.args[0] is not binding.token
            or type(binding.timer.args[1]) is not int
            or binding.timer.args[1] != binding.generation
            or type(binding.timer.args[2]) is not str
            or binding.timer.args[2] != binding.step
            or binding.timer.args[3] is not api
            or binding.timer.args[4] is not spi
            or binding.timer.kwargs
        ):
            return False
        return bool(
            (
                binding.step == "authenticate"
                and self._authentication_state == "failed"
                and self._login_state == "not_started"
            )
            or (
                binding.step == "login"
                and self._authentication_state == "authenticated"
                and self._login_state == "failed"
            )
        )

    def _session_retry_due(
        self, token: object, generation: int, step: str, api: Any, spi: Any
    ) -> None:
        """Timer callback: resend the refused step if the same link still waits."""

        with self._gateway_td_connection_change(), self._query_state_lock:
            if self._session_retry_token is not token:
                return
            self._session_retry_timer = None
            self._session_retry_token = None
            self._session_retry_binding = None
            if (
                self._api is not api
                or self._spi is not spi
                or self._session_native_api is not api
                or not self._connected
                or self._connection_generation != generation
            ):
                return
            if step == "authenticate":
                if self._authentication_state != "failed":
                    return
                field, request_id, _ = self._begin_authenticate_locked()
            else:
                if self._authentication_state != "authenticated" or self._login_state != "failed":
                    return
                field, request_id, _ = self._begin_user_login_locked()
            attempt = self._session_retry_failures + 1
        _logger.info("CTP trader %s retry (generation=%s, attempt=%s)", step, generation, attempt)
        if step == "authenticate":
            self._submit_authenticate(api, generation, request_id, field)
        else:
            self._submit_user_login(api, generation, request_id, field)

    @property
    def last_login_trading_day(self) -> str | None:
        """Trading day of the latest accepted login (kept across reconnects)."""

        with self._query_state_lock:
            return self._last_login_trading_day

    def _require_settlement_write_locked(
        self,
        execution_capability: object | None,
        settlement_authorization: object | None,
        settlement_environment_profile: object | None,
        settlement_environment_verified: object,
    ) -> _CtpSettlementAuthorization:
        installed = self._execution_gate_capability
        if installed is None or not _is_ctp_core_execution_authority(installed):
            raise CtpExecutionGateError("ctp_execution_gate_capability_required")
        if execution_capability is not installed:
            raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
        self._require_bound_identity_locked(require_active_front=True)
        if (
            type(settlement_authorization) is not _CtpSettlementAuthorization
            or settlement_authorization._seal is not _CTP_EXECUTION_AUTHORIZATION_SEAL
            or settlement_authorization._client_ref() is not self
            or settlement_authorization._capability is not installed
            or settlement_authorization._used
            or settlement_authorization._scope != "settlement_confirmation"
            or settlement_authorization._budget != 1
            or settlement_authorization._connection_generation != self._connection_generation
            or settlement_authorization._account_fingerprint != f"acct_{self._account_fingerprint}"
            or settlement_authorization._trading_day != self._trading_day
            or settlement_environment_verified is not True
            or str(settlement_environment_profile or "").strip()
            != settlement_authorization._environment_profile
        ):
            raise CtpExecutionGateError("ctp_settlement_authorization_required")
        if self.auto_settlement_confirm is not False:
            raise CtpExecutionGateError("ctp_execution_gate_auto_settlement_confirm_enabled")
        if self._execution_gate_proof is not None:
            raise CtpExecutionGateError("ctp_execution_gate_settlement_requires_disarmed")
        if not self.is_read_only_ready or self._connection_generation <= 0 or not self._trading_day:
            raise CtpExecutionGateError("ctp_execution_gate_session_not_read_only_ready")
        if self._api is None or self._api is not self._session_native_api:
            raise CtpExecutionGateError("ctp_execution_gate_native_api_mismatch")
        if (
            self._api is not settlement_authorization._native_api
            or self._spi is not settlement_authorization._native_spi
        ):
            raise CtpExecutionGateError("ctp_settlement_authorization_required")
        if settlement_authorization._observation_check is not None:
            settlement_authorization._observation_check()
        return settlement_authorization

    def _request_settlement_confirmation(
        self,
        *,
        execution_capability: object | None = None,
        settlement_authorization: object | None = None,
        settlement_environment_profile: object | None = None,
        settlement_environment_verified: object = False,
        expected_generation: int | None = None,
    ) -> bool:
        with self._query_state_lock:
            authorization = self._require_settlement_write_locked(
                execution_capability,
                settlement_authorization,
                settlement_environment_profile,
                settlement_environment_verified,
            )
            if (
                expected_generation is not None
                and expected_generation != self._connection_generation
            ):
                return False
            if self._settlement_state == "confirmed":
                return True
            if (
                self._execution_gate_capability is not None
                and self._settlement_request_id is not None
            ):
                # One managed confirmation attempt is allowed per connection.
                return self._settlement_state == "confirming"
            api = self._api
            if api is None:
                raise CtpExecutionGateError("ctp_execution_gate_native_api_unavailable")
            # The terminal write consumes its independently issued budget and
            # invalidates every arm token/proof issued from the preceding
            # preflight epoch before a native method can run.
            authorization._used = True
            self._execution_preflight_epoch += 1
            self._revoke_execution_gate_locked("ctp_settlement_confirmation_invalidated_preflight")
            field = CThostFtdcSettlementInfoConfirmField()
            field.BrokerID = self._bound_broker_id
            field.InvestorID = self._bound_user_id
            request_id = self._next_request_id()
            self._settlement_done.clear()
            self._settlement_state = "confirming"
            self._settlement_request_id = request_id
            self._settlement_connection_generation = self._connection_generation
            self._settlement_account_fingerprint = self._account_fingerprint
            self._settlement_trading_day = self._trading_day
            self._ready = False
            self._settlement_readback_verified = False
            self._record_request("settlement_confirm")
            generation = self._connection_generation
        try:
            ret = self._invoke_session_native_request(
                api,
                "ReqSettlementInfoConfirm",
                field,
                request_id,
                settlement_authorization=authorization,
            )
        except Exception as exc:
            with self._query_state_lock:
                if (
                    self._settlement_state == "confirming"
                    and self._settlement_request_id == request_id
                    and self._settlement_connection_generation == generation
                    and self._connection_generation == generation
                ):
                    self._settlement_observation_epoch += 1
                    self._settlement_state = "failed"
                    self._last_session_error = {
                        "error": "settlement_confirm_submit_failed",
                        "detail": type(exc).__name__,
                    }
            return False
        if ret not in (None, 0):
            with self._query_state_lock:
                if (
                    self._settlement_state == "confirming"
                    and self._settlement_request_id == request_id
                    and self._settlement_connection_generation == generation
                    and self._connection_generation == generation
                ):
                    self._settlement_observation_epoch += 1
                    self._settlement_state = "failed"
                    self._last_session_error = {
                        "error": "settlement_confirm_submit_rejected",
                        "submit_code": ret,
                    }
            return False
        with self._query_state_lock:
            if self._connection_generation != generation:
                return False
            if self._settlement_request_id != request_id:
                return False
            if self._settlement_state == "failed":
                return False
            return True

    def _accept_settlement_callback(self, request_id: int, field: Any = None) -> bool:
        """Fence confirmation responses by request, generation and pending state."""
        with self._query_state_lock:
            accepted = (
                self._settlement_state == "confirming"
                and self._settlement_request_id == int(request_id)
                and self._settlement_connection_generation == self._connection_generation
                and self._settlement_account_fingerprint == self._account_fingerprint
                and self._settlement_trading_day == self._trading_day
            )
            field_broker = str(getattr(field, "BrokerID", "") or "")
            field_investor = str(getattr(field, "InvestorID", "") or "")
            field_trading_day = str(
                getattr(field, "TradingDay", "") or getattr(field, "ConfirmDate", "") or ""
            )
            if field_broker and field_broker != self._bound_broker_id:
                accepted = False
            if field_investor and field_investor != self._bound_user_id:
                accepted = False
            if field_trading_day and field_trading_day != self._trading_day:
                accepted = False
            if not accepted:
                self._settlement_late_callback_count += 1
                return False
            return True

    def confirm_settlement(
        self,
        timeout: float = 5.0,
        *,
        _execution_capability: object | None = None,
        _settlement_authorization: object | None = None,
        _settlement_environment_profile: object | None = None,
        _settlement_environment_verified: object = False,
    ) -> bool:
        """Submit confirmation; trading stays read-only until server readback."""
        with self._query_state_lock:
            self._require_settlement_write_locked(
                _execution_capability,
                _settlement_authorization,
                _settlement_environment_profile,
                _settlement_environment_verified,
            )
            if not self.is_read_only_ready:
                return False
            if self._settlement_state == "confirmed":
                return True
        if not self._request_settlement_confirmation(
            execution_capability=_execution_capability,
            settlement_authorization=_settlement_authorization,
            settlement_environment_profile=_settlement_environment_profile,
            settlement_environment_verified=_settlement_environment_verified,
        ):
            return False
        if not self._settlement_done.wait(max(float(timeout), 0.0)):
            with self._query_state_lock:
                if self._settlement_state == "confirmed":
                    return True
                if self._settlement_state == "confirming":
                    self._settlement_observation_epoch += 1
                    self._settlement_state = "failed"
                    self._ready = False
                    self._last_session_error = {"error": "settlement_confirm_timeout"}
                return False
        return self._settlement_state == "confirmed"

    def get_session_state(self) -> dict[str, Any]:
        """Return distinct authentication, login, settlement and query state."""
        with self._query_state_lock:
            execution_gate = self._execution_gate_state_locked()
            return {
                "connected": self._connected,
                "auth_state": self._authentication_state,
                "login_state": self._login_state,
                "settlement_state": self._settlement_state,
                "read_only_ready": self.is_read_only_ready,
                "trading_ready": self.is_trading_ready,
                "ready": self.is_ready,
                "auto_settlement_confirm": self.auto_settlement_confirm,
                "front_id": self._front_id,
                "session_id": self._session_id,
                "trading_day": self._trading_day,
                "connection_generation": self._connection_generation,
                "account_fingerprint": self._account_fingerprint,
                "settlement_request_id": self._settlement_request_id,
                "settlement_connection_generation": self._settlement_connection_generation,
                "settlement_account_fingerprint": self._settlement_account_fingerprint,
                "settlement_trading_day": self._settlement_trading_day,
                "settlement_late_callback_count": self._settlement_late_callback_count,
                "settlement_proof_source": self._settlement_proof_source,
                "settlement_proof_query_request_id": self._settlement_proof_query_request_id,
                "settlement_readback_verified": (self._has_current_settlement_readback_locked()),
                "authentication_request_id": self._authentication_request_id,
                "authentication_connection_generation": (
                    self._authentication_connection_generation
                ),
                "authentication_late_callback_count": (self._authentication_late_callback_count),
                "login_request_id": self._login_request_id,
                "login_connection_generation": self._login_connection_generation,
                "login_late_callback_count": self._login_late_callback_count,
                "request_counts": dict(self._request_counts),
                "last_error": dict(self._last_session_error),
                "execution_gate_managed": execution_gate["managed"],
                "execution_gate_armed": execution_gate["armed"],
                "execution_gate_connection_generation": execution_gate["connection_generation"],
                "execution_gate_instrument": execution_gate["instrument"],
                "execution_gate_scope_version": execution_gate["scope_version"],
                "execution_gate_authorized_instruments": execution_gate["authorized_instruments"],
                "execution_gate_proof_sha256": execution_gate["proof_sha256"],
                "execution_gate_revocation_reason": execution_gate["revocation_reason"],
            }

    def issued_query_evidence(self, issuer: object) -> bool:
        """Whether ``issuer`` is this client's private query-evidence issuer.

        Identity only: lets a consumer check that a session scope or query
        source came from this exact client without exposing the issuer.
        """

        return issuer is self._query_evidence_issuer

    def get_query_session_scope(self) -> _QuerySessionScope:
        """Return an opaque typed scope for strict read-only query consumers.

        The returned object is issued by this client instance and carries the
        current account/day/generation identity.  It is separate from the
        historical mapping returned by :meth:`get_session_state`, which stays
        a compatibility diagnostic view and cannot certify a query result.
        """

        # Capture this strict scope after the public session read.  This
        # preserves query-completion-to-scope latency in the same clock
        # domain when a client supplies a delayed session readback.  The
        # mapping returned by that read is deliberately ignored: only the
        # typed scope created below is trusted by evidence consumers.
        self.get_session_state()
        with self._query_state_lock:
            observation = self._current_login_identity_locked()
            if observation is None:
                broker_id = ""
                investor_id = ""
                trading_day = ""
                account_fingerprint = ""
                read_only_ready = False
            else:
                broker_id = observation.broker_id
                investor_id = observation.user_id
                trading_day = observation.trading_day
                account_fingerprint = hashlib.sha256(
                    f"{broker_id}:{investor_id}".encode()
                ).hexdigest()[:16]
                read_only_ready = True
            return _new_query_session_scope(
                issuer=self._query_evidence_issuer,
                account_fingerprint=account_fingerprint,
                connection_generation=self._connection_generation,
                trading_day=trading_day,
                broker_id=broker_id,
                investor_id=investor_id,
                read_only_ready=read_only_ready,
                captured_at_utc=datetime.now(UTC),
                captured_monotonic=time.monotonic(),
                source_tags=self._query_source_tags_locked(),
            )

    def _query_source_tags_locked(
        self,
    ) -> tuple[str, str, str, str, int, int] | None:
        """Capture the current immutable native callback-source identity.

        The callback registration's connection generation is intentionally
        retained as its own source tag. It can differ from the logical query
        connection generation after the initial front-connected callback.
        """

        api = self._api
        spi = self._spi
        if api is None or spi is None:
            return None
        tags = getattr(spi, "_callback_source_tags", None)
        if tags is not None:
            values = (
                getattr(tags, "source_instance_id", None),
                getattr(tags, "native_client_epoch", None),
                getattr(tags, "native_api_source_id", None),
                getattr(tags, "native_spi_source_id", None),
                getattr(tags, "native_api_generation", None),
                getattr(tags, "connection_generation", None),
            )
        else:
            values = (
                self._callback_source_instance_id,
                self._native_client_epoch,
                self._native_api_source_id,
                getattr(spi, "_native_spi_source_id", None),
                self._native_api_generation,
                self._connection_generation,
            )
        if (
            any(type(value) is not str or not value for value in values[:4])
            or type(values[4]) is not int
            or values[4] <= 0
            or type(values[5]) is not int
            or values[:3]
            != (
                self._callback_source_instance_id,
                self._native_client_epoch,
                self._native_api_source_id,
            )
            or values[3] != getattr(spi, "_native_spi_source_id", None)
            or values[4] != self._native_api_generation
        ):
            return None
        return values

    def _current_login_identity_locked(
        self,
    ) -> _TraderLoginIdentityObservation | None:
        observation = self._login_identity_observation
        ingress = self._callback_ingress
        if (
            (ingress is not None and ingress.poisoned)
            or type(observation) is not _TraderLoginIdentityObservation
            or observation._seal is not _TRADER_LOGIN_IDENTITY_SEAL
            or observation.connection_generation != self._connection_generation
            or observation.connection_generation <= 0
            or observation.request_id <= 0
            or observation.broker_id != self._bound_broker_id
            or observation.user_id != self._bound_user_id
            or observation.trading_day != self._trading_day
            or self._login_state != "logged_in"
            or self._authentication_state != "authenticated"
            or not self._connected
        ):
            return None
        if not self._bound_identity_is_current(require_active_front=False):
            return None
        return observation

    def get_request_counts(self) -> dict[str, int]:
        """Return a read-only snapshot of native requests issued this session."""
        with self._query_state_lock:
            return dict(self._request_counts)

    def _reserve_start_generation(self) -> int:
        """Reserve one startup generation before creating the native API."""

        with self._gateway_td_connection_change(), self._query_state_lock:
            # Preserve the managed-gate revocation contract even when this is
            # a rejected re-entrant start attempt.
            self._revoke_execution_gate_locked("ctp_execution_gate_client_start")
            if self._pending_native_join_api_ids:
                raise RuntimeError("ctp_trader_client_native_join_pending")
            if self._api is not None or self._starting_generation is not None:
                raise RuntimeError("ctp_trader_client_already_started")
            if self._startup_api_phase == "factory_uncertain":
                raise RuntimeError("ctp_trader_client_startup_factory_uncertain")
            if self._startup_api_phase == "api_created":
                startup_api = self._startup_native_api
                if (
                    startup_api is None
                    or self._last_stopped_native_api is not startup_api
                    or not _ctp_native_api_release_confirmed(startup_api)
                ):
                    raise RuntimeError("ctp_trader_client_startup_api_custody_unresolved")
            self._lifecycle_generation += 1
            generation = self._lifecycle_generation
            self._starting_generation = generation
            self._startup_cancel_event.clear()
            return generation

    def _clear_start_reservation(self, generation: int) -> None:
        with self._query_state_lock:
            if self._starting_generation == generation:
                self._starting_generation = None

    def _is_start_current_locked(self, api: Any, spi: Any, generation: int) -> bool:
        return (
            self._lifecycle_generation == generation
            and self._starting_generation == generation
            and self._api is api
            and self._spi is spi
            and not self._startup_cancel_event.is_set()
        )

    def _run_startup_call(
        self,
        api: Any,
        spi: Any,
        generation: int,
        callback: Callable[[], Any],
        *,
        starts_native_thread: bool = False,
    ) -> tuple[bool, bool]:
        """Run one native startup call with pre/post cancellation fences."""

        with self._query_state_lock:
            if not self._is_start_current_locked(api, spi, generation):
                return False, False
            if starts_native_thread:
                # A re-entrant stop from Init() must treat the API as live
                # before the vendor is allowed to create its callback thread.
                self._native_init_started = True
                self._join_active = self._join_observer_for_api_locked(api)
            # stop() sets its event before it waits for this lock.  Repeat the
            # precondition immediately before entering native code so a stop
            # that arrived during the preceding bookkeeping cancels this step.
            if not self._is_start_current_locked(api, spi, generation):
                if starts_native_thread:
                    self._native_init_started = False
                    self._join_active = False
                return False, False
            ingress = self._callback_ingress
            self._native_request_inflight_refs += 1
            if ingress is not None:
                ingress.native_call_refs += 1

        callback_failed = False
        try:
            callback()
        except BaseException:
            callback_failed = True
            raise
        finally:
            with self._query_state_lock:
                self._native_request_inflight_refs = max(0, self._native_request_inflight_refs - 1)
                if ingress is not None:
                    ingress.native_call_refs = max(0, ingress.native_call_refs - 1)
                    if callback_failed:
                        self._poison_callback_ingress_locked("native_call_ambiguous")
                self._maybe_finish_deferred_native_release_locked()
        with self._query_state_lock:
            return True, self._is_start_current_locked(api, spi, generation)

    def _abort_startup(
        self,
        api: Any,
        spi: Any,
        generation: int,
        *,
        native_init_may_be_live: bool = False,
    ) -> bool:
        """Clean up a failed startup only while this generation owns it."""

        release_now = False
        observe_join = False
        release_inline = False
        with self._gateway_td_connection_change(), self._query_state_lock:
            if not self._is_start_current_locked(api, spi, generation):
                return False
            native_live = native_init_may_be_live or self._native_init_started
            join_observer = self._join_observer_for_api_locked(api)
            if native_live:
                self._pending_native_join_api_ids.add(id(api))
                _retain_live_ctp_native_session(api, spi, self._thread if join_observer else None)
                observe_join = join_observer
                # A Join observer is installed below for this exact retained
                # API.  Record the same bounded join facts the normal stop path
                # records so a later receipt cannot report join_required=False.
                self._last_stop_join_required = bool(join_observer)
                self._last_stop_join_thread = self._thread
                self._last_stop_join_tracker = self._native_join_tracker
                if not join_observer and self._callback_ingress_deferred_cleanup is None:
                    # Record the owner in this lock: re-recording it after the
                    # lock could revive a record a drained worker had already
                    # released and cleared.
                    self._callback_ingress_deferred_cleanup = (api, spi, True, False, False)
            else:
                self._pending_native_join_api_ids.add(id(api))
                if join_observer:
                    release_now = True
                else:
                    _retain_live_ctp_native_session(api, spi, None)
                    self._callback_ingress_deferred_cleanup = (api, spi, False, False, False)
                    # Init was never entered, so release promptly once no
                    # lease is in flight. Claim before ``_api`` is cleared so
                    # the ingress setter cannot schedule a second worker.
                    release_inline = self._claim_uninitialized_no_join_release_locked(api)
            self._api = None
            self._thread = None
            self._join_active = False
            self._native_init_started = False
            self._starting_generation = None
            self._lifecycle_generation += 1
            # Record this exact API as the one startup cleanup stopped so a
            # retry can pass the custody guard once Release is confirmed.
            self._last_stopped_native_api = api
            self._last_stopped_connection_generation = self._connection_generation

        if observe_join:
            with suppress(Exception):
                api.RegisterSpi(None)
            self._start_join_observer(api)
        elif release_now:
            self._release_native_api_immediately(api, spi)
        elif release_inline:
            self._finish_deferred_native_release()
        elif not join_observer:
            with self._query_state_lock:
                self._maybe_finish_deferred_native_release_locked()
        return True

    def _join_native_api(self, api: Any, *, _already_claimed: bool = False) -> None:
        if not _already_claimed and not _claim_ctp_native_join(api):
            return
        tracker = self._native_join_tracker
        tracker.begin()
        join_returned = False
        try:
            join_result = api.Join()
            join_returned = True
            tracker.returned(join_result)
            _mark_ctp_native_join_returned(api)
        except BaseException as exc:
            tracker.failed(exc)
            raise
        finally:
            if join_returned:
                with self._query_state_lock:
                    if self._api is api:
                        self._join_active = False
                        self._native_init_started = False
                    if self._thread is threading.current_thread():
                        self._thread = None
                retired_session_released = _release_retired_ctp_native_session_after_join(api)
                if retired_session_released:
                    with self._query_state_lock:
                        self._pending_native_join_api_ids.discard(id(api))
                        _clear_ctp_native_join_observer_policy(
                            self._join_observer_policy_by_api_id, api
                        )

    def wait_native_join(self, timeout: float) -> CtpNativeJoinWaitResult:
        """Wait at most ``timeout`` seconds for the latest native Join call.

        ``timeout`` must be finite and between zero and 60 seconds. The typed
        result reports whether Join returned or raised; a returned Join does
        not certify a successful ``Release`` or an empty process.
        """

        return self._native_join_tracker.wait(timeout)

    def _start_join_observer(self, api: Any) -> bool:
        """Start one Join observer for either the current or retired session."""

        with self._query_state_lock:
            if not self._join_observer_for_api_locked(api):
                return False
        thread = threading.Thread(
            target=self._join_native_api,
            args=(api,),
            kwargs={"_already_claimed": True},
            daemon=True,
        )
        with self._query_state_lock:
            if self._api is api:
                if self._thread is not None or not _claim_ctp_native_join(api):
                    return False
                self._thread = thread
                self._join_active = True
            elif not _set_retired_ctp_native_session_join_thread(api, thread):
                return False
        thread.start()
        return True

    def start(self, block=False, *, join_observer=True):
        """Start this API generation, optionally without a Join observer."""

        if type(join_observer) is not bool:
            raise ValueError("join_observer must be an exact bool")
        if block and not join_observer:
            raise ValueError("join_observer=False cannot be combined with block=True")
        with self._query_state_lock:
            ingress_state = self._callback_ingress
            if ingress_state is not None and (
                ingress_state.poisoned or ingress_state.phase != "PRE_START"
            ):
                raise CtpExecutionGateError("ctp_callback_ingress_owner_not_startable")
        _check_native_module()
        generation = self._reserve_start_generation()
        with self._query_state_lock:
            # A fresh start is admitted only after the previous exact API has
            # left native custody. Reset the single-attempt startup projection
            # only after that reservation succeeds.
            self._startup_api_attempt_id = None
            self._startup_api_phase = "preflight_no_owner"
            self._startup_native_api = None
            self._startup_base_connection_generation = self._connection_generation
            self._last_stopped_native_api = None
            self._last_stopped_connection_generation = 0
            self._last_stop_join_required = False
            self._last_stop_join_thread = None
            self._last_stop_join_tracker = None
        try:
            with self._query_state_lock:
                self._require_bound_identity_locked(require_active_front=False)
            flow = (
                self._trusted_flow.native_path("td")
                if self._trusted_flow is not None
                else _flow_dir(f"td_{self._bound_broker_id}_{self._bound_user_id}")
            )
        except BaseException:
            self._clear_start_reservation(generation)
            raise
        api = None
        api_attempt_id = uuid.uuid4().hex
        with self._query_state_lock:
            self._startup_api_attempt_id = api_attempt_id
            self._startup_api_phase = "factory_uncertain"
        try:
            api = CThostFtdcTraderApi.CreateFtdcTraderApi(flow)
            if api is None:
                # A factory that was entered but returned no usable object is
                # not proof that no native allocation occurred.
                raise RuntimeError("ctp_native_api_factory_returned_no_api")
            with self._query_state_lock:
                self._join_observer_policy_by_api_id[id(api)] = (api, join_observer)
                self._startup_native_api = api
                self._startup_api_phase = "api_created"
                self._native_init_started = False
                self._join_active = False
                self._native_join_tracker = _CtpNativeJoinTracker()
            _register_ctp_native_api(api)
        except BaseException:
            with self._query_state_lock:
                self._poison_callback_ingress_locked("source_gap")
            if api is not None:
                try:
                    self._stop_uninitialized_native_api(api, spi=None)
                except BaseException:
                    pass
            self._clear_start_reservation(generation)
            raise
        with self._query_state_lock:
            cancelled_before_spi = (
                self._starting_generation != generation
                or self._lifecycle_generation != generation
                or self._startup_cancel_event.is_set()
            )
        if cancelled_before_spi:
            with self._query_state_lock:
                self._poison_callback_ingress_locked("owner_stop")
            self._stop_uninitialized_native_api(api, spi=None)
            self._clear_start_reservation(generation)
            return
        try:
            spi = _TraderSpi(self, api)
        except BaseException:
            with self._query_state_lock:
                self._poison_callback_ingress_locked("source_gap")
            try:
                self._stop_uninitialized_native_api(api, spi=None)
            except BaseException:
                pass
            self._clear_start_reservation(generation)
            raise
        with self._gateway_td_connection_change(), self._query_state_lock:
            if (
                self._starting_generation != generation
                or self._lifecycle_generation != generation
                or self._startup_cancel_event.is_set()
            ):
                cancelled_before_registration = True
            else:
                cancelled_before_registration = False
                # Keep the exact API in startup custody while SPI construction
                # runs. Publishing it on ``_api`` here would let a concurrent
                # stop call Release while the constructor is still using it.
                self._api = api
                self._spi = spi
                spi._native_api_generation = self._native_api_generation
                spi._native_client_epoch = self._native_client_epoch
                spi._native_api_source_id = self._native_api_source_id
                from .callback_ingress import CtpTraderCallbackSourceTagsV2

                spi._callback_source_tags = CtpTraderCallbackSourceTagsV2(
                    source_instance_id=self._callback_source_instance_id,
                    native_client_epoch=self._native_client_epoch,
                    native_api_source_id=self._native_api_source_id,
                    native_spi_source_id=spi._native_spi_source_id,
                    native_api_generation=self._native_api_generation,
                    connection_generation=self._connection_generation,
                )
                if self._callback_ingress is not None:
                    self._callback_ingress.current_source_tags = (
                        spi._callback_source_tags.source_instance_id,
                        spi._callback_source_tags.native_client_epoch,
                        spi._callback_source_tags.native_api_source_id,
                        spi._callback_source_tags.native_spi_source_id,
                        spi._callback_source_tags.native_api_generation,
                        spi._callback_source_tags.connection_generation,
                    )
                    self._callback_ingress.current_source_tags_object = spi._callback_source_tags
                    self._callback_ingress.phase = "PRE_LOGIN"
                self._native_init_started = False
                self._join_active = False
                self._native_join_tracker = _CtpNativeJoinTracker()
        if cancelled_before_registration:
            with self._query_state_lock:
                self._poison_callback_ingress_locked("owner_stop")
            self._stop_uninitialized_native_api(api, spi=spi)
            return

        init_invoked = False

        # ``RegisterFront`` below always receives this immutable value.  Keep
        # the exact native-front binding alongside the native API so a later
        # public ``front`` mutation cannot be mistaken for a verified
        # environment on reconnect.
        with self._gateway_td_connection_change(), self._query_state_lock:
            source_changed = self._api is not api or self._spi is not spi
            if not source_changed:
                self._session_native_front = self._bound_front
        if source_changed:
            self._abort_startup(api, spi, generation)
            return

        def init_native_api() -> None:
            nonlocal init_invoked
            init_invoked = True
            api.Init()

        try:
            startup_calls = (
                lambda: api.RegisterSpi(spi),
                lambda: api.SubscribePrivateTopic(int(self.private_topic_resume_type)),
                lambda: api.SubscribePublicTopic(int(self.public_topic_resume_type)),
                lambda: api.RegisterFront(self._bound_front),
            )
            for startup_call in startup_calls:
                invoked, active = self._run_startup_call(api, spi, generation, startup_call)
                if not invoked or not active:
                    self._abort_startup(api, spi, generation)
                    return
            invoked, active = self._run_startup_call(
                api,
                spi,
                generation,
                init_native_api,
                starts_native_thread=True,
            )
            if not invoked:
                self._abort_startup(api, spi, generation)
                return
            if not active:
                # stop() detached this API while Init was running. The exact
                # generation's policy owns its already-scheduled cleanup.
                if join_observer:
                    self._start_join_observer(api)
                return
        except BaseException:
            # Init is a void vendor call. Preserve the exact generation's
            # selected cleanup policy when it raises after entry.
            handled = self._abort_startup(
                api,
                spi,
                generation,
                native_init_may_be_live=init_invoked,
            )
            if init_invoked and not handled:
                # A concurrent stop may have set the cancellation fence while
                # Init raised.  Attach the observer whether it already
                # retained the session or is about to do so.
                if join_observer:
                    self._start_join_observer(api)
            raise

        if block:
            with self._query_state_lock:
                current = self._is_start_current_locked(api, spi, generation)
            if not current:
                self._start_join_observer(api)
                return
            try:
                self._join_native_api(api)
            except KeyboardInterrupt:
                pass
            finally:
                self.stop()
            return

        if join_observer:
            self._start_join_observer(api)

    def wait_ready(self, timeout=15, *, should_stop: Callable[[], bool] | None = None):
        """Wait for login, direct confirmation and matching server readback."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if should_stop is not None and should_stop():
                return False
            if self.is_ready:
                return True
            with self._query_state_lock:
                should_read_back = (
                    self.auto_settlement_confirm
                    and self.is_read_only_ready
                    and self._settlement_state == "confirmed"
                    and self._settlement_proof_source == "direct_confirmation"
                    and not self._has_current_settlement_readback_locked()
                )
            if should_read_back:
                remaining = max(0.0, deadline - time.monotonic())
                if should_stop is None:
                    self.verify_settlement_confirmation(timeout=min(5.0, remaining))
                else:
                    self.verify_settlement_confirmation(
                        timeout=min(5.0, remaining),
                        should_stop=should_stop,
                    )
                continue
            remaining = max(0.0, deadline - time.monotonic())
            interval = _CTP_STOP_POLL_SECONDS if should_stop is not None else 0.2
            time.sleep(min(interval, remaining))
        if should_stop is not None and should_stop():
            return False
        return self.is_ready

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
            started_at_utc=datetime.now(UTC),
            source_issuer=self._query_evidence_issuer,
            request_intent_filters=intent_items,
            request_intent_parameters=parameter_intent_items,
            trading_day=self._trading_day,
            broker_id=self._bound_broker_id,
            investor_id=self._bound_user_id,
            request_filters=filter_items,
            request_parameters=parameter_items,
            explicit_request_filters=tuple(sorted(explicit_request_filters)),
            started_monotonic=time.monotonic(),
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
        accumulator.completed_at_utc = datetime.now(UTC)
        accumulator.completed_monotonic = time.monotonic()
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
        slot_deadline = time.monotonic() + budget
        if issue_deadline is not None:
            slot_deadline = min(slot_deadline, issue_deadline)
        if not math.isfinite(slot_deadline):
            # An unbounded wait is refused rather than invented.
            slot_deadline = time.monotonic()
        while True:
            if should_stop is not None and should_stop():
                return self._local_query_failure(
                    request_type, "query_cancelled", completion_origin="local_cancel"
                )
            with self._query_state_lock:
                if not self._query_slot_blocking_locked():
                    break
            remaining = slot_deadline - time.monotonic()
            if remaining <= 0:
                return self._local_query_failure(
                    request_type,
                    "query_slot_busy",
                    timed_out=True,
                    completion_origin="query_slot_busy",
                )
            time.sleep(min(_CTP_QUERY_SLOT_POLL_SECONDS, remaining))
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
            terminal_callback_at_utc = datetime.now(UTC)
            terminal_callback_monotonic = time.monotonic()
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
            accumulator.last_callback_monotonic = time.monotonic()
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
                        else datetime.now(UTC)
                    )
                    accumulator.completed_monotonic = (
                        terminal_callback_monotonic
                        if terminal_callback_monotonic is not None
                        else time.monotonic()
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
        if issue_deadline is not None and time.monotonic() >= issue_deadline:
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
            if issue_deadline is not None and time.monotonic() >= issue_deadline:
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
            elapsed = time.monotonic() - self._last_query_submitted_at
            wait_time = self._query_interval - elapsed
            if wait_time > 0:
                if should_stop is None and issue_deadline is None:
                    time.sleep(wait_time)
                else:
                    stop_wait = threading.Event()
                    wait_deadline = time.monotonic() + wait_time
                    while True:
                        if should_stop is not None and should_stop():
                            return self._local_query_failure(
                                request_type,
                                "query_cancelled",
                                completion_origin="local_cancel",
                            )
                        now = time.monotonic()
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
            if issue_deadline is not None and time.monotonic() >= issue_deadline:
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
            if issue_deadline is not None and time.monotonic() >= issue_deadline:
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
            self._last_query_submitted_at = time.monotonic()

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
                    accumulator.completed_at_utc = datetime.now(UTC)
                    accumulator.completed_monotonic = time.monotonic()
                    accumulator.sealed = True
                    accumulator.event.set()
                return accumulator.result()
        if issue_deadline is not None and time.monotonic() >= issue_deadline:
            with self._query_state_lock:
                self._release_query_slot_locked(accumulator.request_id, request_type)
            return self._mark_query_deadline_exceeded(accumulator)
        self._record_request(f"query_{request_type}")
        if issue_deadline is not None and time.monotonic() >= issue_deadline:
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
                accumulator.completed_at_utc = datetime.now(UTC)
                accumulator.completed_monotonic = time.monotonic()
                accumulator.sealed = True
                accumulator.event.set()
                return accumulator.result()
        accumulator.submit_code = None if ret is None else int(ret)
        if ret not in (None, 0):
            # A rejected Req (-1/-2/-3) never became a vendor-side request.
            with self._query_state_lock:
                self._release_query_slot_locked(accumulator.request_id, request_type)
        if issue_deadline is not None and time.monotonic() >= issue_deadline:
            return self._mark_query_deadline_exceeded(accumulator)
        if ret not in (None, 0):
            with self._query_state_lock:
                accumulator.record_completion_origin("submit_rejected")
                accumulator.error_code = int(ret)
                accumulator.error_message = "query_submit_rejected"
                accumulator.completed_at_utc = datetime.now(UTC)
                accumulator.completed_monotonic = time.monotonic()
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
                    now = time.monotonic()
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
                        accumulator.completed_at_utc = datetime.now(UTC)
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
                        accumulator.completed_at_utc = datetime.now(UTC)
                        accumulator.completed_monotonic = now
                        accumulator.sealed = True
                        accumulator.event.set()
                        return accumulator.result()

                accumulator.event.wait(min(_CTP_STOP_POLL_SECONDS, remaining))
        elif should_stop is None:
            wait_deadline = time.monotonic() + max(float(timeout), 0.0)
            if issue_deadline is not None:
                wait_deadline = min(wait_deadline, issue_deadline)
            observed = accumulator.event.wait(max(wait_deadline - time.monotonic(), 0.0))
        else:
            wait_deadline = time.monotonic() + max(float(timeout), 0.0)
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
                remaining = wait_deadline - time.monotonic()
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
                    if issue_deadline is not None and time.monotonic() >= issue_deadline:
                        accumulator.record_completion_origin("deadline")
                        accumulator.error_message = "query_deadline_exceeded"
                    else:
                        accumulator.record_completion_origin("timeout")
                        accumulator.error_message = "query_timeout"
            if accumulator.completed_at_utc is None:
                accumulator.completed_at_utc = datetime.now(UTC)
                accumulator.completed_monotonic = time.monotonic()
            accumulator.sealed = True
            accumulator.event.set()
            return accumulator.result()

    def _mark_query_deadline_exceeded(self, accumulator: _QueryAccumulator) -> QueryResult[Any]:
        with self._query_state_lock:
            accumulator.record_completion_origin("deadline")
            accumulator.timed_out = True
            accumulator.error_message = "query_deadline_exceeded"
            if accumulator.completed_at_utc is None:
                accumulator.completed_at_utc = datetime.now(UTC)
                accumulator.completed_monotonic = time.monotonic()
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
        field = CThostFtdcQryTradingAccountField()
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
        field = CThostFtdcQryInvestorPositionField()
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
        field = CThostFtdcQryOrderField()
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
        field = CThostFtdcQryTradeField()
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
        deadline = time.monotonic() + float(timeout)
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
                started_at_utc=datetime.now(UTC),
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
            accumulator.completed_at_utc = datetime.now(UTC)
        if accumulator.completed_monotonic is None:
            accumulator.completed_monotonic = time.monotonic()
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
        now = time.monotonic()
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
                if time.monotonic() - self._last_query_submitted_at < self._query_interval:
                    return None
                try:
                    field = CThostFtdcQryInstrumentField()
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
                if time.monotonic() >= state.deadline:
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
                self._last_query_submitted_at = time.monotonic()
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
        state.submit_finished = time.monotonic()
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

    # ------------------------------------------------------------------
    # whole-account queries as request and response (I63-E130)
    # ------------------------------------------------------------------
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
                and time.monotonic() - self._last_query_submitted_at >= self._query_interval
            )
        finally:
            self._query_state_lock.release()

    def _nonblocking_request(self, kind: str) -> tuple[Any, str, dict[str, str]]:
        """Native field, method and filters of the unfiltered ``query_<kind>_result``."""
        broker_id, investor_id = self._bound_broker_id, self._bound_user_id
        if kind == "account":
            field, method = CThostFtdcQryTradingAccountField(), "ReqQryTradingAccount"
            intent = native_account_query_filters(
                "account", broker_id=broker_id, investor_id=investor_id
            )
        elif kind == "positions":
            field, method = CThostFtdcQryInvestorPositionField(), "ReqQryInvestorPosition"
            intent = native_account_query_filters(
                "positions",
                broker_id=broker_id,
                investor_id=investor_id,
                instrument_id="",
                exchange_id="",
            )
        elif kind == "orders":
            field, method = CThostFtdcQryOrderField(), "ReqQryOrder"
            intent = native_account_query_filters(
                "orders",
                broker_id=broker_id,
                investor_id=investor_id,
                instrument_id="",
                exchange_id="",
                order_sys_id="",
            )
        else:
            field, method = CThostFtdcQryTradeField(), "ReqQryTrade"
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
                started_at_utc=datetime.now(UTC),
                started_monotonic=time.monotonic(),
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
            accumulator.completed_at_utc = datetime.now(UTC)
            accumulator.completed_monotonic = time.monotonic()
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
                time.monotonic() + float(timeout) + self._query_interval,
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
            if time.monotonic() >= state.send_by:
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
                        or time.monotonic() - self._last_query_submitted_at < self._query_interval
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
                    self._last_query_submitted_at = time.monotonic()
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
            state.answer_by = time.monotonic() + state.timeout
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
            if time.monotonic() < state.answer_by:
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

    def query_instruments_result(
        self,
        instrument_id="",
        exchange_id="",
        product_id="",
        timeout=5,
        *,
        should_stop: Callable[[], bool] | None = None,
        max_duration: float | None = None,
        deadline_monotonic: float | None = None,
        max_records: int | None = None,
    ) -> QueryResult[Any]:
        """Read all visible instruments with empty filters, including options.

        Native fields are preserved alongside normalized reference metadata.
        Only ``complete=True`` proves the matching terminal packet; visibility
        is limited to the connected front, account and trading day. When
        ``max_duration`` is set, ``timeout`` bounds packet silence and the
        maximum duration remains a hard cap for the whole query.
        ``deadline_monotonic`` optionally supplies the caller's absolute
        monotonic deadline for query-lock and rate waits. It is checked
        immediately before and after the native request call, which cannot be
        interrupted once entered.
        """
        _progressive_query_wait_limits(timeout, max_duration)
        if should_stop is not None and should_stop():
            return self._local_query_failure(
                "instruments", "query_cancelled", completion_origin="local_cancel"
            )
        field = CThostFtdcQryInstrumentField()
        intent_filters = {"InstrumentID": str(instrument_id or "")}
        field.InstrumentID = intent_filters["InstrumentID"]
        if exchange_id:
            intent_filters["ExchangeID"] = str(exchange_id)
            field.ExchangeID = intent_filters["ExchangeID"]
        if product_id:
            try:
                intent_filters["ProductID"] = str(product_id)
                field.ProductID = intent_filters["ProductID"]
            except Exception:
                # Do not silently fall back to the potentially expensive,
                # unfiltered instrument query when this native ABI cannot
                # represent ProductID.
                return self._local_query_failure(
                    "instruments",
                    "native_instrument_filter_unsupported:ProductID",
                    unsupported=True,
                    include_query_source=False,
                )
        api = self._api
        method = getattr(api, "ReqQryInstrument", None) if api is not None else None
        return self._execute_query(
            "instruments",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryInstrument", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            should_stop=should_stop,
            max_duration=max_duration,
            deadline_monotonic=deadline_monotonic,
            max_records=max_records,
        )

    def query_instrument(self, instrument_id, exchange_id="", timeout=5):
        return self.query_instruments_result(
            instrument_id=instrument_id, exchange_id=exchange_id, timeout=timeout
        ).first

    def query_products_result(
        self,
        product_class="",
        exchange_id="",
        product_id="",
        timeout=5,
        *,
        should_stop: Callable[[], bool] | None = None,
        max_duration: float | None = None,
        deadline_monotonic: float | None = None,
        max_records: int | None = None,
    ) -> QueryResult[Any]:
        """Read the visible product catalog with optional exact CTP filters.

        Empty filters retain the native all-visible query behavior. A result is
        catalog-complete only when the matching request receives its successful
        terminal callback and no configured record cap is exceeded.
        """
        _progressive_query_wait_limits(timeout, max_duration)
        if should_stop is not None and should_stop():
            return self._local_query_failure(
                "products", "query_cancelled", completion_origin="local_cancel"
            )
        field = CThostFtdcQryProductField()
        intent_filters = {
            "ProductClass": str(product_class or ""),
            "ExchangeID": str(exchange_id or ""),
            "ProductID": str(product_id or ""),
        }
        try:
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "products",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQryProduct", None) if api is not None else None
        return self._execute_query(
            "products",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryProduct", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            should_stop=should_stop,
            max_duration=max_duration,
            deadline_monotonic=deadline_monotonic,
            max_records=max_records,
        )

    def query_product(self, product_class="", exchange_id="", product_id="", timeout=5):
        return self.query_products_result(
            product_class=product_class,
            exchange_id=exchange_id,
            product_id=product_id,
            timeout=timeout,
        ).first

    def query_instrument_margin_rate_result(
        self,
        instrument_id,
        exchange_id="",
        hedge_flag=_QUERY_FILTER_UNSET,
        timeout=5,
        *,
        deadline_monotonic: float | None = None,
    ) -> QueryResult[Any]:
        hedge_flag_explicit = hedge_flag is not _QUERY_FILTER_UNSET
        if not hedge_flag_explicit:
            hedge_flag = "1"
        hedge_flag_value = str(hedge_flag or "")
        field = CThostFtdcQryInstrumentMarginRateField()
        intent_filters = {
            "BrokerID": self._bound_broker_id,
            "InvestorID": self._bound_user_id,
            "InstrumentID": str(instrument_id or ""),
            "ExchangeID": str(exchange_id or ""),
            "HedgeFlag": hedge_flag_value,
        }
        try:
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "margin_rate",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQryInstrumentMarginRate", None) if api is not None else None
        return self._execute_query(
            "margin_rate",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryInstrumentMarginRate", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            explicit_request_filters=("HedgeFlag",) if hedge_flag_explicit else (),
            deadline_monotonic=deadline_monotonic,
        )

    def query_instrument_margin_rate(
        self, instrument_id, exchange_id="", hedge_flag=_QUERY_FILTER_UNSET, timeout=5
    ):
        return self.query_instrument_margin_rate_result(
            instrument_id,
            exchange_id=exchange_id,
            hedge_flag=hedge_flag,
            timeout=timeout,
        ).first

    def query_instrument_commission_rate_result(
        self,
        instrument_id,
        exchange_id="",
        timeout=5,
        *,
        deadline_monotonic: float | None = None,
    ) -> QueryResult[Any]:
        """Read instrument commission rates under an optional total query deadline.

        The absolute monotonic deadline bounds query-lane acquisition, rate
        limiting, request start, and callback waiting. A native request already
        entered cannot be interrupted; the deadline is checked immediately
        before and after that call.
        """
        field = CThostFtdcQryInstrumentCommissionRateField()
        intent_filters = {
            "BrokerID": self._bound_broker_id,
            "InvestorID": self._bound_user_id,
            "InstrumentID": str(instrument_id or ""),
            "ExchangeID": str(exchange_id or ""),
        }
        try:
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "commission_rate",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQryInstrumentCommissionRate", None) if api is not None else None
        return self._execute_query(
            "commission_rate",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryInstrumentCommissionRate", field, request_id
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

    def query_instrument_commission_rate(self, instrument_id, exchange_id="", timeout=5):
        return self.query_instrument_commission_rate_result(
            instrument_id, exchange_id=exchange_id, timeout=timeout
        ).first

    def query_investor_result(
        self,
        timeout=5,
        *,
        deadline_monotonic: float | None = None,
    ) -> QueryResult[Any]:
        """Read the bound investor's own row (``ReqQryInvestor``, iteration 62).

        The request is filtered to the bound BrokerID/InvestorID.  Rows keep
        only non-personal fields (see ``_QUERY_RECORD_FIELD_ALLOWLIST``).  An
        active investor is one input of trading-permission facts, never a
        permission proof by itself.
        """
        field = CThostFtdcQryInvestorField()
        intent_filters = {
            "BrokerID": self._bound_broker_id,
            "InvestorID": self._bound_user_id,
        }
        try:
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "investor",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQryInvestor", None) if api is not None else None
        return self._execute_query(
            "investor",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryInvestor", field, request_id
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

    def query_trading_codes_result(
        self,
        exchange_id="",
        timeout=5,
        *,
        deadline_monotonic: float | None = None,
    ) -> QueryResult[Any]:
        """Read the bound investor's exchange trading codes (``ReqQryTradingCode``).

        ``exchange_id`` is written into the native request and read back as
        request evidence; without it every visible exchange is queried.  A
        venue may still return rows of other exchanges, so callers must match
        ``ExchangeID`` per row.  A trading code is one input of
        trading-permission facts, never a permission proof by itself.
        """
        if type(exchange_id) is not str:
            return self._local_query_failure(
                "trading_code",
                "native_trading_code_filter_invalid",
                unsupported=True,
                include_query_source=False,
            )
        field = CThostFtdcQryTradingCodeField()
        intent_filters = {
            "BrokerID": self._bound_broker_id,
            "InvestorID": self._bound_user_id,
        }
        if exchange_id:
            intent_filters["ExchangeID"] = exchange_id
        try:
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "trading_code",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQryTradingCode", None) if api is not None else None
        return self._execute_query(
            "trading_code",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQryTradingCode", field, request_id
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

    def _query_reference_result(
        self,
        request_type,
        field_type,
        method_name,
        values,
        timeout,
        *,
        max_duration: float | None = None,
        deadline_monotonic: float | None = None,
        max_records: int | None = None,
    ):
        """Build a read request without silently dropping unsupported ABI fields."""
        try:
            field = field_type()
            for name, value in values.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                request_type,
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, method_name, None) if api is not None else None
        return self._execute_query(
            request_type,
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, method_name, field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters={
                name: value for name, value in values.items() if type(value) is str
            },
            request_intent_parameters={
                name: value for name, value in values.items() if type(value) is float
            },
            max_duration=max_duration,
            deadline_monotonic=deadline_monotonic,
            max_records=max_records,
        )

    def query_depth_market_data_result(
        self,
        instrument_id="",
        exchange_id="",
        timeout=5,
        *,
        product_class: str | None = None,
        max_duration: float | None = None,
        deadline_monotonic: float | None = None,
        max_records: int | None = None,
    ) -> QueryResult[Any]:
        """Query TD reference quotes, or all visible quotes with empty filters.

        Raw source timestamps and prices are retained. A successful query is
        not evidence that the quotes are fresh, synchronized or executable.
        ``deadline_monotonic`` is an optional caller-owned absolute monotonic
        deadline for query-lock and rate waits. It is checked immediately
        before and after the native request call, which cannot be interrupted
        once entered.
        """
        if product_class is not None and type(product_class) is not str:
            raise TypeError("product_class must be an exact string or None")
        filters = {
            "InstrumentID": str(instrument_id or ""),
            "ExchangeID": str(exchange_id or ""),
        }
        if product_class is not None:
            filters["ProductClass"] = product_class
        return self._query_reference_result(
            "depth_market_data",
            CThostFtdcQryDepthMarketDataField,
            "ReqQryDepthMarketData",
            filters,
            timeout,
            max_duration=max_duration,
            deadline_monotonic=deadline_monotonic,
            max_records=max_records,
        )

    def query_option_instrument_trade_cost_result(
        self,
        instrument_id,
        exchange_id="",
        hedge_flag="1",
        input_price=0.0,
        underlying_price=0.0,
        timeout=5,
    ) -> QueryResult[Any]:
        """Read the broker's option trade-cost response for the supplied prices.

        This preserves native FixedMargin/MiniMargin/Royalty fields; it is not
        a portfolio margin calculation. Zero inputs are passed as native zero
        without claiming a current executable price or a known pricing basis.
        """
        prices = {}
        for name, value in (
            ("InputPrice", input_price),
            ("UnderlyingPrice", underlying_price),
        ):
            if isinstance(value, bool):
                raise ValueError(f"{name} must be finite and non-negative")
            price = float(value)
            if not math.isfinite(price) or price < 0:
                raise ValueError(f"{name} must be finite and non-negative")
            prices[name] = price
        return self._query_reference_result(
            "option_trade_cost",
            CThostFtdcQryOptionInstrTradeCostField,
            "ReqQryOptionInstrTradeCost",
            {
                "BrokerID": self._bound_broker_id,
                "InvestorID": self._bound_user_id,
                "InstrumentID": str(instrument_id or ""),
                "ExchangeID": str(exchange_id or ""),
                "HedgeFlag": str(hedge_flag or ""),
                **prices,
            },
            timeout,
        )

    def query_option_instrument_commission_rate_result(
        self, instrument_id, exchange_id="", timeout=5
    ) -> QueryResult[Any]:
        """Read native option open/close/close-today and strike commission fields."""
        return self._query_reference_result(
            "option_commission_rate",
            CThostFtdcQryOptionInstrCommRateField,
            "ReqQryOptionInstrCommRate",
            {
                "BrokerID": self._bound_broker_id,
                "InvestorID": self._bound_user_id,
                "InstrumentID": str(instrument_id or ""),
                "ExchangeID": str(exchange_id or ""),
            },
            timeout,
        )

    def query_settlement_confirmation_result(
        self,
        timeout=5,
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> QueryResult[Any]:
        if should_stop is not None and should_stop():
            return self._local_query_failure(
                "settlement_confirmation", "query_cancelled", completion_origin="local_cancel"
            )
        field = CThostFtdcQrySettlementInfoConfirmField()
        intent_filters = {
            "BrokerID": self._bound_broker_id,
            "InvestorID": self._bound_user_id,
        }
        try:
            for name, value in intent_filters.items():
                setattr(field, name, value)
        except Exception:
            return self._local_query_failure(
                "settlement_confirmation",
                "native_query_fields_unsupported",
                unsupported=True,
                include_query_source=False,
            )
        api = self._api
        method = getattr(api, "ReqQrySettlementInfoConfirm", None) if api is not None else None
        return self._execute_query(
            "settlement_confirmation",
            (
                (
                    lambda request_id: self._invoke_session_native_request(
                        api, "ReqQrySettlementInfoConfirm", field, request_id
                    )
                )
                if callable(method)
                else None
            ),
            timeout,
            request_filter_field=field,
            request_intent_filters=intent_filters,
            should_stop=should_stop,
        )

    def verify_settlement_confirmation(
        self,
        timeout=5,
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> QueryResult[Any]:
        """Read server confirmation and promote this matching session to trading ready."""
        from bt_api_ctp.registered_sim_session import capture_query_session, validate_query_session
        from bt_api_ctp.store_account_session import _valid_settlement_result

        if should_stop is not None and should_stop():
            return self._local_query_failure(
                "settlement_confirmation", "query_cancelled", completion_origin="local_cancel"
            )
        with self._query_state_lock:
            expected_generation = self._connection_generation
            expected_fingerprint = self._account_fingerprint
            expected_trading_day = self._trading_day
            expected_api = self._api
            expected_spi = self._spi
            self._clear_settlement_readback_locked("ctp_execution_gate_settlement_readback_refresh")
            expected_epoch = self._settlement_observation_epoch
        try:
            binding = capture_query_session(self, environment=None)
        except Exception:
            binding = None
        if should_stop is None:
            result = self.query_settlement_confirmation_result(timeout=timeout)
        else:
            result = self.query_settlement_confirmation_result(
                timeout=timeout,
                should_stop=should_stop,
            )
        if result.error_message == "query_cancelled":
            return result
        failure_reason = ""
        if not result.complete:
            failure_reason = "ctp_execution_gate_settlement_readback_incomplete"
        elif result.connection_generation != expected_generation:
            failure_reason = "ctp_execution_gate_settlement_readback_stale_generation"
        elif result.account_fingerprint != expected_fingerprint:
            failure_reason = "ctp_execution_gate_settlement_readback_wrong_account"
        elif (
            binding is None
            or not _valid_settlement_result(result, binding)
            or not validate_query_session(self, binding, now_monotonic=time.monotonic())
        ):
            failure_reason = "ctp_execution_gate_settlement_readback_untrusted"

        matched = False
        for record in result.records if not failure_reason else ():
            if isinstance(record, dict):
                getter = record.get
            else:

                def getter(name: str, default: Any = "") -> Any:
                    return getattr(record, name, default)

            broker_id = str(getter("BrokerID", "") or "")
            investor_id = str(getter("InvestorID", "") or "")
            trading_day = str(getter("TradingDay", "") or "")
            confirm_date = str(getter("ConfirmDate", "") or "")
            confirmation_day = trading_day or confirm_date
            if (
                broker_id != self._bound_broker_id
                or investor_id != self._bound_user_id
                or not confirmation_day
                or confirmation_day != expected_trading_day
                or (trading_day and confirm_date and trading_day != confirm_date)
            ):
                matched = False
                break
            matched = True

        if not failure_reason and not matched:
            failure_reason = "ctp_execution_gate_settlement_readback_identity_mismatch"

        with self._query_state_lock:
            if not failure_reason and (
                self._connection_generation != expected_generation
                or self._account_fingerprint != expected_fingerprint
                or self._trading_day != expected_trading_day
                or self._api is not expected_api
                or self._spi is not expected_spi
                or self._settlement_observation_epoch != expected_epoch
            ):
                failure_reason = "ctp_execution_gate_settlement_readback_stale_generation"
            if not failure_reason and not self.is_read_only_ready:
                failure_reason = "ctp_execution_gate_settlement_readback_session_not_ready"
            if failure_reason:
                if (
                    self._connection_generation == expected_generation
                    and self._account_fingerprint == expected_fingerprint
                    and self._trading_day == expected_trading_day
                    and self._api is expected_api
                    and self._spi is expected_spi
                    and self._settlement_observation_epoch == expected_epoch
                ):
                    self._clear_settlement_readback_locked(
                        failure_reason,
                        request_id=result.request_id,
                    )
            else:
                self._settlement_state = "confirmed"
                self._settlement_trading_day = expected_trading_day
                self._settlement_connection_generation = expected_generation
                self._settlement_account_fingerprint = expected_fingerprint
                self._settlement_proof_source = "confirmation_query"
                self._settlement_proof_query_request_id = result.request_id
                self._settlement_readback_verified = True
                self._ready = True
                self._last_session_error = {}
        return result

    def _read_direct_settlement_status(
        self, timeout: float = 5.0, *, _include_evidence: bool = False
    ) -> Any:
        """Read a source-bound current-account settlement status without writes.

        Preserve the existing policy: a complete account-filtered empty
        response or rows with only older confirmation dates are unconfirmed.
        This is a local policy, not proof that a venue's query covers a trading
        day or that ConfirmDate maps to it. Any malformed, conflicting, stale,
        or untrusted observation remains unknown.
        """
        from bt_api_ctp.registered_sim_session import capture_query_session, validate_query_session
        from bt_api_ctp.store_account_session import _valid_settlement_result

        def project(status: str, evidence: Any = None) -> Any:
            return (status, evidence) if _include_evidence else status

        with self._query_state_lock:
            self._settlement_observation_epoch += 1
            readback_epoch = self._settlement_observation_epoch
            initial_scope = (
                self._connection_generation,
                self._account_fingerprint,
                self._trading_day,
                self._api,
                self._spi,
            )
        try:
            binding = capture_query_session(self, environment=None)
            with self._query_state_lock:
                expected_api, expected_spi = self._api, self._spi
            result = self.query_settlement_confirmation_result(timeout=timeout)
            source_valid = _valid_settlement_result(result, binding)
            states: set[str] = set()
            if source_valid:
                current_day = datetime.strptime(binding.trading_day, "%Y%m%d").date()
                if current_day.strftime("%Y%m%d") != binding.trading_day:
                    source_valid = False
                for record in result.records:
                    if not isinstance(record, Mapping):
                        source_valid = False
                        break
                    broker = record.get("BrokerID")
                    investor = record.get("InvestorID")
                    trading_day = record.get("TradingDay") or ""
                    confirm_day = record.get("ConfirmDate") or ""
                    day = trading_day or confirm_day
                    if (
                        broker != binding.broker_id
                        or investor != binding.investor_id
                        or type(day) is not str
                        or len(day) != 8
                        or not day.isascii()
                        or not day.isdigit()
                        or (trading_day and confirm_day and trading_day != confirm_day)
                    ):
                        source_valid = False
                        break
                    parsed = datetime.strptime(day, "%Y%m%d").date()
                    if parsed.strftime("%Y%m%d") != day or parsed > current_day:
                        source_valid = False
                        break
                    states.add("current" if parsed == current_day else "older")
                if len(states) > 1:
                    source_valid = False
            with self._query_state_lock:
                if (
                    not validate_query_session(self, binding, now_monotonic=time.monotonic())
                    or self._api is not expected_api
                    or self._spi is not expected_spi
                    or self._settlement_observation_epoch != readback_epoch
                ):
                    if (
                        (self._connection_generation, self._account_fingerprint, self._trading_day)
                        == initial_scope[:3]
                        and self._api is initial_scope[3]
                        and self._spi is initial_scope[4]
                        and self._settlement_observation_epoch == readback_epoch
                    ):
                        self._clear_settlement_readback_locked(
                            "ctp_execution_gate_settlement_readback_untrusted"
                        )
                    return project("unknown")
                if not source_valid:
                    self._clear_settlement_readback_locked(
                        "ctp_execution_gate_settlement_readback_untrusted"
                    )
                    return project("unknown")
                if "current" not in states:
                    self._clear_settlement_readback_locked(
                        "ctp_execution_gate_settlement_readback_unconfirmed",
                        request_id=result.request_id,
                    )
                    evidence = (
                        binding,
                        result,
                        expected_api,
                        expected_spi,
                        self._settlement_observation_epoch,
                    )
                    return project("unconfirmed", evidence)
                self._settlement_state = "confirmed"
                self._settlement_trading_day = binding.trading_day
                self._settlement_connection_generation = binding.connection_generation
                self._settlement_account_fingerprint = binding.account_fingerprint
                self._settlement_proof_source = "confirmation_query"
                self._settlement_proof_query_request_id = result.request_id
                self._settlement_readback_verified = True
                self._ready = True
                self._last_session_error = {}
                if not self.is_trading_ready:
                    return project("unknown")
                evidence = (
                    binding,
                    result,
                    expected_api,
                    expected_spi,
                    self._settlement_observation_epoch,
                )
                return project("confirmed", evidence)
        except Exception:
            with self._query_state_lock:
                if (
                    (self._connection_generation, self._account_fingerprint, self._trading_day)
                    == initial_scope[:3]
                    and self._api is initial_scope[3]
                    and self._spi is initial_scope[4]
                    and self._settlement_observation_epoch == readback_epoch
                ):
                    self._clear_settlement_readback_locked(
                        "ctp_execution_gate_settlement_readback_untrusted"
                    )
            return project("unknown")

    def next_order_ref(self) -> str:
        """Return the next monotonic CTP OrderRef.

        CTP expects OrderRef to be unique and increasing during a session.
        """
        with self._order_ref_lock:
            self._max_order_ref += 1
            return str(self._max_order_ref)

    def wait_order_event(self, timeout=5):
        """Wait for the next order callback snapshot."""
        try:
            return self._order_events.get(timeout=timeout)
        except queue.Empty:
            return None

    def wait_trade_event(self, timeout=5):
        """Wait for the next trade callback snapshot."""
        try:
            return self._trade_events.get(timeout=timeout)
        except queue.Empty:
            return None

    def wait_error_event(self, timeout=5):
        """Wait for the next error callback snapshot."""
        try:
            return self._error_events.get(timeout=timeout)
        except queue.Empty:
            return None

    @staticmethod
    def _native_callback_wait_deadline(timeout: float | None) -> float | None:
        if timeout is None:
            return None
        if timeout < 0:
            raise ValueError("'timeout' must be a non-negative number")
        return time.monotonic() + timeout

    def _native_callback_consumer_is_live_locked(
        self, lease: _NativeCallbackEventConsumerLease
    ) -> bool:
        return bool(
            self._native_callback_consumer_lease is lease
            and not lease.revoked
            and self._api is not None
            and self._callback_source_instance_id == lease.source_instance_id
            and self._native_client_epoch == lease.native_client_epoch
            and self._native_api_source_id == lease.native_api_source_id
            and self._native_api_generation == lease.native_api_generation
            and self._native_callback_queue_generation == lease.queue_generation
        )

    def _revoke_native_callback_event_consumer_locked(self, _reason: str) -> None:
        lease = getattr(self, "_native_callback_consumer_lease", None)
        if lease is None or lease.revoked:
            return
        lease.revoked = True
        released_tokens = getattr(self, "_native_callback_released_consumer_tokens", None)
        if released_tokens is not None:
            released_tokens.add(lease.token)
        condition = getattr(self, "_native_callback_event_condition", None)
        if condition is not None:
            condition.notify_all()
        if not lease.waiting:
            self._native_callback_consumer_lease = None

    def _claim_native_callback_event_consumer(self) -> _NativeCallbackEventConsumerToken:
        """Claim the callback queue for one token-aware source consumer.

        The opaque token binds to this client, native API generation, and
        callback queue generation. It carries no native API/SPI references.
        """

        with self._query_state_lock:
            lease = self._native_callback_consumer_lease
            if lease is not None:
                if not self._native_callback_consumer_is_live_locked(lease):
                    self._revoke_native_callback_event_consumer_locked(
                        "ctp_native_callback_consumer_stale"
                    )
                lease = self._native_callback_consumer_lease
                if lease is not None:
                    code = (
                        "ctp_native_callback_consumer_previous_wait_active"
                        if lease.waiting
                        else "ctp_native_callback_consumer_already_claimed"
                    )
                    raise CtpNativeCallbackConsumerError(code)

            if self._native_callback_legacy_waiters:
                raise CtpNativeCallbackConsumerError(
                    "ctp_native_callback_consumer_legacy_wait_in_flight"
                )
            if (
                self._api is None
                or self._native_client_epoch is None
                or self._native_api_source_id is None
            ):
                raise CtpNativeCallbackConsumerError(
                    "ctp_native_callback_consumer_native_api_unavailable"
                )

            token = _NativeCallbackEventConsumerToken()
            self._native_callback_consumer_lease = _NativeCallbackEventConsumerLease(
                token=token,
                source_instance_id=self._callback_source_instance_id,
                native_client_epoch=self._native_client_epoch,
                native_api_source_id=self._native_api_source_id,
                native_api_generation=self._native_api_generation,
                queue_generation=self._native_callback_queue_generation,
            )
            return token

    def _wait_native_callback_event_for_consumer(
        self,
        token: object,
        timeout: float | None = 5,
    ) -> CtpTraderCallbackSourceEvent | None:
        """Wait under the current exclusive callback queue consumer lease."""

        deadline = self._native_callback_wait_deadline(timeout)
        if type(token) is not _NativeCallbackEventConsumerToken:
            raise CtpNativeCallbackConsumerError("ctp_native_callback_consumer_invalid_token")

        with self._query_state_lock:
            lease = self._native_callback_consumer_lease
            if lease is None or lease.token is not token:
                raise CtpNativeCallbackConsumerError("ctp_native_callback_consumer_stale_token")
            if not self._native_callback_consumer_is_live_locked(lease):
                self._revoke_native_callback_event_consumer_locked(
                    "ctp_native_callback_consumer_stale"
                )
                raise CtpNativeCallbackConsumerError("ctp_native_callback_consumer_stale_token")
            if lease.waiting:
                raise CtpNativeCallbackConsumerError("ctp_native_callback_consumer_competing_wait")

            lease.waiting = True
            self._native_callback_event_condition.notify_all()
            try:
                while True:
                    if not self._native_callback_consumer_is_live_locked(lease):
                        self._revoke_native_callback_event_consumer_locked(
                            "ctp_native_callback_consumer_stale"
                        )
                        raise CtpNativeCallbackConsumerError(
                            "ctp_native_callback_consumer_stale_token"
                        )

                    try:
                        # Dequeue and lease validation share the client lock.
                        # Callback recording uses that lock too, so a release,
                        # stop, or API replacement cannot race a stale dequeue.
                        return self._native_callback_events.get_nowait()
                    except queue.Empty:
                        remaining = None if deadline is None else deadline - time.monotonic()
                        if remaining is not None and remaining <= 0:
                            return None
                        self._native_callback_event_condition.wait(remaining)
            finally:
                lease.waiting = False
                if (
                    self._native_callback_consumer_lease is lease
                    and not self._native_callback_consumer_is_live_locked(lease)
                ):
                    self._revoke_native_callback_event_consumer_locked(
                        "ctp_native_callback_consumer_stale"
                    )
                if self._native_callback_consumer_lease is lease and lease.revoked:
                    self._native_callback_consumer_lease = None
                self._native_callback_event_condition.notify_all()

    def _release_native_callback_event_consumer(self, token: object) -> None:
        """Revoke a lease; repeated release of the same token is harmless."""

        with self._query_state_lock:
            lease = self._native_callback_consumer_lease
            if lease is None or lease.token is not token:
                try:
                    if token in self._native_callback_released_consumer_tokens:
                        return
                except TypeError:
                    pass
                raise CtpNativeCallbackConsumerError("ctp_native_callback_consumer_stale_token")
            self._revoke_native_callback_event_consumer_locked(
                "ctp_native_callback_consumer_released"
            )

    def wait_native_callback_event(self, timeout=5) -> CtpTraderCallbackSourceEvent | None:
        """Wait for a source-only callback record unless a lease owns the queue.

        This legacy read path remains available to one-off callers. Once a
        bridge claims the queue, bare waits reject so they cannot steal events.
        """

        deadline = self._native_callback_wait_deadline(timeout)
        with self._query_state_lock:
            lease = self._native_callback_consumer_lease
            if lease is not None:
                if not self._native_callback_consumer_is_live_locked(lease):
                    self._revoke_native_callback_event_consumer_locked(
                        "ctp_native_callback_consumer_stale"
                    )
                if self._native_callback_consumer_lease is not None:
                    raise CtpNativeCallbackConsumerError(
                        "ctp_native_callback_consumer_queue_leased"
                    )

            queue_generation = self._native_callback_queue_generation
            try:
                return self._native_callback_events.get_nowait()
            except queue.Empty:
                pass

            self._native_callback_legacy_waiters += 1
            self._native_callback_event_condition.notify_all()
            try:
                while True:
                    if queue_generation != self._native_callback_queue_generation:
                        return None
                    try:
                        return self._native_callback_events.get_nowait()
                    except queue.Empty:
                        remaining = None if deadline is None else deadline - time.monotonic()
                        if remaining is not None and remaining <= 0:
                            return None
                        self._native_callback_event_condition.wait(remaining)
            finally:
                self._native_callback_legacy_waiters -= 1
                self._native_callback_event_condition.notify_all()

    def _record_native_callback_event(
        self,
        origin_spi: _TraderSpi,
        *,
        event_type: str,
        native_field: Any,
        field_names: tuple[str, ...],
        rsp_info: Any = None,
        callback_fields: tuple[tuple[str, Any], ...] = (),
        _spi_admission=None,
    ) -> CtpTraderCallbackSourceEvent | None:
        """Atomically retain source facts for one current native callback."""

        with self._query_state_lock:
            origin_api = origin_spi._native_api
            native_client_epoch = self._native_client_epoch
            native_api_source_id = self._native_api_source_id
            if (
                origin_api is None
                or native_client_epoch is None
                or native_api_source_id is None
                or self._api is not origin_api
                or self._spi is not origin_spi
            ):
                return None

            raw_fields: list[tuple[str, Any]] = []
            for name, value in callback_fields:
                if type(value) in (str, bytes, int, float, bool, type(None)):
                    raw_fields.append((name, value))
            raw_fields.extend(snapshot_exact_fields(native_field, field_names))
            raw_fields.extend(snapshot_exact_fields(rsp_info, _TRADER_CALLBACK_RSP_INFO_FIELDS))
            raw_correlation_fields = tuple(raw_fields)
            if _spi_admission is not None and not self._order_trade_spi_admission_matches_locked(
                _spi_admission, origin_spi, "order", native_field
            ):
                return None

            login_verified = bool(
                self._connected is True
                and self._login_state == "logged_in"
                and self._session_native_api is origin_api
                and self._connection_generation > 0
                and self._session_native_front == self._bound_front
                and self._bound_front
                and self._bound_broker_id
                and self._bound_user_id
                and self._trading_day
            )
            login_broker_id = self._bound_broker_id if login_verified else None
            login_investor_id = self._bound_user_id if login_verified else None
            login_front = self._session_native_front if login_verified else None
            login_trading_day = self._trading_day if login_verified else None
            login_front_id = (
                self._front_id if login_verified and type(self._front_id) is int else None
            )
            login_session_id = (
                self._session_id if login_verified and type(self._session_id) is int else None
            )
            callback_session_matches_login = None
            if login_verified:
                raw_values = dict(raw_correlation_fields)
                checks: list[bool] = []
                for field_name, expected in (
                    ("BrokerID", login_broker_id),
                    ("InvestorID", login_investor_id),
                    ("FrontID", login_front_id),
                    ("SessionID", login_session_id),
                    ("TradingDay", login_trading_day),
                ):
                    observed = raw_values.get(field_name)
                    if observed in (None, "", b"", 0):
                        continue
                    checks.append(type(observed) is type(expected) and observed == expected)
                if checks:
                    callback_session_matches_login = all(checks)

            self._callback_source_sequence += 1
            event = CtpTraderCallbackSourceEvent(
                event_type=event_type,  # type: ignore[arg-type]
                source_instance_id=self._callback_source_instance_id,
                native_client_epoch=native_client_epoch,
                native_api_source_id=native_api_source_id,
                native_spi_source_id=origin_spi._native_spi_source_id,
                source_sequence=self._callback_source_sequence,
                callback_monotonic_ns=time.monotonic_ns(),
                native_api_generation=self._native_api_generation,
                connection_generation=self._connection_generation,
                login_verified=login_verified,
                login_broker_id=login_broker_id,
                login_investor_id=login_investor_id,
                login_front=login_front,
                login_trading_day=login_trading_day,
                login_front_id=login_front_id,
                login_session_id=login_session_id,
                callback_session_matches_login=callback_session_matches_login,
                raw_correlation_fields=raw_correlation_fields,
                managed_session_epoch=None,
                managed_session_epoch_bound=False,
                scope_binding="unbound",
            )
            self._native_callback_events.put(event)
            self._native_callback_event_condition.notify_all()
            return event

    def _push_order_event(self, order_field) -> None:
        snapshot = _snapshot_ctp_field(order_field)
        if snapshot:
            self._order_events.put(snapshot)
        with self._query_state_lock:
            legacy = self._order_trade_capture_registration is None
            if legacy:
                # Preserve the legacy helper's two attribute reads while
                # fencing a concurrent opt-in registration until they finish.
                self._legacy_order_callback_inflight += 1
            else:
                callback, capture = self._capture_order_trade_callback_locked("order", order_field)
        if legacy:
            try:
                if self.on_order:
                    self.on_order(order_field)
            finally:
                with self._query_state_lock:
                    self._legacy_order_callback_inflight -= 1
            return
        succeeded = False
        try:
            if capture is not None or callback:
                callback(order_field)
            succeeded = True
        finally:
            self._finish_order_trade_capture(capture, succeeded=succeeded)

    def _install_gateway_return_buffer(self, buffer, *, environment):
        """Install the provider-owned return sink before starting the native API."""
        from bt_api_ctp.gateway_return_buffer import CtpGatewayReturnBuffer

        with self._query_state_lock:
            if (
                type(buffer) is not CtpGatewayReturnBuffer
                or type(environment) is not str
                or not environment
                or buffer._broker_id != self._bound_broker_id
                or buffer._investor_id != self._bound_user_id
                or self._gateway_return_buffer is not None
                or self._api is not None
                or self._spi is not None
                or self._connection_generation != 0
            ):
                raise ValueError("ctp_gateway_return_binding_invalid")
            self._gateway_return_buffer = buffer
            self._gateway_return_environment = environment

    def _capture_gateway_return_locked(self, spi, kind, args, admission_scope, current):
        """Snapshot a native callback with the exact query-session provenance."""
        from bt_api_ctp.registered_sim_session import capture_query_session

        buffer = self._gateway_return_buffer
        try:

            def check():
                if (
                    not current
                    or spi._native_api is None
                    or spi._native_api is not self._api
                    or self._spi is not spi
                    or self._session_native_api is not self._api
                    or not spi._is_current_locked()
                    or not self._trade_callback_scope_matches_locked(admission_scope)
                ):
                    raise ValueError("source")
                login = self._current_login_identity_locked()
                if login is None:
                    raise ValueError("account")
                binding = capture_query_session(self, environment=self._gateway_return_environment)
                if (
                    binding.broker_id != self._bound_broker_id
                    or binding.investor_id != self._bound_user_id
                    or login is not self._current_login_identity_locked()
                    or type(login.request_id) is not int
                    or login.request_id <= 0
                    or not self._trade_callback_scope_matches_locked(admission_scope)
                ):
                    raise ValueError("account")
                return binding, login

            before, login_before = check()
            request_id = is_last = error_code = None
            if kind not in {"order", "trade"}:
                info = args[1]
                if info is None:
                    if kind.endswith("error"):
                        raise ValueError("error")
                    check()
                    return
                error_code = getattr(info, "ErrorID")
                if type(error_code) is not int or (kind.endswith("error") and error_code == 0):
                    raise ValueError("error")
                if kind.endswith("response"):
                    request_id, is_last = args[2], _native_callback_flag(args[3])
                    if type(request_id) is not int or is_last is None:
                        raise ValueError("response")
            # Successful responses do not represent an error return. The
            # native field may be absent on those callbacks.
            if error_code == 0:
                check()
                return
            field = args[0]
            if field is None:
                raise ValueError("field")
            row = {}
            for name in dir(field):
                if name.startswith("_") or name in {"this", "thisown"}:
                    continue
                value = getattr(field, name)
                if not callable(value):
                    row[name] = value
            for name, expected in (
                ("BrokerID", self._bound_broker_id),
                ("InvestorID", self._bound_user_id),
            ):
                if name in row and row[name] not in ("", expected):
                    raise ValueError("account")
            after, login_after = check()
            if (
                before._issuer is not after._issuer
                or before._source_tags != after._source_tags
                or before.source_ref != after.source_ref
                or before.generation != after.generation
                or login_before is not login_after
                or login_before.request_id != login_after.request_id
            ):
                raise ValueError("source")
            buffer._append(
                kind=kind,
                row=row,
                source_ref=before.source_ref,
                source_tags=before._source_tags,
                connection_generation=before.connection_generation,
                reception_trading_day=before.trading_day,
                front_id=admission_scope[2],
                session_id=admission_scope[3],
                request_id=request_id,
                is_last=is_last,
                error_code=error_code,
                login_request_id=login_before.request_id,
            )
        except Exception:
            buffer._mark_gap("source_failure")

    def _trade_callback_scope_locked(self) -> tuple[Any, ...]:
        """Session facts captured at callback admission and used under the lock."""
        return (
            self._connection_generation,
            self._trading_day,
            self._front_id,
            self._session_id,
            self._session_native_api,
            self._session_native_front,
        )

    def _trade_callback_scope_matches_locked(self, captured: object) -> bool:
        if type(captured) is not tuple or len(captured) != 6:
            return False
        current = self._trade_callback_scope_locked()
        if captured[4] is not current[4]:
            return False
        return all(
            type(captured[index]) in (int, str, type(None))
            and type(captured[index]) is type(current[index])
            and captured[index] == current[index]
            for index in (0, 1, 2, 3, 5)
        )

    def _push_trade_event(
        self,
        trade_field,
        *,
        origin_api=None,
        origin_spi=None,
        callback_scope=None,
        _spi_admission=None,
    ) -> None:
        """Capture a fenced SPI trade; origin-free use is a synthetic legacy helper."""
        listeners: list[Any] = []
        payload: dict[str, Any] = {}
        callback = None
        with self._query_state_lock:
            if origin_spi is not None and (
                origin_spi._native_api is not origin_api
                or not origin_spi._is_current_locked()
                or not self._trade_callback_scope_matches_locked(callback_scope)
                or not self._order_trade_spi_admission_matches_locked(
                    _spi_admission, origin_spi, "trade", trade_field
                )
            ):
                return
            snapshot = _snapshot_ctp_field(trade_field)
            # Native getters may re-enter Python while the RLock is held.
            if origin_spi is not None and (
                origin_spi._native_api is not origin_api
                or not origin_spi._is_current_locked()
                or not self._trade_callback_scope_matches_locked(callback_scope)
                or not self._order_trade_spi_admission_matches_locked(
                    _spi_admission, origin_spi, "trade", trade_field
                )
            ):
                return
            if snapshot:
                self._trade_events.put(snapshot)
                if self._execution_listeners:
                    listeners = list(self._execution_listeners)
                    payload = self._execution_listener_payload_locked(snapshot)
            callback, capture = self._capture_order_trade_callback_locked("trade", trade_field)
            if origin_spi is not None:
                self._transfer_order_trade_spi_admission_locked(
                    _spi_admission, origin_spi, "trade", trade_field, capture
                )
        succeeded = False
        try:
            if listeners:
                self._emit_execution_listeners(listeners, "trade", payload)
            if capture is not None or callback:
                callback(trade_field)
            succeeded = True
        finally:
            self._finish_order_trade_capture(capture, succeeded=succeeded)

    @_error_capture_scoped
    def _push_error_event(self, event_type, rsp_info=None, field=None, request_id=None) -> None:
        payload = {
            "event": event_type,
            "request_id": request_id,
            "error_id": getattr(rsp_info, "ErrorID", 0) if rsp_info is not None else 0,
            "error_msg": (getattr(rsp_info, "ErrorMsg", "") if rsp_info is not None else ""),
            "field": _snapshot_ctp_field(field),
        }
        self._error_events.put(payload)
        with self._query_state_lock:
            legacy = self._error_capture_registration is None
            if legacy:
                self._legacy_error_callback_inflight += 1
            else:
                callback = (
                    self._capture_error_callback_locked(rsp_info, self.on_error)
                    if rsp_info is not None
                    else None
                )
        if legacy:
            try:
                if self.on_error and rsp_info is not None:
                    self.on_error(rsp_info)
            finally:
                with self._query_state_lock:
                    self._legacy_error_callback_inflight -= 1
        elif callback is not None:
            callback(rsp_info)

    @property
    def api(self):
        """Return the stable public view of the current native trader API."""
        return self._api_view

    def _stop_uninitialized_native_api(self, api: Any, *, spi: Any | None) -> bool:
        """Publish only after construction ends, then use normal checked cleanup."""

        with self._gateway_td_connection_change():
            with self._query_state_lock:
                current_api = self._api
                publish = current_api is None or current_api is api
            if publish:
                self._api = api
                if spi is not None:
                    self._spi = spi
                self._native_init_started = False
                self._join_active = False
        if publish:
            return self._stop_native_session(expected_api=api)
        # A different API is already the live session.  The exact API passed
        # here was never published and cannot be the live one, so release it
        # independently instead of leaking it behind the live-session guard.
        return self._release_native_api_immediately(api, spi)

    def _join_observer_for_api_locked(self, api: Any) -> bool:
        return _ctp_native_join_observer_policy(self._join_observer_policy_by_api_id, api)

    def _release_native_api_immediately(self, api: Any, spi: Any) -> bool:
        released = _release_ctp_native_api_immediately(
            api,
            spi,
            state_lock=self._query_state_lock,
            pending_api_ids=self._pending_native_join_api_ids,
        )
        if released or _ctp_native_api_release_confirmed(api):
            with self._query_state_lock:
                _clear_ctp_native_join_observer_policy(self._join_observer_policy_by_api_id, api)
        return released

    def _claim_uninitialized_no_join_release_locked(self, api: Any) -> bool:
        """Claim the drained, inline Release of a no-Join API that never ran Init.

        The caller proves ``Init`` was never entered for ``api``: the vendor
        has then started no callback thread, and a no-Join generation never
        calls ``Join``, so nothing can race a prompt Release.  The claim takes
        the same once-only worker slot the lease-drain path uses, so the
        caller then runs ``_finish_deferred_native_release`` outside SDK locks:
        it detaches the SPI first, rechecks every lease, and poisons and
        retains the exact API on any failure.  While any startup, request, or
        callback lease is in flight the claim is refused and the final lease
        schedules Release as before.
        """

        pending = self._callback_ingress_deferred_cleanup
        state = self._callback_ingress
        if (
            api is None
            or pending is None
            or pending[0] is not api
            or pending[4] is not False
            or self._join_observer_for_api_locked(api)
            or self._callback_ingress_cleanup_scheduled
            or self._native_request_inflight_refs != 0
            or self._callback_inflight_refs != 0
            or (state is not None and (state.native_call_refs != 0 or state.callback_refs != 0))
            or _ctp_native_join_claimed(api)
        ):
            return False
        self._callback_ingress_cleanup_scheduled = True
        return True

    def _stopped_no_join_release_pending_locked(self, api: Any) -> bool:
        """Whether this client stopped ``api`` and still owns its no-Join Release.

        Such an API has left startup custody: the stop or startup abort that
        recorded it already cancelled its start generation, and the deferred
        owner releases it once every lease drains.  Receipts wait boundedly
        for that Release instead of reporting startup custody as unresolved.
        A poisoned API keeps the established unresolved receipt.
        """

        if api is None or self._last_stopped_native_api is not api:
            return False
        entry = self._join_observer_policy_by_api_id.get(id(api))
        pending = self._callback_ingress_deferred_cleanup
        return (
            entry is not None
            and entry[0] is api
            and entry[1] is False
            and pending is not None
            and pending[0] is api
            and not _ctp_native_api_release_poisoned(api)
        )

    def _stop_native_session(self, *, expected_api: Any = _NO_EXPECTED_NATIVE_API) -> bool:
        """Stop a CTP trader session without freeing a live SWIG director.

        The vendor macOS framework is unsafe if ``Release()`` races a live
        ``Join()``.  Detach the native callback first, then retain the API,
        director and Join thread until Join returns.  Once it has returned,
        the Join observer releases the retained session immediately.
        """

        # Set this before waiting for a native registration call's lock.  It
        # is the post-call fence that prevents later startup calls when stop
        # races RegisterSpi on another thread.
        with self._gateway_td_connection_change():
            if expected_api is _NO_EXPECTED_NATIVE_API:
                self._startup_cancel_event.set()
            with self._query_state_lock:
                api = self._api
                if expected_api is not _NO_EXPECTED_NATIVE_API and (
                    api is None or api is not expected_api
                ):
                    return False
                if expected_api is not _NO_EXPECTED_NATIVE_API:
                    self._startup_cancel_event.set()
                # A stop issued while CreateFtdc* is still running must cancel the
                # reserved generation before start() can register it.
                self._lifecycle_generation += 1
                self._starting_generation = None
                self._on_front_disconnected("client_stop", query_completion_origin="client_stop")
                spi = self._spi
                join_thread = self._thread
                native_may_be_live = self._native_init_started or self._join_active
                join_active = native_may_be_live and (
                    self._join_active or (join_thread is not None and join_thread.is_alive())
                )
                if api is None:
                    self._poison_callback_ingress_locked("owner_stop")
                    return False
                join_observer = self._join_observer_for_api_locked(api)
                join_claimed = _ctp_native_join_claimed(api)
                join_required = bool(join_active or join_claimed)
                self._last_stopped_native_api = api
                self._last_stopped_connection_generation = self._connection_generation
                self._last_stop_join_required = join_required
                self._last_stop_join_thread = join_thread
                self._last_stop_join_tracker = self._native_join_tracker
                if join_active or join_claimed or not join_observer:
                    self._pending_native_join_api_ids.add(id(api))
                    _retain_live_ctp_native_session(
                        api, spi, join_thread if (join_active or join_claimed) else None
                    )
                else:
                    self._pending_native_join_api_ids.add(id(api))
                self._native_stop_in_progress = True
                self._api = None
                self._native_stop_in_progress = False
                self._thread = None
                self._join_active = False
                self._native_init_started = False
                ingress_state = self._callback_ingress
                defer_ingress_cleanup = (
                    not join_observer
                    or self._native_request_inflight_refs > 0
                    or self._callback_inflight_refs > 0
                    or (
                        ingress_state is not None
                        and (ingress_state.native_call_refs > 0 or ingress_state.callback_refs > 0)
                    )
                )
                if defer_ingress_cleanup:
                    self._callback_ingress_deferred_cleanup = (
                        api,
                        spi,
                        join_required,
                        join_claimed,
                        join_observer,
                    )
                # A no-Join API that never entered Init has no vendor thread to
                # race; release it now unless a lease is still in flight.
                release_inline = (
                    not join_observer
                    and not native_may_be_live
                    and self._claim_uninitialized_no_join_release_locked(api)
                )

        if release_inline:
            self._finish_deferred_native_release()
            return True
        if not join_observer:
            with self._query_state_lock:
                self._maybe_finish_deferred_native_release_locked()
            return True

        if defer_ingress_cleanup:
            # The final callback/request lease schedules RegisterSpi(None) and
            # Release outside all SDK locks. The permanent owner is already
            # poisoned, so no new managed call can start in the meantime.
            return True
        if join_active:
            # RegisterSpi(None) is the vendor's documented callback
            # registration API; retaining ``spi`` above also protects a
            # callback already in flight while the registration is changed.
            with suppress(Exception):
                api.RegisterSpi(None)
            return True

        if join_claimed:
            with suppress(Exception):
                api.RegisterSpi(None)
            if _ctp_native_join_returned(api):
                if _release_retired_ctp_native_session_after_join(api):
                    with self._query_state_lock:
                        self._pending_native_join_api_ids.discard(id(api))
            return True

        self._release_native_api_immediately(api, spi)
        return True

    def stop(self):
        self._stop_native_session()

    @property
    def native_startup_attempt(self) -> CtpNativeStartupAttempt:
        """Return the finite API-factory phase for this exact client."""

        with self._query_state_lock:
            return CtpNativeStartupAttempt(
                self._startup_api_attempt_id,
                self._startup_api_phase,
                self._startup_api_client_binding,
            )

    def stop_and_wait(self, timeout: float = 2.0) -> CtpNativeStopReceipt:
        """Preserve the established active-session stop receipt contract."""

        if type(timeout) not in (int, float):
            raise ValueError("invalid CTP native stop timeout")
        try:
            timeout_seconds = float(timeout)
        except (OverflowError, ValueError):
            raise ValueError("invalid CTP native stop timeout") from None
        if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
            raise ValueError("invalid CTP native stop timeout")

        with self._query_state_lock:
            phase = self._startup_api_phase
            startup_api = self._startup_native_api
            current_api = self._api
            stopped_api = self._last_stopped_native_api
            connection_generation = self._connection_generation
            base_generation = self._startup_base_connection_generation
            startup_custody_unresolved = phase == "factory_uncertain" or (
                phase == "api_created"
                and startup_api is not None
                and current_api is not startup_api
                # A positive-generation session was published and served
                # traffic; a failed Release there must keep the normal retry
                # receipt.  Only an attempt that never advanced the connection
                # generation is still startup custody.
                and connection_generation == base_generation
                and (
                    stopped_api is not startup_api
                    or not _ctp_native_api_release_confirmed(startup_api)
                )
                # A stopped no-Join API awaiting its lease drain is no longer
                # startup custody; the generic receipt waits for its Release.
                and not self._stopped_no_join_release_pending_locked(startup_api)
            )
        if startup_custody_unresolved:
            # Keep this legacy method's concrete return type, but never let an
            # API hidden in startup custody look like a completed no-owner
            # stop merely because it has not been published as ``_api`` yet.
            # The stop call also cancels the reserved generation; startup code
            # owns release once any in-progress SPI constructor has returned.
            self._stop_native_session()
            return CtpNativeStopReceipt(
                connection_generation=connection_generation,
                join_required=False,
                join_completed=False,
                native_released=False,
                thread_alive=None,
                timed_out=False,
            )
        return _make_ctp_native_stop_receipt(
            self,
            timeout,
            lock=self._query_state_lock,
            api_attribute="_api",
        )

    def stop_startup_and_wait(
        self, timeout: float = 2.0
    ) -> CtpNativeStopReceipt | CtpNativeStartupStopReceipt:
        """Stop a failed startup attempt with separate generation-zero proof."""

        if type(timeout) not in (int, float):
            raise ValueError("invalid CTP native stop timeout")
        try:
            timeout_seconds = float(timeout)
        except (OverflowError, ValueError):
            raise ValueError("invalid CTP native stop timeout") from None
        if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
            raise ValueError("invalid CTP native stop timeout")

        with self._query_state_lock:
            attempt_id = self._startup_api_attempt_id
            phase = self._startup_api_phase
            created_api = self._startup_native_api
            stopped_api = self._last_stopped_native_api
            current_api = self._api
            base_generation = self._startup_base_connection_generation
            active_session_api = self._session_native_api
            starting_generation = self._starting_generation
            binding = self._startup_api_client_binding
            # A stopped no-Join API awaiting its lease drain has left startup
            # custody; the generic receipt below waits for its Release.
            no_join_release_pending = self._stopped_no_join_release_pending_locked(created_api)
        startup_custody_unresolved = (
            phase == "factory_uncertain"
            or (phase == "preflight_no_owner" and starting_generation is not None)
            or (
                phase == "api_created"
                and created_api is not None
                and current_api is not created_api
                and (
                    stopped_api is not created_api
                    or not _ctp_native_api_release_confirmed(created_api)
                )
                and not no_join_release_pending
            )
        )
        if startup_custody_unresolved:
            # Do not release an API while its factory/SPI construction path
            # owns it.  Invalidate that startup reservation now so it cannot
            # progress to registration or Init after construction completes.
            self._stop_native_session()
            with self._query_state_lock:
                attempt_id = self._startup_api_attempt_id
                phase = self._startup_api_phase
                created_api = self._startup_native_api
                stopped_api = self._last_stopped_native_api
                current_api = self._api
                starting_generation = self._starting_generation
                binding = self._startup_api_client_binding
                no_join_release_pending = self._stopped_no_join_release_pending_locked(created_api)
        if phase == "preflight_no_owner" and starting_generation is not None:
            # A start reservation is still in flight even after the stop
            # fence; a no-owner receipt now could race a factory attempt.
            return CtpNativeStartupStopReceipt(
                api_attempt_id=None,
                outcome="factory_uncertain",
                connection_generation=0,
                native_released=None,
                join_required=False,
                join_completed=False,
                thread_alive=None,
                timed_out=False,
                _client_binding=binding,
            )
        if (
            phase == "preflight_no_owner"
            and attempt_id is None
            and created_api is None
            and current_api is None
            and stopped_api is None
            and starting_generation is None
        ):
            return CtpNativeStartupStopReceipt(
                api_attempt_id=None,
                outcome="preflight_no_owner",
                connection_generation=0,
                native_released=None,
                join_required=False,
                join_completed=True,
                thread_alive=False,
                timed_out=False,
                _client_binding=binding,
            )
        if phase == "factory_uncertain":
            return CtpNativeStartupStopReceipt(
                api_attempt_id=attempt_id,
                outcome="factory_uncertain",
                connection_generation=0,
                native_released=None,
                join_required=False,
                join_completed=False,
                thread_alive=None,
                timed_out=False,
                _client_binding=binding,
            )
        if (
            phase == "api_created"
            and created_api is not None
            and current_api is not created_api
            and (
                stopped_api is not created_api or not _ctp_native_api_release_confirmed(created_api)
            )
            and not no_join_release_pending
        ):
            # SPI construction still owns the exact API reference.  It is not
            # yet published for normal stop, so report uncertainty and leave
            # release to the start path after construction finishes.
            return CtpNativeStartupStopReceipt(
                api_attempt_id=attempt_id,
                outcome="api_created_unconfirmed",
                connection_generation=0,
                native_released=False,
                join_required=False,
                join_completed=False,
                thread_alive=None,
                timed_out=False,
                _client_binding=binding,
            )

        receipt = _make_ctp_native_stop_receipt(
            self,
            timeout,
            lock=self._query_state_lock,
            api_attribute="_api",
        )
        with self._query_state_lock:
            current_generation = self._connection_generation
            stopped_api = self._last_stopped_native_api
        if receipt.connection_generation != 0 and (
            active_session_api is created_api or current_generation != base_generation
        ):
            return receipt
        released_exact_api = (
            phase == "api_created"
            and type(attempt_id) is str
            and re.fullmatch(r"[0-9a-f]{32}", attempt_id, re.ASCII) is not None
            and created_api is not None
            and stopped_api is created_api
            and receipt.complete is True
            and receipt.native_released is True
        )
        return CtpNativeStartupStopReceipt(
            api_attempt_id=attempt_id,
            outcome=("api_created_released" if released_exact_api else "api_created_unconfirmed"),
            connection_generation=0,
            native_released=receipt.native_released,
            join_required=receipt.join_required,
            join_completed=receipt.join_completed,
            thread_alive=receipt.thread_alive,
            timed_out=receipt.timed_out,
            _client_binding=self._startup_api_client_binding,
        )

    @property
    def is_ready(self):
        if self.auto_settlement_confirm:
            return self.is_trading_ready
        return self.is_read_only_ready

    @property
    def connection_generation(self):
        """Current login generation (same contract as ``MdClient``).

        Query-session binding and stream readers compare this public value
        with the sealed query scope; without it every TD binding failed.
        """
        with self._query_state_lock:
            return self._connection_generation

    @property
    def is_read_only_ready(self):
        with self._query_state_lock:
            return self._current_login_identity_locked() is not None

    @property
    def is_trading_ready(self):
        with self._query_state_lock:
            return (
                self.is_read_only_ready
                and self._settlement_state == "confirmed"
                and self._ready
                and self._has_current_settlement_readback_locked()
            )
