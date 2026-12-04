"""CTP direct write provider (iteration 62, no execution session).

Registered for ``bt_api.direct_write_providers`` / ``CTP___FUTURE``.  The SDK
(``bt_api_py.direct_write``) owns write admission and the pre-dispatch commit
ordering; this module owns only CTP facts and native calls:

* reserve a 12-digit ``OrderRef`` above the session ``MaxOrderRef`` together
  with ``FrontID``/``SessionID``/``TradingDay`` *before* any send;
* consume the SDK one-shot grant, arm the native gate for the instrument and
  send exactly once;
* cancel by the original venue identity (``OrderRef`` + ``FrontID`` +
  ``SessionID``, or ``ExchangeID`` + ``OrderSysID``), never mixing the two;
* confirm the trading day's settlement statement after SDK admission;
* after a same-day re-login, restore trading readiness with bounded,
  read-only settlement readbacks (never a confirmation): proactively on a
  background monitor thread, with a write-path fallback;
* convert native order/trade/error returns into neutral
  :class:`~bt_api_base.direct_write_protocol.DirectExecutionEvent` rows.

Nothing here decides admission, and no front registry is consulted: the same
path serves simulation and production accounts (D62-01/02).
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import threading
import time
import weakref
from collections import deque
from typing import Any
from uuid import uuid4

from bt_api_base.direct_cancel_protocol import PreparedCancelRequest
from bt_api_base.direct_place_protocol import PreparedPlaceRequest
from bt_api_base.direct_write_protocol import (
    DirectExecutionEvent,
    DirectOrderReservation,
    DirectSubmitResult,
    DirectWriteError,
    DirectWriteErrorPolicy,
    NativeOrderIdentity,
    WriteGrant,
    WriteGrantVerifier,
    WriteOperation,
)

# Enum types historically importable from this module; re-exported for
# compatibility (the projection now consumes them directly).
from bt_api_base.direct_write_protocol import (
    DirectExecutionEventKind as DirectExecutionEventKind,
)
from bt_api_base.direct_write_protocol import (
    DirectOrderStatus as DirectOrderStatus,
)

# CTP-Q02-03: the pure event projection and its helpers moved to
# ``bt_api_ctp._direct_write_projection``; this module binds the *same*
# objects under the old names so callers, tests and monkeypatch seams keep
# working unchanged.
from bt_api_ctp._direct_write_projection import (
    CTP_DIRECT_WRITE_EXCHANGE,
    _int_or_none,
    _text,
    project_ctp_execution_event,
)
from bt_api_ctp._direct_write_projection import DIRECTION_FLAG as _DIRECTION  # noqa: F401
from bt_api_ctp._direct_write_projection import OFFSET_FLAG as _OFFSET  # noqa: F401
from bt_api_ctp._direct_write_projection import _number as _number
from bt_api_ctp._direct_write_projection import _order_status as _order_status
from bt_api_ctp.native_session_id import is_ctp_session_id

from .direct_write_helpers import (
    _float_or_none as _float_or_none,
)
from .direct_write_helpers import (
    _native_filter_evidence as _native_filter_evidence,
)
from .direct_write_helpers import (
    _permission_symbols as _permission_symbols,
)
from .direct_write_helpers import (
    _permission_venues as _permission_venues,
)
from .direct_write_helpers import (
    _PreparedCancelTicket,
    _PreparedPlaceTicket,
)
from .direct_write_helpers import (
    _project_position_rows as _project_position_rows,
)
from .direct_write_helpers import (
    _query_blocker as _query_blocker,
)
from .direct_write_helpers import (
    _row_mapping as _row_mapping,
)
from .direct_write_helpers import (
    _row_value as _row_value,
)
from .direct_write_helpers import (
    _SettlementObservationTicket as _SettlementObservationTicket,
)
from .direct_write_helpers import (
    _valid_exchange_filter as _valid_exchange_filter,
)
from .direct_write_helpers import (
    _valid_instrument_filter as _valid_instrument_filter,
)
from .direct_write_instrument_status import _CtpDirectWriteInstrumentStatusMixin
from .direct_write_settlement_facts import (
    _CtpDirectWriteSettlementAndFactsMixin,
)
from .direct_write_settlement_facts import (
    _settlement_readback_monitor as _settlement_readback_monitor,
)

__all__ = (
    "CTP_DIRECT_WRITE_EXCHANGE",
    "CtpDirectWriteProvider",
    "create_ctp_direct_write_provider",
    "project_ctp_execution_event",
    "register_ctp_direct_write_provider",
)

_MAX_EVENTS = 50_000
# Seconds between WARNING lines about lost returns (the counter is exact).
_DROPPED_LOG_INTERVAL = 60.0
_RETURN_KINDS = frozenset({"order", "trade", "order_insert_error", "order_action_error"})
_ORDER_REF_DIGITS = 12

_logger = logging.getLogger(__name__)
# Monotonic clock of the readback cooldown/backoff (module alias for tests).
_monotonic = time.monotonic

# Settlement confirmation readback (read-only ReqQrySettlementInfoConfirm).
_SETTLEMENT_READBACK_TIMEOUT = 10.0
# The Gateway runs this readback on its single owner thread, which also serves
# dispatch claims, market and strategy calls. SimNow replies in 0.2-0.9 s or
# never; waiting 10 s blocked the owner (63.09, I63-E110). An unanswered
# readback is "unavailable" and the settlement controller retries it.
_GATEWAY_SETTLEMENT_READBACK_TIMEOUT = 2.0
# Background readback after a same-day re-login (I62-17 revision, 2026-11-06).
# One monitor thread per provider polls the in-memory readiness at this
# interval and retries a failed readback after this backoff (seconds after the
# 1st, 2nd, ... consecutive failure; the last value is the cap).
_READBACK_MONITOR_INTERVAL = 0.5
_READBACK_BACKOFF = (2.0, 5.0, 10.0, 20.0, 30.0)
_READBACK_MONITOR_THREAD_NAME = "ctp-direct-settlement-readback"
_READBACK_MONITOR_JOIN_TIMEOUT = 2.0
# A write runs its own readback only when no attempt ended this recently;
# otherwise it is refused locally (``settlement_readback_pending``).
_READBACK_WRITE_COOLDOWN = 5.0
# Readbacks (background plus write path) per trader session generation.  730
# lets the background schedule alone retry for just over six hours (2+5+10+20
# s, then 30 s apart; the longest CTP continuous session, the night session,
# is 5.5 h), and bounds a write loop that meets the 5 s cooldown to 730
# read-only queries per generation.
_MAX_READBACKS_PER_GENERATION = 730
_READBACK_NOT_SENT_ORIGINS = frozenset({"query_slot_busy", "submit_rejected"})
# Settlement states in which only this session's readback is missing:
# a fresh login, or a confirmation acknowledged without its readback.
_READBACK_SETTLEMENT_STATES = frozenset({"not_requested", "confirmed"})


class CtpDirectWriteProvider(
    _CtpDirectWriteInstrumentStatusMixin,
    _CtpDirectWriteSettlementAndFactsMixin,
):
    """Direct write port for one CTP route (one ``CtpRequestDataFuture``)."""

    direct_write_error_policy = DirectWriteErrorPolicy(
        place_unknown_codes=frozenset({"ctp_direct_submit_outcome_unknown"}),
        cancel_unknown_codes=frozenset(),
    )

    # Venue fact for the SDK direct write coordinator: CTP execution ids
    # (OrderRef, FrontID/SessionID, OrderSysID, TradeID) are unique only within
    # one trading day and are reused on later days, so the SDK de-duplicates
    # returns per trading day.  A projected return names its day through the
    # native ``TradingDay``, else the receiving session's login day (see
    # ``project_ctp_execution_event``); one naming no day is never
    # de-duplicated by the SDK.
    execution_ids_trading_day_scoped = True
    settlement_required = True

    def __init__(
        self,
        feed: Any,
        *,
        catalog_cache: Any = None,
        owner_thread_only: bool = False,
        background_settlement_readback: bool = True,
        allow_implicit_connect: bool = True,
    ) -> None:
        from bt_api_ctp.feeds.live_ctp_feed import CtpRequestDataFuture

        if type(feed) is not CtpRequestDataFuture:
            raise DirectWriteError("ctp_direct_write_feed_invalid")
        if any(
            type(value) is not bool
            for value in (owner_thread_only, background_settlement_readback, allow_implicit_connect)
        ):
            raise DirectWriteError("ctp_direct_configuration_invalid")
        self._feed = feed
        self._settlement_owner_pid = os.getpid()
        self._owner_thread = threading.current_thread()
        self._owner_thread_only = owner_thread_only
        self._background_settlement_readback = background_settlement_readback
        self._allow_implicit_connect = allow_implicit_connect
        self._bound_gateway_trader = None if allow_implicit_connect else feed.trader_client
        if not allow_implicit_connect and self._bound_gateway_trader is None:
            raise DirectWriteError("ctp_direct_session_unavailable")
        self._owner_closed = False
        self._owner_closing = False
        self._lock = threading.RLock()
        self._events: deque[DirectExecutionEvent] = deque()
        self._events_lock = threading.Lock()
        self._catalog_lock = threading.Lock()
        # Two-level trading-day catalog (D62-11b/11c); the process-wide
        # default cache unless one is injected.
        self._catalog_cache: Any = catalog_cache
        self.catalog_queries = 0
        self.last_catalog_error: str | None = None
        self._sequence = 0
        # Returns lost before any poll (queue overflow, projection failure);
        # guarded by ``_events_lock`` like the time of the last WARNING line.
        self._dropped_events = 0
        self._dropped_logged_at: float | None = None
        self._listening_trader: Any = None
        # Iteration 67.06: the same provider owns a read-only
        # OnRtnInstrumentStatus ledger for the exact current session scope.
        # It is fed only by the trader's native callback payloads and never
        # contacts a provider, reads a clock for ordering or sends an order.
        self._instrument_status_bridge: Any = None
        self._instrument_status_scope: tuple[str, str, object] | None = None
        self._instrument_status_listening_trader: Any = None
        self._instrument_status_listener: Any = None
        self._instrument_status_prior_pauses: dict[tuple[str, str], Any] = {}
        self._instrument_status_recovery_scope: tuple[Any, str, str, Any, str] | None = None
        self._instrument_status_recovery_fence: Any = None
        self._instrument_status_instance_tokens: weakref.WeakKeyDictionary[Any, str] = (
            weakref.WeakKeyDictionary()
        )
        self._instrument_status_fallback_tokens: dict[int, tuple[Any, str]] = {}
        # A leaf lock: the status tap runs on the native callback thread and
        # must never wait behind a write or settlement read that holds _lock.
        self._instrument_status_lock = threading.RLock()
        self._instrument_status_closed = False
        self._instrument_status_version = 0
        self._reservations: dict[str, DirectOrderReservation] = {}
        self._cancel_reservations: dict[str, _PreparedCancelTicket] = {}
        self._place_reservations: dict[str, _PreparedPlaceTicket] = {}
        self._settlement_ticket: _SettlementObservationTicket | None = None
        # Gateway settlement I/O can block in native code beyond the Python
        # query timeout.  Reserve a single operation without holding _lock
        # while entering native code.  Ordinary direct mode retains its
        # existing serialization and readback behavior.
        self._gateway_settlement_inflight: object | None = None
        self._cycle_id = f"ctp-direct-{uuid4().hex}"
        self._strategy_identity_sha256 = hashlib.sha256(
            f"ctp-direct-host|{self._cycle_id}".encode()
        ).hexdigest()
        self._capability: Any = None
        # Settlement readback state (guarded by ``_lock``): the (trading day,
        # account fingerprint) this provider saw trading-ready, the (trader,
        # generation) that observation came from, and the attempts, last end
        # and next background slot for one (trader, connection generation).
        self._settled_day: tuple[str, str] | None = None
        self._ready_scope: tuple[Any, int] | None = None
        self._readback_scope: tuple[Any, int] | None = None
        self._readback_attempts = 0
        self._readback_failures = 0
        self._readback_last_at: float | None = None
        self._readback_next_at = 0.0
        # Background readback monitor (guarded by ``_monitor_lock``, a leaf
        # lock taken after ``_lock`` and never held while waiting).
        self._monitor_lock = threading.Lock()
        self._monitor_thread: threading.Thread | None = None
        self._monitor_stop: threading.Event | None = None
        self._monitor_closed = False

    def _check_access(self, *, allow_closed: bool = False) -> None:
        if os.getpid() != self._settlement_owner_pid:
            raise DirectWriteError("ctp_direct_wrong_owner")
        if self._owner_thread_only and threading.current_thread() is not self._owner_thread:
            raise DirectWriteError("ctp_direct_wrong_owner")
        if (
            self._owner_thread_only
            and (self._owner_closed or self._owner_closing)
            and not allow_closed
        ):
            raise DirectWriteError("ctp_direct_provider_closed")

    def _check_settlement_thread(self) -> None:
        if self._owner_thread_only and threading.current_thread() is not self._owner_thread:
            raise DirectWriteError("ctp_direct_wrong_owner")
        if self._owner_thread_only and (self._owner_closed or self._owner_closing):
            raise DirectWriteError("ctp_direct_provider_closed")

    def _begin_close(self) -> None:
        self._check_access(allow_closed=True)
        if self._owner_thread_only:
            self._owner_closing = True

    def _trader(self) -> Any:
        feed = self._feed
        if feed.trader_client is None:
            if not self._allow_implicit_connect:
                raise DirectWriteError("ctp_direct_session_unavailable")
            feed.ensure_read_only_connected()
        trader = feed.trader_client
        if trader is None or (
            not self._allow_implicit_connect and trader is not self._bound_gateway_trader
        ):
            raise DirectWriteError("ctp_direct_session_unavailable")
        if trader is not self._listening_trader:
            trader.add_execution_listener(self._on_native_return)
            self._listening_trader = trader
        self._instrument_status_trader(trader)
        return trader

    def ensure_listening(self) -> None:
        """Connect the TD session (read-only login) and attach the return tap."""
        self._check_access()

        with self._lock:
            self._trader()

    def session_generation(self) -> int | None:
        self._check_access()
        trader = self._feed.trader_client
        if trader is None:
            return None
        try:
            return int(trader.connection_generation)
        except Exception:
            return None

    def trading_day(self) -> str | None:
        self._check_access()
        trader = self._feed.trader_client
        if trader is None:
            return None
        state = trader.get_session_state()
        value = state.get("trading_day") if isinstance(state, dict) else None
        return str(value) if value else None

    def login_clock_observation(self) -> dict[str, Any] | None:
        self._check_access()
        trader = self._feed.trader_client
        method = getattr(trader, "login_clock_observation", None)
        return method() if callable(method) else None

    def _session_fields(self, trader: Any) -> dict[str, Any]:
        state = trader.get_session_state()
        if not isinstance(state, dict):
            raise DirectWriteError("ctp_direct_session_unavailable")
        front_id = _int_or_none(state.get("front_id"))
        session_id = _int_or_none(state.get("session_id"))
        trading_day = _text(state.get("trading_day"))
        generation = _int_or_none(state.get("connection_generation"))
        if front_id is None or session_id is None or not trading_day or generation is None:
            raise DirectWriteError("ctp_direct_session_unavailable")
        return {
            "front_id": front_id,
            "session_id": session_id,
            "trading_day": trading_day,
            "connection_generation": generation,
        }

    def _admitted_capability(self, trader: Any) -> Any:
        from bt_api_ctp.ctp import client as ctp_client

        feed = self._feed
        if not feed.sdk_write_admission_active():
            feed.activate_sdk_write_admission()
        else:
            trader.record_sdk_write_admission()
        capability = feed._execution_gate_capability
        if capability is None:
            capability = feed._issue_execution_capability_for_core()
            feed.configure_execution_gate(capability)
        if not ctp_client._is_ctp_core_execution_authority(capability):
            raise DirectWriteError("ctp_direct_capability_invalid")
        self._capability = capability
        return capability

    def _ensure_armed(self, trader: Any, capability: Any, symbol: str, exchange_id: str) -> None:
        from bt_api_ctp.ctp import client as ctp_client

        instrument = ctp_client.canonical_ctp_instrument(symbol, exchange_id or "")
        if not instrument:
            raise DirectWriteError("ctp_direct_instrument_invalid")
        state = trader.get_execution_gate_state()
        if isinstance(state, dict) and state.get("armed") is True:
            armed = state.get("authorized_instruments") or [state.get("instrument")]
            if instrument in armed and state.get("environment_profile") in (
                None,
                ctp_client.SDK_ADMITTED_PROFILE,
            ):
                return
            trader.disarm_execution_gate(capability, "ctp_direct_instrument_switch")
        preflight = hashlib.sha256(
            "|".join(
                ("ctp-direct-preflight", self._cycle_id, instrument, str(time.time_ns()))
            ).encode("utf-8")
        ).hexdigest()
        trader.arm_execution_for_sdk_admission(
            capability=capability,
            instrument_id=symbol,
            exchange_id=exchange_id or "",
            strategy_identity_sha256=self._strategy_identity_sha256,
            execution_cycle_id=self._cycle_id,
            preflight_sha256=preflight,
        )

    def reserve_order(self, request: Any) -> DirectOrderReservation:
        self._check_access()
        from bt_api_ctp.order_request_mapping import map_order_request

        # Unrepresentable requests (order type, validity, offset intent) fail
        # here, before any native identity or host marker exists (D62-33).
        try:
            map_order_request(request)
        except Exception as exc:
            detail = getattr(exc, "detail", None) or str(exc)
            raise DirectWriteError(
                "ctp_direct_request_unrepresentable", str(detail)[:200]
            ) from None
        with self._lock:
            trader = self._trader()
            session = self._session_fields(trader)
            raw = int(trader.next_order_ref())
            order_ref = f"{raw:0{_ORDER_REF_DIGITS}d}"
            if len(order_ref) != _ORDER_REF_DIGITS:
                raise DirectWriteError("ctp_direct_order_ref_exhausted")
            exchange_id = _text(getattr(request, "exchange_id", None))
            if not exchange_id:
                exchange_id = self.resolve_exchange_id(_text(getattr(request, "symbol", None)))
            if not exchange_id:
                raise DirectWriteError("ctp_direct_exchange_id_required")
            identity = NativeOrderIdentity(
                exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
                client_order_id=order_ref,
                fields={
                    "order_ref": order_ref,
                    "front_id": session["front_id"],
                    "session_id": session["session_id"],
                    "trading_day": session["trading_day"],
                    "exchange_id": exchange_id,
                },
                session_generation=session["connection_generation"],
            )
            reservation = DirectOrderReservation(
                identity=identity,
                symbol=_text(request.symbol),
                reservation_id=uuid4().hex,
            )
            self._reservations[reservation.reservation_id] = reservation
            return reservation

    def release_reservation(self, reservation: DirectOrderReservation) -> None:
        self._check_access()
        with self._lock:
            self._reservations.pop(reservation.reservation_id, None)

    def submit_order(
        self,
        reservation: DirectOrderReservation,
        request: Any,
        grant: WriteGrant,
        verifier: WriteGrantVerifier,
    ) -> DirectSubmitResult:
        self._check_access()
        from bt_api_ctp.ctp import client as ctp_client
        from bt_api_ctp.errors import CtpOrderSubmissionOutcomeUnknown
        from bt_api_ctp.order_request_mapping import map_order_request

        with self._lock:
            if self._reservations.pop(reservation.reservation_id, None) is None:
                raise DirectWriteError("ctp_direct_reservation_unknown")
            trader = self._trader()
            session = self._session_fields(trader)
            fields = reservation.identity.fields
            if (
                session["front_id"] != fields.get("front_id")
                or session["session_id"] != fields.get("session_id")
                or session["connection_generation"] != reservation.identity.session_generation
            ):
                raise DirectWriteError("ctp_direct_reservation_session_changed")
            mapped = map_order_request(request)
            exchange_id = _text(fields.get("exchange_id"))
            if self._settlement_readback_for_write(trader):
                session = self._session_fields(trader)
                if (
                    session["front_id"] != fields.get("front_id")
                    or session["session_id"] != fields.get("session_id")
                    or session["connection_generation"] != reservation.identity.session_generation
                ):
                    raise DirectWriteError("ctp_direct_reservation_session_changed")
            verifier.consume(
                grant,
                exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
                operation=WriteOperation.PLACE,
                session_generation=session["connection_generation"],
            )
            try:
                capability = self._admitted_capability(trader)
                self._ensure_armed(trader, capability, mapped["symbol"], exchange_id)
            except (ctp_client.CtpExecutionGateError, ValueError) as exc:
                raise DirectWriteError(
                    getattr(exc, "code", None) or "ctp_direct_gate_unavailable", str(exc)
                ) from None
            try:
                result = self._feed._make_order_native(
                    mapped["symbol"],
                    mapped["vol"],
                    mapped["price"],
                    mapped["order_type"],
                    mapped["offset"],
                    False,
                    reservation.identity.client_order_id,
                    None,
                    _execution_capability=capability,
                    exchange_id=exchange_id,
                    time_in_force=mapped.get("time_in_force", "GFD"),
                )
            except (ctp_client.CtpExecutionGateError, ValueError) as exc:
                # Raised before ReqOrderInsert: definitely not sent.
                return DirectSubmitResult(
                    sent=False,
                    identity=reservation.identity,
                    error_code=getattr(exc, "code", None) or "ctp_direct_not_sent",
                    detail=str(exc)[:200],
                )
            except CtpOrderSubmissionOutcomeUnknown:
                raise DirectWriteError("ctp_direct_submit_outcome_unknown") from None
            status = result.get_status() if hasattr(result, "get_status") else None
            if status is True:
                return DirectSubmitResult(sent=True, identity=reservation.identity)
            return DirectSubmitResult(
                sent=False,
                identity=reservation.identity,
                error_code="ctp_native_insert_returned_nonzero",
            )

    def prepare_order(self, request: Any) -> PreparedPlaceRequest:
        """Reserve exact CTP place identity and fields without network or query I/O."""
        self._prepared_cancel_access()
        from bt_api_ctp.ctp.client import canonical_ctp_instrument
        from bt_api_ctp.execution_instrument import canonical_ctp_bundle_wire_instrument
        from bt_api_ctp.feeds.live_ctp_feed import (
            CTP_DIRECTION_FLAG,
            CTP_OFFSET_FLAG,
            _positive_ctp_price,
            _positive_int_lot,
        )
        from bt_api_ctp.gateway_place_source import capture_place_source_locked, place_attempt_key
        from bt_api_ctp.order_request_mapping import map_order_request

        try:
            exchange = getattr(request, "exchange_id", None)
            symbol = getattr(request, "symbol", None)
            hedge_flag = getattr(request, "hedge_flag", None)
            hedge_class = getattr(request, "hedge_class", None)
            quantity_unit = getattr(request, "quantity_unit", None)
            if (
                type(exchange) is not str
                or not exchange
                or exchange != exchange.strip()
                or type(symbol) is not str
                or not symbol
                or symbol != symbol.strip()
                or not canonical_ctp_instrument(symbol, exchange)
                or not canonical_ctp_bundle_wire_instrument(symbol, exchange)
                or (hedge_flag is not None and (type(hedge_flag) is not str or hedge_flag != "1"))
                or (
                    hedge_class is not None
                    and (type(hedge_class) is not str or hedge_class != "speculation")
                )
                or type(quantity_unit) is not str
                or quantity_unit not in {"contracts", "lots", "native"}
            ):
                raise ValueError
            mapped = map_order_request(request)
            side, order_kind = mapped["order_type"].split("-", 1)
            if (
                order_kind != "limit"
                or side not in CTP_DIRECTION_FLAG
                or mapped["offset"] not in CTP_OFFSET_FLAG
            ):
                raise ValueError
            quantity = _positive_int_lot(mapped["vol"], "volume")
            if not 0 < quantity < 2**31:
                raise ValueError
            price = _positive_ctp_price(mapped["price"])
            if type(price) is not float or not math.isfinite(price) or price <= 0:
                raise ValueError
            price_hex = price.hex()
            if float.fromhex(price_hex).hex() != price_hex:
                raise ValueError
        except Exception:
            raise DirectWriteError("ctp_prepared_place_request_invalid") from None
        with self._lock:
            if self._owner_closing or self._owner_closed or self._monitor_closed:
                raise DirectWriteError("ctp_direct_provider_closed")
            trader = self._feed.trader_client
            if trader is None or getattr(trader, "_query_state_lock", None) is None:
                import logging as _logging

                _logging.getLogger(__name__).warning(
                    "prepare_order unavailable: trader_is_none=%s has_lock=%s",
                    trader is None,
                    getattr(trader, "_query_state_lock", None) is not None,
                )
                raise DirectWriteError("ctp_prepared_place_session_unavailable")
            with trader._query_state_lock:
                _step = "cancel_session"
                try:
                    scope = self._cancel_session_locked(trader)
                    api, spi = trader._api, trader._spi
                    _step = "capture_place_source"
                    source = capture_place_source_locked(
                        trader, environment=trader._gateway_return_environment
                    )
                    _step = "recheck_scope"
                    if (
                        self._cancel_session_locked(trader) != scope
                        or trader._api is not api
                        or trader._spi is not spi
                    ):
                        raise ValueError("scope_or_api_changed")
                    if len(self._place_reservations) >= 8192:
                        raise DirectWriteError("ctp_prepared_place_capacity")
                    _step = "counters_check"
                    broker, investor = scope[:2]
                    if (
                        any(
                            len(value.encode("utf-8", errors="strict")) > 256
                            for value in (broker, investor)
                        )
                        or type(trader._max_order_ref) is not int
                        or not 0 <= trader._max_order_ref < 999_999_999_999
                        or type(trader._req_id) is not int
                        or not 0 <= trader._req_id < 2**31 - 1
                    ):
                        raise ValueError(
                            f"counter_bounds:ref_type={type(trader._max_order_ref).__name__},"
                            f"req_type={type(trader._req_id).__name__}"
                        )
                    _step = "next_order_ref"
                    raw_ref = trader.next_order_ref()
                    if type(raw_ref) is not str or not raw_ref.isascii() or not raw_ref.isdigit():
                        raise ValueError("raw_ref_invalid")
                    order_ref = f"{int(raw_ref):012d}"
                    _step = "next_request_id"
                    request_id = trader._next_request_id()
                    if (
                        len(order_ref) != 12
                        or type(request_id) is not int
                        or not 0 < request_id < 2**31
                    ):
                        raise ValueError("order_ref_or_req_id_invalid")
                    _step = "recheck_source"
                    if (
                        self._cancel_session_locked(trader) != scope
                        or trader._api is not api
                        or trader._spi is not spi
                        or capture_place_source_locked(
                            trader, environment=trader._gateway_return_environment
                        )
                        != source
                    ):
                        raise ValueError("recheck_source_mismatch")
                except DirectWriteError:
                    raise
                except Exception as _exc:
                    import logging as _logging

                    _logging.getLogger(__name__).warning(
                        "prepare_order failed at step=%s type=%s code=%s",
                        _step,
                        type(_exc).__name__,
                        getattr(_exc, "code", None)
                        or (str(_exc)[:80] if isinstance(_exc, ValueError) else None),
                    )
                    raise DirectWriteError("ctp_prepared_place_session_unavailable") from None
                broker, investor, _, day, generation, front, session = scope[:7]
                identity = NativeOrderIdentity(
                    CTP_DIRECT_WRITE_EXCHANGE,
                    order_ref,
                    {
                        "order_ref": order_ref,
                        "front_id": front,
                        "session_id": session,
                        "trading_day": day,
                        "exchange_id": exchange,
                    },
                    generation,
                )
                fields = {
                    "BrokerID": broker,
                    "InvestorID": investor,
                    "UserID": investor,
                    "InstrumentID": symbol,
                    "ExchangeID": exchange,
                    "Direction": CTP_DIRECTION_FLAG[side],
                    "CombOffsetFlag": CTP_OFFSET_FLAG[mapped["offset"]],
                    "CombHedgeFlag": "1",
                    "VolumeTotalOriginal": quantity,
                    "MinVolume": 1,
                    "ForceCloseReason": "0",
                    "IsAutoSuspend": 0,
                    "UserForceClose": 0,
                    "ContingentCondition": "1",
                    "OrderPriceType": "2",
                    "TimeCondition": "3",
                    "VolumeCondition": "1",
                    "LimitPrice": price_hex,
                    "OrderRef": order_ref,
                    "RequestID": request_id,
                }
                key = place_attempt_key(
                    broker=broker,
                    investor=investor,
                    day=day,
                    front=front,
                    session=session,
                    request_id=request_id,
                    order_ref=order_ref,
                    source_binding=source,
                )
                prepared = PreparedPlaceRequest(
                    uuid4().hex, identity, symbol, day, generation, fields, (key,), source
                )
                self._place_reservations[prepared.reservation_id] = _PreparedPlaceTicket(
                    prepared,
                    prepared.digest(),
                    trader,
                    api,
                    spi,
                    scope,
                    threading.current_thread(),
                    os.getpid(),
                )
                return prepared

    def _place_ticket(self, prepared: PreparedPlaceRequest) -> _PreparedPlaceTicket:
        if type(prepared) is not PreparedPlaceRequest:
            raise DirectWriteError("ctp_prepared_place_unknown")
        ticket = self._place_reservations.get(prepared.reservation_id)
        try:
            valid = (
                ticket is not None
                and ticket.prepared is prepared
                and ticket.pid == os.getpid()
                and ticket.owner_thread is threading.current_thread()
                and prepared.digest() == ticket.digest
            )
        except Exception:
            valid = False
        if not valid:
            raise DirectWriteError("ctp_prepared_place_unknown")
        return ticket

    def release_prepared_order(self, prepared: PreparedPlaceRequest) -> None:
        self._prepared_cancel_access()
        with self._lock:
            self._place_ticket(prepared)
            del self._place_reservations[prepared.reservation_id]

    def submit_prepared_order(
        self,
        prepared: PreparedPlaceRequest,
        grant: WriteGrant,
        verifier: WriteGrantVerifier,
        *,
        native_market_recheck=None,
    ) -> DirectSubmitResult:
        self._prepared_cancel_access()
        from bt_api_ctp.ctp import client as ctp_client
        from bt_api_ctp.ctp.ctp_structs_order import CThostFtdcInputOrderField
        from bt_api_ctp.gateway_place_source import capture_place_source_locked

        with self._lock:
            ticket = self._place_ticket(prepared)
            del self._place_reservations[prepared.reservation_id]
        trader = ticket.trader
        outcome = ctp_client._CtpNativeRequestDispatchOutcome()
        try:
            if native_market_recheck is not None and not callable(native_market_recheck):
                raise ValueError("invalid native market recheck")
            with trader._query_state_lock:
                if (
                    self._cancel_session_locked(trader) != ticket.session
                    or trader._api is not ticket.api
                    or trader._spi is not ticket.spi
                    or trader.is_trading_ready is not True
                    or self._owner_closing
                    or self._owner_closed
                    or self._monitor_closed
                ):
                    raise ValueError
            capability = self._admitted_capability(trader)
            self._ensure_armed(
                trader, capability, prepared.symbol, prepared.request_fields["ExchangeID"]
            )
            field = CThostFtdcInputOrderField()
            native_fields = dict(prepared.request_fields)
            price_hex = native_fields["LimitPrice"]
            price = float.fromhex(price_hex)
            if (
                type(price_hex) is not str
                or not math.isfinite(price)
                or price <= 0
                or price.hex() != price_hex
            ):
                raise ValueError
            for name, value in native_fields.items():
                setattr(field, name, price if name == "LimitPrice" else value)

            def check_source_and_fields() -> None:
                if (
                    os.getpid() != ticket.pid
                    or threading.current_thread() is not ticket.owner_thread
                    or self._owner_closing
                    or self._owner_closed
                    or self._monitor_closed
                    or self._cancel_session_locked(trader) != ticket.session
                    or trader._api is not ticket.api
                    or trader._spi is not ticket.spi
                    or trader.is_trading_ready is not True
                    or prepared.digest() != ticket.digest
                    or capture_place_source_locked(
                        trader, environment=trader._gateway_return_environment
                    )
                    != dict(prepared.source_binding)
                ):
                    raise ValueError
                for name, expected in native_fields.items():
                    actual = getattr(field, name)
                    if name == "LimitPrice":
                        if (
                            type(actual) is not float
                            or not math.isfinite(actual)
                            or actual.hex() != expected
                        ):
                            raise ValueError
                    elif type(actual) is not type(expected) or actual != expected:
                        raise ValueError

            def final_check() -> None:
                check_source_and_fields()
                verifier.consume(
                    grant,
                    exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
                    operation=WriteOperation.PLACE,
                    session_generation=prepared.session_generation,
                )
                check_source_and_fields()
                if native_market_recheck is not None:
                    if native_market_recheck() is False:
                        raise ValueError("native market recheck failed")
                    check_source_and_fields()

            ret = trader.submit_order_insert(
                field,
                native_fields["RequestID"],
                execution_capability=capability,
                _prepared_place_pre_dispatch=final_check,
                _prepared_place_dispatch_outcome=outcome,
            )
        except Exception:
            return DirectSubmitResult(
                None if outcome.native_call_started else False,
                prepared.identity,
                "ctp_prepared_place_outcome_unknown"
                if outcome.native_call_started
                else "ctp_prepared_place_not_sent",
            )
        if type(ret) is not int:
            return DirectSubmitResult(None, prepared.identity, "ctp_prepared_place_outcome_unknown")
        return DirectSubmitResult(
            ret == 0, prepared.identity, None if ret == 0 else "ctp_native_insert_returned_nonzero"
        )

    def _prepared_cancel_access(self) -> None:
        self._check_access()
        if threading.current_thread() is not self._owner_thread:
            raise DirectWriteError("ctp_direct_wrong_owner")

    def assert_cancel_ready(self, *, expected_account_binding: str | None = None) -> None:
        """Check an existing login, optionally against a caller-pinned account binding.

        The expected value is a caller-established consistency check; neither
        it nor a successful observation grants cancellation authority.
        """
        self._prepared_cancel_access()
        if expected_account_binding is not None:
            try:
                if (
                    type(expected_account_binding) is not str
                    or not expected_account_binding
                    or len(expected_account_binding) > 256
                    or expected_account_binding != expected_account_binding.strip()
                    or not expected_account_binding.isprintable()
                    or len(expected_account_binding.encode("utf-8", errors="strict")) > 256
                ):
                    raise ValueError
            except (ValueError, UnicodeError):
                raise DirectWriteError("ctp_prepared_cancel_session_unavailable") from None
        with self._lock:
            self._prepared_cancel_access()
            if self._owner_closing or self._owner_closed or self._monitor_closed:
                raise DirectWriteError("ctp_direct_provider_closed")
            trader = self._feed.trader_client
            if trader is None or getattr(trader, "_query_state_lock", None) is None:
                raise DirectWriteError("ctp_prepared_cancel_session_unavailable")
            try:
                with trader._query_state_lock:
                    if self._owner_closing or self._owner_closed or self._monitor_closed:
                        raise DirectWriteError("ctp_direct_provider_closed")
                    scope = self._cancel_session_locked(trader)
                    if self._owner_closing or self._owner_closed or self._monitor_closed:
                        raise DirectWriteError("ctp_direct_provider_closed")
                    if (
                        expected_account_binding is not None
                        and scope[2] != expected_account_binding
                    ):
                        raise DirectWriteError("ctp_prepared_cancel_session_unavailable")
            except DirectWriteError:
                raise
            except Exception:
                raise DirectWriteError("ctp_prepared_cancel_session_unavailable") from None

    def _cancel_session_locked(self, trader: Any) -> tuple[Any, ...]:
        """Capture the exact current login without connecting or issuing requests."""
        feed = self._feed
        api, spi = getattr(trader, "_api", None), getattr(trader, "_spi", None)
        broker, investor = (
            getattr(trader, "_bound_broker_id", None),
            getattr(trader, "_bound_user_id", None),
        )
        fingerprint = getattr(trader, "_account_fingerprint", None)
        if (
            feed.trader_client is not trader
            or (not self._allow_implicit_connect and self._bound_gateway_trader is not trader)
            or api is None
            or spi is None
            or getattr(trader, "_session_native_api", None) is not api
            or getattr(spi, "_native_api", None) is not api
            or type(broker) is not str
            or not broker
            or broker != feed.broker_id
            or type(investor) is not str
            or not investor
            or investor != feed.user_id
            or type(fingerprint) is not str
            or fingerprint
            != hashlib.sha256((broker + ":" + investor).encode("utf-8")).hexdigest()[:16]
            or trader.is_read_only_ready is not True
        ):
            raise DirectWriteError("ctp_prepared_cancel_session_unavailable")
        state = trader.get_session_state()
        if type(state) is not dict:
            raise DirectWriteError("ctp_prepared_cancel_session_unavailable")
        front, session = state.get("front_id"), state.get("session_id")
        generation, day = state.get("connection_generation"), state.get("trading_day")
        if (
            type(front) is not int
            or not 0 < front < 2**31
            or not is_ctp_session_id(session)
            or type(generation) is not int
            or not 0 < generation < 2**63
            or type(day) is not str
            or len(day) != 8
            or not day.isascii()
            or not day.isdigit()
            or state.get("account_fingerprint") != fingerprint
            or getattr(trader, "_session_native_front", None)
            != getattr(trader, "_bound_front", None)
            or type(getattr(trader, "_native_api_generation", None)) is not int
            or type(getattr(trader, "_native_api_source_id", None)) is not str
        ):
            raise DirectWriteError("ctp_prepared_cancel_session_unavailable")
        return (
            broker,
            investor,
            fingerprint,
            day,
            generation,
            front,
            session,
            trader._native_api_generation,
            trader._native_api_source_id,
            trader._session_native_front,
            trader._login_request_id,
        )

    def prepare_cancel_order(
        self, target: NativeOrderIdentity, symbol: str
    ) -> PreparedCancelRequest:
        """Prepare one source-bound action without invoking a native request."""
        self._prepared_cancel_access()
        from bt_api_base.gateway_direct_protocol import validate_gateway_native_identity

        from bt_api_ctp.ctp.client import canonical_ctp_instrument
        from bt_api_ctp.gateway_cancel_source import (
            cancel_attempt_key,
            capture_cancel_source_locked,
        )

        try:
            validate_gateway_native_identity(target)
            if (
                target.exchange_name != CTP_DIRECT_WRITE_EXCHANGE
                or type(symbol) is not str
                or not symbol
                or symbol != symbol.strip()
            ):
                raise ValueError
            fields = target.fields
            original_day = fields.get("trading_day")
            if (
                type(original_day) is not str
                or len(original_day) != 8
                or not original_day.isascii()
                or not original_day.isdigit()
            ):
                raise ValueError
            exchange = fields.get("exchange_id", "")
            if (
                type(exchange) is not str
                or not exchange
                or exchange != exchange.strip()
                or not canonical_ctp_instrument(symbol, exchange)
            ):
                raise ValueError
            ref = fields.get("order_ref") or target.client_order_id
            front, session = fields.get("front_id"), fields.get("session_id")
            native_id, raw_id = fields.get("order_sys_id"), fields.get("order_sys_id_raw")
            if ref is not None and (type(ref) is not str or not ref or ref != ref.strip()):
                raise ValueError
            if (
                fields.get("order_ref")
                and target.client_order_id
                and fields["order_ref"] != target.client_order_id
            ):
                raise ValueError
            ref_target = bool(
                ref and type(front) is int and 0 < front < 2**31 and is_ctp_session_id(session)
            )
            venue_target = bool(
                type(native_id) is str and native_id and native_id == native_id.strip()
            )
            if raw_id is not None and (
                type(raw_id) is not str or not venue_target or raw_id.strip() != native_id
            ):
                raise ValueError
            if not ref_target and not venue_target:
                raise ValueError
        except Exception:
            raise DirectWriteError("ctp_prepared_cancel_target_invalid") from None
        with self._lock:
            trader = self._feed.trader_client
            if trader is None:
                raise DirectWriteError("ctp_prepared_cancel_session_unavailable")
            lock = getattr(trader, "_query_state_lock", None)
            if lock is None:
                raise DirectWriteError("ctp_prepared_cancel_session_unavailable")
            with lock:
                scope = self._cancel_session_locked(trader)
                original_api, original_spi = trader._api, trader._spi
                if original_day != scope[3]:
                    raise DirectWriteError("ctp_prepared_cancel_cross_day_unproven")
                if len(self._cancel_reservations) >= 8192:
                    raise DirectWriteError("ctp_prepared_cancel_capacity")
                request_id = trader._next_request_id()
                if type(request_id) is not int or not 0 < request_id < 2**31:
                    raise DirectWriteError("ctp_prepared_cancel_request_id_invalid")
                broker, investor, fingerprint, day, generation, dispatch_front, dispatch_session = (
                    scope[:7]
                )
                try:
                    source_binding = capture_cancel_source_locked(
                        trader, environment=trader._gateway_return_environment
                    )
                    if (
                        self._cancel_session_locked(trader) != scope
                        or trader._api is not original_api
                        or trader._spi is not original_spi
                    ):
                        raise ValueError
                except Exception:
                    raise DirectWriteError("ctp_prepared_cancel_source_unavailable") from None
                action = {
                    "BrokerID": broker,
                    "InvestorID": investor,
                    "UserID": investor,
                    "InstrumentID": symbol,
                    "ExchangeID": exchange,
                    "ActionFlag": "0",
                    "RequestID": request_id,
                    "OrderActionRef": request_id,
                    "OrderRef": ref if ref_target else "",
                    "FrontID": front if ref_target else 0,
                    "SessionID": session if ref_target else 0,
                    "OrderSysID": ""
                    if ref_target
                    else (raw_id if raw_id is not None else native_id),
                    "LimitPrice": "0",
                    "VolumeChange": 0,
                    "reserve1": "",
                    "InvestUnitID": "",
                    "reserve2": "",
                    "MacAddress": "",
                    "IPAddress": "",
                    "OrderMemo": "",
                    "SessionReqSeq": 0,
                    "DispatchFrontID": dispatch_front,
                    "DispatchSessionID": dispatch_session,
                }
                request_key = cancel_attempt_key(
                    broker=broker,
                    investor=investor,
                    day=day,
                    front=dispatch_front,
                    session=dispatch_session,
                    request_id=request_id,
                    action_ref=request_id,
                    source_binding=source_binding,
                )
                prepared = PreparedCancelRequest(
                    uuid4().hex,
                    target,
                    symbol,
                    day,
                    generation,
                    action,
                    (request_key,),
                    source_binding=source_binding,
                )
                ticket = _PreparedCancelTicket(
                    prepared,
                    prepared.digest(),
                    trader,
                    trader._api,
                    trader._spi,
                    scope,
                    threading.current_thread(),
                    os.getpid(),
                )
                self._cancel_reservations[prepared.reservation_id] = ticket
                return prepared

    def _cancel_ticket(self, prepared: PreparedCancelRequest) -> _PreparedCancelTicket:
        if type(prepared) is not PreparedCancelRequest:
            raise DirectWriteError("ctp_prepared_cancel_unknown")
        ticket = self._cancel_reservations.get(prepared.reservation_id)
        try:
            valid = (
                ticket is not None
                and ticket.prepared is prepared
                and ticket.pid == os.getpid()
                and ticket.owner_thread is threading.current_thread()
                and prepared.digest() == ticket.digest
            )
        except Exception:
            valid = False
        if not valid:
            raise DirectWriteError("ctp_prepared_cancel_unknown")
        return ticket

    def release_cancel_reservation(self, prepared: PreparedCancelRequest) -> None:
        self._prepared_cancel_access()
        with self._lock:
            self._cancel_ticket(prepared)
            del self._cancel_reservations[prepared.reservation_id]

    def submit_prepared_cancel(
        self, prepared: PreparedCancelRequest, grant: WriteGrant, verifier: WriteGrantVerifier
    ) -> DirectSubmitResult:
        self._prepared_cancel_access()
        from bt_api_ctp.ctp import client as ctp_client
        from bt_api_ctp.ctp.ctp_structs_order import CThostFtdcInputOrderActionField
        from bt_api_ctp.gateway_cancel_source import capture_cancel_source_locked

        with self._lock:
            ticket = self._cancel_ticket(prepared)
            del self._cancel_reservations[prepared.reservation_id]
            trader = ticket.trader
            outcome = ctp_client._CtpNativeRequestDispatchOutcome()
            try:
                with trader._query_state_lock:
                    if (
                        self._cancel_session_locked(trader) != ticket.session
                        or trader._api is not ticket.api
                        or trader._spi is not ticket.spi
                    ):
                        raise DirectWriteError("ctp_prepared_cancel_session_changed")
                self._settlement_readback_for_write(trader)
                capability = self._admitted_capability(trader)
                self._ensure_armed(
                    trader, capability, prepared.symbol, prepared.request_fields["ExchangeID"]
                )
                field = CThostFtdcInputOrderActionField()
                native_fields = {
                    k: v
                    for k, v in prepared.request_fields.items()
                    if k not in {"DispatchFrontID", "DispatchSessionID"}
                }
                for name, value in native_fields.items():
                    setattr(field, name, 0.0 if name == "LimitPrice" else value)

                def check_source_and_fields() -> None:
                    if (
                        os.getpid() != ticket.pid
                        or threading.current_thread() is not ticket.owner_thread
                        or self._cancel_session_locked(trader) != ticket.session
                        or trader._api is not ticket.api
                        or trader._spi is not ticket.spi
                        or trader.is_trading_ready is not True
                        or prepared.digest() != ticket.digest
                        or capture_cancel_source_locked(
                            trader, environment=trader._gateway_return_environment
                        )
                        != dict(prepared.source_binding or {})
                    ):
                        raise DirectWriteError("ctp_prepared_cancel_session_changed")
                    for name, expected in native_fields.items():
                        actual = getattr(field, name)
                        if name == "LimitPrice":
                            if type(actual) is not float or actual != 0.0:
                                raise DirectWriteError("ctp_prepared_cancel_field_changed")
                        elif type(actual) is not type(expected) or actual != expected:
                            raise DirectWriteError("ctp_prepared_cancel_field_changed")

                def final_check() -> None:
                    check_source_and_fields()
                    verifier.consume(
                        grant,
                        exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
                        operation=WriteOperation.CANCEL,
                        session_generation=prepared.session_generation,
                    )
                    check_source_and_fields()

                ret = trader.submit_order_action(
                    field,
                    prepared.request_fields["RequestID"],
                    execution_capability=capability,
                    _prepared_cancel_pre_dispatch=final_check,
                    _prepared_cancel_dispatch_outcome=outcome,
                )
            except Exception:
                return DirectSubmitResult(
                    None if outcome.native_call_started else False,
                    prepared.target_identity,
                    "ctp_prepared_cancel_outcome_unknown"
                    if outcome.native_call_started
                    else "ctp_prepared_cancel_not_sent",
                )
            if type(ret) is not int:
                return DirectSubmitResult(
                    None, prepared.target_identity, "ctp_prepared_cancel_outcome_unknown"
                )
            return DirectSubmitResult(
                ret == 0,
                prepared.target_identity,
                None if ret == 0 else "ctp_native_action_returned_nonzero",
            )

    def cancel_order(
        self,
        target: NativeOrderIdentity,
        symbol: str,
        grant: WriteGrant,
        verifier: WriteGrantVerifier,
    ) -> DirectSubmitResult:
        self._check_access()
        from bt_api_ctp.ctp import client as ctp_client

        with self._lock:
            trader = self._trader()
            session = self._session_fields(trader)
            fields = target.fields
            exchange_id = _text(fields.get("exchange_id"))
            order_sys_id = _text(fields.get("order_sys_id"))
            order_sys_id_raw = fields.get("order_sys_id_raw")
            order_ref = _text(fields.get("order_ref") or target.client_order_id)
            front_id = _int_or_none(fields.get("front_id"))
            session_id = _int_or_none(fields.get("session_id"))
            kwargs: dict[str, Any] = {"exchange_id": exchange_id}
            order_id: str | None = None
            if order_ref and front_id is not None and session_id is not None:
                # Original session identity (FrontID + SessionID + OrderRef):
                # valid from any session of this investor for the trading day.
                kwargs.update(order_ref=order_ref, front_id=front_id, session_id=session_id)
            elif order_sys_id and exchange_id:
                # Venue identity: CTP matches the exact (space-padded) string.
                order_id = str(order_sys_id_raw) if order_sys_id_raw else order_sys_id
            else:
                raise DirectWriteError("ctp_direct_cancel_identity_incomplete")
            if self._settlement_readback_for_write(trader):
                # Consume against the session after the readback: a reconnect
                # meanwhile fails the grant's session-generation check.
                session = self._session_fields(trader)
            verifier.consume(
                grant,
                exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
                operation=WriteOperation.CANCEL,
                session_generation=session["connection_generation"],
            )
            try:
                capability = self._admitted_capability(trader)
                self._ensure_armed(trader, capability, symbol, exchange_id)
                result = self._feed._cancel_order_native(
                    symbol, order_id, None, _execution_capability=capability, **kwargs
                )
            except (ctp_client.CtpExecutionGateError, ValueError) as exc:
                return DirectSubmitResult(
                    sent=False,
                    identity=target,
                    error_code=getattr(exc, "code", None) or "ctp_direct_cancel_not_sent",
                    detail=str(exc)[:200],
                )
            status = result.get_status() if hasattr(result, "get_status") else None
            return DirectSubmitResult(
                sent=status is True,
                identity=target,
                error_code=None if status is True else "ctp_native_action_returned_nonzero",
            )

    def account_reference(self) -> str | None:
        """Hash-only fingerprint of the bound broker/investor (never the raw id)."""
        self._check_access()
        trader = self._trader()
        fingerprint = getattr(trader, "_account_fingerprint", None)
        return str(fingerprint) if fingerprint else None

    @property
    def dropped_events(self) -> int:
        """Cumulative returns lost before any poll (queue overflow, projection failure)."""
        self._check_access()
        with self._events_lock:
            return self._dropped_events

    def close(self) -> Any:
        # Stop the background readback for good (a reused provider falls back
        # to the write-path readback).  Joined without ``_lock``: the monitor
        # only tries that lock for one interval and its readback polls stop.
        self._check_access(allow_closed=True)
        with self._monitor_lock:
            self._monitor_closed = True
            thread, stop = self._monitor_thread, self._monitor_stop
            self._monitor_thread = None
            self._monitor_stop = None
        if stop is not None:
            stop.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(_READBACK_MONITOR_JOIN_TIMEOUT)
        with self._lock:
            self._cancel_reservations.clear()
            self._place_reservations.clear()
        trader = self._listening_trader
        if trader is not None:
            try:
                trader.remove_execution_listener(self._on_native_return)
            except Exception:
                if self._owner_thread_only:
                    return False
        with self._instrument_status_lock:
            from bt_api_ctp.instrument_status_observation import CODE_SOURCE_UNAVAILABLE

            self._instrument_status_closed = True
            self._instrument_status_version += 1
            self._invalidate_prior_pauses_locked(CODE_SOURCE_UNAVAILABLE)
            bridge = self._instrument_status_bridge
            if bridge is not None:
                bridge.mark_source_unavailable()
            status_trader = self._instrument_status_listening_trader
            status_listener = self._instrument_status_listener
            self._instrument_status_listening_trader = None
            self._instrument_status_listener = None
        if status_trader is not None:
            remove = getattr(status_trader, "remove_instrument_status_listener", None)
            if callable(remove) and status_listener is not None:
                try:
                    remove(status_listener)
                except Exception:
                    _logger.debug("ctp direct instrument-status listener removal failed")
        self._listening_trader = None
        if self._owner_thread_only:
            self._settlement_ticket = None
            self._owner_closed = True
            return True
        return None


def create_ctp_direct_write_provider(feed: Any) -> CtpDirectWriteProvider:
    """Factory for ``bt_api.direct_write_providers``: wrap the selected CTP feed."""

    client = getattr(feed, "client", feed)
    return CtpDirectWriteProvider(client)


def register_ctp_direct_write_provider(registry: Any) -> None:
    """Register the CTP futures direct write provider factory."""

    register = getattr(registry, "register", None)
    if not callable(register):
        raise TypeError("registry must expose register(exchange_name, factory)")
    register(CTP_DIRECT_WRITE_EXCHANGE, create_ctp_direct_write_provider)
