from __future__ import annotations

import threading
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

from bt_api_base.exceptions import ExchangeConnectionAlias as BtConnectionError
from bt_api_base.feeds.capability import Capability
from bt_api_base.feeds.feed import Feed
from bt_api_base.logging_factory import get_logger
from bt_api_base.managed_execution_runtime_protocol import OwnerThreadCallPort

from bt_api_ctp.ctp import client as ctp_client
from bt_api_ctp.ctp_env_selector import (
    is_official_simnow_td_front,
)
from bt_api_ctp.ctp_env_selector import (
    select_reachable_ctp_environment as select_reachable_ctp_environment,
)
from bt_api_ctp.exchange_data import CtpExchangeDataFuture
from bt_api_ctp.feeds.base_stream import ConnectionState as ConnectionState
from bt_api_ctp.trusted_flow import flow_binding, flow_options, trusted_flow

from .live_ctp_helpers import (
    _CTP_MONOTONIC_CLOCK_SOURCE as _CTP_MONOTONIC_CLOCK_SOURCE,
)
from .live_ctp_helpers import (
    _CTP_MONOTONIC_NS as _CTP_MONOTONIC_NS,
)
from .live_ctp_helpers import (
    _CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS,
    _CTP_RUNTIME_FEED_BINDING_SEAL,
    _PRIVATE_TOPIC_RESUME_TYPES,
    _as_bool,
    _CtpRuntimeOwnedRequestFeedBinding,
    _resolve_ctp_runtime_kwargs,
)
from .live_ctp_helpers import (
    _MAX_CTP_QUOTE_V2_RETIRED_SYMBOLS as _MAX_CTP_QUOTE_V2_RETIRED_SYMBOLS,
)
from .live_ctp_helpers import (
    CTP_DIRECTION_FLAG as CTP_DIRECTION_FLAG,
)
from .live_ctp_helpers import (
    CTP_OFFSET_FLAG as CTP_OFFSET_FLAG,
)
from .live_ctp_helpers import (
    CtpMarketStreamSubscriptionError as CtpMarketStreamSubscriptionError,
)
from .live_ctp_helpers import (
    CtpQuoteClockSourceScope as CtpQuoteClockSourceScope,
)
from .live_ctp_helpers import (
    CtpVolumeDeltaTracker as CtpVolumeDeltaTracker,
)
from .live_ctp_helpers import (
    _ctp_field_to_dict as _ctp_field_to_dict,
)
from .live_ctp_helpers import (
    _CtpManagedQuoteV2Receipt as _CtpManagedQuoteV2Receipt,
)
from .live_ctp_helpers import (
    _get_ctp_managed_quote_v2_receipt as _get_ctp_managed_quote_v2_receipt,
)
from .live_ctp_helpers import (
    _is_current_ctp_quote_clock_source_scope as _is_current_ctp_quote_clock_source_scope,
)
from .live_ctp_helpers import (
    _is_exact_ctp_order_ref as _is_exact_ctp_order_ref,
)
from .live_ctp_helpers import (
    _positive_ctp_price as _positive_ctp_price,
)
from .live_ctp_helpers import (
    _positive_int_lot as _positive_int_lot,
)
from .live_ctp_helpers import (
    _query_evidence as _query_evidence,
)
from .live_ctp_helpers import (
    _safe_native_return_type_name as _safe_native_return_type_name,
)
from .live_ctp_helpers import (
    _sanitize_ctp_field_value as _sanitize_ctp_field_value,
)
from .live_ctp_helpers import (
    _validate_ctp_quote as _validate_ctp_quote,
)
from .live_ctp_market_stream import CtpMarketStream as CtpMarketStream
from .live_ctp_request_queries import _CtpRequestQueriesMixin
from .live_ctp_trade_stream import (
    _CTP_TRADE_CAPTURE_CUSTODY as _CTP_TRADE_CAPTURE_CUSTODY,
)
from .live_ctp_trade_stream import (
    _CTP_TRADE_CAPTURE_CUSTODY_LOCK as _CTP_TRADE_CAPTURE_CUSTODY_LOCK,
)
from .live_ctp_trade_stream import (
    CtpTradeStream as CtpTradeStream,
)


