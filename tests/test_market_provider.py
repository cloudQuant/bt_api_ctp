"""Focused tests for the native CTP quote-v2 ServiceMarket adapter."""

from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path
from types import SimpleNamespace

import pytest
from bt_api_base.market_protocol import MarketInstrumentKey, MarketSubscriptionKey
from bt_api_base.market_tick_protocol import MARKET_TICK_SCHEMA, MARKET_TICK_SCHEMA_VERSION

from bt_api_ctp import market_provider as market_provider_module
from bt_api_ctp.ctp.client import CtpNativeStopReceipt
from bt_api_ctp.feeds import live_ctp_feed
from bt_api_ctp.feeds.live_ctp_feed import ConnectionState, CtpMarketStream
from bt_api_ctp.market_provider import (
    BoundedCtpQuoteV2Queue,
    CtpQuoteV2MarketProvider,
    CtpQuoteV2MarketProviderError,
)

_TESTS_DIR = str(_Path(__file__).resolve().parent)
if _TESTS_DIR not in _sys.path:
    _sys.path.insert(0, _TESTS_DIR)

from _market_provider_fixtures import (  # noqa: E402
    _ENTITLEMENT_REF,
    _SOURCE_REF,
    _drive_until,
    _emit_synthetic_tick,
    _failing_construction_provider,
    _instrument_key,
    _key,
    _manual_ack_stream,
    _stream_factory,
    _SyntheticMdClient,
)

__all__ = [
    "_ENTITLEMENT_REF",
    "_SOURCE_REF",
    "_SyntheticMdClient",
    "_drive_until",
    "_emit_synthetic_tick",
    "_failing_construction_provider",
    "_instrument_key",
    "_key",
    "_manual_ack_stream",
    "_stream_factory",
]


def test_service_readiness_requires_all_symbols_and_terminal_ack_then_a_fresh_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream, client, queue = _manual_ack_stream(monkeypatch, ("IF2612", "IH2612"))
    try:
        # The response order is reversed from the requested topics. A tick for
        # the non-final response cannot make the shared stream ready.
        client.emit_subscription_ack("IH2612", request_id=31, is_last=False)
        _emit_synthetic_tick(client, "IH2612", 1)
        assert stream.get_quote_v2_service_ready_scope() is None
        assert queue.size == 0

        # bIsLast belongs to the request batch: readiness waits for the final
        # response as well as an ACK for each requested symbol.
        client.emit_subscription_ack("IF2612", request_id=31, is_last=True)
        assert stream.get_quote_v2_service_ready_scope() is None
        _emit_synthetic_tick(client, "IF2612", 2)
        scope = stream.get_quote_v2_service_ready_scope()
        assert scope is not None
        assert stream.is_quote_v2_service_symbol_ready("IF2612") is True
        assert stream.is_quote_v2_service_symbol_ready("IH2612") is True
        # The first post-ACK tick establishes readiness and, since D62-38
        # (iteration 62), is published like every later tick.
        assert queue.size == 1

        _emit_synthetic_tick(client, "IH2612", 3)
        assert queue.size == 2
    finally:
        stream.disconnect()


@pytest.mark.parametrize(
    ("request_id", "is_last", "error_id", "generation_offset"),
    (
        (31, False, 7, 0),  # A non-final per-symbol error is still an error.
        (31, 0, 0, 0),  # bIsLast must be an actual bool.
        (True, False, 0, 0),  # bool is not accepted as an integer request ID.
        (31, False, 0, 1),  # A callback from another generation is stale.
    ),
)
def test_invalid_subscribe_responses_fail_service_readiness_closed(
    monkeypatch: pytest.MonkeyPatch,
    request_id: int,
    is_last: object,
    error_id: int,
    generation_offset: int,
) -> None:
    stream, client, _queue = _manual_ack_stream(monkeypatch, ("IF2612",))
    try:
        client.emit_subscription_ack(
            "IF2612",
            request_id=request_id,
            is_last=is_last,  # type: ignore[arg-type]
            error_id=error_id,
            connection_generation=client.connection_generation + generation_offset,
        )
        assert stream.quote_v2_service_fail_closed is True
        assert stream.state is ConnectionState.ERROR
        assert stream.get_quote_v2_service_ready_scope() is None
    finally:
        stream.disconnect()


