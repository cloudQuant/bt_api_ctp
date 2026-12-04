"""Models, bounded fanout queue, and pure projection helpers for CTP market provider.

Split from ``market_provider.py`` so immutable error/handle/recovery-state types
and pure tick projection helpers stay separated from subscription and recovery
orchestration.
"""

from __future__ import annotations

import json
import math
import sys
import threading
from collections import deque
from dataclasses import dataclass
from dataclasses import field as dataclass_field

from bt_api_base.market_protocol import (
    MarketProviderEvent,
    MarketSubscriptionKey,
)
from bt_api_base.market_recovery_observation import RecoveryObservationMember

from bt_api_ctp.ctp.client import CtpNativeStopReceipt
from bt_api_ctp.feeds.live_ctp_feed import (
    CtpMarketStream,
    CtpQuoteClockSourceScope,
    _get_ctp_managed_quote_v2_receipt,
)
from bt_api_ctp.market_tick_projection import project_ctp_market_tick

DEFAULT_CTP_QUOTE_QUEUE_CAPACITY = 1_024
MAX_CTP_QUOTE_QUEUE_CAPACITY = 65_536
MAX_CTP_PROVIDER_POLL_LIMIT = 256
DEFAULT_CTP_PARKED_SYMBOLS = 128
MAX_CTP_PARKED_SYMBOLS = 1_024
MAX_CTP_QUOTE_EVENT_BYTES = 256 * 1024
MAX_CTP_CONNECT_TIMEOUT_SECONDS = 300.0
MAX_CTP_STOP_TIMEOUT_SECONDS = 30.0
_RECOVERY_MEMBER_SNAPSHOT_SEAL = object()
_RECOVERY_SETTLED_STATES = frozenset({"connecting", "reset_pending", "retry_wait"})
_SOURCE_RECOVERY_RETRY_DELAYS_SECONDS: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0)
_SOURCE_RECOVERY_LOG_INTERVAL_SECONDS = 60.0


def _provider_module():
    return sys.modules.get("bt_api_ctp.market_provider")


def _source_recovery_retry_delay(failed_attempts: int) -> float:
    """Backoff before the attempt that follows ``failed_attempts`` failures."""

    mod = _provider_module()
    delays = getattr(
        mod, "_SOURCE_RECOVERY_RETRY_DELAYS_SECONDS", _SOURCE_RECOVERY_RETRY_DELAYS_SECONDS
    )
    return float(delays[min(max(int(failed_attempts), 1), len(delays)) - 1])


class _SourceRecoveryContractError(RuntimeError):
    """A recovery failure that no retry can fix (finite reason, no payload)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class _SourceRecoveryRetryableError(RuntimeError):
    """A recovery failure the next attempt can fix (finite reason, no payload)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class CtpQuoteV2MarketProviderError(RuntimeError):
    """Finite, value-free failure from the CTP market provider boundary."""

    _CODES = frozenset(
        {
            "INVALID_CTP_MARKET_PROVIDER_CONFIG",
            "INVALID_CTP_MARKET_KEY",
            "UNSUPPORTED_CTP_MARKET_KEY",
            "CTP_MARKET_OWNER_THREAD_REQUIRED",
            "CTP_MARKET_OWNER_CLOSING",
            "CTP_MARKET_STARTUP_CLEANUP_PENDING",
            "CTP_MARKET_STREAM_FACTORY_FAILED",
            "CTP_MARKET_STREAM_INVALID",
            "CTP_MARKET_STREAM_NOT_FRESH",
            "CTP_MARKET_SUBSCRIBE_FAILED",
            "CTP_MARKET_SUBSCRIBE_UNACKNOWLEDGED",
            "CTP_MARKET_START_FAILED",
            "CTP_MARKET_AUTH_TIMEOUT",
            "CTP_MARKET_AUTH_FAILED",
            "CTP_MARKET_EVENT_INVALID",
            "CTP_MARKET_EVENT_KEY_MISMATCH",
            "CTP_MARKET_EVENT_RECEIPT_UNTRUSTED",
            "CTP_MARKET_SOURCE_SCOPE_CHANGED",
            "CTP_MARKET_FRESH_STREAM_REQUIRED",
            "CTP_MARKET_RETIRED_SYMBOL_LIMIT",
            "CTP_MARKET_SESSION_KEY_MISMATCH",
            "CTP_MARKET_UNSUBSCRIBE_FAILED",
            "CTP_MARKET_STOP_UNCONFIRMED",
            "CTP_MARKET_RECOVERY_IN_PROGRESS",
            "RECOVERY_OBSERVATION_DISABLED",
            "RECOVERY_OBSERVATION_UNAVAILABLE",
            "RECOVERY_OBSERVATION_INVALID",
        }
    )

    def __init__(self, code: str) -> None:
        self.code = (
            code if type(code) is str and code in self._CODES else "CTP_MARKET_PROVIDER_FAILED"
        )
        super().__init__(self.code)


