"""Focused tests for the native CTP quote-v2 ServiceMarket adapter."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from bt_api_base.market_protocol import MarketInstrumentKey, MarketSubscriptionKey

from bt_api_ctp.ctp.client import CtpNativeStopReceipt
from bt_api_ctp.feeds import live_ctp_feed
from bt_api_ctp.feeds.live_ctp_feed import ConnectionState, CtpMarketStream
from bt_api_ctp.market_provider import (
    BoundedCtpQuoteV2Queue,
    CtpQuoteV2MarketProvider,
)

_SOURCE_REF = "ctp-native-market-r1"
_ENTITLEMENT_REF = "ctp-quote-v2-entitlement-r1"


def _key(**updates: object) -> MarketSubscriptionKey:
    values: dict[str, object] = {
        "source_ref": _SOURCE_REF,
        "entitlement_ref": _ENTITLEMENT_REF,
        "instrument": MarketInstrumentKey(
            provider="ctp",
            venue="CFFEX",
            environment="simnow",
            product_type="future",
            instrument_id="IF2612",
            native_symbol="IF2612",
        ),
        # MarketSubscriptionKey uses the neutral channel; ctp.quote.v2 is
        # the payload schema version, not a subscription channel.
        "channel": "tick",
    }
    values.update(updates)
    return MarketSubscriptionKey(**values)  # type: ignore[arg-type]


class _SyntheticMdClient:
    instances: list[_SyntheticMdClient] = []
    stop_receipts_on_create: list[CtpNativeStopReceipt] = []

    def __init__(self, *_args: object) -> None:
        self.connection_generation = 1
        self.on_login = None
        self.on_subscribe_response = None
        self.on_disconnect = None
        self.on_tick = None
        self.subscribed: list[str] = []
        self.next_request_id = 1
        self.subscribe_additional_calls = 0
        self.unsubscribed: list[str] = []
        self.fail_subscribe_additional_after_accept = False
        self.stop_calls = 0
        self.stop_wait_calls = 0
        self.native_stop_requests = 0
        self.native_stop_requested = False
        self.stop_receipts = list(self.__class__.stop_receipts_on_create)
        self.__class__.stop_receipts_on_create = []
        self.emit_startup_acks = True
        self.reverse_subscription_acks = False
        self.emit_startup_readiness_tick = True
        self.emit_tick_before_startup_acks = False
        self.start_entered: threading.Event | None = None
        self.allow_start: threading.Event | None = None
        self.start_thread_id: int | None = None
        self.__class__.instances.append(self)

    def subscribe(self, instruments: list[str]) -> None:
        self.subscribed.extend(instruments)

    def subscribe_additional(self, instruments: list[str]) -> tuple[str, ...]:
        self.subscribe_additional_calls += 1
        additions = tuple(item for item in instruments if item not in self.subscribed)
        self.subscribed.extend(additions)
        if additions:
            request_id = self.next_request_id
            self.next_request_id += 1
            self.emit_subscription_batch(additions, request_id=request_id)
        if self.fail_subscribe_additional_after_accept:
            self.fail_subscribe_additional_after_accept = False
            raise RuntimeError("synthetic ambiguous native subscribe")
        return additions

    def unsubscribe(self, instruments: list[str]) -> bool:
        self.unsubscribed.extend(instruments)
        self.subscribed = [item for item in self.subscribed if item not in instruments]
        return True

    def start(self, *, block: bool = False, join_observer: bool = True) -> None:
        assert block is False
        assert join_observer is False  # a stop must be provable (no Join observer)
        self.start_thread_id = threading.get_ident()
        if self.start_entered is not None:
            self.start_entered.set()
            assert self.allow_start is not None
            if not self.allow_start.wait(timeout=3.0):
                raise TimeoutError("synthetic native startup was not released")
        if self.__class__.authenticate:
            assert callable(self.on_login)
            self.on_login(SimpleNamespace())
            acknowledgements = list(self.subscribed)
            if self.emit_tick_before_startup_acks and acknowledgements:
                self.emit_tick(
                    InstrumentID=acknowledgements[0],
                    ExchangeID="CFFEX",
                    LastPrice=4_001.0,
                    Volume=1,
                    TradingDay="20261020",
                    ActionDay="20261020",
                    UpdateTime="09:30:01",
                    UpdateMillisec=0,
                )
            if self.reverse_subscription_acks:
                acknowledgements.reverse()
            if self.emit_startup_acks:
                request_id = self.next_request_id
                self.next_request_id += 1
                self.emit_subscription_batch(acknowledgements, request_id=request_id)
            if self.emit_startup_readiness_tick and acknowledgements:
                self.emit_tick(
                    InstrumentID=acknowledgements[0],
                    ExchangeID="CFFEX",
                    LastPrice=4_001.0,
                    Volume=1,
                    TradingDay="20261020",
                    ActionDay="20261020",
                    UpdateTime="09:30:01",
                    UpdateMillisec=0,
                )

    def emit_subscription_ack(
        self,
        instrument: str,
        *,
        request_id: int = 1,
        is_last: bool = True,
        error_id: int = 0,
        connection_generation: int | None = None,
    ) -> None:
        assert callable(self.on_subscribe_response)
        self.on_subscribe_response(
            SimpleNamespace(InstrumentID=instrument),
            SimpleNamespace(ErrorID=error_id),
            request_id,
            is_last,
            self.connection_generation if connection_generation is None else connection_generation,
        )

    def emit_subscription_batch(
        self,
        instruments: tuple[str, ...] | list[str],
        *,
        request_id: int,
        error_id: int = 0,
    ) -> None:
        for index, instrument in enumerate(instruments):
            self.emit_subscription_ack(
                instrument,
                request_id=request_id,
                is_last=index == len(instruments) - 1,
                error_id=error_id,
            )

    def emit_tick(self, **fields: object) -> None:
        assert callable(self.on_tick)
        self.on_tick(SimpleNamespace(**fields))

    def emit_disconnect(self, reason: int = 0) -> None:
        assert callable(self.on_disconnect)
        self.on_disconnect(reason)

    def stop(self) -> None:
        self.stop_calls += 1
        if not self.native_stop_requested:
            self.native_stop_requested = True
            self.native_stop_requests += 1

    def stop_and_wait(self, *, timeout: float) -> CtpNativeStopReceipt:
        assert timeout >= 0
        self.stop_wait_calls += 1
        if not self.native_stop_requested:
            # The real MdClient.stop_and_wait performs the native stop itself
            # before returning its first lifecycle receipt.
            self.native_stop_requested = True
            self.native_stop_requests += 1
        if self.stop_receipts:
            return self.stop_receipts.pop(0)
        return CtpNativeStopReceipt(
            connection_generation=self.connection_generation,
            join_required=False,
            join_completed=True,
            native_released=True,
            thread_alive=False,
            timed_out=False,
        )

    authenticate = True


def _stream_factory(key: MarketSubscriptionKey, queue: BoundedCtpQuoteV2Queue) -> CtpMarketStream:
    del key
    # Explicit synthetic endpoints and identifiers prevent this fixture from
    # consulting process-level CTP configuration or creating a native session.
    return CtpMarketStream(
        queue,
        broker_id="synthetic-broker",
        user_id="synthetic-user",
        password="synthetic-password",
        auth_code="synthetic-auth-code",
        app_id="synthetic-app",
        td_front="tcp://127.0.0.1:1",
        md_front="tcp://127.0.0.1:1",
        ctp_env_profile="config_front_pair",
        ctp_environment="simnow",
    )


def _manual_ack_stream(
    monkeypatch: pytest.MonkeyPatch,
    symbols: tuple[str, ...],
) -> tuple[CtpMarketStream, _SyntheticMdClient, BoundedCtpQuoteV2Queue]:
    _SyntheticMdClient.instances.clear()
    _SyntheticMdClient.authenticate = True

    def make_client(*args: object) -> _SyntheticMdClient:
        client = _SyntheticMdClient(*args)
        client.emit_startup_acks = False
        client.emit_startup_readiness_tick = False
        return client

    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", make_client)
    queue = BoundedCtpQuoteV2Queue(capacity=8)
    stream = _stream_factory(_key(), queue)
    assert (
        stream.subscribe_topics([{"topic": "tick", "symbol": symbol} for symbol in symbols]) is None
    )
    assert stream.enable_quote_v2_service_readiness() is True
    stream.connect()
    (client,) = _SyntheticMdClient.instances
    assert stream.state is ConnectionState.AUTHENTICATED
    assert stream.get_quote_v2_service_ready_scope() is None
    return stream, client, queue


def _emit_synthetic_tick(client: _SyntheticMdClient, symbol: str, second: int) -> None:
    client.emit_tick(
        InstrumentID=symbol,
        ExchangeID="CFFEX",
        LastPrice=4_001.0 + second,
        PreSettlementPrice=3_990.0,
        OpenPrice=3_995.0,
        HighestPrice=4_010.0,
        LowestPrice=3_980.0,
        BidPrice1=4_000.0,
        BidVolume1=2,
        AskPrice1=4_002.0,
        AskVolume1=3,
        OpenInterest=1_000.0,
        Volume=123 + second,
        Turnover=492_000.0,
        UpperLimitPrice=4_200.0,
        LowerLimitPrice=3_800.0,
        TradingDay="20261020",
        ActionDay="20261020",
        UpdateTime=f"09:30:{second:02d}",
        UpdateMillisec=0,
    )


def _instrument_key(symbol: str) -> MarketSubscriptionKey:
    return _key(
        instrument=MarketInstrumentKey(
            provider="ctp",
            venue="CFFEX",
            environment="simnow",
            product_type="future",
            instrument_id=symbol,
            native_symbol=symbol,
        )
    )


def _failing_construction_provider(
    monkeypatch: pytest.MonkeyPatch,
    **provider_options: object,
) -> tuple[CtpQuoteV2MarketProvider, list[_SyntheticMdClient], list[float], list[bool]]:
    """A provider whose replacement clients fail construction while ``fail[0]``."""

    _SyntheticMdClient.instances.clear()
    _SyntheticMdClient.authenticate = True
    created: list[_SyntheticMdClient] = []
    constructions: list[float] = []
    fail = [False]

    def make_client(*args: object) -> _SyntheticMdClient:
        constructions.append(time.monotonic())
        if fail[0]:
            raise OSError("synthetic replacement construction failure")
        client = _SyntheticMdClient(*args)
        created.append(client)
        return client

    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", make_client)
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=1.0,
        **provider_options,
    )
    return provider, created, constructions, fail


def _drive_until(provider: CtpQuoteV2MarketProvider, predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        provider.maintain()
        if predicate():
            return
        time.sleep(0.002)
    raise AssertionError("condition not reached")
