"""Iteration 22 CTP contracts; all tests are offline fault injection."""

from __future__ import annotations

import sys as _sys
import threading
from pathlib import Path as _Path
from types import SimpleNamespace

import pytest

from bt_api_ctp.ctp import client as client_module
from bt_api_ctp.ctp.client import TraderClient, _TraderSpi
from bt_api_ctp.feeds.live_ctp_feed import (
    CtpRequestDataFuture,
)

_TESTS_DIR = str(_Path(__file__).resolve().parent)
if _TESTS_DIR not in _sys.path:
    _sys.path.insert(0, _TESTS_DIR)

from _iter22_contract_fixtures import (  # noqa: E402
    _core_capability,
    _execution_ready_feed,
    _read_ready,
    _result,
    _settlement_authorization,
)


def test_public_exchange_info_joins_terminal_instrument_margin_and_fee_queries() -> None:
    class Trader:
        is_read_only_ready = True
        auto_settlement_confirm = False

        @staticmethod
        def get_session_state():
            return {"connection_generation": 1, "account_fingerprint": "fixture"}

        @staticmethod
        def query_instruments_result(**_kwargs):
            return _result(
                "instruments",
                (
                    {
                        "InstrumentID": "SA601",
                        "ExchangeID": "CZCE",
                        "ProductID": "SA",
                        "PriceTick": 1,
                        "VolumeMultiple": 20,
                        "ExpireDate": "20260115",
                        "IsTrading": 1,
                        "trading_calendar_evidence_complete": False,
                        "prior_day_ranking_evidence_complete": False,
                    },
                ),
            )

        @staticmethod
        def query_instrument_margin_rate_result(*_args, **_kwargs):
            return _result(
                "margin_rate",
                (
                    {
                        "InstrumentID": "SA601",
                        "LongMarginRatioByMoney": 0.12,
                        "ShortMarginRatioByMoney": 0.13,
                    },
                ),
            )

        @staticmethod
        def query_instrument_commission_rate_result(*_args, **_kwargs):
            return _result(
                "commission_rate",
                (
                    {
                        "InstrumentID": "SA601",
                        "OpenRatioByVolume": 3,
                        "CloseRatioByVolume": 3,
                        "CloseTodayRatioByVolume": 6,
                    },
                ),
            )

    feed = CtpRequestDataFuture(td_front="tcp://td", md_front="tcp://md")
    feed._trader = Trader()
    response = feed.get_exchange_info("SA601.CZCE", timeout=0)

    assert response.get_status() is True
    spec = response.get_data()[0]
    assert spec["symbol"] == "SA601.CZCE" and spec["instrument"] == "SA601"
    assert spec["price_tick"] == 1 and spec["contract_value"] == 20
    assert spec["margin_rate"] == 0.12
    assert spec["open_fee_amount"] == 3
    assert spec["close_today_fee_amount"] == 6
    assert spec["metadata_complete"] is True
    assert spec["trading_calendar_evidence_complete"] is False
    assert spec["prior_day_ranking_evidence_complete"] is False


def test_public_exchange_info_fails_when_fee_query_has_no_record() -> None:
    class Trader:
        is_read_only_ready = True
        auto_settlement_confirm = False
        query_instruments_result = staticmethod(
            lambda **_kwargs: _result(
                "instruments",
                ({"InstrumentID": "SA601", "PriceTick": 1, "VolumeMultiple": 20},),
            )
        )
        query_instrument_margin_rate_result = staticmethod(
            lambda *_args, **_kwargs: _result("margin_rate", ({"InstrumentID": "SA601"},))
        )
        query_instrument_commission_rate_result = staticmethod(
            lambda *_args, **_kwargs: _result("commission_rate", ())
        )

    feed = CtpRequestDataFuture(td_front="tcp://td", md_front="tcp://md")
    feed._trader = Trader()
    response = feed.get_exchange_info("SA601.CZCE", timeout=0)
    assert response.get_status() is False and response.get_data() == []
    assert response.get_extra_data()["metadata_complete"] is False


