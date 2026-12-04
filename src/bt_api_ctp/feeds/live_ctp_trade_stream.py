"""Real-time CTP trade/order stream (``CtpTradeStream``).

Split from ``live_ctp_feed.py`` so trade/order return callbacks, borrowed-client
capture custody, and trade-stream lifecycle live in a dedicated module.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

from bt_api_base.exceptions import ExchangeConnectionAlias as BtConnectionError

from bt_api_ctp.containers.ctp.ctp_order import CtpOrderData
from bt_api_ctp.containers.ctp.ctp_trade import CtpTradeData
from bt_api_ctp.ctp import client as ctp_client
from bt_api_ctp.feeds.base_stream import BaseDataStream, ConnectionState
from bt_api_ctp.trusted_flow import flow_options, trusted_flow

from .live_ctp_helpers import (
    _CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS,
    _as_bool,
    _feed_mod,
    _get_ctp_field_to_dict,
    _get_flow_binding,
    _resolve_ctp_runtime_kwargs,
)

_CTP_TRADE_CAPTURE_CUSTODY_LOCK = threading.Lock()
_CTP_TRADE_CAPTURE_CUSTODY: dict[int, tuple[object, object]] = {}


def _custody_lock():
    mod = _feed_mod()
    return getattr(mod, "_CTP_TRADE_CAPTURE_CUSTODY_LOCK", _CTP_TRADE_CAPTURE_CUSTODY_LOCK)


def _custody_map():
    mod = _feed_mod()
    return getattr(mod, "_CTP_TRADE_CAPTURE_CUSTODY", _CTP_TRADE_CAPTURE_CUSTODY)


class CtpTradeStream(BaseDataStream):
    def __init__(self, data_queue: Any = None, **kwargs: Any) -> None:
        self._request_feed = kwargs.pop("request_feed", None)
        super().__init__(data_queue, **kwargs)
        resolved_kwargs, self.ctp_env_name = _resolve_ctp_runtime_kwargs(kwargs)
        self._trusted_flow = trusted_flow(
            resolved_kwargs.get("trusted_flow_root"), resolved_kwargs.get("flow_account_scope")
        )
        self.ctp_env_profile = resolved_kwargs.get("ctp_env_profile", self.ctp_env_name)
        self.ctp_env_readiness = resolved_kwargs.get("ctp_env_readiness", "unknown")
        self.td_front = resolved_kwargs.get("td_front", "")
        self.md_front = resolved_kwargs.get("md_front", "")
        self.broker_id = resolved_kwargs.get("broker_id", "")
        self.user_id = resolved_kwargs.get("user_id", "")
        self.password = resolved_kwargs.get("password", "")
        self.auth_code = resolved_kwargs.get("auth_code", "0000000000000000")
        self.app_id = resolved_kwargs.get("app_id", "simnow_client_test")
        self.auto_settlement_confirm = _as_bool(
            resolved_kwargs.get("auto_settlement_confirm"), default=False
        )
        self.asset_type = resolved_kwargs.get("asset_type", "FUTURE")
        self._trader = None
        self._owns_trader = False
        self._trade_lifecycle_lock = threading.RLock()
        self._trade_start_token = 0
        self._trade_starting = None
        self._trade_start_cancelled = False
        self._trade_state_notifications = deque()
        self._trade_state_notification_draining = False
        # Once an owned stop call begins, an incomplete receipt or raised
        # exception has an unknown outcome. Keep the exact owner and never
        # replay that stop through a later stop()/disconnect() call.
        self._trade_stop_attempted = False
        self._trade_capture_binding = None
        self._trade_borrowed_binding = None
        self._trade_borrowed_detaching = None

    def _install_borrowed_trade_callbacks(self, trader: Any) -> None:
        """Install only on an unlocked-slot direct borrower with shared locks."""
        feed = self._request_feed
        feed_lock = getattr(feed, "_connect_lock", None)
        trader_lock = getattr(trader, "_query_state_lock", None)
        if feed_lock is None or trader_lock is None:
            raise RuntimeError("ctp_trade_borrowed_lock_unavailable")
        callbacks = (
            ("on_order", self._on_order),
            ("on_trade", self._on_trade),
            ("on_login", self._on_login),
            ("on_error", self._on_error),
        )
        binding = {"trader": trader, "callbacks": callbacks, "installed": []}
        with self._trade_lifecycle_lock:
            if (
                self._trader is not trader
                or self._owns_trader
                or self._trade_borrowed_binding is not None
            ):
                raise RuntimeError("ctp_trade_borrowed_owner_changed")
            self._trade_borrowed_binding = binding
        # CtpRequestData uses feed -> Trader lock ordering. Do not hold the
        # stream lifecycle lock while waiting on either owner.
        with feed_lock:
            if (
                getattr(feed, "_managed_runtime_binding", None) is not None
                or feed.trader_client is not trader
            ):
                raise RuntimeError("ctp_trade_borrowed_owner_changed")
            with trader_lock:
                if (
                    getattr(trader, "_callback_ingress", None) is not None
                    or any(
                        getattr(trader, name, None) is not None
                        for name in (
                            "_order_trade_capture_registration",
                            "_error_capture_registration",
                            "_direct_login_capture_registration",
                            "_managed_login_capture_registration",
                        )
                    )
                    or getattr(trader, "_legacy_order_callback_inflight", 0) != 0
                    or getattr(trader, "_legacy_error_callback_inflight", 0) != 0
                    or any(getattr(trader, name, None) is not None for name, _ in callbacks)
                ):
                    raise RuntimeError("ctp_trade_borrowed_callback_slot_unavailable")
                for name, callback in callbacks:
                    # Record first so a setter that mutates then raises remains
                    # eligible only for exact-identity cleanup.
                    binding["installed"].append((name, callback))
                    setattr(trader, name, callback)

    def _detach_borrowed_trade_callbacks(self, trader: Any, binding: Any) -> None:
        if binding is None:
            return
        if type(binding) is not dict or binding.get("trader") is not trader:
            raise RuntimeError("ctp_trade_borrowed_owner_changed")
        if not binding["installed"]:
            return
        trader_lock = getattr(trader, "_query_state_lock", None)
        if trader_lock is None:
            raise RuntimeError("ctp_trade_borrowed_lock_unavailable")
        with trader_lock:
            for name, callback in binding["installed"]:
                if getattr(trader, name, None) is callback:
                    setattr(trader, name, None)

    def _install_owned_trade_capture(self, trader: Any) -> None:
        """Register exact direct callbacks before startup; retain partial setup."""
        callbacks = (self._on_order, self._on_trade, self._on_error, self._on_login)
        binding = {
            "trader": trader,
            "callbacks": callbacks,
            "order_trade": None,
            "error": None,
            "login": None,
            "ready": False,
            "custody_key": object(),
        }
        with self._trade_lifecycle_lock:
            if (
                self._trader is not trader
                or not self._owns_trader
                or self._trade_capture_binding is not None
            ):
                raise RuntimeError("ctp_trade_capture_owner_changed")
            self._trade_capture_binding = binding
        with _custody_lock():
            _custody_map()[binding["custody_key"]] = (self, binding)
        with trader._query_state_lock:
            if (
                type(trader) is not ctp_client.TraderClient
                or trader._callback_ingress is not None
                or trader._api is not None
                or trader._starting_generation is not None
            ):
                raise RuntimeError("ctp_trade_capture_direct_owner_required")
            order, trade, error, login = callbacks
            binding["order_trade"] = trader._register_order_trade_capture(
                on_order=order, on_trade=trade
            )
            trader._enable_order_trade_spi_admission(binding["order_trade"])
            binding["error"] = trader._register_error_capture(on_error=error)
            binding["login"] = trader._register_direct_login_capture(on_login=login)
            order_reg = trader._order_trade_capture_registration
            error_reg = trader._error_capture_registration
            login_reg = trader._direct_login_capture_registration
            if (
                order_reg is None
                or order_reg.client is not trader
                or order_reg.token is not binding["order_trade"]
                or order_reg.order is not order
                or order_reg.trade is not trade
                or not order_reg.spi_admission_enabled
                or error_reg is None
                or error_reg.client is not trader
                or error_reg.token is not binding["error"]
                or error_reg.callback is not error
                or login_reg is None
                or login_reg.client is not trader
                or login_reg.token is not binding["login"]
                or login_reg.callback is not login
                or trader.on_order is not order
                or trader.on_trade is not trade
                or trader.on_error is not error
                or trader.on_login is not login
                or order_reg.spi_admission_pending
                or trader._callback_inflight_refs != 0
            ):
                raise RuntimeError("ctp_trade_capture_registration_unverified")
            statuses = (
                trader._order_trade_capture_status(binding["order_trade"]),
                trader._error_capture_status(binding["error"]),
                trader._direct_login_capture_status(binding["login"]),
            )
            expected_types = (
                ctp_client._OrderTradeCaptureStatus,
                ctp_client._ErrorCaptureStatus,
                ctp_client._DirectLoginCaptureStatus,
            )
            if any(
                type(status) is not expected
                or status.sealed
                or status.pending
                or status.failed
                or status.conflict
                or status.captured != 0
                or status.completed != 0
                for status, expected in zip(statuses, expected_types)
            ):
                raise RuntimeError("ctp_trade_capture_registration_unverified")
            binding["ready"] = True

    def _seal_owned_trade_capture_locked(self, trader: Any, binding: Any) -> None:
        """Seal only a drained local capture set; caller holds Trader's lock."""
        if (
            type(binding) is not dict
            or binding.get("trader") is not trader
            or binding.get("ready") is not True
            or trader._callback_ingress is not None
            or trader._callback_inflight_refs != 0
        ):
            raise RuntimeError("ctp_trade_capture_unconfirmed")
        order, trade, error, login = binding["callbacks"]
        order_reg = trader._order_trade_capture_registration
        error_reg = trader._error_capture_registration
        login_reg = trader._direct_login_capture_registration
        if (
            order_reg is None
            or order_reg.client is not trader
            or order_reg.token is not binding["order_trade"]
            or order_reg.order is not order
            or order_reg.trade is not trade
            or not order_reg.spi_admission_enabled
            or order_reg.spi_admission_pending
            or error_reg is None
            or error_reg.client is not trader
            or error_reg.token is not binding["error"]
            or error_reg.callback is not error
            or login_reg is None
            or login_reg.client is not trader
            or login_reg.token is not binding["login"]
            or login_reg.callback is not login
        ):
            raise RuntimeError("ctp_trade_capture_binding_changed")
        statuses = (
            trader._order_trade_capture_status(binding["order_trade"]),
            trader._error_capture_status(binding["error"]),
            trader._direct_login_capture_status(binding["login"]),
        )
        expected_types = (
            ctp_client._OrderTradeCaptureStatus,
            ctp_client._ErrorCaptureStatus,
            ctp_client._DirectLoginCaptureStatus,
        )
        if any(
            type(status) is not expected
            or status.sealed
            or status.pending
            or status.failed
            or status.conflict
            or status.captured != status.completed
            for status, expected in zip(statuses, expected_types)
        ):
            raise RuntimeError("ctp_trade_capture_unconfirmed")
        sealed = (
            trader._seal_order_trade_capture(binding["order_trade"]),
            trader._seal_error_capture(binding["error"]),
            trader._seal_direct_login_capture(binding["login"]),
        )
        if any(
            type(status) is not expected or status.complete is not True
            for status, expected in zip(sealed, expected_types)
        ):
            raise RuntimeError("ctp_trade_capture_unconfirmed")

    def _queue_trade_state_locked(self, new_state: ConnectionState) -> bool:
        """Apply one transition and elect a single lock-free callback drainer.

        Concurrent or reentrant transitions are appended in lock order. Their
        callers can return before the drainer delivers their notifications.
        """
        old_state = self._state
        self._state = new_state
        self._trade_state_notifications.append((old_state, new_state, old_state != new_state))
        if self._trade_state_notification_draining:
            return False
        self._trade_state_notification_draining = True
        return True

    def _drain_trade_state_notifications(self) -> None:
        """Deliver queued state callbacks in transition order without the lock."""
        first_error = None
        first_error_traceback = None
        while True:
            with self._trade_lifecycle_lock:
                if not self._trade_state_notifications:
                    self._trade_state_notification_draining = False
                    break
                old_state, new_state, changed = self._trade_state_notifications.popleft()
            try:
                self.on_state_change(old_state, new_state)
                if changed:
                    self._notify_event_waker()
            except BaseException as exc:
                # Continue draining transitions appended by concurrent or
                # reentrant callers, then propagate the first original error.
                if first_error is None:
                    first_error = exc
                    first_error_traceback = exc.__traceback__
        if first_error is not None:
            raise first_error.with_traceback(first_error_traceback)

    def _set_trade_state(
        self,
        new_state: ConnectionState,
        *,
        login_guard: bool = False,
        start_token: int | None = None,
    ) -> bool:
        with self._trade_lifecycle_lock:
            if login_guard and (self._trade_start_cancelled or self._trade_stop_attempted):
                return False
            if start_token is not None:
                starting = self._trade_starting
                if (
                    start_token != self._trade_start_token
                    or starting is None
                    or starting[1] != start_token
                ):
                    return False
            should_drain = self._queue_trade_state_locked(new_state)
        if should_drain:
            self._drain_trade_state_notifications()
        return True

    def _require_current_trade_start(self, token: int) -> None:
        with self._trade_lifecycle_lock:
            starting = self._trade_starting
            if token != self._trade_start_token or starting is None or starting[1] != token:
                raise RuntimeError("ctp_trade_start_cancelled")

    def connect(self):
        with self._trade_lifecycle_lock:
            if self._trade_starting is not None:
                raise RuntimeError("ctp_trade_start_in_progress")
            if self._trade_borrowed_detaching is not None:
                raise RuntimeError("ctp_trade_borrowed_detach_uncertain")
            if self._trader is not None:
                if (
                    self.state
                    in (
                        ConnectionState.CONNECTING,
                        ConnectionState.CONNECTED,
                        ConnectionState.AUTHENTICATED,
                    )
                    and not self._trade_stop_attempted
                ):
                    return
                raise RuntimeError("ctp_trade_trader_not_detached")
            if self._trade_stop_attempted:
                raise RuntimeError("ctp_trade_stop_in_progress_or_uncertain")
            self._trade_start_token += 1
            token = self._trade_start_token
            self._trade_start_cancelled = False
            # Reserve before the state setter: its synchronous event waker
            # may re-enter disconnect before a client exists.
            self._trade_starting = (None, token)

        try:
            if not self._set_trade_state(ConnectionState.CONNECTING, start_token=token):
                raise RuntimeError("ctp_trade_start_cancelled")
            if self.auto_settlement_confirm is not False:
                raise ctp_client.CtpExecutionGateError(
                    "ctp_execution_gate_auto_settlement_confirm_enabled"
                )
            if self._request_feed is not None:
                feed_lock = getattr(self._request_feed, "_connect_lock", None)
                if feed_lock is None:
                    raise RuntimeError("ctp_trade_borrowed_lock_unavailable")
                with feed_lock:
                    if getattr(self._request_feed, "_managed_runtime_binding", None) is not None:
                        raise RuntimeError("ctp_trade_borrowed_managed_unavailable")
                if _get_flow_binding()(
                    getattr(self._request_feed, "_trusted_flow", None)
                ) != _get_flow_binding()(self._trusted_flow):
                    raise ctp_client.CtpExecutionGateError("ctp_trusted_flow_binding_mismatch")
                request_profile = getattr(self._request_feed, "_execution_bound_profile", None)
                if request_profile == "config_front_pair" and (
                    self.ctp_env_profile != request_profile
                    or self.td_front != self._request_feed._execution_bound_td_front
                    or self.md_front != self._request_feed._execution_bound_md_front
                    or self.broker_id != self._request_feed._execution_bound_broker_id
                    or self.user_id != self._request_feed._execution_bound_user_id
                ):
                    raise ctp_client.CtpExecutionGateError("ctp_simnow_credential_binding_rejected")
                existing_trader = self._request_feed.trader_client
                if existing_trader is not None and getattr(
                    existing_trader, "trusted_flow_binding", None
                ) != _get_flow_binding()(self._trusted_flow):
                    raise ctp_client.CtpExecutionGateError("ctp_trusted_flow_binding_mismatch")
                self._require_current_trade_start(token)
                self._request_feed.connect()
                self._require_current_trade_start(token)
                trader = self._request_feed.trader_client
                if trader is None:
                    raise BtConnectionError("CTP", "shared request feed has no TraderClient")
                with self._trade_lifecycle_lock:
                    if token != self._trade_start_token or self._trade_starting != (None, token):
                        raise RuntimeError("ctp_trade_start_cancelled")
                    self._trader = trader
                    self._owns_trader = False
                    self._trade_starting = (trader, token)
                if getattr(trader, "trusted_flow_binding", None) != _get_flow_binding()(
                    self._trusted_flow
                ):
                    raise ctp_client.CtpExecutionGateError("ctp_trusted_flow_binding_mismatch")
                if getattr(trader, "auto_settlement_confirm", None) is not False:
                    raise ctp_client.CtpExecutionGateError(
                        "ctp_execution_gate_auto_settlement_confirm_enabled"
                    )
                if request_profile == "config_front_pair" and (
                    trader._bound_front != self._request_feed._execution_bound_td_front
                    or trader._bound_md_front != self._request_feed._execution_bound_md_front
                    or trader.ctp_env_profile != request_profile
                ):
                    raise ctp_client.CtpExecutionGateError("ctp_simnow_credential_binding_rejected")
            else:
                self._require_current_trade_start(token)
                trader = ctp_client.TraderClient(
                    self.td_front,
                    self.broker_id,
                    self.user_id,
                    self.password,
                    app_id=self.app_id,
                    auth_code=self.auth_code,
                    auto_settlement_confirm=self.auto_settlement_confirm,
                    md_front=(
                        self.md_front if self.ctp_env_profile == "config_front_pair" else None
                    ),
                    ctp_env_profile=(
                        self.ctp_env_profile
                        if self.ctp_env_profile == "config_front_pair"
                        else None
                    ),
                    **flow_options(self._trusted_flow),
                )
                with self._trade_lifecycle_lock:
                    if token != self._trade_start_token or self._trade_starting != (None, token):
                        raise RuntimeError("ctp_trade_start_cancelled")
                    self._trader = trader
                    self._owns_trader = True
                    self._trade_starting = (trader, token)
                if getattr(trader, "trusted_flow_binding", None) != _get_flow_binding()(
                    self._trusted_flow
                ):
                    raise ctp_client.CtpExecutionGateError("ctp_trusted_flow_binding_mismatch")

            self._require_current_trade_start(token)
            if self._owns_trader:
                self._install_owned_trade_capture(trader)
            else:
                self._install_borrowed_trade_callbacks(trader)
            self._require_current_trade_start(token)
            if self._owns_trader:
                # No Join observer, as for the request feed's trader above.
                # Keep this exact owner if start raises after partial creation.
                trader.start(block=False, join_observer=False)
                self._require_current_trade_start(token)
            elif getattr(trader, "is_read_only_ready", False):
                if not self._set_trade_state(ConnectionState.AUTHENTICATED, start_token=token):
                    raise RuntimeError("ctp_trade_start_cancelled")

            # Check cancellation and release the reservation atomically; a
            # concurrent disconnect cannot slip between these two actions.
            with self._trade_lifecycle_lock:
                if (
                    token != self._trade_start_token
                    or self._trade_starting is None
                    or self._trade_starting[1] != token
                ):
                    raise RuntimeError("ctp_trade_start_cancelled")
                self._trade_starting = None
        except BaseException:
            with self._trade_lifecycle_lock:
                self._trade_start_cancelled = True
                cancelled = self._trade_start_token != token
                borrowed_trader = (
                    self._trader
                    if cancelled and self._trader is not None and not self._owns_trader
                    else None
                )
            if borrowed_trader is not None:
                # Exact installed identities only. A callback already captured
                # by Trader may still execute; this is not a drain receipt.
                binding = self._trade_borrowed_binding
                try:
                    self._detach_borrowed_trade_callbacks(borrowed_trader, binding)
                except BaseException:
                    # Preserve the original start exception and retain the owner.
                    pass
                else:
                    with self._trade_lifecycle_lock:
                        if (
                            self._trader is borrowed_trader
                            and not self._owns_trader
                            and self._trade_borrowed_binding is binding
                        ):
                            self._trader = None
                            self._trade_borrowed_binding = None
            try:
                # Use the public setter so the error transition wakes the
                # consumer. Keep the start reservation until the synchronous
                # waker returns; reentrant close therefore cannot stop a
                # partially started client in the middle of this exception.
                self._set_trade_state(ConnectionState.ERROR)
            except BaseException:
                # Preserve the original start exception (including control
                # exceptions) if a reentrant waker also raises.
                pass
            finally:
                with self._trade_lifecycle_lock:
                    if self._trade_starting is not None and self._trade_starting[1] == token:
                        self._trade_starting = None
            raise

    def _on_login(self, login_field):
        self._set_trade_state(ConnectionState.AUTHENTICATED, login_guard=True)

    def _on_order(self, order_field):
        order_dict = _get_ctp_field_to_dict()(order_field)
        session = self._trader.get_session_state() if self._trader is not None else {}
        order_dict.setdefault("TradingDay", session.get("trading_day", ""))
        order_dict.setdefault("InvestorID", self.user_id)
        symbol = order_dict.get("InstrumentID", "")
        self.push_data(CtpOrderData(order_dict, symbol, self.asset_type, True))

    def _on_trade(self, trade_field):
        trade_dict = _get_ctp_field_to_dict()(trade_field)
        session = self._trader.get_session_state() if self._trader is not None else {}
        trade_dict.setdefault("TradingDay", session.get("trading_day", ""))
        trade_dict.setdefault("InvestorID", self.user_id)
        symbol = trade_dict.get("InstrumentID", "")
        self.push_data(CtpTradeData(trade_dict, symbol, self.asset_type, True))

    def _on_error(self, rsp_info):
        self._set_trade_state(ConnectionState.ERROR)

    def disconnect(self):
        start_in_progress = False
        no_trader = False
        borrowed_detached = False
        borrowed_detach_uncertain = False
        callback_thread_stop = False
        stop_already_attempted = False
        stop_capability_unavailable = False
        should_drain_state = False
        with self._trade_lifecycle_lock:
            starting = self._trade_starting
            if starting is not None:
                if self._trade_start_token == starting[1]:
                    self._trade_start_token += 1
                self._trade_start_cancelled = True
                should_drain_state = self._queue_trade_state_locked(ConnectionState.ERROR)
                start_in_progress = True
            else:
                trader = self._trader
                if trader is None:
                    self._owns_trader = False
                    self._trade_start_cancelled = True
                    should_drain_state = self._queue_trade_state_locked(
                        ConnectionState.DISCONNECTED
                    )
                    no_trader = True
                elif not self._owns_trader:
                    self._trade_start_cancelled = True
                    if self._trade_borrowed_detaching is not None:
                        borrowed_detach_uncertain = True
                        should_drain_state = self._queue_trade_state_locked(ConnectionState.ERROR)
                    else:
                        borrowed_binding = self._trade_borrowed_binding
                        self._trade_borrowed_detaching = (trader, borrowed_binding)
                        borrowed_detached = True
                elif self._trade_stop_attempted:
                    self._trade_start_cancelled = True
                    stop_already_attempted = True
                    should_drain_state = self._queue_trade_state_locked(ConnectionState.ERROR)
                else:
                    self._trade_start_cancelled = True
                    callback_state = getattr(trader, "_native_callback_thread_state", None)
                    if getattr(callback_state, "depth", 0) > 0:
                        callback_thread_stop = True
                        should_drain_state = self._queue_trade_state_locked(ConnectionState.ERROR)
                    elif type(trader) is not ctp_client.TraderClient:
                        stop_capability_unavailable = True
                        should_drain_state = self._queue_trade_state_locked(ConnectionState.ERROR)
                    else:
                        # Claim the attempt before any client property access.
                        # This avoids nesting the stream lifecycle lock with
                        # TraderClient's query-state lock and fences all other
                        # disconnect callers while receipt capabilities are
                        # inspected outside this lock.
                        self._trade_stop_attempted = True
                        should_drain_state = self._queue_trade_state_locked(ConnectionState.ERROR)

        notification_error = None
        notification_traceback = None
        if should_drain_state:
            try:
                self._drain_trade_state_notifications()
            except BaseException as exc:
                if (
                    start_in_progress
                    or no_trader
                    or borrowed_detached
                    or borrowed_detach_uncertain
                    or callback_thread_stop
                    or stop_already_attempted
                    or stop_capability_unavailable
                ):
                    raise
                # The owned stop was already claimed. Complete that one
                # attempt before reporting the notification failure.
                notification_error = exc
                notification_traceback = exc.__traceback__
        if start_in_progress:
            raise RuntimeError("ctp_trade_start_in_progress")
        if no_trader:
            return
        if borrowed_detach_uncertain:
            raise RuntimeError("ctp_trade_borrowed_detach_uncertain")
        if borrowed_detached:
            try:
                self._detach_borrowed_trade_callbacks(trader, borrowed_binding)
            except BaseException:
                with self._trade_lifecycle_lock:
                    should_drain_state = self._queue_trade_state_locked(ConnectionState.ERROR)
                if should_drain_state:
                    try:
                        self._drain_trade_state_notifications()
                    except BaseException:
                        pass
                raise
            with self._trade_lifecycle_lock:
                detaching = self._trade_borrowed_detaching
                if (
                    self._trader is not trader
                    or self._owns_trader
                    or self._trade_borrowed_binding is not borrowed_binding
                    or type(detaching) is not tuple
                    or len(detaching) != 2
                    or detaching[0] is not trader
                    or detaching[1] is not borrowed_binding
                ):
                    raise RuntimeError("ctp_trade_borrowed_owner_changed")
                self._trader = None
                self._trade_borrowed_binding = None
                self._trade_borrowed_detaching = None
                should_drain_state = self._queue_trade_state_locked(ConnectionState.DISCONNECTED)
            if should_drain_state:
                self._drain_trade_state_notifications()
            return
        if callback_thread_stop:
            raise RuntimeError("ctp_trade_stop_from_native_callback")
        if stop_already_attempted:
            raise RuntimeError("ctp_trade_stop_in_progress_or_uncertain")
        if stop_capability_unavailable:
            raise RuntimeError("ctp_trade_stop_receipt_unavailable")

        # The timeout bounds receipt observation only. Provider stop may still
        # enter synchronous native code without a wall-clock bound.
        try:
            attempt_before = trader.native_startup_attempt
            stop_startup_and_wait = getattr(trader, "stop_startup_and_wait", None)
            if type(attempt_before) is not ctp_client.CtpNativeStartupAttempt or not callable(
                stop_startup_and_wait
            ):
                raise RuntimeError("ctp_trade_stop_receipt_unavailable")
            receipt = stop_startup_and_wait(timeout=_CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS)
            attempt_after = trader.native_startup_attempt
            if type(attempt_after) is not ctp_client.CtpNativeStartupAttempt:
                raise RuntimeError("ctp_trade_stop_receipt_invalid")
            if attempt_after._client_binding is not attempt_before._client_binding:
                raise RuntimeError("ctp_trade_stop_receipt_binding_changed")

            if type(receipt) is ctp_client.CtpNativeStartupStopReceipt:
                matching_attempt = (
                    receipt._client_binding is attempt_before._client_binding
                    and receipt._client_binding is attempt_after._client_binding
                    and receipt.api_attempt_id == attempt_after.api_attempt_id
                )
                completed_startup = receipt.complete is True and (
                    (
                        receipt.outcome == "preflight_no_owner"
                        and attempt_before.phase == "preflight_no_owner"
                        and attempt_before.api_attempt_id is None
                        and attempt_after.phase == "preflight_no_owner"
                        and attempt_after.api_attempt_id is None
                    )
                    or (
                        receipt.outcome == "api_created_released"
                        and attempt_after.phase == "api_created"
                        and type(receipt.api_attempt_id) is str
                        and receipt.api_attempt_id == attempt_after.api_attempt_id
                    )
                )
                if not matching_attempt or not completed_startup:
                    raise RuntimeError("ctp_trade_stop_unconfirmed")
            elif type(receipt) is ctp_client.CtpNativeStopReceipt:
                if (
                    attempt_after.api_attempt_id != attempt_before.api_attempt_id
                    or attempt_after.phase != attempt_before.phase
                ):
                    raise RuntimeError("ctp_trade_stop_attempt_changed")
                generation = trader.connection_generation
                if (
                    receipt.complete is not True
                    or type(receipt.connection_generation) is not int
                    or receipt.connection_generation <= 0
                    or receipt.connection_generation != generation
                ):
                    raise RuntimeError("ctp_trade_stop_unconfirmed")
            else:
                raise RuntimeError("ctp_trade_stop_receipt_type_invalid")

            with trader._query_state_lock:
                current_attempt = trader.native_startup_attempt
                if (
                    type(current_attempt) is not ctp_client.CtpNativeStartupAttempt
                    or current_attempt.api_attempt_id != attempt_after.api_attempt_id
                    or current_attempt.phase != attempt_after.phase
                    or current_attempt._client_binding is not attempt_after._client_binding
                    or trader._starting_generation is not None
                    or trader._api is not None
                    or trader._native_stop_in_progress is not False
                ):
                    raise RuntimeError("ctp_trade_stop_owner_state_unverified")
                if type(receipt) is ctp_client.CtpNativeStopReceipt:
                    if trader._connection_generation != receipt.connection_generation:
                        raise RuntimeError("ctp_trade_stop_generation_changed")
                binding = self._trade_capture_binding
                if binding is None:
                    if not (
                        type(receipt) is ctp_client.CtpNativeStartupStopReceipt
                        and receipt.outcome == "preflight_no_owner"
                    ):
                        raise RuntimeError("ctp_trade_capture_unconfirmed")
                else:
                    self._seal_owned_trade_capture_locked(trader, binding)
            if notification_error is not None:
                raise notification_error.with_traceback(notification_traceback)
        except BaseException:
            with self._trade_lifecycle_lock:
                should_drain_state = self._trader is trader and self._queue_trade_state_locked(
                    ConnectionState.ERROR
                )
            if should_drain_state:
                try:
                    self._drain_trade_state_notifications()
                except BaseException:
                    # Keep the original receipt/control exception.
                    pass
            if notification_error is not None:
                raise notification_error.with_traceback(notification_traceback)
            raise

        with self._trade_lifecycle_lock:
            if self._trader is not trader or not self._owns_trader:
                owner_changed = True
                should_drain_state = self._queue_trade_state_locked(ConnectionState.ERROR)
            else:
                owner_changed = False
                self._trader = None
                self._owns_trader = False
                self._trade_stop_attempted = False
                self._trade_capture_binding = None
                should_drain_state = self._queue_trade_state_locked(ConnectionState.DISCONNECTED)
        if not owner_changed and binding is not None:
            with _custody_lock():
                key = binding["custody_key"]
                held = _custody_map().get(key)
                if held is not None and held[0] is self and held[1] is binding:
                    del _custody_map()[key]
        if should_drain_state:
            self._drain_trade_state_notifications()
        if owner_changed:
            raise RuntimeError("ctp_trade_stop_owner_changed")

    def subscribe_topics(self, topics):
        return None

    def _run_loop(self):
        self.connect()
        while self._running:
            time.sleep(1)

    @property
    def trader_client(self):
        return self._trader
