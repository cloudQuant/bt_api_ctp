"""Focused tests for the native CTP quote-v2 ServiceMarket adapter."""

from __future__ import annotations

import sys as _sys
import time
from pathlib import Path as _Path
from types import SimpleNamespace

import pytest
from bt_api_base.market_protocol import MarketSubscriptionKey

from bt_api_ctp import market_provider as market_provider_module
from bt_api_ctp.feeds import live_ctp_feed
from bt_api_ctp.feeds.live_ctp_feed import CtpMarketStream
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
    _stream_factory,
    _SyntheticMdClient,
)


def test_source_recovery_backoff_is_bounded_and_repeats_its_last_delay() -> None:
    delays = [market_provider_module._source_recovery_retry_delay(n) for n in range(1, 9)]
    assert delays == [1.0, 2.0, 5.0, 10.0, 30.0, 30.0, 30.0, 30.0]
    assert market_provider_module._source_recovery_retry_delay(10_000) == 30.0


def test_failed_recovery_attempts_are_retried_without_limit_and_logged_throttled(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        market_provider_module, "_SOURCE_RECOVERY_RETRY_DELAYS_SECONDS", (0.01, 0.02, 0.03)
    )
    caplog.set_level("WARNING", logger="bt_api_ctp.market_provider")
    provider, created, constructions, fail = _failing_construction_provider(monkeypatch)
    handle = provider.subscribe(_key(), generation="hub-generation-r1")
    fail[0] = True
    created[0].emit_disconnect()
    _drive_until(
        provider,
        lambda: provider._source_recovery is not None and provider._source_recovery.attempt >= 8,
    )
    assert provider.source_recovery_state(handle) == "recovering"
    retry_lines = [r.getMessage() for r in caplog.records if "recovery attempt" in r.getMessage()]
    # Within the interval only the first failed attempt is logged.
    assert retry_lines == [
        "CTP market source recovery attempt 1 failed in state reconnecting "
        "(reason=replacement_start_raised:OSError); retrying in 0.01 s "
        "(0 failed attempts not logged since the last line)"
    ]
    # Each replacement start waited for its delay; the last delay repeats.
    gaps = [later - earlier for earlier, later in zip(constructions[1:], constructions[2:])]
    assert len(gaps) >= 6
    assert gaps[0] >= 0.009 and gaps[1] >= 0.018
    assert all(0.027 <= gap < 0.5 for gap in gaps[2:6])

    # Once the interval passed, the next failure is logged with the count of
    # those not logged in between.
    monkeypatch.setattr(market_provider_module, "_SOURCE_RECOVERY_LOG_INTERVAL_SECONDS", 0.05)
    time.sleep(0.06)
    attempt = provider._source_recovery.attempt
    _drive_until(provider, lambda: provider._source_recovery.attempt > attempt)
    retry_lines = [r.getMessage() for r in caplog.records if "recovery attempt" in r.getMessage()]
    assert len(retry_lines) == 2
    assert "retrying in 0.03 s" in retry_lines[1]
    assert "(0 failed attempts" not in retry_lines[1]
    assert not any("stays closed" in r.getMessage() for r in caplog.records)
    assert provider.close() is True


