"""Provider-neutral ServiceMarket adapter for native CTP quote-v2 ticks.

This module adapts the existing :class:`CtpMarketStream` callback to the
``MarketProvider`` port consumed by the service-v2 Gateway Market Hub.  It
does not import or route through the retired CTP gateway adapter.  A trusted
operator supplies a lazy ``stream_factory`` that closes over the configured
CTP session; the provider owns one instrument subscription and its bounded
callback queue.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import weakref
from collections.abc import Callable

from bt_api_base.market_protocol import (
    MarketProviderEvent,
    MarketSourceDescriptor,
    MarketSubscriptionKey,
)

# CTP-Q02-04: the immutable-snapshot signatures moved to
# ``bt_api_ctp._market_recovery_checks``; the same objects (and the member
# bound) are bound here under the old names.  The recovery state machine,
# owner thread and handle custody remain in this module.
from bt_api_ctp._market_recovery_checks import (
    _MAX_RECOVERY_SNAPSHOT_MEMBERS as _MAX_RECOVERY_SNAPSHOT_MEMBERS,
)
from bt_api_ctp._market_recovery_checks import (
    _md_identity_signature as _md_identity_signature,
)
from bt_api_ctp._market_recovery_checks import (
    _recovery_member_signature as _recovery_member_signature,
)
from bt_api_ctp._market_recovery_checks import (
    _recovery_scope_signature as _recovery_scope_signature,
)
from bt_api_ctp.ctp.client import CtpNativeStopReceipt
from bt_api_ctp.feeds.live_ctp_feed import (
    ConnectionState,
    CtpMarketStream,
    CtpMarketStreamSubscriptionError,
    CtpQuoteClockSourceScope,
)
from bt_api_ctp.market_key_contract import CtpMarketKeyError, validate_ctp_market_key
from bt_api_ctp.market_tick_projection import project_ctp_market_tick as project_ctp_market_tick

from .market_provider_models import (
    _INACTIVE_HANDLE,
    BoundedCtpQuoteV2Queue,
    CtpQuoteV2MarketHandle,
    CtpQuoteV2MarketProviderError,
    CtpRecoveryMemberSnapshot,
    _CtpQuoteV2Fanout,
    _HandleState,
    _PendingNativeStopReceipt,
    _PendingStreamCleanup,
    _project_native_tick,
    _quote_topic,
    _SourceRecovery,
    _valid_ref,
    _valid_timeout,
)
from .market_provider_models import (
    _InactiveHandle as _InactiveHandle,
)
from .market_provider_models import (
    _RecoveryMemberIssuance as _RecoveryMemberIssuance,
)
from .market_provider_models import (
    _source_recovery_retry_delay as _source_recovery_retry_delay,
)
from .market_provider_models import (
    _SourceRecoveryContractError as _SourceRecoveryContractError,
)
from .market_provider_models import (
    _SourceRecoveryRetryableError as _SourceRecoveryRetryableError,
)
from .market_provider_recovery import _CtpQuoteV2RecoveryMixin

DEFAULT_CTP_QUOTE_QUEUE_CAPACITY = 1_024
MAX_CTP_QUOTE_QUEUE_CAPACITY = 65_536
MAX_CTP_PROVIDER_POLL_LIMIT = 256
# Symbols released by their last consumer while other symbols keep the shared
# MD session alive stay natively subscribed ("parked"), so that a consumer that
# comes back can be served on the same session (see ``_park_symbol``).
DEFAULT_CTP_PARKED_SYMBOLS = 128
MAX_CTP_PARKED_SYMBOLS = 1_024
MAX_CTP_QUOTE_EVENT_BYTES = 256 * 1024
MAX_CTP_CONNECT_TIMEOUT_SECONDS = 300.0
MAX_CTP_STOP_TIMEOUT_SECONDS = 30.0
_RECOVERY_MEMBER_SNAPSHOT_SEAL = object()

_logger = logging.getLogger(__name__)

# Recovery states in which the client being replaced has a confirmed stop and
# no recovery worker runs, so a channel can be released and the provider
# closed.  The attempt deadline bounds only the native stop and start; once a
# replacement was started ("connecting") the provider waits for the client's
# own reconnect and re-login (a front can stay closed for hours between
# sessions).  "retry_wait": a failed attempt's client is stopped and retained
# until the next attempt starts its replacement.
_RECOVERY_SETTLED_STATES = frozenset({"connecting", "reset_pending", "retry_wait"})

# Iteration 62, defect 25 (SimNow 7x24, 2026-11-07): one failed attempt made
# the loss of the MD source permanent.  A failed attempt that is not a
# contract violation now stops what it started and is retried after these
# delays (seconds; the last one repeats, with no attempt limit) while the
# provider stays open; consumers keep seeing "recovering" meanwhile.
_SOURCE_RECOVERY_RETRY_DELAYS_SECONDS: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0)
# Failed attempts are logged when they start a series, then at most once per
# interval with the count of those not logged in between.
_SOURCE_RECOVERY_LOG_INTERVAL_SECONDS = 60.0


class CtpQuoteV2MarketProvider(_CtpQuoteV2RecoveryMixin):
    """Adapt one native CTP quote-v2 subscription to the Gateway provider port.

    ``stream_factory`` is trusted deployment code. It must construct a fresh,
    disconnected ``CtpMarketStream`` for the exact key and queue without
    starting it or pre-registering topics. Credentials, fronts, and any
    provider-specific diagnostic metadata remain inside that closure. The
    provider registers the sole native tick topic itself, then
    waits for the existing native login callback to issue its opaque source
    scope before returning the acquired handle.

    ``source_ref`` and ``entitlement_ref`` are explicit trusted profile
    bindings. They are compared exactly with every key; the provider invents
    neither authorization value nor account identity.

    A symbol successfully unsubscribed from a live native client cannot be
    safely re-added to that same client because its callbacks carry no
    subscription token. Re-adding it requires a confirmed full provider close
    and a fresh stream; other active symbol handles remain usable meanwhile.
    If the bounded retired-symbol ledger fills, new symbols are fenced for that
    client while existing handles can still be released normally.
    """

    def __init__(
        self,
        *,
        stream_factory: Callable[[MarketSubscriptionKey, BoundedCtpQuoteV2Queue], object],
        source_ref: str,
        entitlement_ref: str,
        queue_capacity: int = DEFAULT_CTP_QUOTE_QUEUE_CAPACITY,
        connect_timeout_seconds: float = 30.0,
        stop_timeout_seconds: float = 5.0,
        max_parked_symbols: int = DEFAULT_CTP_PARKED_SYMBOLS,
        recovery_observation_capacity: int = 0,
    ) -> None:
        if (
            not callable(stream_factory)
            or not _valid_ref(source_ref)
            or not _valid_ref(entitlement_ref)
            or type(queue_capacity) is not int
            or not 1 <= queue_capacity <= MAX_CTP_QUOTE_QUEUE_CAPACITY
            or type(max_parked_symbols) is not int
            or not 0 <= max_parked_symbols <= MAX_CTP_PARKED_SYMBOLS
            or type(recovery_observation_capacity) is not int
            or not (
                recovery_observation_capacity == 0 or 2 <= recovery_observation_capacity <= 4096
            )
            or not _valid_timeout(connect_timeout_seconds, MAX_CTP_CONNECT_TIMEOUT_SECONDS)
            or not _valid_timeout(stop_timeout_seconds, MAX_CTP_STOP_TIMEOUT_SECONDS)
        ):
            raise CtpQuoteV2MarketProviderError("INVALID_CTP_MARKET_PROVIDER_CONFIG")
        self._stream_factory = stream_factory
        self._source_ref = source_ref
        self._entitlement_ref = entitlement_ref
        self._queue_capacity = queue_capacity
        self._connect_timeout_seconds = float(connect_timeout_seconds)
        self._stop_timeout_seconds = float(stop_timeout_seconds)
        self._owner_thread_id = threading.get_ident()
        self._owner_thread = threading.current_thread()
        self._owner_pid = os.getpid()
        self._close_only = False
        self._known_handles: weakref.WeakKeyDictionary[
            CtpQuoteV2MarketHandle, _HandleState | _InactiveHandle
        ] = weakref.WeakKeyDictionary()
        self._active_handles: dict[int, _HandleState] = {}
        self._handles_by_symbol: dict[str, _HandleState] = {}
        # Native symbol -> native topic of a subscription that no handle
        # consumes any more but that is kept on the current shared session.
        self._max_parked_symbols = max_parked_symbols
        self._parked_symbols: dict[str, dict[str, str]] = {}
        self._stream: CtpMarketStream | None = None
        self._fanout: _CtpQuoteV2Fanout | None = None
        self._native_client: object | None = None
        self._source_scope: CtpQuoteClockSourceScope | None = None
        self._session_environment: str | None = None
        self._pending_start_cleanup: list[_PendingStreamCleanup] = []
        # A complete receipt obtained after the stream's own bounded wait is
        # retained until a later owner operation applies it to that exact
        # stream/client generation. Incomplete and exceptional outcomes stay
        # quarantined here and never authorize a replacement stop.
        self._pending_native_stop_receipts: dict[int, _PendingNativeStopReceipt] = {}
        self._invalid_events = 0
        self._source_recovery: _SourceRecovery | None = None
        self._recovery_member_revision = 0
        self._recovery_member_snapshots: weakref.WeakKeyDictionary[
            CtpRecoveryMemberSnapshot, _RecoveryMemberIssuance
        ] = weakref.WeakKeyDictionary()
        self._recovery_observation_enabled = recovery_observation_capacity != 0
        self._recovery_observation_unavailable = False
        self._recovery_observation = None
        if self._recovery_observation_enabled:
            try:
                from bt_api_ctp.recovery_observation import RecoveryObservationBuffer

                self._recovery_observation = RecoveryObservationBuffer(
                    recovery_observation_capacity
                )
            except Exception:
                self._recovery_observation_unavailable = True
        # Throttle of the failed-attempt log lines of one recovery.
        self._recovery_retry_logged_at: float | None = None
        self._recovery_retry_suppressed = 0

    @property
    def diagnostics(self) -> dict[str, int]:
        self._check_owner()
        return {
            "pending_start_cleanup": len(self._pending_start_cleanup),
            "active_handles": len(self._active_handles),
            "active_sessions": int(self._stream is not None),
            "parked_symbols": len(self._parked_symbols),
            "source_recovery_active": int(self._source_recovery is not None),
            "invalid_events": self._invalid_events,
            "dropped_oldest": sum(
                handle.queue.dropped_oldest for handle in self._active_handles.values()
            ),
        }

    def subscribe(self, key: MarketSubscriptionKey, *, generation: str) -> CtpQuoteV2MarketHandle:
        """Acquire one key; a typed refusal says that no handle exists for it.

        Every ``CtpQuoteV2MarketProviderError`` raised here carries
        ``subscription_refused = True``: the handle is registered last on each
        path, so a refused key holds none, and whatever a failed native start
        or add left behind stays in this provider's own custody (pending start
        cleanup, or a session failed closed until its existing handles stop
        it). A caller may therefore drop the key at once instead of retaining
        an acquisition whose release it could never confirm. In the Gateway
        that retained acquisition kept the whole market plane not ready for
        every strategy (SimNow 2026-11-10).
        """
        try:
            return self._subscribe(key, generation)
        except CtpQuoteV2MarketProviderError as error:
            error.subscription_refused = True
            raise

    def _subscribe(self, key: MarketSubscriptionKey, generation: str) -> CtpQuoteV2MarketHandle:
        self._check_owner()
        self._validate_key(key)
        if type(generation) is not str or not generation or generation != generation.strip():
            raise CtpQuoteV2MarketProviderError("INVALID_CTP_MARKET_KEY")
        if self._source_recovery is not None:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_RECOVERY_IN_PROGRESS")
        self._retry_pending_start_cleanup()
        symbol = key.instrument.native_symbol
        existing = self._handles_by_symbol.get(symbol)
        if existing is not None:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_SESSION_KEY_MISMATCH")
        if self._stream is None:
            return self._start_shared_stream(key, generation)
        if symbol in self._parked_symbols:
            return self._resume_parked_symbol(key, generation)
        return self._subscribe_existing_stream(key, generation)

    def unsubscribe(self, handle: object) -> bool:
        self._check_owner()
        handle = self._state_for_handle(handle)
        if handle is None:
            return False
        if not handle.active:
            return True
        recovery = self._source_recovery
        if recovery is not None:
            # While the native stop or start is in flight the recovery owns
            # the clients.  Afterwards (waiting for the replacement's login,
            # for a new consumer epoch, or failed) a channel can be released:
            # the last one closes the session, another one leaves the
            # recovery's symbol set.
            if not self._recovery_old_stop_settled(recovery):
                return False
            if len(self._active_handles) <= 1:
                return self.close()
            return self._unsubscribe_during_recovery(handle, recovery)
        if len(self._active_handles) > 1:
            if self._park_symbol(handle):
                return True
            symbol = handle.key.instrument.native_symbol
            try:
                handle.stream.unsubscribe_topics([{"topic": "tick", "symbol": symbol}])
            except CtpMarketStreamSubscriptionError as exc:
                if exc.code == "CTP_MD_RETIRED_SUBSCRIPTION_LIMIT":
                    raise CtpQuoteV2MarketProviderError("CTP_MARKET_RETIRED_SYMBOL_LIMIT") from None
                return False
            except Exception:
                return False
            fanout = self._fanout
            if fanout is None or not fanout.unregister(
                handle.key.instrument.native_symbol, handle.queue
            ):
                return False
            self._remove_handle(handle)
            return True

        stopped, native_stop_confirmed = self._stop_stream(
            handle.stream,
            self._native_client or getattr(handle.stream, "_md_client", None),
            False,
        )
        if not stopped:
            return False
        self._remove_handle(handle)
        self._reset_active_stream()
        return native_stop_confirmed

    def close(self) -> bool:
        """Stop the exact shared native session before discarding ownership.

        A full owner close is the recovery boundary for retired-symbol
        tombstones and bypasses per-symbol unsubscribe limits. On an
        unconfirmed native stop, every handle and the stream remain retained
        for a later owner-thread retry.
        """

        self._check_owner(allow_closing=True)
        self._recovery_member_revision += 1
        self._observe_recovery("invalidate", "CLOSED", self._source_recovery)
        stream = self._stream
        recovery = self._source_recovery
        recovery_stop_confirmed = False
        if recovery is not None:
            if not self._settle_recovery_for_close(recovery):
                # Until the exact old stop has completed and no recovery worker
                # remains in flight, recovery retains ownership of its client
                # and API.
                return False
            recovery_stop_confirmed = True
        if stream is not None:
            current_client = getattr(stream, "_md_client", None)
            retained_client = self._native_client
            if current_client is not None:
                native_client = current_client
                native_stop_confirmed = False
            elif (
                recovery is not None
                and retained_client is not None
                and retained_client is not recovery.old_client
            ):
                # A replacement client may have failed readiness. Close that
                # exact client normally while retaining the old confirmed stop.
                native_client = retained_client
                native_stop_confirmed = False
            elif recovery is not None:
                native_client = recovery.old_client
                native_stop_confirmed = recovery_stop_confirmed
            else:
                native_client = retained_client or current_client
                native_stop_confirmed = False
            if (
                recovery is not None
                and recovery_stop_confirmed
                and native_client is recovery.old_client
                and current_client is None
                and stream.state is ConnectionState.ERROR
            ):
                normalize_failed_reconnect = getattr(
                    stream,
                    "normalize_quote_v2_reconnect_construction_failure",
                    None,
                )
                if (
                    not callable(normalize_failed_reconnect)
                    or normalize_failed_reconnect(
                        recovery.old_client,
                        recovery.stop_receipt,
                    )
                    is not True
                ):
                    return False
            stopped, _native_stop_confirmed = self._stop_stream(
                stream, native_client, native_stop_confirmed
            )
            if not stopped:
                return False
            for handle in tuple(self._active_handles.values()):
                self._remove_handle(handle)
            self._active_handles.clear()
            self._handles_by_symbol.clear()
            self._reset_active_stream()
        try:
            self._retry_pending_start_cleanup()
        except CtpQuoteV2MarketProviderError:
            return False
        return not self._active_handles and not self._pending_start_cleanup and self._stream is None

    def poll(self, handle: object, *, limit: int) -> tuple[MarketProviderEvent, ...]:
        self._check_owner()
        if type(limit) is not int or not 1 <= limit <= MAX_CTP_PROVIDER_POLL_LIMIT:
            raise CtpQuoteV2MarketProviderError("INVALID_CTP_MARKET_PROVIDER_CONFIG")
        handle = self._state_for_handle(handle)
        if handle is None or not handle.active:
            return ()
        if not self._retained_source_ready(handle):
            return ()
        raw_items, loss_before_first = handle.queue.drain_marking_loss(limit)
        events: list[MarketProviderEvent] = []
        for index, item in enumerate(raw_items):
            try:
                events.append(
                    _project_native_tick(
                        item, handle, local_message_loss=loss_before_first and index == 0
                    )
                )
            except Exception:
                self._invalid_events += 1
                raise CtpQuoteV2MarketProviderError("CTP_MARKET_EVENT_INVALID") from None
        for event in events:
            fields = (
                "provider_sequence",
                "provider_subscription_epoch",
                "event_time_provenance",
                "trading_date",
                "provider_connection_generation",
                "provider_event_time_utc",
                "received_at_utc",
                "received_monotonic_ns",
            )
            handle.clock_events.append(
                (weakref.ref(handle.source_scope), {name: event.data.get(name) for name in fields})
            )
        return tuple(events)

    def retained_events_ready(self, handle: object) -> bool:
        """Check the current source without draining or acknowledging queued events.

        This is an owner-thread observation; the source may change after it
        returns and it does not make any later network delivery atomic.
        """
        self._check_owner()
        state = self._state_for_handle(handle)
        if state is None or not state.active:
            return False
        return self._retained_source_ready(state)

    def _retained_source_ready(self, handle: _HandleState) -> bool:
        stream = handle.stream
        if self._source_recovery is not None:
            self._drive_source_recovery()
            return False
        if stream.quote_v2_service_recovery_required:
            self._begin_source_recovery(stream)
            if self._source_recovery is not None:
                self._drive_source_recovery()
            return False
        if stream.quote_v2_service_fail_closed:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_SOURCE_SCOPE_CHANGED")
        current_scope = self._current_source_scope(stream)
        if current_scope is None:
            return False
        if current_scope is not handle.source_scope:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_SOURCE_SCOPE_CHANGED")
        if (
            stream.is_quote_v2_service_symbol_ready(handle.key.instrument.native_symbol) is not True
            or handle.source_epoch_reset_pending
        ):
            return False
        return True

    def describe_source(
        self,
        handle: object,
        *,
        key: MarketSubscriptionKey,
        generation: str,
        stream_id: str,
        epoch: str,
    ) -> MarketSourceDescriptor | None:
        self._check_owner()
        handle = self._state_for_handle(handle)
        if (
            handle is None
            or not handle.active
            or handle.key != key
            or handle.generation != generation
            or type(stream_id) is not str
            or stream_id != key.stream_id
            or type(epoch) is not str
            or not epoch
        ):
            return None
        if self._source_recovery is not None or handle.source_epoch_reset_pending:
            return None
        scope = self._current_source_scope(handle.stream)
        if scope is None or scope is not handle.source_scope:
            return None
        if handle.stream.is_quote_v2_service_symbol_ready(key.instrument.native_symbol) is not True:
            return None
        try:
            descriptor = MarketSourceDescriptor(
                key=key,
                stream_id=stream_id,
                epoch=epoch,
                provider=key.instrument.provider,
                source=scope.source,
                connection_generation=scope.connection_generation,
                clock_domain_id=scope.clock_domain_id,
                clock_source_session_id=scope.clock_source_session_id,
                clock_source=scope.clock_source,
            )
            handle.last_hub_epoch = epoch
            return descriptor
        except Exception:
            return None

    def source_epoch_reset_required(self, handle: object) -> bool:
        """Typed optional Gateway hook for a confirmed provider source restart."""

        self._check_owner()
        handle = self._state_for_handle(handle)
        if handle is None or not handle.active:
            return False
        recovery = self._source_recovery
        return bool(
            recovery is not None
            and recovery.state == "reset_pending"
            and handle.source_scope is recovery.new_scope
            and handle.source_epoch_reset_pending is True
            and self._current_source_scope(handle.stream) is recovery.new_scope
        )

    def source_recovery_state(self, handle: object) -> str | None:
        """``"recovering"`` or ``"failed"`` while this handle's lost source is replaced.

        Typed optional hook for a direct consumer (iteration 62, D62-38 point 7:
        DELAYED during a disconnect or a recovery).  From a confirmed source loss
        until the replacement session is described the handle delivers nothing,
        so a consumer must not keep reporting the channel as live meanwhile.
        ``None`` when no recovery is in progress, and once the replacement awaits
        its new consumer epoch (see :meth:`source_epoch_reset_required`).
        A failed attempt that is not a contract violation is retried with a
        bounded backoff while the provider is open (iteration 62, defect 25),
        so this stays ``"recovering"`` through every retry; ``"failed"`` is
        reserved for a contract violation and is final until the close.
        Owner-thread only; never raises for a foreign or inactive handle.
        """

        self._check_owner()
        handle = self._state_for_handle(handle)
        if handle is None or not handle.active:
            return None
        recovery = self._source_recovery
        if recovery is None or recovery.state == "reset_pending":
            return None
        return "failed" if recovery.state == "failed" else "recovering"

    def maintain(self) -> None:
        """Drive a pending source recovery without draining any handle queue.

        Owner-thread only.  A direct consumer that holds a channel back until
        it takes a new epoch still needs the recovery to progress (stop the
        lost session, start and await its replacement); ``poll`` would drain
        that channel's queue.
        """

        self._check_owner()
        if self._source_recovery is not None:
            self._drive_source_recovery()
            return
        stream = self._stream
        if stream is not None and stream.quote_v2_service_recovery_required:
            self._begin_source_recovery(stream)
            if self._source_recovery is not None:
                self._drive_source_recovery()

    def acknowledge_source_epoch_reset(self, handle: object, *, epoch: str) -> bool:
        """Accept only the Hub epoch bound to this exact current handle."""

        self._check_owner()
        handle = self._state_for_handle(handle)
        if handle is None or not handle.active or type(epoch) is not str or not epoch:
            return False
        recovery = self._source_recovery
        with handle.stream._md_callback_lock:
            valid = bool(
                recovery is not None
                and self._recovery_completion_members_ready(recovery)
                and handle.stream is recovery.stream
                and handle.source_epoch_reset_pending is True
                and (handle.last_hub_epoch is None or epoch != handle.last_hub_epoch)
            )
            if valid:
                handle.source_epoch_reset_pending = False
                handle.source_epoch_reset_epoch = epoch
                handle.last_hub_epoch = epoch
                self._complete_source_recovery_if_acknowledged(recovery)
                return True
        if recovery is not None and recovery.state == "reset_pending":
            self._fail_source_recovery(reason="epoch_acknowledgement_invalid")
        return False

    def _recovery_completion_members_ready(self, recovery: _SourceRecovery) -> bool:
        """Validate the current member set while holding the native callback lock."""

        stream = recovery.stream
        scope = recovery.new_scope
        handles = tuple(self._active_handles.values())
        symbols = self._session_symbols()
        return bool(
            self._source_recovery is recovery
            and recovery.state == "reset_pending"
            and self._stream is stream
            and scope is not None
            and handles
            and self._current_source_scope(stream) is scope
            and stream._md_client is recovery.reconnected_client
            and symbols == recovery.symbols
            and set(stream._quote_v2_subscription_metadata) == set(symbols)
            and stream._quote_v2_service_required_symbols == set(symbols)
            and len(self._handles_by_symbol) == len(handles)
            and all(
                handle.active
                and handle.public_handle is not None
                and self._active_handles.get(id(handle.public_handle)) is handle
                and self._known_handles.get(handle.public_handle) is handle
                and self._handles_by_symbol.get(handle.key.instrument.native_symbol) is handle
                and handle.stream is stream
                and handle.source_scope is scope
                for handle in handles
            )
            and self._valid_reconnected_scope(recovery, scope)
        )

    def _complete_source_recovery_if_acknowledged(self, recovery: _SourceRecovery) -> None:
        """Commit the checked remaining set under the native callback lock."""

        if all(
            active.source_epoch_reset_pending is False
            and type(active.source_epoch_reset_epoch) is str
            and bool(active.source_epoch_reset_epoch)
            for active in self._active_handles.values()
        ):
            self._observe_recovery("complete", recovery, tuple(self._active_handles.values()))
            self._source_scope = recovery.new_scope
            self._native_client = recovery.stream._md_client
            self._source_recovery = None

    def _start_shared_stream(
        self, key: MarketSubscriptionKey, generation: str
    ) -> CtpQuoteV2MarketHandle:
        fanout = _CtpQuoteV2Fanout()
        callback_queue = BoundedCtpQuoteV2Queue(self._queue_capacity)
        symbol = key.instrument.native_symbol
        try:
            stream = self._stream_factory(key, fanout)
        except Exception:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_STREAM_FACTORY_FAILED") from None
        if type(stream) is not CtpMarketStream:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_STREAM_INVALID")
        if (
            stream.state is not ConnectionState.DISCONNECTED
            or bool(getattr(stream, "_running", False))
            or getattr(stream, "_md_client", None) is not None
            or bool(getattr(stream, "_quote_v2_subscription_metadata", {}))
        ):
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_STREAM_NOT_FRESH")
        fanout.register(symbol, callback_queue)
        native_client: object | None = None
        native_stop_confirmed = False
        try:
            stream.subscribe_topics([_quote_topic(key)])
            if stream.enable_quote_v2_service_readiness() is not True:
                raise CtpQuoteV2MarketProviderError("CTP_MARKET_AUTH_FAILED")
            subscribed = getattr(stream, "_quote_v2_subscription_metadata", {})
            if type(subscribed) is not dict or set(subscribed) != {symbol}:
                raise CtpQuoteV2MarketProviderError("CTP_MARKET_SUBSCRIBE_FAILED")
            stream.start()
            scope = self._await_authenticated_scope(stream)
            if scope is None:
                if stream.state is ConnectionState.ERROR:
                    raise CtpQuoteV2MarketProviderError("CTP_MARKET_AUTH_FAILED")
                raise CtpQuoteV2MarketProviderError("CTP_MARKET_AUTH_TIMEOUT")
            native_client = getattr(stream, "_md_client", None)
            if native_client is None:
                raise CtpQuoteV2MarketProviderError("CTP_MARKET_AUTH_FAILED")
        except BaseException as start_error:
            if native_client is None:
                native_client = getattr(stream, "_md_client", None)
            try:
                stopped, native_stop_confirmed = self._stop_stream(
                    stream, native_client, native_stop_confirmed
                )
            except BaseException:
                # Startup may have crossed the native worker boundary before
                # an interrupt.  Cleanup can itself be interrupted; keep the
                # exact stream/client in custody and preserve the original
                # startup exception for the caller.
                stopped = False
                native_stop_confirmed = False
            if not stopped:
                self._pending_start_cleanup.append(
                    _PendingStreamCleanup(stream, native_client, native_stop_confirmed)
                )
            if isinstance(start_error, CtpQuoteV2MarketProviderError):
                raise
            if isinstance(start_error, Exception):
                raise CtpQuoteV2MarketProviderError("CTP_MARKET_START_FAILED") from None
            raise

        self._stream = stream
        self._fanout = fanout
        self._native_client = native_client
        self._source_scope = scope
        self._session_environment = key.instrument.environment
        return self._register_handle(key, generation, callback_queue, stream, scope)

    def _subscribe_existing_stream(
        self, key: MarketSubscriptionKey, generation: str
    ) -> CtpQuoteV2MarketHandle:
        stream = self._stream
        fanout = self._fanout
        scope = self._source_scope
        if key.instrument.environment != self._session_environment:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_SESSION_KEY_MISMATCH")
        if stream is None or fanout is None:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_SOURCE_SCOPE_CHANGED")
        symbol = key.instrument.native_symbol
        retired = getattr(stream, "_retired_quote_v2_subscriptions", {})
        if type(retired) is dict and symbol in retired:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_FRESH_STREAM_REQUIRED")
        if scope is None or self._current_source_scope(stream) is not scope:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_SOURCE_SCOPE_CHANGED")
        subscribed = getattr(stream, "_quote_v2_subscription_metadata", {})
        if type(subscribed) is not dict or set(subscribed) != self._session_symbols():
            stream._fail_closed_quote_v2_subscription()
            self._source_scope = None
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_SUBSCRIBE_FAILED")
        callback_queue = BoundedCtpQuoteV2Queue(self._queue_capacity)
        fanout.register(symbol, callback_queue)
        ambiguous_symbols = {symbol}
        try:
            # A new instrument joins the existing native MD generation. Keep
            # queued rows for active symbols: the Hub may already have
            # published them to per-key replay journals, and this operation
            # neither changes their source session nor relabels their epoch.
            stream.subscribe_topics([_quote_topic(key)])
            subscribed = getattr(stream, "_quote_v2_subscription_metadata", {})
            expected = set(self._session_symbols()) | {symbol}
            if type(subscribed) is not dict or set(subscribed) != expected:
                if type(subscribed) is dict:
                    ambiguous_symbols.update(expected.symmetric_difference(subscribed))
                raise CtpQuoteV2MarketProviderError("CTP_MARKET_SUBSCRIBE_FAILED")
            # Like the first key (``_start_shared_stream`` waits for the
            # authenticated scope), an added key is acquired only after the
            # venue acknowledged it, so its source can be described at once:
            # the Gateway Hub describes it in the same subscribe call.  A real
            # front acknowledges asynchronously (SimNow, 2026-11-06: the second
            # key of a Gateway pair failed MARKET_SOURCE_DESCRIPTOR_UNAVAILABLE).
            # A missing or rejected acknowledgement leaves the native add
            # ambiguous and fails the shared session closed below.
            if not self._await_symbol_ready(stream, symbol):
                raise CtpQuoteV2MarketProviderError("CTP_MARKET_SUBSCRIBE_UNACKNOWLEDGED")
        except CtpMarketStreamSubscriptionError as exc:
            # This typed stream exception denotes a pre-mutation rejection.
            # Remove only the tentative target; preserve active handle queues
            # and the current source scope for every code in this family.
            callback_queue.clear()
            fanout.unregister(symbol, callback_queue)
            if exc.code == "CTP_MD_RESUBSCRIBE_REQUIRES_FRESH_STREAM":
                raise CtpQuoteV2MarketProviderError("CTP_MARKET_FRESH_STREAM_REQUIRED") from None
            if exc.code == "CTP_MD_RETIRED_SUBSCRIPTION_LIMIT":
                raise CtpQuoteV2MarketProviderError("CTP_MARKET_RETIRED_SYMBOL_LIMIT") from None
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_SUBSCRIBE_FAILED") from None
        except Exception as exc:
            # The native add may have partially succeeded even if stream
            # metadata or the API response did not. Retain that uncertainty
            # on the stream, revoke all source descriptors, and keep existing
            # handles solely as cleanup authorities for stopping the session.
            stream._fail_closed_quote_v2_subscription(tuple(ambiguous_symbols))
            self._source_scope = None
            callback_queue.clear()
            for active in self._active_handles.values():
                active.queue.clear()
            fanout.unregister(symbol, callback_queue)
            if isinstance(exc, CtpQuoteV2MarketProviderError):
                raise
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_SUBSCRIBE_FAILED") from None
        return self._register_handle(key, generation, callback_queue, stream, scope)

    def _session_symbols(self) -> frozenset[str]:
        """Every symbol the shared native session carries: consumed and parked."""
        return frozenset(self._handles_by_symbol) | frozenset(self._parked_symbols)

    def _park_symbol(self, handle: _HandleState) -> bool:
        """Release a handle but keep its native subscription on the shared session.

        CTP quote callbacks carry no subscription token, so a symbol that was
        natively unsubscribed cannot be added again on the same MD client
        (``CTP_MARKET_FRESH_STREAM_REQUIRED``). In a Gateway that rule made one
        strategy's restart impossible while another strategy kept the session
        alive (SimNow 2026-11-10: the second subscribe of rb2701 was refused
        while SA701 stayed subscribed). A parked symbol is never unsubscribed:
        its ticks are dropped at the fan-out until a consumer returns, and a
        tick delivered after that is a current tick of an uninterrupted
        subscription. Parked symbols do not keep the session alive: releasing
        the last consumed symbol stops it. Past ``max_parked_symbols`` (or with
        0) the symbol is natively unsubscribed and retired as before.
        """
        symbol = handle.key.instrument.native_symbol
        fanout = self._fanout
        if (
            len(self._parked_symbols) >= self._max_parked_symbols
            or fanout is None
            or handle.stream is not self._stream
            or symbol in self._parked_symbols
        ):
            return False
        if not fanout.unregister(symbol, handle.queue):
            return False
        self._parked_symbols[symbol] = _quote_topic(handle.key)
        self._remove_handle(handle)
        return True

    def _resume_parked_symbol(
        self, key: MarketSubscriptionKey, generation: str
    ) -> CtpQuoteV2MarketHandle:
        """Serve a parked symbol again; no native request is made."""
        stream = self._stream
        fanout = self._fanout
        scope = self._source_scope
        symbol = key.instrument.native_symbol
        if key.instrument.environment != self._session_environment:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_SESSION_KEY_MISMATCH")
        if stream is None or fanout is None:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_SOURCE_SCOPE_CHANGED")
        if self._parked_symbols.get(symbol) != _quote_topic(key):
            # Another native topic under the same symbol is another subscription.
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_FRESH_STREAM_REQUIRED")
        if scope is None or self._current_source_scope(stream) is not scope:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_SOURCE_SCOPE_CHANGED")
        subscribed = getattr(stream, "_quote_v2_subscription_metadata", {})
        if type(subscribed) is not dict or set(subscribed) != self._session_symbols():
            stream._fail_closed_quote_v2_subscription()
            self._source_scope = None
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_SUBSCRIBE_FAILED")
        try:
            acknowledged = stream.is_quote_v2_service_symbol_ready(symbol) is True
        except Exception:
            acknowledged = False
        if not acknowledged:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_SUBSCRIBE_UNACKNOWLEDGED")
        callback_queue = BoundedCtpQuoteV2Queue(self._queue_capacity)
        fanout.register(symbol, callback_queue)
        del self._parked_symbols[symbol]
        return self._register_handle(key, generation, callback_queue, stream, scope)

    def _register_handle(
        self,
        key: MarketSubscriptionKey,
        generation: str,
        callback_queue: BoundedCtpQuoteV2Queue,
        stream: CtpMarketStream,
        scope: CtpQuoteClockSourceScope,
    ) -> CtpQuoteV2MarketHandle:
        self._recovery_member_revision += 1
        handle = CtpQuoteV2MarketHandle(key=key, generation=generation)
        state = _HandleState(key, generation, handle, callback_queue, stream, scope)
        self._known_handles[handle] = state
        self._active_handles[id(handle)] = state
        self._handles_by_symbol[key.instrument.native_symbol] = state
        return handle

    def _state_for_handle(self, handle: object) -> _HandleState | _InactiveHandle | None:
        if type(handle) is not CtpQuoteV2MarketHandle:
            return None
        state = self._known_handles.get(handle)
        if state is not None and state.active:
            if (
                state.public_handle is not handle
                or self._active_handles.get(id(handle)) is not state
            ):
                return None
        return state

    def _remove_handle(self, handle: _HandleState) -> None:
        self._recovery_member_revision += 1
        self._observe_recovery("invalidate", "MEMBERS_CHANGED", self._source_recovery)
        handle.active = False
        handle.queue.clear()
        handle.clock_events.clear()
        public_handle = handle.public_handle
        self._active_handles.pop(id(public_handle), None)
        if public_handle is not None:
            self._known_handles[public_handle] = _INACTIVE_HANDLE
        handle.public_handle = None
        self._handles_by_symbol.pop(handle.key.instrument.native_symbol, None)

    def _reset_active_stream(self) -> None:
        self._recovery_member_revision += 1
        self._observe_recovery("invalidate", "CLOSED", self._source_recovery)
        self._stream = None
        self._parked_symbols.clear()
        self._fanout = None
        self._native_client = None
        self._source_scope = None
        self._session_environment = None
        self._source_recovery = None

    @staticmethod
    def _current_source_scope(stream: CtpMarketStream) -> CtpQuoteClockSourceScope | None:
        try:
            scope = stream.get_quote_v2_service_ready_scope()
        except Exception:
            return None
        if type(scope) is not CtpQuoteClockSourceScope:
            return None
        return scope

    def _validate_key(self, key: object) -> None:
        try:
            validate_ctp_market_key(
                key, source_ref=self._source_ref, entitlement_ref=self._entitlement_ref
            )
        except CtpMarketKeyError as error:
            raise CtpQuoteV2MarketProviderError(error.code) from None

    def _await_authenticated_scope(self, stream: CtpMarketStream) -> object | None:
        deadline = time.monotonic() + self._connect_timeout_seconds
        while True:
            try:
                scope = stream.get_quote_v2_service_ready_scope()
            except Exception:
                scope = None
            if scope is not None:
                return scope
            if stream.quote_v2_service_fail_closed or stream.quote_v2_service_recovery_required:
                return None
            if stream.state is ConnectionState.ERROR:
                return None
            thread = getattr(stream, "_thread", None)
            if thread is not None and not thread.is_alive():
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(0.05, remaining))

    def _await_symbol_ready(self, stream: CtpMarketStream, symbol: str) -> bool:
        """Wait (bounded) until the venue acknowledged an added symbol."""
        deadline = time.monotonic() + self._connect_timeout_seconds
        while True:
            try:
                if stream.is_quote_v2_service_symbol_ready(symbol) is True:
                    return True
            except Exception:
                return False
            if stream.quote_v2_service_fail_closed or stream.quote_v2_service_recovery_required:
                return False
            if stream.state is ConnectionState.ERROR:
                return False
            thread = getattr(stream, "_thread", None)
            if thread is not None and not thread.is_alive():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.02, remaining))

    @staticmethod
    def _complete_native_stop_receipt(receipt: object, expected_generation: int | None) -> bool:
        return bool(
            type(receipt) is CtpNativeStopReceipt
            and type(expected_generation) is int
            and type(receipt.connection_generation) is int
            and receipt.connection_generation == expected_generation
            and receipt.complete is True
            and receipt.native_released is True
            and receipt.thread_alive is False
            and receipt.timed_out is False
            and type(receipt.join_required) is bool
            and (not receipt.join_required or receipt.join_completed is True)
        )

    def _stop_stream(
        self,
        stream: CtpMarketStream,
        native_client: object | None,
        native_stop_confirmed: bool,
    ) -> tuple[bool, bool]:
        current_client = getattr(stream, "_md_client", None)
        pending = self._pending_native_stop_receipts.get(id(stream))
        if pending is not None:
            if (
                pending.stream is not stream
                or pending.client is None
                or (native_client is not None and native_client is not pending.client)
            ):
                return False, False
            try:
                client_generation = getattr(pending.client, "connection_generation", None)
            except Exception:
                return False, False
            if (
                type(pending.generation) is not int
                or type(client_generation) is not int
                or client_generation != pending.generation
            ):
                return False, False
            if not pending.finalized:
                if getattr(
                    stream, "_md_client", None
                ) is not pending.client or not self._complete_native_stop_receipt(
                    pending.receipt, pending.generation
                ):
                    return False, False
                finalize = getattr(stream, "finalize_quote_v2_confirmed_stop", None)
                if not callable(finalize):
                    return False, False
                try:
                    finalized = finalize(
                        pending.client,
                        pending.receipt,
                        expected_generation=pending.generation,
                    )
                except Exception:
                    return False, False
                if finalized is not True:
                    return False, False
                pending = _PendingNativeStopReceipt(
                    stream,
                    pending.client,
                    pending.generation,
                    pending.receipt,
                    True,
                )
                self._pending_native_stop_receipts[id(stream)] = pending
            elif (
                getattr(stream, "_md_client", None) is not None
                or stream.state is not ConnectionState.DISCONNECTED
            ):
                return False, False
            native_client = pending.client
            native_stop_confirmed = True
        elif current_client is not None and current_client is not native_client:
            native_client = current_client
            native_stop_confirmed = False

        if pending is None and not native_stop_confirmed:
            client_before_stop = getattr(stream, "_md_client", None)
            if client_before_stop is not None:
                native_client = client_before_stop
            try:
                stream.stop()
            except Exception:
                current_client = getattr(stream, "_md_client", None)
                if current_client is not None:
                    native_client = current_client
                attempt_client = getattr(stream, "_quote_v2_stop_attempt_client", None)
                attempt_generation = getattr(stream, "_quote_v2_stop_attempt_generation", None)
                attempt_receipt = getattr(stream, "_quote_v2_stop_attempt_receipt", None)
                try:
                    current_generation = getattr(attempt_client, "connection_generation", None)
                except Exception:
                    current_generation = None
                exact_attempt = bool(
                    native_client is not None
                    and attempt_client is native_client
                    and type(attempt_generation) is int
                    and type(current_generation) is int
                    and current_generation == attempt_generation
                    and type(attempt_receipt) is CtpNativeStopReceipt
                    and type(attempt_receipt.connection_generation) is int
                    and attempt_receipt.connection_generation == attempt_generation
                )
                if native_client is not None:
                    # Quarantine before any follow-up receipt observation. If
                    # it raises or is incomplete, later closes never replay
                    # this native stop attempt.
                    pending = _PendingNativeStopReceipt(
                        stream,
                        native_client,
                        attempt_generation if exact_attempt else None,
                        attempt_receipt if exact_attempt else None,
                        False,
                    )
                    self._pending_native_stop_receipts[id(stream)] = pending
                incomplete_exact_attempt = bool(
                    exact_attempt
                    and not self._complete_native_stop_receipt(attempt_receipt, attempt_generation)
                )
                if not incomplete_exact_attempt:
                    return False, False
                stop_and_wait = getattr(native_client, "stop_and_wait", None)
                if not callable(stop_and_wait):
                    return False, False
                try:
                    receipt = stop_and_wait(timeout=self._stop_timeout_seconds)
                except Exception:
                    return False, False
                try:
                    generation_after_observation = getattr(
                        native_client, "connection_generation", None
                    )
                except Exception:
                    generation_after_observation = None
                pending = _PendingNativeStopReceipt(
                    stream,
                    native_client,
                    attempt_generation
                    if type(generation_after_observation) is int
                    and generation_after_observation == attempt_generation
                    else None,
                    receipt if type(receipt) is CtpNativeStopReceipt else None,
                    False,
                )
                self._pending_native_stop_receipts[id(stream)] = pending
                # A complete follow-up receipt is applied locally on the next
                # owner close. This keeps this call's retained ownership and
                # makes the finalizer a separate, reviewable transition.
                return False, False

            current_client = getattr(stream, "_md_client", None)
            if current_client is not None:
                # A normal return with a still-bound client is not proof that
                # native release completed; retain exact ownership.
                native_client = current_client
                return False, False
            if native_client is not None:
                attempt_client = getattr(stream, "_quote_v2_stop_attempt_client", None)
                attempt_generation = getattr(stream, "_quote_v2_stop_attempt_generation", None)
                attempt_receipt = getattr(stream, "_quote_v2_stop_attempt_receipt", None)
                try:
                    client_generation = getattr(native_client, "connection_generation", None)
                except Exception:
                    client_generation = None
                if (
                    attempt_client is not native_client
                    or type(attempt_generation) is not int
                    or type(client_generation) is not int
                    or client_generation != attempt_generation
                    or not self._complete_native_stop_receipt(attempt_receipt, attempt_generation)
                ):
                    # The wrapper detached without leaving a source-bound
                    # complete receipt. Keep the owner quarantined.
                    self._pending_native_stop_receipts[id(stream)] = _PendingNativeStopReceipt(
                        stream,
                        native_client,
                        attempt_generation if type(attempt_generation) is int else None,
                        attempt_receipt if type(attempt_receipt) is CtpNativeStopReceipt else None,
                        False,
                    )
                    return False, False
                native_stop_confirmed = True
                pending = _PendingNativeStopReceipt(
                    stream,
                    native_client,
                    attempt_generation,
                    attempt_receipt,
                    True,
                )
                self._pending_native_stop_receipts[id(stream)] = pending
            else:
                native_stop_confirmed = True

        thread = getattr(stream, "_thread", None)
        if thread is not None and thread is not threading.current_thread():
            try:
                thread.join(timeout=self._stop_timeout_seconds)
            except Exception:
                return False, native_stop_confirmed
            if thread.is_alive():
                if pending is not None:
                    self._pending_native_stop_receipts[id(stream)] = pending
                return False, native_stop_confirmed
        confirmed = (
            stream.state is ConnectionState.DISCONNECTED
            and getattr(stream, "_md_client", None) is None
            and (thread is None or not thread.is_alive())
        )
        if getattr(stream, "_md_client", None) is not None:
            # A startup thread can race stop and bind its client afterward.
            # Keep the stream itself retained so the next owner-thread retry
            # captures and stops that exact client.
            return False, False
        if confirmed and native_client is None:
            # No native client was ever bound. This is confirmed only after
            # the wrapper has exited, ruling out a late connect-after-stop.
            native_stop_confirmed = True
        confirmed = confirmed and native_stop_confirmed
        if confirmed and pending is not None:
            self._pending_native_stop_receipts.pop(id(stream), None)
        return confirmed, native_stop_confirmed

    def _retry_pending_start_cleanup(self) -> None:
        pending: list[_PendingStreamCleanup] = []
        for cleanup in self._pending_start_cleanup:
            stopped, native_stop_confirmed = self._stop_stream(
                cleanup.stream,
                cleanup.native_client,
                cleanup.native_stop_confirmed,
            )
            if not stopped:
                pending.append(
                    _PendingStreamCleanup(
                        cleanup.stream,
                        cleanup.native_client,
                        native_stop_confirmed,
                    )
                )
        self._pending_start_cleanup = pending
        if pending:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_STARTUP_CLEANUP_PENDING")

    def _begin_close(self) -> None:
        self._check_owner(allow_closing=True)
        self._recovery_member_revision += 1
        self._observe_recovery("invalidate", "CLOSED", self._source_recovery)
        self._close_only = True

    def _check_owner(self, *, allow_closing: bool = False) -> None:
        if os.getpid() != self._owner_pid or threading.current_thread() is not self._owner_thread:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_OWNER_THREAD_REQUIRED")
        if self._close_only and not allow_closing:
            raise CtpQuoteV2MarketProviderError("CTP_MARKET_OWNER_CLOSING")


__all__ = [
    "BoundedCtpQuoteV2Queue",
    "CtpRecoveryMemberSnapshot",
    "CtpQuoteV2MarketHandle",
    "CtpQuoteV2MarketProvider",
    "CtpQuoteV2MarketProviderError",
]