def test_terminal_subscribe_response_rejects_late_other_symbol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream, client, _queue = _manual_ack_stream(monkeypatch, ("IF2612", "IH2612"))
    try:
        client.emit_subscription_ack("IF2612", request_id=41, is_last=True)
        client.emit_subscription_ack("IH2612", request_id=41, is_last=False)
        assert stream.quote_v2_service_fail_closed is True
        assert stream.state is ConnectionState.ERROR
        assert stream.get_quote_v2_service_ready_scope() is None
    finally:
        stream.disconnect()


def test_ctp_market_provider_projects_the_native_callback_and_opaque_clock_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _SyntheticMdClient.instances.clear()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)
    key = _key()
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=1.0,
    )

    handle = provider.subscribe(key, generation="hub-generation-r1")
    (client,) = _SyntheticMdClient.instances
    assert client.subscribed == ["IF2612"]
    assert provider._known_handles[handle].stream.get_quote_clock_source_scope() is not None
    scope = provider._known_handles[handle].stream.get_quote_clock_source_scope()
    assert scope is not None

    client.emit_tick(
        InstrumentID="IF2612",
        ExchangeID="CFFEX",
        LastPrice=4_001.0,
        PreSettlementPrice=3_990.0,
        OpenPrice=3_995.0,
        HighestPrice=4_010.0,
        LowestPrice=3_980.0,
        BidPrice1=4_000.0,
        BidVolume1=2,
        AskPrice1=4_002.0,
        AskVolume1=3,
        OpenInterest=1_000.0,
        Volume=123,
        Turnover=492_000.0,
        UpperLimitPrice=4_200.0,
        LowerLimitPrice=3_800.0,
        TradingDay="20261017",
        ActionDay="20261017",
        UpdateTime="09:30:01",
        UpdateMillisec=250,
    )

    # The tick that established readiness is published first (D62-38).
    readiness, event = provider.poll(handle, limit=8)
    assert readiness.data["clock_source_session_id"] == scope.clock_source_session_id
    assert readiness.data["provider_sequence"] < event.data["provider_sequence"]
    assert event.generation == "hub-generation-r1"
    assert event.observed_at_utc.endswith("Z")
    assert event.data["schema"] == MARKET_TICK_SCHEMA
    assert event.data["schema_version"] == MARKET_TICK_SCHEMA_VERSION
    assert event.data["instrument"] == key.instrument.to_dict()
    assert event.data["provider_source"] == "ctp.native.md"
    assert event.data["clock_domain_id"] == scope.clock_domain_id
    assert event.data["clock_source_session_id"] == scope.clock_source_session_id
    assert event.data["clock_source"] == scope.clock_source
    assert event.data["source_clock_quality"] == "unknown"
    assert event.data["receive_clock_quality"] == "unknown"
    assert event.data["source_clock_error_ms"] is None
    assert event.data["receive_clock_error_ms"] is None
    assert event.data["quality_contract_ref"] is None
    assert event.data["freshness_status"] == "unavailable"
    assert event.data["execution_eligible"] is False
    assert event.data["last_price"] == 4_001.0
    assert event.data["bid_price"] == 4_000.0
    assert event.data["ask_price"] == 4_002.0
    assert event.data["received_at_utc"] == event.observed_at_utc
    assert event.data["provider_event_time_utc"].endswith("Z")
    assert event.data["trading_date"] == "2026-10-17"
    assert event.data["event_session_date"] == "2026-10-17"

    assert provider.unsubscribe(handle) is True
    assert client.native_stop_requests == 1
    assert provider.diagnostics["active_handles"] == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [("rules_hash", None), ("rules_hash", "unattested"), ("source", "other")],
)
def test_ctp_market_provider_rejects_unbound_receipt_facts(
    monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    _SyntheticMdClient.instances.clear()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)
    project = market_provider_module.project_ctp_market_tick

    def project_with_tampered_receipt(item: object, key: object, scope: object, receipt: dict):
        tampered = dict(receipt)
        tampered[field] = value
        return project(item, key, scope, tampered)

    monkeypatch.setattr(
        market_provider_module, "project_ctp_market_tick", project_with_tampered_receipt
    )
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=1.0,
    )
    handle = provider.subscribe(_key(), generation="hub-generation-r1")
    try:
        (client,) = _SyntheticMdClient.instances
        _emit_synthetic_tick(client, "IF2612", 2)
        with pytest.raises(CtpQuoteV2MarketProviderError) as error:
            provider.poll(handle, limit=1)
        assert error.value.code == "CTP_MARKET_EVENT_INVALID"
    finally:
        assert provider.unsubscribe(handle) is True