def _attach_runtime_owned_ctp_request_feed(feed: object, runtime: object) -> None:
    """Bind one exact selected future feed to an already-ready runtime client.

    The caller is ``CtpExecutionRuntime`` on its captured owner thread. This
    deliberately does not infer RegisteredSim authority, catalog facts, or an
    order authorization from the selected account/session.
    """

    if type(feed) is not CtpRequestDataFuture:
        raise ctp_client.CtpExecutionGateError("ctp_runtime_feed_type_unsupported")
    try:
        runtime._assert_owner_thread()
        config = runtime.config.trader
        trader = runtime._trader
        owner = runtime._execution_owner
        owner_thread = runtime.owner_thread
        session_generation_id = runtime._session_generation_id
        invoker = runtime.owner_thread_invoker
        ready = runtime.is_ready()
        phase = runtime._phase
        closed = runtime._closed
        lease_healthy = runtime._lease_healthy
        runtime_scope = runtime.config.execution_scope
        owner_trader = owner._trader
        owner_generation = owner._session_generation_id
        owner_thread_field = owner._thread
        submit_port_thread = runtime._submit_port._thread
        cancel_port_thread = runtime._cancel_port._thread
        trader_ready = trader.is_read_only_ready
        settlement_safe = trader.auto_settlement_confirm
    except Exception:
        raise ctp_client.CtpExecutionGateError("ctp_runtime_feed_binding_unavailable") from None

    if (
        ready is not True
        or phase != "READY"
        or closed is not False
        or lease_healthy is not True
        or runtime_scope.provider != "ctp"
        or runtime_scope.environment != "simulation"
        or type(session_generation_id) is not str
        or not session_generation_id
        or not isinstance(owner_thread, threading.Thread)
        or threading.current_thread() is not owner_thread
        or trader is None
        or type(trader) is not ctp_client.TraderClient
        or owner is None
        or owner_trader is not trader
        or owner_generation != session_generation_id
        or owner_thread_field is not owner_thread
        or submit_port_thread is not owner_thread
        or cancel_port_thread is not owner_thread
        or trader_ready is not True
        or settlement_safe is not False
        or not isinstance(invoker, OwnerThreadCallPort)
    ):
        raise ctp_client.CtpExecutionGateError("ctp_runtime_feed_binding_unavailable")

    # Confirm the feed was configured for this exact selected route. These
    # fields only bind identity; they do not confer permission to write.
    if (
        feed._trader is not None
        or feed._native_stop_pending is not False
        or feed._connected is not False
        or feed._managed_runtime_binding is not None
        or feed._execution_gate_capability is not None
        or feed.auto_settlement_confirm is not False
        or feed._execution_bound_td_front != config.front
        or feed._execution_bound_md_front != config.md_front
        or feed._execution_bound_broker_id != config.broker_id
        or feed._execution_bound_user_id != config.user_id
        or feed._execution_bound_profile != config.ctp_env_profile
        or feed.td_front != feed._execution_bound_td_front
        or feed.md_front != feed._execution_bound_md_front
        or feed.broker_id != feed._execution_bound_broker_id
        or feed.user_id != feed._execution_bound_user_id
        or feed.ctp_env_profile != feed._execution_bound_profile
    ):
        raise ctp_client.CtpExecutionGateError("ctp_runtime_feed_binding_route_mismatch")

    with feed._connect_lock:
        if (
            feed._trader is not None
            or feed._native_stop_pending is not False
            or feed._connected is not False
            or feed._managed_runtime_binding is not None
        ):
            raise ctp_client.CtpExecutionGateError("ctp_runtime_feed_binding_already_attached")
        feed._managed_runtime_binding = _CtpRuntimeOwnedRequestFeedBinding(
            _CTP_RUNTIME_FEED_BINDING_SEAL,
            feed=feed,
            runtime=runtime,
            trader=trader,
            execution_owner=owner,
            owner_thread=owner_thread,
            session_generation_id=session_generation_id,
            owner_thread_invoker=invoker,
        )