class BoundedCtpQuoteV2Queue:
    """Thread-safe, nonblocking sink for ``CtpMarketStream.push_data``.

    When full, the oldest entry is dropped.  That is a locally known message
    loss: :meth:`drain_marking_loss` reports it with the first entry drained
    after it, so the provider projects that entry as a ``gap`` (D62-38).
    """

    def __init__(self, capacity: int = DEFAULT_CTP_QUOTE_QUEUE_CAPACITY) -> None:
        if type(capacity) is not int or not 1 <= capacity <= MAX_CTP_QUOTE_QUEUE_CAPACITY:
            raise CtpQuoteV2MarketProviderError("INVALID_CTP_MARKET_PROVIDER_CONFIG")
        self._capacity = capacity
        self._items: deque[object] = deque()
        self._lock = threading.Lock()
        self._dropped_oldest = 0
        # Set by a drop; cleared when the next entry is drained or on clear().
        self._loss_pending = False

    @property
    def dropped_oldest(self) -> int:
        with self._lock:
            return self._dropped_oldest

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._items)

    def put(self, item: object, block: bool = True, timeout: float | None = None) -> None:
        """Append from a native callback without blocking that callback."""

        del block, timeout
        with self._lock:
            if len(self._items) == self._capacity:
                self._items.popleft()
                self._dropped_oldest += 1
                self._loss_pending = True
            self._items.append(item)

    def drain(self, limit: int) -> tuple[object, ...]:
        return self.drain_marking_loss(limit)[0]

    def drain_marking_loss(self, limit: int) -> tuple[tuple[object, ...], bool]:
        """Drain up to ``limit`` entries; ``True`` if an entry was dropped before the first.

        Drops only ever remove the oldest entry, so every drop since the last
        drain precedes the first entry returned now.
        """

        if type(limit) is not int or not 1 <= limit <= MAX_CTP_PROVIDER_POLL_LIMIT:
            raise CtpQuoteV2MarketProviderError("INVALID_CTP_MARKET_PROVIDER_CONFIG")
        with self._lock:
            count = min(limit, len(self._items))
            items = tuple(self._items.popleft() for _ in range(count))
            loss = self._loss_pending and count > 0
            if loss:
                self._loss_pending = False
            return items, loss

    def clear(self) -> None:
        # Everything queued is discarded with its scope (recovery or a failed
        # subscription); the next scope starts without a pending loss.
        with self._lock:
            self._items.clear()
            self._loss_pending = False