def test_ctp_market_provider_shares_one_authenticated_session_across_keys_and_unsubscribes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _SyntheticMdClient.instances.clear()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)
    first_key = _key()
    second_key = _key(
        instrument=MarketInstrumentKey(
            provider="ctp",
            venue="CFFEX",
            environment="simnow",
            product_type="future",
            instrument_id="IH2612",
            native_symbol="IH2612",
        )
    )
    streams: list[CtpMarketStream] = []

    def factory(key: MarketSubscriptionKey, sink: BoundedCtpQuoteV2Queue) -> CtpMarketStream:
        stream = _stream_factory(key, sink)
        streams.append(stream)
        return stream

    provider = CtpQuoteV2MarketProvider(
        stream_factory=factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=1.0,
        max_parked_symbols=0,  # the native unsubscribe path (no parking)
    )
    first = provider.subscribe(first_key, generation="hub-generation-a")
    (client,) = _SyntheticMdClient.instances
    # A native request ID can be reused after a completed request. The stream
    # explicitly reopens it for this pending addition before its first ACK.
    client.next_request_id = 1
    second = provider.subscribe(second_key, generation="hub-generation-b")
    assert len(streams) == 1
    assert (
        provider._known_handles[first].stream
        is provider._known_handles[second].stream
        is streams[0]
    )
    assert client.subscribed == ["IF2612", "IH2612"]
    assert provider._known_handles[first].stream._quote_v2_service_symbol_request_ids == {
        "IF2612": 1,
        "IH2612": 1,
    }
    assert provider._known_handles[first].stream._quote_v2_service_completed_request_ids == {1}
    assert provider._known_handles[first].stream.get_quote_v2_service_ready_scope() is not None
    assert provider.diagnostics["active_sessions"] == 1

    first_descriptor = provider.describe_source(
        first,
        key=first_key,
        generation=first.generation,
        stream_id=first_key.stream_id,
        epoch="hub-epoch-a",
    )
    second_descriptor = provider.describe_source(
        second,
        key=second_key,
        generation=second.generation,
        stream_id=second_key.stream_id,
        epoch="hub-epoch-b",
    )
    assert first_descriptor is not None and second_descriptor is not None
    assert first_descriptor.key == first_key and second_descriptor.key == second_key
    assert first_descriptor.stream_id != second_descriptor.stream_id
    assert first_descriptor.epoch == "hub-epoch-a"
    assert second_descriptor.epoch == "hub-epoch-b"
    assert first_descriptor.connection_generation == second_descriptor.connection_generation == 1
    assert first_descriptor.clock_domain_id == second_descriptor.clock_domain_id
    assert first_descriptor.clock_source_session_id == second_descriptor.clock_source_session_id

    for symbol in ("IF2612", "IH2612"):
        client.emit_tick(
            InstrumentID=symbol,
            ExchangeID="CFFEX",
            LastPrice=4_001.0,
            PreSettlementPrice=3_990.0,
            OpenPrice=3_995.0,
            HighestPrice=4_010.0,
            LowestPrice=3_980.0,
            BidPrice1=4_000.0,
            BidVolume1=2,
            AskPrice1=4_002.0,
            AskVolume1=3,
            OpenInterest=1_000.0,
            Volume=123,
            Turnover=492_000.0,
            UpperLimitPrice=4_200.0,
            LowerLimitPrice=3_800.0,
            TradingDay="20261017",
            ActionDay="20261017",
            UpdateTime="09:30:01",
            UpdateMillisec=250,
        )
    # The first key also delivers the tick that made the session ready (D62-38).
    _readiness, first_event = provider.poll(first, limit=8)
    (second_event,) = provider.poll(second, limit=8)
    assert first_event.data["instrument"]["native_symbol"] == "IF2612"
    assert second_event.data["instrument"]["native_symbol"] == "IH2612"
    assert first_event.data["clock_domain_id"] == second_event.data["clock_domain_id"]
    assert (
        first_event.data["clock_source_session_id"] == second_event.data["clock_source_session_id"]
    )

    assert provider.unsubscribe(first) is True
    assert client.unsubscribed == ["IF2612"]
    assert client.stop_calls == 0
    assert client.native_stop_requests == 0
    assert provider._known_handles[second].active is True
    assert provider.unsubscribe(second) is True
    assert client.unsubscribed == ["IF2612"]
    assert client.native_stop_requests == 1
    assert provider.diagnostics["active_sessions"] == 0
    assert provider.diagnostics["active_handles"] == 0


