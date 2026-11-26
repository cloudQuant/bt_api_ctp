from __future__ import annotations

import os
import threading
import time
import warnings
from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
from math import isfinite
from sys import float_info
from typing import Any
from uuid import uuid4

from bt_api_base.containers.auto_init_mixin import container_class
from bt_api_base.containers.orders.order import OrderStatus
from bt_api_base.containers.requestdatas.request_data import RequestData
from bt_api_base.exceptions import ExchangeConnectionAlias as BtConnectionError
from bt_api_base.feeds.capability import Capability
from bt_api_base.feeds.feed import Feed
from bt_api_base.logging_factory import get_logger
from bt_api_base.managed_execution_runtime_protocol import OwnerThreadCallPort

from bt_api_ctp.containers.ctp.ctp_account import CtpAccountData
from bt_api_ctp.containers.ctp.ctp_order import CtpOrderData
from bt_api_ctp.containers.ctp.ctp_position import CtpPositionData
from bt_api_ctp.containers.ctp.ctp_position_evidence import (
    CtpPositionEvidence,
    CtpPositionEvidenceError,
    build_ctp_position_evidence,
)
from bt_api_ctp.containers.ctp.ctp_ticker import CtpTickerData
from bt_api_ctp.containers.ctp.ctp_trade import CtpTradeData
from bt_api_ctp.ctp import client as ctp_client
from bt_api_ctp.ctp.ctp_structs_order import (
    CThostFtdcInputOrderActionField,
    CThostFtdcInputOrderField,
)
from bt_api_ctp.ctp_env_selector import (
    is_official_simnow_td_front,
    official_simnow_fronts,
    select_ctp_environment,
    select_reachable_ctp_environment,
    verify_official_simnow_profile,
)
from bt_api_ctp.errors import CtpOrderSubmissionOutcomeUnknown
from bt_api_ctp.exchange_data import CtpExchangeDataFuture
from bt_api_ctp.feeds.base_stream import BaseDataStream, ConnectionState
from bt_api_ctp.instrument import (
    build_ctp_instrument_spec,
    ctp_instrument_evidence_errors,
    ctp_query_bundle_errors,
)
from bt_api_ctp.query import QueryResult
from bt_api_ctp.trusted_flow import flow_binding, flow_options, trusted_flow

_CTP_MONOTONIC_NS = time.monotonic_ns
_CTP_MONOTONIC_CLOCK_SOURCE = time.get_clock_info("monotonic").implementation
_MAX_CTP_QUOTE_V2_RETIRED_SYMBOLS = 1_024
# This bounds the receipt API's observation wait.  Synchronous native stop
# work before that wait is not guaranteed to finish within this duration.
_CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS = 2.0
_CTP_RUNTIME_FEED_BINDING_SEAL = object()


class _CtpRuntimeOwnedRequestFeedBinding:
    """Internal identity binding for a request feed borrowing one SDK client.

    It grants no write capability and provides no exchange metadata. Its only
    job is to keep the exact runtime-owned TraderClient attached to the
    selected feed without starting or stopping that client from feed methods.
    """

    __slots__ = (
        "_feed",
        "_runtime",
        "_trader",
        "_execution_owner",
        "_owner_thread",
        "_session_generation_id",
        "_owner_thread_invoker",
        "_provider_contexts",
    )

    def __init__(
        self,
        seal: object,
        *,
        feed: object,
        runtime: object,
        trader: object,
        execution_owner: object,
        owner_thread: threading.Thread,
        session_generation_id: str,
        owner_thread_invoker: OwnerThreadCallPort,
    ) -> None:
        if seal is not _CTP_RUNTIME_FEED_BINDING_SEAL:
            raise ctp_client.CtpExecutionGateError(
                "ctp_runtime_feed_binding_unavailable"
            )
        if not isinstance(owner_thread_invoker, OwnerThreadCallPort):
            raise ctp_client.CtpExecutionGateError(
                "ctp_runtime_owner_call_port_unavailable"
            )
        self._feed = feed
        self._runtime = runtime
        self._trader = trader
        self._execution_owner = execution_owner
        self._owner_thread = owner_thread
        self._session_generation_id = session_generation_id
        self._owner_thread_invoker = owner_thread_invoker
        self._provider_contexts: dict[int, tuple[object, str]] = {}

    def register_provider_context(
        self,
        context: object,
        *,
        exchange_name: str,
    ) -> None:
        """Register an exact runtime-assembled context for this feed route.

        This seal records composition provenance only. It does not grant write
        permission; missing provider authority and authorization resolvers
        remain independently unavailable.
        """

        if threading.current_thread() is not self._owner_thread:
            raise ctp_client.CtpExecutionGateError(
                "ctp_runtime_provider_context_owner_required"
            )
        if type(exchange_name) is not str or exchange_name != "CTP___FUTURE":
            raise ctp_client.CtpExecutionGateError(
                "ctp_runtime_provider_context_route_invalid"
            )
        if not self._provider_context_shape_matches(context):
            raise ctp_client.CtpExecutionGateError(
                "ctp_runtime_provider_context_binding_invalid"
            )
        if len(self._provider_contexts) >= 64:
            raise ctp_client.CtpExecutionGateError(
                "ctp_runtime_provider_context_capacity_exhausted"
            )
        context_id = id(context)
        if context_id in self._provider_contexts:
            raise ctp_client.CtpExecutionGateError(
                "ctp_runtime_provider_context_already_registered"
            )
        self._provider_contexts[context_id] = (context, exchange_name)

    def validate_provider_context(
        self,
        context: object,
        *,
        exchange_name: str,
        selected_feed: object,
        trader_client: object,
    ) -> bool:
        """Validate provenance and exact runtime identity, never authorization."""

        if threading.current_thread() is not self._owner_thread:
            return False
        try:
            registered = self._provider_contexts.get(id(context))
            if (
                registered is None
                or registered[0] is not context
                or registered[1] != exchange_name
                or exchange_name != "CTP___FUTURE"
                or type(selected_feed) is not CtpRequestDataFuture
                or selected_feed is not self._feed
                or selected_feed._managed_runtime_binding is not self
                or selected_feed._connected is not True
                or selected_feed._trader is not self._trader
                or trader_client is not self._trader
                or type(trader_client) is not ctp_client.TraderClient
            ):
                return False

            runtime = self._runtime
            owner = self._execution_owner
            runtime._assert_owner_thread()
            if (
                runtime.is_ready() is not True
                or runtime._phase != "READY"
                or runtime._closed is not False
                or runtime._lease_healthy is not True
                or runtime._borrowed_request_feed is not selected_feed
                or runtime._trader is not trader_client
                or runtime._execution_owner is not owner
                or runtime._session_generation_id != self._session_generation_id
                or runtime.owner_thread is not self._owner_thread
                or owner._trader is not trader_client
                or owner._thread is not self._owner_thread
                or owner._session_generation_id != self._session_generation_id
                or runtime._submit_port._thread is not self._owner_thread
                or runtime._cancel_port._thread is not self._owner_thread
            ):
                return False

            from bt_api_ctp.instrument_metadata import CtpInstrumentMetadataReader
            from bt_api_ctp.order_provider import CtpOrderProviderRuntimeContext

            market_stream = runtime._order_provider_market_stream
            trader_config = runtime.config.trader
            if (
                type(context) is not CtpOrderProviderRuntimeContext
                or getattr(context, "runtime_binding", None) is not self
                or context.execution_store is not runtime._store
                or context.scope is not runtime.config.execution_scope
                or context.execution_facade is not runtime._reconciliation_facade
                or context.cancellation_facade
                is not runtime._order_provider_cancellation_facade
                or context.submit_port is not runtime._submit_port
                or context.cancel_port is not runtime._cancel_port
                or context.owner_thread_invoker is not runtime.owner_thread_invoker
                or context.registered_sim_authority
                is not getattr(runtime, "_registered_sim_authority", None)
                or context.request_account_validator
                is not getattr(runtime, "_request_account_validator", None)
                or context.submit_context_resolver
                is not getattr(runtime, "_submit_context_resolver", None)
                or context.cancel_authorization_validator
                is not getattr(runtime, "_cancel_authorization_validator", None)
                or context.order_provider_authority_source
                is not getattr(runtime, "_order_provider_authority_source", None)
                or context.execution_economics_owner
                is not getattr(runtime, "_execution_economics_owner", None)
                or context.execution_economics_issuer
                is not getattr(runtime, "_execution_economics_issuer", None)
                or (
                    context.execution_economics_owner is None
                )
                != (context.execution_economics_issuer is None)
                or (
                    market_stream is not None
                    and (
                        type(market_stream) is not CtpMarketStream
                        or market_stream.ctp_env_profile
                        != trader_config.ctp_env_profile
                        or market_stream.md_front != trader_config.md_front
                        or market_stream.broker_id != trader_config.broker_id
                        or market_stream.user_id != trader_config.user_id
                    )
                )
            ):
                return False
            reader = context.instrument_metadata_reader
            if reader is not None and (
                type(reader) is not CtpInstrumentMetadataReader
                or reader.request_feed is not selected_feed
                or reader.market_stream is not runtime._order_provider_market_stream
                or reader._owner_thread_id != runtime.owner_thread_id
            ):
                return False
            return True
        except Exception:
            return False

    def revoke_provider_contexts(self) -> None:
        """Drop context registrations when this runtime detaches the feed."""

        if threading.current_thread() is self._owner_thread:
            self._provider_contexts.clear()

    def _provider_context_shape_matches(self, context: object) -> bool:
        try:
            from bt_api_ctp.instrument_metadata import CtpInstrumentMetadataReader
            from bt_api_ctp.order_provider import CtpOrderProviderRuntimeContext

            runtime = self._runtime
            market_stream = runtime._order_provider_market_stream
            trader_config = runtime.config.trader
            if type(context) is not CtpOrderProviderRuntimeContext:
                return False
            reader = getattr(context, "instrument_metadata_reader", None)
            runtime._assert_owner_thread()
            return (
                getattr(context, "runtime_binding", None) is self
                and runtime.is_ready() is True
                and runtime._phase == "READY"
                and runtime._closed is False
                and runtime._lease_healthy is True
                and runtime._borrowed_request_feed is self._feed
                and self._feed._managed_runtime_binding is self
                and self._feed._connected is True
                and self._feed._trader is self._trader
                and runtime._trader is self._trader
                and runtime._execution_owner is self._execution_owner
                and runtime._session_generation_id == self._session_generation_id
                and runtime.owner_thread is self._owner_thread
                and self._execution_owner._trader is self._trader
                and self._execution_owner._thread is self._owner_thread
                and self._execution_owner._session_generation_id
                == self._session_generation_id
                and runtime._submit_port._thread is self._owner_thread
                and runtime._cancel_port._thread is self._owner_thread
                and context.execution_store is runtime._store
                and context.scope is runtime.config.execution_scope
                and context.execution_facade is runtime._reconciliation_facade
                and context.cancellation_facade
                is runtime._order_provider_cancellation_facade
                and context.submit_port is runtime._submit_port
                and context.cancel_port is runtime._cancel_port
                and context.owner_thread_invoker is runtime.owner_thread_invoker
                and context.registered_sim_authority
                is getattr(runtime, "_registered_sim_authority", None)
                and context.request_account_validator
                is getattr(runtime, "_request_account_validator", None)
                and context.submit_context_resolver
                is getattr(runtime, "_submit_context_resolver", None)
                and context.cancel_authorization_validator
                is getattr(runtime, "_cancel_authorization_validator", None)
                and context.order_provider_authority_source
                is getattr(runtime, "_order_provider_authority_source", None)
                and context.execution_economics_owner
                is getattr(runtime, "_execution_economics_owner", None)
                and context.execution_economics_issuer
                is getattr(runtime, "_execution_economics_issuer", None)
                and (
                    (context.execution_economics_owner is None)
                    == (context.execution_economics_issuer is None)
                )
                and (
                    market_stream is None
                    or (
                        type(market_stream) is CtpMarketStream
                        and market_stream.ctp_env_profile
                        == trader_config.ctp_env_profile
                        and market_stream.md_front == trader_config.md_front
                        and market_stream.broker_id == trader_config.broker_id
                        and market_stream.user_id == trader_config.user_id
                    )
                )
                and (
                    reader is None
                    or (
                        type(reader) is CtpInstrumentMetadataReader
                        and reader.request_feed is self._feed
                        and reader.market_stream
                        is runtime._order_provider_market_stream
                        and reader._owner_thread_id == runtime.owner_thread_id
                    )
                )
            )
        except Exception:
            return False

    def resolve_trader(self, feed: object) -> object:
        if feed is not self._feed:
            raise ctp_client.CtpExecutionGateError(
                "ctp_runtime_feed_binding_mismatch"
            )

        def validate_on_owner() -> object:
            runtime = self._runtime
            trader = self._trader
            owner = self._execution_owner
            try:
                runtime._assert_owner_thread()
                ready = runtime.is_ready()
                runtime_trader = runtime._trader
                runtime_owner = runtime._execution_owner
                generation = runtime._session_generation_id
                phase = runtime._phase
                closed = runtime._closed
                lease_healthy = runtime._lease_healthy
                owner_trader = owner._trader
                owner_generation = owner._session_generation_id
                owner_thread = runtime.owner_thread
                owner_port_thread = owner._thread
                submit_port_thread = runtime._submit_port._thread
                cancel_port_thread = runtime._cancel_port._thread
                trader_ready = trader.is_read_only_ready
                settlement_safe = trader.auto_settlement_confirm
            except Exception:
                raise ctp_client.CtpExecutionGateError(
                    "ctp_runtime_feed_binding_unavailable"
                ) from None
            if (
                ready is not True
                or phase != "READY"
                or closed is not False
                or lease_healthy is not True
                or runtime_trader is not trader
                or runtime_owner is not owner
                or generation != self._session_generation_id
                or type(trader) is not ctp_client.TraderClient
                or owner_trader is not trader
                or owner_generation != self._session_generation_id
                or owner_thread is not self._owner_thread
                or threading.current_thread() is not self._owner_thread
                or owner_port_thread is not self._owner_thread
                or submit_port_thread is not self._owner_thread
                or cancel_port_thread is not self._owner_thread
                or trader_ready is not True
                or settlement_safe is not False
            ):
                raise ctp_client.CtpExecutionGateError(
                    "ctp_runtime_feed_binding_unavailable"
                )
            return trader

        if threading.current_thread() is self._owner_thread:
            trader = validate_on_owner()
        else:
            trader = self._owner_thread_invoker.call_on_owner_thread(
                validate_on_owner,
                timeout_seconds=5.0,
            )
        if trader is not self._trader:
            raise ctp_client.CtpExecutionGateError(
                "ctp_runtime_feed_binding_mismatch"
            )
        return trader