@pytest.mark.parametrize("empty_component", ["margin", "commission"])
def test_public_exchange_info_rejects_complete_but_empty_rate_evidence(
    empty_component: str,
) -> None:
    class Trader:
        is_read_only_ready = True
        auto_settlement_confirm = False

        @staticmethod
        def get_session_state():
            return {"connection_generation": 1, "account_fingerprint": "fixture"}

        @staticmethod
        def query_instruments_result(**_kwargs):
            return _result(
                "instruments",
                ({"InstrumentID": "SA601", "PriceTick": 1, "VolumeMultiple": 20},),
            )

        @staticmethod
        def query_instrument_margin_rate_result(*_args, **_kwargs):
            record = {"InstrumentID": "SA601"}
            if empty_component != "margin":
                record.update(LongMarginRatioByMoney=0.12, ShortMarginRatioByMoney=0.13)
            return _result("margin_rate", (record,))

        @staticmethod
        def query_instrument_commission_rate_result(*_args, **_kwargs):
            record = {"InstrumentID": "SA601"}
            if empty_component != "commission":
                record.update(
                    OpenRatioByVolume=3,
                    CloseRatioByVolume=3,
                    CloseTodayRatioByVolume=6,
                )
            return _result("commission_rate", (record,))

    feed = CtpRequestDataFuture(td_front="tcp://td", md_front="tcp://md")
    feed._trader = Trader()
    response = feed.get_exchange_info("SA601.CZCE", timeout=0)

    assert response.get_status() is False and response.get_data() == []
    extra = response.get_extra_data()
    assert extra["metadata_complete"] is False
    assert extra["evidence_complete"] is False
    assert (
        f"missing_{'long_margin' if empty_component == 'margin' else 'open_commission'}"
        in extra["metadata_error"]
    )


@pytest.mark.parametrize(
    ("generation", "fingerprint", "session_state", "expected_error"),
    [
        (
            2,
            "fixture",
            {"connection_generation": 1, "account_fingerprint": "fixture"},
            "mixed_query_connection_generation",
        ),
        (
            1,
            "other",
            {"connection_generation": 1, "account_fingerprint": "fixture"},
            "mixed_query_account",
        ),
        (
            1,
            "fixture",
            {"account_fingerprint": "fixture"},
            "missing_current_session_generation",
        ),
        (
            1,
            "fixture",
            {"connection_generation": 1},
            "missing_current_session_account_fingerprint",
        ),
    ],
)
def test_public_exchange_info_rejects_mixed_query_identity(
    generation: int,
    fingerprint: str,
    session_state: dict[str, object],
    expected_error: str,
) -> None:
    class Trader:
        is_read_only_ready = True
        auto_settlement_confirm = False

        @staticmethod
        def get_session_state():
            return session_state

        @staticmethod
        def query_instruments_result(**_kwargs):
            return _result(
                "instruments",
                ({"InstrumentID": "SA601", "PriceTick": 1, "VolumeMultiple": 20},),
            )

        @staticmethod
        def query_instrument_margin_rate_result(*_args, **_kwargs):
            return _result(
                "margin_rate",
                (
                    {
                        "InstrumentID": "SA601",
                        "LongMarginRatioByMoney": 0.12,
                        "ShortMarginRatioByMoney": 0.13,
                    },
                ),
            )

        @staticmethod
        def query_instrument_commission_rate_result(*_args, **_kwargs):
            return _result(
                "commission_rate",
                (
                    {
                        "InstrumentID": "SA601",
                        "OpenRatioByVolume": 3,
                        "CloseRatioByVolume": 3,
                        "CloseTodayRatioByVolume": 6,
                    },
                ),
                generation=generation,
                account_fingerprint=fingerprint,
            )

    feed = CtpRequestDataFuture(td_front="tcp://td", md_front="tcp://md")
    feed._trader = Trader()
    response = feed.get_exchange_info("SA601.CZCE", timeout=0)

    assert response.get_status() is False and response.get_data() == []
    assert expected_error in response.get_extra_data()["metadata_error"]


def test_auth_failure_does_not_submit_login() -> None:
    client = TraderClient("tcp://test", "9999", "account", "secret")
    submitted = []
    client._api = SimpleNamespace(ReqUserLogin=lambda *_args: submitted.append("login"))
    client._authentication_state = "authenticating"
    client._connection_generation = 1
    client._authentication_request_id = 1
    client._authentication_connection_generation = 1
    info = SimpleNamespace(ErrorID=7, ErrorMsg="bad auth")

    _TraderSpi(client).OnRspAuthenticate(None, info, 1, True)

    assert client.get_session_state()["auth_state"] == "failed"
    assert client.get_session_state()["login_state"] == "disconnected"
    assert submitted == []


