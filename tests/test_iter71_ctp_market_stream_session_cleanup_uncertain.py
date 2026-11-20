"""CTP direct-session cleanup uncertainty, using synthetic providers only."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from bt_api_base.market_protocol import MarketInstrumentKey
from bt_api_base.market_stream_protocol import MarketStreamRequest
from bt_api_base.market_stream_provider_protocol import MarketStreamProviderContractError

from bt_api_ctp.market_stream_provider import CtpDirectMarketStreamSession


class _SyntheticProvider:
    def __init__(self, *, close_results=(), unsubscribe_results=()):
        self.close_results = list(close_results)
        self.unsubscribe_results = list(unsubscribe_results)
        self.close_calls = 0
        self.unsubscribe_handles = []
        self.side_effect_count = 0
        self.native_session_open = True
        self.native_unsubscribed = []

    def close(self):
        self.close_calls += 1
        self.side_effect_count += 1
        self.native_session_open = False
        result = self.close_results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    def unsubscribe(self, handle):
        self.unsubscribe_handles.append(handle)
        self.side_effect_count += 1
        self.native_unsubscribed.append(handle)
        result = self.unsubscribe_results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def _session(provider, channels=None):
    instrument = MarketInstrumentKey(
        provider="ctp",
        venue="CFFEX",
        environment="simnow",
        product_type="future",
        instrument_id="IF2612",
        native_symbol="IF2612",
    )
    session = object.__new__(CtpDirectMarketStreamSession)
    session._route = SimpleNamespace(instrument=instrument)
    session._owner_thread = threading.get_ident()
    session._provider = provider
    session._channels = {} if channels is None else channels
    session._generation = "synthetic-generation"
    session._epoch = "synthetic-epoch"
    session._closed = False
    session._cleanup_uncertain = False
    return session


def _assert_normal_operations_blocked(session, binding):
    request = MarketStreamRequest(
        exchange_name="CTP___FUTURE", instrument=session._route.instrument
    )
    with pytest.raises(MarketStreamProviderContractError):
        session.subscribe(request)
    with pytest.raises(MarketStreamProviderContractError):
        session.poll(timeout_ms=0, max_events=1)
    with pytest.raises(MarketStreamProviderContractError):
        session.resync(binding, acknowledge_data_loss=True)
    assert session.unsubscribe(binding) is False
    assert session.close() is False


def test_close_false_retains_local_references_without_repeating_provider_call():
    provider = _SyntheticProvider(close_results=(False, True))
    token = object()
    channel = SimpleNamespace(handle=object())
    channels = {token: channel}
    session = _session(provider, channels)

    assert session.close() is False
    assert session._closed is True
    assert session._cleanup_uncertain is True
    assert session._provider is provider
    assert session._channels is channels
    assert session._channels[token] is channel
    assert provider.close_calls == 1
    assert provider.side_effect_count == 1
    assert provider.native_session_open is False

    # The provider may have partially changed its state before False.  The
    # session keeps custody references but never submits the operation again.
    binding = SimpleNamespace(token=token)
    _assert_normal_operations_blocked(session, binding)
    assert provider.close_calls == 1
    assert provider.side_effect_count == 1
    assert provider.native_session_open is False
    assert provider.close_results == [True]


def test_close_exception_retains_local_references_and_propagates_without_retry():
    provider = _SyntheticProvider(
        close_results=(RuntimeError("synthetic stop failure"), True)
    )
    token = object()
    channel = SimpleNamespace(handle=object())
    channels = {token: channel}
    session = _session(provider, channels)

    with pytest.raises(RuntimeError, match="synthetic stop failure"):
        session.close()

    assert session._closed is True
    assert session._cleanup_uncertain is True
    assert session._provider is provider
    assert session._channels is channels
    assert session._channels[token] is channel
    assert provider.close_calls == 1
    assert provider.side_effect_count == 1
    assert provider.native_session_open is False

    _assert_normal_operations_blocked(session, SimpleNamespace(token=token))
    assert provider.close_calls == 1
    assert provider.side_effect_count == 1
    assert provider.close_results == [True]


def test_confirmed_close_releases_local_references_and_repeat_is_local_only():
    provider = _SyntheticProvider(close_results=(True,))
    token = object()
    channel = SimpleNamespace(handle=object())
    channels = {token: channel}
    session = _session(provider, channels)

    assert session.close() is True
    assert session._provider is None
    assert session._channels is channels
    assert session._channels == {}
    assert provider.close_calls == 1

    assert session.close() is True
    assert provider.close_calls == 1


def test_unsubscribe_false_retains_channel_and_quarantines_session():
    provider = _SyntheticProvider(unsubscribe_results=(False, True))
    token = object()
    handle = object()
    binding = SimpleNamespace(token=token)
    channel = SimpleNamespace(handle=handle)
    channels = {token: channel}
    session = _session(provider, channels)

    assert session.unsubscribe(binding) is False
    assert session._closed is True
    assert session._cleanup_uncertain is True
    assert session._provider is provider
    assert session._channels is channels
    assert session._channels[token] is channel
    assert provider.unsubscribe_handles == [handle]
    assert provider.side_effect_count == 1
    assert provider.native_unsubscribed == [handle]

    _assert_normal_operations_blocked(session, binding)
    assert provider.unsubscribe_handles == [handle]
    assert provider.side_effect_count == 1
    assert provider.native_unsubscribed == [handle]
    assert provider.unsubscribe_results == [True]
    assert provider.close_calls == 0


def test_unsubscribe_exception_retains_channel_and_propagates_without_retry():
    provider = _SyntheticProvider(
        unsubscribe_results=(RuntimeError("synthetic unsubscribe failure"), True)
    )
    token = object()
    handle = object()
    binding = SimpleNamespace(token=token)
    channel = SimpleNamespace(handle=handle)
    channels = {token: channel}
    session = _session(provider, channels)

    with pytest.raises(RuntimeError, match="synthetic unsubscribe failure"):
        session.unsubscribe(binding)

    assert session._closed is True
    assert session._cleanup_uncertain is True
    assert session._provider is provider
    assert session._channels is channels
    assert session._channels[token] is channel
    assert provider.unsubscribe_handles == [handle]
    assert provider.side_effect_count == 1
    assert provider.native_unsubscribed == [handle]

    _assert_normal_operations_blocked(session, binding)
    assert provider.unsubscribe_handles == [handle]
    assert provider.side_effect_count == 1
    assert provider.native_unsubscribed == [handle]
    assert provider.unsubscribe_results == [True]
    assert provider.close_calls == 0


def test_close_from_non_owner_thread_does_not_touch_provider_or_retained_state():
    provider = _SyntheticProvider(close_results=(True,))
    token = object()
    channel = SimpleNamespace(handle=object())
    channels = {token: channel}
    session = _session(provider, channels)
    errors = []

    def close_from_other_thread():
        try:
            session.close()
        except Exception as exc:  # captured for the parent test thread
            errors.append(exc)

    thread = threading.Thread(target=close_from_other_thread)
    thread.start()
    thread.join(timeout=2)

    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], MarketStreamProviderContractError)
    assert provider.close_calls == 0
    assert session._closed is False
    assert session._cleanup_uncertain is False
    assert session._provider is provider
    assert session._channels is channels
    assert session._channels[token] is channel


def test_concurrent_close_cannot_enter_while_owner_thread_stop_is_in_flight():
    entered = threading.Event()
    release = threading.Event()
    holder = {}
    results = []

    class _BlockingProvider(_SyntheticProvider):
        def close(self):
            self.close_calls += 1
            entered.set()
            assert release.wait(timeout=2)
            return True

    provider = _BlockingProvider()
    token = object()
    channel = SimpleNamespace(handle=object())
    channels = {token: channel}

    def owner_thread_close():
        session = _session(provider, channels)
        holder["session"] = session
        results.append(session.close())

    thread = threading.Thread(target=owner_thread_close)
    thread.start()
    try:
        assert entered.wait(timeout=2)
        session = holder["session"]
        assert session._provider is provider
        assert session._channels[token] is channel
        with pytest.raises(MarketStreamProviderContractError):
            session.close()
        assert provider.close_calls == 1
        assert session._provider is provider
        assert session._channels[token] is channel
    finally:
        release.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert results == [True]
    assert session._provider is None
    assert session._channels == {}


def test_provider_close_reentry_from_owner_thread_does_not_repeat_provider_call():
    inner_results = []
    holder = {}

    class _ReentrantProvider(_SyntheticProvider):
        def close(self):
            self.close_calls += 1
            self.side_effect_count += 1
            inner_results.append(holder["session"].close())
            self.native_session_open = False
            return True

    provider = _ReentrantProvider()
    token = object()
    channels = {token: SimpleNamespace(handle=object())}
    session = _session(provider, channels)
    holder["session"] = session

    assert session.close() is True
    assert inner_results == [False]
    assert provider.close_calls == 1
    assert provider.side_effect_count == 1
    assert session._provider is None
    assert session._channels == {}


def test_provider_unsubscribe_reentry_from_owner_thread_is_fenced():
    inner_results = []
    holder = {}
    token = object()
    handle = object()
    binding = SimpleNamespace(token=token)

    class _ReentrantProvider(_SyntheticProvider):
        def unsubscribe(self, found_handle):
            self.unsubscribe_handles.append(found_handle)
            self.side_effect_count += 1
            self.native_unsubscribed.append(found_handle)
            inner_results.append(holder["session"].unsubscribe(binding))
            return True

    provider = _ReentrantProvider()
    channel = SimpleNamespace(handle=handle)
    channels = {token: channel}
    session = _session(provider, channels)
    holder["session"] = session

    assert session.unsubscribe(binding) is True
    assert inner_results == [False]
    assert provider.unsubscribe_handles == [handle]
    assert provider.side_effect_count == 1
    assert provider.native_unsubscribed == [handle]
    assert token not in session._channels
    assert session._closed is False
    assert session._cleanup_uncertain is False


def test_close_keyboard_interrupt_retains_state_and_is_never_replayed():
    provider = _SyntheticProvider(close_results=(KeyboardInterrupt(), True))
    token = object()
    channel = SimpleNamespace(handle=object())
    channels = {token: channel}
    session = _session(provider, channels)

    with pytest.raises(KeyboardInterrupt):
        session.close()

    assert session._closed is True
    assert session._cleanup_uncertain is True
    assert session._provider is provider
    assert session._channels[token] is channel
    assert provider.close_calls == 1
    assert provider.side_effect_count == 1

    _assert_normal_operations_blocked(session, SimpleNamespace(token=token))
    assert provider.close_calls == 1
    assert provider.side_effect_count == 1
    assert provider.close_results == [True]


def test_unsubscribe_keyboard_interrupt_retains_state_and_is_never_replayed():
    provider = _SyntheticProvider(
        unsubscribe_results=(KeyboardInterrupt(), True)
    )
    token = object()
    handle = object()
    binding = SimpleNamespace(token=token)
    channel = SimpleNamespace(handle=handle)
    channels = {token: channel}
    session = _session(provider, channels)

    with pytest.raises(KeyboardInterrupt):
        session.unsubscribe(binding)

    assert session._closed is True
    assert session._cleanup_uncertain is True
    assert session._provider is provider
    assert session._channels[token] is channel
    assert provider.unsubscribe_handles == [handle]
    assert provider.side_effect_count == 1

    _assert_normal_operations_blocked(session, binding)
    assert provider.unsubscribe_handles == [handle]
    assert provider.side_effect_count == 1
    assert provider.unsubscribe_results == [True]