def _attach_runtime_owned_ctp_request_feed(feed: object, runtime: object) -> None:
    """Bind one exact selected future feed to an already-ready runtime client.

    The caller is ``CtpExecutionRuntime`` on its captured owner thread. This
    deliberately does not infer RegisteredSim authority, catalog facts, or an
    order authorization from the selected account/session.
    """

    if type(feed) is not CtpRequestDataFuture:
        raise ctp_client.CtpExecutionGateError(
            "ctp_runtime_feed_type_unsupported"
        )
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
        raise ctp_client.CtpExecutionGateError(
            "ctp_runtime_feed_binding_unavailable"
        ) from None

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
        raise ctp_client.CtpExecutionGateError(
            "ctp_runtime_feed_binding_unavailable"
        )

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
        raise ctp_client.CtpExecutionGateError(
            "ctp_runtime_feed_binding_route_mismatch"
        )

    with feed._connect_lock:
        if (
            feed._trader is not None
            or feed._native_stop_pending is not False
            or feed._connected is not False
            or feed._managed_runtime_binding is not None
        ):
            raise ctp_client.CtpExecutionGateError(
                "ctp_runtime_feed_binding_already_attached"
            )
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


class CtpMarketStreamSubscriptionError(RuntimeError):
    """Finite no-mutation rejection from the CTP quote subscription boundary."""

    _CODES = frozenset(
        {
            "CTP_MD_RESUBSCRIBE_REQUIRES_FRESH_STREAM",
            "CTP_MD_RETIRED_SUBSCRIPTION_LIMIT",
        }
    )

    def __init__(self, code: str) -> None:
        self.code = code if type(code) is str and code in self._CODES else "CTP_MD_SUBSCRIPTION_REJECTED"
        super().__init__(self.code)


def _is_exact_ctp_order_ref(value: Any) -> bool:
    return type(value) is str and len(value) == 12 and value.isascii() and value.isdecimal()


def _safe_native_return_type_name(value: Any) -> str:
    """Return a small diagnostic type name without trusting a custom metaclass."""
    try:
        name = type(value).__name__
    except BaseException:
        return "unavailable"
    if (
        type(name) is not str
        or not name
        or len(name) > 64
        or not name.isascii()
        or not all(character.isalnum() or character == "_" for character in name)
    ):
        return "unavailable"
    return name


_CTP_MANAGED_QUOTE_V2_RECEIPT_SEAL = object()
_CTP_QUOTE_CLOCK_SOURCE_SCOPE_SEAL = object()


@dataclass(frozen=True)
class CtpQuoteClockSourceScope:
    """Opaque identity for one authenticated native MD callback session.

    This binds the producer's actual process monotonic source and MD session to
    a particular stream/client/callback capability.  It does not calibrate
    exchange event timestamps, prove freshness, or grant execution
    qualification.
    """

    source: str
    clock_domain_id: str
    clock_source_session_id: str
    clock_source: str
    connection_generation: int
    _seal: object = field(repr=False, compare=False)
    _stream: Any = field(repr=False, compare=False)
    _stream_token: object = field(repr=False, compare=False)
    _client: Any = field(repr=False, compare=False)
    _client_token: int = field(repr=False, compare=False)
    _client_generation: int = field(repr=False, compare=False)
    _callback_capability: object = field(repr=False, compare=False)
    _clock_source_callable: Any = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._seal is not _CTP_QUOTE_CLOCK_SOURCE_SCOPE_SEAL:
            raise ValueError("CTP quote clock source scopes are issued by CtpMarketStream")


@dataclass(frozen=True)
class _CtpManagedQuoteV2Receipt:
    """Opaque proof that one row came from a live native MD callback.

    The receipt deliberately contains no configurable qualification facts.
    CTP's raw market-data callback cannot prove clock calibration, freshness,
    or a rule-set identity, so configuration and subscription topics remain
    diagnostic only.  A future native evidence authority may extend this
    private contract; until then, ``execution_qualified`` remains false.
    """

    _seal: object
    _stream: Any
    _stream_token: object
    _ticker: CtpTickerData
    symbol: str
    connection_generation: int
    subscription_epoch: int
    ingest_seq: int
    source: str
    rules_hash: str
    clock_domain_id: str
    clock_source_session_id: str
    source_clock_quality: str
    receive_clock_quality: str
    source_clock_error_ms: float | None
    receive_clock_error_ms: float | None
    freshness_verified: bool
    execution_qualified: bool
    clock_source_scope: CtpQuoteClockSourceScope


def _is_current_ctp_quote_clock_source_scope(
    scope: Any,
    stream: Any,
    *,
    require_authenticated: bool,
) -> bool:
    """Validate the opaque scope against the exact active native MD session."""

    if type(scope) is not CtpQuoteClockSourceScope or type(stream) is not CtpMarketStream:
        return False
    if (
        scope._seal is not _CTP_QUOTE_CLOCK_SOURCE_SCOPE_SEAL
        or scope._stream is not stream
        or scope._stream_token is not getattr(stream, "_managed_quote_v2_stream_token", None)
        or scope._client is not getattr(stream, "_md_client", None)
        or scope._client_token != getattr(stream, "_md_client_token", None)
        or scope._callback_capability
        is not getattr(stream, "_managed_quote_v2_callback_capability", None)
    ):
        return False
    try:
        generation = int(getattr(stream, "_connection_generation", 0) or 0)
        client_generation = getattr(scope._client, "connection_generation", None)
    except Exception:
        return False
    if not (
        scope.source == "ctp.native.md"
        and type(scope.clock_domain_id) is str
        and scope.clock_domain_id
        and type(scope.clock_source_session_id) is str
        and len(scope.clock_source_session_id) == 32
        and all(character in "0123456789abcdef" for character in scope.clock_source_session_id)
        and type(scope.clock_source) is str
        and scope.clock_source
        and scope.clock_domain_id
        == f"ctp-md-process:{os.getpid()}:monotonic:{scope.clock_source_session_id}"
        and type(scope.connection_generation) is int
        and scope.connection_generation > 0
        and scope.connection_generation == generation
        and type(scope._client_generation) is int
        and scope._client_generation > 0
        and type(client_generation) is int
        and client_generation == scope._client_generation
        and callable(scope._clock_source_callable)
    ):
        return False
    if require_authenticated and getattr(stream, "state", None) is not ConnectionState.AUTHENTICATED:
        return False
    return True


def _get_ctp_managed_quote_v2_receipt(
    ticker: Any,
    stream: Any,
) -> dict[str, Any] | None:
    """Return a native-only V2 receipt bound to its ticker and live stream.

    This is an internal parent-SDK bridge.  It intentionally rejects a
    hand-built ``CtpTickerData``, a copied receipt, a stream replacement, and
    stale generation/subscription state.  It does not expose a way for public
    ``exchange_kwargs`` or subscription topics to manufacture qualification.
    """

    if container_class(ticker) is not CtpTickerData or type(stream) is not CtpMarketStream:
        return None
    receipt = getattr(ticker, "_managed_quote_v2_receipt", None)
    if (
        type(receipt) is not _CtpManagedQuoteV2Receipt
        or receipt._seal is not _CTP_MANAGED_QUOTE_V2_RECEIPT_SEAL
        or receipt._ticker is not ticker
        or receipt._stream is not stream
        or receipt._stream_token is not getattr(stream, "_managed_quote_v2_stream_token", None)
        or not _is_current_ctp_quote_clock_source_scope(
            receipt.clock_source_scope,
            stream,
            require_authenticated=True,
        )
    ):
        return None
    try:
        stream_generation = int(getattr(stream, "_connection_generation", 0) or 0)
        stream_epoch = int(getattr(stream, "_subscription_epoch", 0) or 0)
        ticker_generation = int(getattr(ticker, "connection_generation", 0) or 0)
        ticker_epoch = int(getattr(ticker, "subscription_epoch", 0) or 0)
        ticker_seq = int(getattr(ticker, "ingest_seq", 0) or 0)
    except (TypeError, ValueError):
        return None
    symbol = str(ticker.get_symbol_name() or "").strip()
    if not (
        symbol
        and receipt.symbol == symbol
        and receipt.connection_generation > 0
        and receipt.connection_generation == stream_generation == ticker_generation
        and receipt.subscription_epoch > 0
        and receipt.subscription_epoch == stream_epoch == ticker_epoch
        and receipt.ingest_seq > 0
        and receipt.ingest_seq == ticker_seq
        and receipt.source == receipt.clock_source_scope.source
        and receipt.clock_domain_id == ticker.clock_domain_id
        and receipt.source == ticker.source
        and receipt.clock_source_scope.clock_domain_id == receipt.clock_domain_id
        and receipt.clock_source_scope.clock_source_session_id
        == receipt.clock_source_session_id
    ):
        return None
    return {
        "symbol": receipt.symbol,
        "connection_generation": receipt.connection_generation,
        "subscription_epoch": receipt.subscription_epoch,
        "ingest_seq": receipt.ingest_seq,
        "source": receipt.source,
        "rules_hash": receipt.rules_hash,
        "clock_domain_id": receipt.clock_domain_id,
        "clock_source_session_id": receipt.clock_source_session_id,
        "clock_source": receipt.clock_source_scope.clock_source,
        "source_clock_quality": receipt.source_clock_quality,
        "receive_clock_quality": receipt.receive_clock_quality,
        "source_clock_error_ms": receipt.source_clock_error_ms,
        "receive_clock_error_ms": receipt.receive_clock_error_ms,
        "freshness_verified": receipt.freshness_verified,
        "execution_qualified": receipt.execution_qualified,
    }