def test_login_abi_rejection_records_its_stable_error_code(monkeypatch) -> None:
    client = TraderClient("tcp://test", "9999", "account", "secret")
    client._api = object()
    client._authentication_state = "authenticating"
    client._connection_generation = 1
    client._authentication_request_id = 1
    client._authentication_connection_generation = 1

    def reject_login(*_args):
        raise client_module.CtpNativeAbiError("ctp_trader_login_abi_unverified")

    monkeypatch.setattr(client_module, "_submit_trader_user_login", reject_login)

    _TraderSpi(client).OnRspAuthenticate(None, None, 1, True)

    state = client.get_session_state()
    assert state["login_state"] == "failed"
    assert state["last_error"] == {
        "error": "login_submit_failed",
        "detail": "ctp_trader_login_abi_unverified",
    }


def test_auth_and_login_responses_are_fenced_across_same_spi_reconnect() -> None:
    client = TraderClient(
        "tcp://test",
        "9999",
        "account",
        "secret",
        auto_settlement_confirm=False,
    )
    auth_requests = []
    login_requests = []

    class Api:
        def ReqAuthenticate(self, _field, request_id):
            auth_requests.append(request_id)
            return 0

        def ReqUserLogin(self, _field, request_id):
            login_requests.append(request_id)
            return 0

    api = Api()
    client._api = api
    spi = _TraderSpi(client, api)
    client._spi = spi

    spi.OnFrontConnected()
    first_auth_request = auth_requests[-1]
    spi.OnFrontDisconnected(1)
    spi.OnFrontConnected()
    second_auth_request = auth_requests[-1]

    spi.OnRspAuthenticate(None, None, first_auth_request, True)
    assert client.get_session_state()["auth_state"] == "authenticating"
    assert login_requests == []

    spi.OnRspAuthenticate(None, None, second_auth_request, True)
    old_login_request = login_requests[-1]
    spi.OnFrontDisconnected(2)
    spi.OnFrontConnected()
    third_auth_request = auth_requests[-1]

    spi.OnRspUserLogin(
        SimpleNamespace(
            BrokerID=client._bound_broker_id,
            UserID=client._bound_user_id,
            FrontID=91,
            SessionID=92,
            TradingDay="20260908",
            MaxOrderRef="93",
        ),
        None,
        old_login_request,
        True,
    )
    stale_state = client.get_session_state()
    assert stale_state["login_state"] == "not_started"
    assert stale_state["front_id"] == 0
    assert stale_state["session_id"] == 0
    assert stale_state["trading_day"] == ""

    spi.OnRspAuthenticate(None, None, third_auth_request, True)
    current_login_request = login_requests[-1]
    spi.OnRspUserLogin(
        SimpleNamespace(
            BrokerID=client._bound_broker_id,
            UserID=client._bound_user_id,
            FrontID=1,
            SessionID=2,
            TradingDay="20260909",
            MaxOrderRef="3",
        ),
        None,
        current_login_request,
        True,
    )
    state = client.get_session_state()
    assert state["auth_state"] == "authenticated"
    assert state["login_state"] == "logged_in"
    assert state["front_id"] == 1
    assert state["session_id"] == 2
    assert state["trading_day"] == "20260909"
    assert state["authentication_late_callback_count"] == 1
    assert state["login_late_callback_count"] == 1


