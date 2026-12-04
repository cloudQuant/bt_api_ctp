"""Iteration 22 CTP contracts; all tests are offline fault injection."""

from __future__ import annotations

import hashlib
import json
import sys as _sys
import threading
from pathlib import Path
from pathlib import Path as _Path
from types import SimpleNamespace

import pytest

from bt_api_ctp import get_ctp_native_diagnostics
from bt_api_ctp.containers.ctp.ctp_ticker import CtpTickerData
from bt_api_ctp.ctp import client as client_module
from bt_api_ctp.feeds.live_ctp_feed import (
    _CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS,
    CtpMarketStream,
    CtpQuoteClockSourceScope,
    CtpRequestDataFuture,
    CtpTradeStream,
    CtpVolumeDeltaTracker,
    _get_ctp_managed_quote_v2_receipt,
)

_TESTS_DIR = str(_Path(__file__).resolve().parent)
if _TESTS_DIR not in _sys.path:
    _sys.path.insert(0, _TESTS_DIR)

from _iter22_contract_fixtures import (  # noqa: E402
    _result,
)


def _tick(
    total: int,
    seq: int,
    *,
    generation: int = 1,
    action_day: str = "20260909",
    **overrides,
) -> CtpTickerData:
    payload = {
        "InstrumentID": "IF2506",
        "ExchangeID": "CFFEX",
        "LastPrice": 4000,
        "BidPrice1": 3999,
        "AskPrice1": 4001,
        "BidVolume1": 2,
        "AskVolume1": 3,
        "OpenInterest": 1000,
        "UpperLimitPrice": 4400,
        "LowerLimitPrice": 3600,
        "Volume": total,
        "TradingDay": "20260909",
        "ActionDay": action_day,
        "UpdateTime": f"09:30:0{seq}",
        "UpdateMillisec": 0,
    }
    payload.update(overrides)
    return CtpTickerData(
        payload,
        connection_generation=generation,
        ingest_seq=seq,
    )


def test_volume_delta_continues_across_action_day_midnight_within_trading_day() -> None:
    tracker = CtpVolumeDeltaTracker()
    first = tracker.apply(_tick(100, 1, action_day="20260909"))
    second = tracker.apply(
        _tick(
            105,
            2,
            action_day="20260910",
            UpdateTime="00:00:01",
        )
    )

    assert first.delta_volume == 0 and first.volume_complete is False
    assert second.delta_volume == 5 and second.volume_complete is True
    assert second.volume_quality == "CONTINUOUS"


def test_market_stream_keeps_per_subscription_option_and_future_metadata() -> None:
    """Direct/offline rows retain topic values for diagnostics only."""

    common = {
        "rules_hash": "rules-sha256",
        "clock_domain_id": "ctp-md-clock-a",
        "source_clock_quality": "verified",
        "receive_clock_quality": "verified",
        "source_clock_error_ms": 1,
        "receive_clock_error_ms": 1,
        "freshness_verified": True,
    }
    stream = CtpMarketStream(
        topics=[
            {
                "topic": "tick",
                "symbol": "SA701",
                "quote_v2": {
                    **common,
                    "asset_type": "future",
                    "product_class": "1",
                    "contract_type": "future",
                },
            },
            {
                "topic": "tick",
                "symbol": "SA701C1080",
                "quote_v2": {
                    **common,
                    "asset_type": "option",
                    "product_class": "2",
                    "contract_type": "option",
                    "option_type": "call",
                    "underlying_instrument": "SA701",
                    "strike_price": 1080,
                },
            },
        ]
    )
    stream._md_client = SimpleNamespace(connection_generation=11)
    rows = []
    stream.push_data = rows.append

    # This private direct-call seam has no connect-installed callback
    # capability, so its metadata cannot receive a managed quote receipt.
    for instrument, price, lower, upper in (
        ("SA701", 1200, 1000, 2000),
        ("SA701C1080", 60, 1, 100),
    ):
        stream._on_tick(
            SimpleNamespace(
                InstrumentID=instrument,
                ExchangeID="CZCE",
                LastPrice=price,
                BidPrice1=price - 1,
                AskPrice1=price + 1,
                BidVolume1=2,
                AskVolume1=3,
                OpenInterest=1000,
                UpperLimitPrice=upper,
                LowerLimitPrice=lower,
                Volume=100,
                TradingDay="20260909",
                ActionDay="20260909",
                UpdateTime="09:30:01",
                UpdateMillisec=0,
            )
        )

    assert [row.get_asset_type().lower() for row in rows] == ["future", "option"]
    assert [row.subscription_epoch for row in rows] == [1, 1]
    assert all(row.rules_hash == "rules-sha256" for row in rows)
    assert all(row.source_clock_quality == "verified" for row in rows)
    assert all(row.freshness_verified is True for row in rows)
    assert all(_get_ctp_managed_quote_v2_receipt(row, stream) is None for row in rows)
    assert [row.product_class for row in rows] == ["1", "2"]
    assert [row.contract_type for row in rows] == ["future", "option"]
    assert [row.option_type for row in rows] == [None, "call"]
    assert [row.underlying_instrument for row in rows] == [None, "SA701"]
    assert [row.strike_price for row in rows] == [None, 1080.0]