CTP_OFFSET_FLAG = {
    "open": "0",
    "close": "1",
    "force_close": "2",
    "close_today": "3",
    "close_yesterday": "4",
    "force_close_yesterday": "5",
    "local_force_close": "6",
}
CTP_DIRECTION_FLAG = {"buy": "0", "sell": "1"}
_ctp_field_logger = get_logger("ctp_field_converter")


# THOST_TERT_* values for SubscribePrivateTopic/SubscribePublicTopic.
_PRIVATE_TOPIC_RESUME_TYPES = {"restart": 0, "resume": 1, "quick": 2}


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _query_evidence(result: QueryResult[Any]) -> dict[str, Any]:
    evidence = result.as_dict(include_records=False)
    return {
        "query_result": evidence,
        "query_complete": result.complete,
        "evidence_complete": result.complete,
        "query_request_id": result.request_id,
        "query_connection_generation": result.connection_generation,
        "query_is_last_seen": result.is_last_seen,
        "query_error_code": result.error_code,
        "query_error_message": result.error_message,
        "query_timed_out": result.timed_out,
        "query_unsupported": result.unsupported,
    }


def _positive_int_lot(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or value in (None, ""):
        raise ValueError(f"CTP order {field_name} must be a positive integer lot.")
    try:
        lot = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"CTP order {field_name} must be a positive integer lot.") from exc
    if not lot.is_finite() or lot <= 0 or lot != lot.to_integral_value():
        raise ValueError(f"CTP order {field_name} must be a positive integer lot.")
    return int(lot)


_CTP_INVALID_FLOAT_THRESHOLD = Decimal(str(float_info.max)) / 2
_CTP_QUOTE_INVALID_FLOAT_THRESHOLD = float_info.max / 2


def _positive_ctp_price(value: Any, field_name: str = "price") -> float:
    """Reject non-finite values and CTP's DBL_MAX missing-value sentinel."""
    if isinstance(value, bool) or value in (None, ""):
        raise ValueError(f"CTP order {field_name} must be a positive price with a finite value.")
    try:
        price = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(
            f"CTP order {field_name} must be a positive price with a finite value."
        ) from exc
    if not price.is_finite() or price <= 0 or abs(price) >= _CTP_INVALID_FLOAT_THRESHOLD:
        raise ValueError(f"CTP order {field_name} must be a positive price with a finite value.")
    return float(price)


def _append_quote_quality_flag(row: CtpTickerData, flag: str) -> None:
    if flag not in row.quality_flags:
        row.quality_flags.append(flag)


def _valid_ctp_quote_number(value: Any, *, positive: bool = False) -> bool:
    if isinstance(value, bool) or value in (None, ""):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    if not isfinite(number) or abs(number) >= _CTP_QUOTE_INVALID_FLOAT_THRESHOLD:
        return False
    return number > 0 if positive else number >= 0


def _raw_quote_value(row: CtpTickerData, field_name: str, fallback: Any) -> Any:
    raw = getattr(row, "ticker_info", None)
    if isinstance(raw, dict):
        return raw.get(field_name)
    return fallback


def _empty_ctp_quote_side(price: Any, volume: Any) -> bool:
    """True for a book side CTP reports as empty: no depth and no price.

    CTP fills an empty side's price with its DBL_MAX missing-value sentinel
    (some fronts send 0).  NaN, infinity or any depth is malformed, not empty.
    """
    if not _valid_ctp_quote_number(volume) or float(volume) != 0:
        return False
    if isinstance(price, bool) or price in (None, ""):
        return False
    try:
        number = float(price)
    except (TypeError, ValueError):
        return False
    return number == 0 or (isfinite(number) and number >= _CTP_QUOTE_INVALID_FLOAT_THRESHOLD)


def _ctp_limit_locked_side(row: CtpTickerData) -> str | None:
    """Return ``"UP"``/``"DOWN"`` for a one-sided book exactly at its limit price.

    Limit up: the bid quotes exactly the snapshot's ``UpperLimitPrice`` with
    depth and the ask side is empty; limit down mirrors it at
    ``LowerLimitPrice``.  Both limits and the last price must be valid and the
    last price must lie within the limits of the same snapshot.  Anything else
    (a near miss, an empty side with depth, a crossed book) is not recognised,
    so a damaged quote cannot pass as a limit lock.
    """
    upper = _raw_quote_value(row, "UpperLimitPrice", row.get_upper_limit_price())
    lower = _raw_quote_value(row, "LowerLimitPrice", row.get_lower_limit_price())
    last = _raw_quote_value(row, "LastPrice", row.get_last_price())
    if not (
        _valid_ctp_quote_number(upper, positive=True)
        and _valid_ctp_quote_number(lower, positive=True)
        and _valid_ctp_quote_number(last, positive=True)
        and float(lower) < float(upper)
        and float(lower) <= float(last) <= float(upper)
    ):
        return None
    bid = _raw_quote_value(row, "BidPrice1", row.get_bid_price())
    ask = _raw_quote_value(row, "AskPrice1", row.get_ask_price())
    bid_volume = _raw_quote_value(row, "BidVolume1", row.get_bid_volume())
    ask_volume = _raw_quote_value(row, "AskVolume1", row.get_ask_volume())

    def quoting(price: Any, volume: Any, limit: Any) -> bool:
        return (
            _valid_ctp_quote_number(price, positive=True)
            and float(price) == float(limit)
            and _valid_ctp_quote_number(volume, positive=True)
        )

    if quoting(bid, bid_volume, upper) and _empty_ctp_quote_side(ask, ask_volume):
        return "UP"
    if quoting(ask, ask_volume, lower) and _empty_ctp_quote_side(bid, bid_volume):
        return "DOWN"
    return None


def _validate_ctp_quote(row: CtpTickerData) -> bool:
    """Flag malformed required fields before they can update trusted state.

    A one-sided book whose quoting side sits exactly at the exchange limit
    price of the same snapshot is valid (``LIMIT_LOCKED_UP``/``_DOWN``; user
    decision 6, iteration 62): the venue judges orders against it (D62-33).
    ``LOCKED_BOOK``, ``ZERO_DEPTH`` and the limit flags are warnings; they never
    make the quote invalid.
    """
    row.init_data()
    valid = True
    limit_locked = _ctp_limit_locked_side(row)
    empty_side = {"UP": "ASK_PRICE", "DOWN": "BID_PRICE"}.get(limit_locked or "")
    for field_name, raw_name, value in (
        ("LAST_PRICE", "LastPrice", row.get_last_price()),
        ("BID_PRICE", "BidPrice1", row.get_bid_price()),
        ("ASK_PRICE", "AskPrice1", row.get_ask_price()),
    ):
        if field_name == empty_side:
            continue
        if not _valid_ctp_quote_number(_raw_quote_value(row, raw_name, value), positive=True):
            _append_quote_quality_flag(row, f"INVALID_{field_name}")
            valid = False
    for field_name, raw_name, value in (
        ("BID_VOLUME", "BidVolume1", row.get_bid_volume()),
        ("ASK_VOLUME", "AskVolume1", row.get_ask_volume()),
        ("CUM_VOLUME", "Volume", row.get_cumulative_volume()),
        ("OPEN_INTEREST", "OpenInterest", row.get_open_interest()),
    ):
        if not _valid_ctp_quote_number(_raw_quote_value(row, raw_name, value)):
            _append_quote_quality_flag(row, f"INVALID_{field_name}")
            valid = False
    bid = row.get_bid_price()
    ask = row.get_ask_price()
    if _valid_ctp_quote_number(bid, positive=True) and _valid_ctp_quote_number(ask, positive=True):
        if float(bid) > float(ask):
            _append_quote_quality_flag(row, "CROSSED_BOOK")
            valid = False
        elif float(bid) == float(ask):
            _append_quote_quality_flag(row, "LOCKED_BOOK")
    if row.get_bid_volume() == 0 or row.get_ask_volume() == 0:
        _append_quote_quality_flag(row, "ZERO_DEPTH")
    if valid and limit_locked is not None:
        # Only a quote that is otherwise valid is marked as limit-locked.
        _append_quote_quality_flag(row, f"LIMIT_LOCKED_{limit_locked}")
    return valid