class _CtpQuoteV2Fanout:
    """Route one stream callback queue to exact per-instrument queues."""

    def __init__(self) -> None:
        self._queues: dict[str, BoundedCtpQuoteV2Queue] = {}
        self._lock = threading.Lock()

    def register(self, symbol: str, target: BoundedCtpQuoteV2Queue) -> None:
        with self._lock:
            if symbol in self._queues:
                raise CtpQuoteV2MarketProviderError("CTP_MARKET_SESSION_KEY_MISMATCH")
            self._queues[symbol] = target

    def unregister(self, symbol: str, target: BoundedCtpQuoteV2Queue) -> bool:
        with self._lock:
            if self._queues.get(symbol) is not target:
                return False
            self._queues.pop(symbol, None)
            return True

    def put(self, item: object, block: bool = True, timeout: float | None = None) -> None:
        del block, timeout
        try:
            symbol = item.get_symbol_name()
        except Exception:
            return
        if type(symbol) is not str:
            return
        with self._lock:
            target = self._queues.get(symbol)
        if target is not None:
            target.put(item, block=False)


@dataclass(frozen=True, eq=False)
class CtpQuoteV2MarketHandle:
    """Opaque identity for one subscription; native resources remain private."""

    key: MarketSubscriptionKey
    generation: str


@dataclass(frozen=True, eq=False)
class CtpRecoveryMemberSnapshot:
    """Owner-local point observation, without coverage or future authority.

    This does not prove cross-TD/MD identity, a later BEGIN, historical
    ProductID, or continuity after capture. Private references are only local
    identity fences and this object has no serialization contract.
    ``md_generation`` is the stream source scope's connection generation,
    not a TD generation or an authorization fact.
    """

    source_epoch: str
    sequence: int
    md_generation: int
    members: tuple[RecoveryObservationMember, ...]
    _provider: object = dataclass_field(repr=False)
    _owner_pid: int = dataclass_field(repr=False)
    _owner_thread: object = dataclass_field(repr=False)
    _buffer: object = dataclass_field(repr=False)
    _stream: object = dataclass_field(repr=False)
    _client: object = dataclass_field(repr=False)
    _md_identity: object = dataclass_field(repr=False)
    _scope: object = dataclass_field(repr=False)
    _revision: int = dataclass_field(repr=False)
    _states: tuple = dataclass_field(repr=False)
    _seal: object = dataclass_field(repr=False)

    def __post_init__(self) -> None:
        if self._seal is not _RECOVERY_MEMBER_SNAPSHOT_SEAL:
            raise CtpQuoteV2MarketProviderError("RECOVERY_OBSERVATION_INVALID")

    def __copy__(self):
        raise TypeError("recovery member snapshots cannot be copied")

    def __deepcopy__(self, _memo):
        raise TypeError("recovery member snapshots cannot be copied")

    def __reduce_ex__(self, _protocol):
        raise TypeError("recovery member snapshots cannot be serialized")


@dataclass(frozen=True, eq=False)
class _RecoveryMemberIssuance:
    """Private issuance values and identity references, independent of the DTO."""

    source_epoch: str
    sequence: int
    md_generation: int
    members: tuple
    provider: object
    owner_pid: int
    owner_thread: object
    buffer: object
    stream: object
    client: object
    md_identity: object
    md_identity_values: tuple
    scope: object
    scope_values: tuple
    revision: int
    states: tuple


@dataclass
class _HandleState:
    key: MarketSubscriptionKey
    generation: str
    public_handle: CtpQuoteV2MarketHandle | None
    queue: BoundedCtpQuoteV2Queue
    stream: CtpMarketStream
    source_scope: CtpQuoteClockSourceScope
    active: bool = True
    source_epoch_reset_pending: bool = False
    source_epoch_reset_epoch: str | None = None
    last_hub_epoch: str | None = None
    # Source facts for recently polled native events only.  A Hub must still
    # match the exact successfully published frame before requesting one.
    clock_events: deque = dataclass_field(default_factory=lambda: deque(maxlen=256), repr=False)


@dataclass(frozen=True)
class _InactiveHandle:
    """Identity-only tombstone: it cannot retain a stopped native session."""

    active: bool = False


_INACTIVE_HANDLE = _InactiveHandle()