@pytest.mark.parametrize("event_type", ["order", "trade", "error"])
def test_spi_user_callbacks_do_not_hold_query_state_lock(event_type: str) -> None:
    client = _read_ready(TraderClient("tcp://test", "9999", "account", "secret"))

    class Api:
        def ReqQryOrder(self, _field, request_id):
            client._handle_query_callback("orders", None, None, request_id, True)
            return 0

    client._api = Api()
    callback_entered = threading.Event()
    callback_finished = threading.Event()
    state_read_finished = threading.Event()

    def query_from_callback(_field) -> None:
        callback_entered.set()
        result = client.query_orders_result(timeout=0)
        assert result.complete is True
        callback_finished.set()

    if event_type == "order":
        client.on_order = query_from_callback
        dispatch = lambda: _TraderSpi(client).OnRtnOrder(SimpleNamespace(OrderRef="1"))
    elif event_type == "trade":
        client.on_trade = query_from_callback
        dispatch = lambda: _TraderSpi(client).OnRtnTrade(SimpleNamespace(TradeID="1"))
    else:
        client.on_error = query_from_callback
        dispatch = lambda: _TraderSpi(client).OnRspError(
            SimpleNamespace(ErrorID=1, ErrorMsg="fixture"),
            999,
            True,
        )

    client._query_lock.acquire()
    callback_thread = threading.Thread(target=dispatch, daemon=True)
    callback_thread.start()
    assert callback_entered.wait(1.0)

    state_thread = threading.Thread(
        target=lambda: (client.get_session_state(), state_read_finished.set()),
        daemon=True,
    )
    state_thread.start()
    try:
        assert state_read_finished.wait(1.0), "user callback retained query-state lock"
    finally:
        client._query_lock.release()

    callback_thread.join(2.0)
    state_thread.join(2.0)
    assert callback_finished.is_set()
    assert not callback_thread.is_alive()
    assert not state_thread.is_alive()


def test_read_only_login_issues_zero_implicit_settlement_writes() -> None:
    client = TraderClient("tcp://test", "9999", "account", "secret")
    assert client.auto_settlement_confirm is False
    client._api = SimpleNamespace(
        ReqSettlementInfoConfirm=lambda *_args: pytest.fail(
            "read-only login must not confirm settlement"
        )
    )
    _read_ready(client)
    state = client.get_session_state()
    assert state["read_only_ready"] is True
    assert state["trading_ready"] is False
    assert state["account_fingerprint"] == client._account_fingerprint
    assert state["account_fingerprint"]
    assert state["settlement_state"] == "not_requested"
    assert state["request_counts"].get("settlement_confirm", 0) == 0


def test_default_request_feed_constructs_only_an_explicitly_safe_trader() -> None:
    constructed = []
    native_writes = []

    class SafeTrader:
        def __init__(self, *_args, **kwargs) -> None:
            constructed.append(kwargs["auto_settlement_confirm"])
            self.auto_settlement_confirm = kwargs["auto_settlement_confirm"]
            self.is_read_only_ready = True

        def start(self, *, block=False, join_observer=True) -> None:
            assert block is False
            assert join_observer is False  # iteration 62: trader stop must be provable

        def confirm_settlement(self, *_args, **_kwargs) -> None:
            native_writes.append("settlement")

        def submit_order_insert(self, *_args, **_kwargs) -> None:
            native_writes.append("insert")

        def submit_order_action(self, *_args, **_kwargs) -> None:
            native_writes.append("cancel")

    original = client_module.TraderClient
    client_module.TraderClient = SafeTrader
    try:
        feed = CtpRequestDataFuture(
            broker_id="9999",
            user_id="account",
            password="secret",
            td_front="tcp://test-td",
            md_front="tcp://test-md",
        )
        assert feed.auto_settlement_confirm is False
        feed.connect()
    finally:
        client_module.TraderClient = original

    assert constructed == [False]
    assert native_writes == []


def test_read_only_preflight_rejects_auto_settlement_before_client_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    constructed = []
    monkeypatch.setattr(
        "bt_api_ctp.feeds.live_ctp_feed.ctp_client.TraderClient",
        lambda *_args, **_kwargs: constructed.append(True),
    )
    feed = CtpRequestDataFuture(
        broker_id="9999",
        user_id="account",
        password="secret",
        td_front="tcp://test-td",
        md_front="tcp://test-md",
        auto_settlement_confirm=True,
    )

    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_execution_gate_auto_settlement_confirm_enabled",
    ):
        feed.get_account()
    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_execution_gate_auto_settlement_confirm_enabled",
    ):
        feed.configure_execution_gate(_core_capability())

    assert constructed == []