def test_market_stream_public_quote_metadata_cannot_qualify_native_receipt(
    monkeypatch,
) -> None:
    """A real callback gets a receipt, but public inputs cannot qualify it."""

    clients = []

    class FakeMdClient:
        def __init__(self, *_args) -> None:
            self.connection_generation = 1
            self.subscriptions = []
            clients.append(self)

        def subscribe(self, instruments) -> None:
            self.subscriptions.append(list(instruments))

        def start(self, *, block=False, join_observer=True) -> None:
            assert join_observer is False  # iteration 62: market stop must be provable
            self.started = block

        def stop(self) -> None:
            self.stopped = True

    monkeypatch.setattr("bt_api_ctp.feeds.live_ctp_feed.ctp_client.MdClient", FakeMdClient)
    stream = CtpMarketStream(
        quote_v2_metadata={
            "asset_type": "option",
            "rules_hash": "kwargs-rules",
            "clock_domain_id": "kwargs-clock",
            "source": "kwargs-source",
            "source_clock_quality": "verified",
            "receive_clock_quality": "verified",
            "source_clock_error_ms": 1,
            "receive_clock_error_ms": 1,
            "freshness_verified": True,
        },
        topics=[
            {
                "topic": "tick",
                "symbol": "IF2506C4000",
                "quote_v2": {
                    "asset_type": "option",
                    "rules_hash": "topic-rules",
                    "clock_domain_id": "topic-clock",
                    "source": "topic-source",
                    "source_clock_quality": "verified",
                    "receive_clock_quality": "verified",
                    "source_clock_error_ms": 1,
                    "receive_clock_error_ms": 1,
                    "freshness_verified": True,
                },
            }
        ],
    )
    rows = []
    stream.push_data = rows.append
    stream.connect()
    client = clients[-1]
    client.on_login(SimpleNamespace())
    client.on_tick(
        SimpleNamespace(
            InstrumentID="IF2506C4000",
            ExchangeID="CFFEX",
            LastPrice=4000,
            BidPrice1=3999,
            AskPrice1=4001,
            BidVolume1=2,
            AskVolume1=3,
            OpenInterest=1000,
            UpperLimitPrice=5000,
            LowerLimitPrice=3000,
            Volume=100,
            TradingDay="20260909",
            ActionDay="20260909",
            UpdateTime="09:30:01",
            UpdateMillisec=0,
        )
    )

    row = rows[-1]
    # Public rules metadata can remain visible for diagnostics, but clock and
    # quality claims on a managed native callback must come from its producer.
    assert row.rules_hash == "topic-rules"
    scope = stream.get_quote_clock_source_scope()
    assert type(scope) is CtpQuoteClockSourceScope
    assert scope is not None
    assert scope.source == "ctp.native.md"
    assert scope.clock_domain_id.startswith("ctp-md-process:")
    assert scope.clock_domain_id != "kwargs-clock"
    assert scope.clock_domain_id != "topic-clock"
    assert scope.clock_source_session_id
    assert scope.clock_source
    assert scope.connection_generation == 1
    assert row.clock_domain_id == scope.clock_domain_id
    assert row.source == "ctp.native.md"
    assert row.source_clock_quality == "unknown"
    assert row.receive_clock_quality == "unknown"
    assert row.source_clock_error_ms is None
    assert row.receive_clock_error_ms is None
    assert row.freshness_verified is False

    receipt = _get_ctp_managed_quote_v2_receipt(row, stream)
    assert receipt is not None
    assert receipt["symbol"] == "IF2506C4000"
    assert receipt["connection_generation"] == 1
    assert receipt["subscription_epoch"] == 1
    # Producer identity is available, but no mapping/freshness authority is
    # inferred from configuration or from the receive clock itself.
    assert receipt["execution_qualified"] is False
    assert receipt["rules_hash"] == ""
    assert receipt["clock_domain_id"] == scope.clock_domain_id
    assert receipt["clock_source_session_id"] == scope.clock_source_session_id
    assert receipt["clock_source"] == scope.clock_source
    assert receipt["receive_clock_quality"] == "unknown"
    assert receipt["freshness_verified"] is False

    # The opaque receipt cannot be replayed across either lifecycle fence or
    # a distinct stream instance, even when public metadata is identical.
    stream._subscription_epoch += 1
    assert _get_ctp_managed_quote_v2_receipt(row, stream) is None
    stream._subscription_epoch -= 1
    stream._connection_generation += 1
    assert _get_ctp_managed_quote_v2_receipt(row, stream) is None
    other_stream = CtpMarketStream(topics=stream.topics)
    other_stream._connection_generation = 1
    other_stream._subscription_epoch = 1
    assert _get_ctp_managed_quote_v2_receipt(row, other_stream) is None