class CtpRequestData(_CtpRequestQueriesMixin, Feed):
    """CTP request/response feed (TraderClient queries, order gate, and lifecycle)."""

    @classmethod
    def _capabilities(cls):
        return {
            Capability.GET_TICK,
            Capability.MAKE_ORDER,
            Capability.CANCEL_ORDER,
            Capability.QUERY_ORDER,
            Capability.QUERY_OPEN_ORDERS,
            Capability.GET_DEALS,
            Capability.GET_BALANCE,
            Capability.GET_ACCOUNT,
            Capability.GET_POSITION,
            Capability.GET_EXCHANGE_INFO,
            Capability.MARKET_STREAM,
            Capability.ACCOUNT_STREAM,
        }

    def __init__(self, data_queue: Any = None, **kwargs: Any) -> None:
        super().__init__(data_queue)
        resolved_kwargs, self.ctp_env_name = _resolve_ctp_runtime_kwargs(kwargs)
        self._trusted_flow = trusted_flow(
            resolved_kwargs.get("trusted_flow_root"), resolved_kwargs.get("flow_account_scope")
        )
        self.ctp_env_profile = resolved_kwargs.get("ctp_env_profile", self.ctp_env_name)
        self.ctp_env_readiness = resolved_kwargs.get("ctp_env_readiness", "unknown")
        self.ctp_environment = resolved_kwargs.get("ctp_environment", "custom")
        self.data_queue = data_queue
        self.broker_id = resolved_kwargs.get("broker_id", "")
        self.user_id = resolved_kwargs.get("user_id", "")
        self.password = resolved_kwargs.get("password", "")
        self.auth_code = resolved_kwargs.get("auth_code", "0000000000000000")
        self.app_id = resolved_kwargs.get("app_id", "simnow_client_test")
        self.td_front = resolved_kwargs.get("td_front", "")
        self.md_front = resolved_kwargs.get("md_front", "")
        # The feed exposes these legacy attributes for inspection, but the
        # managed execution boundary binds the original account/front/profile.
        # A later public mutation must not turn an authenticated TraderClient
        # into a differently routed native write session.
        self._execution_bound_broker_id = str(self.broker_id or "").strip()
        self._execution_bound_user_id = str(self.user_id or "").strip()
        self._execution_bound_td_front = str(self.td_front or "").strip()
        self._execution_bound_md_front = str(self.md_front or "").strip()
        self._execution_bound_environment = str(self.ctp_environment or "").strip()
        self._execution_bound_profile = str(self.ctp_env_profile or "").strip()
        self.asset_type = resolved_kwargs.get("asset_type", "FUTURE")
        self.exchange_name = "CTP"
        self._params = CtpExchangeDataFuture()
        self.request_logger = get_logger("ctp_feed")
        self._trader = None
        self._connect_lock = threading.Lock()
        self._disconnect_lock = threading.Lock()
        self._native_stop_pending = False
        self._gateway_return_buffer = None
        self._connected = False
        self._allow_implicit_connect = True
        self._connect_timeout = resolved_kwargs.get("connect_timeout", 15)
        self._execution_gate_capability: object | None = None
        self._managed_runtime_binding: _CtpRuntimeOwnedRequestFeedBinding | None = None
        self.auto_settlement_confirm = _as_bool(
            resolved_kwargs.get("auto_settlement_confirm"), default=False
        )
        # Iteration 62 (D62-01/02): write admission is decided by bt_api_py.
        # The CTP direct write provider marks the feed admitted only after the
        # SDK granted admission; the flag is bound to the exact account and
        # fronts the feed was constructed with and is never derived from a
        # front registry (simulation and production share this path).
        self._sdk_write_admission_active = False
        # Private-flow resume type requested for the next native connection:
        # "quick" (default, historical), "restart" or "resume" (I62-01).
        self.private_topic_mode = (
            str(resolved_kwargs.get("private_topic_mode") or "quick").strip().lower()
        )
        if self.private_topic_mode not in ("quick", "restart", "resume"):
            raise ValueError("private_topic_mode must be quick, restart or resume")

    def _install_gateway_return_buffer(self, buffer):
        """Bind one exact provider buffer to a fresh request feed."""
        from bt_api_ctp.gateway_return_buffer import CtpGatewayReturnBuffer

        with self._connect_lock:
            if (
                type(buffer) is not CtpGatewayReturnBuffer
                or self._trader is not None
                or self._native_stop_pending is not False
                or buffer._broker_id != self._execution_bound_broker_id
                or buffer._investor_id != self._execution_bound_user_id
                or self._connected is not False
                or self._managed_runtime_binding is not None
                or self._gateway_return_buffer is not None
            ):
                raise ValueError("ctp_gateway_return_binding_invalid")
            self._gateway_return_buffer = buffer

    def _sdk_admission_binding_current(self) -> bool:
        return (
            str(self.td_front or "").strip() == self._execution_bound_td_front
            and str(self.md_front or "").strip() == self._execution_bound_md_front
            and str(self.broker_id or "").strip() == self._execution_bound_broker_id
            and str(self.user_id or "").strip() == self._execution_bound_user_id
            and bool(self._execution_bound_td_front)
        )

    def sdk_write_admission_active(self) -> bool:
        """True while bt_api_py admission is active for the bound account/fronts."""

        return (
            self._sdk_write_admission_active is True
            and self._managed_runtime_binding is None
            and self._sdk_admission_binding_current()
        )

    def activate_sdk_write_admission(self) -> None:
        """Record SDK write admission for this feed and its native session.

        Called only by the CTP direct write provider after bt_api_py granted
        admission for this route.  Raises when the feed is runtime-owned or its
        bound account/fronts changed since construction.
        """

        self._reject_borrowed_runtime_gate_control()
        if not self._sdk_admission_binding_current():
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_account_identity_changed")
        self._sdk_write_admission_active = True
        trader = self._trader
        if trader is not None:
            trader.record_sdk_write_admission()

    def deactivate_sdk_write_admission(self) -> None:
        self._sdk_write_admission_active = False
        trader = self._trader
        if trader is not None:
            method = getattr(trader, "clear_sdk_write_admission", None)
            if callable(method):
                method()

    def translate_error(self, raw_response):
        if isinstance(raw_response, dict) and raw_response.get("ErrorID", 0) != 0:
            return raw_response
        return None

    def _ensure_read_only_connection_safe(self) -> None:
        """Refuse a session configuration that can write during read-only use.

        CTP's settlement-confirm call is a terminal write.  Account, position,
        instrument and option-cost preflight queries must not create a client
        that can send it automatically, nor reuse an already-connected client
        carrying that unsafe setting.
        """

        if self.auto_settlement_confirm is not False:
            raise ctp_client.CtpExecutionGateError(
                "ctp_execution_gate_auto_settlement_confirm_enabled"
            )
        trader = self._trader
        if trader is not None and getattr(trader, "auto_settlement_confirm", None) is not False:
            raise ctp_client.CtpExecutionGateError(
                "ctp_execution_gate_auto_settlement_confirm_enabled"
            )

    def _reject_borrowed_runtime_gate_control(self) -> None:
        if self._managed_runtime_binding is not None:
            raise ctp_client.CtpExecutionGateError("ctp_runtime_feed_gate_control_unavailable")

    def configure_execution_gate(self, capability: object) -> dict[str, Any]:
        """Install the SDK-owned gate without changing legacy feed behavior."""

        self._reject_borrowed_runtime_gate_control()
        if not ctp_client._is_ctp_core_execution_authority(capability):
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_capability_required")
        with self._connect_lock:
            self._ensure_read_only_connection_safe()
            installed = self._execution_gate_capability
            if installed is not None and installed is not capability:
                raise ctp_client.CtpExecutionGateError("ctp_execution_gate_already_configured")
            self._execution_gate_capability = capability
            trader = self._trader
            if trader is not None:
                method = getattr(trader, "configure_execution_gate", None)
                if not callable(method):
                    raise ctp_client.CtpExecutionGateError(
                        "ctp_execution_gate_native_contract_unavailable"
                    )
                return dict(method(capability))
        return self.get_execution_gate_state()

    def configure_runtime_simnow_credential_binding(
        self,
        capability: object,
        binding: ctp_client.CtpRuntimeSimNowCredentialBinding,
    ) -> dict[str, Any]:
        """Forward an owner-sealed exact pair binding to this feed's TraderClient."""

        self._reject_borrowed_runtime_gate_control()
        if type(binding) is not ctp_client.CtpRuntimeSimNowCredentialBinding:
            raise ctp_client.CtpExecutionGateError("ctp_simnow_credential_binding_required")
        with self._connect_lock:
            if (
                capability is not self._execution_gate_capability
                or not ctp_client._is_ctp_core_execution_authority(capability)
            ):
                raise ctp_client.CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            if (
                self._execution_bound_profile != "config_front_pair"
                or not self._execution_bound_td_front
                or not self._execution_bound_md_front
                or self.ctp_env_profile != self._execution_bound_profile
                or str(self.td_front or "").strip() != self._execution_bound_td_front
                or str(self.md_front or "").strip() != self._execution_bound_md_front
                or str(self.broker_id or "").strip() != self._execution_bound_broker_id
                or str(self.user_id or "").strip() != self._execution_bound_user_id
                or binding.environment_profile != self._execution_bound_profile
                or binding.td_front != self._execution_bound_td_front
                or binding.md_front != self._execution_bound_md_front
            ):
                raise ctp_client.CtpExecutionGateError("ctp_simnow_credential_binding_rejected")
            trader = self._trader
            method = getattr(trader, "configure_runtime_simnow_credential_binding", None)
            if trader is None or not callable(method):
                raise ctp_client.CtpExecutionGateError(
                    "ctp_execution_gate_native_contract_unavailable"
                )
            state_reader = getattr(trader, "get_execution_gate_state", None)
            if not callable(state_reader):
                raise ctp_client.CtpExecutionGateError(
                    "ctp_execution_gate_native_contract_unavailable"
                )
            state = state_reader()
            if not isinstance(state, dict) or state.get("armed") is not False:
                raise ctp_client.CtpExecutionGateError(
                    "ctp_simnow_credential_binding_requires_disarmed_gate"
                )
            return dict(method(capability, binding))

    def _issue_execution_capability_for_core(self) -> object:
        """Return the private capability consumed by the parent SDK only.

        It is intentionally underscored so a normal direct-feed caller cannot
        turn an arbitrary ``object()`` into a write capability.  The native
        client independently verifies its exact type and issuer seal.
        """

        self._reject_borrowed_runtime_gate_control()
        if self._execution_bound_profile != "config_front_pair":
            self._reject_official_simnow_write()
        elif (
            not self._execution_bound_td_front
            or not self._execution_bound_md_front
            or self.td_front != self._execution_bound_td_front
            or self.md_front != self._execution_bound_md_front
            or str(self.broker_id or "").strip() != self._execution_bound_broker_id
            or str(self.user_id or "").strip() != self._execution_bound_user_id
        ):
            raise ctp_client.CtpExecutionGateError("ctp_simnow_credential_binding_rejected")
        return ctp_client._issue_ctp_execution_authority_for_core()

    def _reject_official_simnow_write(self) -> None:
        if self.sdk_write_admission_active():
            return
        if (
            is_official_simnow_td_front(self._execution_bound_td_front)
            or self._execution_bound_profile == "config_front_pair"
        ):
            raise ctp_client.CtpExecutionGateError("ctp_simnow_execution_not_admitted")

    def _execution_environment_proof(self) -> dict[str, Any]:
        """Return a provider-verified environment binding or fail closed."""

        self._reject_official_simnow_write()
        info = self.get_environment_info()
        profile = self._execution_bound_profile
        if (
            not isinstance(info, dict)
            or info.get("verified") is not True
            or info.get("environment") != "demo"
            or str(info.get("profile") or "").strip() != profile
            or not profile
        ):
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_environment_unverified")
        trader = self._trader
        identity_is_current = getattr(trader, "_bound_identity_is_current", None)
        if (
            trader is None
            or str(getattr(trader, "_bound_front", "") or "") != self._execution_bound_td_front
            or str(getattr(trader, "_bound_broker_id", "") or "") != self._execution_bound_broker_id
            or str(getattr(trader, "_bound_user_id", "") or "") != self._execution_bound_user_id
            or str(getattr(trader, "_session_native_front", "") or "")
            != self._execution_bound_td_front
            or not callable(identity_is_current)
            or identity_is_current(require_active_front=True) is not True
        ):
            raise ctp_client.CtpExecutionGateError(
                "ctp_execution_gate_environment_binding_mismatch"
            )
        return {
            "environment_profile": profile,
            "environment_verified": True,
        }

    def _issue_execution_authorization_for_core(
        self,
        capability: object,
        proof: Any,
        *,
        strategy_identity_sha256: str,
        execution_cycle_id: str,
    ) -> object:
        """Private mapping-to-token bridge used only by the owning SDK."""

        self._reject_borrowed_runtime_gate_control()
        with self._connect_lock:
            if capability is not self._execution_gate_capability:
                raise ctp_client.CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            environment = self._execution_environment_proof()
            trader = self._trader
            method = getattr(trader, "_issue_execution_authorization_for_core", None)
            if trader is None or not callable(method):
                raise ctp_client.CtpExecutionGateError(
                    "ctp_execution_gate_native_contract_unavailable"
                )
            return method(
                capability,
                proof,
                strategy_identity_sha256=strategy_identity_sha256,
                execution_cycle_id=execution_cycle_id,
                **environment,
            )

    def _issue_settlement_authorization_for_core(
        self,
        capability: object,
    ) -> object:
        """Private, independent one-shot settlement-confirm issuer."""

        self._reject_borrowed_runtime_gate_control()
        with self._connect_lock:
            if capability is not self._execution_gate_capability:
                raise ctp_client.CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            environment = self._execution_environment_proof()
            trader = self._trader
            method = getattr(trader, "_issue_settlement_authorization_for_core", None)
            if trader is None or not callable(method):
                raise ctp_client.CtpExecutionGateError(
                    "ctp_execution_gate_native_contract_unavailable"
                )
            return method(capability, **environment)

    def arm_execution_gate(
        self,
        capability: object,
        authorization: object,
    ) -> dict[str, Any]:
        """Consume a native one-shot arm authorization.

        Mapping proofs are deliberately not accepted at this public feed
        boundary, even if they were reconstructed from public session state.
        """

        self._reject_borrowed_runtime_gate_control()
        with self._connect_lock:
            if capability is not self._execution_gate_capability:
                raise ctp_client.CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            trader = self._trader
            method = getattr(trader, "arm_execution_gate", None)
            if trader is None or not callable(method):
                raise ctp_client.CtpExecutionGateError(
                    "ctp_execution_gate_native_contract_unavailable"
                )
            # The provider/front binding is revalidated at consumption, not
            # only when the parent issued the opaque grant.  This blocks a
            # post-preflight custom profile or reconnect drift before native
            # order writes can become armed.
            environment = self._execution_environment_proof()
            return dict(
                method(
                    capability,
                    authorization,
                    _environment_profile=environment["environment_profile"],
                    _environment_verified=environment["environment_verified"],
                )
            )

    def disarm_execution_gate(
        self,
        capability: object,
        reason: str = "execution_arm_revoked",
    ) -> dict[str, Any]:
        """Idempotently revoke managed writes while retaining read access."""

        self._reject_borrowed_runtime_gate_control()
        with self._connect_lock:
            if capability is not self._execution_gate_capability:
                raise ctp_client.CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            trader = self._trader
            if trader is None:
                return self.get_execution_gate_state()
            method = getattr(trader, "disarm_execution_gate", None)
            if not callable(method):
                raise ctp_client.CtpExecutionGateError(
                    "ctp_execution_gate_native_contract_unavailable"
                )
            return dict(method(capability, reason))

    def get_execution_gate_state(self) -> dict[str, Any]:
        """Return gate evidence without returning its opaque capability."""

        trader = self._trader
        method = getattr(trader, "get_execution_gate_state", None)
        if callable(method):
            return dict(method())
        return {
            "managed": self._execution_gate_capability is not None,
            "armed": False,
            "connection_generation": None,
            "trading_day": None,
            "instrument": None,
            "scope_version": None,
            "authorized_instruments": None,
            "environment_profile": None,
            "proof_sha256": None,
            "revocation_reason": None,
        }

    def _ensure_execution_permitted(
        self,
        capability: object | None,
        symbol: Any,
        exchange_id: Any = None,
    ) -> None:
        self._reject_borrowed_runtime_gate_control()
        managed_pair = self._execution_bound_profile == "config_front_pair"
        if not managed_pair:
            self._reject_official_simnow_write()
        installed = self._execution_gate_capability
        if installed is None:
            # A CTP request feed may stay connected for read-only discovery,
            # but it must never retain the former unguarded order path.  The
            # opaque capability is installed only by the owning SDK execution
            # session before an arming proof is accepted.
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_capability_required")
        if capability is not installed:
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
        trader = self._trader
        method = getattr(trader, "require_execution_write", None)
        state_reader = getattr(trader, "get_execution_gate_state", None)
        if trader is None or not callable(method) or not callable(state_reader):
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_native_contract_unavailable")
        state = state_reader()
        if not isinstance(state, dict) or state.get("managed") is not True:
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_native_contract_unavailable")
        if managed_pair:
            if (
                not self._execution_bound_td_front
                or not self._execution_bound_md_front
                or self.ctp_env_profile != self._execution_bound_profile
                or str(self.td_front or "").strip() != self._execution_bound_td_front
                or str(self.md_front or "").strip() != self._execution_bound_md_front
                or str(self.broker_id or "").strip() != self._execution_bound_broker_id
                or str(self.user_id or "").strip() != self._execution_bound_user_id
            ):
                raise ctp_client.CtpExecutionGateError("ctp_simnow_credential_binding_rejected")
            sdk_active = self.sdk_write_admission_active()
            if (
                sdk_active is not False
                or self._sdk_write_admission_active is not False
                or state.get("sdk_write_admission") is not False
                or state.get("environment_profile") == ctp_client.SDK_ADMITTED_PROFILE
            ):
                if (
                    sdk_active is not True
                    or self._sdk_write_admission_active is not True
                    or state.get("sdk_write_admission") is not True
                    or state.get("armed") is not True
                    or state.get("environment_profile") != ctp_client.SDK_ADMITTED_PROFILE
                    or state.get("runtime_simnow_credential_binding_configured") is not False
                    or state.get("runtime_simnow_write_verifier_configured") is not False
                ):
                    raise ctp_client.CtpExecutionGateError("ctp_simnow_credential_binding_rejected")
                method(capability, symbol, exchange_id)
                return
            if (
                state.get("armed") is not False
                or state.get("runtime_simnow_credential_binding_configured") is not True
                or state.get("runtime_simnow_write_verifier_configured") is not True
            ):
                raise ctp_client.CtpExecutionGateError("ctp_simnow_credential_binding_rejected")
            return
        if state.get("armed") is not True:
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_unarmed")
        method(capability, symbol, exchange_id)

    def _ensure_settlement_confirmation_permitted(
        self,
        capability: object | None,
        settlement_authorization: object | None,
    ) -> tuple[object, dict[str, Any]]:
        """Require a distinct core-owned one-shot settlement authorization.

        Settlement confirmation must happen before an order proof can be
        armed, so it deliberately requires a managed *disarmed* gate rather
        than an already armed order scope.  This keeps query-only sessions
        usable while preventing the former implicit terminal write.
        """

        installed = self._execution_gate_capability
        if installed is None or not ctp_client._is_ctp_core_execution_authority(installed):
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_capability_required")
        if capability is not installed:
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
        trader = self._trader
        method = getattr(trader, "confirm_settlement", None)
        state_reader = getattr(trader, "get_execution_gate_state", None)
        if trader is None or not callable(method) or not callable(state_reader):
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_native_contract_unavailable")
        state = state_reader()
        if not isinstance(state, dict) or state.get("managed") is not True:
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_native_contract_unavailable")
        if state.get("armed") is not False:
            raise ctp_client.CtpExecutionGateError(
                "ctp_execution_gate_settlement_requires_disarmed"
            )
        if settlement_authorization is None or isinstance(settlement_authorization, Mapping):
            raise ctp_client.CtpExecutionGateError("ctp_settlement_authorization_required")
        # Re-read the provider-verified front/profile at consumption time, not
        # only when the token was issued.  A mutable feed/client attribute or
        # reconnect must not make a previously valid settlement grant usable
        # against a different native session.
        environment = self._execution_environment_proof()
        # Native TraderClient validates the opaque token's account/day/
        # generation/scope/budget and the verified profile immediately before
        # ReqSettlementInfoConfirm.  Do not attempt to turn a mapping or the
        # installed capability into a substitute at the feed layer.
        return settlement_authorization, environment

    def ensure_read_only_connected(self) -> None:
        """Log the TD session in read-only (no settlement or order write).

        Used by this package's own query/account adapters before they unwrap
        the TraderClient on the direct route.  A runtime-borrowed feed is
        connected by its owner and is left untouched.
        """

        if self._managed_runtime_binding is not None:
            return
        self._ensure_connected()

    def _ensure_connected(self):
        with self._connect_lock:
            stop_pending = self._native_stop_pending
        if stop_pending:
            raise BtConnectionError("CTP", "native stop remains unverified")
        self._ensure_read_only_connection_safe()
        if self._trader is None or not self._trader.is_read_only_ready:
            if not self._allow_implicit_connect:
                raise BtConnectionError("CTP", "TraderClient is not read-only ready")
            self.connect()
        if not self._trader or not self._trader.is_read_only_ready:
            raise BtConnectionError("CTP", "TraderClient not read-only ready after connect()")

    def _ensure_trading_ready(self):
        self._ensure_connected()
        if not self._trader or not self._trader.is_trading_ready:
            raise BtConnectionError(
                "CTP",
                "TraderClient settlement is unconfirmed; order writes are disabled",
            )

    def connect(self):
        with self._connect_lock:
            if self._native_stop_pending:
                self._gateway_connect_failure_detail = "NATIVE_STOP_UNCONFIRMED"
                raise BtConnectionError("CTP", "native stop remains unverified")
            self._gateway_connect_failure_detail = "UNKNOWN"
            try:
                self._ensure_read_only_connection_safe()
            except Exception:
                self._gateway_connect_failure_detail = "FEED_PREFLIGHT_FAILED"
                raise
            managed_binding = self._managed_runtime_binding
            if managed_binding is not None:
                if self._execution_gate_capability is not None:
                    raise ctp_client.CtpExecutionGateError(
                        "ctp_runtime_feed_gate_control_unavailable"
                    )
                trader = managed_binding.resolve_trader(self)
                if type(trader) is not ctp_client.TraderClient:
                    raise ctp_client.CtpExecutionGateError("ctp_runtime_feed_client_unavailable")
                if getattr(trader, "trusted_flow_binding", None) != flow_binding(
                    self._trusted_flow
                ):
                    raise ctp_client.CtpExecutionGateError("ctp_trusted_flow_binding_mismatch")
                self._trader = trader
                self._connected = True
                return
            trader = self._trader
            if trader is not None and getattr(trader, "trusted_flow_binding", None) != flow_binding(
                self._trusted_flow
            ):
                raise ctp_client.CtpExecutionGateError("ctp_trusted_flow_binding_mismatch")
            if trader is None:
                trader = ctp_client.TraderClient(
                    self._execution_bound_td_front,
                    self._execution_bound_broker_id,
                    self._execution_bound_user_id,
                    self.password,
                    app_id=self.app_id,
                    auth_code=self.auth_code,
                    auto_settlement_confirm=self.auto_settlement_confirm,
                    md_front=(
                        self._execution_bound_md_front
                        if self._execution_bound_profile == "config_front_pair"
                        else None
                    ),
                    ctp_env_profile=(
                        self._execution_bound_profile
                        if self._execution_bound_profile == "config_front_pair"
                        else None
                    ),
                    **flow_options(self._trusted_flow),
                )
                if getattr(trader, "trusted_flow_binding", None) != flow_binding(
                    self._trusted_flow
                ):
                    raise ctp_client.CtpExecutionGateError("ctp_trusted_flow_binding_mismatch")
                if self._execution_gate_capability is not None:
                    trader.configure_execution_gate(self._execution_gate_capability)
                trader.private_topic_resume_type = _PRIVATE_TOPIC_RESUME_TYPES[
                    self.private_topic_mode
                ]
                # A long-running feed session must log in again by itself: the
                # native API reconnects and authenticates on every front
                # connection, and a "not ready" refusal is retried on the same
                # link with bounded backoff (iteration 62, continuity-7).
                trader.session_retry_enabled = True
                if self._gateway_return_buffer is not None:
                    trader._install_gateway_return_buffer(
                        self._gateway_return_buffer, environment=self._execution_bound_environment
                    )
                self._trader = trader
                # No Join observer: the vendor Join() returns only after
                # Release(), so an observed generation's stop could never be
                # proven. A no-Join generation releases once its leases drain;
                # one that fails or stops before Init releases at once.
                try:
                    trader.start(block=False, join_observer=False)
                except BaseException:
                    self._gateway_connect_failure_detail = "NATIVE_START_FAILED"
                    self._native_stop_pending = True
                    raise
            if getattr(trader, "is_read_only_ready", False):
                self._connected = True
                return
            wait_ready = getattr(trader, "wait_ready", None)
            try:
                result = callable(wait_ready) and wait_ready(timeout=self._connect_timeout)
                self._connected = bool(result)
            except Exception:
                self._gateway_connect_failure_detail = "NATIVE_WAIT_FAILED"
                raise
            if not self._connected:
                if not callable(wait_ready):
                    self._gateway_connect_failure_detail = "NATIVE_WAIT_FAILED"
                elif result is False:
                    self._gateway_connect_failure_detail = "READINESS_FALSE"

    def disconnect(self):
        with self._connect_lock:
            trader = self._trader
            capability = self._execution_gate_capability
            managed_binding = self._managed_runtime_binding
            self._connected = False
            if managed_binding is not None:
                # The execution runtime owns this client and its native
                # lifecycle. A Feed disconnect only detaches its view; it
                # must not disarm or stop the shared client.
                self._trader = None
                self._native_stop_pending = False
                return
            if trader is None:
                if self._native_stop_pending:
                    raise BtConnectionError("CTP", "native stop owner is unavailable")
                return

            # Claim the single stop attempt atomically with observing the
            # current owner. Other disconnect callers fail closed instead of
            # racing it, and connect() cannot install a later generation in
            # the gap between owner lookup and the stop fence.
            if self._trader is not trader:
                raise BtConnectionError("CTP", "native stop owner changed")
            self._native_stop_pending = True
            if not self._disconnect_lock.acquire(blocking=False):
                raise BtConnectionError("CTP", "native stop is already in progress")

        try:
            if capability is not None:
                with suppress(Exception):
                    trader.disarm_execution_gate(capability, "ctp_execution_gate_feed_disconnected")

            if type(trader) is not ctp_client.TraderClient:
                raise BtConnectionError("CTP", "native stop receipt unavailable")
            try:
                stop_and_wait = getattr(trader, "stop_startup_and_wait", None)
                attempt_before = getattr(trader, "native_startup_attempt", None)
            except Exception:
                raise BtConnectionError("CTP", "native stop receipt unavailable") from None
            if (
                not callable(stop_and_wait)
                or type(attempt_before) is not ctp_client.CtpNativeStartupAttempt
            ):
                raise BtConnectionError("CTP", "native stop receipt unavailable")

            try:
                receipt = stop_and_wait(timeout=_CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS)
                attempt_after = trader.native_startup_attempt
            except Exception:
                raise BtConnectionError("CTP", "native stop receipt remains unverified") from None

            if type(attempt_after) is not ctp_client.CtpNativeStartupAttempt:
                raise BtConnectionError("CTP", "native stop receipt is invalid")
            if attempt_after._client_binding is not attempt_before._client_binding:
                raise BtConnectionError("CTP", "native stop receipt binding changed")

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
                    raise BtConnectionError("CTP", "native startup stop receipt is unverified")
            elif type(receipt) is ctp_client.CtpNativeStopReceipt:
                if (
                    attempt_after.api_attempt_id != attempt_before.api_attempt_id
                    or attempt_after.phase != attempt_before.phase
                ):
                    raise BtConnectionError("CTP", "native stop attempt changed during receipt")
                try:
                    current_generation = trader.connection_generation
                except Exception:
                    raise BtConnectionError("CTP", "native stop generation is unverified") from None
                if (
                    receipt.complete is not True
                    or type(receipt.connection_generation) is not int
                    or receipt.connection_generation <= 0
                    or receipt.connection_generation != current_generation
                ):
                    raise BtConnectionError("CTP", "native stop receipt is unverified")
            else:
                raise BtConnectionError("CTP", "native stop receipt type is invalid")

            with self._connect_lock:
                if self._trader is not trader:
                    raise BtConnectionError("CTP", "native stop owner changed")
                try:
                    client_lock = trader._query_state_lock
                    with client_lock:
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
                            raise BtConnectionError(
                                "CTP", "native stop owner changed after receipt"
                            )
                        if type(receipt) is ctp_client.CtpNativeStopReceipt:
                            if (
                                current_attempt.api_attempt_id != attempt_before.api_attempt_id
                                or current_attempt.phase != attempt_before.phase
                                or trader._connection_generation != receipt.connection_generation
                            ):
                                raise BtConnectionError(
                                    "CTP", "native stop attempt changed after receipt"
                                )
                        self._trader = None
                        self._native_stop_pending = False
                        self._connected = False
                except BtConnectionError:
                    raise
                except Exception:
                    raise BtConnectionError(
                        "CTP", "native stop owner state is unverified"
                    ) from None
        finally:
            self._disconnect_lock.release()