def test_incremental_keys_keep_one_md_epoch_and_preserve_queued_ticks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _SyntheticMdClient.instances.clear()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)
    keys = tuple(
        _key(
            instrument=MarketInstrumentKey(
                provider="ctp",
                venue="CFFEX",
                environment="simnow",
                product_type="future",
                instrument_id=symbol,
                native_symbol=symbol,
            )
        )
        for symbol in ("IF2612", "IH2612", "IC2612")
    )
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=1.0,
    )

    first = provider.subscribe(keys[0], generation="hub-generation-a")
    (client,) = _SyntheticMdClient.instances

    def emit(symbol: str, second: int) -> None:
        client.emit_tick(
            InstrumentID=symbol,
            ExchangeID="CFFEX",
            LastPrice=4_001.0,
            PreSettlementPrice=3_990.0,
            OpenPrice=3_995.0,
            HighestPrice=4_010.0,
            LowestPrice=3_980.0,
            BidPrice1=4_000.0,
            BidVolume1=2,
            AskPrice1=4_002.0,
            AskVolume1=3,
            OpenInterest=1_000.0,
            Volume=123,
            Turnover=492_000.0,
            UpperLimitPrice=4_200.0,
            LowerLimitPrice=3_800.0,
            TradingDay="20261017",
            ActionDay="20261017",
            UpdateTime=f"09:30:0{second}",
            UpdateMillisec=250,
        )

    # The first key can already have a valid native callback in the Hub's
    # per-key replay path while later keys are still being installed.  Its
    # queue also holds the published readiness tick (D62-38).
    assert provider._known_handles[first].queue.size == 1
    emit("IF2612", 1)
    assert provider._known_handles[first].queue.size == 2
    assert (
        provider._known_handles[first].stream._quote_v2_subscription_metadata["IF2612"][
            "subscription_epoch"
        ]
        == 1
    )

    second = provider.subscribe(keys[1], generation="hub-generation-b")
    emit("IH2612", 2)
    assert provider._known_handles[first].queue.size == 2
    assert provider._known_handles[second].queue.size == 1

    third = provider.subscribe(keys[2], generation="hub-generation-c")
    assert provider._known_handles[first].queue.size == 2
    assert provider._known_handles[second].queue.size == 1
    assert provider._known_handles[third].queue.size == 0
    assert {
        symbol: metadata["subscription_epoch"]
        for symbol, metadata in provider._known_handles[
            first
        ].stream._quote_v2_subscription_metadata.items()
    } == {"IF2612": 1, "IH2612": 1, "IC2612": 1}

    for symbol in ("IF2612", "IH2612", "IC2612"):
        emit(symbol, 3)

    first_events = provider.poll(first, limit=8)
    second_events = provider.poll(second, limit=8)
    third_events = provider.poll(third, limit=8)
    assert [event.data["instrument"]["native_symbol"] for event in first_events] == [
        "IF2612",
        "IF2612",
        "IF2612",
    ]
    assert [event.data["instrument"]["native_symbol"] for event in second_events] == [
        "IH2612",
        "IH2612",
    ]
    assert [event.data["instrument"]["native_symbol"] for event in third_events] == ["IC2612"]
    assert {
        event.data["provider_subscription_epoch"]
        for events in (first_events, second_events, third_events)
        for event in events
    } == {1}

    assert provider.unsubscribe(first) is True
    assert provider.unsubscribe(second) is True
    assert provider.unsubscribe(third) is True
    assert client.native_stop_requests == 1
    assert provider.diagnostics["active_sessions"] == 0
    assert provider.diagnostics["active_handles"] == 0