def test_symbols_change_during_a_retry_wait_release_allowed_addition_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defined behavior while a lost source is being recovered (defect 25).

    Adding a symbol is refused (``CTP_MARKET_RECOVERY_IN_PROGRESS``; retry
    after the restart).  Releasing one is allowed whenever no native stop or
    start is in flight; the next attempt subscribes only the remaining set.
    """

    monkeypatch.setattr(market_provider_module, "_SOURCE_RECOVERY_RETRY_DELAYS_SECONDS", (0.05,))
    provider, created, _constructions, fail = _failing_construction_provider(
        monkeypatch,
        max_parked_symbols=0,  # the native unsubscribe path (no parking)
    )
    handle = provider.subscribe(_key(), generation="hub-generation-r1")
    second_handle = provider.subscribe(_instrument_key("IH2612"), generation="hub-generation-r1")
    fail[0] = True
    created[0].emit_disconnect()
    _drive_until(
        provider,
        lambda: (
            provider._source_recovery is not None
            and provider._source_recovery.state == "retry_wait"
        ),
    )
    with pytest.raises(CtpQuoteV2MarketProviderError) as refused:
        provider.subscribe(_instrument_key("IC2612"), generation="hub-generation-r1")
    assert refused.value.code == "CTP_MARKET_RECOVERY_IN_PROGRESS"
    assert provider.unsubscribe(second_handle) is True
    assert provider._known_handles[second_handle].active is False
    assert provider._source_recovery.symbols == frozenset({"IF2612"})

    fail[0] = False
    _drive_until(provider, lambda: provider.source_epoch_reset_required(handle) is True)
    new_client = created[-1]
    assert new_client is not created[0]
    assert new_client.subscribed == ["IF2612"]
    assert provider.acknowledge_source_epoch_reset(handle, epoch="hub-epoch-r2") is True
    assert provider._source_recovery is None
    _emit_synthetic_tick(new_client, "IF2612", 5)
    events = provider.poll(handle, limit=4)  # the readiness tick, then this one
    assert [event.data["last_price"] for event in events][-1] == 4_006.0
    assert {event.data["provider_connection_generation"] for event in events} == {
        provider._known_handles[handle].source_scope.connection_generation
    }
    assert provider.close() is True


def test_a_final_refusal_racing_the_connecting_check_stays_final(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A final refusal is a contract violation even when it lands mid-check.

    The replacement's refusal sets ``fail_closed`` and ``ERROR`` together; the
    provider must read them together, never as a lost replacement to retry.
    """

    _SyntheticMdClient.instances.clear()
    _SyntheticMdClient.authenticate = True
    created: list[_SyntheticMdClient] = []

    def make_client(*args: object) -> _SyntheticMdClient:
        client = _SyntheticMdClient(*args)
        if created:  # the replacement logs in but is not ready yet
            client.emit_startup_acks = False
            client.emit_startup_readiness_tick = False
        created.append(client)
        return client

    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", make_client)
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=1.0,
    )
    handle = provider.subscribe(_key(), generation="hub-generation-r1")
    created[0].emit_disconnect()
    _drive_until(
        provider,
        lambda: (
            provider._source_recovery is not None
            and provider._source_recovery.state == "connecting"
        ),
    )
    stream = provider._known_handles[handle].stream

    def refused_during_the_check(checked: CtpMarketStream) -> None:
        checked._on_error(
            SimpleNamespace(), client=checked._md_client, client_token=checked._md_client_token
        )
        return None

    monkeypatch.setattr(provider, "_current_source_scope", refused_during_the_check)
    provider.maintain()
    monkeypatch.undo()
    assert provider._source_recovery.state == "failed"
    assert provider.source_recovery_state(handle) == "failed"
    assert stream.quote_v2_service_fail_closed is True
    assert len(created) == 2
    assert provider.close() is True


def test_retained_released_handles_do_not_retain_stopped_streams_or_queues(monkeypatch):
    import gc
    import weakref

    _SyntheticMdClient.instances.clear()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)
    provider = CtpQuoteV2MarketProvider(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=1.0,
    )
    handles = []
    resources = []
    for _ in range(3):
        handle = provider.subscribe(_key(), generation="hub-generation-gc")
        handles.append(handle)
        resources.append(
            (
                weakref.ref(provider._known_handles[handle].stream),
                weakref.ref(provider._known_handles[handle].queue),
            )
        )
        assert provider.unsubscribe(handle) is True
        assert provider.unsubscribe(handle) is True
    # The fake class records every native client; remove that test-only owner
    # before checking collection while the public handles stay reachable.
    _SyntheticMdClient.instances.clear()
    gc.collect()
    assert all(stream_ref() is None and queue_ref() is None for stream_ref, queue_ref in resources)
    assert all(provider.unsubscribe(handle) is True for handle in handles)


