"""High-level CTP Market Data client (``MdClient``).

Split from ``ctp/client.py`` so MD connection, subscription, reconnect, and
confirmed-stop lifecycle live in a dedicated module.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from bt_api_ctp.md_diagnostics import (
    MdLoginBrokerIdShape,
    MdLoginCallbackDiagnostic,
    MdLoginCallbackDisposition,
    MdLoginNativeFieldShape,
    MdLoginRequestIdRelation,
    MdLoginResponseErrorStatus,
    MdLoginTradingDayShape,
    MdLoginUserIdShape,
)
from bt_api_ctp.md_identity import MdIdentityObservation
from bt_api_ctp.trusted_flow import flow_binding, trusted_flow

from ._client_compat import client_attr as _client_attr
from ._client_values import CtpNativeJoinWaitResult, CtpNativeStopReceipt
from .client_md_spi import _MdLoginError, _MdSpi
from .client_native_lifecycle import (
    _CTP_STOP_POLL_SECONDS,
    _MD_NATIVE_REQUEST_NOT_STARTED,
    _NO_EXPECTED_NATIVE_API,
    _claim_ctp_native_join,
    _clear_ctp_native_join_observer_policy,
    _ctp_native_api_release_confirmed,
    _ctp_native_join_claimed,
    _ctp_native_join_observer_policy,
    _ctp_native_join_returned,
    _CtpNativeJoinTracker,
    _gateway_partial_source_change,
    _make_ctp_native_stop_receipt,
    _mark_ctp_native_join_returned,
    _poison_ctp_native_session_after_detach_failure,
    _register_ctp_native_api,
    _release_ctp_native_api_immediately,
    _release_retired_ctp_native_session_after_join,
    _release_retired_ctp_native_session_without_join,
    _retain_live_ctp_native_session,
    _set_retired_ctp_native_session_join_thread,
)
from .client_runtime_query_models import _check_native_module, _flow_dir
from .ctp_md_api import CThostFtdcMdApi
from .ctp_structs_common import CThostFtdcReqUserLoginField
from .session_relogin import (
    LoginRefusal,
    relogin_delay,
    transient_submit_code,
)

_logger = logging.getLogger("bt_api_ctp.ctp.client")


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
        field = _client_attr("CThostFtdcReqUserLoginField", CThostFtdcReqUserLoginField)()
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
        delay = _client_attr("relogin_delay", relogin_delay)(self._relogin_failures)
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
        released = _client_attr(
            "_release_ctp_native_api_immediately", _release_ctp_native_api_immediately
        )(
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

        if _client_attr("_ctp_native_join_claimed", _ctp_native_join_claimed)(api):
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

        released = _client_attr(
            "_release_retired_ctp_native_session_without_join",
            _release_retired_ctp_native_session_without_join,
        )(api)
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
            if _client_attr("_ctp_native_join_claimed", _ctp_native_join_claimed)(api):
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
                    _client_attr("time", time).sleep(interval_sec)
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
        _client_attr("_check_native_module", _check_native_module)()
        generation = self._reserve_start_generation()
        try:
            flow = self._native_flow_dir()
            api = _client_attr("CThostFtdcMdApi", CThostFtdcMdApi).CreateFtdcMdApi(flow)
            _client_attr("_register_ctp_native_api", _register_ctp_native_api)(api)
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
        return _client_attr("_MdSpi", _MdSpi)(self, api)

    @property
    def trusted_flow_binding(self):
        return flow_binding(self._trusted_flow)

    def _native_flow_dir(self) -> str:
        if self._trusted_flow is not None:
            return self._trusted_flow.native_path("md")
        return _client_attr("_flow_dir", _flow_dir)(
            f"md_{self._bound_broker_id}_{self._bound_user_id}"
        )

    def wait_ready(self, timeout=15, *, should_stop: Callable[[], bool] | None = None):
        """等待登录就绪"""
        deadline = _client_attr("time", time).monotonic() + timeout
        while _client_attr("time", time).monotonic() < deadline:
            if should_stop is not None and should_stop():
                return False
            with self._state_lock:
                if self._loggedin:
                    return True
            remaining = max(0.0, deadline - _client_attr("time", time).monotonic())
            interval = _CTP_STOP_POLL_SECONDS if should_stop is not None else 0.2
            _client_attr("time", time).sleep(min(interval, remaining))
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
                join_claimed = _client_attr("_ctp_native_join_claimed", _ctp_native_join_claimed)(
                    api
                )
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