def test_market_quote_clock_source_scope_is_bound_to_authenticated_session(
    monkeypatch,
) -> None:
    clients = []
    synthetic_clock_values = iter((101_001, 202_002, 303_003))

    def synthetic_monotonic_ns() -> int:
        return next(synthetic_clock_values)

    class FakeMdClient:
        def __init__(self, *_args) -> None:
            self.connection_generation = 1
            clients.append(self)

        def subscribe(self, _instruments) -> None:
            pass

        def start(self, *, block=False, join_observer=True) -> None:
            assert join_observer is False  # iteration 62: market stop must be provable
            self.started = block

        def stop_and_wait(self, *, timeout):
            assert timeout == 2.0
            return client_module.CtpNativeStopReceipt(
                connection_generation=self.connection_generation,
                join_required=False,
                join_completed=True,
                native_released=True,
                thread_alive=False,
                timed_out=False,
            )

    monkeypatch.setattr("bt_api_ctp.feeds.live_ctp_feed.ctp_client.MdClient", FakeMdClient)
    monkeypatch.setattr(
        "bt_api_ctp.feeds.live_ctp_feed._CTP_MONOTONIC_NS",
        synthetic_monotonic_ns,
    )
    stream = CtpMarketStream(topics=[{"topic": "tick", "symbol": "IF2506"}])
    rows = []
    stream.push_data = rows.append

    stream.connect()
    first_client = clients[-1]
    assert stream.get_quote_clock_source_scope() is None
    first_client.on_login(SimpleNamespace())
    first_scope = stream.get_quote_clock_source_scope()
    assert type(first_scope) is CtpQuoteClockSourceScope
    assert first_scope is not None
    assert first_scope.connection_generation == 1

    tick = SimpleNamespace(
        InstrumentID="IF2506",
        ExchangeID="CFFEX",
        LastPrice=4000,
        BidPrice1=3999,
        AskPrice1=4001,
        BidVolume1=2,
        AskVolume1=3,
        OpenInterest=1000,
        UpperLimitPrice=5000,
        LowerLimitPrice=3000,
        Volume=100,
        TradingDay="20260909",
        ActionDay="20260909",
        UpdateTime="09:30:01",
        UpdateMillisec=0,
    )
    first_client.on_tick(tick)
    first_row = rows[-1]
    assert first_row.clock_domain_id == first_scope.clock_domain_id
    assert first_row.recv_monotonic_ns == 101_001
    assert _get_ctp_managed_quote_v2_receipt(first_row, stream) is not None

    # An in-place native generation change also rotates the producer clock
    # session and fences receipts from the prior source generation. Until the
    # new login is observed, the changed native generation is unqualified.
    first_client.on_disconnect(0)
    assert stream.get_quote_clock_source_scope() is None
    assert _get_ctp_managed_quote_v2_receipt(first_row, stream) is None
    first_client.connection_generation = 2
    first_client.on_tick(tick)
    assert stream.get_quote_clock_source_scope() is None
    assert rows[-1].clock_domain_id == ""
    assert rows[-1].recv_monotonic_ns == 202_002
    first_client.on_login(SimpleNamespace())
    second_scope = stream.get_quote_clock_source_scope()
    assert type(second_scope) is CtpQuoteClockSourceScope
    assert second_scope is not None
    assert second_scope is not first_scope
    assert second_scope.connection_generation == 2
    assert second_scope.clock_source_session_id != first_scope.clock_source_session_id
    assert second_scope.clock_domain_id != first_scope.clock_domain_id
    assert _get_ctp_managed_quote_v2_receipt(first_row, stream) is None
    first_client.on_tick(tick)
    assert rows[-1].clock_domain_id == second_scope.clock_domain_id
    assert rows[-1].recv_monotonic_ns == 303_003

    second_row = rows[-1]
    stream.disconnect()
    assert stream.get_quote_clock_source_scope() is None
    before_stale_callback = len(rows)
    first_client.on_tick(tick)
    assert len(rows) == before_stale_callback
    assert _get_ctp_managed_quote_v2_receipt(second_row, stream) is None

    stream.connect()
    replacement_client = clients[-1]
    replacement_client.on_login(SimpleNamespace())
    replacement_scope = stream.get_quote_clock_source_scope()
    assert type(replacement_scope) is CtpQuoteClockSourceScope
    assert replacement_scope is not None
    assert replacement_scope.connection_generation > second_scope.connection_generation
    assert replacement_scope.clock_source_session_id not in {
        first_scope.clock_source_session_id,
        second_scope.clock_source_session_id,
    }
    assert replacement_scope.clock_domain_id not in {
        first_scope.clock_domain_id,
        second_scope.clock_domain_id,
    }


