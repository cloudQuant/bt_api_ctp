"""CTP-Q01-01 acceptance: UTC validation on the three account-session entries.

``store_account_session`` had three call sites of an undefined
``_require_utc`` (restored in c9e0b96).  These tests verify the behaviour at
each entry -- valid UTC, naive datetime, non-UTC offset, wrong type and an
elapsed deadline -- and that every rejection happens *before* any session
read or native call, so a read-only verification can never turn into a write.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta, timezone

import pytest
from bt_api_base.account_session_protocol import (
    AccountPreflightRequest,
    AccountPreflightSnapshot,
    SettlementConfirmationReceipt,
    SettlementConfirmationRequest,
)

from bt_api_ctp.ctp.client import TraderClient
from bt_api_ctp.store_account_session import (
    CtpSettlementConfirmationService,
    CtpStoreAccountSessionService,
    _require_utc,
)

CST = timezone(timedelta(hours=8))
NAIVE = datetime(2026, 12, 2, 9, 30, 0)


class _CountingClient:
    """Wraps a canonical TraderClient and counts every attribute read that
    could reach native code."""

    def __init__(self, client: TraderClient) -> None:
        self._client = client
        self.reads: list[str] = []

    def __getattr__(self, name: str):
        self.reads.append(name)
        return getattr(self._client, name)


@pytest.fixture
def client() -> TraderClient:
    return TraderClient("tcp://test", "9999", "account", "secret")


@pytest.fixture
def session(client) -> CtpStoreAccountSessionService:
    return CtpStoreAccountSessionService(client, exchange_name="CTP___FUTURE", environment="simnow")


def _snapshot_ready_false():
    request = AccountPreflightRequest(
        exchange_name="CTP___FUTURE",
        symbol="rb2510",
        operation="submit",
        deadline=datetime.now(UTC),
    )
    return AccountPreflightSnapshot(
        request=request,
        source_ref=None,
        generation=None,
        observed_at=None,
        ready=False,
        available=False,
        blockers=("x",),
    )


def _receipt():
    request = SettlementConfirmationRequest(
        exchange_name="CTP___FUTURE",
        business_day="20261202",
        expected_generation="g",
        deadline=datetime.now(UTC),
    )
    return SettlementConfirmationReceipt(
        request=request, disposition="accepted", observed_at=datetime.now(UTC), receipt_ref="r1"
    )


# ---------------------------------------------------------------- _require_utc


@pytest.mark.parametrize(
    "value, exc",
    [
        (datetime.now(UTC), None),
        (datetime(2026, 12, 2, 1, tzinfo=timezone(timedelta(0))), None),
        (NAIVE, ValueError),
        (datetime.now(CST), ValueError),
        ("2026-12-02T09:30:00+00:00", TypeError),
        (None, TypeError),
        (1701504600.0, TypeError),
    ],
)
def test_require_utc_contract(value, exc):
    if exc is None:
        _require_utc(value, "now")
    else:
        with pytest.raises(exc, match="now must be"):
            _require_utc(value, "now")


# ------------------------------------------------------ verify_settlement(deadline)


def test_verify_settlement_rejects_bad_deadline_before_any_read(session):
    for bad in (NAIVE, datetime.now(CST), "soon", None):
        with pytest.raises((TypeError, ValueError)):
            session.verify_settlement(deadline=bad)
    # Rejected before reading session state or touching the client.
    assert session._query_binding is None
    assert session._query_service is None


def test_verify_settlement_elapsed_deadline_is_unavailable_without_native_call(
    session, client, monkeypatch
):
    native_calls: list[str] = []
    monkeypatch.setattr(
        type(client),
        "verify_settlement_confirmation",
        lambda self, *, timeout: (
            native_calls.append(timeout)
            or (_ for _ in ()).throw(AssertionError("native readback must not run"))
        ),
    )
    past = datetime.now(UTC) - timedelta(seconds=1)
    receipt = session.verify_settlement(deadline=past)
    assert receipt.complete is False
    assert receipt.read_only_safe is False
    assert native_calls == []


# ----------------------------------------------------- validate_preflight(now)


def test_validate_preflight_rejects_bad_now_before_reading_snapshot(session):
    # Build a ready snapshot without the full evidence chain: the UTC gate
    # runs right after the ``ready`` check and before request/receipt/lease
    # are read, so those fields must never be touched on a bad ``now``.
    touched: list[str] = []
    snapshot = object.__new__(AccountPreflightSnapshot)
    object.__setattr__(snapshot, "ready", True)
    object.__setattr__(snapshot, "request", _Probe("request", touched, exchange_name="OTHER"))
    for name in ("query_receipt", "query_lease"):
        object.__setattr__(snapshot, name, _Probe(name, touched))
    for bad in (NAIVE, datetime.now(CST), 12345, None):
        with pytest.raises((TypeError, ValueError)):
            session.validate_preflight(snapshot, now=bad)
    assert touched == []
    # A valid UTC ``now`` gets past the gate, reads the request, and stops
    # there because the exchange does not match.
    assert session.validate_preflight(snapshot, now=datetime.now(UTC)) is False
    assert touched == ["request"]


class _Probe:
    def __init__(self, name: str, touched: list[str], **fields) -> None:
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_touched", touched)
        object.__setattr__(self, "_fields", fields)

    def __getattr__(self, item: str):
        self.__dict__["_touched"].append(self.__dict__["_name"])
        try:
            return self.__dict__["_fields"][item]
        except KeyError:
            raise AssertionError(f"{self.__dict__['_name']}.{item} must not be read") from None


def test_validate_preflight_unready_snapshot_is_false_without_utc_check(session):
    # ``ready is not True`` short-circuits before the UTC check: an unready
    # snapshot is simply not valid, whatever ``now`` is.
    assert session.validate_preflight(_snapshot_ready_false(), now=NAIVE) is False


def test_validate_preflight_utc_now_with_unready_snapshot_is_false(session):
    assert session.validate_preflight(_snapshot_ready_false(), now=datetime.now(UTC)) is False


# -------------------------------------------------- verify_confirmation(now)


def _confirmation_service(client) -> CtpSettlementConfirmationService:
    # The constructor demands the exact execution capability installed on the
    # client; mirror what the production composition does.
    cap = object()
    client._execution_gate_capability = cap
    return CtpSettlementConfirmationService(
        client,
        exchange_name="CTP___FUTURE",
        environment="simnow",
        environment_profile="p",
        environment_verified=True,
        execution_capability=cap,
    )


def test_verify_confirmation_rejects_bad_now_before_receipt_lookup(client, monkeypatch):
    # Bypass the capability check with a permissive predicate so the test
    # focuses on the UTC gate, not on the execution-authority contract.
    monkeypatch.setattr(
        "bt_api_ctp.store_account_session._is_ctp_core_execution_authority",
        lambda value: value is not None,
    )
    service = _confirmation_service(client)
    receipt = _receipt()
    for bad in (NAIVE, datetime.now(CST), None):
        with pytest.raises((TypeError, ValueError)):
            service.verify_confirmation(receipt, now=bad)
    # Nothing was retained: the UTC gate ran before the lock and the lookup.
    assert service._receipts == {}
    assert service._claims == {}


def test_verify_confirmation_future_now_is_false(client, monkeypatch):
    monkeypatch.setattr(
        "bt_api_ctp.store_account_session._is_ctp_core_execution_authority",
        lambda value: value is not None,
    )
    service = _confirmation_service(client)
    receipt = _receipt()
    future = datetime.now(UTC) + timedelta(minutes=5)
    assert service.verify_confirmation(receipt, now=future) is False


# --------------------------------------------------------------- write counters


def test_all_three_entries_never_issue_a_native_write(client, monkeypatch):
    """Rejected or unavailable verifications must leave the write counters at 0."""
    monkeypatch.setattr(
        "bt_api_ctp.store_account_session._is_ctp_core_execution_authority",
        lambda value: value is not None,
    )
    writes: list[str] = []
    for name in ("submit_order_insert", "submit_order_action", "confirm_settlement"):
        monkeypatch.setattr(type(client), name, lambda self, *a, _n=name, **k: writes.append(_n))
    session = CtpStoreAccountSessionService(
        client, exchange_name="CTP___FUTURE", environment="simnow"
    )
    service = _confirmation_service(client)
    receipt = _receipt()
    with pytest.raises(ValueError):
        session.verify_settlement(deadline=NAIVE)
    session.verify_settlement(deadline=datetime.now(UTC) - timedelta(seconds=1))
    session.validate_preflight(_snapshot_ready_false(), now=datetime.now(UTC))
    service.verify_confirmation(receipt, now=datetime.now(UTC))
    assert writes == []


def test_services_use_distinct_locks(client, monkeypatch):
    monkeypatch.setattr(
        "bt_api_ctp.store_account_session._is_ctp_core_execution_authority",
        lambda value: value is not None,
    )
    session = CtpStoreAccountSessionService(
        client, exchange_name="CTP___FUTURE", environment="simnow"
    )
    service = _confirmation_service(client)
    assert isinstance(session._lock, type(threading.RLock()))
    assert session._lock is not service._lock
    assert service._session_reader._lock is not service._lock