def test_retired_symbol_requires_confirmed_fresh_stream_before_resubscribe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _SyntheticMdClient.instances.clear()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)
    keys = tuple(
        _key(
            instrument=MarketInstrumentKey(
                provider="ctp",
                venue="CFFEX",
                environment="simnow",
                product_type="future",
                instrument_id=symbol,
                native_symbol=symbol,
            )
        )
        for symbol in ("IF2612", "IH2612")
    )
    streams: list[CtpMarketStream] = []

    def factory(key: MarketSubscriptionKey, sink: BoundedCtpQuoteV2Queue) -> CtpMarketStream:
        stream = _stream_factory(key, sink)
        streams.append(stream)
        return stream

    provider = CtpQuoteV2MarketProvider(
        stream_factory=factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        # The stream loop can sleep for one second before observing stop;
        # allow scheduling time without weakening incomplete-receipt checks.
        stop_timeout_seconds=3.0,
        max_parked_symbols=0,  # the native unsubscribe path (no parking)
    )
    first = provider.subscribe(keys[0], generation="hub-generation-a")
    second = provider.subscribe(keys[1], generation="hub-generation-b")
    (old_client,) = _SyntheticMdClient.instances
    old_callback = old_client.on_tick
    old_stream = provider._known_handles[first].stream

    assert provider.unsubscribe(first) is True
    assert old_stream._retired_quote_v2_subscriptions == {"IF2612": 1}
    subscribe_calls_before_readd = tuple(old_client.subscribed)
    source_scope_before_readd = provider._source_scope
    with pytest.raises(CtpQuoteV2MarketProviderError) as error:
        provider.subscribe(keys[0], generation="hub-generation-a2")
    assert error.value.code == "CTP_MARKET_FRESH_STREAM_REQUIRED"
    assert tuple(old_client.subscribed) == subscribe_calls_before_readd
    assert (
        provider._source_scope
        is source_scope_before_readd
        is provider._known_handles[second].source_scope
    )
    assert old_stream.get_quote_clock_source_scope() is provider._known_handles[second].source_scope
    assert provider.diagnostics["active_handles"] == 1
    assert provider._known_handles[second].active is True

    old_client.emit_tick(
        InstrumentID="IH2612",
        ExchangeID="CFFEX",
        LastPrice=4_001.0,
        PreSettlementPrice=3_990.0,
        OpenPrice=3_995.0,
        HighestPrice=4_010.0,
        LowestPrice=3_980.0,
        BidPrice1=4_000.0,
        BidVolume1=2,
        AskPrice1=4_002.0,
        AskVolume1=3,
        OpenInterest=1_000.0,
        Volume=123,
        Turnover=492_000.0,
        UpperLimitPrice=4_200.0,
        LowerLimitPrice=3_800.0,
        TradingDay="20261017",
        ActionDay="20261017",
        UpdateTime="09:30:01",
        UpdateMillisec=250,
    )
    (active_event,) = provider.poll(second, limit=8)
    assert active_event.data["instrument"]["native_symbol"] == "IH2612"

    old_client.stop_receipts.extend(
        (
            CtpNativeStopReceipt(
                connection_generation=1,
                join_required=False,
                join_completed=True,
                native_released=False,
                thread_alive=False,
                timed_out=False,
            ),
            CtpNativeStopReceipt(
                connection_generation=1,
                join_required=False,
                join_completed=True,
                native_released=True,
                thread_alive=False,
                timed_out=False,
            ),
        )
    )
    assert provider.close() is False
    assert provider.diagnostics["active_handles"] == 1
    assert len(_SyntheticMdClient.instances) == 1
    with pytest.raises(CtpQuoteV2MarketProviderError) as error:
        provider.subscribe(keys[0], generation="hub-generation-a2")
    assert error.value.code == "CTP_MARKET_FRESH_STREAM_REQUIRED"
    assert len(_SyntheticMdClient.instances) == 1

    assert provider.close() is True
    assert provider.diagnostics["active_handles"] == 0
    fresh = provider.subscribe(keys[0], generation="hub-generation-a3")
    assert len(streams) == 2
    assert provider._known_handles[fresh].stream is streams[1]
    assert provider._known_handles[fresh].stream is not old_stream
    (new_client,) = _SyntheticMdClient.instances[1:]
    assert new_client is not old_client

    # The old callback closure cannot be relabelled into the new stream after
    # confirmed full close and a fresh native client token.
    old_queue_size = provider._known_handles[fresh].queue.size
    old_callback(
        SimpleNamespace(
            InstrumentID="IF2612",
            ExchangeID="CFFEX",
            LastPrice=4_001.0,
            PreSettlementPrice=3_990.0,
            OpenPrice=3_995.0,
            HighestPrice=4_010.0,
            LowestPrice=3_980.0,
            BidPrice1=4_000.0,
            BidVolume1=2,
            AskPrice1=4_002.0,
            AskVolume1=3,
            OpenInterest=1_000.0,
            Volume=123,
            Turnover=492_000.0,
            UpperLimitPrice=4_200.0,
            LowerLimitPrice=3_800.0,
            TradingDay="20261017",
            ActionDay="20261017",
            UpdateTime="09:30:02",
            UpdateMillisec=250,
        )
    )
    # Only the fresh session's own readiness tick is queued (D62-38).
    assert provider._known_handles[fresh].queue.size == old_queue_size == 1
    (readiness,) = provider.poll(fresh, limit=8)
    assert (
        readiness.data["clock_source_session_id"]
        == provider._known_handles[fresh].source_scope.clock_source_session_id
    )
    assert provider.unsubscribe(fresh) is True


