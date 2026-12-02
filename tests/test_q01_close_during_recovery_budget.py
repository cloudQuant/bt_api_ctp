"""CTP-Q01-04 acceptance: close() during a source recovery must not block the owner.

Review evidence: with no stop worker running, ``close()`` called the old
client's ``stop_and_wait(timeout=stop_timeout_seconds)`` synchronously on the
Gateway owner thread; a 30 ms budget with a client that blocked for 150 ms
kept the owner for ~195 ms.

Contract (Q01-04): reuse the controlled stop worker for that case as well.
``close()`` returns "not closed" within its budget while the stop is still
unconfirmed, keeps the exact old client and generation bound to the recovery,
and completes on a later ``close()`` once the worker has a valid receipt.
"""

from __future__ import annotations

import threading
import time

from test_iter73_ctp_disconnect_nonblocking_and_recovery_close import (
    _complete_receipt,
    _incomplete_receipt,
)
from test_market_provider import (
    _ENTITLEMENT_REF,
    _SOURCE_REF,
    _key,
    _stream_factory,
    _SyntheticMdClient,
)

from bt_api_ctp.feeds import live_ctp_feed
from bt_api_ctp.market_provider import CtpQuoteV2MarketProvider


class _BlockingStopClient(_SyntheticMdClient):
    """Stop that blocks for ``block_seconds`` on the first call, then answers.

    Models a vendor ``stop_and_wait`` that enters native code and does not
    return within the owner's budget.
    """

    block_seconds = 0.15
    entered = threading.Event()
    release = threading.Event()

    def stop_and_wait(self, *, timeout: float):
        self.stop_wait_calls += 1
        if not self.native_stop_requested:
            # Like the real MdClient, only the first call performs the native
            # stop; later calls are zero-time observations of the same session.
            self.native_stop_requested = True
            self.native_stop_requests += 1
        self.entered.set()
        # Block until released (the test releases after measuring the owner's
        # return), or until the block window elapses, whichever comes first.
        self.release.wait(timeout=self.block_seconds)
        if self.stop_receipts:
            return self.stop_receipts.pop(0)
        return _complete_receipt(self.connection_generation)


def _provider(**overrides) -> CtpQuoteV2MarketProvider:
    params = dict(
        stream_factory=_stream_factory,
        source_ref=_SOURCE_REF,
        entitlement_ref=_ENTITLEMENT_REF,
        connect_timeout_seconds=1.0,
    )
    params.update(overrides)
    return CtpQuoteV2MarketProvider(**params)


def _settle_wrapper_thread(provider) -> None:
    """Let the synthetic stream's wrapper thread exit before a close() that is
    expected to succeed: ``_stop_stream`` joins that thread with the same
    stop budget and correctly refuses to report a close while it is alive."""
    thread = getattr(provider._stream, "_thread", None)
    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)


def _begin_recovery(monkeypatch, created, **overrides):
    """Start a recovery whose old client blocks in ``stop_and_wait``.

    ``stop_timeout_seconds`` defaults to 30 ms to prove the owner returns
    before the client's 150 ms block; tests that expect a *successful* close
    pass a larger budget because ``_stop_stream`` joins the stream's wrapper
    thread with the same budget.
    """
    overrides.setdefault("stop_timeout_seconds", 0.03)
    _BlockingStopClient.entered.clear()
    _BlockingStopClient.release.clear()
    _SyntheticMdClient.instances.clear()

    def make_client(*args):
        client = _BlockingStopClient(*args)
        created.append(client)
        return client

    monkeypatch.setattr(live_ctp_feed.ctp_client, "MdClient", make_client)
    provider = _provider(**overrides)
    handle = provider.subscribe(_key(), generation="hub-g1")
    old_client = created[-1]
    old_client.emit_disconnect()
    provider._begin_source_recovery(provider._stream)
    recovery = provider._source_recovery
    assert recovery is not None and recovery.state == "stopping"
    assert recovery.stop_worker is None
    return provider, handle, old_client, recovery