def test_read_only_preflight_rejects_existing_unsafe_trader_without_native_requests() -> None:
    query_calls = []
    unsafe_trader = SimpleNamespace(
        auto_settlement_confirm=True,
        is_read_only_ready=True,
        query_account_result=lambda *_args, **_kwargs: query_calls.append("account"),
    )
    feed = CtpRequestDataFuture(
        broker_id="9999",
        user_id="account",
        password="secret",
        td_front="tcp://test-td",
        md_front="tcp://test-md",
        auto_settlement_confirm=False,
    )
    feed._trader = unsafe_trader
    feed._connected = True

    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_execution_gate_auto_settlement_confirm_enabled",
    ):
        feed.get_account()
    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_execution_gate_auto_settlement_confirm_enabled",
    ):
        feed.configure_execution_gate(_core_capability())

    assert query_calls == []


def test_login_with_automatic_settlement_enabled_never_submits_settlement_confirmation() -> None:
    client = TraderClient(
        "tcp://test",
        "9999",
        "account",
        "secret",
        auto_settlement_confirm=True,
    )
    client._api = SimpleNamespace(
        ReqSettlementInfoConfirm=lambda *_args: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    _read_ready(client)
    state = client.get_session_state()
    assert state["settlement_state"] == "not_requested"
    assert state["trading_ready"] is False
    assert state["request_counts"]["settlement_confirm"] == 0


def test_old_settlement_response_cannot_confirm_new_generation() -> None:
    client = _read_ready(
        TraderClient("tcp://test", "9999", "account", "secret", auto_settlement_confirm=False)
    )
    request_ids = []
    client._api = SimpleNamespace(
        ReqSettlementInfoConfirm=lambda _field, request_id: request_ids.append(request_id) or 0
    )
    client._session_native_api = client._api
    client._session_native_front = client._bound_front
    capability = _core_capability()
    client.configure_execution_gate(capability)
    assert (
        client._request_settlement_confirmation(
            execution_capability=capability,
            settlement_authorization=_settlement_authorization(client, capability),
            **{
                "settlement_environment_profile": "controlled-test-environment",
                "settlement_environment_verified": True,
            },
        )
        is True
    )
    old_request = request_ids[-1]

    client._on_front_disconnected(1)
    client._on_front_connected()
    _read_ready(client, trading_day="20260910")
    assert (
        client._request_settlement_confirmation(
            execution_capability=capability,
            settlement_authorization=_settlement_authorization(client, capability),
            **{
                "settlement_environment_profile": "controlled-test-environment",
                "settlement_environment_verified": True,
            },
        )
        is True
    )
    new_request = request_ids[-1]

    spi = _TraderSpi(client)
    field = SimpleNamespace(BrokerID="9999", InvestorID="account")
    spi.OnRspSettlementInfoConfirm(field, None, old_request, True)
    assert client.get_session_state()["settlement_state"] == "confirming"
    assert client.get_session_state()["trading_ready"] is False
    spi.OnRspSettlementInfoConfirm(field, None, new_request, True)
    state = client.get_session_state()
    assert state["settlement_state"] == "confirmed"
    assert state["settlement_proof_source"] == "direct_confirmation"
    assert state["settlement_readback_verified"] is False
    assert state["trading_ready"] is False
    assert client.get_session_state()["settlement_late_callback_count"] == 1


def test_settlement_response_for_wrong_trading_day_is_rejected() -> None:
    client = _read_ready(
        TraderClient("tcp://test", "9999", "account", "secret", auto_settlement_confirm=False)
    )
    request_ids = []
    client._api = SimpleNamespace(
        ReqSettlementInfoConfirm=lambda _field, request_id: request_ids.append(request_id) or 0
    )
    client._session_native_api = client._api
    client._session_native_front = client._bound_front
    capability = _core_capability()
    client.configure_execution_gate(capability)
    assert (
        client._request_settlement_confirmation(
            execution_capability=capability,
            settlement_authorization=_settlement_authorization(client, capability),
            **{
                "settlement_environment_profile": "controlled-test-environment",
                "settlement_environment_verified": True,
            },
        )
        is True
    )
    _TraderSpi(client).OnRspSettlementInfoConfirm(
        SimpleNamespace(BrokerID="9999", InvestorID="account", ConfirmDate="20260908"),
        None,
        request_ids[-1],
        True,
    )
    assert client.get_session_state()["trading_ready"] is False
    assert client.get_session_state()["settlement_late_callback_count"] == 1


def test_server_confirmation_query_promotes_only_matching_account_and_day() -> None:
    client = _read_ready(
        TraderClient("tcp://test", "9999", "account", "secret", auto_settlement_confirm=False)
    )

    class Api:
        def ReqQrySettlementInfoConfirm(self, _field, request_id):
            record = SimpleNamespace(BrokerID="9999", InvestorID="account", ConfirmDate="20260909")
            client._handle_query_callback("settlement_confirmation", record, None, request_id, True)
            return 0

    client._api = Api()
    _read_ready(client)  # Bind the fake SPI to the installed native source.
    result = client.verify_settlement_confirmation(timeout=0.01)
    state = client.get_session_state()
    assert result.complete is True
    assert state["trading_ready"] is True
    assert state["settlement_proof_source"] == "confirmation_query"
    assert state["settlement_proof_query_request_id"] == result.request_id
    assert state["settlement_readback_verified"] is True


@pytest.mark.parametrize(
    ("records", "complete", "generation"),
    [
        ((), False, 1),
        ((), True, 1),
        (
            ({"BrokerID": "9999", "InvestorID": "other", "ConfirmDate": "20260909"},),
            True,
            1,
        ),
        (
            ({"BrokerID": "9999", "InvestorID": "account", "ConfirmDate": "20260908"},),
            True,
            1,
        ),
        (
            ({"BrokerID": "9999", "InvestorID": "account", "ConfirmDate": "20260909"},),
            True,
            0,
        ),
    ],
    ids=["incomplete", "empty", "wrong-account", "wrong-day", "stale-generation"],
)
def test_bad_settlement_readback_demotes_readiness_and_revokes_native_gate(
    monkeypatch: pytest.MonkeyPatch,
    records,
    complete: bool,
    generation: int,
) -> None:
    feed, client, native_calls = _execution_ready_feed()
    capability = _core_capability()
    feed.configure_execution_gate(capability)
    result = _result(
        "settlement_confirmation",
        records,
        complete=complete,
        request_id=19,
        generation=generation,
        account_fingerprint=client._account_fingerprint,
    )
    monkeypatch.setattr(
        client,
        "query_settlement_confirmation_result",
        lambda timeout=5: result,
    )

    assert client.verify_settlement_confirmation(timeout=0) is result
    state = client.get_session_state()
    assert state["settlement_readback_verified"] is False
    assert state["trading_ready"] is False
    assert state["execution_gate_armed"] is False
    assert state["execution_gate_revocation_reason"].startswith(
        "ctp_execution_gate_settlement_readback_"
    )
    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_execution_gate_unarmed",
    ):
        feed.make_order(
            "SA2609",
            1,
            1200,
            "buy-limit",
            exchange_id="CZCE",
            _execution_capability=capability,
        )
    assert native_calls == []


