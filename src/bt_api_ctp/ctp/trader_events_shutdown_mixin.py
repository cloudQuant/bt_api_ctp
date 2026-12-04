"""Order/trade/error event waits, gateway return buffer, native shutdown, and readiness.

Split from ``ctp/client.py``.
"""

from __future__ import annotations

import logging
import math
import queue
import re
import time
from contextlib import suppress
from typing import Any

from ._client_compat import client_attr as _client_attr
from ._client_values import (
    CtpNativeStartupAttempt,
    CtpNativeStartupStopReceipt,
    CtpNativeStopReceipt,
)
from .callback_events import CtpTraderCallbackSourceEvent, snapshot_exact_fields
from .client_auth_models import (
    CtpNativeCallbackConsumerError,
    _NativeCallbackEventConsumerLease,
    _NativeCallbackEventConsumerToken,
)
from .client_native_lifecycle import (
    _NO_EXPECTED_NATIVE_API,
    _TRADER_CALLBACK_RSP_INFO_FIELDS,
    _clear_ctp_native_join_observer_policy,
    _ctp_native_api_release_confirmed,
    _ctp_native_api_release_poisoned,
    _ctp_native_join_claimed,
    _ctp_native_join_observer_policy,
    _ctp_native_join_returned,
    _make_ctp_native_stop_receipt,
    _release_ctp_native_api_immediately,
    _release_retired_ctp_native_session_after_join,
    _retain_live_ctp_native_session,
)
from .client_runtime_query_models import (
    _native_callback_flag,
    _snapshot_ctp_field,
)
from .client_trader_spi import (
    _error_capture_scoped,
    _TraderSpi,
)

_logger = logging.getLogger("bt_api_ctp.ctp.client")


class _TraderEventsShutdownMixin:
    """Order/trade/error event waits, gateway return buffer, native shutdown, and readiness."""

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
        return _client_attr("time", time).monotonic() + timeout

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
                        remaining = (
                            None
                            if deadline is None
                            else deadline - _client_attr("time", time).monotonic()
                        )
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
                        remaining = (
                            None
                            if deadline is None
                            else deadline - _client_attr("time", time).monotonic()
                        )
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
            raw_fields.extend(
                _client_attr("snapshot_exact_fields", snapshot_exact_fields)(
                    native_field, field_names
                )
            )
            raw_fields.extend(
                _client_attr("snapshot_exact_fields", snapshot_exact_fields)(
                    rsp_info, _TRADER_CALLBACK_RSP_INFO_FIELDS
                )
            )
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
                callback_monotonic_ns=_client_attr("time", time).monotonic_ns(),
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
        snapshot = _client_attr("_snapshot_ctp_field", _snapshot_ctp_field)(order_field)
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
            snapshot = _client_attr("_snapshot_ctp_field", _snapshot_ctp_field)(trade_field)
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
            "field": _client_attr("_snapshot_ctp_field", _snapshot_ctp_field)(field),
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
        released = _client_attr(
            "_release_ctp_native_api_immediately", _release_ctp_native_api_immediately
        )(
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
            or _client_attr("_ctp_native_join_claimed", _ctp_native_join_claimed)(api)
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
                join_claimed = _client_attr("_ctp_native_join_claimed", _ctp_native_join_claimed)(
                    api
                )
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