def test_retired_symbol_limit_fences_additions_but_allows_provider_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _SyntheticMdClient.instances.clear()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)
    keys = tuple(
        _key(
            instrument=MarketInstrumentKey(
                provider="ctp",
                venue="CFFEX",
                environment="simnow",
                product_type="future",
                instrument_id=symbol,
                native_symbol=symbol,
            )
        )
        for symbol in ("IF2612", "IH2612", "IC2612")
    )
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        max_parked_symbols=0,  # the native unsubscribe path (no parking)
    )
    first = provider.subscribe(keys[0], generation="hub-generation-a")
    second = provider.subscribe(keys[1], generation="hub-generation-b")
    (client,) = _SyntheticMdClient.instances
    retired = provider._known_handles[first].stream._retired_quote_v2_subscriptions
    retired.update(
        {
            f"retired-{index}": provider._known_handles[first].stream._md_client_token
            for index in range(live_ctp_feed._MAX_CTP_QUOTE_V2_RETIRED_SYMBOLS - 1)
        }
    )
    # Releasing this handle reaches the tombstone limit, fences additions for
    # this native client, and still allows the normal Hub-style per-handle
    # teardown sequence to continue.
    assert provider.unsubscribe(first) is True
    assert len(retired) == live_ctp_feed._MAX_CTP_QUOTE_V2_RETIRED_SYMBOLS
    assert (
        provider._known_handles[first].active is False
        and provider._known_handles[second].active is True
    )
    assert provider.diagnostics["active_handles"] == 1
    assert tuple(client.unsubscribed) == ("IF2612",)
    native_symbols_before_fenced_add = tuple(client.subscribed)
    native_add_calls_before_fenced_add = client.subscribe_additional_calls

    with pytest.raises(CtpQuoteV2MarketProviderError) as error:
        provider.subscribe(keys[2], generation="hub-generation-c")
    assert error.value.code == "CTP_MARKET_RETIRED_SYMBOL_LIMIT"
    assert tuple(client.subscribed) == native_symbols_before_fenced_add
    assert client.subscribe_additional_calls == native_add_calls_before_fenced_add
    assert provider._source_scope is provider._known_handles[second].source_scope
    assert (
        provider._known_handles[second].stream.get_quote_clock_source_scope()
        is provider._known_handles[second].source_scope
    )

    # The remaining handle can still be released, and its final release stops
    # the exact native session despite the full retired-symbol ledger.
    assert provider.unsubscribe(second) is True
    assert client.unsubscribed == ["IF2612"]
    assert client.native_stop_requests == 1
    assert provider.diagnostics["active_handles"] == 0
    assert provider.diagnostics["active_sessions"] == 0


