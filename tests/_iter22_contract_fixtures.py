"""Iteration 22 CTP contracts; all tests are offline fault injection."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from bt_api_ctp.ctp import client as client_module
from bt_api_ctp.ctp.client import TraderClient, _TraderSpi
from bt_api_ctp.feeds.live_ctp_feed import (
    CtpRequestDataFuture,
)
from bt_api_ctp.query import QueryResult


def _core_capability() -> object:
    """Use the deliberately private core/test authority seam."""

    return client_module._issue_ctp_execution_authority_for_test()


def _read_ready(client: TraderClient, *, trading_day: str = "20260909") -> TraderClient:
    # Use the same accepted terminal login callback as a successful SDK
    # session. Directly setting the visible state flags cannot establish the
    # candidate's sealed account/day observation.
    with client._query_state_lock:
        client._connected = True
        client._authentication_state = "authenticated"
        client._login_state = "logging_in"
        client._trading_day = ""
        client._connection_generation = max(client._connection_generation, 1)
        request_id = client._next_request_id()
        generation = client._connection_generation
        client._login_request_id = request_id
        client._login_connection_generation = generation
        native_api = client._api
        spi = _TraderSpi(client, native_api)
        client._spi = spi
    # Offline fixtures install a synthetic native API without calling start().
    # Mirror the immutable front binding that real start() records before
    # RegisterFront so managed-gate tests exercise the same final check.
    client._session_native_api = native_api
    client._session_native_front = client._bound_front
    client._query_interval = 0
    spi.OnRspUserLogin(
        SimpleNamespace(
            BrokerID=client._bound_broker_id,
            UserID=client._bound_user_id,
            TradingDay=trading_day,
            FrontID=7,
            SessionID=19,
            MaxOrderRef="0",
        ),
        SimpleNamespace(ErrorID=0, ErrorMsg=""),
        request_id,
        True,
    )
    assert client.is_read_only_ready is True
    return client


def _settlement_authorization(
    client: TraderClient,
    capability: object,
    *,
    environment_profile: str = "controlled-test-environment",
) -> object:
    """Issue one controlled offline settlement token explicitly."""

    return client._issue_settlement_authorization_for_test(
        capability,
        environment_profile=environment_profile,
    )


def _settlement_environment_kwargs(
    environment_profile: str = "controlled-test-environment",
) -> dict[str, object]:
    return {
        "_settlement_environment_profile": environment_profile,
        "_settlement_environment_verified": True,
    }


def _result(
    request_type: str,
    records=(),
    *,
    complete=True,
    request_id=7,
    generation=1,
    account_fingerprint="fixture",
) -> QueryResult:
    now = datetime.now(UTC)
    return QueryResult(
        request_type=request_type,
        request_id=request_id,
        connection_generation=generation,
        account_fingerprint=account_fingerprint,
        started_at_utc=now,
        completed_at_utc=now,
        is_last_seen=complete,
        error_code=None,
        error_message="",
        timed_out=False,
        complete=complete,
        records=tuple(records),
    )


def _execution_ready_feed():
    native_calls = []
    td_front = "tcp://offline-neutral-td.invalid:30001"
    md_front = "tcp://offline-neutral-md.invalid:30011"

    class Api:
        def ReqQryOrder(self, _field, _request_id):
            return 0

        def ReqQueryBankAccountMoneyByFuture(self, _field, _request_id):
            return 0

        def ReqOrderInsert(self, field, request_id):
            native_calls.append(("insert", field.InstrumentID, request_id))
            return 0

        def ReqOrderAction(self, field, request_id):
            native_calls.append(("cancel", field.InstrumentID, request_id))
            return 0

    client = TraderClient(
        td_front,
        "9999",
        "account",
        "secret",
        auto_settlement_confirm=False,
    )
    client._api = Api()
    client = _read_ready(client)
    client._session_native_api = client._api
    client._session_native_front = client._bound_front
    client._settlement_state = "confirmed"
    client._ready = True
    client._settlement_connection_generation = client._connection_generation
    client._settlement_account_fingerprint = client._account_fingerprint
    client._settlement_trading_day = client._trading_day
    client._settlement_proof_source = "confirmation_query"
    client._settlement_proof_query_request_id = 1
    client._settlement_readback_verified = True
    feed = CtpRequestDataFuture(
        broker_id="9999",
        user_id="account",
        password="secret",
        td_front=td_front,
        md_front=md_front,
        auto_settlement_confirm=False,
    )
    feed._trader = client
    return feed, client, native_calls
