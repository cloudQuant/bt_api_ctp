"""Settlement readback/confirmation, return events, catalog, and facts mixin for CTP direct write provider.

Split from ``direct_write_provider.py`` so settlement readback monitoring,
settlement observation/confirmation, return-event queueing, instrument catalog
lookup, and account/position/permission facts stay separated from order/cancel
write dispatch.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
import weakref
from collections.abc import Mapping
from typing import Any
from uuid import uuid4

from bt_api_base.direct_write_protocol import (
    DirectAccountFacts,
    DirectBalanceFact,
    DirectExecutionEvent,
    DirectPositionFact,
    DirectWriteError,
    SettlementObservation,
    SettlementStatus,
    SettlementWriteBinding,
    WriteGrant,
    WriteGrantVerifier,
    WriteOperation,
)

from bt_api_ctp import trading_permission_projection as permission_projection
from bt_api_ctp._direct_write_projection import (
    CTP_DIRECT_WRITE_EXCHANGE,
    _int_or_none,
    _text,
    project_ctp_execution_event,
)
from bt_api_ctp.instrument_position_facts import InstrumentPositionFacts
from bt_api_ctp.trading_permission_facts import UNKNOWN as PERMISSION_UNKNOWN
from bt_api_ctp.trading_permission_facts import (
    InstrumentPermissionFacts,
    PermissionFact,
    TradingPermissionFacts,
)

from .direct_write_helpers import (
    _ACTIVE_ORDER_STATUS,
    _KNOWN_ORDER_STATUS,
    _MAX_DROPPED_INSTRUMENTS_REPORTED,
    _float_or_none,
    _native_filter_evidence,
    _permission_symbols,
    _permission_venues,
    _project_position_rows,
    _query_blocker,
    _row_mapping,
    _row_value,
    _SettlementObservationTicket,
    _valid_exchange_filter,
    _valid_instrument_filter,
)

_logger = logging.getLogger("bt_api_ctp.direct_write_provider")
_MAX_EVENTS = 50_000
_DROPPED_LOG_INTERVAL = 60.0
_RETURN_KINDS = frozenset({"order", "trade", "order_insert_error", "order_action_error"})
_SETTLEMENT_READBACK_TIMEOUT = 10.0
_GATEWAY_SETTLEMENT_READBACK_TIMEOUT = 2.0
_READBACK_MONITOR_INTERVAL = 0.5
_READBACK_BACKOFF = (2.0, 5.0, 10.0, 20.0, 30.0)
_READBACK_MONITOR_THREAD_NAME = "ctp-direct-settlement-readback"
_READBACK_WRITE_COOLDOWN = 5.0
_MAX_READBACKS_PER_GENERATION = 730
_READBACK_NOT_SENT_ORIGINS = frozenset({"query_slot_busy", "submit_rejected"})
_READBACK_SETTLEMENT_STATES = frozenset({"not_requested", "confirmed"})


def _provider_mod():
    return sys.modules.get("bt_api_ctp.direct_write_provider")


def _get_monotonic():
    mod = _provider_mod()
    return getattr(mod, "_monotonic", time.monotonic)


def _get_max_readbacks() -> int:
    mod = _provider_mod()
    return int(getattr(mod, "_MAX_READBACKS_PER_GENERATION", _MAX_READBACKS_PER_GENERATION))


def _get_readback_timeout() -> float:
    mod = _provider_mod()
    return float(getattr(mod, "_SETTLEMENT_READBACK_TIMEOUT", _SETTLEMENT_READBACK_TIMEOUT))


def _get_readback_interval() -> float:
    mod = _provider_mod()
    return float(getattr(mod, "_READBACK_MONITOR_INTERVAL", _READBACK_MONITOR_INTERVAL))


def _get_max_events() -> int:
    mod = _provider_mod()
    return int(getattr(mod, "_MAX_EVENTS", _MAX_EVENTS))


class _CtpDirectWriteSettlementAndFactsMixin:
    """Settlement readback/confirmation, execution-event drain, catalog, and account/position facts."""

    def _note_trading_ready(self, trader: Any, state: Any = None) -> None:
        """Remember the trading day and account seen trading-ready (lock held).

        Observation only: a failed state read records nothing and never
        changes the caller's result.  A recorded day also starts the
        background readback monitor (at most one per provider).
        """
        if state is None:
            try:
                state = trader.get_session_state()
            except Exception:
                return
        if not isinstance(state, dict) or state.get("trading_ready") is not True:
            return
        day = _text(state.get("trading_day"))
        account = _text(state.get("account_fingerprint"))
        if day and account:
            self._settled_day = (day, account)
            generation = _int_or_none(state.get("connection_generation"))
            self._ready_scope = None if generation is None else (trader, generation)
            self._ensure_readback_monitor()

    def _note_ready_generation(self, trader: Any) -> None:
        """Hot path of a trading-ready write (lock held).

        The day and account cannot change within one session generation, so
        the full session state is read only when the generation is new.
        """
        try:
            generation = trader.connection_generation
        except Exception:
            return
        scope = self._ready_scope
        if scope is not None and scope[0] is trader and scope[1] == generation:
            return
        self._note_trading_ready(trader)

    def _readback_candidate(self, trader: Any) -> int | None:
        """Generation whose settlement readback may run now, else None (lock held).

        Only the same-day re-login qualifies: logged in, not trading-ready,
        only this session's readback missing, and this provider already saw
        the same account trading-ready on the same trading day.  A new or
        never-verified trading day and another account are left to the
        explicit SDK settlement step (R-3); any other not-ready state is left
        to the native gate, unchanged.
        """
        state = trader.get_session_state()
        if not isinstance(state, dict):
            return None
        if state.get("trading_ready") is True:
            self._note_trading_ready(trader, state)
            return None
        day = _text(state.get("trading_day"))
        account = _text(state.get("account_fingerprint"))
        generation = _int_or_none(state.get("connection_generation"))
        if (
            state.get("read_only_ready") is not True
            or state.get("settlement_state") not in _READBACK_SETTLEMENT_STATES
            or generation is None
            or not day
            or not account
            or self._settled_day != (day, account)
        ):
            return None
        return generation

    def _enter_readback_scope(self, trader: Any, generation: int) -> None:
        """Start a fresh attempt cycle for a new (trader, generation) (lock held)."""
        scope = self._readback_scope
        if scope is None or scope[0] is not trader or scope[1] != generation:
            self._readback_scope = (trader, generation)
            self._readback_attempts = 0
            self._readback_failures = 0
            self._readback_last_at = None
            self._readback_next_at = 0.0

    def _run_settlement_readback(self, trader: Any, should_stop: Any = None) -> str | None:
        """Run one bounded, read-only readback (lock held); None when ready.

        Settlement is never confirmed here (an explicit SDK step, D62-20/29).
        A failure schedules the next background attempt on the backoff and
        returns a fixed, value-free detail.
        """
        self._readback_attempts += 1
        try:
            if should_stop is None:
                result = trader.verify_settlement_confirmation(timeout=_get_readback_timeout())
            else:
                result = trader.verify_settlement_confirmation(
                    timeout=_get_readback_timeout(), should_stop=should_stop
                )
        except Exception:
            result = None
        try:
            ready = trader.is_trading_ready is True
        except Exception:
            ready = False
        now = _get_monotonic()()
        self._readback_last_at = now
        if ready:
            self._readback_failures = 0
            self._readback_next_at = 0.0
            self._note_trading_ready(trader)
            return None
        step = min(self._readback_failures, len(_READBACK_BACKOFF) - 1)
        self._readback_failures += 1
        self._readback_next_at = now + _READBACK_BACKOFF[step]
        if getattr(result, "completion_origin", None) in _READBACK_NOT_SENT_ORIGINS:
            return "settlement_readback_not_sent"
        if (
            getattr(result, "complete", False) is True
            and getattr(result, "timed_out", False) is not True
            and getattr(result, "error_code", None) in (None, 0)
        ):
            return "settlement_readback_unconfirmed"
        return "settlement_readback_incomplete"

    def _settlement_readback_for_write(self, trader: Any) -> bool:
        """Write-path fallback of the same-day settlement readback (lock held).

        Every CTP login resets readiness until the session reads back the
        trading day's settlement confirmation.  The background monitor
        normally restores it before the next write; a background readback in
        flight holds ``_lock``, so a write waits for it (bounded by the
        readback timeout) and then re-checks here without a second query.

        Trading-ready: go (no session-state read).  Same-day re-login and no
        attempt ended within the cooldown: one inline readback.  Otherwise
        refuse locally with ``ctp_direct_settlement_unverified`` /
        ``settlement_readback_pending``; at the per-generation cap with
        ``settlement_readback_not_repeated``.  Returns True when a readback
        ran (the caller re-reads the session); any other not-ready state is
        left to the native gate, unchanged.
        """
        try:
            ready = trader.is_trading_ready is True
        except Exception:
            ready = False
        if ready:
            self._note_ready_generation(trader)
            return False
        generation = self._readback_candidate(trader)
        if generation is None:
            return False
        self._enter_readback_scope(trader, generation)
        if self._readback_attempts >= _get_max_readbacks():
            raise DirectWriteError(
                "ctp_direct_settlement_unverified", "settlement_readback_not_repeated"
            )
        last = self._readback_last_at
        if last is not None and _get_monotonic()() - last < _READBACK_WRITE_COOLDOWN:
            raise DirectWriteError(
                "ctp_direct_settlement_unverified", "settlement_readback_pending"
            )
        detail = self._run_settlement_readback(trader)
        if detail is None:
            return True
        raise DirectWriteError("ctp_direct_settlement_unverified", detail)

    def _ensure_readback_monitor(self) -> None:
        """Start the provider's monitor thread unless running or closed."""
        if not self._background_settlement_readback:
            return
        with self._monitor_lock:
            if self._monitor_closed or self._monitor_thread is not None:
                return
            stop = threading.Event()
            thread = threading.Thread(
                target=_settlement_readback_monitor,
                args=(weakref.ref(self), stop),
                name=_READBACK_MONITOR_THREAD_NAME,
                daemon=True,
            )
            self._monitor_thread = thread
            self._monitor_stop = stop
            thread.start()

    def _readback_monitor_exited(self, thread: threading.Thread) -> None:
        with self._monitor_lock:
            if self._monitor_thread is thread:
                self._monitor_thread = None
                self._monitor_stop = None

    def _readback_monitor_tick(self, stop: threading.Event) -> bool:
        """One monitor step; False ends the thread.

        Reads only in-memory readiness (never connects, never confirms).  The
        readback runs under ``_lock`` so writes and the explicit settlement
        steps are serialised with it; the lock is only tried for one interval
        so ``close`` is never held up by a long write.
        """
        trader = self._feed.trader_client
        if trader is None:
            return False  # the feed released its session
        try:
            if trader.is_trading_ready is True:
                return True
        except Exception:
            return True
        if not self._lock.acquire(timeout=_READBACK_MONITOR_INTERVAL):
            return True  # a write or settlement step holds the lock
        try:
            if stop.is_set():
                return False
            if self._feed.trader_client is not trader:
                return True
            generation = self._readback_candidate(trader)
            if generation is None:
                return True
            self._enter_readback_scope(trader, generation)
            if (
                self._readback_attempts >= _get_max_readbacks()
                or _get_monotonic()() < self._readback_next_at
            ):
                return True
            self._run_settlement_readback(trader, stop.is_set)
            return True
        finally:
            self._lock.release()

    def settlement_status(self) -> SettlementStatus:
        if os.getpid() != self._settlement_owner_pid:
            return SettlementStatus.UNKNOWN
        self._check_settlement_thread()
        observation = self.observe_settlement()
        return SettlementStatus.UNKNOWN if observation is None else observation.status

    def _observe_gateway_settlement(self) -> SettlementObservation | None:
        """Read a gateway observation without holding the provider over I/O."""
        from bt_api_ctp.ctp.client import TraderClient

        with self._lock:
            if self._gateway_settlement_inflight is not None:
                return None
            self._settlement_ticket = None
            try:
                trader = self._trader()
                if type(trader) is not TraderClient or self._feed.trader_client is not trader:
                    return None
                before = trader.get_session_state()
                if not isinstance(before, dict) or before.get("read_only_ready") is not True:
                    return None
                token = object()
                self._gateway_settlement_inflight = token
            except Exception:
                return None

        try:
            status, evidence = TraderClient._read_direct_settlement_status(
                trader, timeout=_GATEWAY_SETTLEMENT_READBACK_TIMEOUT, _include_evidence=True
            )
            after = trader.get_session_state()
            with self._lock:
                identity_fields = (
                    "connection_generation",
                    "account_fingerprint",
                    "trading_day",
                    "front_id",
                    "session_id",
                )
                if (
                    self._gateway_settlement_inflight is not token
                    or self._owner_closing
                    or self._owner_closed
                    or self._feed.trader_client is not trader
                    or not isinstance(after, dict)
                    or after.get("read_only_ready") is not True
                    or any(before.get(name) != after.get(name) for name in identity_fields)
                    or status not in ("confirmed", "unconfirmed")
                    or evidence is None
                ):
                    return None
                if (
                    status == "confirmed"
                    and after.get("trading_ready") is True
                    and after.get("settlement_readback_verified") is True
                    and after.get("settlement_proof_source") == "confirmation_query"
                    and after.get("settlement_proof_query_request_id") is not None
                    and after.get("settlement_connection_generation")
                    == after.get("connection_generation")
                    and after.get("settlement_account_fingerprint")
                    == after.get("account_fingerprint")
                    and after.get("settlement_trading_day") == after.get("trading_day")
                ):
                    self._note_trading_ready(trader)
                elif status != "unconfirmed":
                    return None
                binding, result, api, spi, epoch = evidence
                source = result.query_source
                if source is None or source.trusted_expires_monotonic is None:
                    return None
                observation = SettlementObservation(
                    exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
                    account_binding=binding.account_fingerprint,
                    trading_day=binding.trading_day,
                    session_generation=binding.connection_generation,
                    status=SettlementStatus.CONFIRMED
                    if status == "confirmed"
                    else SettlementStatus.UNCONFIRMED,
                    observation_id=uuid4().hex,
                )
                self._settlement_ticket = _SettlementObservationTicket(
                    observation,
                    observation.status,
                    observation.observation_id,
                    trader,
                    binding,
                    result,
                    api,
                    spi,
                    epoch,
                    os.getpid(),
                    min(source.trusted_expires_monotonic, time.monotonic() + 30.0),
                )
                if not self.validate_settlement_observation(observation):
                    self._settlement_ticket = None
                    return None
                return observation
        except Exception:
            return None
        finally:
            with self._lock:
                if self._gateway_settlement_inflight is token:
                    self._gateway_settlement_inflight = None

    def observe_settlement(self) -> SettlementObservation | None:
        """Return only this provider's latest source-bound settlement observation."""
        if os.getpid() != self._settlement_owner_pid:
            return None
        self._check_settlement_thread()
        if self._owner_thread_only and not self._allow_implicit_connect:
            return self._observe_gateway_settlement()
        from bt_api_ctp.ctp.client import TraderClient

        with self._lock:
            self._settlement_ticket = None
            try:
                trader = self._trader()
                if type(trader) is not TraderClient or self._feed.trader_client is not trader:
                    return None
                before = trader.get_session_state()
                if not isinstance(before, dict) or before.get("read_only_ready") is not True:
                    return None
                identity_fields = (
                    "connection_generation",
                    "account_fingerprint",
                    "trading_day",
                    "front_id",
                    "session_id",
                )
                status, evidence = TraderClient._read_direct_settlement_status(
                    trader, timeout=_get_readback_timeout(), _include_evidence=True
                )
                after = trader.get_session_state()
                if (
                    self._feed.trader_client is not trader
                    or not isinstance(after, dict)
                    or after.get("read_only_ready") is not True
                    or any(before.get(name) != after.get(name) for name in identity_fields)
                    or status not in ("confirmed", "unconfirmed")
                    or evidence is None
                ):
                    return None
                if (
                    status == "confirmed"
                    and after.get("trading_ready") is True
                    and after.get("settlement_readback_verified") is True
                    and after.get("settlement_proof_source") == "confirmation_query"
                    and after.get("settlement_proof_query_request_id") is not None
                    and after.get("settlement_connection_generation")
                    == after.get("connection_generation")
                    and after.get("settlement_account_fingerprint")
                    == after.get("account_fingerprint")
                    and after.get("settlement_trading_day") == after.get("trading_day")
                ):
                    self._note_trading_ready(trader)
                elif status != "unconfirmed":
                    return None
                binding, result, api, spi, epoch = evidence
                source = result.query_source
                if source is None or source.trusted_expires_monotonic is None:
                    return None
                observation = SettlementObservation(
                    exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
                    account_binding=binding.account_fingerprint,
                    trading_day=binding.trading_day,
                    session_generation=binding.connection_generation,
                    status=SettlementStatus.CONFIRMED
                    if status == "confirmed"
                    else SettlementStatus.UNCONFIRMED,
                    observation_id=uuid4().hex,
                )
                self._settlement_ticket = _SettlementObservationTicket(
                    observation,
                    observation.status,
                    observation.observation_id,
                    trader,
                    binding,
                    result,
                    api,
                    spi,
                    epoch,
                    os.getpid(),
                    min(source.trusted_expires_monotonic, time.monotonic() + 30.0),
                )
                if not self.validate_settlement_observation(observation):
                    self._settlement_ticket = None
                    return None
                return observation
            except Exception:
                self._settlement_ticket = None
                return None

    def validate_settlement_observation(self, observation: SettlementObservation) -> bool:
        """Recheck the exact issued object and source without provider I/O."""
        if os.getpid() != self._settlement_owner_pid:
            return False
        self._check_settlement_thread()
        from bt_api_ctp.registered_sim_session import validate_query_session
        from bt_api_ctp.store_account_session import _valid_settlement_result

        with self._lock:
            ticket = self._settlement_ticket
            if (
                type(observation) is not SettlementObservation
                or ticket is None
                or ticket.observation is not observation
                or ticket.consumed
                or observation.exchange_name != CTP_DIRECT_WRITE_EXCHANGE
                or observation.account_binding != ticket.binding.account_fingerprint
                or observation.trading_day != ticket.binding.trading_day
                or observation.session_generation != ticket.binding.connection_generation
                or observation.status is not ticket.status
                or observation.observation_id != ticket.observation_id
                or ticket.pid != os.getpid()
                or time.monotonic() >= ticket.expires_at
                or self._feed.trader_client is not ticket.trader
            ):
                return False
            try:
                trader = ticket.trader
                with trader._query_state_lock:
                    return bool(
                        trader._api is ticket.api
                        and trader._spi is ticket.spi
                        and trader._session_native_api is ticket.api
                        and trader._settlement_observation_epoch == ticket.epoch
                        and trader.auto_settlement_confirm is False
                        and validate_query_session(
                            trader, ticket.binding, now_monotonic=time.monotonic()
                        )
                        and _valid_settlement_result(ticket.result, ticket.binding)
                    )
            except Exception:
                return False

    def confirm_settlement(
        self, grant: WriteGrant, verifier: WriteGrantVerifier, *, observation: SettlementObservation
    ) -> SettlementStatus:
        if os.getpid() != self._settlement_owner_pid:
            raise DirectWriteError("ctp_settlement_observation_invalid")
        self._check_settlement_thread()
        if self._owner_thread_only and not self._allow_implicit_connect:
            return self._confirm_gateway_settlement(grant, verifier, observation)
        from bt_api_ctp.ctp import client as ctp_client

        with self._lock:
            binding = getattr(grant, "settlement_binding", None)
            if (
                type(observation) is not SettlementObservation
                or type(binding) is not SettlementWriteBinding
                or binding.observation is not observation
                or observation.status is not SettlementStatus.UNCONFIRMED
                or type(binding.marker_id) is not str
                or not binding.marker_id
                or binding.marker_id != binding.marker_id.strip()
                or len(binding.marker_id) > 256
                or getattr(grant, "exchange_name", None) != CTP_DIRECT_WRITE_EXCHANGE
                or getattr(grant, "operation", None) is not WriteOperation.SETTLEMENT_CONFIRM
                or getattr(grant, "session_generation", None) != observation.session_generation
                or not self.validate_settlement_observation(observation)
            ):
                raise DirectWriteError("ctp_settlement_observation_invalid")
            trader = self._trader()
            if self._settlement_ticket is None or trader is not self._settlement_ticket.trader:
                raise DirectWriteError("ctp_settlement_observation_invalid")
            session = self._session_fields(trader)
            verifier.consume(
                grant,
                exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
                operation=WriteOperation.SETTLEMENT_CONFIRM,
                session_generation=session["connection_generation"],
                settlement_binding=binding,
            )

            owner_thread = threading.get_ident()
            owner_pid = os.getpid()
            marker_id = binding.marker_id

            def check() -> None:
                # confirm_settlement holds provider._lock in this owner thread.
                # Reject other threads before any provider lock acquisition.
                if os.getpid() != owner_pid or threading.get_ident() != owner_thread:
                    raise ctp_client.CtpExecutionGateError("ctp_settlement_observation_invalid")
                if (
                    getattr(grant, "settlement_binding", None) is not binding
                    or binding.observation is not observation
                    or binding.marker_id != marker_id
                    or getattr(grant, "exchange_name", None) != CTP_DIRECT_WRITE_EXCHANGE
                    or getattr(grant, "operation", None) is not WriteOperation.SETTLEMENT_CONFIRM
                    or getattr(grant, "session_generation", None) != observation.session_generation
                ):
                    raise ctp_client.CtpExecutionGateError("ctp_settlement_observation_invalid")
                if not self.validate_settlement_observation(observation):
                    raise ctp_client.CtpExecutionGateError("ctp_settlement_observation_invalid")

            def consume() -> None:
                check()
                assert self._settlement_ticket is not None
                self._settlement_ticket.consumed = True

            try:
                check()
                capability = self._admitted_capability(trader)
                state = trader.get_execution_gate_state()
                if isinstance(state, dict) and state.get("armed") is True:
                    trader.disarm_execution_gate(capability, "ctp_direct_settlement")
                ready = trader.confirm_settlement_for_sdk_admission(
                    capability, observation_check=check, observation_consume=consume, timeout=15.0
                )
            except ctp_client.CtpExecutionGateError as exc:
                raise DirectWriteError(
                    getattr(exc, "code", None) or "ctp_direct_settlement_failed", str(exc)
                ) from None
            if ready and self._feed.trader_client is trader:
                self._note_trading_ready(trader)
                return SettlementStatus.CONFIRMED
            return SettlementStatus.UNKNOWN

    def _confirm_gateway_settlement(
        self, grant: WriteGrant, verifier: WriteGrantVerifier, observation: SettlementObservation
    ) -> SettlementStatus:
        """Gateway decision A: confirm without holding the provider over native I/O.

        The Gateway owner has already persisted the daily attempt marker and
        made its final owner-thread claim (the attempt is in flight). Here the
        exact observation ticket and grant are validated and consumed under the
        provider lock; the lock is released before the native confirmation and
        its server readback, which may block. An in-flight token excludes
        concurrent settlement observation or confirmation meanwhile. The
        trader still rechecks the exact observation under its own state lock
        immediately before the native request. Only a readback proving this
        account and trading day confirmed returns CONFIRMED.
        """
        from bt_api_ctp.ctp import client as ctp_client

        with self._lock:
            binding = getattr(grant, "settlement_binding", None)
            if (
                self._gateway_settlement_inflight is not None
                or self._owner_closing
                or self._owner_closed
                or type(observation) is not SettlementObservation
                or type(binding) is not SettlementWriteBinding
                or binding.observation is not observation
                or observation.status is not SettlementStatus.UNCONFIRMED
                or type(binding.marker_id) is not str
                or not binding.marker_id
                or binding.marker_id != binding.marker_id.strip()
                or len(binding.marker_id) > 256
                or getattr(grant, "exchange_name", None) != CTP_DIRECT_WRITE_EXCHANGE
                or getattr(grant, "operation", None) is not WriteOperation.SETTLEMENT_CONFIRM
                or getattr(grant, "session_generation", None) != observation.session_generation
                or not self.validate_settlement_observation(observation)
            ):
                raise DirectWriteError("ctp_settlement_observation_invalid")
            trader = self._trader()
            if self._settlement_ticket is None or trader is not self._settlement_ticket.trader:
                raise DirectWriteError("ctp_settlement_observation_invalid")
            session = self._session_fields(trader)
            verifier.consume(
                grant,
                exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
                operation=WriteOperation.SETTLEMENT_CONFIRM,
                session_generation=session["connection_generation"],
                settlement_binding=binding,
            )
            capability = self._admitted_capability(trader)
            state = trader.get_execution_gate_state()
            if isinstance(state, dict) and state.get("armed") is True:
                trader.disarm_execution_gate(capability, "ctp_direct_settlement")
            token = object()
            self._gateway_settlement_inflight = token

        owner_thread = threading.get_ident()
        owner_pid = os.getpid()
        marker_id = binding.marker_id
        ticket = self._settlement_ticket
        from bt_api_ctp.registered_sim_session import validate_query_session
        from bt_api_ctp.store_account_session import _valid_settlement_result

        def check() -> None:
            # The trader calls this under its state lock. Never take the
            # provider lock here: the readback monitor orders provider ->
            # trader state, so this recheck reads the pinned ticket instead.
            if os.getpid() != owner_pid or threading.get_ident() != owner_thread:
                raise ctp_client.CtpExecutionGateError("ctp_settlement_observation_invalid")
            if (
                getattr(grant, "settlement_binding", None) is not binding
                or binding.observation is not observation
                or binding.marker_id != marker_id
                or self._gateway_settlement_inflight is not token
                or self._owner_closing
                or self._owner_closed
                or self._settlement_ticket is not ticket
                or ticket.consumed
                or ticket.observation is not observation
                or ticket.pid != os.getpid()
                or time.monotonic() >= ticket.expires_at
                or self._feed.trader_client is not ticket.trader
            ):
                raise ctp_client.CtpExecutionGateError("ctp_settlement_observation_invalid")
            native = ticket.trader
            with native._query_state_lock:
                if not (
                    native._api is ticket.api
                    and native._spi is ticket.spi
                    and native._session_native_api is ticket.api
                    and native._settlement_observation_epoch == ticket.epoch
                    and native.auto_settlement_confirm is False
                    and validate_query_session(
                        native, ticket.binding, now_monotonic=time.monotonic()
                    )
                    and _valid_settlement_result(ticket.result, ticket.binding)
                ):
                    raise ctp_client.CtpExecutionGateError("ctp_settlement_observation_invalid")

        def consume() -> None:
            check()
            ticket.consumed = True

        try:
            check()
            ready = trader.confirm_settlement_for_sdk_admission(
                capability, observation_check=check, observation_consume=consume, timeout=15.0
            )
        except ctp_client.CtpExecutionGateError as exc:
            raise DirectWriteError(
                getattr(exc, "code", None) or "ctp_direct_settlement_failed", str(exc)
            ) from None
        finally:
            with self._lock:
                if self._gateway_settlement_inflight is token:
                    self._gateway_settlement_inflight = None
        with self._lock:
            if ready and self._feed.trader_client is trader and not self._owner_closing:
                self._note_trading_ready(trader)
                return SettlementStatus.CONFIRMED
        return SettlementStatus.UNKNOWN

    def _on_native_return(self, kind: str, payload: dict[str, Any]) -> None:
        with self._events_lock:
            self._sequence += 1
            sequence = self._sequence
        try:
            event = project_ctp_execution_event(kind, payload, sequence=sequence)
        except Exception as exc:
            # A return that cannot be projected is lost like an overflowed one.
            self._note_dropped("projection_failed", kind, type(exc).__name__)
            return
        if event is None:
            return
        overflow = False
        with self._events_lock:
            if len(self._events) >= _get_max_events():
                self._events.popleft()
                self._dropped_events += 1
                overflow = True
            self._events.append(event)
        if overflow:
            self._note_dropped("queue_overflow", kind, None, counted=True)

    def _note_dropped(
        self, cause: str, kind: str, error: str | None, *, counted: bool = False
    ) -> None:
        """Count one lost return (unless ``counted``) and log at most once per interval.

        The line names only the cause, the return kind and the exception type:
        never the native payload or its message (account fields).
        """
        now = _get_monotonic()()
        with self._events_lock:
            if not counted:
                self._dropped_events += 1
            total = self._dropped_events
            last = self._dropped_logged_at
            if last is not None and now - last < _DROPPED_LOG_INTERVAL:
                return
            self._dropped_logged_at = now
        _logger.warning(
            "ctp direct returns dropped: cause=%s kind=%s error=%s total=%d",
            cause,
            kind if type(kind) is str and kind in _RETURN_KINDS else "other",
            error or "-",
            total,
        )

    def drain_execution_events(self, max_events: int) -> tuple[DirectExecutionEvent, ...]:
        self._check_access()
        limit = max(1, int(max_events))
        out: list[DirectExecutionEvent] = []
        with self._events_lock:
            while self._events and len(out) < limit:
                out.append(self._events.popleft())
        return tuple(out)

    def _instrument_catalog(self) -> Any:
        cache = self._catalog_cache
        if cache is None:
            from bt_api_ctp.instrument_catalog_cache import default_instrument_catalog_cache

            cache = self._catalog_cache = default_instrument_catalog_cache()
        return cache

    def instrument_catalog_counters(self) -> dict[str, int]:
        """Catalog cache counters (process-wide cache) plus this provider's queries."""
        self._check_access()

        counters = dict(self._instrument_catalog().counters())
        with self._catalog_lock:
            counters["provider_native_queries"] = self.catalog_queries
        return counters

    def warm_instrument_catalog(self) -> Any:
        """Build (or load) the current trading day's instrument catalog.

        The one full native query per scope and CTP trading day (D62-11b/11c)
        runs only here, never inside an order: it can take minutes on a slow
        front and holds the session's only query slot meanwhile (I62-12a).
        Call it when the session has no other queries to make, e.g. before
        trading starts; other processes then reuse the published file.
        Returns the cache's ``CatalogReady`` or raises
        ``InstrumentCatalogNotReady``.
        """
        self._check_access()
        trader = self._trader()
        self._session_fields(trader)
        from bt_api_ctp.instrument_catalog_cache import CtpFeedCatalogSource

        ready = self._instrument_catalog().ensure_ready(CtpFeedCatalogSource(self._feed))
        with self._catalog_lock:
            self.catalog_queries += ready.native_queries
            self.last_catalog_error = None
        return ready

    def resolve_exchange_id(self, symbol: str) -> str | None:
        """Venue (``ExchangeID``) of ``symbol`` for an order (latency-bound).

        Uses the current trading day's catalog when it is already in memory
        or published by any process (missing instruments are then queried on
        demand and added, D62-11b/11c), otherwise the single-instrument query.
        It never starts the full catalog query (see
        :meth:`warm_instrument_catalog`).  Returns ``None`` when no unique
        venue is proven.  Catalog entries are reference data only, not quote,
        position or permission evidence.
        """
        self._check_access()
        if not symbol:
            return None
        trader = self._trader()
        self._session_fields(trader)  # a complete session is still required
        from bt_api_ctp.instrument_catalog_cache import (
            CtpFeedCatalogSource,
            InstrumentCatalogNotReady,
        )

        try:
            lookup = self._instrument_catalog().lookup(
                CtpFeedCatalogSource(self._feed), symbol, build=False
            )
        except InstrumentCatalogNotReady as exc:
            code = exc.code
        except Exception:
            code = "ctp_catalog_unavailable"
        else:
            with self._catalog_lock:
                self.catalog_queries += lookup.native_queries
                self.last_catalog_error = None
            return lookup.venue
        with self._catalog_lock:
            self.last_catalog_error = code
        return self._resolve_exchange_id_uncached(symbol)

    def _resolve_exchange_id_uncached(self, symbol: str) -> str | None:
        """Single-instrument native query used when the catalog is not ready."""
        try:
            result = self._feed.query_instruments_result(instrument_id=symbol, timeout=10)
        except Exception:
            return None
        with self._catalog_lock:
            self.catalog_queries += 1
        if getattr(result, "complete", False) is not True:
            return None
        venues = {
            _text(_row_value(row, "ExchangeID"))
            for row in result.records
            if _text(_row_value(row, "InstrumentID")) == symbol
        }
        venues.discard("")
        return next(iter(venues)) if len(venues) == 1 else None

    def account_facts(
        self,
        *,
        positions: bool = True,
        active_orders: bool = True,
        trades: bool = False,
        balance: bool = True,
        all_orders: bool = False,
        timeout: float = 5.0,
        symbols: Any = None,
    ) -> DirectAccountFacts:
        """Query positions, working orders, today's trades and funds once.

        Each section is complete only when the native query completed without
        error for the current session.  The session (connection generation,
        trading day, native client) is read again after the last query; if it
        changed, every section is ``None`` with the blocker
        ``session_changed_during_query``.  Rows are projected verbatim;
        nothing is attributed to a strategy here.
        """
        self._check_access()
        blockers: list[str] = []
        trader = self._trader()
        session = self._session_fields(trader)
        observed = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        def _complete(result: Any, name: str) -> bool:
            blocker = _query_blocker(result, name, session["connection_generation"])
            if blocker is not None:
                blockers.append(blocker)
            return blocker is None

        position_facts: tuple[DirectPositionFact, ...] | None = None
        if positions:
            # Unfiltered whole-account read: the only position result that may
            # prove the whole account flat (D62-11a).
            result = self._feed.query_positions_result(timeout=timeout)
            if _complete(result, "positions"):
                position_facts, anomalies = _project_position_rows(result.records)
                if anomalies:
                    # A row that may hold a position but cannot be projected
                    # leaves the whole-account read unable to prove anything
                    # (in particular not a flat account for a first init).
                    blockers.extend(f"positions_{name}" for name in anomalies)
                    position_facts = None
        order_facts: tuple[DirectExecutionEvent, ...] | None = None
        every_order: tuple[DirectExecutionEvent, ...] | None = None
        if active_orders or all_orders:
            result = self._feed.query_orders_result(timeout=timeout)
            if _complete(result, "orders"):
                working, everything = [], []
                # Both sections are complete until a row proves otherwise
                # (CTP-Q01-03).  A row that cannot be projected, or whose
                # CTP status is not one of the eight known values, may be an
                # active order; it must never be skipped as "not active".
                active_complete = True
                all_complete = True
                for index, row in enumerate(result.records):
                    event = project_ctp_execution_event(
                        "order", _row_mapping(row), sequence=index + 1
                    )
                    status = _text(_row_value(row, "OrderStatus"))
                    status_known = status in _KNOWN_ORDER_STATUS
                    if event is None:
                        if not _text(_row_value(row, "InstrumentID")):
                            blockers.append("orders_order_row_instrument_missing")
                        else:
                            blockers.append("orders_order_row_unprojectable")
                        all_complete = False
                        active_complete = False
                        continue
                    everything.append(event)
                    if not status_known:
                        blockers.append("orders_order_row_status_unknown")
                        # The row projects, so the all-orders list stays
                        # complete, but "no active orders" cannot be claimed.
                        active_complete = False
                    if status in _ACTIVE_ORDER_STATUS:
                        working.append(event)
                if active_orders:
                    order_facts = tuple(working) if active_complete else None
                if all_orders:
                    every_order = tuple(everything) if all_complete else None
        trade_facts: tuple[DirectExecutionEvent, ...] | None = None
        if trades:
            result = self._feed.query_trades_result(timeout=timeout)
            if _complete(result, "trades"):
                projected = []
                for index, row in enumerate(result.records):
                    event = project_ctp_execution_event(
                        "trade", _row_mapping(row), sequence=index + 1
                    )
                    if event is not None:
                        projected.append(event)
                trade_facts = tuple(projected)
        balance_fact: DirectBalanceFact | None = None
        if balance:
            result = self._feed.query_account_result(timeout=timeout)
            if _complete(result, "account") and result.records:
                row = result.records[0]
                frozen = sum(
                    _float_or_none(_row_value(row, name)) or 0.0
                    for name in ("FrozenMargin", "FrozenCash", "FrozenCommission")
                )
                balance_fact = DirectBalanceFact(
                    currency=_text(_row_value(row, "CurrencyID")) or "CNY",
                    balance=_float_or_none(_row_value(row, "Balance")),
                    available=_float_or_none(_row_value(row, "Available")),
                    margin=_float_or_none(_row_value(row, "CurrMargin")),
                    frozen=frozen,
                    close_profit=_float_or_none(_row_value(row, "CloseProfit")),
                    position_profit=_float_or_none(_row_value(row, "PositionProfit")),
                    commission=_float_or_none(_row_value(row, "Commission")),
                )
            elif "account_query_incomplete" not in blockers:
                blockers.append("account_query_empty")
        try:
            after = self._session_fields(trader)
        except DirectWriteError:
            after = None
        if after != session or self._feed.trader_client is not trader:
            # A reconnect, trading-day change or new native client while the
            # queries ran: the sections may come from two sessions, so none of
            # them is a fact of one session.
            blockers.append("session_changed_during_query")
            position_facts = order_facts = every_order = trade_facts = None
            balance_fact = None
        return DirectAccountFacts(
            exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
            trading_day=session.get("trading_day"),
            session_generation=session.get("connection_generation"),
            observed_at_utc=observed,
            positions=position_facts,
            active_orders=order_facts,
            trades=trade_facts,
            balance=balance_fact,
            complete=not blockers,
            blockers=tuple(blockers),
            orders=every_order,
        )

    def instrument_positions(
        self,
        symbol: str,
        exchange_id: str | None = None,
        *,
        timeout: float = 5.0,
    ) -> InstrumentPositionFacts:
        """Positions of one instrument through the natively filtered query.

        The ``InstrumentID`` (and ``ExchangeID`` when given) filter is passed to
        ``ReqQryInvestorPosition``.  Rows of other instruments or venues that a
        venue returns anyway are dropped and reported, never used.  The result
        has instrument scope only: an empty complete result does not prove the
        account (or any other instrument) flat; use :meth:`account_facts` for
        whole-account evidence (D62-11a).
        """
        self._check_access()
        if not _valid_instrument_filter(symbol):
            raise DirectWriteError("ctp_instrument_positions_symbol_invalid")
        venue: str | None = None
        if exchange_id not in (None, ""):
            if not _valid_exchange_filter(exchange_id):
                raise DirectWriteError("ctp_instrument_positions_exchange_invalid")
            venue = exchange_id
        trader = self._trader()
        session = self._session_fields(trader)
        observed = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        blockers: list[str] = []
        verified: bool | None = None
        dropped = 0
        dropped_names: set[str] = set()
        facts: tuple[DirectPositionFact, ...] | None = None
        try:
            result = self._feed.query_positions_result(
                timeout=timeout, instrument_id=symbol, exchange_id=venue or ""
            )
        except Exception as exc:
            result = None
            blockers.append(f"positions_query_failed[{type(exc).__name__}]")
        if result is not None:
            blocker = _query_blocker(result, "positions", session["connection_generation"])
            if blocker is not None:
                blockers.append(blocker)
            else:
                verified, evidence_blocker = _native_filter_evidence(result, symbol, venue)
                if evidence_blocker is not None:
                    blockers.append(evidence_blocker)
                kept = []
                for row in result.records:
                    row_symbol = _text(_row_value(row, "InstrumentID"))
                    row_venue = _text(_row_value(row, "ExchangeID"))
                    if not row_symbol:
                        # A row without an instrument cannot be attributed to
                        # another instrument either: if it carries a quantity
                        # (or an unreadable one) it may be the target's
                        # position and must block (CTP-Q01-02) instead of being
                        # dropped as foreign.  A readable zero cannot hide a
                        # position and is skipped.
                        quantity = _float_or_none(_row_value(row, "Position"))
                        if quantity is None or quantity != 0:
                            blockers.append("position_row_instrument_missing")
                        continue
                    if row_symbol != symbol:
                        dropped += 1
                        dropped_names.add(row_symbol)
                        continue
                    if venue is not None and row_venue != venue:
                        if not row_venue:
                            # Cannot tell whether this row is the requested
                            # instrument: never drop (or count) it silently.
                            blockers.append("positions_row_venue_missing")
                            continue
                        dropped += 1
                        dropped_names.add(f"{row_venue}.{row_symbol}")
                        continue
                    kept.append(row)
                projected, anomalies = _project_position_rows(kept)
                blockers.extend(anomalies)
                if not blockers:
                    facts = projected
        try:
            after = self._session_fields(trader)
        except DirectWriteError:
            after = None
        if after is None or (
            after["connection_generation"] != session["connection_generation"]
            or after["trading_day"] != session["trading_day"]
        ):
            blockers.append("positions_session_changed")
            facts = None
        unique_blockers = tuple(dict.fromkeys(blockers))
        return InstrumentPositionFacts(
            exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
            symbol=symbol,
            venue=venue,
            trading_day=session.get("trading_day"),
            session_generation=session.get("connection_generation"),
            observed_at_utc=observed,
            positions=facts if not unique_blockers else None,
            complete=not unique_blockers,
            blockers=unique_blockers,
            filter_ignored=dropped > 0,
            dropped_rows=dropped,
            dropped_instruments=tuple(sorted(dropped_names))[:_MAX_DROPPED_INSTRUMENTS_REPORTED],
            native_filter_verified=verified,
        )

    def trading_permission_facts(
        self,
        symbols: Any,
        *,
        exchange_ids: Mapping[str, Any] | None = None,
        include_rates: bool = True,
        timeout: float = 5.0,
        max_duration: float | None = None,
    ) -> TradingPermissionFacts:
        """Trading-permission inputs of ``symbols`` in the current session (D62-25).

        Native queries, all read-only and filtered (never the full catalog):
        ``ReqQryInvestor`` once; ``ReqQryInstrument`` per instrument
        (``InstrumentID``); ``ReqQryTradingCode`` per distinct exchange
        (``ExchangeID``); with ``include_rates`` also
        ``ReqQryInstrumentCommissionRate`` and ``ReqQryInstrumentMarginRate``
        (speculation) per instrument.  ``exchange_ids`` maps a symbol to the
        exchange its orders are sent to; otherwise the instrument row's
        exchange is used.  ``max_duration`` bounds the whole read: queries not
        started before it are skipped and their facts stay unknown.

        The result is never a permission proof (``proves_permission`` is
        False).  A missing, failed or stale query leaves its facts unknown; a
        session change while reading makes every fact unknown.
        """
        self._check_access()
        names = _permission_symbols(symbols)
        venues_given = _permission_venues(exchange_ids, names)
        if type(include_rates) is not bool:
            raise DirectWriteError("ctp_trading_permissions_option_invalid")
        deadline: float | None = None
        if max_duration is not None:
            limit = _float_or_none(max_duration)
            if type(max_duration) is bool or limit is None or limit <= 0:
                raise DirectWriteError("ctp_trading_permissions_option_invalid")
            deadline = time.monotonic() + limit
        trader = self._trader()
        session = self._session_fields(trader)
        generation = session["connection_generation"]
        observed = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        blockers: list[str] = []
        queries = 0
        feed = self._feed

        def run(name: str, call: Any) -> Any:
            nonlocal queries
            if deadline is not None and time.monotonic() >= deadline:
                blockers.append("permissions_deadline_exceeded")
                return None
            queries += 1
            try:
                result = call()
            except Exception as exc:
                blockers.append(f"{name}_query_failed[{type(exc).__name__}]")
                return None
            blocker = _query_blocker(result, name, generation)
            if blocker is not None:
                blockers.append(blocker)
                return None
            return result

        investor = permission_projection.investor_fact(
            run("investor", lambda: feed.query_investor_result(timeout=timeout))
        )
        instruments: dict[str, tuple[bool, Any]] = {}
        for symbol in names:
            result = run(
                "instrument",
                lambda s=symbol: feed.query_instruments_result(instrument_id=s, timeout=timeout),
            )
            instruments[symbol] = (
                result is not None,
                permission_projection.instrument_fact(result, symbol, venues_given.get(symbol)),
            )
        order_venue = {
            symbol: venues_given.get(symbol) or instruments[symbol][1][1] for symbol in names
        }
        codes = {
            venue: run(
                "trading_code",
                lambda v=venue: feed.query_trading_codes_result(exchange_id=v, timeout=timeout),
            )
            for venue in sorted({venue for venue in order_venue.values() if venue})
        }
        rates: dict[str, tuple[Any, Any]] = {}
        if include_rates:
            for symbol in names:
                venue = order_venue[symbol] or ""
                commission = run(
                    "commission_rate",
                    lambda s=symbol, v=venue: feed.query_instrument_commission_rate_result(
                        s, exchange_id=v, timeout=timeout
                    ),
                )
                margin = run(
                    "margin_rate",
                    lambda s=symbol, v=venue: feed.query_instrument_margin_rate_result(
                        s, exchange_id=v, timeout=timeout
                    ),
                )
                rates[symbol] = (commission, margin)
        entries = []
        for symbol in names:
            completed, (instrument, _row_venue, product) = instruments[symbol]
            venue = order_venue[symbol]
            code, kinds, code_blocker = permission_projection.trading_code_fact(
                codes.get(venue) if venue else None, venue, venue_query_complete=completed
            )
            if code_blocker is not None:
                blockers.append(code_blocker)
            facts = [investor, instrument, code]
            if include_rates:
                commission, margin = rates[symbol]
                facts.append(
                    permission_projection.rate_fact(
                        "commission_rate", commission, symbol, venue, product
                    )
                )
                facts.append(
                    permission_projection.rate_fact("margin_rate", margin, symbol, venue, product)
                )
            entries.append(
                InstrumentPermissionFacts(
                    symbol=symbol, venue=venue, facts=tuple(facts), trading_code_kinds=kinds
                )
            )
        try:
            after = self._session_fields(trader)
        except DirectWriteError:
            after = None
        consistent = after == session and self._feed.trader_client is trader
        if not consistent:
            # Facts read across a reconnect or trading-day change prove
            # nothing about the current session: every fact becomes unknown.
            blockers.append("permissions_session_changed")
            entries = [
                InstrumentPermissionFacts(
                    symbol=entry.symbol,
                    venue=entry.venue,
                    facts=tuple(
                        PermissionFact(fact.name, PERMISSION_UNKNOWN, "session_changed", False)
                        for fact in entry.facts
                    ),
                )
                for entry in entries
            ]
        return TradingPermissionFacts(
            exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
            trading_day=session.get("trading_day"),
            session_generation=generation,
            observed_at_utc=observed,
            instruments=tuple(entries),
            session_consistent=consistent,
            blockers=tuple(dict.fromkeys(blockers)),
            native_queries=queries,
        )


def _settlement_readback_monitor(provider_ref: Any, stop: threading.Event) -> None:
    """Background readback loop of one provider.

    Holds no strong reference to the provider while waiting, so the thread
    also ends when the provider is collected; ``close`` and a released feed
    session end it too.  It never runs on a CTP SPI callback thread.
    """
    current = threading.current_thread()
    try:
        while not stop.wait(_get_readback_interval()):
            provider = provider_ref()
            if provider is None:
                return
            try:
                keep = provider._readback_monitor_tick(stop)
            except Exception:
                _logger.debug("ctp direct settlement readback monitor step failed")
                keep = True
            del provider
            if not keep:
                return
    finally:
        provider = provider_ref()
        if provider is not None:
            provider._readback_monitor_exited(current)