def test_close_without_worker_returns_within_budget_and_keeps_the_old_client(monkeypatch):
    created: list[_BlockingStopClient] = []
    provider, _handle, old_client, recovery = _begin_recovery(monkeypatch, created)
    try:
        started = time.monotonic()
        closed = provider.close()
        elapsed = time.monotonic() - started
        # The owner returned "not closed" well before the client's 150 ms block;
        # the stop itself ran (or is running) on the worker, not on the owner.
        assert closed is False
        assert elapsed < 0.10, f"close() blocked the owner for {elapsed:.3f}s"
        assert old_client.entered.wait(timeout=1.0) is True
        # Custody is retained: same client, same stream, a worker now owns the stop.
        assert recovery.old_client is old_client
        assert recovery.stream is provider._stream
        assert recovery.stop_worker is not None
        assert provider._native_client is old_client or provider._stream._md_client is old_client
    finally:
        _BlockingStopClient.release.set()
        recovery.stop_done.wait(timeout=2.0)


def test_second_close_after_worker_confirmation_succeeds(monkeypatch):
    created: list[_BlockingStopClient] = []
    provider, _handle, old_client, recovery = _begin_recovery(
        monkeypatch, created, stop_timeout_seconds=1.0
    )
    try:
        started = time.monotonic()
        assert provider.close() is False
        # Even with a 1 s budget the owner does not wait for the blocking stop.
        assert time.monotonic() - started < 0.10
        assert old_client.entered.wait(timeout=1.0) is True
    finally:
        _BlockingStopClient.release.set()
    assert recovery.stop_done.wait(timeout=2.0) is True
    assert recovery.stop_receipt.complete is True
    _settle_wrapper_thread(provider)
    assert provider.close() is True
    # Exactly one native stop was requested on the old client.
    assert old_client.native_stop_requests == 1
    assert len(created) == 1


def test_close_while_worker_inflight_returns_false_without_touching_the_client(monkeypatch):
    created: list[_BlockingStopClient] = []
    provider, _handle, old_client, recovery = _begin_recovery(monkeypatch, created)
    try:
        assert provider.close() is False
        assert old_client.entered.wait(timeout=1.0) is True
        calls_after_first = old_client.stop_wait_calls
        # A second close while the worker is still blocked must not call the
        # client again from the owner thread.
        started = time.monotonic()
        assert provider.close() is False
        assert time.monotonic() - started < 0.10
        assert old_client.stop_wait_calls == calls_after_first
        assert recovery.stop_worker is not None and recovery.stop_worker.is_alive()
    finally:
        _BlockingStopClient.release.set()
        recovery.stop_done.wait(timeout=2.0)


def test_incomplete_receipt_from_worker_keeps_close_false(monkeypatch):
    created: list[_BlockingStopClient] = []
    provider, _handle, old_client, recovery = _begin_recovery(
        monkeypatch, created, stop_timeout_seconds=0.05
    )
    gen = old_client.connection_generation
    old_client.stop_receipts.extend([_incomplete_receipt(gen)] * 50)
    try:
        assert provider.close() is False
        assert old_client.entered.wait(timeout=1.0) is True
    finally:
        _BlockingStopClient.release.set()
    # The worker observed only incomplete receipts within its budget.
    assert recovery.stop_done.wait(timeout=3.0) is True
    assert recovery.stop_timed_out is True
    assert provider.close() is False
    # No native stop was replayed by the owner; the worker made every call.
    assert old_client.native_stop_requests == 1


def test_worker_only_ever_observes_the_same_old_client(monkeypatch):
    created: list[_BlockingStopClient] = []
    provider, _handle, old_client, recovery = _begin_recovery(monkeypatch, created)
    try:
        assert provider.close() is False
        assert old_client.entered.wait(timeout=1.0) is True
    finally:
        _BlockingStopClient.release.set()
    assert recovery.stop_done.wait(timeout=2.0) is True
    # The worker's receipt is bound to the exact old client and generation.
    assert recovery.stop_receipt.connection_generation == old_client.connection_generation
    assert recovery.old_client is old_client
    assert len(created) == 1  # no replacement client was started by close()
