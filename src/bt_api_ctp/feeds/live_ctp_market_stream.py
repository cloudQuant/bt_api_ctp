"""Real-time CTP market data stream (``CtpMarketStream``).

Split from ``live_ctp_feed.py`` so MD connection lifecycle, native tick/login/
subscribe callbacks, and topic subscriptions live in a dedicated module.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from typing import Any

from bt_api_ctp.containers.ctp.ctp_ticker import CtpTickerData
from bt_api_ctp.ctp import client as ctp_client
from bt_api_ctp.feeds.base_stream import BaseDataStream, ConnectionState
from bt_api_ctp.trusted_flow import flow_options, trusted_flow

from .live_ctp_helpers import (
    _MAX_CTP_QUOTE_V2_RETIRED_SYMBOLS,
    CtpQuoteClockSourceScope,
    CtpVolumeDeltaTracker,
    _as_bool,
    _gateway_market_stream_writer,
    _gateway_market_subscription_writer,
    _GatewayStreamPreflightRejection,
    _get_ctp_field_to_dict,
    _get_flow_binding,
    _get_monotonic_ns,
    _is_current_ctp_quote_clock_source_scope,
    _resolve_ctp_runtime_kwargs,
    _validate_ctp_quote,
)
from .live_ctp_market_stream_recovery import _CtpMarketStreamRecoveryMixin


class CtpMarketStream(_CtpMarketStreamRecoveryMixin, BaseDataStream):
    def __init__(self, data_queue: Any = None, **kwargs: Any) -> None:
        super().__init__(data_queue, **kwargs)
        resolved_kwargs, self.ctp_env_name = _resolve_ctp_runtime_kwargs(kwargs)
        self._trusted_flow = trusted_flow(
            resolved_kwargs.get("trusted_flow_root"), resolved_kwargs.get("flow_account_scope")
        )
        self.ctp_env_profile = resolved_kwargs.get("ctp_env_profile", self.ctp_env_name)
        self.ctp_env_readiness = resolved_kwargs.get("ctp_env_readiness", "unknown")
        self.md_front = resolved_kwargs.get("md_front", "")
        self.broker_id = resolved_kwargs.get("broker_id", "")
        self.user_id = resolved_kwargs.get("user_id", "")
        self.password = resolved_kwargs.get("password", "")
        self.topics = resolved_kwargs.get("topics", [])
        # A CTP MD feed can carry options and futures in one subscription.  A
        # default of FUTURE would silently mislabel the option legs, so an
        # omitted identity stays explicit and conservative instead.
        self.asset_type = str(resolved_kwargs.get("asset_type") or "UNKNOWN")
        # SimNow MD fronts answer the login with RequestID 0 and empty account
        # fields.  ``MdClient`` accepts that only when asked to and then opens
        # market subscriptions without producing an execution identity, so
        # this stays opt-in for market-data-only consumers.
        self._allow_zero_md_login_response = _as_bool(
            resolved_kwargs.get("allow_zero_md_login_response"), default=False
        )
        self._md_client = None
        self._ingest_seq = 0
        # The native client generation resets when a new ``MdClient`` object
        # is constructed.  Keep a stream-local, monotonically increasing
        # generation as the externally visible boundary instead.
        self._observed_client_generation: int | None = None
        self._connection_generation = 0
        self._md_callback_lock = threading.RLock()
        self._gateway_md_install_lock = threading.Lock()
        self._gateway_md_active_writers = 0
        self._gateway_md_stream_binding = None
        self._gateway_md_writer_local = threading.local()
        # A start can block in vendor code.  Keep its client owned and
        # callbacks fenced instead of blocking disconnect on another lock.
        self._gateway_md_starting = None
        self._gateway_md_stopping = None
        # The direct path performs subscribe/start outside the callback lock.
        # Keep an exact client/token reservation so a close can fence that
        # work without racing an API that has not yet been created.
        self._legacy_md_starting = None
        # The legacy direct path has no shared stop coordinator. Keep its
        # exact client here from the first stop request until a complete
        # native receipt is observed; an incomplete or raised stop is never
        # replayed by this stream. The attempt bit distinguishes a callback
        # reentry preflight from a stop whose outcome is already uncertain.
        self._legacy_md_stop_owner = None
        self._legacy_md_stop_attempted = False
        # Retain the exact stop attempt when its receipt is incomplete. The
        # provider may later observe a complete receipt for the same client
        # generation and request local normalization without replaying stop.
        self._quote_v2_stop_attempt_client = None
        self._quote_v2_stop_attempt_generation = None
        self._quote_v2_stop_attempt_receipt = None
        self._gateway_md_subscription_writers = 0
        self._md_client_token = 0
        # A callback closure receives this opaque capability only from
        # ``connect``.  Direct test seams and caller-invoked private methods
        # may still emit diagnostic rows, but cannot issue a managed receipt.
        self._managed_quote_v2_callback_capability: object | None = None
        self._managed_quote_v2_stream_token = object()
        self._managed_quote_clock_source_scope: CtpQuoteClockSourceScope | None = None
        self._managed_quote_v2_subscription_failed = False
        self._volume_tracker = CtpVolumeDeltaTracker()
        # Ticks dropped because they were not after the last tick of their
        # scope (a count only; no values).
        self._quote_v2_out_of_order_dropped = 0
        self._subscription_epoch = 0
        self._quote_v2_default_metadata = self._quote_v2_metadata(
            resolved_kwargs.get("quote_v2_metadata")
        )
        raw_metadata_by_instrument = resolved_kwargs.get("quote_v2_metadata_by_instrument")
        self._quote_v2_metadata_by_instrument = {
            str(instrument): self._quote_v2_metadata(metadata)
            for instrument, metadata in (
                raw_metadata_by_instrument.items()
                if isinstance(raw_metadata_by_instrument, dict)
                else ()
            )
            if str(instrument)
        }
        self._quote_v2_subscription_metadata: dict[str, dict[str, Any]] = {}
        # Native subscribe calls can fail after the API may have partially
        # accepted a request. Keep those symbols explicitly recorded until
        # the owner stops this MD session; metadata rollback alone is not
        # evidence that the native session has no such subscription.
        self._ambiguous_quote_v2_subscriptions: set[str] = set()
        # CTP quote callbacks carry no per-subscription token. Once a symbol
        # has been removed, a late callback cannot be distinguished from a
        # callback for a later subscription on this same native client.
        # Retain a bounded tombstone until a distinct MdClient authenticates
        # and receives a source scope; its old callbacks are fenced by token.
        self._retired_quote_v2_subscriptions: dict[str, int] = {}
        # If tombstone capacity is exhausted, prohibit new symbols on this
        # client but keep allowing existing symbols to unsubscribe so normal
        # Hub shutdown can still release every handle and stop the session.
        self._quote_v2_additions_fenced_client_token: int | None = None
        self._has_connected_once = False
        # The ServiceMarket adapter opts into a stricter readiness contract:
        # exact current-client login, successful per-symbol CTP subscription
        # responses, then a fresh tick. The general feed keeps its historical
        # login-only diagnostic source scope unless this is enabled explicitly.
        self._quote_v2_service_readiness_enabled = False
        self._quote_v2_service_ready = False
        # Whether the current MdClient was ever ready (a source scope issued
        # and ticks published).  Until then nothing was published from it, so
        # an in-place native reconnect and re-login of that client stays in
        # the same wait instead of forcing a full source recovery.
        self._quote_v2_service_scope_issued = False
        self._quote_v2_service_fail_closed = False
        self._quote_v2_service_recovery_required = False
        self._quote_v2_service_reconnect_authorized = False
        # Why the last recovery reconnect returned False: "precondition" or
        # "start_raised:<exception class>" (iteration 62, defect 25).  A
        # finite token only: never the exception text, a front or an account.
        self._quote_v2_service_reconnect_failure: str | None = None
        self._quote_v2_service_recovery_stopped_client: Any = None
        self._quote_v2_service_recovery_stopped_generation: int | None = None
        self._quote_v2_service_login_generation: int | None = None
        self._quote_v2_service_required_symbols: set[str] = set()
        self._quote_v2_service_acknowledged_symbols: set[str] = set()
        self._quote_v2_service_symbol_request_ids: dict[str, int] = {}
        self._quote_v2_service_completed_request_ids: set[int] = set()
        self._quote_v2_service_pending_addition_symbols: set[str] = set()
        self._quote_v2_service_pending_addition_request_ids: set[int] = set()
        self._quote_v2_service_config_binding: tuple[Any, ...] | None = None
        self._register_quote_v2_topics(self.topics)

    def _bind_gateway_md_stream_dispatch_coordinator(
        self, coordinator, *, account_scope, service_generation
    ) -> None:
        """Bind partial invalidation before this stream creates its MD client.

        This does not certify that all provider writers participate and cannot
        make the shared coordinator ready for production dispatch.
        """
        from bt_api_py.gateway_dispatch_claim import GatewayDispatchClaimCoordinator

        if type(
            coordinator
        ) is not GatewayDispatchClaimCoordinator or not coordinator.matches_owner(
            account_scope, service_generation
        ):
            raise ValueError("ctp_gateway_md_stream_owner_mismatch")
        rejection = None
        with ctp_client._gateway_partial_source_change(coordinator):
            with self._gateway_md_install_lock:
                if self._gateway_md_active_writers:
                    rejection = ValueError("ctp_gateway_md_stream_writer_active")
                else:
                    with self._md_callback_lock:
                        if (
                            self._gateway_md_stream_binding is not None
                            or self._md_client is not None
                            or self._has_connected_once
                            or self.state is not ConnectionState.DISCONNECTED
                        ):
                            rejection = ValueError("ctp_gateway_md_stream_already_started")
                        else:
                            self._gateway_md_stream_binding = (
                                coordinator,
                                account_scope,
                                service_generation,
                            )
        if rejection is not None:
            raise rejection

    @_gateway_market_stream_writer
    def connect(self):
        with self._md_callback_lock:
            gateway_binding = self._gateway_md_stream_binding
            if self._legacy_md_stop_owner is not None:
                raise RuntimeError("ctp_md_stop_in_progress_or_uncertain")
            if self._legacy_md_starting is not None:
                raise RuntimeError("ctp_md_start_in_progress")
            if gateway_binding is None and self._md_client is not None:
                raise RuntimeError("ctp_md_client_not_detached")
            if gateway_binding is not None and self._gateway_md_starting is not None:
                raise _GatewayStreamPreflightRejection("ctp_gateway_md_start_in_progress")
            if gateway_binding is not None and self._gateway_md_subscription_writers:
                raise _GatewayStreamPreflightRejection("ctp_gateway_md_subscription_in_progress")
            if gateway_binding is not None and self._md_client is not None:
                raise _GatewayStreamPreflightRejection("ctp_gateway_md_client_not_detached")
            if self._quote_v2_service_readiness_enabled:
                if self._has_connected_once and not self._quote_v2_service_reconnect_authorized:
                    if gateway_binding is not None:
                        raise _GatewayStreamPreflightRejection(
                            "ctp_market_reconnect_requires_confirmed_stop"
                        )
                    raise RuntimeError("ctp_market_reconnect_requires_confirmed_stop")
                self._quote_v2_service_reconnect_authorized = False
                self._quote_v2_service_recovery_required = False
                self._quote_v2_service_fail_closed = False
                self._quote_v2_service_ready = False
                self._quote_v2_service_scope_issued = False
                self._quote_v2_service_login_generation = None
                self._quote_v2_service_required_symbols = set(self._quote_v2_subscription_metadata)
                self._quote_v2_service_acknowledged_symbols.clear()
                self._quote_v2_service_symbol_request_ids.clear()
                self._quote_v2_service_completed_request_ids.clear()
                self._quote_v2_service_pending_addition_symbols.clear()
                self._quote_v2_service_pending_addition_request_ids.clear()
            self._md_client_token += 1
            # The previous MdClient's callbacks retain its old client/token
            # pair and are rejected by _is_current_md_callback. Retired
            # symbols are cleared only after this exact new client authenticates
            # and receives a valid source scope in _on_login.
            client_token = self._md_client_token
            callback_capability = object()
            self._managed_quote_v2_callback_capability = callback_capability
            self._advance_quote_v2_connection_generation(
                advance_subscription_epoch=self._has_connected_once
            )
            self._observed_client_generation = None
            if gateway_binding is None:
                # Reserve before the state setter: its synchronous event
                # waker may re-enter disconnect on this same RLock.
                self._legacy_md_starting = (None, client_token)
            try:
                self.state = ConnectionState.CONNECTING
            except BaseException:
                if gateway_binding is None:
                    starting = self._legacy_md_starting
                    if starting == (None, client_token):
                        self._legacy_md_starting = None
                        if self._md_client_token == client_token:
                            self._md_client_token += 1
                        self._managed_quote_v2_callback_capability = None
                        self._managed_quote_clock_source_scope = None
                        self._state = ConnectionState.ERROR
                raise
            if gateway_binding is None and (
                self._md_client_token != client_token
                or self._legacy_md_starting != (None, client_token)
            ):
                if self._legacy_md_starting == (None, client_token):
                    self._legacy_md_starting = None
                raise RuntimeError("ctp_md_start_cancelled")
            # Pass the opt-in only when enabled so the default construction
            # call stays exactly as before.
            md_client_options = (
                {"allow_zero_login_response": True} if self._allow_zero_md_login_response else {}
            )
            md_client_options.update(flow_options(self._trusted_flow))
            try:
                client = ctp_client.MdClient(
                    self.md_front, self.broker_id, self.user_id, self.password, **md_client_options
                )
                if getattr(client, "trusted_flow_binding", None) != _get_flow_binding()(
                    self._trusted_flow
                ):
                    raise ctp_client.CtpExecutionGateError("ctp_trusted_flow_binding_mismatch")
            except BaseException:
                if gateway_binding is None:
                    starting = self._legacy_md_starting
                    if starting == (None, client_token):
                        self._legacy_md_starting = None
                        if self._md_client_token == client_token:
                            self._md_client_token += 1
                        self._managed_quote_v2_callback_capability = None
                        self._managed_quote_clock_source_scope = None
                        self._state = ConnectionState.ERROR
                raise
            if gateway_binding is None and (
                self._md_client_token != client_token
                or self._legacy_md_starting != (None, client_token)
            ):
                if self._legacy_md_starting == (None, client_token):
                    self._legacy_md_starting = None
                raise RuntimeError("ctp_md_start_cancelled")
            self._md_client = client
            self._quote_v2_stop_attempt_client = None
            self._quote_v2_stop_attempt_generation = None
            self._quote_v2_stop_attempt_receipt = None
            if gateway_binding is None:
                self._legacy_md_starting = (client, client_token)
            # Bind the callback to this concrete client and its lifecycle
            # token.  A late callback from a stopped/replaced client cannot be
            # relabelled with the current client's generation or epoch.
            client.on_tick = (
                lambda tick_field, _client=client, _token=client_token, _capability=callback_capability: (
                    self._on_tick(
                        tick_field,
                        client=_client,
                        client_token=_token,
                        _managed_callback_capability=_capability,
                    )
                )
            )
            client.on_login = (
                lambda login_field, _client=client, _token=client_token, _capability=callback_capability: (
                    self._on_login(
                        login_field,
                        client=_client,
                        client_token=_token,
                        _managed_callback_capability=_capability,
                    )
                )
            )
            client.on_subscribe_response = (
                lambda field, rsp_info, request_id, is_last, connection_generation, _client=client, _token=client_token, _capability=callback_capability: (
                    self._on_subscribe_response(
                        field,
                        rsp_info,
                        request_id,
                        is_last,
                        connection_generation,
                        client=_client,
                        client_token=_token,
                        _managed_callback_capability=_capability,
                    )
                )
            )
            client.on_error = lambda rsp_info, _client=client, _token=client_token: self._on_error(
                rsp_info, client=_client, client_token=_token
            )
            # A refused login arrives here instead of ``on_error``; the client
            # retries a transient refusal on the same link with bounded
            # backoff and logs in again on every reconnect (continuity-7).
            client.on_login_failure = lambda refusal, _client=client, _token=client_token: (
                self._on_login_failure(refusal, client=_client, client_token=_token)
            )
            client.login_retry_enabled = True
            client.on_disconnect = (
                lambda reason, _client=client, _token=client_token, _capability=callback_capability: (
                    self._on_disconnect(
                        reason,
                        client=_client,
                        client_token=_token,
                        _managed_callback_capability=_capability,
                    )
                )
            )
            instruments = list(self._quote_v2_subscription_metadata)
            if gateway_binding is not None:
                self._gateway_md_starting = (client, client_token)

        if gateway_binding is None:
            try:
                if instruments:
                    client.subscribe(instruments)
                with self._md_callback_lock:
                    if not self._is_current_md_callback(client, client_token):
                        raise RuntimeError("ctp_md_start_cancelled")
                    # From this point start may create native state even if it
                    # raises, so the exact client remains the stop owner.
                    self._has_connected_once = True
                client.start(block=False, join_observer=False)
                with self._md_callback_lock:
                    if not self._is_current_md_callback(client, client_token):
                        raise RuntimeError("ctp_md_start_cancelled")
            except BaseException:
                with self._md_callback_lock:
                    if self._md_client is client:
                        self._managed_quote_v2_callback_capability = None
                        self._managed_quote_clock_source_scope = None
                        self._quote_v2_service_ready = False
                        self.state = ConnectionState.ERROR
                raise
            finally:
                with self._md_callback_lock:
                    starting = self._legacy_md_starting
                    if (
                        starting is not None
                        and starting[0] is client
                        and starting[1] == client_token
                    ):
                        self._legacy_md_starting = None
            return

        # The client's coordinator hooks acquire the shared short mutex. Never
        # call them, subscribe or native start while holding the stream lock.
        try:
            bind = getattr(client, "_bind_gateway_md_dispatch_coordinator", None)
            if not callable(bind):
                raise RuntimeError("ctp_gateway_md_binding_unavailable")
            bind(
                gateway_binding[0],
                account_scope=gateway_binding[1],
                service_generation=gateway_binding[2],
            )
            with self._md_callback_lock:
                if not self._is_current_md_callback(client, client_token):
                    raise RuntimeError("ctp_gateway_md_start_cancelled")
            if instruments:
                client.subscribe(instruments)
            with self._md_callback_lock:
                if not self._is_current_md_callback(client, client_token):
                    raise RuntimeError("ctp_gateway_md_start_cancelled")
                # Once start is attempted, recovery requires the exact stop
                # receipt even when vendor start raises or the caller times out.
                self._has_connected_once = True
            # No Join observer: CTP Join returns only after Release, which
            # would prevent this generation from proving a bounded stop.
            client.start(block=False, join_observer=False)
            with self._md_callback_lock:
                if not self._is_current_md_callback(client, client_token):
                    raise RuntimeError("ctp_gateway_md_start_cancelled")
        except BaseException:
            with self._md_callback_lock:
                if self._md_client is client:
                    self._managed_quote_v2_callback_capability = None
                    self._managed_quote_clock_source_scope = None
                    self._quote_v2_service_ready = False
                    self.state = ConnectionState.ERROR
            raise
        finally:
            with self._md_callback_lock:
                starting = self._gateway_md_starting
                if starting is not None and starting[0] is client and starting[1] == client_token:
                    self._gateway_md_starting = None

    @_gateway_market_stream_writer
    def _on_login(
        self,
        login_field,
        *,
        client: Any = None,
        client_token: int | None = None,
        _managed_callback_capability: object | None = None,
    ):
        with self._md_callback_lock:
            if client is not None and not self._is_current_md_callback(client, client_token):
                return
            if self._managed_quote_v2_subscription_failed:
                self._managed_quote_clock_source_scope = None
                self.state = ConnectionState.ERROR
                return
            if (
                client is None
                or _managed_callback_capability is None
                or _managed_callback_capability is not self._managed_quote_v2_callback_capability
            ):
                self.state = ConnectionState.AUTHENTICATED
                return
            try:
                client_generation = getattr(client, "connection_generation", None)
            except Exception:
                self._managed_quote_clock_source_scope = None
                return
            if type(client_generation) is not int or client_generation <= 0:
                self._managed_quote_clock_source_scope = None
                return
            if self._quote_v2_service_readiness_enabled:
                if self._quote_v2_service_recovery_required or self._quote_v2_service_fail_closed:
                    self._managed_quote_clock_source_scope = None
                    self.state = ConnectionState.ERROR
                    return
                previous_generation = self._quote_v2_service_login_generation
                if previous_generation is not None and previous_generation != client_generation:
                    self._quote_v2_service_recovery_required = True
                    self._quote_v2_service_ready = False
                    self._managed_quote_clock_source_scope = None
                    self.state = ConnectionState.ERROR
                    return
                self._quote_v2_service_login_generation = client_generation
                self._observed_client_generation = client_generation
                for symbol, retired_client_token in tuple(
                    self._retired_quote_v2_subscriptions.items()
                ):
                    if retired_client_token != int(client_token or 0):
                        self._retired_quote_v2_subscriptions.pop(symbol, None)
                fenced_token = self._quote_v2_additions_fenced_client_token
                if fenced_token is not None and fenced_token != int(client_token or 0):
                    self._quote_v2_additions_fenced_client_token = None
                self.state = ConnectionState.AUTHENTICATED
                return
            self.state = ConnectionState.AUTHENTICATED
            if self._observed_client_generation is None:
                self._observed_client_generation = client_generation
            elif client_generation != self._observed_client_generation:
                self._observed_client_generation = client_generation
                self._advance_quote_v2_connection_generation(advance_subscription_epoch=True)
            scope = self._issue_quote_clock_source_scope(
                client=client,
                client_token=int(client_token or 0),
                client_generation=client_generation,
                callback_capability=_managed_callback_capability,
            )
            if scope is not None:
                # A fresh authenticated MdClient has a distinct callback
                # token, so delayed callbacks from the retired client cannot
                # be mistaken for these subscriptions. An in-place reconnect
                # keeps the token and therefore keeps its tombstones.
                for symbol, retired_client_token in tuple(
                    self._retired_quote_v2_subscriptions.items()
                ):
                    if retired_client_token != int(client_token or 0):
                        self._retired_quote_v2_subscriptions.pop(symbol, None)
                fenced_token = self._quote_v2_additions_fenced_client_token
                if fenced_token is not None and fenced_token != int(client_token or 0):
                    self._quote_v2_additions_fenced_client_token = None

    @_gateway_market_stream_writer
    def _on_subscribe_response(
        self,
        specific_instrument,
        rsp_info,
        request_id,
        is_last,
        connection_generation,
        *,
        client: Any,
        client_token: int,
        _managed_callback_capability: object,
    ) -> None:
        with self._md_callback_lock:
            if (
                not self._quote_v2_service_readiness_enabled
                or not self._is_current_md_callback(client, client_token)
                or _managed_callback_capability is not self._managed_quote_v2_callback_capability
            ):
                return
            try:
                active_generation = getattr(client, "connection_generation", None)
            except Exception:
                active_generation = None
            if (
                self._quote_v2_service_recovery_required
                or self._quote_v2_service_fail_closed
                or self.state is not ConnectionState.AUTHENTICATED
                or type(connection_generation) is not int
                or connection_generation <= 0
                or connection_generation != self._quote_v2_service_login_generation
                or type(active_generation) is not int
                or active_generation <= 0
                or connection_generation != active_generation
                or type(is_last) is not bool
            ):
                self._quote_v2_service_fail_closed = True
                self._managed_quote_clock_source_scope = None
                self._quote_v2_service_ready = False
                self.state = ConnectionState.ERROR
                return
            if type(request_id) is not int or request_id < 0:
                self._quote_v2_service_fail_closed = True
                self._managed_quote_clock_source_scope = None
                self._quote_v2_service_ready = False
                self.state = ConnectionState.ERROR
                return
            instrument = _get_ctp_field_to_dict()(specific_instrument).get("InstrumentID")
            error_id = _get_ctp_field_to_dict()(rsp_info).get("ErrorID")
            if (
                type(instrument) is not str
                or not instrument
                or instrument not in self._quote_v2_subscription_metadata
                or instrument not in self._quote_v2_service_required_symbols
                or type(error_id) is not int
                or error_id != 0
                or instrument in self._quote_v2_service_acknowledged_symbols
            ):
                self._quote_v2_service_fail_closed = True
                self._managed_quote_clock_source_scope = None
                self._quote_v2_service_ready = False
                self.state = ConnectionState.ERROR
                return
            reopen_request = (
                instrument in self._quote_v2_service_pending_addition_symbols
                and request_id not in self._quote_v2_service_pending_addition_request_ids
            )
            if request_id in self._quote_v2_service_completed_request_ids and not reopen_request:
                self._quote_v2_service_fail_closed = True
                self._managed_quote_clock_source_scope = None
                self._quote_v2_service_ready = False
                self.state = ConnectionState.ERROR
                return
            if reopen_request:
                self._quote_v2_service_completed_request_ids.discard(request_id)
                self._quote_v2_service_pending_addition_request_ids.add(request_id)
            if instrument in self._quote_v2_service_pending_addition_symbols:
                self._quote_v2_service_pending_addition_symbols.discard(instrument)
            self._quote_v2_service_acknowledged_symbols.add(instrument)
            self._quote_v2_service_symbol_request_ids[instrument] = request_id
            if is_last:
                self._quote_v2_service_completed_request_ids.add(request_id)

    @_gateway_market_stream_writer
    def _on_tick(
        self,
        tick_field,
        *,
        client: Any = None,
        client_token: int | None = None,
        _managed_callback_capability: object | None = None,
    ):
        with self._md_callback_lock:
            # Direct calls are retained for the existing offline unit-test
            # seam.  Native callbacks always carry a client/token pair and
            # must match both identities before touching state.
            if (
                self._managed_quote_v2_subscription_failed
                and client is not None
                and self._is_current_md_callback(client, client_token)
            ):
                return
            native_managed_callback = (
                client is not None
                and self._managed_quote_v2_callback_capability is not None
                and _managed_callback_capability is self._managed_quote_v2_callback_capability
                and self._is_current_md_callback(client, client_token)
            )
            if client is None:
                client = self._md_client
            elif not self._is_current_md_callback(client, client_token):
                return
            if client is None:
                return

            tick_dict = _get_ctp_field_to_dict()(tick_field)
            symbol = str(tick_dict.get("InstrumentID", "") or "")
            if native_managed_callback and self._quote_v2_service_readiness_enabled:
                try:
                    service_client_generation = getattr(client, "connection_generation", None)
                except Exception:
                    service_client_generation = None
                if self._quote_v2_service_fail_closed or self._quote_v2_service_recovery_required:
                    return
                if (
                    type(service_client_generation) is not int
                    or service_client_generation <= 0
                    or service_client_generation != self._quote_v2_service_login_generation
                ):
                    self._quote_v2_service_recovery_required = True
                    self._quote_v2_service_ready = False
                    self._managed_quote_clock_source_scope = None
                    self.state = ConnectionState.ERROR
                    return
                if self.state is not ConnectionState.AUTHENTICATED:
                    return
                if symbol not in self._quote_v2_subscription_metadata:
                    if symbol in self._retired_quote_v2_subscriptions:
                        return
                    self._quote_v2_service_fail_closed = True
                    self._managed_quote_clock_source_scope = None
                    self._quote_v2_service_ready = False
                    self.state = ConnectionState.ERROR
                    return
                if (
                    symbol not in self._quote_v2_service_acknowledged_symbols
                    or self._quote_v2_service_symbol_request_ids.get(symbol)
                    not in self._quote_v2_service_completed_request_ids
                ):
                    return
                if (
                    not self._quote_v2_service_ready
                    and not self._quote_v2_service_ack_set_complete_locked()
                ):
                    return
                if not self._quote_v2_service_ready:
                    scope = self._issue_quote_clock_source_scope(
                        client=client,
                        client_token=int(client_token or 0),
                        client_generation=service_client_generation,
                        callback_capability=_managed_callback_capability,
                    )
                    if scope is None:
                        self._quote_v2_service_fail_closed = True
                        self.state = ConnectionState.ERROR
                        return
                    self._quote_v2_service_ready = True
                    self._quote_v2_service_scope_issued = True
                    # This tick proves the new source is flowing after the
                    # complete ACK set, and it is published like every later
                    # one (D62-38, iteration 62). It belongs to this exact
                    # authenticated, acknowledged session and is bound to the
                    # scope just issued; a stale cached snapshot is refused by
                    # the SDK freshness check, not by discarding it here.
            try:
                client_generation = int(getattr(client, "connection_generation", 0) or 0)
            except (TypeError, ValueError):
                client_generation = 0
            if self._observed_client_generation is None:
                self._observed_client_generation = client_generation
                if self._connection_generation <= 0:
                    self._advance_quote_v2_connection_generation(advance_subscription_epoch=False)
            elif client_generation != self._observed_client_generation:
                self._observed_client_generation = client_generation
                self._advance_quote_v2_connection_generation(advance_subscription_epoch=True)
            scope = self._managed_quote_clock_source_scope if native_managed_callback else None
            scope_is_current = _is_current_ctp_quote_clock_source_scope(
                scope,
                self,
                require_authenticated=False,
            )
            # Bind the receive monotonic sample to the exact callable captured
            # into the producer scope. If a caller reaches this private path
            # without a current managed scope, the row remains diagnostic and
            # cannot receive a managed receipt.
            clock_source_callable = (
                scope._clock_source_callable if scope_is_current else _get_monotonic_ns()
            )
            received_at = datetime.now(UTC)
            received_monotonic_ns = int(clock_source_callable())
            self._ingest_seq += 1
            metadata = dict(self._quote_v2_default_metadata)
            metadata.update(self._quote_v2_metadata_by_instrument.get(symbol, {}))
            metadata.update(self._quote_v2_subscription_metadata.get(symbol, {}))
            if native_managed_callback:
                # The public metadata remains available to diagnostic-only
                # direct calls, but a native callback always derives its
                # source/domain from the opaque producer session and never
                # accepts configured quality, freshness, or clock claims.
                metadata.update(
                    {
                        "clock_domain_id": scope.clock_domain_id if scope_is_current else "",
                        "source": "ctp.native.md",
                        "source_clock_quality": "unknown",
                        "receive_clock_quality": "unknown",
                        "source_clock_error_ms": None,
                        "receive_clock_error_ms": None,
                        "freshness_verified": False,
                    }
                )
            row = CtpTickerData(
                tick_dict,
                symbol,
                metadata.get("asset_type", self.asset_type),
                True,
                connection_generation=self._connection_generation,
                ingest_seq=self._ingest_seq,
                recv_time_utc=received_at,
                recv_monotonic_ns=received_monotonic_ns,
                subscription_epoch=metadata.get("subscription_epoch", 0),
                rules_hash=metadata.get("rules_hash", ""),
                clock_domain_id=metadata.get("clock_domain_id", ""),
                source=metadata.get("source", "ctp.native.md"),
                source_clock_quality=metadata.get("source_clock_quality", "unknown"),
                receive_clock_quality=metadata.get("receive_clock_quality", "unknown"),
                source_clock_error_ms=metadata.get("source_clock_error_ms"),
                receive_clock_error_ms=metadata.get("receive_clock_error_ms"),
                freshness_verified=metadata.get("freshness_verified", False),
                product_class=metadata.get("product_class"),
                contract_type=metadata.get("contract_type"),
                option_type=metadata.get("option_type"),
                underlying_instrument=metadata.get("underlying_instrument"),
                strike_price=metadata.get("strike_price"),
            )
            row.init_data()
            row.resolve_event_time()
            if _validate_ctp_quote(row):
                self._volume_tracker.apply(row)
                if row.volume_quality == "OUT_OF_ORDER":
                    # Not after the last tick of its scope: drop it rather
                    # than publish a gap (user decision 4, iteration 62).
                    self._quote_v2_out_of_order_dropped += 1
                    return
            else:
                # A malformed snapshot is not usable data: it stays a gap.
                row.apply_volume_delta(
                    0, complete=False, quality="INVALID_QUOTE", continuity_status="gap"
                )
            if native_managed_callback:
                self._attach_managed_quote_v2_receipt(row)
            # Publication point (iteration 60, D60-12): every producer-side
            # mutation is done; consumers must treat the row as read-only.
            row.freeze()
            self.push_data(row)

    @_gateway_market_stream_writer
    def _on_error(self, rsp_info, *, client: Any = None, client_token: int | None = None):
        with self._md_callback_lock:
            if client is not None and not self._is_current_md_callback(client, client_token):
                return
            self._managed_quote_clock_source_scope = None
            if self._quote_v2_service_readiness_enabled:
                self._quote_v2_service_fail_closed = True
                self._quote_v2_service_ready = False
            self.state = ConnectionState.ERROR

    @_gateway_market_stream_writer
    def _on_login_failure(
        self, refusal: Any, *, client: Any = None, client_token: int | None = None
    ) -> None:
        """A refused MD login: wait for the client's retry unless it is final.

        A refusal that only says the front is not ready (the client retries it
        on the same link and logs in again on every reconnect) revokes the
        source scope and keeps waiting.  A final refusal -- another account's
        identity in the response, or a venue refusal that is not "not ready"
        -- keeps the historical fail-closed handling of ``_on_error``.
        """

        if getattr(refusal, "retryable", False) is not True:
            self._on_error(refusal, client=client, client_token=client_token)
            return
        with self._md_callback_lock:
            if client is None or not self._is_current_md_callback(client, client_token):
                return
            self._managed_quote_clock_source_scope = None
            if not self._quote_v2_service_readiness_enabled:
                self.state = ConnectionState.ERROR
                return
            self._quote_v2_service_ready = False
            if (
                not self._quote_v2_service_fail_closed
                and not self._quote_v2_service_recovery_required
            ):
                self.state = ConnectionState.CONNECTING

    @_gateway_market_stream_writer
    def _on_disconnect(
        self,
        reason,
        *,
        client: Any = None,
        client_token: int | None = None,
        _managed_callback_capability: object | None = None,
    ):
        with self._md_callback_lock:
            if (
                client is None
                or not self._is_current_md_callback(client, client_token)
                or _managed_callback_capability is not self._managed_quote_v2_callback_capability
            ):
                return
            # The MD client's generation advances only after the next front
            # connection. Revoke this session as soon as disconnect is
            # observed, before that generation change becomes visible.
            self._managed_quote_clock_source_scope = None
            self._quote_v2_service_ready = False
            if (
                self._quote_v2_service_readiness_enabled
                and not self._quote_v2_service_fail_closed
                and not self._quote_v2_service_recovery_required
                and not self._quote_v2_service_scope_issued
            ):
                # Nothing was published from this client yet (no scope was
                # ever issued for it), so its native reconnect and re-login
                # are awaited in place: the next login, a complete ACK set and
                # a fresh tick issue its first scope.  The subscription state
                # of the lost link is void.
                self._quote_v2_service_login_generation = None
                self._quote_v2_service_required_symbols = set(self._quote_v2_subscription_metadata)
                self._quote_v2_service_acknowledged_symbols.clear()
                self._quote_v2_service_symbol_request_ids.clear()
                self._quote_v2_service_completed_request_ids.clear()
                self._quote_v2_service_pending_addition_symbols.clear()
                self._quote_v2_service_pending_addition_request_ids.clear()
                self.state = ConnectionState.CONNECTING
                return
            if self._quote_v2_service_readiness_enabled and not self._quote_v2_service_fail_closed:
                self._quote_v2_service_recovery_required = True
                self._quote_v2_service_required_symbols = set(self._quote_v2_subscription_metadata)
                self._quote_v2_service_acknowledged_symbols.clear()
                self._quote_v2_service_symbol_request_ids.clear()
                self._quote_v2_service_completed_request_ids.clear()
                self._quote_v2_service_pending_addition_symbols.clear()
                self._quote_v2_service_pending_addition_request_ids.clear()
            self.state = ConnectionState.ERROR

    @_gateway_market_stream_writer
    def disconnect(self):
        with self._md_callback_lock:
            client = self._md_client
            if self._gateway_md_stream_binding is None and self._legacy_md_starting is not None:
                starting_client, starting_token = self._legacy_md_starting
                if starting_client is None and client is None:
                    # The CONNECTING state waker can re-enter before the
                    # client constructor runs. Cancel the reservation first;
                    # connect checks this token before constructing anything.
                    if self._md_client_token == starting_token:
                        self._md_client_token += 1
                elif starting_client is not client or client is None:
                    raise RuntimeError("ctp_md_start_owner_changed")
                elif self._md_client_token == starting_token:
                    self._md_client_token += 1
                self._managed_quote_v2_callback_capability = None
                self._managed_quote_clock_source_scope = None
                self._quote_v2_service_ready = False
                if self.state is not ConnectionState.ERROR:
                    self.state = ConnectionState.ERROR
                # No stop is attempted while start/subscribe can still create
                # native state. The connect owner will observe the token fence
                # and retain this client for a later first stop attempt.
                raise RuntimeError("ctp_md_start_in_progress")
            if (
                self._gateway_md_stream_binding is None
                and self._legacy_md_stop_owner is not None
                and (self._legacy_md_stop_owner is not client or self._legacy_md_stop_attempted)
            ):
                # Legacy stop_and_wait can enter native code synchronously.
                # Its first attempt may have an unknown result, so neither a
                # concurrent disconnect nor a later close may call it again.
                raise RuntimeError("ctp_md_stop_in_progress_or_uncertain")
            if (
                self._gateway_md_stream_binding is not None
                and self._gateway_md_starting is not None
            ):
                # Stop must not race an in-flight vendor start. Invalidate
                # callbacks immediately and retain the exact client for an
                # explicit cleanup after start returns; do not claim it stopped.
                self._md_client_token += 1
                self._managed_quote_v2_callback_capability = None
                self._managed_quote_clock_source_scope = None
                self._quote_v2_service_ready = False
                self.state = ConnectionState.ERROR
                raise RuntimeError("ctp_gateway_md_start_in_progress")
            if (
                self._gateway_md_stream_binding is not None
                and self._gateway_md_stopping is not None
            ):
                raise _GatewayStreamPreflightRejection(
                    "ctp_gateway_md_stop_in_progress_or_uncertain"
                )
            # Invalidate before stopping so a callback already queued by the
            # old native client cannot enter after this lifecycle boundary.
            self._md_client_token += 1
            self._managed_quote_v2_callback_capability = None
            self._managed_quote_clock_source_scope = None
            gateway_stop = self._gateway_md_stream_binding is not None and client is not None
            if gateway_stop:
                # Preserve exact ownership while stop is blocked or fails.
                self._gateway_md_stopping = client
            elif client is not None:
                # Unlike the gateway path, the legacy stream has no separate
                # owner to retain an uncertain stop.  Claim this exact client
                # before leaving the lock so retries and reconnects fail
                # closed while its synchronous native stop is in flight.
                if self._legacy_md_stop_owner is None:
                    self._legacy_md_stop_owner = client
                    self._legacy_md_stop_attempted = False
            else:
                self._md_client = None
            self._observed_client_generation = None
            self._quote_v2_service_ready = False
            self._quote_v2_service_acknowledged_symbols.clear()
            self._quote_v2_service_symbol_request_ids.clear()
            self._quote_v2_service_completed_request_ids.clear()
            self._quote_v2_service_pending_addition_symbols.clear()
            self._quote_v2_service_pending_addition_request_ids.clear()
            self.state = (
                ConnectionState.ERROR
                if gateway_stop or client is not None
                else ConnectionState.DISCONNECTED
            )
        if gateway_stop:
            # The no-Join stop can return before asynchronous Release.  Only
            # this exact client's receipt may establish release, and all
            # potentially blocking provider work stays outside our lock.
            generation = client.connection_generation
            with self._md_callback_lock:
                if self._gateway_md_stopping is client and self._md_client is client:
                    self._quote_v2_stop_attempt_client = client
                    self._quote_v2_stop_attempt_generation = generation
                    self._quote_v2_stop_attempt_receipt = None
            receipt = client.stop_and_wait(timeout=0.0)
            final_generation = client.connection_generation
            with self._md_callback_lock:
                if self._quote_v2_stop_attempt_client is client:
                    self._quote_v2_stop_attempt_receipt = receipt
                if self._gateway_md_stopping is client and self._md_client is client:
                    if (
                        not self._confirmed_native_stop_receipt(receipt)
                        or type(generation) is not int
                        or final_generation != generation
                        or receipt.connection_generation != generation
                    ):
                        # A later explicit retry can observe the same client's
                        # asynchronous release; never construct a replacement.
                        self._gateway_md_stopping = None
                        raise RuntimeError("ctp_gateway_md_stop_unconfirmed")
                    self._gateway_md_stopping = None
                    self._md_client = None
                    self.state = ConnectionState.DISCONNECTED
        elif client is not None:
            callback_state = getattr(client, "_native_callback_thread_state", None)
            if getattr(callback_state, "depth", 0) > 0:
                # A synchronous queue waker can re-enter close from inside the
                # CTP callback. Do not ask the client to stop from its own
                # callback stack: retain a not-yet-attempted owner so a later
                # close after callback return can make the first stop call.
                raise RuntimeError("ctp_md_stop_from_native_callback")
            with self._md_callback_lock:
                if (
                    self._legacy_md_stop_owner is not client
                    or self._md_client is not client
                    or self._legacy_md_stop_attempted
                ):
                    self.state = ConnectionState.ERROR
                    raise RuntimeError("ctp_md_stop_in_progress_or_uncertain")
                self._legacy_md_stop_attempted = True
            # The two-second receipt window gives the provider's outer SPI
            # callback lease a chance to drain after this stream callback has
            # returned.  It bounds receipt observation only: stop may still
            # enter synchronous native code without a wall-clock bound.  Do
            # not fall back to ``stop`` because its None return does not prove
            # release.  Any exception, incomplete receipt, or identity
            # mismatch leaves the owner and callback fence in place, and this
            # stream will not replay it.
            try:
                generation = client.connection_generation
                with self._md_callback_lock:
                    if self._legacy_md_stop_owner is client and self._md_client is client:
                        self._quote_v2_stop_attempt_client = client
                        self._quote_v2_stop_attempt_generation = generation
                        self._quote_v2_stop_attempt_receipt = None
                stop_and_wait = getattr(client, "stop_and_wait", None)
                if not callable(stop_and_wait):
                    raise RuntimeError("ctp_md_stop_receipt_unavailable")
                receipt = stop_and_wait(timeout=2.0)
                final_generation = client.connection_generation
                with self._md_callback_lock:
                    if self._quote_v2_stop_attempt_client is client:
                        self._quote_v2_stop_attempt_receipt = receipt
                if (
                    type(generation) is not int
                    or generation < 0
                    or type(final_generation) is not int
                    or final_generation != generation
                    or not self._confirmed_native_stop_receipt(receipt)
                    or receipt.connection_generation != generation
                ):
                    raise RuntimeError("ctp_md_stop_unconfirmed")
            except BaseException:
                # Keep a strong reference to the exact wrapper after ordinary
                # failures and process-control exceptions alike.  No retry is
                # made because stop may already have partially taken effect.
                with self._md_callback_lock:
                    if self._legacy_md_stop_owner is client and self._md_client is client:
                        self.state = ConnectionState.ERROR
                raise

            with self._md_callback_lock:
                if self._legacy_md_stop_owner is not client or self._md_client is not client:
                    self.state = ConnectionState.ERROR
                    raise RuntimeError("ctp_md_stop_owner_changed")
                self._legacy_md_stop_owner = None
                self._legacy_md_stop_attempted = False
                self._md_client = None
                self.state = ConnectionState.DISCONNECTED

    @_gateway_market_stream_writer
    @_gateway_market_subscription_writer
    def subscribe_topics(self, topics):
        with self._md_callback_lock:
            if self._legacy_md_starting is not None:
                raise RuntimeError("ctp_md_start_in_progress")
            if self._legacy_md_stop_owner is not None:
                raise RuntimeError("ctp_md_stop_in_progress_or_uncertain")
            previous = set(self._quote_v2_subscription_metadata)
            instruments = self._register_quote_v2_topics(topics)
            if self._quote_v2_service_readiness_enabled:
                if (
                    any(instrument not in previous for instrument in instruments)
                    and not self._quote_v2_service_pending_addition_symbols
                ):
                    self._quote_v2_service_pending_addition_request_ids.clear()
                for instrument in instruments:
                    if instrument not in previous:
                        self._quote_v2_service_required_symbols.add(instrument)
                        self._quote_v2_service_acknowledged_symbols.discard(instrument)
                        self._quote_v2_service_symbol_request_ids.pop(instrument, None)
                        self._quote_v2_service_pending_addition_symbols.add(instrument)
            client = self._md_client
            all_instruments = list(self._quote_v2_subscription_metadata)
            additions = tuple(item for item in instruments if item not in previous)
        if not instruments or client is None or not additions:
            return
        try:
            subscribe_additional = getattr(client, "subscribe_additional", None)
            if callable(subscribe_additional):
                accepted = subscribe_additional(list(additions))
                if type(accepted) is not tuple or accepted != additions:
                    raise RuntimeError("ctp_md_subscribe_unconfirmed")
            else:
                # Compatibility for the existing direct/offline fake seam.
                # Its void return cannot confirm native acceptance, so any
                # exception still fails the managed stream closed below.
                client.subscribe(all_instruments)
        except Exception:
            self._fail_closed_quote_v2_subscription(additions)
            raise

    @_gateway_market_stream_writer
    def _fail_closed_quote_v2_subscription(self, ambiguous_symbols=()) -> None:
        """Fence a shared managed MD session after an uncertain add request.

        The symbol metadata is rolled back so it cannot masquerade as an
        active Hub handle. The symbols remain recorded separately because a
        native API may have accepted part of the request before reporting an
        error. Existing handles are retained for owner-thread shutdown, and
        no further managed quote is trusted from this session.
        """

        with self._md_callback_lock:
            for symbol in ambiguous_symbols:
                if type(symbol) is str and symbol:
                    self._ambiguous_quote_v2_subscriptions.add(symbol)
                    self._quote_v2_subscription_metadata.pop(symbol, None)
            self._managed_quote_clock_source_scope = None
            self._managed_quote_v2_callback_capability = None
            self._managed_quote_v2_subscription_failed = True
            if self._quote_v2_service_readiness_enabled:
                self._quote_v2_service_fail_closed = True
                self._quote_v2_service_ready = False
            self.state = ConnectionState.ERROR

    @_gateway_market_stream_writer
    @_gateway_market_subscription_writer
    def unsubscribe_topics(self, topics):
        """Unsubscribe exact registered symbols without stopping the MD session."""

        requested = set(self._topic_symbols_list(topics))
        if not requested:
            return True
        with self._md_callback_lock:
            if self._legacy_md_starting is not None:
                raise RuntimeError("ctp_md_start_in_progress")
            if self._legacy_md_stop_owner is not None:
                raise RuntimeError("ctp_md_stop_in_progress_or_uncertain")
            current = set(self._quote_v2_subscription_metadata)
            removals = requested & current
            client = self._md_client
        if client is not None and removals:
            unsubscribe = getattr(client, "unsubscribe", None)
            if not callable(unsubscribe):
                raise RuntimeError("ctp_md_unsubscribe_unavailable")
            if unsubscribe(sorted(removals)) is not True:
                raise RuntimeError("ctp_md_unsubscribe_unconfirmed")
        with self._md_callback_lock:
            if self._md_client is not client:
                raise RuntimeError("ctp_md_client_changed_during_unsubscribe")
            for symbol in removals:
                self._quote_v2_subscription_metadata.pop(symbol, None)
                self._quote_v2_service_acknowledged_symbols.discard(symbol)
                self._quote_v2_service_symbol_request_ids.pop(symbol, None)
                self._quote_v2_service_required_symbols.discard(symbol)
                self._quote_v2_service_pending_addition_symbols.discard(symbol)
                if (
                    symbol not in self._retired_quote_v2_subscriptions
                    and len(self._retired_quote_v2_subscriptions)
                    < _MAX_CTP_QUOTE_V2_RETIRED_SYMBOLS
                ):
                    self._retired_quote_v2_subscriptions[symbol] = self._md_client_token
                if len(self._retired_quote_v2_subscriptions) >= _MAX_CTP_QUOTE_V2_RETIRED_SYMBOLS:
                    self._quote_v2_additions_fenced_client_token = self._md_client_token
            return True

    @classmethod
    def _topic_symbols_list(cls, topics):
        return [symbol for topic in topics or [] for symbol in cls._topic_symbols(topic)]

    def _run_loop(self):
        self.connect()
        while self._running:
            time.sleep(1)
