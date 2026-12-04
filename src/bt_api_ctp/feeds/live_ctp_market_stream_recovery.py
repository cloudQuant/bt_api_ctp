"""Quote-v2 readiness, clock scope, and source-recovery mixin for ``CtpMarketStream``.

Split from ``live_ctp_feed.py`` so quote-v2 service readiness, topic epoching,
clock source scoping, and confirmed-stop recovery handoffs live in a focused module.
"""

from __future__ import annotations

import os
from typing import Any
from uuid import uuid4

from bt_api_ctp.containers.ctp.ctp_ticker import CtpTickerData
from bt_api_ctp.ctp import client as ctp_client
from bt_api_ctp.feeds.base_stream import ConnectionState

from .live_ctp_helpers import (
    _CTP_MANAGED_QUOTE_V2_RECEIPT_SEAL,
    _CTP_MONOTONIC_CLOCK_SOURCE,
    _CTP_QUOTE_CLOCK_SOURCE_SCOPE_SEAL,
    _MAX_CTP_QUOTE_V2_RETIRED_SYMBOLS,
    CtpMarketStreamSubscriptionError,
    CtpQuoteClockSourceScope,
    _CtpManagedQuoteV2Receipt,
    _gateway_market_stream_writer,
    _get_monotonic_ns,
    _is_current_ctp_quote_clock_source_scope,
)