class CtpRequestDataFuture(CtpRequestData):
    def __init__(self, data_queue: Any = None, **kwargs: Any) -> None:
        super().__init__(data_queue, **kwargs)
        self.asset_type = kwargs.get("asset_type", "FUTURE")
        self._params = CtpExchangeDataFuture()


def _detach_runtime_owned_ctp_request_feed(feed: object, runtime: object) -> bool:
    """Detach a borrowed feed pointer without touching the runtime's client."""

    if type(feed) is not CtpRequestDataFuture:
        return False
    try:
        runtime._assert_owner_thread()
    except Exception:
        return False
    with feed._connect_lock:
        binding = feed._managed_runtime_binding
        if (
            type(binding) is not _CtpRuntimeOwnedRequestFeedBinding
            or binding._runtime is not runtime
        ):
            return False
        binding.revoke_provider_contexts()
        feed._trader = None
        feed._connected = False
    return True


__all__ = [
    "CTP_DIRECTION_FLAG",
    "CTP_OFFSET_FLAG",
    "CtpMarketStream",
    "CtpQuoteClockSourceScope",
    "CtpRequestData",
    "CtpRequestDataFuture",
    "CtpTradeStream",
    "CtpVolumeDeltaTracker",
    "_ctp_field_to_dict",
]