def test_market_stream_rejects_callback_without_managed_capability() -> None:
    """A caller cannot exploit the initial ``None`` callback state as proof."""

    stream = CtpMarketStream(
        topics=[{"topic": "tick", "symbol": "IF2506"}],
    )
    client = SimpleNamespace(connection_generation=1)
    stream._md_client = client
    rows = []
    stream.push_data = rows.append

    # This resembles a callback closely enough to pass the client/token
    # identity check, but it did not receive ``connect``'s opaque capability.
    stream._on_tick(
        SimpleNamespace(
            InstrumentID="IF2506",
            ExchangeID="CFFEX",
            LastPrice=4000,
            BidPrice1=3999,
            AskPrice1=4001,
            BidVolume1=2,
            AskVolume1=3,
            OpenInterest=1000,
            UpperLimitPrice=5000,
            LowerLimitPrice=3000,
            Volume=100,
            TradingDay="20260909",
            ActionDay="20260909",
            UpdateTime="09:30:01",
            UpdateMillisec=0,
        ),
        client=client,
        client_token=0,
    )

    assert len(rows) == 1
    assert _get_ctp_managed_quote_v2_receipt(rows[0], stream) is None


def test_market_stream_reconnect_advances_quote_v2_subscription_epoch(
    monkeypatch,
) -> None:
    clients = []

    class FakeMdClient:
        def __init__(self, *_args) -> None:
            self.connection_generation = 1
            self.subscriptions = []
            clients.append(self)

        def subscribe(self, instruments) -> None:
            self.subscriptions.append(list(instruments))

        def start(self, *, block=False, join_observer=True) -> None:
            assert join_observer is False  # iteration 62: market stop must be provable
            self.started = block

        def stop_and_wait(self, *, timeout):
            assert timeout == 2.0
            return client_module.CtpNativeStopReceipt(
                connection_generation=self.connection_generation,
                join_required=False,
                join_completed=True,
                native_released=True,
                thread_alive=False,
                timed_out=False,
            )

    monkeypatch.setattr("bt_api_ctp.feeds.live_ctp_feed.ctp_client.MdClient", FakeMdClient)
    stream = CtpMarketStream(
        topics=[
            {
                "topic": "tick",
                "symbol": "SA701C1080",
                "quote_v2": {"asset_type": "option"},
            }
        ]
    )
    rows = []
    stream.push_data = rows.append

    stream.connect()
    stream.disconnect()
    stream.connect()
    stream._on_tick(
        SimpleNamespace(
            InstrumentID="SA701C1080",
            ExchangeID="CZCE",
            LastPrice=60,
            BidPrice1=59,
            AskPrice1=61,
            BidVolume1=2,
            AskVolume1=3,
            OpenInterest=1000,
            UpperLimitPrice=100,
            LowerLimitPrice=1,
            Volume=100,
            TradingDay="20260909",
            ActionDay="20260909",
            UpdateTime="09:30:01",
            UpdateMillisec=0,
        )
    )

    assert [client.subscriptions for client in clients] == [
        [["SA701C1080"]],
        [["SA701C1080"]],
    ]
    assert rows[-1].subscription_epoch == 2


def test_market_stream_reconnect_fences_delayed_old_client_quotes(monkeypatch) -> None:
    clients = []

    class FakeMdClient:
        def __init__(self, *_args) -> None:
            # Each new native client starts at the same native generation.
            self.connection_generation = 1
            self.subscriptions = []
            clients.append(self)

        def subscribe(self, instruments) -> None:
            self.subscriptions.append(list(instruments))

        def start(self, *, block=False, join_observer=True) -> None:
            assert join_observer is False  # iteration 62: market stop must be provable
            self.started = block

        def stop_and_wait(self, *, timeout):
            assert timeout == 2.0
            return client_module.CtpNativeStopReceipt(
                connection_generation=self.connection_generation,
                join_required=False,
                join_completed=True,
                native_released=True,
                thread_alive=False,
                timed_out=False,
            )

    def quote(total: int, second: int) -> SimpleNamespace:
        return SimpleNamespace(
            InstrumentID="SA701C1080",
            ExchangeID="CZCE",
            LastPrice=60,
            BidPrice1=59,
            AskPrice1=61,
            BidVolume1=2,
            AskVolume1=3,
            OpenInterest=1000,
            UpperLimitPrice=100,
            LowerLimitPrice=1,
            Volume=total,
            TradingDay="20260909",
            ActionDay="20260909",
            UpdateTime=f"09:30:0{second}",
            UpdateMillisec=0,
        )

    monkeypatch.setattr("bt_api_ctp.feeds.live_ctp_feed.ctp_client.MdClient", FakeMdClient)
    stream = CtpMarketStream(
        topics=[
            {
                "topic": "tick",
                "symbol": "SA701C1080",
                "quote_v2": {"asset_type": "option"},
            }
        ]
    )
    rows = []
    stream.push_data = rows.append

    stream.connect()
    old_client = clients[-1]
    old_client.on_tick(quote(100, 1))
    stream.disconnect()
    stream.connect()
    current_client = clients[-1]
    current_client.on_tick(quote(107, 2))
    # The old callback retains its first client's closure.  It must be dropped
    # rather than stamped with the current generation/epoch.
    old_client.on_tick(quote(110, 3))
    current_client.on_tick(quote(109, 4))

    assert len(rows) == 3
    assert [row.connection_generation for row in rows] == [1, 2, 2]
    assert [row.subscription_epoch for row in rows] == [1, 2, 2]
    assert [row.ingest_seq for row in rows] == [1, 1, 2]
    assert [row.volume_complete for row in rows] == [False, False, True]
    assert [row.delta_volume for row in rows] == [0.0, 0.0, 2.0]