def test_failed_additional_native_subscription_is_rolled_back_and_session_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _SyntheticMdClient.instances.clear()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)
    first_key = _key()
    second_key = _key(
        instrument=MarketInstrumentKey(
            provider="ctp",
            venue="CFFEX",
            environment="simnow",
            product_type="future",
            instrument_id="IH2612",
            native_symbol="IH2612",
        )
    )
    streams: list[CtpMarketStream] = []

    def factory(key: MarketSubscriptionKey, sink: BoundedCtpQuoteV2Queue) -> CtpMarketStream:
        stream = _stream_factory(key, sink)
        streams.append(stream)
        return stream

    provider = CtpQuoteV2MarketProvider(
        stream_factory=factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=1.0,
    )
    first = provider.subscribe(first_key, generation="hub-generation-a")
    stream = provider._known_handles[first].stream
    (client,) = _SyntheticMdClient.instances
    client.fail_subscribe_additional_after_accept = True

    with pytest.raises(CtpQuoteV2MarketProviderError) as error:
        provider.subscribe(second_key, generation="hub-generation-b")

    assert error.value.code == "CTP_MARKET_SUBSCRIBE_FAILED"
    assert streams == [stream]
    # The fake native API accepted the request before raising. The stream
    # retains that ambiguity while removing the failed symbol from the
    # provider-visible metadata/handle set and revoking the source scope.
    assert client.subscribed == ["IF2612", "IH2612"]
    assert set(stream._quote_v2_subscription_metadata) == {"IF2612"}
    assert stream._ambiguous_quote_v2_subscriptions == {"IH2612"}
    assert stream.get_quote_clock_source_scope() is None
    assert stream.state is ConnectionState.ERROR
    assert set(provider._handles_by_symbol) == {"IF2612"}
    assert provider._fanout is not None
    assert set(provider._fanout._queues) == {"IF2612"}
    assert provider.diagnostics["active_handles"] == 1
    client.on_login(SimpleNamespace())
    assert stream.state is ConnectionState.ERROR
    client.emit_tick(InstrumentID="IF2612", LastPrice=4_001.0)
    assert provider._known_handles[first].queue.size == 0

    with pytest.raises(CtpQuoteV2MarketProviderError) as poll_error:
        provider.poll(first, limit=1)
    assert poll_error.value.code == "CTP_MARKET_SOURCE_SCOPE_CHANGED"
    with pytest.raises(CtpQuoteV2MarketProviderError) as resubscribe_error:
        provider.subscribe(second_key, generation="hub-generation-c")
    assert resubscribe_error.value.code == "CTP_MARKET_SOURCE_SCOPE_CHANGED"
    assert client.subscribed == ["IF2612", "IH2612"]

    # The retained original handle is the cleanup authority for the whole
    # session, including the ambiguous native symbol not present in metadata.
    assert provider.unsubscribe(first) is True
    assert client.native_stop_requests == 1
    assert provider.diagnostics["active_handles"] == 0
    assert provider.diagnostics["active_sessions"] == 0


def test_post_subscribe_metadata_mismatch_fences_the_entire_shared_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _SyntheticMdClient.instances.clear()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)
    first_key = _key()
    second_key = _key(
        instrument=MarketInstrumentKey(
            provider="ctp",
            venue="CFFEX",
            environment="simnow",
            product_type="future",
            instrument_id="IH2612",
            native_symbol="IH2612",
        )
    )
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=1.0,
    )
    first = provider.subscribe(first_key, generation="hub-generation-a")
    stream = provider._known_handles[first].stream
    original_subscribe_topics = stream.subscribe_topics

    def subscribe_then_drop_metadata(topics: object) -> None:
        original_subscribe_topics(topics)
        stream._quote_v2_subscription_metadata.pop("IH2612", None)

    stream.subscribe_topics = subscribe_then_drop_metadata
    with pytest.raises(CtpQuoteV2MarketProviderError) as error:
        provider.subscribe(second_key, generation="hub-generation-b")

    assert error.value.code == "CTP_MARKET_SUBSCRIBE_FAILED"
    (client,) = _SyntheticMdClient.instances
    assert client.subscribed == ["IF2612", "IH2612"]
    assert set(stream._quote_v2_subscription_metadata) == {"IF2612"}
    assert stream._ambiguous_quote_v2_subscriptions == {"IH2612"}
    assert stream.get_quote_clock_source_scope() is None
    assert stream.state is ConnectionState.ERROR
    assert set(provider._handles_by_symbol) == {"IF2612"}
    assert provider._fanout is not None
    assert set(provider._fanout._queues) == {"IF2612"}
    assert provider.unsubscribe(first) is True
    assert client.native_stop_requests == 1
    assert provider.diagnostics["active_handles"] == 0