@pytest.mark.parametrize(
    ("broker_id", "investor_id"),
    [("", "account"), ("9999", ""), ("other", "account"), ("9999", "other")],
)
def test_server_confirmation_query_requires_exact_account_identity(
    broker_id: str, investor_id: str
) -> None:
    client = _read_ready(
        TraderClient("tcp://test", "9999", "account", "secret", auto_settlement_confirm=False)
    )

    class Api:
        def ReqQrySettlementInfoConfirm(self, _field, request_id):
            client._handle_query_callback(
                "settlement_confirmation",
                SimpleNamespace(
                    BrokerID=broker_id,
                    InvestorID=investor_id,
                    ConfirmDate="20260909",
                ),
                None,
                request_id,
                True,
            )
            return 0

    client._api = Api()
    result = client.verify_settlement_confirmation(timeout=0.01)
    assert result.complete is True
    assert client.get_session_state()["trading_ready"] is False


def test_trade_time_filter_reports_unsupported_struct_instead_of_silently_dropping(
    monkeypatch,
) -> None:
    class TradeField:
        def __setattr__(self, name, value):
            if name in {"TradeTimeStart", "TradeTimeEnd"}:
                raise AttributeError(name)
            object.__setattr__(self, name, value)

    monkeypatch.setattr(client_module, "CThostFtdcQryTradeField", TradeField)
    client = _read_ready(TraderClient("tcp://test", "9999", "account", "secret"))
    client._api = SimpleNamespace(ReqQryTrade=lambda *_args: 0)
    result = client.query_trades_result(start_time="09:00:00", timeout=0)
    assert result.complete is False and result.unsupported is True
    assert result.error_message == "native_trade_filter_unsupported:TradeTimeStart"