def _shared_pair(monkeypatch: pytest.MonkeyPatch, **provider_options: object):
    _SyntheticMdClient.instances.clear()
    _SyntheticMdClient.authenticate = True
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)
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
        **provider_options,
    )
    first = provider.subscribe(_key(), generation="hub-generation-a")
    (client,) = _SyntheticMdClient.instances
    client.next_request_id = 1
    second = provider.subscribe(_instrument_key("IH2612"), generation="hub-generation-b")
    return provider, client, streams, first, second


def test_a_released_symbol_is_parked_and_served_again_on_the_same_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One consumer leaves and comes back while another keeps the session alive.

    SimNow 2026-11-10: strategy B (rb2701) was killed and restarted while
    another strategy held SA701. Its second subscribe was refused
    (``CTP_MARKET_FRESH_STREAM_REQUIRED``) because the first release had
    natively unsubscribed the symbol. A released symbol now keeps its native
    subscription until the shared session stops.
    """
    provider, client, streams, first, second = _shared_pair(monkeypatch)
    stream = streams[0]
    provider.poll(first, limit=8)
    subscribed_before = tuple(client.subscribed)

    assert provider.unsubscribe(first) is True
    assert client.unsubscribed == [] and client.stop_calls == 0 and client.native_stop_requests == 0
    assert stream._retired_quote_v2_subscriptions == {}
    assert set(stream._quote_v2_subscription_metadata) == {"IF2612", "IH2612"}
    assert provider.diagnostics["parked_symbols"] == 1
    assert provider.diagnostics["active_handles"] == 1
    assert provider._known_handles[first].active is False
    assert provider.poll(first, limit=8) == ()

    # While parked, the symbol's ticks reach nobody; the other consumer is untouched.
    _emit_synthetic_tick(client, "IF2612", 1)
    _emit_synthetic_tick(client, "IH2612", 2)
    (other,) = provider.poll(second, limit=8)
    assert other.data["instrument"]["native_symbol"] == "IH2612"

    again = provider.subscribe(_key(), generation="hub-generation-a2")
    assert again is not first and len(streams) == 1
    assert tuple(client.subscribed) == subscribed_before  # no native request
    assert provider.diagnostics["parked_symbols"] == 0
    assert provider.diagnostics["active_handles"] == 2
    assert (
        provider._known_handles[again].source_scope is provider._known_handles[second].source_scope
    )
    assert provider.poll(again, limit=8) == ()  # nothing from the parked interval

    _emit_synthetic_tick(client, "IF2612", 3)
    (event,) = provider.poll(again, limit=8)
    assert event.data["instrument"]["native_symbol"] == "IF2612"
    assert event.data["last_price"] == 4_004.0
    assert (
        provider.describe_source(
            again,
            key=_key(),
            generation=again.generation,
            stream_id=_key().stream_id,
            epoch="hub-epoch-a2",
        )
        is not None
    )
    assert provider.close() is True


def test_parked_symbols_do_not_keep_the_session_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, client, streams, first, second = _shared_pair(monkeypatch)
    assert provider.unsubscribe(first) is True
    assert (
        provider.diagnostics["parked_symbols"] == 1
        and client.stop_calls == 0
        and client.native_stop_requests == 0
    )
    # The last consumed symbol goes: the session stops and nothing stays parked.
    assert provider.unsubscribe(second) is True
    assert client.stop_calls == 0
    assert client.native_stop_requests == 1 and client.unsubscribed == []
    assert provider.diagnostics["active_sessions"] == 0
    assert provider.diagnostics["parked_symbols"] == 0
    # The next subscribe of either symbol starts a fresh session.
    fresh = provider.subscribe(_key(), generation="hub-generation-a3")
    assert len(streams) == 2 and provider._known_handles[fresh].stream is streams[1]
    assert provider.close() is True


def test_parking_is_bounded_and_falls_back_to_the_native_unsubscribe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, client, streams, first, second = _shared_pair(monkeypatch, max_parked_symbols=1)
    client.next_request_id = 1
    third = provider.subscribe(_instrument_key("IC2612"), generation="hub-generation-c")
    assert provider.unsubscribe(first) is True  # parked
    assert client.unsubscribed == [] and provider.diagnostics["parked_symbols"] == 1
    assert provider.unsubscribe(second) is True  # no room: natively unsubscribed and retired
    assert client.unsubscribed == ["IH2612"]
    assert streams[0]._retired_quote_v2_subscriptions == {"IH2612": 1}
    assert provider.diagnostics["parked_symbols"] == 1
    with pytest.raises(CtpQuoteV2MarketProviderError) as refused:
        provider.subscribe(_instrument_key("IH2612"), generation="hub-generation-b2")
    assert refused.value.code == "CTP_MARKET_FRESH_STREAM_REQUIRED"
    # The parked one is still available, and a new symbol still joins.
    assert provider.subscribe(_key(), generation="hub-generation-a2") is not None
    assert provider._known_handles[third].active is True
    assert provider.close() is True

    with pytest.raises(CtpQuoteV2MarketProviderError) as invalid:
        CtpQuoteV2MarketProvider(
            stream_factory=_stream_factory,
            source_ref=_SOURCE_REF,
            entitlement_ref=_ENTITLEMENT_REF,
            max_parked_symbols=-1,
        )
    assert invalid.value.code == "INVALID_CTP_MARKET_PROVIDER_CONFIG"


def test_a_new_symbol_joins_a_session_that_carries_a_parked_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, client, streams, first, second = _shared_pair(monkeypatch)
    assert provider.unsubscribe(first) is True
    client.next_request_id = 1
    third = provider.subscribe(_instrument_key("IC2612"), generation="hub-generation-c")
    assert client.subscribed == ["IF2612", "IH2612", "IC2612"]
    assert streams[0].quote_v2_service_fail_closed is False
    assert provider.diagnostics["parked_symbols"] == 1
    _emit_synthetic_tick(client, "IC2612", 4)
    (event,) = provider.poll(third, limit=8)
    assert event.data["instrument"]["native_symbol"] == "IC2612"
    assert provider.close() is True


def test_a_parked_symbol_survives_a_source_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """The replacement session subscribes parked symbols too, so one can return."""
    monkeypatch.setattr(market_provider_module, "_SOURCE_RECOVERY_RETRY_DELAYS_SECONDS", (0.05,))
    provider, created, _constructions, fail = _failing_construction_provider(monkeypatch)
    handle = provider.subscribe(_key(), generation="hub-generation-r1")
    second_handle = provider.subscribe(_instrument_key("IH2612"), generation="hub-generation-r1")
    third_handle = provider.subscribe(_instrument_key("IC2612"), generation="hub-generation-r1")
    assert provider.unsubscribe(third_handle) is True  # parked before the loss
    fail[0] = True
    created[0].emit_disconnect()
    _drive_until(
        provider,
        lambda: (
            provider._source_recovery is not None
            and provider._source_recovery.state == "retry_wait"
        ),
    )
    assert provider._source_recovery.symbols == frozenset({"IF2612", "IH2612", "IC2612"})
    # Released during the recovery: parked as well, still part of the session.
    assert provider.unsubscribe(second_handle) is True
    assert provider._known_handles[second_handle].active is False
    assert provider._source_recovery.symbols == frozenset({"IF2612", "IH2612", "IC2612"})
    assert provider.diagnostics["parked_symbols"] == 2

    fail[0] = False
    _drive_until(provider, lambda: provider.source_epoch_reset_required(handle) is True)
    new_client = created[-1]
    assert new_client is not created[0]
    assert sorted(new_client.subscribed) == ["IC2612", "IF2612", "IH2612"]
    assert provider.acknowledge_source_epoch_reset(handle, epoch="hub-epoch-r2") is True
    assert provider._source_recovery is None

    back = provider.subscribe(_instrument_key("IH2612"), generation="hub-generation-r2")
    assert sorted(new_client.subscribed) == ["IC2612", "IF2612", "IH2612"]
    _emit_synthetic_tick(new_client, "IH2612", 6)
    (event,) = provider.poll(back, limit=4)
    assert event.data["instrument"]["native_symbol"] == "IH2612"
    assert event.data["provider_connection_generation"] == (
        provider._known_handles[handle].source_scope.connection_generation
    )
    assert provider.diagnostics["parked_symbols"] == 1
    assert provider.close() is True


def test_a_parked_symbol_is_resumed_only_as_the_same_acknowledged_subscription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, client, streams, first, second = _shared_pair(monkeypatch)
    stream = streams[0]
    assert provider.unsubscribe(first) is True
    subscribed_before = tuple(client.subscribed)

    # Not acknowledged by the venue right now: refused, nothing changes.
    monkeypatch.setattr(stream, "is_quote_v2_service_symbol_ready", lambda symbol: False)
    with pytest.raises(CtpQuoteV2MarketProviderError) as refused:
        provider.subscribe(_key(), generation="hub-generation-a2")
    assert refused.value.code == "CTP_MARKET_SUBSCRIBE_UNACKNOWLEDGED"
    assert provider.diagnostics["parked_symbols"] == 1
    assert provider.diagnostics["active_handles"] == 1
    monkeypatch.undo()
    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", _SyntheticMdClient)

    # Another native topic under the same symbol is not the parked subscription.
    parked_topic = dict(provider._parked_symbols["IF2612"])
    provider._parked_symbols["IF2612"] = {**parked_topic, "asset_type": "option"}
    with pytest.raises(CtpQuoteV2MarketProviderError) as refused:
        provider.subscribe(_key(), generation="hub-generation-a2")
    assert refused.value.code == "CTP_MARKET_FRESH_STREAM_REQUIRED"
    assert provider.diagnostics["parked_symbols"] == 1
    assert stream.quote_v2_service_fail_closed is False
    provider._parked_symbols["IF2612"] = parked_topic

    # The native set no longer matches consumed + parked: the session fails closed.
    stream._quote_v2_subscription_metadata.pop("IF2612")
    with pytest.raises(CtpQuoteV2MarketProviderError) as refused:
        provider.subscribe(_key(), generation="hub-generation-a2")
    assert refused.value.code == "CTP_MARKET_SUBSCRIBE_FAILED"
    assert stream.quote_v2_service_fail_closed is True
    assert tuple(client.subscribed) == subscribed_before
    assert provider._known_handles[second].active is True


def test_a_typed_subscribe_refusal_declares_that_no_handle_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Gateway bridge drops a refused acquisition only on this declaration."""
    provider, client, streams, first, second = _shared_pair(monkeypatch, max_parked_symbols=0)
    assert provider.unsubscribe(first) is True  # natively unsubscribed and retired
    handles_before = dict(provider._active_handles)
    for attempt in (
        lambda: provider.subscribe(_key(), generation="hub-generation-a2"),  # retired symbol
        lambda: provider.subscribe(_instrument_key("IH2612"), generation="again"),  # already held
        lambda: provider.subscribe(_key(), generation=" "),  # invalid request
    ):
        with pytest.raises(CtpQuoteV2MarketProviderError) as refused:
            attempt()
        assert refused.value.subscription_refused is True
        assert provider._active_handles == handles_before
    assert [refused.value.code] == ["INVALID_CTP_MARKET_KEY"]

    # The declaration belongs to subscribe only.
    with pytest.raises(CtpQuoteV2MarketProviderError) as other:
        provider.poll(second, limit=0)
    assert getattr(other.value, "subscription_refused", None) is None
    assert provider.close() is True