def test_ctp_market_provider_rejects_unbound_key_before_stream_factory() -> None:
    calls = 0

    def factory(_key: MarketSubscriptionKey, _queue: BoundedCtpQuoteV2Queue) -> object:
        nonlocal calls
        calls += 1
        return object()

    provider = CtpQuoteV2MarketProvider(
        stream_factory=factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
    )
    invalid_key = _key(channel="tickers")

    with pytest.raises(CtpQuoteV2MarketProviderError) as error:
        provider.subscribe(invalid_key, generation="hub-generation-r1")

    assert error.value.code == "UNSUPPORTED_CTP_MARKET_KEY"
    assert calls == 0


def test_ctp_market_provider_retains_unconfirmed_native_stop_for_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _SyntheticMdClient.instances.clear()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        # Allow the one-second stream-loop sleep and thread scheduling to
        # finish; the incomplete native receipt still forces the first failure.
        stop_timeout_seconds=3.0,
    )
    handle = provider.subscribe(_key(), generation="hub-generation-r1")
    (client,) = _SyntheticMdClient.instances
    client.stop_receipts.extend(
        (
            CtpNativeStopReceipt(
                connection_generation=1,
                join_required=False,
                join_completed=True,
                native_released=False,
                thread_alive=False,
                timed_out=False,
            ),
            CtpNativeStopReceipt(
                connection_generation=1,
                join_required=False,
                join_completed=True,
                native_released=True,
                thread_alive=False,
                timed_out=False,
            ),
        )
    )

    assert provider.unsubscribe(handle) is False
    assert provider._known_handles[handle].active is True
    assert provider.diagnostics["active_handles"] == 1
    stream = provider._known_handles[handle].stream
    pending = provider._pending_native_stop_receipts[id(stream)]
    assert stream._md_client is client
    assert stream._legacy_md_stop_owner is client
    assert stream._quote_v2_stop_attempt_receipt.complete is False
    assert pending.client is client and pending.receipt.complete is True
    assert pending.finalized is False
    assert provider.unsubscribe(handle) is True
    assert provider._known_handles[handle].active is False
    assert client.native_stop_requests == 1
    assert client.stop_wait_calls == 2
    assert client.stop_calls == 0
    assert provider.diagnostics["active_handles"] == 0


@pytest.mark.parametrize("mismatch", ["client_identity", "client_generation"])
def test_ctp_market_provider_keeps_confirmed_stop_quarantine_on_binding_mismatch(
    monkeypatch: pytest.MonkeyPatch, mismatch: str
) -> None:
    _SyntheticMdClient.instances.clear()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        stop_timeout_seconds=3.0,
    )
    handle = provider.subscribe(_key(), generation="hub-generation-r1")
    (client,) = _SyntheticMdClient.instances
    client.stop_receipts.extend(
        (
            CtpNativeStopReceipt(
                connection_generation=1,
                join_required=False,
                join_completed=True,
                native_released=False,
                thread_alive=False,
                timed_out=False,
            ),
            CtpNativeStopReceipt(
                connection_generation=1,
                join_required=False,
                join_completed=True,
                native_released=True,
                thread_alive=False,
                timed_out=False,
            ),
        )
    )
    assert provider.unsubscribe(handle) is False
    stream = provider._known_handles[handle].stream

    if mismatch == "client_identity":
        stream._md_client = object()
    else:
        client.connection_generation = 2
    try:
        assert provider.unsubscribe(handle) is False
        assert provider._known_handles[handle].active is True
        assert provider._pending_native_stop_receipts[id(stream)].finalized is False
        assert client.native_stop_requests == 1
        assert client.stop_wait_calls == 2
    finally:
        if mismatch == "client_identity":
            stream._md_client = client
        else:
            client.connection_generation = 1

    # Restoring the exact identity and generation lets the already-held
    # receipt finalize locally without another native request.
    assert provider.close() is True
    assert client.native_stop_requests == 1
    assert client.stop_wait_calls == 2