def test_market_stream_native_reconnect_advances_generation_epoch_and_volume_scope() -> None:
    def quote(total: int, second: int) -> SimpleNamespace:
        return SimpleNamespace(
            InstrumentID="SA701C1080",
            ExchangeID="CZCE",
            LastPrice=60,
            BidPrice1=59,
            AskPrice1=61,
            BidVolume1=2,
            AskVolume1=3,
            OpenInterest=1000,
            UpperLimitPrice=100,
            LowerLimitPrice=1,
            Volume=total,
            TradingDay="20260909",
            ActionDay="20260909",
            UpdateTime=f"09:30:0{second}",
            UpdateMillisec=0,
        )

    stream = CtpMarketStream(
        topics=[
            {
                "topic": "tick",
                "symbol": "SA701C1080",
                "quote_v2": {"asset_type": "option"},
            }
        ]
    )
    client = SimpleNamespace(connection_generation=1)
    stream._md_client = client
    rows = []
    stream.push_data = rows.append

    stream._on_tick(quote(100, 1))
    client.connection_generation = 2
    stream._on_tick(quote(107, 2))

    assert [row.connection_generation for row in rows] == [1, 2]
    assert [row.subscription_epoch for row in rows] == [1, 2]
    assert [row.ingest_seq for row in rows] == [1, 1]
    assert [row.volume_complete for row in rows] == [False, False]


def test_market_stream_converts_cumulative_volume_to_delta_once() -> None:
    stream = CtpMarketStream(topics=[])
    stream._md_client = SimpleNamespace(connection_generation=11)
    rows = []
    stream.push_data = rows.append

    for total, second in ((100, 1), (107, 2)):
        stream._on_tick(
            SimpleNamespace(
                InstrumentID="IF2506",
                ExchangeID="CFFEX",
                LastPrice=4000,
                BidPrice1=3999,
                AskPrice1=4001,
                BidVolume1=2,
                AskVolume1=3,
                OpenInterest=1000,
                Volume=total,
                TradingDay="20260909",
                ActionDay="20260909",
                UpdateTime=f"09:30:0{second}",
                UpdateMillisec=0,
            )
        )

    assert [row.volume_semantics for row in rows] == ["delta", "delta"]
    assert [row.cum_volume for row in rows] == [100, 107]
    assert [row.delta_volume for row in rows] == [0, 7]
    assert [row.volume_complete for row in rows] == [False, True]


def test_invalid_market_snapshot_does_not_advance_volume_baseline() -> None:
    stream = CtpMarketStream(topics=[])
    stream._md_client = SimpleNamespace(connection_generation=11)
    rows = []
    stream.push_data = rows.append

    def push(total: int, second: int, **overrides) -> None:
        fields = {
            "InstrumentID": "IF2506",
            "ExchangeID": "CFFEX",
            "LastPrice": 4000,
            "BidPrice1": 3999,
            "AskPrice1": 4001,
            "BidVolume1": 2,
            "AskVolume1": 3,
            "OpenInterest": 1000,
            "Volume": total,
            "TradingDay": "20260909",
            "ActionDay": "20260909",
            "UpdateTime": f"09:30:0{second}",
            "UpdateMillisec": 0,
        }
        fields.update(overrides)
        stream._on_tick(SimpleNamespace(**fields))

    push(100, 1)
    push(105, 2, LastPrice=float("nan"))
    push(110, 3)

    assert [row.delta_volume for row in rows] == [0, 0, 10]
    assert [row.volume_complete for row in rows] == [False, False, True]
    assert rows[1].volume_quality == "INVALID_QUOTE"
    assert "INVALID_LAST_PRICE" in rows[1].quality_flags


@pytest.mark.parametrize(
    ("overrides", "quality_flag"),
    [
        ({"BidPrice1": float("nan")}, "INVALID_BID_PRICE"),
        ({"AskPrice1": float("nan")}, "INVALID_ASK_PRICE"),
        ({"AskVolume1": -1}, "INVALID_ASK_VOLUME"),
        ({"BidVolume1": -1}, "INVALID_BID_VOLUME"),
        ({"Volume": -1}, "INVALID_CUM_VOLUME"),
        ({"OpenInterest": -1}, "INVALID_OPEN_INTEREST"),
        ({"BidPrice1": 4002, "AskPrice1": 4001}, "CROSSED_BOOK"),
    ],
)
def test_direct_market_stream_rejects_invalid_quote_without_advancing_volume(
    overrides: dict[str, float], quality_flag: str
) -> None:
    stream = CtpMarketStream(topics=[])
    stream._md_client = SimpleNamespace(connection_generation=12)
    rows = []
    stream.push_data = rows.append

    def push(total: int, second: int, **changes) -> None:
        fields = {
            "InstrumentID": "IF2506",
            "ExchangeID": "CFFEX",
            "LastPrice": 4000,
            "BidPrice1": 3999,
            "AskPrice1": 4001,
            "BidVolume1": 2,
            "AskVolume1": 3,
            "OpenInterest": 1000,
            "Volume": total,
            "TradingDay": "20260909",
            "ActionDay": "20260909",
            "UpdateTime": f"09:30:0{second}",
            "UpdateMillisec": 0,
        }
        fields.update(changes)
        stream._on_tick(SimpleNamespace(**fields))

    push(100, 1)
    push(105, 2, **overrides)
    push(110, 3)

    assert [row.delta_volume for row in rows] == [0, 0, 10]
    assert rows[1].volume_quality == "INVALID_QUOTE"
    assert quality_flag in rows[1].quality_flags
    assert all(row.get_all_data()["execution_eligible"] is False for row in rows)


