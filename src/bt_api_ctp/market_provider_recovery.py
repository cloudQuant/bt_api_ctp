"""Source recovery state machine and recovery-member snapshot mixin for CTP market provider.

Split from ``market_provider.py`` so reconnect/backoff/stop-custody state transitions
and recovery observation snapshotting live in a focused module.
"""

from __future__ import annotations

import logging
import threading
import time

from bt_api_base.market_protocol import MarketSubscriptionKey
from bt_api_base.market_recovery_observation import RecoveryObservationMember

from bt_api_ctp._market_recovery_checks import (
    _MAX_RECOVERY_SNAPSHOT_MEMBERS,
    _md_identity_signature,
    _recovery_member_signature,
    _recovery_scope_signature,
)
from bt_api_ctp.ctp.client import CtpNativeStopReceipt
from bt_api_ctp.feeds.live_ctp_feed import (
    ConnectionState,
    CtpMarketStream,
    CtpMarketStreamSubscriptionError,
    CtpQuoteClockSourceScope,
)
from bt_api_ctp.md_identity import MdIdentityObservation

from .market_provider_models import (
    _RECOVERY_MEMBER_SNAPSHOT_SEAL,
    _RECOVERY_SETTLED_STATES,
    _SOURCE_RECOVERY_LOG_INTERVAL_SECONDS,
    CtpQuoteV2MarketHandle,
    CtpQuoteV2MarketProviderError,
    CtpRecoveryMemberSnapshot,
    _CtpQuoteV2Fanout,
    _HandleState,
    _provider_module,
    _RecoveryMemberIssuance,
    _source_recovery_retry_delay,
    _SourceRecovery,
    _SourceRecoveryContractError,
    _SourceRecoveryRetryableError,
)

_logger = logging.getLogger("bt_api_ctp.market_provider")


