"""Runtime feed binding, quote validation, and stream helpers for live CTP feeds.

Split from ``live_ctp_feed.py`` so pure quote/runtime helpers, clock scope receipts,
volume delta tracking, and runtime-owned feed bindings stay cleanly separated from
``CtpRequestData``, ``CtpMarketStream``, and ``CtpTradeStream``.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import warnings
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import wraps
from math import isfinite
from sys import float_info
from typing import Any

from bt_api_base.containers.auto_init_mixin import container_class
from bt_api_base.logging_factory import get_logger
from bt_api_base.managed_execution_runtime_protocol import OwnerThreadCallPort

from bt_api_ctp.containers.ctp.ctp_ticker import CtpTickerData
from bt_api_ctp.ctp import client as ctp_client
from bt_api_ctp.ctp_env_selector import (
    official_simnow_fronts,
    select_ctp_environment,
    select_reachable_ctp_environment,
    verify_official_simnow_profile,
)
from bt_api_ctp.feeds.base_stream import ConnectionState
from bt_api_ctp.query import QueryResult
from bt_api_ctp.trusted_flow import flow_binding


def _feed_mod():
    return sys.modules.get("bt_api_ctp.feeds.live_ctp_feed")


def _get_ctp_request_data_future_cls():
    mod = _feed_mod()
    return getattr(mod, "CtpRequestDataFuture", None) if mod is not None else None


def _get_ctp_market_stream_cls():
    mod = _feed_mod()
    return getattr(mod, "CtpMarketStream", None) if mod is not None else None


def _get_flow_binding():
    mod = _feed_mod()
    return getattr(mod, "flow_binding", flow_binding) if mod is not None else flow_binding


def _get_monotonic_ns():
    mod = _feed_mod()
    return (
        getattr(mod, "_CTP_MONOTONIC_NS", _CTP_MONOTONIC_NS)
        if mod is not None
        else _CTP_MONOTONIC_NS
    )


def _get_ctp_field_to_dict():
    mod = _feed_mod()
    return (
        getattr(mod, "_ctp_field_to_dict", _ctp_field_to_dict)
        if mod is not None
        else _ctp_field_to_dict
    )


def _get_select_reachable_ctp_environment():
    mod = _feed_mod()
    return (
        getattr(mod, "select_reachable_ctp_environment", select_reachable_ctp_environment)
        if mod is not None
        else select_reachable_ctp_environment
    )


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
            raise ctp_client.CtpExecutionGateError("ctp_runtime_feed_binding_unavailable")
        if not isinstance(owner_thread_invoker, OwnerThreadCallPort):
            raise ctp_client.CtpExecutionGateError("ctp_runtime_owner_call_port_unavailable")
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
            raise ctp_client.CtpExecutionGateError("ctp_runtime_provider_context_owner_required")
        if type(exchange_name) is not str or exchange_name != "CTP___FUTURE":
            raise ctp_client.CtpExecutionGateError("ctp_runtime_provider_context_route_invalid")
        if not self._provider_context_shape_matches(context):
            raise ctp_client.CtpExecutionGateError("ctp_runtime_provider_context_binding_invalid")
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
                or type(selected_feed) is not _get_ctp_request_data_future_cls()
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
                or context.cancellation_facade is not runtime._order_provider_cancellation_facade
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
                or (context.execution_economics_owner is None)
                != (context.execution_economics_issuer is None)
                or (
                    market_stream is not None
                    and (
                        type(market_stream) is not _get_ctp_market_stream_cls()
                        or market_stream.ctp_env_profile != trader_config.ctp_env_profile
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
                and self._execution_owner._session_generation_id == self._session_generation_id
                and runtime._submit_port._thread is self._owner_thread
                and runtime._cancel_port._thread is self._owner_thread
                and context.execution_store is runtime._store
                and context.scope is runtime.config.execution_scope
                and context.execution_facade is runtime._reconciliation_facade
                and context.cancellation_facade is runtime._order_provider_cancellation_facade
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
                        type(market_stream) is _get_ctp_market_stream_cls()
                        and market_stream.ctp_env_profile == trader_config.ctp_env_profile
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
                        and reader.market_stream is runtime._order_provider_market_stream
                        and reader._owner_thread_id == runtime.owner_thread_id
                    )
                )
            )
        except Exception:
            return False

    def resolve_trader(self, feed: object) -> object:
        if feed is not self._feed:
            raise ctp_client.CtpExecutionGateError("ctp_runtime_feed_binding_mismatch")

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
                raise ctp_client.CtpExecutionGateError("ctp_runtime_feed_binding_unavailable")
            return trader

        if threading.current_thread() is self._owner_thread:
            trader = validate_on_owner()
        else:
            trader = self._owner_thread_invoker.call_on_owner_thread(
                validate_on_owner,
                timeout_seconds=5.0,
            )
        if trader is not self._trader:
            raise ctp_client.CtpExecutionGateError("ctp_runtime_feed_binding_mismatch")
        return trader


class CtpMarketStreamSubscriptionError(RuntimeError):
    """Finite no-mutation rejection from the CTP quote subscription boundary."""

    _CODES = frozenset(
        {
            "CTP_MD_RESUBSCRIBE_REQUIRES_FRESH_STREAM",
            "CTP_MD_RETIRED_SUBSCRIPTION_LIMIT",
        }
    )

    def __init__(self, code: str) -> None:
        self.code = (
            code if type(code) is str and code in self._CODES else "CTP_MD_SUBSCRIPTION_REJECTED"
        )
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

    if (
        type(scope) is not CtpQuoteClockSourceScope
        or type(stream) is not _get_ctp_market_stream_cls()
    ):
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
    if (
        require_authenticated
        and getattr(stream, "state", None) is not ConnectionState.AUTHENTICATED
    ):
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

    if (
        container_class(ticker) is not CtpTickerData
        or type(stream) is not _get_ctp_market_stream_cls()
    ):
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
        and receipt.clock_source_scope.clock_source_session_id == receipt.clock_source_session_id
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
            selection = _get_select_reachable_ctp_environment()(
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
                    raise _GatewayStreamPreflightRejection(
                        "ctp_gateway_md_stop_in_progress_or_uncertain"
                    )
                self._gateway_md_subscription_writers += 1
        try:
            return method(self, *args, **kwargs)
        finally:
            if bound:
                with self._md_callback_lock:
                    self._gateway_md_subscription_writers -= 1

    return wrapped