@dataclass
class _PendingStreamCleanup:
    stream: CtpMarketStream
    native_client: object | None
    native_stop_confirmed: bool


@dataclass(frozen=True)
class _PendingNativeStopReceipt:
    stream: CtpMarketStream
    client: object
    generation: int | None
    receipt: CtpNativeStopReceipt | None
    finalized: bool


@dataclass
class _SourceRecovery:
    """One attempt to replace a lost MD source (a retry is a new attempt).

    ``old_client`` is the client this attempt stops and replaces: the lost one
    for attempt 1, afterwards the failed replacement (or, when none was bound,
    the previous attempt's origin).  A retry learns ``old_client_generation``
    from that client's complete stop receipt; attempt 1 knows it beforehand.
    """

    stream: CtpMarketStream
    old_client: object
    old_client_generation: int | None
    old_scope: CtpQuoteClockSourceScope
    old_stream_generation: int
    symbols: frozenset[str]
    deadline: float
    state: str
    new_scope: CtpQuoteClockSourceScope | None = None
    stop_receipt_attempts: int = 0
    stop_worker: threading.Thread | None = None
    stop_done: threading.Event = dataclass_field(default_factory=threading.Event)
    stop_receipt: CtpNativeStopReceipt | None = None
    stop_error: BaseException | None = None
    stop_timed_out: bool = False
    # Budget (seconds) a close()-driven stop observation may run for; set by
    # the owner from ``stop_timeout_seconds`` right before it starts one.
    close_stop_budget: float = 0.0
    reconnect_worker: threading.Thread | None = None
    reconnect_done: threading.Event = dataclass_field(default_factory=threading.Event)
    reconnect_succeeded: bool | None = None
    reconnect_error: BaseException | None = None
    reconnected_client: object | None = None
    reconnect_cancelled: threading.Event = dataclass_field(default_factory=threading.Event)
    # Finite reason of a reconnect that returned False or raised.
    reconnect_failure: str | None = None
    # The start returned after its deadline or cancellation and was fenced.
    reconnect_fenced: bool = False
    attempt: int = 1
    retry: bool = False
    # A retry starts its replacement no earlier than this (monotonic).
    retry_at: float = 0.0
    failure: str | None = None
    failed_state: str | None = None


def _project_native_tick(
    item: object,
    handle: _HandleState,
    *,
    local_message_loss: bool = False,
) -> MarketProviderEvent:
    receipt = _get_ctp_managed_quote_v2_receipt(item, handle.stream)
    mod = _provider_module()
    projector = getattr(mod, "project_ctp_market_tick", project_ctp_market_tick)
    payload = projector(
        item,
        handle.key,
        handle.source_scope,
        receipt,
        local_message_loss=local_message_loss,
    )
    projected = payload.to_dict()
    encoded = json.dumps(
        projected,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8", errors="strict")
    if len(encoded) > MAX_CTP_QUOTE_EVENT_BYTES:
        raise ValueError("ticker event too large")
    return MarketProviderEvent(
        generation=handle.generation,
        observed_at_utc=payload.received_at_utc,
        data=projected,
    )


def _quote_topic(key: MarketSubscriptionKey) -> dict[str, str]:
    return {
        "topic": "tick",
        "symbol": key.instrument.native_symbol,
        "asset_type": key.instrument.product_type,
    }


def _valid_ref(value: object) -> bool:
    if type(value) is not str or not value or value != value.strip() or not value.isprintable():
        return False
    try:
        return 0 < len(value.encode("utf-8", errors="strict")) <= 256
    except UnicodeEncodeError:
        return False


def _valid_timeout(value: object, maximum: float) -> bool:
    if type(value) not in (int, float) or isinstance(value, bool):
        return False
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(number) and 0 < number <= maximum


__all__ = [
    "BoundedCtpQuoteV2Queue",
    "CtpQuoteV2MarketHandle",
    "CtpQuoteV2MarketProviderError",
    "CtpRecoveryMemberSnapshot",
]