class _CtpMarketStreamRecoveryMixin:
    """Quote-v2 readiness, clock scoping, and source recovery helpers."""

    @staticmethod
    def _quote_v2_metadata(value: Any) -> dict[str, Any]:
        """Copy explicit externally supplied V2 diagnostic fields.

        These values remain useful on direct/offline diagnostic rows, but are
        not proof of native source identity or clock qualification. Managed
        native callbacks replace caller-provided source, clock, quality and
        freshness claims with the active producer scope and conservative
        unknown values.
        """

        if not isinstance(value, dict):
            return {}
        names = (
            "asset_type",
            "product_class",
            "contract_type",
            "option_type",
            "underlying_instrument",
            "strike_price",
            "rules_hash",
            "clock_domain_id",
            "source",
            "source_clock_quality",
            "receive_clock_quality",
            "source_clock_error_ms",
            "receive_clock_error_ms",
            "freshness_verified",
        )
        return {name: value[name] for name in names if name in value}

    @staticmethod
    def _topic_symbols(topic: Any) -> list[str]:
        if not isinstance(topic, dict) or topic.get("topic") not in {
            "tick",
            "ticker",
            "depth",
        }:
            return []
        values = [topic.get("symbol", "")]
        listed = topic.get("symbol_list", [])
        if isinstance(listed, (list, tuple, set, frozenset)):
            values.extend(listed)
        return [str(value).strip() for value in values if str(value).strip()]

    def _register_quote_v2_topics(self, topics: Any) -> list[str]:
        records = [
            (instrument, topic)
            for topic in (topics or [])
            for instrument in self._topic_symbols(topic)
        ]
        if not records:
            return []
        if any(instrument in self._retired_quote_v2_subscriptions for instrument, _ in records):
            raise CtpMarketStreamSubscriptionError("CTP_MD_RESUBSCRIBE_REQUIRES_FRESH_STREAM")
        new_instruments = {
            instrument
            for instrument, _ in records
            if instrument not in self._quote_v2_subscription_metadata
        }
        if new_instruments and (
            self._quote_v2_additions_fenced_client_token is not None
            or len(self._retired_quote_v2_subscriptions) >= _MAX_CTP_QUOTE_V2_RETIRED_SYMBOLS
        ):
            if self._quote_v2_additions_fenced_client_token is None:
                self._quote_v2_additions_fenced_client_token = self._md_client_token
            raise CtpMarketStreamSubscriptionError("CTP_MD_RETIRED_SUBSCRIPTION_LIMIT")

        # The epoch identifies the active native MD subscription generation,
        # not an individual Hub key registration. Additional instruments join
        # that generation so already-published events remain valid while a
        # multi-key consumer finishes its startup subscriptions. Reconnects
        # advance and retag the complete active set in
        # ``_advance_quote_v2_subscription_epoch``.
        if self._subscription_epoch <= 0:
            self._subscription_epoch = 1
        epoch = self._subscription_epoch
        instruments: list[str] = []
        for instrument, topic in records:
            metadata = dict(self._quote_v2_default_metadata)
            metadata.update(self._quote_v2_metadata_by_instrument.get(instrument, {}))
            metadata.update(self._quote_v2_metadata(topic.get("quote_v2")))
            metadata.update(self._quote_v2_metadata(topic))
            metadata["subscription_epoch"] = epoch
            self._quote_v2_subscription_metadata[instrument] = metadata
            if instrument not in instruments:
                instruments.append(instrument)
        return instruments

    def _advance_quote_v2_subscription_epoch(self) -> None:
        """Fence all active instruments when a client reconnects.

        The CTP callback does not carry a subscription identifier.  Retagging
        every active instrument before its reconnect subscription makes a
        delayed quote from the previous client distinguishable to downstream
        consumers without pretending that the source itself supplied that
        proof.
        """

        if not self._quote_v2_subscription_metadata:
            return
        self._subscription_epoch += 1
        for metadata in self._quote_v2_subscription_metadata.values():
            metadata["subscription_epoch"] = self._subscription_epoch

    def _advance_quote_v2_connection_generation(self, *, advance_subscription_epoch: bool) -> None:
        """Start a new stream-local quote generation.

        CTP's native generation belongs to one ``MdClient`` instance, whereas
        the public quote stream can outlive several client instances.  This
        helper makes both an explicit reconnect and an in-place native
        reconnect a hard volume/cohort boundary.
        """

        self._connection_generation += 1
        self._ingest_seq = 0
        self._managed_quote_clock_source_scope = None
        if advance_subscription_epoch:
            self._advance_quote_v2_subscription_epoch()

    def _issue_quote_clock_source_scope(
        self,
        *,
        client: Any,
        client_token: int,
        client_generation: int,
        callback_capability: object,
    ) -> CtpQuoteClockSourceScope | None:
        """Issue a source identity after the exact native MD login session."""

        try:
            current_client_generation = getattr(client, "connection_generation", None)
        except Exception:
            current_client_generation = None
        if (
            self._md_client is not client
            or self._md_client_token != client_token
            or self._managed_quote_v2_callback_capability is not callback_capability
            or type(client_generation) is not int
            or client_generation <= 0
            or current_client_generation != client_generation
        ):
            self._managed_quote_clock_source_scope = None
            return None
        session_id = uuid4().hex
        clock_source = _CTP_MONOTONIC_CLOCK_SOURCE
        scope = CtpQuoteClockSourceScope(
            source="ctp.native.md",
            clock_domain_id=(f"ctp-md-process:{os.getpid()}:monotonic:{session_id}"),
            clock_source_session_id=session_id,
            clock_source=str(clock_source),
            connection_generation=int(self._connection_generation or 0),
            _seal=_CTP_QUOTE_CLOCK_SOURCE_SCOPE_SEAL,
            _stream=self,
            _stream_token=self._managed_quote_v2_stream_token,
            _client=client,
            _client_token=int(client_token),
            _client_generation=client_generation,
            _callback_capability=callback_capability,
            _clock_source_callable=_get_monotonic_ns(),
        )
        self._managed_quote_clock_source_scope = scope
        return scope

    def get_quote_clock_source_scope(self) -> CtpQuoteClockSourceScope | None:
        """Return current native MD source identity after login, or ``None``.

        The returned object is an opaque, immutable producer identity.  Its
        fields describe the source/session and monotonic implementation only;
        callers still need their own run-owned mapping to qualify exchange
        timestamps or freshness.
        """

        with self._md_callback_lock:
            scope = self._managed_quote_clock_source_scope
            if not _is_current_ctp_quote_clock_source_scope(
                scope,
                self,
                require_authenticated=True,
            ):
                return None
            return scope

    @_gateway_market_stream_writer
    def enable_quote_v2_service_readiness(self) -> bool:
        """Enable the stricter readiness gate for the managed market provider."""

        with self._md_callback_lock:
            if (
                self._has_connected_once
                or self._md_client is not None
                or self.state is not ConnectionState.DISCONNECTED
                or not self._quote_v2_subscription_metadata
            ):
                return False
            self._quote_v2_service_readiness_enabled = True
            self._quote_v2_service_ready = False
            self._quote_v2_service_fail_closed = False
            self._quote_v2_service_recovery_required = False
            self._quote_v2_service_login_generation = None
            self._quote_v2_service_required_symbols = set(self._quote_v2_subscription_metadata)
            self._quote_v2_service_acknowledged_symbols.clear()
            self._quote_v2_service_symbol_request_ids.clear()
            self._quote_v2_service_completed_request_ids.clear()
            self._quote_v2_service_pending_addition_symbols.clear()
            self._quote_v2_service_pending_addition_request_ids.clear()
            self._quote_v2_service_config_binding = (
                self.md_front,
                self.broker_id,
                self.user_id,
                self.password,
                self.ctp_env_name,
                self.ctp_env_profile,
                self.ctp_env_readiness,
                self.asset_type,
            )
            return True

    @property
    def quote_v2_service_recovery_required(self) -> bool:
        with self._md_callback_lock:
            return self._quote_v2_service_recovery_required

    @property
    def quote_v2_out_of_order_dropped(self) -> int:
        """Ticks dropped as out of order within their scope (a count only)."""

        with self._md_callback_lock:
            return self._quote_v2_out_of_order_dropped

    @property
    def quote_v2_service_fail_closed(self) -> bool:
        with self._md_callback_lock:
            return self._quote_v2_service_fail_closed

    def quote_v2_service_binding_matches(self) -> bool:
        """Check immutable configured source identity without exposing secrets."""

        with self._md_callback_lock:
            binding = self._quote_v2_service_config_binding
            if type(binding) is not tuple or len(binding) != 8:
                return False
            return (
                self.md_front == binding[0]
                and self.broker_id == binding[1]
                and self.user_id == binding[2]
                and self.password is binding[3]
                and self.ctp_env_name == binding[4]
                and self.ctp_env_profile == binding[5]
                and self.ctp_env_readiness == binding[6]
                and self.asset_type == binding[7]
            )

    def get_quote_v2_service_ready_scope(self) -> CtpQuoteClockSourceScope | None:
        """Return a source scope only after login, ACK set, and a fresh tick."""

        with self._md_callback_lock:
            if (
                not self._quote_v2_service_readiness_enabled
                or not self._quote_v2_service_ready
                or self._quote_v2_service_fail_closed
                or self._quote_v2_service_recovery_required
                or not self._quote_v2_service_ack_set_complete_locked()
            ):
                return None
            scope = self._managed_quote_clock_source_scope
            if not _is_current_ctp_quote_clock_source_scope(
                scope,
                self,
                require_authenticated=True,
            ):
                return None
            return scope

    def _quote_v2_service_ack_set_complete_locked(self) -> bool:
        required = self._quote_v2_service_required_symbols
        if not required or not required.issubset(self._quote_v2_service_acknowledged_symbols):
            return False
        request_ids = {self._quote_v2_service_symbol_request_ids.get(symbol) for symbol in required}
        return None not in request_ids and request_ids.issubset(
            self._quote_v2_service_completed_request_ids
        )

    def is_quote_v2_service_symbol_ready(self, symbol: str) -> bool:
        with self._md_callback_lock:
            return (
                type(symbol) is str
                and bool(symbol)
                and self._quote_v2_service_readiness_enabled
                and self._quote_v2_service_ready
                and not self._quote_v2_service_fail_closed
                and not self._quote_v2_service_recovery_required
                and symbol in self._quote_v2_service_required_symbols
                and symbol in self._quote_v2_service_acknowledged_symbols
                and self._quote_v2_service_symbol_request_ids.get(symbol)
                in self._quote_v2_service_completed_request_ids
                and self.get_quote_v2_service_ready_scope() is not None
            )

    @_gateway_market_stream_writer
    def detach_quote_v2_client_for_recovery(self, expected_client: Any) -> bool:
        """Fence a disconnected client while retaining its exact native owner."""

        with self._md_callback_lock:
            if (
                not self._quote_v2_service_readiness_enabled
                or not self._quote_v2_service_recovery_required
                or self._quote_v2_service_fail_closed
                or expected_client is None
                or self._md_client is not expected_client
                or self._legacy_md_starting is not None
                or self._legacy_md_stop_owner is not None
                or self._quote_v2_service_recovery_stopped_client is not None
                or (
                    self._gateway_md_stream_binding is not None
                    and (
                        self._gateway_md_starting is not None
                        or self._gateway_md_stopping is not None
                        or self._gateway_md_subscription_writers
                    )
                )
            ):
                return False
            try:
                stopped_generation = getattr(expected_client, "connection_generation", None)
            except Exception:
                return False
            if type(stopped_generation) is not int or stopped_generation <= 0:
                return False
            self._md_client_token += 1
            self._managed_quote_v2_callback_capability = None
            self._managed_quote_clock_source_scope = None
            self._md_client = None
            self._observed_client_generation = None
            self._quote_v2_service_ready = False
            self._quote_v2_service_scope_issued = False
            self._quote_v2_service_login_generation = None
            self._quote_v2_service_required_symbols = set(self._quote_v2_subscription_metadata)
            self._quote_v2_service_acknowledged_symbols.clear()
            self._quote_v2_service_symbol_request_ids.clear()
            self._quote_v2_service_completed_request_ids.clear()
            self._quote_v2_service_pending_addition_symbols.clear()
            self._quote_v2_service_pending_addition_request_ids.clear()
            self._quote_v2_service_recovery_stopped_client = expected_client
            self._quote_v2_service_recovery_stopped_generation = stopped_generation
            self.state = ConnectionState.DISCONNECTED
            return True

    @_gateway_market_stream_writer
    def reconnect_quote_v2_after_confirmed_stop(
        self,
        expected_client: Any,
        receipt: Any,
    ) -> bool:
        """Start one fresh MD client only after the exact old client is stopped."""

        receipt_type = getattr(ctp_client, "CtpNativeStopReceipt", None)
        with self._md_callback_lock:
            self._quote_v2_service_reconnect_failure = "precondition"
            old_generation = self._quote_v2_service_recovery_stopped_generation
            if (
                receipt_type is None
                or type(receipt) is not receipt_type
                or receipt.complete is not True
                or receipt.native_released is not True
                or receipt.thread_alive is not False
                or receipt.timed_out is not False
                or (receipt.join_required and receipt.join_completed is not True)
                or type(old_generation) is not int
                or type(receipt.connection_generation) is not int
                or receipt.connection_generation != old_generation
                or self._quote_v2_service_recovery_stopped_client is not expected_client
                or self._quote_v2_service_recovery_required is not True
                or self._quote_v2_service_fail_closed
                or self._legacy_md_starting is not None
                or self._legacy_md_stop_owner is not None
                or self._md_client is not None
                or self.state is not ConnectionState.DISCONNECTED
                or not self.quote_v2_service_binding_matches()
            ):
                return False
            self._quote_v2_service_recovery_required = False
            self._quote_v2_service_reconnect_authorized = True
            self._quote_v2_service_reconnect_failure = None
        try:
            self.connect()
        except Exception as exc:
            with self._md_callback_lock:
                self._quote_v2_service_reconnect_failure = f"start_raised:{type(exc).__name__}"
                self._quote_v2_service_reconnect_authorized = False
                if self._md_client is None:
                    # MdClient construction failed before a replacement was
                    # bound. Preserve the exact old-client stop identity so
                    # the provider can close this wrapper without another
                    # native start or stop attempt.
                    self._quote_v2_service_recovery_stopped_client = expected_client
                    self._quote_v2_service_recovery_stopped_generation = old_generation
                    self._quote_v2_service_recovery_required = True
                else:
                    self._quote_v2_service_recovery_stopped_client = None
                    self._quote_v2_service_recovery_stopped_generation = None
                self._quote_v2_service_fail_closed = True
                self._quote_v2_service_ready = False
                self._managed_quote_clock_source_scope = None
                self.state = ConnectionState.ERROR
            return False
        with self._md_callback_lock:
            self._quote_v2_service_recovery_stopped_client = None
            self._quote_v2_service_recovery_stopped_generation = None
        return True

    @_gateway_market_stream_writer
    def normalize_quote_v2_reconnect_construction_failure(
        self,
        expected_client: Any,
        receipt: Any,
    ) -> bool:
        """Close a failed replacement wrapper using its exact old-stop receipt.

        This path is valid only when replacement construction failed before a
        new client was bound. It stops the Python feed loop and normalizes the
        stream through ``disconnect``; it never starts or stops a native client.
        """

        receipt_type = getattr(ctp_client, "CtpNativeStopReceipt", None)
        with self._md_callback_lock:
            stopped_generation = self._quote_v2_service_recovery_stopped_generation
            if (
                receipt_type is None
                or type(receipt) is not receipt_type
                or receipt.complete is not True
                or receipt.native_released is not True
                or receipt.thread_alive is not False
                or receipt.timed_out is not False
                or (receipt.join_required and receipt.join_completed is not True)
                or type(stopped_generation) is not int
                or type(receipt.connection_generation) is not int
                or receipt.connection_generation != stopped_generation
                or self._quote_v2_service_recovery_stopped_client is not expected_client
                or getattr(expected_client, "connection_generation", None) != stopped_generation
                or self._quote_v2_service_recovery_required is not True
                or self._quote_v2_service_reconnect_authorized is not False
                or self._quote_v2_service_fail_closed is not True
                or self._quote_v2_service_ready is not False
                or self._legacy_md_starting is not None
                or self._legacy_md_stop_owner is not None
                or self._md_client is not None
                or self.state not in (ConnectionState.ERROR, ConnectionState.DISCONNECTED)
            ):
                return False
            self._running = False
            self.disconnect()
            return (
                self.state is ConnectionState.DISCONNECTED
                and self._md_client is None
                and self._running is False
            )

    @_gateway_market_stream_writer
    def finalize_quote_v2_confirmed_stop(
        self,
        expected_client: Any,
        receipt: Any,
        *,
        expected_generation: int,
    ) -> bool:
        """Release a retained client from an exact, complete stop receipt.

        The original disconnect must have returned a typed receipt for this
        exact client. A later complete receipt can then normalize local stream
        state without issuing another native stop or receipt call.
        """

        receipt_type = getattr(ctp_client, "CtpNativeStopReceipt", None)
        with self._md_callback_lock:
            try:
                client_generation = getattr(expected_client, "connection_generation", None)
            except Exception:
                return False
            attempt_receipt = self._quote_v2_stop_attempt_receipt
            valid = bool(
                receipt_type is not None
                and expected_client is not None
                and type(expected_generation) is int
                and expected_generation >= 0
                and type(client_generation) is int
                and client_generation == expected_generation
                and self._quote_v2_service_readiness_enabled is True
                and self._md_client is expected_client
                and self._quote_v2_stop_attempt_client is expected_client
                and type(self._quote_v2_stop_attempt_generation) is int
                and self._quote_v2_stop_attempt_generation == expected_generation
                and type(attempt_receipt) is receipt_type
                and type(attempt_receipt.connection_generation) is int
                and attempt_receipt.connection_generation == expected_generation
                and not (
                    attempt_receipt.complete is True
                    and attempt_receipt.native_released is True
                    and attempt_receipt.thread_alive is False
                    and attempt_receipt.timed_out is False
                    and type(attempt_receipt.join_required) is bool
                    and (
                        not attempt_receipt.join_required or attempt_receipt.join_completed is True
                    )
                )
                and type(receipt) is receipt_type
                and receipt.complete is True
                and receipt.native_released is True
                and receipt.thread_alive is False
                and receipt.timed_out is False
                and type(receipt.join_required) is bool
                and (not receipt.join_required or receipt.join_completed is True)
                and type(receipt.connection_generation) is int
                and receipt.connection_generation == expected_generation
                and self._running is False
                and self.state is ConnectionState.ERROR
                and self._legacy_md_starting is None
                and self._gateway_md_starting is None
                and self._gateway_md_stopping is None
                and self._gateway_md_subscription_writers == 0
            )
            if not valid:
                return False
            if self._gateway_md_stream_binding is None:
                if (
                    self._legacy_md_stop_owner is not expected_client
                    or self._legacy_md_stop_attempted is not True
                ):
                    return False
            elif self._legacy_md_stop_owner is not None:
                return False

            # The native release is proven. Fence callbacks before dropping
            # the exact client and its retained stop-attempt identity.
            self._md_client_token += 1
            self._managed_quote_v2_callback_capability = None
            self._managed_quote_clock_source_scope = None
            self._observed_client_generation = None
            self._quote_v2_service_ready = False
            self._quote_v2_service_scope_issued = False
            self._quote_v2_service_login_generation = None
            self._quote_v2_service_acknowledged_symbols.clear()
            self._quote_v2_service_symbol_request_ids.clear()
            self._quote_v2_service_completed_request_ids.clear()
            self._quote_v2_service_pending_addition_symbols.clear()
            self._quote_v2_service_pending_addition_request_ids.clear()
            self._md_client = None
            self._legacy_md_stop_owner = None
            self._legacy_md_stop_attempted = False
            self._quote_v2_stop_attempt_client = None
            self._quote_v2_stop_attempt_generation = None
            self._quote_v2_stop_attempt_receipt = None
            self._gateway_md_stopping = None
            self._running = False
            self.state = ConnectionState.DISCONNECTED
            return self._md_client is None and self.state is ConnectionState.DISCONNECTED

    @property
    def quote_v2_service_reconnect_failure(self) -> str | None:
        """Finite reason of the last refused or failed recovery reconnect."""

        with self._md_callback_lock:
            return self._quote_v2_service_reconnect_failure

    @staticmethod
    def _confirmed_native_stop_receipt(receipt: Any) -> bool:
        receipt_type = getattr(ctp_client, "CtpNativeStopReceipt", None)
        return bool(
            receipt_type is not None
            and type(receipt) is receipt_type
            and receipt.complete is True
            and receipt.native_released is True
            and receipt.thread_alive is False
            and receipt.timed_out is False
            and (not receipt.join_required or receipt.join_completed is True)
            and type(receipt.connection_generation) is int
            and receipt.connection_generation >= 0
        )

    @_gateway_market_stream_writer
    def retain_quote_v2_stopped_client_for_retry(self, expected_client: Any, receipt: Any) -> bool:
        """Hold one confirmed-stopped client as the origin of a recovery retry.

        Iteration 62, defect 25: a failed recovery attempt is retried from the
        exact client whose own stop ``receipt`` confirms.  A failed replacement
        still bound here is detached only now, after its stop, so the
        generation retained is the one that stop froze; a client already
        detached (the lost one, or the origin of a replacement whose start
        failed before binding) must be the retained stop identity.  The
        stream is then fenced exactly like a failed replacement construction
        (no client, the stop identity retained, recovery still required,
        nothing published) until :meth:`rearm_quote_v2_reconnect_after_confirmed_stop`
        or a close (:meth:`normalize_quote_v2_reconnect_construction_failure`).
        """

        with self._md_callback_lock:
            if (
                not self._quote_v2_service_readiness_enabled
                or expected_client is None
                or not self._confirmed_native_stop_receipt(receipt)
                or self._legacy_md_starting is not None
                or self._legacy_md_stop_owner is not None
                or (
                    self._gateway_md_stream_binding is not None
                    and (
                        self._gateway_md_starting is not None
                        or self._gateway_md_stopping is not None
                        or self._gateway_md_subscription_writers
                    )
                )
            ):
                return False
            generation = receipt.connection_generation
            try:
                client_generation = getattr(expected_client, "connection_generation", None)
            except Exception:
                return False
            if type(client_generation) is not int or client_generation != generation:
                return False
            if self._md_client is None:
                previous = self._quote_v2_service_recovery_stopped_generation
                if (
                    self._quote_v2_service_recovery_stopped_client is not expected_client
                    or type(previous) is not int
                    or generation < previous
                ):
                    return False
            elif self._md_client is not expected_client:
                return False
            self._md_client_token += 1
            self._managed_quote_v2_callback_capability = None
            self._managed_quote_clock_source_scope = None
            self._md_client = None
            self._observed_client_generation = None
            self._quote_v2_service_ready = False
            self._quote_v2_service_scope_issued = False
            self._quote_v2_service_login_generation = None
            self._quote_v2_service_required_symbols = set(self._quote_v2_subscription_metadata)
            self._quote_v2_service_acknowledged_symbols.clear()
            self._quote_v2_service_symbol_request_ids.clear()
            self._quote_v2_service_completed_request_ids.clear()
            self._quote_v2_service_pending_addition_symbols.clear()
            self._quote_v2_service_pending_addition_request_ids.clear()
            self._quote_v2_service_recovery_stopped_client = expected_client
            self._quote_v2_service_recovery_stopped_generation = generation
            self._quote_v2_service_recovery_required = True
            self._quote_v2_service_reconnect_authorized = False
            self._quote_v2_service_fail_closed = True
            self.state = ConnectionState.ERROR
            return True

    @_gateway_market_stream_writer
    def rearm_quote_v2_reconnect_after_confirmed_stop(
        self, expected_client: Any, receipt: Any
    ) -> bool:
        """Reopen a retained, fenced stream for one more recovery reconnect.

        Valid only in the state :meth:`retain_quote_v2_stopped_client_for_retry`
        (or a failed replacement construction) leaves, for the exact retained
        client and its receipt, with the configured source binding unchanged.
        It starts nothing itself; :meth:`reconnect_quote_v2_after_confirmed_stop`
        follows.
        """

        with self._md_callback_lock:
            stopped_generation = self._quote_v2_service_recovery_stopped_generation
            if (
                not self._confirmed_native_stop_receipt(receipt)
                or type(stopped_generation) is not int
                or receipt.connection_generation != stopped_generation
                or expected_client is None
                or self._quote_v2_service_recovery_stopped_client is not expected_client
                or self._quote_v2_service_recovery_required is not True
                or self._quote_v2_service_reconnect_authorized is not False
                or self._quote_v2_service_fail_closed is not True
                or self._quote_v2_service_ready is not False
                or self._legacy_md_starting is not None
                or self._legacy_md_stop_owner is not None
                or self._managed_quote_v2_subscription_failed
                or self._md_client is not None
                or self.state not in (ConnectionState.ERROR, ConnectionState.DISCONNECTED)
                or not self.quote_v2_service_binding_matches()
            ):
                return False
            self._quote_v2_service_fail_closed = False
            self.state = ConnectionState.DISCONNECTED
            return True

    def _is_current_md_callback(self, client: Any, client_token: int | None) -> bool:
        """Return whether a callback still belongs to the active MD client."""

        return client is self._md_client and client_token == self._md_client_token

    def _attach_managed_quote_v2_receipt(self, row: CtpTickerData) -> None:
        """Bind one native callback row to this stream without self-qualifying it.

        The raw CTP callback itself does not establish the calibration and
        rules evidence needed for execution.  The receipt therefore carries
        a managed producer identity and lifecycle fence while explicitly
        withholding every qualification fact.  Public metadata can be useful
        for diagnostics, but it cannot alter this receipt.
        """

        scope = self._managed_quote_clock_source_scope
        if not _is_current_ctp_quote_clock_source_scope(
            scope,
            self,
            require_authenticated=False,
        ):
            return
        row._managed_quote_v2_receipt = _CtpManagedQuoteV2Receipt(
            _seal=_CTP_MANAGED_QUOTE_V2_RECEIPT_SEAL,
            _stream=self,
            _stream_token=self._managed_quote_v2_stream_token,
            _ticker=row,
            symbol=str(row.get_symbol_name() or "").strip(),
            connection_generation=scope.connection_generation,
            subscription_epoch=int(row.subscription_epoch or 0),
            ingest_seq=int(row.ingest_seq or 0),
            source=scope.source,
            rules_hash="",
            clock_domain_id=scope.clock_domain_id,
            clock_source_session_id=scope.clock_source_session_id,
            source_clock_quality="unknown",
            receive_clock_quality="unknown",
            source_clock_error_ms=None,
            receive_clock_error_ms=None,
            freshness_verified=False,
            execution_qualified=False,
            clock_source_scope=scope,
        )