@pytest.mark.parametrize(
    ("overrides", "quality_flag"),
    [
        ({"BidVolume1": 0}, "ZERO_DEPTH"),
        ({"BidPrice1": 4000, "AskPrice1": 4000}, "LOCKED_BOOK"),
    ],
)
def test_direct_market_stream_records_thin_or_locked_book_without_self_eligibility(
    overrides: dict[str, float], quality_flag: str
) -> None:
    stream = CtpMarketStream(topics=[])
    stream._md_client = SimpleNamespace(connection_generation=13)
    rows = []
    stream.push_data = rows.append
    fields = {
        "InstrumentID": "IF2506",
        "ExchangeID": "CFFEX",
        "LastPrice": 4000,
        "BidPrice1": 3999,
        "AskPrice1": 4001,
        "BidVolume1": 2,
        "AskVolume1": 3,
        "OpenInterest": 1000,
        "Volume": 100,
        "TradingDay": "20260909",
        "ActionDay": "20260909",
        "UpdateTime": "09:30:01",
        "UpdateMillisec": 0,
    }
    fields.update(overrides)
    stream._on_tick(SimpleNamespace(**fields))

    assert len(rows) == 1
    assert quality_flag in rows[0].quality_flags
    assert rows[0].get_all_data()["execution_eligible"] is False


def test_trade_stream_reuses_request_feed_trader_without_second_td_client(
    monkeypatch,
) -> None:
    stopped = []
    trader = SimpleNamespace(
        is_read_only_ready=True,
        auto_settlement_confirm=False,
        on_order=None,
        on_trade=None,
        on_login=None,
        on_error=None,
        _query_state_lock=threading.RLock(),
        stop=lambda: stopped.append(True),
    )

    class RequestFeed:
        trader_client = trader

        def __init__(self):
            self.connect_calls = 0
            self._connect_lock = threading.Lock()

        def connect(self):
            self.connect_calls += 1

    request_feed = RequestFeed()
    monkeypatch.setattr(
        client_module,
        "TraderClient",
        lambda *_args, **_kwargs: pytest.fail("must reuse the request-feed TD client"),
    )
    stream = CtpTradeStream(request_feed=request_feed)
    stream.connect()

    assert request_feed.connect_calls == 1
    assert stream.trader_client is trader
    assert stream.state.value == "authenticated"
    assert callable(trader.on_order) and callable(trader.on_trade)
    stream.disconnect()
    assert stopped == []
    assert trader.on_order is None and trader.on_trade is None


def test_trade_stream_owned_trader_starts_without_join_observer(monkeypatch) -> None:
    starts = []
    stops = []
    real_trader = client_module.TraderClient

    class OwnedTrader:
        _register_order_trade_capture = real_trader._register_order_trade_capture
        _enable_order_trade_spi_admission = real_trader._enable_order_trade_spi_admission
        _order_trade_capture_status = real_trader._order_trade_capture_status
        _seal_order_trade_capture = real_trader._seal_order_trade_capture
        _register_error_capture = real_trader._register_error_capture
        _error_capture_status = real_trader._error_capture_status
        _seal_error_capture = real_trader._seal_error_capture
        _register_direct_login_capture = real_trader._register_direct_login_capture
        _direct_login_capture_status = real_trader._direct_login_capture_status
        _seal_direct_login_capture = real_trader._seal_direct_login_capture

        def __init__(self, *_args, **kwargs) -> None:
            self.auto_settlement_confirm = kwargs["auto_settlement_confirm"]
            self.on_order = self.on_trade = self.on_login = self.on_error = None
            self._query_state_lock = threading.RLock()
            self._client_binding = object()
            self._attempt_id = None
            self._attempt_phase = "preflight_no_owner"
            self._starting_generation = None
            self._api = None
            self._native_stop_in_progress = False
            self._connection_generation = 0
            self._native_callback_thread_state = threading.local()
            self._order_trade_capture_registration = None
            self._error_capture_registration = None
            self._direct_login_capture_registration = None
            self._callback_ingress = None
            self._callback_inflight_refs = 0
            self._legacy_order_callback_inflight = 0
            self._legacy_error_callback_inflight = 0
            self._native_api_generation = 0
            self._native_init_started = False

        @property
        def native_startup_attempt(self):
            with self._query_state_lock:
                return client_module.CtpNativeStartupAttempt(
                    self._attempt_id, self._attempt_phase, self._client_binding
                )

        @property
        def connection_generation(self):
            with self._query_state_lock:
                return self._connection_generation

        def start(self, **kwargs) -> None:
            starts.append(kwargs)
            with self._query_state_lock:
                self._attempt_id = "d" * 32
                self._attempt_phase = "api_created"
                self._api = object()
                self._connection_generation = 1

        def stop_startup_and_wait(self, *, timeout):
            stops.append(timeout)
            with self._query_state_lock:
                self._api = None
                return client_module.CtpNativeStopReceipt(
                    self._connection_generation,
                    False,
                    True,
                    True,
                    False,
                    False,
                )

        def stop(self) -> None:
            pytest.fail("trade stream must not use unverified stop()")

    monkeypatch.setattr(client_module, "TraderClient", OwnedTrader)
    stream = CtpTradeStream(
        broker_id="9999",
        user_id="account",
        password="secret",
        td_front="tcp://test-td",
        md_front="tcp://test-md",
    )
    stream.connect()

    # iteration 62: a Join-observed trader stop could never be proven.
    assert starts == [{"block": False, "join_observer": False}]
    stream.disconnect()
    assert stops == [_CTP_REQUEST_FEED_STOP_TIMEOUT_SECONDS]