class _CtpQuoteV2RecoveryMixin:
    """Source recovery worker lifecycle, stop custody, and member snapshot helpers."""

    def _observe_recovery(self, operation: str, *args: object) -> None:
        if self._recovery_observation is None or self._recovery_observation_unavailable:
            return
        try:
            getattr(self._recovery_observation, operation)(*args)
        except Exception:
            self._recovery_observation_unavailable = True

    def read_recovery_observations(self, *, after_sequence: int, limit: int = 100):
        """Read local owner observations; monotonic values are process-local only."""
        self._check_owner(allow_closing=True)
        if not self._recovery_observation_enabled:
            raise CtpQuoteV2MarketProviderError("RECOVERY_OBSERVATION_DISABLED")
        if self._recovery_observation_unavailable or self._recovery_observation is None:
            raise CtpQuoteV2MarketProviderError("RECOVERY_OBSERVATION_UNAVAILABLE")
        from bt_api_ctp.recovery_observation import RecoveryObservationUnavailable

        try:
            if (
                self._source_recovery is not None
                and self._source_recovery.stream is not self._stream
            ):
                self._observe_recovery("invalidate", "SCOPE_CHANGED", self._source_recovery)
                if self._recovery_observation_unavailable:
                    raise RecoveryObservationUnavailable
            return self._recovery_observation.read(
                after_sequence, limit, self._source_recovery, tuple(self._active_handles.values())
            )
        except ValueError:
            raise CtpQuoteV2MarketProviderError("RECOVERY_OBSERVATION_INVALID") from None
        except RecoveryObservationUnavailable:
            self._recovery_observation_unavailable = True
            raise CtpQuoteV2MarketProviderError("RECOVERY_OBSERVATION_UNAVAILABLE") from None
        except Exception:
            self._recovery_observation_unavailable = True
            raise CtpQuoteV2MarketProviderError("RECOVERY_OBSERVATION_UNAVAILABLE") from None

    def _recovery_member_inputs_locked(self, stream: CtpMarketStream, buffer: object) -> tuple:
        """Capture only healthy owner-local membership under the MD callback lock."""
        from bt_api_ctp.recovery_observation import RecoveryObservationBuffer

        epoch = getattr(buffer, "_source_epoch", None)
        sequence = getattr(buffer, "_sequence", None)
        scope = self._source_scope
        client = self._native_client
        identity = getattr(client, "active_md_identity", None)
        if not 1 <= len(self._active_handles) <= _MAX_RECOVERY_SNAPSHOT_MEMBERS:
            raise ValueError("recovery members unavailable")
        states = tuple(self._active_handles.values())
        fanout = self._fanout
        symbols = self._session_symbols()
        if (
            self._close_only
            or self._stream is not stream
            or self._recovery_observation_enabled is not True
            or self._recovery_observation is not buffer
            or type(buffer) is not RecoveryObservationBuffer
            or self._recovery_observation_unavailable
            or buffer._poisoned is not False
            or buffer._episode is not None
            or buffer._pid != self._owner_pid
            or type(epoch) is not str
            or len(epoch) != 32
            or any(char not in "0123456789abcdef" for char in epoch)
            or type(sequence) is not int
            or not 0 <= sequence <= (1 << 63) - 1
            or self._source_recovery is not None
            or type(scope) is not CtpQuoteClockSourceScope
            or client is None
            or type(identity) is not MdIdentityObservation
            or identity.authenticated is not True
            or identity.connection_generation != scope._client_generation
            or stream._md_client is not client
            or scope._client is not client
            or not stream.quote_v2_service_binding_matches()
            or self._current_source_scope(stream) is not scope
            or type(scope._client_generation) is not int
            or scope._client_generation <= 0
            or len(self._handles_by_symbol) != len(states)
            or set(self._handles_by_symbol).intersection(self._parked_symbols)
            or type(stream._quote_v2_subscription_metadata) is not dict
            or set(stream._quote_v2_subscription_metadata) != set(symbols)
            or stream._quote_v2_service_required_symbols != set(symbols)
            or type(fanout) is not _CtpQuoteV2Fanout
        ):
            raise ValueError("recovery members unavailable")
        pairs = []
        for state in states:
            public = state.public_handle
            if (
                type(state) is not _HandleState
                or type(public) is not CtpQuoteV2MarketHandle
                or state.active is not True
                or state.source_epoch_reset_pending is not False
                or self._active_handles.get(id(public)) is not state
                or self._known_handles.get(public) is not state
                or self._handles_by_symbol.get(state.key.instrument.native_symbol) is not state
                or state.stream is not stream
                or state.source_scope is not scope
                or type(state.key) is not MarketSubscriptionKey
                or state.key.instrument.environment != self._session_environment
                or public.key is not state.key
                or public.generation != state.generation
                or state.key.instrument.native_symbol
                not in stream._quote_v2_service_acknowledged_symbols
                or stream._quote_v2_service_symbol_request_ids.get(
                    state.key.instrument.native_symbol
                )
                not in stream._quote_v2_service_completed_request_ids
            ):
                raise ValueError("recovery members unavailable")
            self._validate_key(state.key)
            detached_key = MarketSubscriptionKey.from_dict(state.key.to_dict())
            member = RecoveryObservationMember(detached_key, state.generation)
            pairs.append((member, state, public))
        pairs.sort(key=lambda item: (item[0].key.stream_id, item[0].generation))
        ordering = tuple((item[0].key.stream_id, item[0].generation) for item in pairs)
        if len(set(ordering)) != len(ordering):
            raise ValueError("recovery members unavailable")
        with fanout._lock:
            if set(fanout._queues) != set(self._handles_by_symbol) or any(
                fanout._queues.get(state.key.instrument.native_symbol) is not state.queue
                for _, state, _ in pairs
            ):
                raise ValueError("recovery members unavailable")
        if (
            getattr(client, "active_md_identity", None) is not identity
            or not stream.quote_v2_service_binding_matches()
        ):
            raise ValueError("recovery members unavailable")
        return (
            epoch,
            sequence,
            scope.connection_generation,
            tuple(item[0] for item in pairs),
            tuple((item[1], item[2]) for item in pairs),
            self._recovery_member_revision,
            client,
            identity,
            scope,
            _md_identity_signature(identity),
            _recovery_scope_signature(scope),
        )

    @staticmethod
    def _recovery_member_inputs_match(issued: _RecoveryMemberIssuance, inputs: tuple) -> bool:
        (
            epoch,
            sequence,
            generation,
            members,
            states,
            revision,
            client,
            identity,
            scope,
            identity_values,
            scope_values,
        ) = inputs
        return bool(
            issued.source_epoch == epoch
            and issued.sequence == sequence
            and issued.md_generation == generation
            and issued.members == _recovery_member_signature(members)
            and issued.revision == revision
            and issued.client is client
            and issued.md_identity is identity
            and issued.md_identity_values == identity_values
            and issued.md_identity_values == _md_identity_signature(identity)
            and issued.scope is scope
            and issued.scope_values == scope_values
            and issued.scope_values == _recovery_scope_signature(scope)
            and len(issued.states) == len(states)
            and all(
                old_state is state and old_handle is handle
                for (old_state, old_handle), (state, handle) in zip(issued.states, states)
            )
        )

    @staticmethod
    def _recovery_member_snapshot_matches(
        snapshot: CtpRecoveryMemberSnapshot, issued: _RecoveryMemberIssuance
    ) -> bool:
        return bool(
            type(snapshot.source_epoch) is str
            and snapshot.source_epoch == issued.source_epoch
            and type(snapshot.sequence) is int
            and snapshot.sequence == issued.sequence
            and type(snapshot.md_generation) is int
            and snapshot.md_generation == issued.md_generation
            and _recovery_member_signature(snapshot.members) == issued.members
            and snapshot._provider is issued.provider
            and type(snapshot._owner_pid) is int
            and snapshot._owner_pid == issued.owner_pid
            and snapshot._owner_thread is issued.owner_thread
            and snapshot._buffer is issued.buffer
            and snapshot._stream is issued.stream
            and snapshot._client is issued.client
            and snapshot._md_identity is issued.md_identity
            and _md_identity_signature(snapshot._md_identity) == issued.md_identity_values
            and snapshot._scope is issued.scope
            and _recovery_scope_signature(snapshot._scope) == issued.scope_values
            and type(snapshot._revision) is int
            and snapshot._revision == issued.revision
            and snapshot._seal is _RECOVERY_MEMBER_SNAPSHOT_SEAL
            and type(snapshot._states) is tuple
            and len(snapshot._states) == len(issued.states)
            and all(
                type(pair) is tuple and len(pair) == 2 and pair[0] is old[0] and pair[1] is old[1]
                for pair, old in zip(snapshot._states, issued.states)
            )
        )

    def capture_recovery_member_snapshot(self) -> CtpRecoveryMemberSnapshot:
        """Capture current local members without emitting recovery observations.

        Only active handles are members; parked native symbols are excluded.
        This point observation does not establish coverage, cross-TD/MD
        identity, a future BEGIN, historical ProductID, or continuing validity.
        """
        self._check_owner()
        if not self._recovery_observation_enabled:
            raise CtpQuoteV2MarketProviderError("RECOVERY_OBSERVATION_DISABLED")
        stream, buffer = self._stream, self._recovery_observation
        if type(stream) is not CtpMarketStream or buffer is None:
            raise CtpQuoteV2MarketProviderError("RECOVERY_OBSERVATION_UNAVAILABLE")
        try:
            with stream._md_callback_lock:
                inputs = self._recovery_member_inputs_locked(stream, buffer)
                (
                    epoch,
                    sequence,
                    generation,
                    members,
                    states,
                    revision,
                    client,
                    identity,
                    scope,
                    identity_values,
                    scope_values,
                ) = inputs
                issued = _RecoveryMemberIssuance(
                    epoch,
                    sequence,
                    generation,
                    _recovery_member_signature(members),
                    self,
                    self._owner_pid,
                    self._owner_thread,
                    buffer,
                    stream,
                    client,
                    identity,
                    identity_values,
                    scope,
                    scope_values,
                    revision,
                    states,
                )
                snapshot = CtpRecoveryMemberSnapshot(
                    epoch,
                    sequence,
                    generation,
                    members,
                    self,
                    self._owner_pid,
                    self._owner_thread,
                    buffer,
                    stream,
                    client,
                    identity,
                    scope,
                    revision,
                    states,
                    _RECOVERY_MEMBER_SNAPSHOT_SEAL,
                )
                if not self._recovery_member_inputs_match(
                    issued, self._recovery_member_inputs_locked(stream, buffer)
                ):
                    raise ValueError("recovery members changed")
                if not self._recovery_member_snapshot_matches(snapshot, issued):
                    raise ValueError("recovery members changed")
                self._recovery_member_snapshots[snapshot] = issued
                return snapshot
        except Exception:
            raise CtpQuoteV2MarketProviderError("RECOVERY_OBSERVATION_UNAVAILABLE") from None

    def assert_recovery_member_snapshot_current(self, snapshot: object) -> None:
        """Recheck one originally issued point snapshot; no source I/O occurs."""
        self._check_owner()
        if type(snapshot) is not CtpRecoveryMemberSnapshot:
            raise CtpQuoteV2MarketProviderError("RECOVERY_OBSERVATION_INVALID")
        issued = self._recovery_member_snapshots.get(snapshot)
        try:
            valid = (
                issued is not None
                and issued.provider is self
                and issued.owner_pid == self._owner_pid
                and issued.owner_thread is self._owner_thread
                and self._recovery_member_snapshot_matches(snapshot, issued)
            )
        except Exception:
            valid = False
        if not valid:
            raise CtpQuoteV2MarketProviderError("RECOVERY_OBSERVATION_INVALID")
        stream, buffer = issued.stream, issued.buffer
        if type(stream) is not CtpMarketStream:
            raise CtpQuoteV2MarketProviderError("RECOVERY_OBSERVATION_UNAVAILABLE")
        try:
            with stream._md_callback_lock:
                if not self._recovery_member_inputs_match(
                    issued, self._recovery_member_inputs_locked(stream, buffer)
                ) or not self._recovery_member_snapshot_matches(snapshot, issued):
                    raise ValueError("recovery members changed")
        except Exception:
            raise CtpQuoteV2MarketProviderError("RECOVERY_OBSERVATION_UNAVAILABLE") from None

    @staticmethod
    def _recovery_old_stop_receipt_valid(recovery: _SourceRecovery) -> bool:
        receipt = recovery.stop_receipt
        return bool(
            recovery.stop_done.is_set()
            and recovery.stop_error is None
            and not recovery.stop_timed_out
            and type(receipt) is CtpNativeStopReceipt
            and receipt.complete is True
            and receipt.native_released is True
            and receipt.thread_alive is False
            and receipt.timed_out is False
            and (not receipt.join_required or receipt.join_completed is True)
            and type(receipt.connection_generation) is int
            and type(recovery.old_client_generation) is int
            and receipt.connection_generation == recovery.old_client_generation
        )

    def _normalize_recovery_stream_for_close(self, recovery: _SourceRecovery) -> bool:
        """Align a confirmed-stopped recovery stream with ``close()`` cleanup."""
        stream = recovery.stream
        current_client = getattr(stream, "_md_client", None)
        if current_client is recovery.old_client:
            return (
                stream.retain_quote_v2_stopped_client_for_retry(
                    recovery.old_client, recovery.stop_receipt
                )
                is True
            )
        if current_client is not None:
            # A replacement client is bound; close() stops it via _stop_stream().
            return True
        if stream.state is ConnectionState.ERROR:
            return True
        # Detached in _begin_source_recovery() (state=DISCONNECTED, _running=True):
        # retain the confirmed stop so close() normalizes and stops the wrapper.
        return (
            stream.retain_quote_v2_stopped_client_for_retry(
                recovery.old_client, recovery.stop_receipt
            )
            is True
        )

    def _settle_recovery_for_close(self, recovery: _SourceRecovery) -> bool:
        """Settle an active source recovery for owner ``close()`` without starting a replacement.

        Stays non-blocking and fail-closed while any stop or reconnect worker is
        still running. Once all workers have exited, accepts an already confirmed
        exact ``CtpNativeStopReceipt`` (even if ``recovery.state`` had not yet
        advanced out of ``stopping``, ``reconnecting``, or ``abandoning``), or
        performs a bounded owner-thread ``stop_and_wait`` on ``recovery.old_client``
        when no worker ever ran or a prior stop observer timed out.
        """
        if recovery.stream is not self._stream:
            return False
        recovery.close_stop_budget = self._stop_timeout_seconds
        worker = recovery.stop_worker
        reconnect_worker = recovery.reconnect_worker
        if reconnect_worker is not None:
            recovery.reconnect_cancelled.set()
        for done, thread in (
            (recovery.stop_done, worker),
            (recovery.reconnect_done, reconnect_worker),
        ):
            if thread is not None and done.is_set() and thread.is_alive():
                thread.join(timeout=0.5)
        if worker is not None and (not recovery.stop_done.is_set() or worker.is_alive()):
            return False
        if reconnect_worker is not None and (
            not recovery.reconnect_done.is_set() or reconnect_worker.is_alive()
        ):
            return False
        if isinstance(recovery.stop_error, _SourceRecoveryContractError):
            return False
        if self._recovery_old_stop_receipt_valid(recovery):
            return self._normalize_recovery_stream_for_close(recovery)
        if recovery.stop_error is not None and not isinstance(
            recovery.stop_error, _SourceRecoveryRetryableError
        ):
            return False
        stop_and_wait = getattr(recovery.old_client, "stop_and_wait", None)
        if not callable(stop_and_wait):
            return False
        # CTP-Q01-04: the owner never calls ``stop_and_wait`` with a blocking
        # budget itself.  When no stop worker has ever run (or a prior one
        # timed out), hand the bounded observation to a worker and return
        # "not closed" right away; the recovery keeps the exact old client
        # and generation, and a later close() consumes the worker's receipt.
        self._start_recovery_stop_worker_for_close(recovery)
        return False

    @staticmethod
    def _start_recovery_stop_worker_for_close(recovery: _SourceRecovery) -> bool:
        """Start (or reuse) a worker that observes the old client's stop within
        the provider's stop budget.  The worker only records a receipt or an
        error; the owner validates it on a later ``close()``."""

        worker = recovery.stop_worker
        if worker is not None and recovery.stop_done.is_set() and not worker.is_alive():
            # A previous close()-driven observation ended (timed out or
            # incomplete) without a usable receipt: let this close() start a
            # fresh bounded observation of the same exact client.
            if recovery.stop_error is not None and not isinstance(
                recovery.stop_error, _SourceRecoveryRetryableError
            ):
                return False
            recovery.stop_error = None
            recovery.stop_timed_out = False
            recovery.stop_done = threading.Event()
            worker = None
            recovery.stop_worker = None
        if worker is None and not recovery.stop_done.is_set():
            worker = threading.Thread(
                target=_CtpQuoteV2RecoveryMixin._observe_source_recovery_stop_for_close,
                args=(recovery,),
                name="ctp-md-source-stop-observer",
                daemon=True,
            )
            recovery.stop_worker = worker
            try:
                worker.start()
            except BaseException as exc:
                recovery.stop_error = exc
                recovery.stop_done.set()
                return False
        return worker is not None

    @staticmethod
    def _observe_source_recovery_stop_for_close(recovery: _SourceRecovery) -> None:
        """Bounded off-thread observation of the old client's stop for close().

        Same receipt validation as :meth:`_observe_source_recovery_stop`, but
        the loop is bounded by ``recovery.close_stop_budget`` (the provider's
        ``stop_timeout_seconds`` at close time) instead of the recovery
        attempt deadline, which may already have elapsed.
        """

        budget = recovery.close_stop_budget
        deadline = time.monotonic() + budget
        try:
            stop_and_wait = getattr(recovery.old_client, "stop_and_wait", None)
            if not callable(stop_and_wait):
                recovery.stop_error = _SourceRecoveryContractError("stop_unavailable")
                return
            while True:
                receipt = stop_and_wait(timeout=0.0)
                if (
                    type(receipt) is not CtpNativeStopReceipt
                    or type(receipt.connection_generation) is not int
                    or receipt.connection_generation < 0
                ):
                    recovery.stop_error = _SourceRecoveryContractError("stop_receipt_invalid")
                    return
                expected_generation = recovery.old_client_generation
                if expected_generation is None:
                    if receipt.complete is True:
                        recovery.old_client_generation = receipt.connection_generation
                        recovery.stop_receipt = receipt
                        return
                elif receipt.connection_generation != expected_generation:
                    recovery.stop_error = _SourceRecoveryRetryableError("stop_generation_changed")
                    return
                else:
                    recovery.stop_receipt = receipt
                    if receipt.complete is True:
                        return
                if receipt.complete is not False:
                    recovery.stop_error = _SourceRecoveryContractError("stop_receipt_invalid")
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    recovery.stop_timed_out = True
                    return
                time.sleep(min(0.01, remaining))
        except BaseException as exc:
            recovery.stop_error = exc
        finally:
            recovery.stop_done.set()

    def _recovery_old_stop_settled(self, recovery: _SourceRecovery) -> bool:
        """The lost client's stop is confirmed and no recovery worker runs.

        True only after the replacement was started (``connecting``,
        ``reset_pending``), while a retry waits (``retry_wait``) or once the
        recovery failed, for this exact stream.
        """

        worker = recovery.stop_worker
        reconnect_worker = recovery.reconnect_worker
        for done, thread in (
            (recovery.stop_done, worker),
            (recovery.reconnect_done, reconnect_worker),
        ):
            # A worker that reported done is only leaving its thread.
            if thread is not None and done.is_set() and thread.is_alive():
                thread.join(timeout=0.5)
        receipt = recovery.stop_receipt
        return not (
            (recovery.state != "failed" and recovery.state not in _RECOVERY_SETTLED_STATES)
            or not recovery.stop_done.is_set()
            or (worker is not None and worker.is_alive())
            or (
                reconnect_worker is not None
                and (not recovery.reconnect_done.is_set() or reconnect_worker.is_alive())
            )
            or recovery.stop_error is not None
            or recovery.stop_timed_out
            or type(receipt) is not CtpNativeStopReceipt
            or receipt.complete is not True
            or type(receipt.connection_generation) is not int
            or receipt.connection_generation != recovery.old_client_generation
            or recovery.stream is not self._stream
        )

    def _unsubscribe_during_recovery(self, handle: _HandleState, recovery: _SourceRecovery) -> bool:
        """Release one of several channels once the old stop is settled."""

        stream = recovery.stream
        symbol = handle.key.instrument.native_symbol
        # A parked symbol stays in the recovery's symbol set: the replacement
        # session subscribes it again like the consumed ones.
        if not self._park_symbol(handle):
            try:
                # On the replacement client (or with no client, metadata only).
                stream.unsubscribe_topics([{"topic": "tick", "symbol": symbol}])
            except CtpMarketStreamSubscriptionError as exc:
                if exc.code == "CTP_MD_RETIRED_SUBSCRIPTION_LIMIT":
                    raise CtpQuoteV2MarketProviderError("CTP_MARKET_RETIRED_SYMBOL_LIMIT") from None
                return False
            except Exception:
                return False
            fanout = self._fanout
            if fanout is None or not fanout.unregister(symbol, handle.queue):
                return False
            self._remove_handle(handle)
            recovery.symbols = frozenset(recovery.symbols - {symbol})
        with stream._md_callback_lock:
            if self._recovery_completion_members_ready(recovery):
                self._complete_source_recovery_if_acknowledged(recovery)
        return True

    def _begin_source_recovery(self, stream: CtpMarketStream, *, _reentry: bool = False) -> None:
        self._recovery_member_revision += 1
        if (
            self._source_recovery is not None
            or stream is not self._stream
            or stream.quote_v2_service_recovery_required is not True
            or stream.quote_v2_service_fail_closed is True
            or not self._active_handles
            or any(handle.stream is not stream for handle in self._active_handles.values())
        ):
            if self._recovery_observation is not None:
                try:
                    if (
                        self._source_recovery is None
                        and stream is self._stream
                        and stream.quote_v2_service_recovery_required
                    ):
                        self._observe_recovery(
                            "invalidate",
                            "REENTRY_FAILED" if _reentry else "BEGIN_FAILED",
                            None,
                            tuple(self._active_handles.values()),
                        )
                except Exception:
                    self._recovery_observation_unavailable = True
            return
        old_client = self._native_client
        old_scope = self._source_scope
        handles = tuple(self._active_handles.values())
        symbols = self._session_symbols()
        subscribed = getattr(stream, "_quote_v2_subscription_metadata", None)
        stream_generation = getattr(stream, "_connection_generation", None)
        if (
            old_client is None
            or getattr(stream, "_md_client", None) is not old_client
            or type(old_scope) is not CtpQuoteClockSourceScope
            or any(handle.source_scope is not old_scope for handle in handles)
            or type(subscribed) is not dict
            or set(subscribed) != set(symbols)
            or type(stream_generation) is not int
            or stream_generation != old_scope.connection_generation
            or stream.quote_v2_service_binding_matches() is not True
        ):
            self._fail_source_recovery(stream)
            return
        try:
            old_client_generation = getattr(old_client, "connection_generation", None)
        except Exception:
            old_client_generation = None
        if type(old_client_generation) is not int or old_client_generation <= 0:
            self._fail_source_recovery(stream)
            return
        for handle in handles:
            handle.queue.clear()
            handle.clock_events.clear()
            handle.source_epoch_reset_pending = False
            handle.source_epoch_reset_epoch = None
        if stream.detach_quote_v2_client_for_recovery(old_client) is not True:
            self._fail_source_recovery(stream)
            return
        if (
            getattr(stream, "_quote_v2_service_recovery_stopped_generation", None)
            != old_client_generation
        ):
            self._fail_source_recovery(stream)
            return
        self._source_recovery = _SourceRecovery(
            stream=stream,
            old_client=old_client,
            old_client_generation=old_client_generation,
            old_scope=old_scope,
            old_stream_generation=stream_generation,
            symbols=symbols,
            deadline=time.monotonic() + self._connect_timeout_seconds,
            state="stopping",
        )
        self._observe_recovery(
            "begin", self._source_recovery, tuple(self._active_handles.values()), _reentry
        )
        self._recovery_retry_logged_at = None
        self._recovery_retry_suppressed = 0
        _logger.warning(
            "CTP market source lost (stream_generation=%s, symbols=%d); "
            "stopping the MD session and starting a new one",
            stream_generation,
            len(symbols),
        )

    def _drive_source_recovery(self) -> None:
        """Advance the source recovery by one owner-thread step.

        Attempt states: ``stopping`` (confirm the replaced client's stop) ->
        [``retry_wait`` (a retry's backoff)] -> ``reconnecting`` (start the
        replacement off-thread) -> ``connecting`` (await its login, ACK set
        and fresh tick) -> ``reset_pending`` (await the consumer epochs).
        ``abandoning``: a failed attempt waits for its worker to return.
        A failure that is not a contract violation starts the next attempt
        (:meth:`_retry_source_recovery`); a contract violation is final
        (:meth:`_fail_source_recovery`).
        """

        recovery = self._source_recovery
        if recovery is None or recovery.state == "failed":
            return
        if recovery.state == "abandoning":
            if not self._source_recovery_worker_inflight(recovery):
                self._start_next_source_recovery_attempt(recovery)
            return
        reconnect_inflight = (
            recovery.reconnect_worker is not None and not recovery.reconnect_done.is_set()
        )
        if (
            recovery.state in ("stopping", "reconnecting")
            and self._source_recovery_worker_inflight(recovery)
            and time.monotonic() >= recovery.deadline
        ):
            # A native stop or start still in vendor code past the attempt
            # deadline.  CtpMarketStream.connect holds its callback lock across
            # the synchronous vendor Create/Register/Init calls: do not take
            # that lock from the Gateway poll thread while startup is in
            # flight.  Revoking the provider state keeps this stream from
            # publishing, the worker fences a late client when it returns, and
            # the next attempt starts only after that.
            self._retry_source_recovery(
                recovery,
                "stop_unconfirmed" if recovery.state == "stopping" else "replacement_start_late",
            )
            return
        stream = recovery.stream
        current_symbols = self._session_symbols()
        subscribed = getattr(stream, "_quote_v2_subscription_metadata", None)
        violation = None
        if stream is not self._stream:
            violation = "stream_replaced"
        elif current_symbols != recovery.symbols:
            violation = "symbol_set_changed"
        elif type(subscribed) is not dict or set(subscribed) != set(recovery.symbols):
            violation = "subscription_changed"
        elif not reconnect_inflight and stream.quote_v2_service_binding_matches() is not True:
            violation = "source_binding_changed"
        elif any(
            handle.source_scope is not recovery.old_scope
            and handle.source_scope is not recovery.new_scope
            for handle in self._active_handles.values()
        ):
            violation = "handle_scope_foreign"
        if violation is not None:
            self._fail_source_recovery(reason=violation)
            return

        if recovery.state == "stopping":
            if recovery.stop_worker is None:
                if not self._start_source_recovery_stop_worker(recovery):
                    self._retry_source_recovery(recovery, "stop_worker_unavailable")
                return
            if not recovery.stop_done.is_set():
                return
            receipt = recovery.stop_receipt
            stop_error = recovery.stop_error
            if isinstance(stop_error, _SourceRecoveryContractError):
                self._fail_source_recovery(reason=stop_error.reason)
                return
            if isinstance(stop_error, _SourceRecoveryRetryableError):
                self._retry_source_recovery(recovery, stop_error.reason)
                return
            if stop_error is not None:
                self._retry_source_recovery(recovery, f"stop_raised:{type(stop_error).__name__}")
                return
            if recovery.stop_timed_out:
                self._retry_source_recovery(recovery, "stop_unconfirmed")
                return
            if (
                type(receipt) is not CtpNativeStopReceipt
                or receipt.complete is not True
                or type(receipt.connection_generation) is not int
                or type(recovery.old_client_generation) is not int
                or receipt.connection_generation != recovery.old_client_generation
            ):
                self._fail_source_recovery(reason="stop_receipt_invalid")
                return
            if recovery.retry:
                # Detach a stopped failed replacement (or keep the retained
                # origin) and wait for the backoff before the next start.
                if (
                    stream.retain_quote_v2_stopped_client_for_retry(recovery.old_client, receipt)
                    is not True
                ):
                    self._fail_source_recovery(reason="retry_retain_refused")
                    return
                recovery.state = "retry_wait"
            else:
                if (
                    getattr(stream, "_md_client", None) is not None
                    or stream.state is not ConnectionState.DISCONNECTED
                ):
                    self._fail_source_recovery(reason="stream_rebound")
                    return
                self._start_source_recovery_reconnect(recovery, receipt)
                return

        if recovery.state == "retry_wait":
            if time.monotonic() < recovery.retry_at:
                return
            receipt = recovery.stop_receipt
            if (
                stream.rearm_quote_v2_reconnect_after_confirmed_stop(recovery.old_client, receipt)
                is not True
            ):
                self._fail_source_recovery(reason="retry_rearm_refused")
                return
            self._start_source_recovery_reconnect(recovery, receipt)
            return

        if recovery.state == "reconnecting":
            worker = recovery.reconnect_worker
            if worker is None:
                self._fail_source_recovery(reason="reconnect_worker_missing")
                return
            # Never inspect a stream property guarded by _md_callback_lock
            # while native startup is executing under that lock.
            if not recovery.reconnect_done.is_set():
                if worker.is_alive():
                    return
                # A finished thread has set the event before exiting.
                if not recovery.reconnect_done.is_set():
                    self._fail_source_recovery(reason="reconnect_worker_lost")
                    return
            if recovery.reconnect_fenced:
                self._retry_source_recovery(recovery, "replacement_start_late")
                return
            if recovery.reconnect_error is not None or recovery.reconnect_succeeded is not True:
                failure = recovery.reconnect_failure
                if failure == "precondition":
                    # The stream refused a start the provider had just proven
                    # safe: its state changed under the recovery.
                    self._fail_source_recovery(reason="reconnect_refused")
                    return
                self._retry_source_recovery(
                    recovery, f"replacement_{failure or 'start_unconfirmed'}"
                )
                return
            new_client = recovery.reconnected_client
            if (
                new_client is None
                or new_client is recovery.old_client
                or getattr(stream, "_md_client", None) is not new_client
                or type(getattr(stream, "_connection_generation", None)) is not int
                or stream._connection_generation <= recovery.old_stream_generation
                or stream.quote_v2_service_binding_matches() is not True
                or frozenset(getattr(stream, "_quote_v2_subscription_metadata", {}))
                != recovery.symbols
            ):
                self._fail_source_recovery(reason="replacement_inconsistent")
                return
            fail_closed, state = self._replacement_status(stream)
            if fail_closed:
                # Refused by the venue or a protocol check (a final login
                # refusal, another account, a subscription anomaly).
                self._fail_source_recovery(reason="replacement_refused")
                return
            if state not in (ConnectionState.CONNECTING, ConnectionState.AUTHENTICATED):
                if state is ConnectionState.ERROR:
                    self._retry_source_recovery(recovery, "replacement_lost")
                else:
                    self._fail_source_recovery(reason="replacement_inconsistent")
                return
            self._native_client = new_client
            recovery.state = "connecting"
            return

        if recovery.state == "connecting":
            if self._replacement_status(stream)[0]:
                self._fail_source_recovery(reason="replacement_refused")
                return
            new_scope = self._current_source_scope(stream)
            if new_scope is None:
                # Both read under one lock: a final refusal sets them together.
                fail_closed, state = self._replacement_status(stream)
                if fail_closed:
                    self._fail_source_recovery(reason="replacement_refused")
                elif state is ConnectionState.ERROR:
                    # Lost before its scope was confirmed (no final refusal):
                    # stop it and start another one.
                    self._retry_source_recovery(recovery, "replacement_lost")
                return
            if not self._valid_reconnected_scope(recovery, new_scope):
                self._fail_source_recovery(reason="replacement_scope_invalid")
                return
            recovery.new_scope = new_scope
            recovery.state = "reset_pending"
            for handle in self._active_handles.values():
                handle.clock_events.clear()
                handle.source_scope = new_scope
                handle.source_epoch_reset_pending = True
                handle.source_epoch_reset_epoch = None
            _logger.warning(
                "CTP market source restarted on a new MD session "
                "(stream_generation=%s, symbols=%d, attempt=%d); awaiting a new consumer epoch",
                new_scope.connection_generation,
                len(recovery.symbols),
                recovery.attempt,
            )
            return

        if recovery.state == "reset_pending":
            if recovery.new_scope is None or any(
                handle.source_scope is not recovery.new_scope
                for handle in self._active_handles.values()
            ):
                self._fail_source_recovery(reason="replacement_scope_changed")
                return
            if (
                stream.quote_v2_service_recovery_required is True
                and stream.quote_v2_service_fail_closed is not True
            ):
                # The replacement session was lost before every consumer took
                # its new epoch.  Nothing of it is described any more; restart
                # the recovery from that replacement (stop it, start another).
                self._source_recovery = None
                self._source_scope = recovery.new_scope
                self._native_client = getattr(stream, "_md_client", None)
                reentered = False
                try:
                    self._begin_source_recovery(stream, _reentry=True)
                    reentered = self._source_recovery is not None
                finally:
                    if not reentered:
                        self._observe_recovery("invalidate", "REENTRY_FAILED")
                if self._source_recovery is not None:
                    self._drive_source_recovery()

    @staticmethod
    def _observe_source_recovery_stop(recovery: _SourceRecovery) -> None:
        """Observe one retained client's stop off the Gateway owner thread.

        The first typed stop call initiates cleanup; subsequent zero-time calls
        only inspect that same MdClient's retained native session. A worker that
        blocks in vendor code remains strongly referenced by ``recovery`` and
        can never authorize a replacement client by itself.

        A retry does not know the stopped client's generation beforehand (the
        client may have reconnected natively until its stop): it takes the
        generation of the exact client's complete receipt, which that stop
        froze.  A first attempt whose receipt names another generation is
        retried the same way.
        """

        try:
            stop_and_wait = getattr(recovery.old_client, "stop_and_wait", None)
            if not callable(stop_and_wait):
                recovery.stop_error = _SourceRecoveryContractError("stop_unavailable")
                return
            while time.monotonic() < recovery.deadline:
                recovery.stop_receipt_attempts += 1
                receipt = stop_and_wait(timeout=0.0)
                if (
                    type(receipt) is not CtpNativeStopReceipt
                    or type(receipt.connection_generation) is not int
                    or receipt.connection_generation < 0
                ):
                    recovery.stop_error = _SourceRecoveryContractError("stop_receipt_invalid")
                    return
                expected_generation = recovery.old_client_generation
                if expected_generation is None:
                    if receipt.complete is True:
                        recovery.old_client_generation = receipt.connection_generation
                        recovery.stop_receipt = receipt
                        return
                elif receipt.connection_generation != expected_generation:
                    recovery.stop_error = _SourceRecoveryRetryableError("stop_generation_changed")
                    return
                else:
                    recovery.stop_receipt = receipt
                    if receipt.complete is True:
                        return
                if receipt.complete is not False:
                    recovery.stop_error = _SourceRecoveryContractError("stop_receipt_invalid")
                    return
                remaining = recovery.deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(0.01, remaining))
            recovery.stop_timed_out = True
        except BaseException as exc:
            recovery.stop_error = exc
        finally:
            recovery.stop_done.set()

    @staticmethod
    def _start_source_recovery_stop_worker(recovery: _SourceRecovery) -> bool:
        if recovery.stop_worker is not None or recovery.stop_done.is_set():
            return False
        worker = threading.Thread(
            target=_CtpQuoteV2RecoveryMixin._observe_source_recovery_stop,
            args=(recovery,),
            name="ctp-md-source-stop-observer",
            daemon=True,
        )
        recovery.stop_worker = worker
        try:
            worker.start()
        except BaseException as exc:
            recovery.stop_error = exc
            recovery.stop_done.set()
            return False
        return True

    @staticmethod
    def _observe_source_recovery_reconnect(
        recovery: _SourceRecovery,
        receipt: CtpNativeStopReceipt,
    ) -> None:
        """Start one replacement client off the Gateway owner thread.

        This worker is authorized only by the already validated receipt for
        ``recovery.old_client``. Its result is inert until a later owner poll
        validates and consumes it. A late or cancelled startup is fenced after
        the native call returns, never by blocking the owner on the stream lock.
        """

        stream = recovery.stream
        try:
            result = stream.reconnect_quote_v2_after_confirmed_stop(recovery.old_client, receipt)
            recovery.reconnected_client = getattr(stream, "_md_client", None)
            recovery.reconnect_succeeded = result is True
            if result is not True:
                recovery.reconnect_error = RuntimeError("ctp_md_reconnect_unconfirmed")
                try:
                    failure = stream.quote_v2_service_reconnect_failure
                except Exception:
                    failure = None
                # "precondition" or "start_raised:<exception class>" only.
                recovery.reconnect_failure = (
                    failure
                    if type(failure) is str and failure.isprintable() and len(failure) <= 96
                    else "start_unconfirmed"
                )
        except BaseException as exc:
            recovery.reconnected_client = getattr(stream, "_md_client", None)
            recovery.reconnect_error = exc
            recovery.reconnect_failure = f"start_worker_raised:{type(exc).__name__}"
        finally:
            if recovery.reconnect_cancelled.is_set() or time.monotonic() >= recovery.deadline:
                # The native startup method has returned, so its callback lock
                # is available. Keep a late successful client owned but fenced.
                with stream._md_callback_lock:
                    stream._managed_quote_clock_source_scope = None
                    stream._quote_v2_service_ready = False
                    stream._quote_v2_service_fail_closed = True
                    stream.state = ConnectionState.ERROR
                recovery.reconnect_fenced = True
            recovery.reconnect_done.set()

    @staticmethod
    def _start_source_recovery_reconnect_worker(
        recovery: _SourceRecovery,
        receipt: CtpNativeStopReceipt,
    ) -> bool:
        if recovery.reconnect_worker is not None or recovery.reconnect_done.is_set():
            return False
        worker = threading.Thread(
            target=_CtpQuoteV2RecoveryMixin._observe_source_recovery_reconnect,
            args=(recovery, receipt),
            name="ctp-md-source-reconnect-starter",
            daemon=True,
        )
        recovery.reconnect_worker = worker
        try:
            worker.start()
        except BaseException as exc:
            recovery.reconnect_error = exc
            recovery.reconnect_done.set()
            return False
        return True

    def _valid_reconnected_scope(
        self,
        recovery: _SourceRecovery,
        scope: CtpQuoteClockSourceScope,
    ) -> bool:
        stream = recovery.stream
        client = getattr(stream, "_md_client", None)
        try:
            client_generation = getattr(client, "connection_generation", None)
            current_scope = stream.get_quote_v2_service_ready_scope()
            stream_generation = getattr(stream, "_connection_generation", None)
            client_token = getattr(stream, "_md_client_token", None)
            callback_capability = getattr(stream, "_managed_quote_v2_callback_capability", None)
        except Exception:
            return False
        old_scope = recovery.old_scope
        return bool(
            type(scope) is CtpQuoteClockSourceScope
            and current_scope is scope
            and scope is not old_scope
            and scope._stream is stream
            and scope._stream_token is getattr(stream, "_managed_quote_v2_stream_token", None)
            and scope._client is client
            and client is not recovery.old_client
            and type(client_token) is int
            and scope._client_token == client_token
            and scope._client_token > old_scope._client_token
            and scope._callback_capability is callback_capability
            and type(client_generation) is int
            and scope._client_generation == client_generation
            and type(stream_generation) is int
            and scope.connection_generation == stream_generation
            and scope.connection_generation > recovery.old_stream_generation
            and scope.source == old_scope.source == "ctp.native.md"
            and scope.clock_source == old_scope.clock_source
            and scope._clock_source_callable is old_scope._clock_source_callable
            and scope.clock_source_session_id != old_scope.clock_source_session_id
            and scope.clock_domain_id != old_scope.clock_domain_id
            and stream.state is ConnectionState.AUTHENTICATED
            and stream.quote_v2_service_binding_matches() is True
            and frozenset(getattr(stream, "_quote_v2_subscription_metadata", {}))
            == recovery.symbols
        )

    def _start_source_recovery_reconnect(
        self, recovery: _SourceRecovery, receipt: CtpNativeStopReceipt
    ) -> None:
        """Start this attempt's replacement; its own deadline starts now."""

        recovery.state = "reconnecting"
        recovery.deadline = time.monotonic() + self._connect_timeout_seconds
        if not self._start_source_recovery_reconnect_worker(recovery, receipt):
            self._retry_source_recovery(recovery, "start_worker_unavailable")

    @staticmethod
    def _replacement_status(stream: CtpMarketStream) -> tuple[bool, ConnectionState]:
        """``(fail_closed, state)`` of the stream, read atomically.

        Only while no recovery worker is in native startup (it holds the lock).
        """

        with stream._md_callback_lock:
            return stream._quote_v2_service_fail_closed is True, stream.state

    @staticmethod
    def _source_recovery_worker_inflight(recovery: _SourceRecovery) -> bool:
        """A stop or start worker of this attempt has not returned yet."""

        return bool(
            (recovery.stop_worker is not None and not recovery.stop_done.is_set())
            or (recovery.reconnect_worker is not None and not recovery.reconnect_done.is_set())
        )

    def _fence_source_recovery_publication(self) -> None:
        self._source_scope = None
        for handle in self._active_handles.values():
            handle.queue.clear()
            handle.clock_events.clear()
            handle.source_epoch_reset_pending = False
            handle.source_epoch_reset_epoch = None

    def _retry_source_recovery(self, recovery: _SourceRecovery, reason: str) -> None:
        """Retry a failed attempt that is not a contract violation (defect 25).

        Publication stays revoked.  A worker still in native code is cancelled
        (a late replacement is fenced when it returns) and the next attempt
        starts once it has returned.
        """

        recovery.failure = reason
        recovery.failed_state = recovery.state
        self._fence_source_recovery_publication()
        if self._source_recovery_worker_inflight(recovery):
            recovery.reconnect_cancelled.set()
            recovery.state = "abandoning"
            return
        self._start_next_source_recovery_attempt(recovery)

    def _start_next_source_recovery_attempt(self, previous: _SourceRecovery) -> None:
        """Begin the attempt after ``previous`` failed (no worker of it runs).

        Its origin is the client bound to the stream (the failed replacement,
        stopped first) or, with none bound, the previous origin: its confirmed
        stop is reused, otherwise observed again.  The replacement starts
        after the backoff (:func:`_source_recovery_retry_delay`).
        """

        stream = previous.stream
        reason = previous.failure or "unknown"
        bound = getattr(stream, "_md_client", None)
        if (
            bound is not None
            and bound is not previous.old_client
            and bound is not previous.reconnected_client
        ):
            self._fail_source_recovery(reason="foreign_client_bound")
            return
        receipt = previous.stop_receipt
        reuse_stop = bool(
            bound is None
            and previous.stop_done.is_set()
            and previous.stop_error is None
            and not previous.stop_timed_out
            and type(receipt) is CtpNativeStopReceipt
            and receipt.complete is True
            and type(previous.old_client_generation) is int
            and receipt.connection_generation == previous.old_client_generation
        )
        if reuse_stop:
            if (
                stream.retain_quote_v2_stopped_client_for_retry(previous.old_client, receipt)
                is not True
            ):
                self._fail_source_recovery(reason="retry_retain_refused")
                return
            origin = previous.old_client
        else:
            origin = bound if bound is not None else previous.old_client
            # No worker runs: the stream lock is free.  The bound client's
            # callbacks can publish nothing until the next attempt detaches it.
            with stream._md_callback_lock:
                stream._managed_quote_clock_source_scope = None
                stream._quote_v2_service_ready = False
                stream._quote_v2_service_fail_closed = True
                stream.state = ConnectionState.ERROR
        stream_generation = getattr(stream, "_connection_generation", None)
        if type(stream_generation) is not int:
            self._fail_source_recovery(reason="stream_generation_invalid")
            return
        now = time.monotonic()
        delay = _source_recovery_retry_delay(previous.attempt)
        recovery = _SourceRecovery(
            stream=stream,
            old_client=origin,
            old_client_generation=previous.old_client_generation if reuse_stop else None,
            old_scope=previous.old_scope,
            old_stream_generation=stream_generation,
            symbols=previous.symbols,
            deadline=now + self._connect_timeout_seconds,
            state="retry_wait" if reuse_stop else "stopping",
            attempt=previous.attempt + 1,
            retry=True,
            retry_at=now + delay,
        )
        if reuse_stop:
            recovery.stop_receipt = receipt
            recovery.stop_done.set()
        self._native_client = origin
        self._source_recovery = recovery
        self._observe_recovery("transfer", previous, recovery, tuple(self._active_handles.values()))
        self._log_source_recovery_retry(previous, reason, delay)

    def _log_source_recovery_retry(
        self, failed: _SourceRecovery, reason: str, delay: float
    ) -> None:
        now = time.monotonic()
        last = self._recovery_retry_logged_at
        if last is not None and now - last < getattr(
            _provider_module(),
            "_SOURCE_RECOVERY_LOG_INTERVAL_SECONDS",
            _SOURCE_RECOVERY_LOG_INTERVAL_SECONDS,
        ):
            self._recovery_retry_suppressed += 1
            return
        suppressed = self._recovery_retry_suppressed
        self._recovery_retry_logged_at = now
        self._recovery_retry_suppressed = 0
        _logger.warning(
            "CTP market source recovery attempt %d failed in state %s (reason=%s); "
            "retrying in %g s (%d failed attempts not logged since the last line)",
            failed.attempt,
            failed.failed_state or failed.state,
            reason,
            delay,
            suppressed,
        )

    def _fail_source_recovery(
        self,
        stream: CtpMarketStream | None = None,
        *,
        reason: str = "contract_violation",
    ) -> None:
        """Fail the recovery for good: a contract violation (defect 25 list).

        Closed until the provider is closed: the source binding or symbol set
        changed under it, an invalid stop receipt or a stream refusing a
        proven-safe step, an inconsistent replacement, a replacement refused
        by the venue or a protocol check, or an invalid new scope or epoch.
        """

        recovery = self._source_recovery
        self._observe_recovery("fail", recovery, tuple(self._active_handles.values()))
        if recovery is not None:
            if recovery.state != "failed":
                _logger.error(
                    "CTP market source recovery failed in state %s (reason=%s, attempt=%d); "
                    "the MD session stays closed until the provider is closed",
                    recovery.state,
                    reason,
                    recovery.attempt,
                )
            if recovery.reconnect_worker is not None and not recovery.reconnect_done.is_set():
                self._fail_source_recovery_without_stream_lock(recovery)
                return
            stream = recovery.stream
            recovery.state = "failed"
        if stream is None:
            return
        self._source_scope = None
        for handle in self._active_handles.values():
            handle.queue.clear()
            handle.source_epoch_reset_pending = False
            handle.source_epoch_reset_epoch = None
        with stream._md_callback_lock:
            stream._managed_quote_clock_source_scope = None
            stream._quote_v2_service_ready = False
            stream._quote_v2_service_fail_closed = True
            stream.state = ConnectionState.ERROR

    def _fail_source_recovery_without_stream_lock(
        self,
        recovery: _SourceRecovery,
    ) -> None:
        """Fence provider publication while a startup worker owns stream lock."""

        recovery.reconnect_cancelled.set()
        recovery.state = "failed"
        self._source_scope = None
        for handle in self._active_handles.values():
            handle.queue.clear()
            handle.source_epoch_reset_pending = False
            handle.source_epoch_reset_epoch = None