def _safe_ctp_quote_number(value: Any) -> float:
    """Return a finite transport value while retaining invalidity in quality flags."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not isfinite(number) or abs(number) >= _CTP_QUOTE_INVALID_FLOAT_THRESHOLD:
        return 0.0
    return number


def _resolve_ctp_runtime_kwargs(kwargs: dict[str, Any]) -> tuple[dict[str, Any], str]:
    resolved = dict(kwargs)
    broker_id = str(resolved.get("broker_id") or os.environ.get("CTP_BROKER_ID") or "").strip()
    user_id = str(
        resolved.get("user_id")
        or resolved.get("investor_id")
        or os.environ.get("CTP_USER_ID")
        or ""
    ).strip()
    password = str(resolved.get("password") or os.environ.get("CTP_PASSWORD") or "").strip()
    auth_code = str(
        resolved.get("auth_code") or os.environ.get("CTP_AUTH_CODE") or "0000000000000000"
    ).strip()
    app_id = str(
        resolved.get("app_id") or os.environ.get("CTP_APP_ID") or "simnow_client_test"
    ).strip()
    td_front = str(resolved.get("td_front") or resolved.get("td_address") or "").strip()
    md_front = str(resolved.get("md_front") or resolved.get("md_address") or "").strip()
    static_td = str(os.environ.get("CTP_TD_FRONT") or "").strip()
    static_md = str(os.environ.get("CTP_MD_FRONT") or "").strip()
    had_partial_explicit_front = bool(td_front) != bool(md_front)
    claimed_profile = (
        str(
            resolved.get("ctp_env_profile")
            or resolved.get("ctp_profile")
            or os.environ.get("CTP_ENV_PROFILE")
            or ""
        )
        .strip()
        .lower()
    )
    auto_detect_fronts = _as_bool(resolved.get("auto_detect_fronts"), default=False)
    supplied_td = td_front or static_td
    supplied_md = md_front or static_md
    if (
        claimed_profile
        and claimed_profile != "config_front_pair"
        and not auto_detect_fronts
        and bool(supplied_td) != bool(supplied_md)
    ):
        raise ValueError("claimed CTP profile requires both td_front and md_front, or neither")
    required_profile = (
        str(resolved.get("require_ctp_profile") or resolved.get("ctp_required_profile") or "")
        .strip()
        .lower()
    )
    if required_profile and (td_front or md_front) and not claimed_profile:
        raise RuntimeError(
            "required CTP profile cannot be proven from explicit fronts without ctp_env_profile"
        )
    if claimed_profile and required_profile:
        required_matches = (
            claimed_profile == required_profile
            or (required_profile == "set1" and claimed_profile.startswith("set1_"))
            or (required_profile == "set2" and claimed_profile.startswith("set2_"))
        )
        if not required_matches:
            raise RuntimeError(
                f"required CTP profile {required_profile!r}, configured {claimed_profile!r}"
            )
    if claimed_profile == "config_front_pair":
        # The owner must supply one explicit pair; process-level fronts and
        # reachability probes are not evidence of this configured identity.
        if auto_detect_fronts or not td_front or not md_front:
            raise ValueError("config_front_pair requires an explicit td_front and md_front")
        resolved.update(
            {
                "broker_id": broker_id,
                "user_id": user_id,
                "password": password,
                "auth_code": auth_code,
                "app_id": app_id,
                "td_front": td_front,
                "md_front": md_front,
                "ctp_environment": str(resolved.get("ctp_environment") or "custom").strip(),
                "ctp_env_profile": "config_front_pair",
                "ctp_env_readiness": "explicit_configured_pair_unverified",
            }
        )
        return resolved, "config_front_pair"
    front_probe_timeout = resolved.get("front_probe_timeout", 3.0)
    env_name = ""
    selected_environment = "custom"
    env_readiness = "explicit_front_override" if td_front and md_front else "unknown"
    auto_detected_selection = False
    if auto_detect_fronts:
        if bool(td_front) != bool(md_front):
            raise ValueError("auto-detected CTP front override requires both td_front and md_front")
        if not td_front and not md_front:
            # Process-wide CTP_TD/MD variables are compatibility state, not a
            # per-call override. Re-probe from the frozen profile family so a
            # pair selected before a VPN/network change cannot silently win.
            selection = select_reachable_ctp_environment(
                str(resolved.get("ctp_env") or ""),
                profile=claimed_profile or None,
                require_profile=required_profile or None,
                front_probe_timeout=front_probe_timeout,
            )
            td_front = selection.td_front
            md_front = selection.md_front
            claimed_profile = selection.profile
            env_name = selection.profile
            env_readiness = selection.readiness
            selected_environment = selection.environment
            auto_detected_selection = True
    elif claimed_profile and not td_front and not md_front and static_td and static_md:
        td_front, md_front = static_td, static_md
    elif claimed_profile and not td_front and not md_front:
        td_front, md_front = official_simnow_fronts(claimed_profile)

    if not td_front or not md_front:
        if os.environ.get("CTP_ENV") or not static_td or not static_md:
            selection = select_ctp_environment(require_profile=required_profile)
            td_front = td_front or selection.td_front
            md_front = md_front or selection.md_front
            env_name = selection.profile
            env_readiness = selection.readiness
            selected_environment = selection.environment
        else:
            td_front = td_front or static_td
            md_front = md_front or static_md
            env_name = "custom_front_override"
            env_readiness = "explicit_front_override"
        if had_partial_explicit_front:
            env_name = "mixed_front_override"
            env_readiness = "mixed_front_unverified"
            selected_environment = "custom"
    elif claimed_profile:
        if not verify_official_simnow_profile(td_front, md_front, claimed_profile):
            raise ValueError(
                f"claimed CTP profile {claimed_profile!r} does not match its official fronts"
            )
        env_name = claimed_profile
        env_readiness = (
            "tcp_pair_reachable" if auto_detected_selection else "explicit_official_pair"
        )
        selected_environment = "simnow"
    else:
        env_name = "custom_front_override"
    resolved.update(
        {
            "broker_id": broker_id,
            "user_id": user_id,
            "password": password,
            "auth_code": auth_code,
            "app_id": app_id,
            "td_front": td_front,
            "md_front": md_front,
            "ctp_environment": selected_environment,
            "ctp_env_profile": env_name,
            "ctp_env_readiness": env_readiness,
        }
    )
    return resolved, env_name


def _sanitize_ctp_field_value(value):
    if isinstance(value, str):
        return value.encode("gbk", errors="ignore").decode("gbk", errors="ignore")
    return value


def _ctp_field_to_dict(field):
    if field is None:
        return {}
    result = {}
    for attr in dir(field):
        if attr.startswith("_") or attr in {"this", "thisown"}:
            continue
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UnicodeWarning)
                value = getattr(field, attr)
            if not callable(value):
                result[attr] = _sanitize_ctp_field_value(value)
        except Exception as exc:
            _ctp_field_logger.debug(
                f"Failed to access CTP field attribute '{attr}': {exc}", exc_info=False
            )
    return result


class CtpVolumeDeltaTracker:
    """The single SDK authority for CTP cumulative-volume conversion.

    Volume accounting is a bar-only fact (D62-38, iteration 62).  A scope's
    first row (``BASELINE``, or ``CONNECTION_OR_TRADING_DAY_RESET`` after a
    connection, subscription or trading-day change) and a cumulative-volume
    decrease (``VOLUME_RESET``) only make that row's volume incomplete; the row
    stays ``continuous``.  CTP market data carries no message sequence, so the
    tracker never knows of a lost message.  An ``OUT_OF_ORDER`` row (an ingest
    number not after the last one of its scope) leaves the state untouched and
    is never continuous; the market stream drops it.
    """

    def __init__(self) -> None:
        self._state: dict[tuple[str, str], dict[str, Any]] = {}

    def apply(self, row: CtpTickerData) -> CtpTickerData:
        row.init_data()
        instrument = row.get_symbol_name() or ""
        key = (str(row.exchange_id or ""), instrument)
        total = float(row.get_cumulative_volume() or 0.0)
        scope = (
            int(row.connection_generation or 0),
            int(getattr(row, "subscription_epoch", 0) or 0),
            str(row.trading_day or ""),
        )
        previous = self._state.get(key)
        delta = 0.0
        complete = False
        quality = "BASELINE"
        if previous is not None:
            if previous["scope"] != scope:
                quality = "CONNECTION_OR_TRADING_DAY_RESET"
            elif row.ingest_seq and row.ingest_seq <= previous["ingest_seq"]:
                quality = "OUT_OF_ORDER"
                row.quality_flags.append("OUT_OF_ORDER")
            elif total < previous["cum_volume"]:
                quality = "VOLUME_RESET"
                row.quality_flags.append("VOLUME_GAP")
            else:
                delta = total - previous["cum_volume"]
                complete = True
                quality = "CONTINUOUS"
        if quality != "OUT_OF_ORDER":
            self._state[key] = {
                "scope": scope,
                "cum_volume": total,
                "ingest_seq": int(row.ingest_seq or 0),
            }
        return row.apply_volume_delta(
            delta,
            complete=complete,
            quality=quality,
            continuity_status="gap" if quality == "OUT_OF_ORDER" else "continuous",
        )


class CtpRequestData(Feed):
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
        self.private_topic_mode = str(
            resolved_kwargs.get("private_topic_mode") or "quick"
        ).strip().lower()
        if self.private_topic_mode not in ("quick", "restart", "resume"):
            raise ValueError("private_topic_mode must be quick, restart or resume")

    def _install_gateway_return_buffer(self, buffer):
        """Bind one exact provider buffer to a fresh request feed."""
        from bt_api_ctp.gateway_return_buffer import CtpGatewayReturnBuffer
        with self._connect_lock:
            if (type(buffer) is not CtpGatewayReturnBuffer or self._trader is not None
                    or self._native_stop_pending is not False
                    or buffer._broker_id != self._execution_bound_broker_id
                    or buffer._investor_id != self._execution_bound_user_id
                    or self._connected is not False or self._managed_runtime_binding is not None
                    or self._gateway_return_buffer is not None):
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
            raise ctp_client.CtpExecutionGateError(
                "ctp_runtime_feed_gate_control_unavailable"
            )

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
            raise ctp_client.CtpExecutionGateError(
                "ctp_simnow_credential_binding_required"
            )
        with self._connect_lock:
            if (
                capability is not self._execution_gate_capability
                or not ctp_client._is_ctp_core_execution_authority(capability)
            ):
                raise ctp_client.CtpExecutionGateError(
                    "ctp_execution_gate_capability_mismatch"
                )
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
                raise ctp_client.CtpExecutionGateError(
                    "ctp_simnow_credential_binding_rejected"
                )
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
                    raise ctp_client.CtpExecutionGateError(
                        "ctp_runtime_feed_client_unavailable"
                    )
                if getattr(trader, "trusted_flow_binding", None) != flow_binding(self._trusted_flow):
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
                if getattr(trader, "trusted_flow_binding", None) != flow_binding(self._trusted_flow):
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
                    trader.disarm_execution_gate(
                        capability, "ctp_execution_gate_feed_disconnected"
                    )

            if type(trader) is not ctp_client.TraderClient:
                raise BtConnectionError("CTP", "native stop receipt unavailable")
            try:
                stop_and_wait = getattr(trader, "stop_startup_and_wait", None)
                attempt_before = getattr(trader, "native_startup_attempt", None)
            except Exception:
                raise BtConnectionError(
                    "CTP", "native stop receipt unavailable"
                ) from None
            if (
                not callable(stop_and_wait)
                or type(attempt_before) is not ctp_client.CtpNativeStartupAttempt
            ):
                raise BtConnectionError("CTP", "native stop receipt unavailable")

            try:
                receipt = stop_and_wait(
                    timeout=_CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS
                )
                attempt_after = trader.native_startup_attempt
            except Exception:
                raise BtConnectionError(
                    "CTP", "native stop receipt remains unverified"
                ) from None

            if type(attempt_after) is not ctp_client.CtpNativeStartupAttempt:
                raise BtConnectionError("CTP", "native stop receipt is invalid")
            if (
                attempt_after._client_binding is not attempt_before._client_binding
            ):
                raise BtConnectionError("CTP", "native stop receipt binding changed")

            if type(receipt) is ctp_client.CtpNativeStartupStopReceipt:
                matching_attempt = (
                    receipt._client_binding is attempt_before._client_binding
                    and receipt._client_binding is attempt_after._client_binding
                    and receipt.api_attempt_id == attempt_after.api_attempt_id
                )
                completed_startup = (
                    receipt.complete is True
                    and (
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
                )
                if not matching_attempt or not completed_startup:
                    raise BtConnectionError(
                        "CTP", "native startup stop receipt is unverified"
                    )
            elif type(receipt) is ctp_client.CtpNativeStopReceipt:
                if (
                    attempt_after.api_attempt_id != attempt_before.api_attempt_id
                    or attempt_after.phase != attempt_before.phase
                ):
                    raise BtConnectionError(
                        "CTP", "native stop attempt changed during receipt"
                    )
                try:
                    current_generation = trader.connection_generation
                except Exception:
                    raise BtConnectionError(
                        "CTP", "native stop generation is unverified"
                    ) from None
                if (
                    receipt.complete is not True
                    or type(receipt.connection_generation) is not int
                    or receipt.connection_generation <= 0
                    or receipt.connection_generation != current_generation
                ):
                    raise BtConnectionError(
                        "CTP", "native stop receipt is unverified"
                    )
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
                            type(current_attempt)
                            is not ctp_client.CtpNativeStartupAttempt
                            or current_attempt.api_attempt_id
                            != attempt_after.api_attempt_id
                            or current_attempt.phase != attempt_after.phase
                            or current_attempt._client_binding
                            is not attempt_after._client_binding
                            or trader._starting_generation is not None
                            or trader._api is not None
                            or trader._native_stop_in_progress is not False
                        ):
                            raise BtConnectionError(
                                "CTP", "native stop owner changed after receipt"
                            )
                        if type(receipt) is ctp_client.CtpNativeStopReceipt:
                            if (
                                current_attempt.api_attempt_id
                                != attempt_before.api_attempt_id
                                or current_attempt.phase != attempt_before.phase
                                or trader._connection_generation
                                != receipt.connection_generation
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

    def _make_request_data(
        self, data_list, request_type, symbol_name=None, extra_data=None, status=True
    ):
        payload = extra_data.copy() if extra_data else {}
        payload.setdefault("exchange_name", self.exchange_name)
        payload.setdefault("symbol_name", symbol_name or "")
        payload.setdefault("asset_type", self.asset_type)
        payload.setdefault("request_type", request_type)
        request = RequestData(data_list, payload, status=status)
        request.data = data_list
        request.has_been_init_data = True
        return request

    def get_account(self, symbol=None, extra_data=None, **kwargs):
        self._ensure_connected()
        trader = self._trader
        if trader is None:
            return self._make_request_data([], "get_account", symbol, extra_data, status=False)
        result = trader.query_account_result(timeout=kwargs.get("timeout", 5))
        payload = dict(extra_data or {})
        payload.update(_query_evidence(result))
        rows = [
            CtpAccountData(_ctp_field_to_dict(raw), symbol, self.asset_type, True)
            for raw in result.records
        ]
        snapshot_complete = result.complete and len(rows) == 1
        payload["account_snapshot_complete"] = snapshot_complete
        if result.complete and not rows:
            payload["account_snapshot_error"] = "complete_query_returned_no_account"
        elif result.complete and len(rows) > 1:
            payload["account_snapshot_error"] = "complete_query_returned_multiple_accounts"
        return self._make_request_data(
            rows if snapshot_complete else [],
            "get_account",
            symbol,
            payload,
            status=snapshot_complete,
        )

    def get_balance(self, symbol=None, extra_data=None, **kwargs):
        return self.get_account(symbol, extra_data, **kwargs)

    def get_position(self, symbol=None, extra_data=None, **kwargs):
        self._ensure_connected()
        trader = self._trader
        if trader is None:
            return self._make_request_data([], "get_position", symbol, extra_data, status=False)
        result = trader.query_positions_result(timeout=kwargs.get("timeout", 5))
        payload = dict(extra_data or {})
        payload.update(_query_evidence(result))
        rows = []
        for raw in result.records:
            data = _ctp_field_to_dict(raw)
            rows.append(
                CtpPositionData(data, data.get("InstrumentID", symbol), self.asset_type, True)
            )
        return self._make_request_data(
            rows if result.complete else [],
            "get_position",
            symbol,
            payload,
            status=result.complete,
        )

    def get_tick(self, symbol, extra_data=None, **kwargs):
        return self._make_request_data([], "get_tick", symbol, extra_data, status=False)

    def get_depth(self, symbol, count=5, extra_data=None, **kwargs):
        return self._make_request_data([], "get_depth", symbol, extra_data, status=False)

    def get_kline(self, symbol, period, count=100, extra_data=None, **kwargs):
        return self._make_request_data([], "get_kline", symbol, extra_data, status=False)

    def make_order(
        self,
        symbol,
        volume,
        price=None,
        order_type="buy-limit",
        offset="open",
        post_only=False,
        client_order_id=None,
        extra_data=None,
        **kwargs,
    ):
        return self._make_order_native(
            symbol, volume, price, order_type, offset, post_only,
            client_order_id, extra_data, **kwargs,
        )

    def _make_order_native(
        self,
        symbol,
        volume,
        price=None,
        order_type="buy-limit",
        offset="open",
        post_only=False,
        client_order_id=None,
        extra_data=None,
        **kwargs,
    ):
        execution_capability = kwargs.pop("_execution_capability", None)
        if (
            self._sdk_write_admission_active is True or self.sdk_write_admission_active() is True
        ) and any(
            kwargs.get(name) is not None
            for name in (
                "runtime_order_id", "managed_intent_id", "runtime_action_id", "managed_cancel_intent_id"
            )
        ):
            raise ctp_client.CtpExecutionGateError("ctp_sdk_managed_identity_forbidden")
        exchange_id = kwargs.get("exchange_id", "")
        self._ensure_execution_permitted(execution_capability, symbol, exchange_id)
        if not _is_exact_ctp_order_ref(client_order_id):
            raise ValueError(
                "managed CTP orders require an exact 12-digit ASCII client_order_id"
            )
        self._ensure_trading_ready()
        trader = self._trader
        if trader is None:
            return self._make_request_data([], "make_order", symbol, extra_data, status=False)
        self._ensure_execution_permitted(execution_capability, symbol, exchange_id)
        try:
            side, order_kind = str(order_type or "").lower().split("-", 1)
        except ValueError as exc:
            raise ValueError(
                f"CTP order_type must be '<buy|sell>-limit' (got {order_type!r})."
            ) from exc
        if side not in CTP_DIRECTION_FLAG:
            raise ValueError(f"CTP order side must be buy or sell (got {side!r}).")
        if order_kind != "limit":
            raise ValueError(
                f"CTP order kind {order_kind!r} is unsupported; use a positive-price limit order."
            )
        offset_text = str(offset or "open").lower()
        if offset_text not in CTP_OFFSET_FLAG:
            raise ValueError(f"CTP order offset {offset!r} is unsupported.")
        order_volume = _positive_int_lot(volume, "volume")
        hedge_flag = kwargs.get("hedge_flag", "1")
        if type(hedge_flag) is not str or hedge_flag not in {"1", "2", "3", "5", "6", "7"}:
            raise ValueError("CTP hedge_flag must be a supported single-character CTP flag")
        direction = CTP_DIRECTION_FLAG[side]
        offset_flag = CTP_OFFSET_FLAG[offset_text]
        field = CThostFtdcInputOrderField()
        field.BrokerID = self.broker_id
        field.InvestorID = self.user_id
        field.UserID = self.user_id
        field.InstrumentID = symbol
        if exchange_id:
            field.ExchangeID = exchange_id
        field.Direction = direction
        field.CombOffsetFlag = offset_flag
        field.CombHedgeFlag = hedge_flag
        field.VolumeTotalOriginal = order_volume
        field.MinVolume = 1
        field.ForceCloseReason = "0"
        field.IsAutoSuspend = 0
        field.UserForceClose = 0
        field.ContingentCondition = "1"
        limit_price = _positive_ctp_price(price)
        field.OrderPriceType = "2"
        field.TimeCondition = "3"
        field.VolumeCondition = "1"
        time_in_force = str(kwargs.get("time_in_force") or kwargs.get("tif") or "GFD").upper()
        if time_in_force == "DAY":
            time_in_force = "GFD"
        if time_in_force != "GFD":
            raise ValueError(
                f"CTP time_in_force {time_in_force!r} is unsupported; iteration 22 requires GFD."
            )
        field.LimitPrice = limit_price
        field.OrderRef = client_order_id
        next_req_id = trader._next_request_id()
        if type(next_req_id) is not int or next_req_id <= 0:
            raise ctp_client.CtpExecutionGateError(
                "ctp_execution_gate_order_insert_request_id_invalid"
            )
        field.RequestID = next_req_id
        submit = getattr(trader, "submit_order_insert", None)
        if callable(submit):
            submit_kwargs = {"execution_capability": execution_capability}
            if self._execution_bound_profile == "config_front_pair":
                submit_kwargs.update(
                    runtime_order_id=kwargs.get("runtime_order_id"),
                    managed_intent_id=kwargs.get("managed_intent_id"),
                )
            ret = submit(
                field,
                next_req_id,
                **submit_kwargs,
            )
        else:
            # Do not preserve a raw ``ReqOrderInsert`` compatibility fallback:
            # it would bypass the locked final gate in ``TraderClient`` after
            # the feed has validated its initial authorization.
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_native_contract_unavailable")
        if type(ret) is not int:
            raise CtpOrderSubmissionOutcomeUnknown(
                client_order_id=client_order_id,
                request_id=next_req_id,
                native_return_type=_safe_native_return_type_name(ret),
            )
        order_dict = _ctp_field_to_dict(field)
        order_dict["_ret"] = ret
        order_dict["FrontID"] = getattr(trader, "_front_id", 0)
        order_dict["SessionID"] = getattr(trader, "_session_id", 0)
        if ret != 0:
            return self._make_request_data([], "make_order", symbol, extra_data, status=False)
        return self._make_request_data(
            [
                CtpOrderData._from_local_submit_return(
                    order_dict,
                    symbol,
                    self.asset_type,
                    True,
                    return_code=ret,
                )
            ],
            "make_order",
            symbol,
            extra_data,
        )

    def cancel_order(self, symbol, order_id=None, extra_data=None, **kwargs):
        return self._cancel_order_native(symbol, order_id, extra_data, **kwargs)

    def _cancel_order_native(self, symbol, order_id=None, extra_data=None, **kwargs):
        execution_capability = kwargs.pop("_execution_capability", None)
        if (
            self._sdk_write_admission_active is True or self.sdk_write_admission_active() is True
        ) and any(
            kwargs.get(name) is not None
            for name in (
                "runtime_order_id", "managed_intent_id", "runtime_action_id", "managed_cancel_intent_id"
            )
        ):
            raise ctp_client.CtpExecutionGateError("ctp_sdk_managed_identity_forbidden")
        exchange_id = kwargs.get("exchange_id", "")
        runtime_order_id = kwargs.get("runtime_order_id")
        managed_intent_id = kwargs.get("managed_intent_id")
        runtime_action_id = kwargs.get("runtime_action_id")
        managed_cancel_intent_id = kwargs.get("managed_cancel_intent_id")
        managed_cancel = ctp_client._validate_managed_cancel_identity(
            runtime_order_id=runtime_order_id,
            managed_intent_id=managed_intent_id,
            runtime_action_id=runtime_action_id,
            managed_cancel_intent_id=managed_cancel_intent_id,
        )
        order_ref = kwargs.get("order_ref", "")
        front_id = kwargs.get("front_id", 0)
        session_id = kwargs.get("session_id", 0)
        if managed_cancel:
            ctp_client._validate_managed_cancel_target_values(
                order_ref=order_ref,
                order_sys_id=order_id,
                exchange_id=exchange_id,
                front_id=front_id,
                session_id=session_id,
            )
        self._ensure_execution_permitted(execution_capability, symbol, exchange_id)
        self._ensure_trading_ready()
        trader = self._trader
        if trader is None:
            return self._make_request_data([], "cancel_order", symbol, extra_data, status=False)
        self._ensure_execution_permitted(execution_capability, symbol, exchange_id)
        field = CThostFtdcInputOrderActionField()
        field.BrokerID = self.broker_id
        field.InvestorID = self.user_id
        field.InstrumentID = symbol
        field.ActionFlag = "0"
        if exchange_id:
            field.ExchangeID = exchange_id
        if managed_cancel:
            field.UserID = self.user_id
            field.ExchangeID = exchange_id
            field.OrderRef = order_ref
            field.OrderSysID = order_id
            field.FrontID = front_id
            field.SessionID = session_id
        elif order_id:
            field.OrderSysID = str(order_id)
        if not managed_cancel and order_ref:
            field.OrderRef = str(order_ref)
            field.FrontID = int(front_id) if front_id else trader._front_id
            field.SessionID = int(session_id) if session_id else trader._session_id
        request_id = trader._next_request_id()
        field.RequestID = request_id
        field.OrderActionRef = request_id
        submit = getattr(trader, "submit_order_action", None)
        if callable(submit):
            submit_kwargs = {"execution_capability": execution_capability}
            if managed_cancel:
                submit_kwargs.update(
                    runtime_order_id=runtime_order_id,
                    managed_intent_id=managed_intent_id,
                    runtime_action_id=runtime_action_id,
                    managed_cancel_intent_id=managed_cancel_intent_id,
                )
            ret = submit(field, request_id, **submit_kwargs)
        else:
            # See the insert path above.  A cancellation is also a real CTP
            # write and must cross the typed, locked native gate.
            raise ctp_client.CtpExecutionGateError("ctp_execution_gate_native_contract_unavailable")
        return self._make_request_data(
            [_ctp_field_to_dict(field)],
            "cancel_order",
            symbol,
            extra_data,
            status=(ret == 0),
        )

    def query_order(self, symbol=None, order_id=None, extra_data=None, **kwargs):
        trader = self._trader
        if trader is None or not getattr(trader, "is_read_only_ready", False):
            return self._make_request_data([], "query_order", symbol, extra_data, status=False)
        result = trader.query_orders_result(
            instrument_id=symbol or "",
            exchange_id=kwargs.get("exchange_id", ""),
            order_sys_id=order_id or "",
            timeout=kwargs.get("timeout", 5),
        )
        payload = dict(extra_data or {})
        payload.update(_query_evidence(result))
        rows = []
        for raw in result.records:
            data = raw if isinstance(raw, dict) else _ctp_field_to_dict(raw)
            # OrderRef is local to a front/session and is not an OrderSysID.
            # The native query filters OrderSysID; filter the alternative
            # client reference here before returning public order containers.
            if any(
                kwargs.get(key) is not None and str(data.get(native_key, "")) != str(kwargs[key])
                for key, native_key in (
                    ("order_ref", "OrderRef"),
                    ("front_id", "FrontID"),
                    ("session_id", "SessionID"),
                )
            ):
                continue
            rows.append(CtpOrderData(data, data.get("InstrumentID", symbol), self.asset_type, True))
        return self._make_request_data(
            rows if result.complete else [],
            "query_order",
            symbol,
            payload,
            status=result.complete,
        )

    def get_open_orders(self, symbol=None, extra_data=None, **kwargs):
        response = self.query_order(symbol=symbol, extra_data=extra_data, **kwargs)
        if not response.get_status():
            return self._make_request_data(
                [],
                "get_open_orders",
                symbol,
                response.get_extra_data(),
                status=False,
            )
        rows = []
        for row in response.get_data() or []:
            order = row.init_data()
            if order.get_order_status() in {
                OrderStatus.COMPLETED,
                OrderStatus.CANCELED,
                OrderStatus.REJECTED,
                OrderStatus.EXPIRED,
                OrderStatus.MMP_CANCELED,
                OrderStatus.EXPIRED_IN_MATCH,
            }:
                continue
            if int(order.volume_total or 0) > 0:
                rows.append(order)
        return self._make_request_data(rows, "get_open_orders", symbol, response.get_extra_data())

    def get_deals(
        self,
        symbol=None,
        count=100,
        start_time=None,
        end_time=None,
        extra_data=None,
        **kwargs,
    ):
        trader = self._trader
        if trader is None or not getattr(trader, "is_read_only_ready", False):
            return self._make_request_data([], "get_deals", symbol, extra_data, status=False)
        result = trader.query_trades_result(
            instrument_id=symbol or "",
            exchange_id=kwargs.get("exchange_id", ""),
            trade_id=kwargs.get("trade_id", ""),
            start_time=start_time or "",
            end_time=end_time or "",
            timeout=kwargs.get("timeout", 5),
        )
        payload = dict(extra_data or {})
        payload.update(_query_evidence(result))
        rows = []
        for raw in result.records:
            data = raw if isinstance(raw, dict) else _ctp_field_to_dict(raw)
            rows.append(CtpTradeData(data, data.get("InstrumentID", symbol), self.asset_type, True))
        total_records = len(rows)
        truncated = False
        if count is not None:
            limit = max(int(count), 0)
            truncated = total_records > limit
            rows = rows[-limit:] if limit else []
        snapshot_complete = result.complete and not truncated
        payload.update(
            trade_snapshot_complete=snapshot_complete,
            trade_record_count=total_records,
            returned_trade_record_count=len(rows),
            records_truncated=truncated,
            evidence_complete=snapshot_complete,
        )
        return self._make_request_data(
            rows if snapshot_complete else [],
            "get_deals",
            symbol,
            payload,
            status=snapshot_complete,
        )

    def get_instruments(self, symbol=None, extra_data=None, **kwargs):
        self._ensure_connected()
        trader = self._trader
        if trader is None:
            return self._make_request_data([], "get_instruments", symbol, extra_data, status=False)
        query_kwargs = {
            "instrument_id": symbol or "",
            "exchange_id": kwargs.get("exchange_id", ""),
            "timeout": kwargs.get("timeout", 5),
        }
        product_id = kwargs.get("product_id", "")
        if product_id:
            query_kwargs["product_id"] = product_id
        result = trader.query_instruments_result(**query_kwargs)
        payload = dict(extra_data or {})
        payload.update(_query_evidence(result))
        rows = [raw if isinstance(raw, dict) else _ctp_field_to_dict(raw) for raw in result.records]
        return self._make_request_data(
            rows if result.complete else [],
            "get_instruments",
            symbol,
            payload,
            status=result.complete,
        )

    def get_instrument_margin_rate(self, symbol, extra_data=None, **kwargs):
        self._ensure_connected()
        result = self._trader.query_instrument_margin_rate_result(
            symbol,
            exchange_id=kwargs.get("exchange_id", ""),
            hedge_flag=kwargs.get("hedge_flag", "1"),
            timeout=kwargs.get("timeout", 5),
        )
        payload = dict(extra_data or {})
        payload.update(_query_evidence(result))
        rows = [raw if isinstance(raw, dict) else _ctp_field_to_dict(raw) for raw in result.records]
        return self._make_request_data(
            rows if result.complete else [],
            "get_instrument_margin_rate",
            symbol,
            payload,
            status=result.complete,
        )

    def get_instrument_commission_rate(self, symbol, extra_data=None, **kwargs):
        self._ensure_connected()
        result = self._trader.query_instrument_commission_rate_result(
            symbol,
            exchange_id=kwargs.get("exchange_id", ""),
            timeout=kwargs.get("timeout", 5),
        )
        payload = dict(extra_data or {})
        payload.update(_query_evidence(result))
        rows = [raw if isinstance(raw, dict) else _ctp_field_to_dict(raw) for raw in result.records]
        return self._make_request_data(
            rows if result.complete else [],
            "get_instrument_commission_rate",
            symbol,
            payload,
            status=result.complete,
        )

    def get_exchange_info(self, symbol=None, extra_data=None, **kwargs):
        """Bridge terminal instrument/margin/fee queries to one strict public spec."""
        if not symbol:
            response = self.get_instruments(symbol=None, extra_data=extra_data, **kwargs)
            payload = dict(response.get_extra_data() or {})
            payload.update(
                metadata_complete=False,
                metadata_evidence="instrument_enumeration_has_no_account_fee_or_margin_join",
            )
            records = []
            for raw in response.get_data() or []:
                record = dict(raw) if isinstance(raw, dict) else _ctp_field_to_dict(raw)
                record.update(metadata_complete=False, evidence_complete=False)
                records.append(record)
            return self._make_request_data(
                records,
                "get_exchange_info",
                symbol,
                payload,
                status=response.get_status(),
            )

        text = str(symbol).strip()
        exchange_id = str(kwargs.get("exchange_id") or "").strip().upper()
        instrument = text
        for separator in (".", "_"):
            if separator not in text:
                continue
            left, right = (part.strip() for part in text.split(separator, 1))
            if left.upper() in {"SHFE", "DCE", "CZCE", "CFFEX", "INE", "GFEX"}:
                exchange_id, instrument = left.upper(), right
            elif right.upper() in {"SHFE", "DCE", "CZCE", "CFFEX", "INE", "GFEX"}:
                instrument, exchange_id = left, right.upper()
            break

        timeout = kwargs.get("timeout", 5)
        hedge_flag = kwargs.get("hedge_flag", "1")
        instrument_result = self.query_instruments_result(
            instrument_id=instrument,
            exchange_id=exchange_id,
            timeout=timeout,
        )
        margin_result = self.query_instrument_margin_rate_result(
            instrument,
            exchange_id=exchange_id,
            hedge_flag=hedge_flag,
            timeout=timeout,
        )
        commission_result = self.query_instrument_commission_rate_result(
            instrument,
            exchange_id=exchange_id,
            timeout=timeout,
        )
        results = (instrument_result, margin_result, commission_result)
        payload = dict(extra_data or {})
        payload["component_queries"] = {
            result.request_type: result.as_dict(include_records=False) for result in results
        }
        record_complete = all(result.complete and len(result.records) == 1 for result in results)
        session_getter = getattr(self._trader, "get_session_state", None)
        current_session = session_getter() if callable(session_getter) else None
        bundle_errors = ctp_query_bundle_errors(results, current_session=current_session)
        if not record_complete or bundle_errors:
            payload["metadata_error"] = (
                "query_record_incomplete" if not record_complete else ",".join(bundle_errors)
            )
            payload.update(metadata_complete=False, evidence_complete=False)
            return self._make_request_data([], "get_exchange_info", text, payload, status=False)

        spec = build_ctp_instrument_spec(
            instrument,
            exchange_id,
            instrument_result.records[0],
            margin_result.records[0],
            commission_result.records[0],
        )
        evidence_errors = ctp_instrument_evidence_errors(
            instrument,
            exchange_id,
            instrument_result.records[0],
            margin_result.records[0],
            commission_result.records[0],
        )
        metadata_complete = not evidence_errors
        if evidence_errors:
            payload["metadata_error"] = ",".join(evidence_errors)
        spec.update(
            symbol=text,
            instrument=instrument,
            metadata_complete=metadata_complete,
            evidence_complete=metadata_complete,
        )
        payload.update(
            metadata_complete=metadata_complete,
            evidence_complete=metadata_complete,
        )
        return self._make_request_data(
            [spec] if metadata_complete else [],
            "get_exchange_info",
            text,
            payload,
            status=metadata_complete,
        )

    @property
    def trader_client(self):
        return self._trader

    def get_verified_stream_configuration(self, parameters: Mapping[str, Any]) -> dict[str, str]:
        """Return provider-verified settings for the associated stream clients."""
        from bt_api_ctp.stream_configuration import verified_stream_configuration

        return verified_stream_configuration(self, parameters)

    def get_environment_info(self) -> dict[str, Any]:
        profile = str(self.ctp_env_profile or "").strip()
        binding_is_current = (
            profile == self._execution_bound_profile
            and str(self.ctp_environment or "").strip() == self._execution_bound_environment
            and str(self.td_front or "").strip() == self._execution_bound_td_front
            and str(self.md_front or "").strip() == self._execution_bound_md_front
            and str(self.broker_id or "").strip() == self._execution_bound_broker_id
            and str(self.user_id or "").strip() == self._execution_bound_user_id
        )
        official_simnow = bool(
            binding_is_current
            and self._execution_bound_environment == "simnow"
            and profile
            and verify_official_simnow_profile(
                self._execution_bound_td_front,
                self._execution_bound_md_front,
                profile,
            )
        )
        return {
            "environment": "demo" if official_simnow else "unknown",
            "simulated": True if official_simnow else None,
            "verified": official_simnow,
            "profile": profile,
            "readiness": self.ctp_env_readiness,
        }

    def get_session_state(self) -> dict[str, Any]:
        if self._trader is None:
            return {
                "connected": False,
                "auth_state": "disconnected",
                "login_state": "disconnected",
                "settlement_state": "unknown",
                "read_only_ready": False,
                "trading_ready": False,
                "settlement_readback_verified": False,
                "request_counts": ctp_client.empty_ctp_request_counts(),
                "environment_profile": self.ctp_env_profile,
                "environment_readiness": self.ctp_env_readiness,
            }
        result = self._trader.get_session_state()
        result.update(
            environment_profile=self.ctp_env_profile,
            environment_readiness=self.ctp_env_readiness,
        )
        return result

    def get_query_session_scope(self) -> Any:
        """Return the client's opaque scope for strict query evidence."""

        self._ensure_connected()
        trader = getattr(self, "_trader", None)
        method = getattr(trader, "get_query_session_scope", None)
        if trader is None or not callable(method):
            raise CtpPositionEvidenceError("position_session_scope_untrusted")
        return method()

    def get_request_counts(self) -> dict[str, int]:
        if self._trader is None:
            return ctp_client.empty_ctp_request_counts()
        return self._trader.get_request_counts()

    def confirm_settlement(
        self,
        timeout: float = 5.0,
        *,
        _execution_capability: object | None = None,
        _settlement_authorization: object | None = None,
    ) -> bool:
        with self._connect_lock:
            self._ensure_read_only_connection_safe()
            settlement_authorization, environment = self._ensure_settlement_confirmation_permitted(
                _execution_capability, _settlement_authorization
            )
            return bool(
                self._trader.confirm_settlement(
                    timeout=timeout,
                    _execution_capability=_execution_capability,
                    _settlement_authorization=settlement_authorization,
                    _settlement_environment_profile=environment["environment_profile"],
                    _settlement_environment_verified=environment["environment_verified"],
                )
            )

    def verify_settlement_confirmation(self, timeout: float = 5.0) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.verify_settlement_confirmation(timeout=timeout)

    def query_account_result(self, timeout: float = 5.0) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_account_result(timeout=timeout)

    def query_positions_result(
        self,
        timeout: float = 5.0,
        *,
        instrument_id: str = "",
        exchange_id: str = "",
    ) -> QueryResult[Any]:
        """Whole-account positions, or one instrument when filters are given.

        Filters are forwarded to the native request only when supplied, so the
        unfiltered whole-account call is unchanged (D62-11a).
        """
        self._ensure_connected()
        if not instrument_id and not exchange_id:
            return self._trader.query_positions_result(timeout=timeout)
        return self._trader.query_positions_result(
            timeout=timeout, instrument_id=instrument_id, exchange_id=exchange_id
        )

    def query_positions_evidence(
        self, timeout: float = 5.0, ttl_seconds: float = 5.0
    ) -> CtpPositionEvidence:
        """Return strict immutable evidence from the public positions query.

        The feed obtains the query and current session scope through the
        existing read-only APIs.  It never submits an order and does not
        accept caller supplied account/day identity, so an empty result can be
        promoted to a flat-account fact only when the terminal QueryResult and
        current session agree.
        """

        self._ensure_connected()
        try:
            if isinstance(ttl_seconds, bool):
                raise ValueError
            ttl = float(ttl_seconds)
        except (TypeError, ValueError):
            ttl = float("nan")
        if not isfinite(ttl) or ttl <= 0:
            raise CtpPositionEvidenceError("position_query_expiry_invalid")
        result = self.query_positions_result(timeout=timeout)
        session_scope = self.get_query_session_scope()
        now = datetime.now(timezone.utc)
        monotonic_now = time.monotonic()
        source = result.query_source
        try:
            expires = source.completed_at_utc + timedelta(seconds=ttl)
            monotonic_expires = source.completed_monotonic + ttl
        except (AttributeError, TypeError):
            expires = now + timedelta(seconds=ttl)
            monotonic_expires = monotonic_now + ttl
        return build_ctp_position_evidence(
            result,
            session_state=session_scope,
            now_utc=now,
            expires_at_utc=expires,
            monotonic_now=monotonic_now,
            monotonic_expires_at=monotonic_expires,
        )

    def query_orders_result(self, **kwargs: Any) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_orders_result(**kwargs)

    query_order_result = query_orders_result

    def query_trades_result(self, **kwargs: Any) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_trades_result(**kwargs)

    def query_instruments_result(
        self,
        instrument_id: str = "",
        exchange_id: str = "",
        product_id: str = "",
        timeout: float = 5,
        **kwargs: Any,
    ) -> QueryResult[Any]:
        self._ensure_connected()
        query_kwargs = {
            "instrument_id": instrument_id,
            "exchange_id": exchange_id,
            "timeout": timeout,
            **kwargs,
        }
        if product_id:
            query_kwargs["product_id"] = product_id
        return self._trader.query_instruments_result(**query_kwargs)

    def query_instrument_margin_rate_result(self, *args: Any, **kwargs: Any) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_instrument_margin_rate_result(*args, **kwargs)

    def query_instrument_commission_rate_result(
        self, *args: Any, **kwargs: Any
    ) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_instrument_commission_rate_result(*args, **kwargs)

    def query_settlement_confirmation_result(self, **kwargs: Any) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_settlement_confirmation_result(**kwargs)

    def query_investor_result(self, **kwargs: Any) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_investor_result(**kwargs)

    def query_trading_codes_result(self, **kwargs: Any) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_trading_codes_result(**kwargs)

    def query_depth_market_data_result(self, **kwargs: Any) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_depth_market_data_result(**kwargs)

    def query_option_instrument_trade_cost_result(
        self, *args: Any, **kwargs: Any
    ) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_option_instrument_trade_cost_result(*args, **kwargs)

    def query_option_instrument_commission_rate_result(
        self, *args: Any, **kwargs: Any
    ) -> QueryResult[Any]:
        self._ensure_connected()
        return self._trader.query_option_instrument_commission_rate_result(*args, **kwargs)


