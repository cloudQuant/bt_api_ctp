"""Managed login, direct login, error, and order/trade callback capture custody.

Split from ``ctp/client.py``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

from .callback_ingress import SKIP_ORIGINAL_CALLBACK as _CALLBACK_INGRESS_SKIP_ORIGINAL
from .client_trader_spi import (
    _DirectLoginCaptureRegistration,
    _DirectLoginCaptureSource,
    _DirectLoginCaptureStatus,
    _ErrorCaptureRegistration,
    _ErrorCaptureStatus,
    _ManagedLoginCaptureRegistration,
    _ManagedLoginCaptureSource,
    _ManagedLoginCaptureStatus,
    _OrderTradeCaptureRegistration,
    _OrderTradeCaptureStatus,
    _OrderTradeSpiAdmission,
    _release_direct_login_capture_if_complete,
    _release_error_capture_if_complete,
    _release_managed_login_capture_if_complete,
    _release_order_trade_capture_if_complete,
    _retain_direct_login_capture,
    _retain_error_capture,
    _retain_managed_login_capture,
    _retain_order_trade_capture,
)

_logger = logging.getLogger("bt_api_ctp.ctp.client")


class _TraderCaptureCustodyMixin:
    """Managed login, direct login, error, and order/trade callback capture custody."""

    def _register_managed_login_capture(
        self, owner: Any, *, on_login: Callable[..., Any]
    ) -> object:
        """Capture an installed managed owner's login callback, before start only."""
        if not callable(on_login):
            raise ValueError("ctp_managed_login_capture_callback_invalid")
        with self._query_state_lock:
            state = self._callback_ingress
            if (
                state is None
                or owner is not state.owner_handle
                or state.poisoned
                or state.phase != "PRE_START"
                or state.pending_login_callback is not None
                or self._api is not None
                or self._starting_generation is not None
                or self._native_api_generation != 0
                or state.callback_refs != 0
                or self.on_login is not None
                or self._direct_login_capture_registration is not None
                or self._managed_login_capture_registration is not None
            ):
                raise RuntimeError("ctp_managed_login_capture_slot_unavailable")
            registration = _ManagedLoginCaptureRegistration(self, state, on_login)
            _retain_managed_login_capture(registration)
            self._managed_login_capture_registration = registration
            self.on_login = on_login
            return registration.token

    def _managed_login_capture_status(self, token: object) -> _ManagedLoginCaptureStatus:
        with self._query_state_lock:
            registration = self._managed_login_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_managed_login_capture_registration_invalid")
            expected = None if registration.sealed else registration.callback
            state = registration.state
            if (
                self.on_login is not expected
                or self._callback_ingress is not state
                or state.owner_handle is not registration.owner
                or state.poisoned
                or (state.login_bind_pending and not registration.pending)
                or (
                    state.pending_login_callback is not None
                    and not any(
                        entry[3] is state.pending_login_callback
                        for entry in registration.pending.values()
                    )
                )
            ):
                registration.conflict = True
            if registration.conflict:
                _retain_managed_login_capture(registration)
            _release_managed_login_capture_if_complete(registration)
            return _ManagedLoginCaptureStatus(
                registration.sealed,
                registration.captured,
                registration.completed,
                len(registration.pending),
                len(registration.failed),
                registration.conflict,
            )

    def _seal_managed_login_capture(self, token: object) -> _ManagedLoginCaptureStatus:
        with self._query_state_lock:
            registration = self._managed_login_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_managed_login_capture_registration_invalid")
            if not registration.sealed:
                if self.on_login is not registration.callback:
                    registration.conflict = True
                if self.on_login is registration.callback:
                    self.on_login = None
                registration.sealed = True
            return self._managed_login_capture_status(token)

    @contextmanager
    def _managed_login_dispatch_scope(self, state: Any, spi: Any, callback_name: str):
        stack = getattr(self._managed_login_capture_local, "stack", None)
        if stack is None:
            stack = []
            self._managed_login_capture_local.stack = stack
        scope = {"state": state, "spi": spi, "callback_name": callback_name, "leases": []}
        stack.append(scope)
        try:
            yield scope
        finally:
            stack.pop()
            with self._query_state_lock:
                for registration, lease in scope["leases"]:
                    entry = registration.pending.pop(lease, None)
                    if entry is not None:
                        registration.failed[lease] = entry[:3]
                        _retain_managed_login_capture(registration)
                registration = self._managed_login_capture_registration
                if registration is not None and (
                    self._callback_ingress is not registration.state or registration.state.poisoned
                ):
                    registration.conflict = True
                    _retain_managed_login_capture(registration)

    def _capture_managed_login_locked(self, spi: Any, field: Any, callback: Any):
        registration = self._managed_login_capture_registration
        state = self._callback_ingress
        if registration.sealed and self.on_login is None and not registration.conflict:
            return None
        source = _ManagedLoginCaptureSource(
            self,
            state,
            registration.owner,
            state.owner_intent_id,
            spi,
            spi._native_api,
            self._connection_generation,
            self._native_api_generation,
            self._login_identity_observation,
            getattr(spi, "_callback_source_tags", None),
            getattr(state, "current_source_tags", None),
        )
        stack = getattr(self._managed_login_capture_local, "stack", None)
        scope = stack[-1] if stack else None
        if (
            registration.sealed
            or self.on_login is not registration.callback
            or callback is not registration.callback
            or state is not registration.state
            or state is None
            or state.poisoned
            or not state.login_bind_pending
            or state.owner_handle is not registration.owner
            or scope is None
            or not self._managed_login_capture_source_matches_locked(registration, source)
            or scope["state"] is not state
            or scope["spi"] is not spi
            or scope["callback_name"] != "OnRspUserLogin"
        ):
            registration.conflict = True
        lease = object()
        registration.captured += 1
        if registration.conflict:
            registration.failed[lease] = (registration.callback, field, source)
            _retain_managed_login_capture(registration)
            return None
        registration.pending[lease] = (registration.callback, field, source, None)
        scope["leases"].append((registration, lease))
        return registration.callback

    def _transfer_managed_login_capture(self, state: Any, callback: Any, field: Any) -> None:
        stack = getattr(self._managed_login_capture_local, "stack", None)
        scope = stack[-1] if stack else None
        with self._query_state_lock:
            registration = self._managed_login_capture_registration
            if scope is None or not scope["leases"]:
                raise RuntimeError("ctp_managed_login_capture_missing")
            captured_registration, lease = scope["leases"][-1]
            entry = captured_registration.pending.get(lease)
            if (
                registration is not captured_registration
                or entry is None
                or registration.conflict
                or state is not registration.state
                or self._callback_ingress is not state
                or state.poisoned
                or not state.login_bind_pending
                or state.phase != "LOGIN_BIND_PENDING"
                or state.owner_handle is not registration.owner
                or state.pending_login_callback is not None
                or entry[0] is not callback
                or entry[1] is not field
                or entry[2].spi is not scope["spi"]
                or self.on_login is not (None if registration.sealed else registration.callback)
                or not self._managed_login_capture_source_matches_locked(registration, entry[2])
            ):
                registration.conflict = True
                _retain_managed_login_capture(registration)
                raise RuntimeError("ctp_managed_login_capture_transfer_unconfirmed")
            held = (callback, field)
            state.pending_login_callback = held
            registration.pending[lease] = (entry[0], entry[1], entry[2], held)

    def _managed_login_capture_source_matches_locked(self, registration: Any, source: Any) -> bool:
        state = registration.state
        return (
            self._callback_ingress is state
            and not state.poisoned
            and state.owner_handle is registration.owner
            and state.owner_intent_id == source.owner_intent_id
            and source.client is self
            and source.ingress is state
            and source.owner is registration.owner
            and self._spi is source.spi
            and self._api is source.native_api
            and source.spi._native_api is source.native_api
            and self._session_native_api is source.native_api
            and self._connection_generation == source.connection_generation
            and self._native_api_generation == source.native_api_generation
            and self._login_identity_observation is source.login_observation
            and getattr(source.spi, "_callback_source_tags", None) is source.source_tags
            and state.current_source_tags_object is source.source_tags
            and state.current_source_tags is source.source_tag_values
            and tuple(
                getattr(source.source_tags, name, None)
                for name in (
                    "source_instance_id",
                    "native_client_epoch",
                    "native_api_source_id",
                    "native_spi_source_id",
                    "native_api_generation",
                    "connection_generation",
                )
            )
            == source.source_tag_values
        )

    def _poison_managed_login_capture_locked(
        self, registration: _ManagedLoginCaptureRegistration
    ) -> None:
        if self._callback_ingress is registration.state:
            self._poison_callback_ingress_locked("callback_handler_error")
        else:
            registration.conflict = True
            _retain_managed_login_capture(registration)

    def _dispatch_managed_login_capture(self, state: Any, scope: Any) -> Any:
        registration, lease = scope["leases"][-1]
        try:
            with self._query_state_lock:
                entry = registration.pending.get(lease)
                if (
                    entry is None
                    or entry[3] is None
                    or state is not registration.state
                    or registration.conflict
                    or state.pending_login_callback is not entry[3]
                    or not self._managed_login_capture_source_matches_locked(registration, entry[2])
                    or not state.login_bind_pending
                ):
                    registration.conflict = True
                    _retain_managed_login_capture(registration)
                    self._poison_managed_login_capture_locked(registration)
                    return _CALLBACK_INGRESS_SKIP_ORIGINAL
            session = self.bind_active_callback_session(state.owner_handle)
            with self._query_state_lock:
                entry = registration.pending.get(lease)
                expected = None if registration.sealed else registration.callback
                if (
                    entry is None
                    or entry[3] is None
                    or registration.conflict
                    or state.pending_login_callback is not entry[3]
                    or not self._managed_login_capture_source_matches_locked(registration, entry[2])
                    or state.active_session is not session
                    or state.phase != "ACTIVE"
                    or self.on_login is not expected
                ):
                    registration.conflict = True
                    _retain_managed_login_capture(registration)
                    self._poison_managed_login_capture_locked(registration)
                    return _CALLBACK_INGRESS_SKIP_ORIGINAL
                state.pending_login_callback = None
                callback, field, source, _held = entry
                registration.pending[lease] = (callback, field, source, None)
            callback(field)
            with self._query_state_lock:
                expected = None if registration.sealed else registration.callback
                if (
                    registration.conflict
                    or state.pending_login_callback is not None
                    or not self._managed_login_capture_source_matches_locked(registration, source)
                    or state.active_session is not session
                    or state.phase != "ACTIVE"
                    or self.on_login is not expected
                ):
                    registration.conflict = True
                    _retain_managed_login_capture(registration)
                    self._poison_managed_login_capture_locked(registration)
                    return _CALLBACK_INGRESS_SKIP_ORIGINAL
                registration.pending.pop(lease)
                registration.completed += 1
                _release_managed_login_capture_if_complete(registration)
        except BaseException:
            with self._query_state_lock:
                self._poison_managed_login_capture_locked(registration)
            return _CALLBACK_INGRESS_SKIP_ORIGINAL
        return _CALLBACK_INGRESS_SKIP_ORIGINAL

    def _register_direct_login_capture(self, *, on_login: Callable[..., Any]) -> object:
        """Capture direct login callbacks only; managed ingress is excluded."""
        if not callable(on_login):
            raise ValueError("ctp_direct_login_capture_callback_invalid")
        with self._query_state_lock:
            if (
                self._direct_login_capture_registration is not None
                or self._callback_ingress is not None
                or self.on_login is not None
            ):
                raise RuntimeError("ctp_direct_login_capture_slot_unavailable")
            registration = _DirectLoginCaptureRegistration(self, on_login)
            _retain_direct_login_capture(registration)
            self._direct_login_capture_registration = registration
            self.on_login = on_login
            return registration.token

    def _direct_login_capture_status(self, token: object) -> _DirectLoginCaptureStatus:
        with self._query_state_lock:
            registration = self._direct_login_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_direct_login_capture_registration_invalid")
            expected = None if registration.sealed else registration.callback
            if self.on_login is not expected or self._callback_ingress is not None:
                registration.conflict = True
            if registration.conflict:
                _retain_direct_login_capture(registration)
            _release_direct_login_capture_if_complete(registration)
            return _DirectLoginCaptureStatus(
                registration.sealed,
                registration.captured,
                registration.completed,
                len(registration.pending),
                len(registration.failed),
                registration.conflict,
            )

    def _seal_direct_login_capture(self, token: object) -> _DirectLoginCaptureStatus:
        with self._query_state_lock:
            registration = self._direct_login_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_direct_login_capture_registration_invalid")
            if not registration.sealed:
                if self.on_login is not registration.callback or self._callback_ingress is not None:
                    registration.conflict = True
                if self.on_login is registration.callback:
                    self.on_login = None
                registration.sealed = True
            return self._direct_login_capture_status(token)

    @contextmanager
    def _direct_login_capture_scope(self):
        stack = getattr(self._direct_login_capture_local, "stack", None)
        if stack is None:
            stack = []
            self._direct_login_capture_local.stack = stack
        captured = []
        stack.append(captured)
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            stack.pop()
            for registration, lease in captured:
                with self._query_state_lock:
                    callback, field, source, delivered = registration.pending.pop(lease)
                    expected = None if registration.sealed else registration.callback
                    source_changed = (
                        self._connection_generation != source.connection_generation
                        or self._native_api_generation != source.native_api_generation
                        or self._login_identity_observation is not source.login_observation
                        or (
                            source.native_api is not None
                            and (self._api is not source.native_api or self._spi is not source.spi)
                        )
                    )
                    changed = (
                        self.on_login is not expected
                        or self._callback_ingress is not None
                        or source_changed
                    )
                    if changed:
                        registration.conflict = True
                        _retain_direct_login_capture(registration)
                    if succeeded and delivered and not changed:
                        registration.completed += 1
                    else:
                        registration.failed[lease] = (callback, field, source)
                    _release_direct_login_capture_if_complete(registration)

    def _capture_direct_login_locked(self, spi: Any, field: Any, callback: Any):
        registration = self._direct_login_capture_registration
        if registration is None:
            return callback
        if registration.sealed and self.on_login is None and self._callback_ingress is None:
            return None
        source = _DirectLoginCaptureSource(
            self,
            spi,
            spi._native_api,
            self._connection_generation,
            self._native_api_generation,
            self._login_identity_observation,
        )
        if (
            registration.sealed
            or self.on_login is not registration.callback
            or callback is not registration.callback
            or self._callback_ingress is not None
        ):
            registration.conflict = True
        lease = object()
        registration.captured += 1
        stack = getattr(self._direct_login_capture_local, "stack", None)
        if registration.conflict or not stack:
            _retain_direct_login_capture(registration)
            registration.failed[lease] = (registration.callback, field, source)
            return None
        registration.pending[lease] = (registration.callback, field, source, False)
        stack[-1].append((registration, lease))
        return registration.callback

    def _current_direct_login_capture_pending(self) -> bool:
        stack = getattr(self._direct_login_capture_local, "stack", None)
        return bool(stack and stack[-1])

    def _mark_direct_login_capture_delivered(self) -> None:
        stack = getattr(self._direct_login_capture_local, "stack", None)
        if not stack or not stack[-1]:
            return
        registration, lease = stack[-1][-1]
        with self._query_state_lock:
            callback, field, source, _delivered = registration.pending[lease]
            registration.pending[lease] = (callback, field, source, True)

    def _register_error_capture(self, *, on_error: Callable[..., Any]) -> object:
        """Register a private local error-capture observer, not a stop proof."""
        if not callable(on_error):
            raise ValueError("ctp_error_capture_callback_invalid")
        with self._query_state_lock:
            if (
                self._error_capture_registration is not None
                or self._legacy_error_callback_inflight != 0
                or self.on_error is not None
            ):
                raise RuntimeError("ctp_error_capture_slot_unavailable")
            registration = _ErrorCaptureRegistration(self, on_error)
            _retain_error_capture(registration)
            self._error_capture_registration = registration
            self.on_error = on_error
            return registration.token

    def _error_capture_status(self, token: object) -> _ErrorCaptureStatus:
        with self._query_state_lock:
            registration = self._error_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_error_capture_registration_invalid")
            expected = None if registration.sealed else registration.callback
            if self.on_error is not expected:
                registration.conflict = True
            if registration.conflict:
                _retain_error_capture(registration)
            _release_error_capture_if_complete(registration)
            return _ErrorCaptureStatus(
                registration.sealed,
                registration.captured,
                registration.completed,
                len(registration.pending),
                len(registration.failed),
                registration.conflict,
            )

    def _seal_error_capture(self, token: object) -> _ErrorCaptureStatus:
        with self._query_state_lock:
            registration = self._error_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_error_capture_registration_invalid")
            if not registration.sealed:
                if self.on_error is not registration.callback:
                    registration.conflict = True
                if self.on_error is registration.callback:
                    self.on_error = None
                registration.sealed = True
            return self._error_capture_status(token)

    @contextmanager
    def _error_capture_scope(self):
        stack = getattr(self._error_capture_local, "stack", None)
        if stack is None:
            stack = []
            self._error_capture_local.stack = stack
        captured = []
        stack.append(captured)
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            stack.pop()
            for registration, lease, pending in captured:
                if not pending:
                    continue
                with self._query_state_lock:
                    entry = registration.pending.pop(lease)
                    if succeeded:
                        registration.completed += 1
                    else:
                        registration.failed[lease] = entry
                    expected = None if registration.sealed else registration.callback
                    if self.on_error is not expected:
                        registration.conflict = True
                        _retain_error_capture(registration)
                    _release_error_capture_if_complete(registration)

    def _capture_error_callback_locked(self, field: Any, callback: Any):
        registration = self._error_capture_registration
        if registration is None:
            return callback
        if registration.sealed and self.on_error is None:
            return None
        if (
            self.on_error is not registration.callback
            or callback is not registration.callback
            or registration.sealed
        ):
            registration.conflict = True
        lease = object()
        registration.captured += 1
        stack = getattr(self._error_capture_local, "stack", None)
        if registration.conflict or not stack:
            _retain_error_capture(registration)
            registration.failed[lease] = (registration.callback, field)
            if stack:
                stack[-1].append((registration, lease, False))
            return None
        registration.pending[lease] = (registration.callback, field)
        stack[-1].append((registration, lease, True))
        return registration.callback

    def _replace_current_error_capture_field_locked(self, field: Any) -> None:
        """Record the synthesized login error actually passed to the callback."""
        stack = getattr(self._error_capture_local, "stack", None)
        if not stack or not stack[-1]:
            return
        registration, lease, pending = stack[-1][-1]
        entries = registration.pending if pending else registration.failed
        callback, _previous = entries[lease]
        entries[lease] = (callback, field)

    def _register_order_trade_capture(
        self, *, on_order: Callable[..., Any], on_trade: Callable[..., Any]
    ) -> object:
        """Opt into exact callback capture; other callback slots are unaffected.

        This private, local contract does not establish native or stream shutdown.
        Direct writes to callback slots do not participate and are detected only
        if still visible during capture or seal.
        """
        if not callable(on_order) or not callable(on_trade):
            raise ValueError("ctp_order_trade_capture_callback_invalid")
        with self._query_state_lock:
            if (
                self._order_trade_capture_registration is not None
                or self._legacy_order_callback_inflight != 0
                or self.on_order is not None
                or self.on_trade is not None
            ):
                raise RuntimeError("ctp_order_trade_capture_slot_unavailable")
            registration = _OrderTradeCaptureRegistration(self, on_order, on_trade)
            _retain_order_trade_capture(registration)
            self._order_trade_capture_registration = registration
            self.on_order = on_order
            self.on_trade = on_trade
            return registration.token

    def _enable_order_trade_spi_admission(self, token: object) -> None:
        """Opt in before native startup; observes Python SPI admission only."""
        with self._query_state_lock:
            registration = self._order_trade_capture_registration
            if (
                registration is None
                or token is not registration.token
                or registration.sealed
                or registration.conflict
                or registration.spi_admission_enabled
                or self._api is not None
                or self._native_api_generation != 0
                or self._native_init_started
                or self._starting_generation is not None
                or self._callback_inflight_refs
                or self.on_order is not registration.order
                or self.on_trade is not registration.trade
            ):
                raise RuntimeError("ctp_order_trade_spi_admission_unavailable")
            registration.spi_admission_enabled = True

    def _begin_order_trade_spi_admission_locked(self, spi, kind, args, kwargs):
        registration = self._order_trade_capture_registration
        if (
            registration is None
            or not registration.spi_admission_enabled
            or not spi._is_current_locked()
        ):
            return None
        callback = registration.order if kind == "order" else registration.trade
        field_name = "pOrder" if kind == "order" else "pTrade"
        if len(args) == 1 and not kwargs:
            field = args[0]
        elif not args and len(kwargs) == 1 and field_name in kwargs:
            field = kwargs[field_name]
        else:
            field = None
        admission = _OrderTradeSpiAdmission(
            registration,
            spi,
            spi._native_api,
            kind,
            callback,
            args,
            dict(kwargs),
            field,
            self._connection_generation,
            self._native_api_generation,
        )
        registration.spi_admission_pending[id(admission)] = admission
        self._callback_inflight_refs += 1
        if registration.sealed:
            registration.conflict = True
            _retain_order_trade_capture(registration)
        return admission

    @contextmanager
    def _order_trade_spi_admission_scope(self, spi, kind, args, kwargs, *, outer=False):
        with self._query_state_lock:
            admission = self._begin_order_trade_spi_admission_locked(spi, kind, args, kwargs)
            if admission is not None:
                admission.outer_unclaimed = outer
        if admission is None:
            yield
            return
        stack = None
        pushed = False
        callback_state = None
        previous_depth = None
        depth_set = False
        try:
            callback_state = self._native_callback_thread_state
            previous_depth = getattr(callback_state, "depth", 0)
            callback_state.depth = previous_depth + 1
            depth_set = True
            stack = getattr(self._order_trade_spi_admission_local, "stack", None)
            if stack is None:
                stack = []
                self._order_trade_spi_admission_local.stack = stack
            stack.append(admission)
            pushed = True
            yield
        finally:
            try:
                if pushed:
                    stack.pop()
            finally:
                try:
                    if depth_set:
                        callback_state.depth = previous_depth
                finally:
                    with self._query_state_lock:
                        self._finish_order_trade_spi_admission_locked(admission)

    def _current_order_trade_spi_admission(self, spi, kind, field):
        stack = getattr(self._order_trade_spi_admission_local, "stack", None)
        if not stack:
            return None
        admission = stack[-1]
        if admission.spi is spi and admission.kind == kind and admission.field is field:
            return admission
        return None

    def _order_trade_spi_admission_matches_locked(self, admission, spi, kind, field):
        if admission is None:
            return True
        registration = admission.registration
        return (
            admission.spi is spi
            and admission.kind == kind
            and admission.field is field
            and self._order_trade_capture_registration is registration
            and registration.spi_admission_pending.get(id(admission)) is admission
            and self._spi is spi
            and self._api is admission.native_api
            and spi._native_api is admission.native_api
            and self._connection_generation == admission.generation
            and self._native_api_generation == admission.native_generation
        )

    def _transfer_order_trade_spi_admission_locked(self, admission, spi, kind, field, capture):
        if admission is None or capture is None:
            return
        if capture[0] is admission.registration and self._order_trade_spi_admission_matches_locked(
            admission, spi, kind, field
        ):
            admission.transferred = True

    def _finish_order_trade_spi_admission_locked(self, admission):
        registration = admission.registration
        registration.spi_admission_pending.pop(id(admission), None)
        if not admission.transferred or self._order_trade_capture_registration is not registration:
            registration.spi_admission_failed[id(admission)] = admission
            registration.conflict = True
            _retain_order_trade_capture(registration)
        if self._callback_inflight_refs <= 0:
            registration.spi_admission_failed[id(admission)] = admission
            registration.conflict = True
            _retain_order_trade_capture(registration)
        else:
            self._callback_inflight_refs -= 1
        self._maybe_finish_deferred_native_release_locked()

    def _order_trade_capture_status(self, token: object) -> _OrderTradeCaptureStatus:
        """Observe only callbacks captured by this registration before seal."""
        with self._query_state_lock:
            registration = self._order_trade_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_order_trade_capture_registration_invalid")
            if registration.sealed:
                if self.on_order is not None or self.on_trade is not None:
                    registration.conflict = True
            elif self.on_order is not registration.order or self.on_trade is not registration.trade:
                registration.conflict = True
            if registration.conflict:
                _retain_order_trade_capture(registration)
            _release_order_trade_capture_if_complete(registration)
            return _OrderTradeCaptureStatus(
                sealed=registration.sealed,
                captured=registration.captured,
                completed=registration.completed,
                pending=len(registration.pending),
                failed=len(registration.failed),
                conflict=registration.conflict,
            )

    def _seal_order_trade_capture(self, token: object) -> _OrderTradeCaptureStatus:
        """Stop new captures, preserving any captured callback until it returns."""
        with self._query_state_lock:
            registration = self._order_trade_capture_registration
            if registration is None or token is not registration.token:
                raise ValueError("ctp_order_trade_capture_registration_invalid")
            if not registration.sealed:
                if any(
                    not entry.transferred for entry in registration.spi_admission_pending.values()
                ):
                    raise RuntimeError("ctp_order_trade_spi_admission_pending")
                if (
                    self.on_order is not registration.order
                    or self.on_trade is not registration.trade
                ):
                    registration.conflict = True
                if self.on_order is registration.order:
                    self.on_order = None
                if self.on_trade is registration.trade:
                    self.on_trade = None
                registration.sealed = True
            return self._order_trade_capture_status(token)

    def _capture_order_trade_callback_locked(self, kind: str, field: Any):
        """Capture one registered callback with its field while holding the lock."""
        registration = self._order_trade_capture_registration
        callback = self.on_order if kind == "order" else self.on_trade
        if registration is None:
            return callback, None
        expected = registration.order if kind == "order" else registration.trade
        if registration.sealed:
            if self.on_order is not None or self.on_trade is not None:
                registration.conflict = True
                _retain_order_trade_capture(registration)
                lease = object()
                registration.captured += 1
                registration.failed[lease] = (expected, field)
            return None, None
        if self.on_order is not registration.order or self.on_trade is not registration.trade:
            registration.conflict = True
        lease = object()
        registration.captured += 1
        if registration.conflict:
            # Keep the exact event and original callback for separate recovery;
            # a replacement callback is not an authority for this registration.
            registration.failed[lease] = (expected, field)
            return None, None
        registration.pending[lease] = (expected, field)
        return expected, (registration, lease)

    def _finish_order_trade_capture(self, captured: Any, *, succeeded: bool) -> None:
        if captured is None:
            return
        registration, lease = captured
        with self._query_state_lock:
            entry = registration.pending.pop(lease)
            if succeeded:
                registration.completed += 1
            else:
                registration.failed[lease] = entry
            if registration.sealed:
                changed = self.on_order is not None or self.on_trade is not None
            else:
                changed = (
                    self.on_order is not registration.order
                    or self.on_trade is not registration.trade
                )
            if changed:
                registration.conflict = True
                _retain_order_trade_capture(registration)
            _release_order_trade_capture_if_complete(registration)