def test_request_feed_reuses_disconnected_td_client_instead_of_replacing_it(
    monkeypatch,
) -> None:
    waited = []
    stopped = []
    trader = SimpleNamespace(
        is_read_only_ready=False,
        auto_settlement_confirm=False,
        wait_ready=lambda timeout: waited.append(timeout) or True,
        stop=lambda: stopped.append(True),
    )
    monkeypatch.setattr(
        client_module,
        "TraderClient",
        lambda *_args, **_kwargs: pytest.fail("existing TD client must not be replaced"),
    )
    feed = CtpRequestDataFuture(td_front="tcp://td", md_front="tcp://md")
    feed._trader = trader

    feed.connect()

    assert feed.trader_client is trader
    assert feed._connected is True
    assert waited == [feed._connect_timeout]
    assert stopped == []


def test_complete_trade_query_cannot_claim_complete_after_public_truncation() -> None:
    records = tuple(
        {
            "InstrumentID": "IF2506",
            "ExchangeID": "CFFEX",
            "TradeID": f"T{index:03d}",
            "Price": 4000,
            "Volume": 1,
        }
        for index in range(101)
    )

    class Trader:
        is_read_only_ready = True
        auto_settlement_confirm = False

        @staticmethod
        def query_trades_result(**_kwargs):
            return _result("trades", records)

    feed = CtpRequestDataFuture(td_front="tcp://td", md_front="tcp://md")
    feed._trader = Trader()
    response = feed.get_deals(count=100)

    assert response.get_status() is False and response.get_data() == []
    extra = response.get_extra_data()
    assert extra["query_complete"] is True
    assert extra["trade_snapshot_complete"] is False
    assert extra["records_truncated"] is True
    assert extra["trade_record_count"] == 101
    assert extra["returned_trade_record_count"] == 100
    assert extra["evidence_complete"] is False


def test_native_diagnostics_expose_only_matching_extension_hashes() -> None:
    diagnostics = get_ctp_native_diagnostics()
    paths = diagnostics["matching_extension_paths"]
    hashes = diagnostics["matching_extension_sha256"]
    assert diagnostics["package_dir"]
    assert diagnostics["native_loaded"] in {True, False}
    assert set(hashes) == set(paths)
    assert all(len(value) == 64 for value in hashes.values())
    assert diagnostics["runtime_source"] == "vendored_bt_api_py"
    if diagnostics["native_loaded"]:
        loaded_path = Path(diagnostics["loaded_module_path"])
        assert loaded_path.is_file()
        assert (
            diagnostics["loaded_module_sha256"]
            == hashlib.sha256(loaded_path.read_bytes()).hexdigest()
        )
        assert (
            diagnostics["native_module_sha256"][str(loaded_path)]
            == diagnostics["loaded_module_sha256"]
        )
    else:
        assert diagnostics["loaded_module_path"] == ""
        assert diagnostics["loaded_module_sha256"] == ""