class _GatewayStreamPreflightRejection(RuntimeError):
    """A preflight refusal made before changing stream or provider state."""


def _gateway_market_stream_writer(method):
    """Invalidate partial MD stream state before taking its callback lock.

    Nested stream methods on the same thread share their outer token.  No
    coordinator mutex is held while the underlying stream method runs.  This
    is only a partial writer hook and never enables a production claim.
    """
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        # Installation and writer entry are mutually exclusive only for this
        # short bookkeeping section, never for callbacks or native I/O.
        with self._gateway_md_install_lock:
            binding = self._gateway_md_stream_binding
            self._gateway_md_active_writers += 1
        try:
            local = self._gateway_md_writer_local
            if binding is None or getattr(local, "depth", 0):
                return method(self, *args, **kwargs)
            rejection = None
            with ctp_client._gateway_partial_source_change(binding[0]):
                local.depth = 1
                try:
                    try:
                        return method(self, *args, **kwargs)
                    except _GatewayStreamPreflightRejection as exc:
                        rejection = exc
                finally:
                    local.depth = 0
            raise rejection
        finally:
            with self._gateway_md_install_lock:
                self._gateway_md_active_writers -= 1
    return wrapped


def _gateway_market_subscription_writer(method):
    """Fence the startup snapshot without holding a lock over provider I/O."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._md_callback_lock:
            bound = self._gateway_md_stream_binding is not None
            if bound:
                if self._gateway_md_starting is not None:
                    raise _GatewayStreamPreflightRejection("ctp_gateway_md_start_in_progress")
                if self._gateway_md_stopping is not None:
                    raise _GatewayStreamPreflightRejection("ctp_gateway_md_stop_in_progress_or_uncertain")
                self._gateway_md_subscription_writers += 1
        try:
            return method(self, *args, **kwargs)
        finally:
            if bound:
                with self._md_callback_lock:
                    self._gateway_md_subscription_writers -= 1
    return wrapped


class CtpMarketStream(BaseDataStream):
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

        if (type(coordinator) is not GatewayDispatchClaimCoordinator
                or not coordinator.matches_owner(account_scope, service_generation)):
            raise ValueError("ctp_gateway_md_stream_owner_mismatch")
        rejection = None
        with ctp_client._gateway_partial_source_change(coordinator):
            with self._gateway_md_install_lock:
                if self._gateway_md_active_writers:
                    rejection = ValueError("ctp_gateway_md_stream_writer_active")
                else:
                    with self._md_callback_lock:
                        if (self._gateway_md_stream_binding is not None or self._md_client is not None
                                or self._has_connected_once or self.state is not ConnectionState.DISCONNECTED):
                            rejection = ValueError("ctp_gateway_md_stream_already_started")
                        else:
                            self._gateway_md_stream_binding = (coordinator, account_scope, service_generation)
        if rejection is not None:
            raise rejection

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
            or len(self._retired_quote_v2_subscriptions)
            >= _MAX_CTP_QUOTE_V2_RETIRED_SYMBOLS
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
            clock_domain_id=(
                f"ctp-md-process:{os.getpid()}:monotonic:{session_id}"
            ),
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
            _clock_source_callable=_CTP_MONOTONIC_NS,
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
            self._quote_v2_service_required_symbols = set(
                self._quote_v2_subscription_metadata
            )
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
        request_ids = {
            self._quote_v2_service_symbol_request_ids.get(symbol)
            for symbol in required
        }
        return (
            None not in request_ids
            and request_ids.issubset(self._quote_v2_service_completed_request_ids)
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
                or (self._gateway_md_stream_binding is not None and (
                    self._gateway_md_starting is not None or self._gateway_md_stopping is not None
                    or self._gateway_md_subscription_writers
                ))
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
            self._quote_v2_service_required_symbols = set(
                self._quote_v2_subscription_metadata
            )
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
                or getattr(expected_client, "connection_generation", None)
                != stopped_generation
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
                        not attempt_receipt.join_required
                        or attempt_receipt.join_completed is True
                    )
                )
                and type(receipt) is receipt_type
                and receipt.complete is True
                and receipt.native_released is True
                and receipt.thread_alive is False
                and receipt.timed_out is False
                and type(receipt.join_required) is bool
                and (
                    not receipt.join_required or receipt.join_completed is True
                )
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
                or (self._gateway_md_stream_binding is not None and (
                    self._gateway_md_starting is not None or self._gateway_md_stopping is not None
                    or self._gateway_md_subscription_writers
                ))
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
            self._quote_v2_service_required_symbols = set(
                self._quote_v2_subscription_metadata
            )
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
                self._quote_v2_service_required_symbols = set(
                    self._quote_v2_subscription_metadata
                )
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
                {"allow_zero_login_response": True}
                if self._allow_zero_md_login_response
                else {}
            )
            md_client_options.update(flow_options(self._trusted_flow))
            try:
                client = ctp_client.MdClient(
                    self.md_front, self.broker_id, self.user_id, self.password,
                    **md_client_options
                )
                if getattr(client, "trusted_flow_binding", None) != flow_binding(self._trusted_flow):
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
                lambda field, rsp_info, request_id, is_last, connection_generation,
                _client=client,
                _token=client_token,
                _capability=callback_capability: self._on_subscribe_response(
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
            client.on_error = lambda rsp_info, _client=client, _token=client_token: self._on_error(
                rsp_info, client=_client, client_token=_token
            )
            # A refused login arrives here instead of ``on_error``; the client
            # retries a transient refusal on the same link with bounded
            # backoff and logs in again on every reconnect (continuity-7).
            client.on_login_failure = (
                lambda refusal, _client=client, _token=client_token: self._on_login_failure(
                    refusal, client=_client, client_token=_token
                )
            )
            client.login_retry_enabled = True
            client.on_disconnect = (
                lambda reason,
                _client=client,
                _token=client_token,
                _capability=callback_capability: self._on_disconnect(
                    reason,
                    client=_client,
                    client_token=_token,
                    _managed_callback_capability=_capability,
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
            bind(gateway_binding[0], account_scope=gateway_binding[1],
                 service_generation=gateway_binding[2])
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
                if (
                    self._quote_v2_service_recovery_required
                    or self._quote_v2_service_fail_closed
                ):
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
            instrument = _ctp_field_to_dict(specific_instrument).get("InstrumentID")
            error_id = _ctp_field_to_dict(rsp_info).get("ErrorID")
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
                and request_id
                not in self._quote_v2_service_pending_addition_request_ids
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

            tick_dict = _ctp_field_to_dict(tick_field)
            symbol = str(tick_dict.get("InstrumentID", "") or "")
            if native_managed_callback and self._quote_v2_service_readiness_enabled:
                try:
                    service_client_generation = getattr(client, "connection_generation", None)
                except Exception:
                    service_client_generation = None
                if (
                    self._quote_v2_service_fail_closed
                    or self._quote_v2_service_recovery_required
                ):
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
                scope._clock_source_callable if scope_is_current else _CTP_MONOTONIC_NS
            )
            received_at = datetime.now(timezone.utc)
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
                self._quote_v2_service_required_symbols = set(
                    self._quote_v2_subscription_metadata
                )
                self._quote_v2_service_acknowledged_symbols.clear()
                self._quote_v2_service_symbol_request_ids.clear()
                self._quote_v2_service_completed_request_ids.clear()
                self._quote_v2_service_pending_addition_symbols.clear()
                self._quote_v2_service_pending_addition_request_ids.clear()
                self.state = ConnectionState.CONNECTING
                return
            if self._quote_v2_service_readiness_enabled and not self._quote_v2_service_fail_closed:
                self._quote_v2_service_recovery_required = True
                self._quote_v2_service_required_symbols = set(
                    self._quote_v2_subscription_metadata
                )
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
            if (
                self._gateway_md_stream_binding is None
                and self._legacy_md_starting is not None
            ):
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
                and (
                    self._legacy_md_stop_owner is not client
                    or self._legacy_md_stop_attempted
                )
            ):
                # Legacy stop_and_wait can enter native code synchronously.
                # Its first attempt may have an unknown result, so neither a
                # concurrent disconnect nor a later close may call it again.
                raise RuntimeError("ctp_md_stop_in_progress_or_uncertain")
            if (self._gateway_md_stream_binding is not None
                    and self._gateway_md_starting is not None):
                # Stop must not race an in-flight vendor start. Invalidate
                # callbacks immediately and retain the exact client for an
                # explicit cleanup after start returns; do not claim it stopped.
                self._md_client_token += 1
                self._managed_quote_v2_callback_capability = None
                self._managed_quote_clock_source_scope = None
                self._quote_v2_service_ready = False
                self.state = ConnectionState.ERROR
                raise RuntimeError("ctp_gateway_md_start_in_progress")
            if self._gateway_md_stream_binding is not None and self._gateway_md_stopping is not None:
                raise _GatewayStreamPreflightRejection("ctp_gateway_md_stop_in_progress_or_uncertain")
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
                    if (not self._confirmed_native_stop_receipt(receipt)
                            or type(generation) is not int
                            or final_generation != generation
                            or receipt.connection_generation != generation):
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
                    if (
                        self._legacy_md_stop_owner is client
                        and self._md_client is client
                    ):
                        self.state = ConnectionState.ERROR
                raise

            with self._md_callback_lock:
                if (
                    self._legacy_md_stop_owner is not client
                    or self._md_client is not client
                ):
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


# A failed/partial owned capture setup or stop keeps its exact stream and Trader
# alive for explicit reconciliation. This is not a native producer receipt.
_CTP_TRADE_CAPTURE_CUSTODY_LOCK = threading.Lock()
_CTP_TRADE_CAPTURE_CUSTODY: dict[object, tuple[Any, Any]] = {}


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
        callbacks = (("on_order", self._on_order), ("on_trade", self._on_trade),
                     ("on_login", self._on_login), ("on_error", self._on_error))
        binding = {"trader": trader, "callbacks": callbacks, "installed": []}
        with self._trade_lifecycle_lock:
            if self._trader is not trader or self._owns_trader or self._trade_borrowed_binding is not None:
                raise RuntimeError("ctp_trade_borrowed_owner_changed")
            self._trade_borrowed_binding = binding
        # CtpRequestData uses feed -> Trader lock ordering. Do not hold the
        # stream lifecycle lock while waiting on either owner.
        with feed_lock:
            if (getattr(feed, "_managed_runtime_binding", None) is not None
                    or feed.trader_client is not trader):
                raise RuntimeError("ctp_trade_borrowed_owner_changed")
            with trader_lock:
                if (getattr(trader, "_callback_ingress", None) is not None
                        or any(getattr(trader, name, None) is not None for name in (
                            "_order_trade_capture_registration", "_error_capture_registration",
                            "_direct_login_capture_registration", "_managed_login_capture_registration"))
                        or getattr(trader, "_legacy_order_callback_inflight", 0) != 0
                        or getattr(trader, "_legacy_error_callback_inflight", 0) != 0
                        or any(getattr(trader, name, None) is not None for name, _ in callbacks)):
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
        binding = {"trader": trader, "callbacks": callbacks, "order_trade": None,
                   "error": None, "login": None, "ready": False, "custody_key": object()}
        with self._trade_lifecycle_lock:
            if self._trader is not trader or not self._owns_trader or self._trade_capture_binding is not None:
                raise RuntimeError("ctp_trade_capture_owner_changed")
            self._trade_capture_binding = binding
        with _CTP_TRADE_CAPTURE_CUSTODY_LOCK:
            _CTP_TRADE_CAPTURE_CUSTODY[binding["custody_key"]] = (self, binding)
        with trader._query_state_lock:
            if (type(trader) is not ctp_client.TraderClient or trader._callback_ingress is not None
                    or trader._api is not None or trader._starting_generation is not None):
                raise RuntimeError("ctp_trade_capture_direct_owner_required")
            order, trade, error, login = callbacks
            binding["order_trade"] = trader._register_order_trade_capture(on_order=order, on_trade=trade)
            trader._enable_order_trade_spi_admission(binding["order_trade"])
            binding["error"] = trader._register_error_capture(on_error=error)
            binding["login"] = trader._register_direct_login_capture(on_login=login)
            order_reg = trader._order_trade_capture_registration
            error_reg = trader._error_capture_registration
            login_reg = trader._direct_login_capture_registration
            if (order_reg is None or order_reg.client is not trader
                    or order_reg.token is not binding["order_trade"]
                    or order_reg.order is not order or order_reg.trade is not trade
                    or not order_reg.spi_admission_enabled
                    or error_reg is None or error_reg.client is not trader
                    or error_reg.token is not binding["error"] or error_reg.callback is not error
                    or login_reg is None or login_reg.client is not trader
                    or login_reg.token is not binding["login"] or login_reg.callback is not login
                    or trader.on_order is not order or trader.on_trade is not trade
                    or trader.on_error is not error or trader.on_login is not login
                    or order_reg.spi_admission_pending or trader._callback_inflight_refs != 0):
                raise RuntimeError("ctp_trade_capture_registration_unverified")
            statuses = (
                trader._order_trade_capture_status(binding["order_trade"]),
                trader._error_capture_status(binding["error"]),
                trader._direct_login_capture_status(binding["login"]),
            )
            expected_types = (ctp_client._OrderTradeCaptureStatus, ctp_client._ErrorCaptureStatus,
                              ctp_client._DirectLoginCaptureStatus)
            if any(type(status) is not expected or status.sealed or status.pending
                   or status.failed or status.conflict or status.captured != 0
                   or status.completed != 0 for status, expected in zip(statuses, expected_types)):
                raise RuntimeError("ctp_trade_capture_registration_unverified")
            binding["ready"] = True

    def _seal_owned_trade_capture_locked(self, trader: Any, binding: Any) -> None:
        """Seal only a drained local capture set; caller holds Trader's lock."""
        if (type(binding) is not dict or binding.get("trader") is not trader
                or binding.get("ready") is not True or trader._callback_ingress is not None
                or trader._callback_inflight_refs != 0):
            raise RuntimeError("ctp_trade_capture_unconfirmed")
        order, trade, error, login = binding["callbacks"]
        order_reg = trader._order_trade_capture_registration
        error_reg = trader._error_capture_registration
        login_reg = trader._direct_login_capture_registration
        if (order_reg is None or order_reg.client is not trader
                or order_reg.token is not binding["order_trade"]
                or order_reg.order is not order or order_reg.trade is not trade
                or not order_reg.spi_admission_enabled or order_reg.spi_admission_pending
                or error_reg is None or error_reg.client is not trader
                or error_reg.token is not binding["error"] or error_reg.callback is not error
                or login_reg is None or login_reg.client is not trader
                or login_reg.token is not binding["login"] or login_reg.callback is not login):
            raise RuntimeError("ctp_trade_capture_binding_changed")
        statuses = (
            trader._order_trade_capture_status(binding["order_trade"]),
            trader._error_capture_status(binding["error"]),
            trader._direct_login_capture_status(binding["login"]),
        )
        expected_types = (ctp_client._OrderTradeCaptureStatus, ctp_client._ErrorCaptureStatus,
                          ctp_client._DirectLoginCaptureStatus)
        if any(type(status) is not expected or status.sealed or status.pending
               or status.failed or status.conflict or status.captured != status.completed
               for status, expected in zip(statuses, expected_types)):
            raise RuntimeError("ctp_trade_capture_unconfirmed")
        sealed = (
            trader._seal_order_trade_capture(binding["order_trade"]),
            trader._seal_error_capture(binding["error"]),
            trader._seal_direct_login_capture(binding["login"]),
        )
        if any(type(status) is not expected or status.complete is not True
               for status, expected in zip(sealed, expected_types)):
            raise RuntimeError("ctp_trade_capture_unconfirmed")

    def _queue_trade_state_locked(self, new_state: ConnectionState) -> bool:
        """Apply one transition and elect a single lock-free callback drainer.

        Concurrent or reentrant transitions are appended in lock order. Their
        callers can return before the drainer delivers their notifications.
        """
        old_state = self._state
        self._state = new_state
        self._trade_state_notifications.append(
            (old_state, new_state, old_state != new_state)
        )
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
            if login_guard and (
                self._trade_start_cancelled or self._trade_stop_attempted
            ):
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
            if (
                token != self._trade_start_token
                or starting is None
                or starting[1] != token
            ):
                raise RuntimeError("ctp_trade_start_cancelled")

    def connect(self):
        with self._trade_lifecycle_lock:
            if self._trade_starting is not None:
                raise RuntimeError("ctp_trade_start_in_progress")
            if self._trade_borrowed_detaching is not None:
                raise RuntimeError("ctp_trade_borrowed_detach_uncertain")
            if self._trader is not None:
                if self.state in (
                    ConnectionState.CONNECTING,
                    ConnectionState.CONNECTED,
                    ConnectionState.AUTHENTICATED,
                ) and not self._trade_stop_attempted:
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
                if flow_binding(getattr(self._request_feed, "_trusted_flow", None)) != flow_binding(self._trusted_flow):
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
                ) != flow_binding(self._trusted_flow):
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
                if getattr(trader, "trusted_flow_binding", None) != flow_binding(self._trusted_flow):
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
                    md_front=(self.md_front if self.ctp_env_profile == "config_front_pair" else None),
                    ctp_env_profile=(
                        self.ctp_env_profile if self.ctp_env_profile == "config_front_pair" else None
                    ),
                    **flow_options(self._trusted_flow),
                )
                with self._trade_lifecycle_lock:
                    if token != self._trade_start_token or self._trade_starting != (None, token):
                        raise RuntimeError("ctp_trade_start_cancelled")
                    self._trader = trader
                    self._owns_trader = True
                    self._trade_starting = (trader, token)
                if getattr(trader, "trusted_flow_binding", None) != flow_binding(self._trusted_flow):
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
                if not self._set_trade_state(
                    ConnectionState.AUTHENTICATED, start_token=token
                ):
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
                        if (self._trader is borrowed_trader and not self._owns_trader
                                and self._trade_borrowed_binding is binding):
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
        order_dict = _ctp_field_to_dict(order_field)
        session = self._trader.get_session_state() if self._trader is not None else {}
        order_dict.setdefault("TradingDay", session.get("trading_day", ""))
        order_dict.setdefault("InvestorID", self.user_id)
        symbol = order_dict.get("InstrumentID", "")
        self.push_data(CtpOrderData(order_dict, symbol, self.asset_type, True))

    def _on_trade(self, trade_field):
        trade_dict = _ctp_field_to_dict(trade_field)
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
                should_drain_state = self._queue_trade_state_locked(
                    ConnectionState.ERROR
                )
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
                    should_drain_state = self._queue_trade_state_locked(
                        ConnectionState.ERROR
                    )
                else:
                    self._trade_start_cancelled = True
                    callback_state = getattr(trader, "_native_callback_thread_state", None)
                    if getattr(callback_state, "depth", 0) > 0:
                        callback_thread_stop = True
                        should_drain_state = self._queue_trade_state_locked(
                            ConnectionState.ERROR
                        )
                    elif type(trader) is not ctp_client.TraderClient:
                        stop_capability_unavailable = True
                        should_drain_state = self._queue_trade_state_locked(
                            ConnectionState.ERROR
                        )
                    else:
                        # Claim the attempt before any client property access.
                        # This avoids nesting the stream lifecycle lock with
                        # TraderClient's query-state lock and fences all other
                        # disconnect callers while receipt capabilities are
                        # inspected outside this lock.
                        self._trade_stop_attempted = True
                        should_drain_state = self._queue_trade_state_locked(
                            ConnectionState.ERROR
                        )

        notification_error = None
        notification_traceback = None
        if should_drain_state:
            try:
                self._drain_trade_state_notifications()
            except BaseException as exc:
                if (start_in_progress or no_trader or borrowed_detached or borrowed_detach_uncertain
                        or callback_thread_stop or stop_already_attempted or stop_capability_unavailable):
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
                if (self._trader is not trader or self._owns_trader
                        or self._trade_borrowed_binding is not borrowed_binding
                        or type(detaching) is not tuple or len(detaching) != 2
                        or detaching[0] is not trader or detaching[1] is not borrowed_binding):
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
            if (
                type(attempt_before) is not ctp_client.CtpNativeStartupAttempt
                or not callable(stop_startup_and_wait)
            ):
                raise RuntimeError("ctp_trade_stop_receipt_unavailable")
            receipt = stop_startup_and_wait(
                timeout=_CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS
            )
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
                completed_startup = (
                    receipt.complete is True
                    and (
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
                    if not (type(receipt) is ctp_client.CtpNativeStartupStopReceipt
                            and receipt.outcome == "preflight_no_owner"):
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
                should_drain_state = self._queue_trade_state_locked(
                    ConnectionState.ERROR
                )
            else:
                owner_changed = False
                self._trader = None
                self._owns_trader = False
                self._trade_stop_attempted = False
                self._trade_capture_binding = None
                should_drain_state = self._queue_trade_state_locked(
                    ConnectionState.DISCONNECTED
                )
        if not owner_changed and binding is not None:
            with _CTP_TRADE_CAPTURE_CUSTODY_LOCK:
                key = binding["custody_key"]
                held = _CTP_TRADE_CAPTURE_CUSTODY.get(key)
                if held is not None and held[0] is self and held[1] is binding:
                    del _CTP_TRADE_CAPTURE_CUSTODY[key]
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