def test_ctp_package_manifest_is_sorted_and_deterministic() -> None:
    import bt_api_ctp

    first = client_module.get_ctp_native_diagnostics()
    second = client_module.get_ctp_native_diagnostics()
    manifest = first["ctp_package_manifest"]
    package_root = Path(bt_api_ctp.__file__).resolve().parent
    expected_paths = sorted(
        path.relative_to(package_root).as_posix()
        for path in package_root.rglob("*.py")
        if path.is_file() and "__pycache__" not in path.relative_to(package_root).parts
    )

    assert manifest == second["ctp_package_manifest"]
    assert first["ctp_package_sha256"] == second["ctp_package_sha256"]
    assert [entry["path"] for entry in manifest] == expected_paths
    assert all(set(entry) == {"path", "sha256"} for entry in manifest)
    assert all(
        entry["sha256"] == hashlib.sha256((package_root / entry["path"]).read_bytes()).hexdigest()
        for entry in manifest
    )
    canonical = json.dumps(
        manifest,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    assert first["ctp_package_sha256"] == hashlib.sha256(canonical).hexdigest()


def test_ctp_package_identity_excludes_caches_and_detects_source_drift(
    tmp_path,
) -> None:
    package_root = tmp_path / "bt_api_ctp"
    subpackage = package_root / "feeds"
    cache = subpackage / "__pycache__"
    cache.mkdir(parents=True)
    (package_root / "__init__.py").write_text("VERSION = 1\n", encoding="utf-8")
    source = subpackage / "live.py"
    source.write_text("VALUE = 'first'\n", encoding="utf-8")
    (cache / "ignored.py").write_text("IGNORE = True\n", encoding="utf-8")
    (subpackage / "ignored.pyc").write_bytes(b"compiled")

    first_manifest, first_sha256 = client_module._ctp_python_package_identity(package_root)
    repeated_manifest, repeated_sha256 = client_module._ctp_python_package_identity(package_root)
    source.write_text("VALUE = 'second'\n", encoding="utf-8")
    changed_manifest, changed_sha256 = client_module._ctp_python_package_identity(package_root)

    assert first_manifest == repeated_manifest
    assert first_sha256 == repeated_sha256
    assert [entry["path"] for entry in first_manifest] == [
        "__init__.py",
        "feeds/live.py",
    ]
    assert changed_manifest[0] == first_manifest[0]
    assert changed_manifest[1]["sha256"] != first_manifest[1]["sha256"]
    assert changed_sha256 != first_sha256


def test_native_check_fails_closed_when_vendored_runtime_has_only_python_modules(
    monkeypatch,
) -> None:
    monkeypatch.setattr(client_module, "_CTP_RUNTIME_SOURCE", "vendored_bt_api_py")
    monkeypatch.setattr(
        client_module,
        "_selected_runtime_modules",
        lambda: {"bt_api_ctp.ctp": "/tmp/bt_api_ctp/ctp/__init__.py"},
    )
    monkeypatch.setattr(client_module, "_is_vendored_ctp_native_loaded", lambda: False)

    diagnostics = client_module.get_ctp_native_diagnostics()
    assert diagnostics["native_loaded"] is False
    assert diagnostics["native_module_paths"] == {}
    with pytest.raises(ImportError, match="no verified native extension"):
        client_module._check_native_module()


def test_submit_trader_user_login_uses_verified_bundled_shim(monkeypatch) -> None:
    calls = []

    class Api:
        def ReqUserLogin(self, _field, _request_id):
            raise AssertionError("verified Darwin arm64 login must use the shim")

    api = Api()
    field = object()

    def guarded_submit(received_api, received_field, received_request_id):
        calls.append((received_api, received_field, received_request_id))
        return 23

    monkeypatch.setattr(
        client_module,
        "_is_vendored_native_trader_api",
        lambda candidate: candidate is api,
    )
    monkeypatch.setattr(
        client_module._ctp_base,
        "_submit_public_trader_user_login",
        guarded_submit,
    )

    assert client_module._submit_trader_user_login(api, field, 17) == 23
    assert calls == [(api, field, 17)]


def test_submit_trader_user_login_fails_closed_when_shim_is_unverified(
    monkeypatch,
) -> None:
    class Api:
        def __init__(self) -> None:
            self.direct_calls = []

        def ReqUserLogin(self, field, request_id):
            self.direct_calls.append((field, request_id))
            return 0

    api = Api()
    field = object()
    monkeypatch.setattr(client_module, "_is_vendored_native_trader_api", lambda _api: True)

    def reject_login(*_args):
        raise client_module.CtpNativeAbiError("ctp_trader_login_abi_unverified")

    monkeypatch.setattr(
        client_module._ctp_base,
        "_submit_public_trader_user_login",
        reject_login,
    )

    with pytest.raises(
        client_module.CtpNativeAbiError,
        match="ctp_trader_login_abi_unverified",
    ):
        client_module._submit_trader_user_login(api, field, 19)

    assert api.direct_calls == []


def test_submit_trader_user_login_uses_mock_fallback(monkeypatch) -> None:
    class MockApi:
        def __init__(self) -> None:
            self.calls = []

        def ReqUserLogin(self, field, request_id):
            self.calls.append((field, request_id))
            return 29

    api = MockApi()
    field = object()
    monkeypatch.setattr(client_module, "_is_vendored_native_trader_api", lambda _api: False)
    monkeypatch.setattr(
        client_module._ctp_base,
        "_submit_public_trader_user_login",
        lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected ABI guard")),
    )

    assert client_module._submit_trader_user_login(api, field, 23) == 29
    assert api.calls == [(field, 23)]
