"""Iteration 22 CTP contracts; all tests are offline fault injection."""

from __future__ import annotations

import queue
import sys as _sys
from pathlib import Path as _Path
from types import SimpleNamespace

import pytest

from bt_api_ctp.ctp import client as client_module
from bt_api_ctp.ctp.client import TraderClient, _TraderSpi
from bt_api_ctp.ctp_env_selector import official_simnow_fronts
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
    _settlement_environment_kwargs,
)

__all__ = [
    "_core_capability",
    "_execution_ready_feed",
    "_read_ready",
    "_result",
    "_settlement_authorization",
    "_settlement_environment_kwargs",
]


def test_request_count_contract_is_closed_even_before_any_request() -> None:
    counts = client_module.empty_ctp_request_counts()

    assert tuple(counts) == client_module.CTP_REQUEST_COUNT_KEYS
    assert all(type(value) is int and value == 0 for value in counts.values())
    assert {"settlement_confirm", "order_insert", "order_action"} <= counts.keys()


@pytest.mark.parametrize("operation", ("make_order", "cancel_order"))
def test_unmanaged_ctp_feed_rejects_order_writes_before_native_submission(
    operation: str,
) -> None:
    feed, client, native_calls = _execution_ready_feed()

    with pytest.raises(client_module.CtpExecutionGateError) as excinfo:
        if operation == "make_order":
            feed.make_order(
                "SA2609",
                1,
                1200,
                "buy-limit",
                exchange_id="CZCE",
                time_in_force="GFD",
            )
        else:
            feed.cancel_order("SA2609", order_id="SYS", exchange_id="CZCE")

    assert excinfo.value.code == "ctp_execution_gate_capability_required"
    assert native_calls == []
    assert client.get_request_counts()["order_insert"] == 0
    assert client.get_request_counts()["order_action"] == 0


@pytest.mark.parametrize(
    ("method_name", "request_count"),
    (
        ("submit_order_insert", "order_insert"),
        ("submit_order_action", "order_action"),
    ),
)
def test_unmanaged_trader_client_rejects_direct_order_write_before_native_submission(
    method_name: str,
    request_count: str,
) -> None:
    _feed, client, native_calls = _execution_ready_feed()
    native_field = SimpleNamespace(InstrumentID="SA2609", ExchangeID="CZCE")

    with pytest.raises(client_module.CtpExecutionGateError) as excinfo:
        getattr(client, method_name)(native_field, 1)

    assert excinfo.value.code == "ctp_execution_gate_capability_required"
    assert native_calls == []
    assert client.get_request_counts()[request_count] == 0


def test_managed_ctp_feed_is_disarmed_before_proof_and_issues_zero_writes() -> None:
    feed, client, native_calls = _execution_ready_feed()
    capability = _core_capability()
    first = feed.configure_execution_gate(capability)
    second = feed.configure_execution_gate(capability)

    assert first == second and first["managed"] is True and first["armed"] is False
    for supplied in (None, capability):
        with pytest.raises(client_module.CtpExecutionGateError) as excinfo:
            feed.make_order(
                "SA2609",
                1,
                1200,
                "buy-limit",
                exchange_id="CZCE",
                _execution_capability=supplied,
            )
        assert "secret" not in str(excinfo.value)
    assert native_calls == []
    assert client.get_request_counts()["order_insert"] == 0


@pytest.mark.parametrize(
    "method_name",
    [
        "ReqOrderInsert",
        "ReqOrderAction",
        "ReqSettlementInfoConfirm",
        "ReqParkedOrderInsert",
        "ReqParkedOrderAction",
        "ReqRemoveParkedOrder",
        "ReqRemoveParkedOrderAction",
        "ReqBatchOrderAction",
        "ReqExecOrderInsert",
        "ReqQuoteInsert",
        "ReqOptionSelfCloseInsert",
        "ReqOptionSelfCloseAction",
        "ReqFromBankToFutureByFuture",
        "ReqFromFutureToBankByFuture",
        "ReqUserPasswordUpdate",
        "ReqTradingAccountPasswordUpdate",
    ],
)
def test_managed_trader_api_blocks_direct_native_write_methods(
    method_name: str,
) -> None:
    feed, client, native_calls = _execution_ready_feed()
    capability = _core_capability()
    feed.configure_execution_gate(capability)

    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_execution_gate_native_write_blocked",
    ):
        getattr(client.api, method_name)(object(), 1)
    assert native_calls == []


def test_managed_trader_api_blocks_cached_raw_query_requests() -> None:
    feed, client, native_calls = _execution_ready_feed()
    raw_calls = []
    client._api.ReqQryOrder = lambda *_args: raw_calls.append("qry") or 0
    client._api.ReqQueryBankAccountMoneyByFuture = lambda *_args: raw_calls.append("query") or 0
    public_api = client.api
    cached_qry = public_api.ReqQryOrder
    cached_query = public_api.ReqQueryBankAccountMoneyByFuture

    assert cached_qry(object(), 1) == 0
    assert cached_query(object(), 2) == 0
    assert raw_calls == ["qry", "query"]

    capability = _core_capability()
    feed.configure_execution_gate(capability)

    for raw_query in (
        cached_qry,
        cached_query,
        public_api.ReqQryOrder,
        public_api.ReqQueryBankAccountMoneyByFuture,
        client.api.ReqQryOrder,
        client.api.ReqQueryBankAccountMoneyByFuture,
    ):
        with pytest.raises(
            client_module.CtpExecutionGateError,
            match="ctp_execution_gate_raw_request_blocked",
        ):
            raw_query(object(), 3)

    assert raw_calls == ["qry", "query"]
    assert native_calls == []


def test_public_trader_api_blocks_cached_lifecycle_and_front_mutation_calls() -> None:
    feed, client, native_calls = _execution_ready_feed()
    lifecycle_calls = []
    client._api.Release = lambda: lifecycle_calls.append("release")
    client._api.RegisterFront = lambda value: lifecycle_calls.append(("front", value))
    client._api.Init = lambda: lifecycle_calls.append("init")
    public_api = client.api
    cached_release = public_api.Release
    cached_front = public_api.RegisterFront
    cached_init = public_api.Init

    for lifecycle_call, args in (
        (cached_release, ()),
        (cached_front, ("tcp://untrusted-front",)),
        (cached_init, ()),
    ):
        with pytest.raises(
            client_module.CtpExecutionGateError,
            match="ctp_execution_gate_native_lifecycle_blocked",
        ):
            lifecycle_call(*args)
    assert lifecycle_calls == []

    capability = _core_capability()
    feed.configure_execution_gate(capability)
    for lifecycle_call, args in (
        (cached_release, ()),
        (cached_front, ("tcp://untrusted-front",)),
        (cached_init, ()),
        (public_api.Release, ()),
        (public_api.RegisterFront, ("tcp://untrusted-front",)),
        (public_api.Init, ()),
        (client.api.Release, ()),
    ):
        with pytest.raises(
            client_module.CtpExecutionGateError,
            match="ctp_execution_gate_native_lifecycle_blocked",
        ):
            lifecycle_call(*args)

    assert lifecycle_calls == []
    assert native_calls == []


def test_cached_public_native_order_request_is_blocked_before_and_after_gate_installation() -> None:
    feed, client, native_calls = _execution_ready_feed()
    raw_api = client._api
    public_api = client.api
    cached_writes = (public_api.ReqOrderInsert, public_api.ReqOrderAction)
    field = SimpleNamespace(InstrumentID="SA2609")

    assert client.api is public_api
    assert all(value is not raw_api for value in vars(public_api).values())
    for write in cached_writes:
        with pytest.raises(
            client_module.CtpExecutionGateError,
            match="ctp_execution_gate_native_write_blocked",
        ):
            write(field, 1)
    assert native_calls == []

    capability = _core_capability()
    feed.configure_execution_gate(capability)
    for write in (
        *cached_writes,
        public_api.ReqOrderInsert,
        public_api.ReqOrderAction,
        client.api.ReqOrderInsert,
        client.api.ReqOrderAction,
    ):
        with pytest.raises(
            client_module.CtpExecutionGateError,
            match="ctp_execution_gate_native_write_blocked",
        ):
            write(field, 2)

    assert client.api is public_api
    assert native_calls == []


def test_api_swap_revokes_proof_and_old_public_handles_remain_blocked() -> None:
    feed, client, native_calls = _execution_ready_feed()
    capability = _core_capability()
    feed.configure_execution_gate(capability)
    public_api = client.api
    cached_insert = public_api.ReqOrderInsert
    cached_query = public_api.ReqQryOrder

    replacement_calls = []
    client._api = SimpleNamespace(
        ReqOrderInsert=lambda *_args: replacement_calls.append("insert") or 0,
        ReqQryOrder=lambda *_args: replacement_calls.append("query") or 0,
    )

    state = client.get_execution_gate_state()
    assert state["armed"] is False
    assert state["revocation_reason"] == "ctp_execution_gate_native_api_changed"
    for write in (cached_insert, public_api.ReqOrderInsert, client.api.ReqOrderInsert):
        with pytest.raises(
            client_module.CtpExecutionGateError,
            match="ctp_execution_gate_native_write_blocked",
        ):
            write(SimpleNamespace(InstrumentID="SA2609"), 3)

    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_execution_gate_raw_request_blocked",
    ):
        cached_query(object(), 5)
    assert native_calls == []
    assert replacement_calls == []


def test_official_simnow_legacy_settlement_requires_typed_admission() -> None:
    native_calls = []
    td_front, md_front = official_simnow_fronts("set1_group1")

    class Api:
        def ReqSettlementInfoConfirm(self, _field, _request_id):
            native_calls.append("settlement")
            return 0

    client = TraderClient(td_front, "9999", "account", "secret", auto_settlement_confirm=False)
    client._api = Api()
    _read_ready(client)
    client._session_native_api = client._api
    client._session_native_front = client._bound_front
    feed = CtpRequestDataFuture(
        broker_id="9999",
        user_id="account",
        password="secret",
        td_front=td_front,
        md_front=md_front,
        ctp_env_profile="set1_group1",
        auto_settlement_confirm=False,
    )
    feed._trader = client
    capability = _core_capability()
    feed.configure_execution_gate(capability)

    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_simnow_execution_not_admitted",
    ):
        _settlement_authorization(client, capability, environment_profile=feed.ctp_env_profile)
    assert native_calls == []
    assert client.get_request_counts()["settlement_confirm"] == 0


def test_managed_settlement_timeout_cannot_resubmit_same_connection() -> None:
    native_calls = []
    client = TraderClient(
        "tcp://test",
        "9999",
        "account",
        "secret",
        auto_settlement_confirm=False,
    )
    client._api = SimpleNamespace(
        ReqSettlementInfoConfirm=lambda *_args: native_calls.append("confirm") or 0
    )
    client = _read_ready(client)
    client._session_native_api = client._api
    client._session_native_front = client._bound_front
    client._settlement_state = "not_requested"
    capability = _core_capability()
    client.configure_execution_gate(capability)

    assert (
        client.confirm_settlement(
            timeout=0,
            _execution_capability=capability,
            _settlement_authorization=_settlement_authorization(client, capability),
            **_settlement_environment_kwargs(),
        )
        is False
    )
    assert (
        client.confirm_settlement(
            timeout=0,
            _execution_capability=capability,
            _settlement_authorization=_settlement_authorization(client, capability),
            **_settlement_environment_kwargs(),
        )
        is False
    )
    assert native_calls == ["confirm"]
    assert client.get_request_counts()["settlement_confirm"] == 1


def test_custom_front_settlement_requires_matching_readback_before_ready() -> None:
    native_calls = []
    query_calls = []
    client = TraderClient(
        "tcp://neutral-settlement.invalid:31001",
        "9999",
        "account",
        "secret",
        auto_settlement_confirm=False,
    )

    class Api:
        def ReqSettlementInfoConfirm(self, field, request_id):
            native_calls.append((field.BrokerID, field.InvestorID, request_id))
            _TraderSpi(client).OnRspSettlementInfoConfirm(
                SimpleNamespace(
                    BrokerID="9999",
                    InvestorID="account",
                    ConfirmDate="20260909",
                ),
                None,
                request_id,
                True,
            )
            return 0

        def ReqQrySettlementInfoConfirm(self, _field, request_id):
            query_calls.append(request_id)
            client._handle_query_callback(
                "settlement_confirmation",
                SimpleNamespace(
                    BrokerID="9999",
                    InvestorID="account",
                    ConfirmDate="20260909",
                ),
                None,
                request_id,
                True,
            )
            return 0

    client._api = Api()
    _read_ready(client)
    client._session_native_api = client._api
    client._session_native_front = client._bound_front
    capability = _core_capability()
    client.configure_execution_gate(capability)

    assert (
        client.confirm_settlement(
            timeout=0,
            _execution_capability=capability,
            _settlement_authorization=_settlement_authorization(client, capability),
            **_settlement_environment_kwargs(),
        )
        is True
    )

    state = client.get_session_state()
    assert native_calls == [("9999", "account", 2)]
    assert client.get_request_counts()["settlement_confirm"] == 1
    assert state["settlement_state"] == "confirmed"
    assert state["settlement_proof_source"] == "direct_confirmation"
    assert state["settlement_readback_verified"] is False
    assert state["trading_ready"] is False

    readback = client.verify_settlement_confirmation(timeout=0)

    state = client.get_session_state()
    assert readback.complete is True
    assert query_calls == [readback.request_id]
    assert native_calls == [("9999", "account", 2)]
    assert client.get_request_counts()["settlement_confirm"] == 1
    assert state["settlement_state"] == "confirmed"
    assert state["settlement_proof_source"] == "confirmation_query"
    assert state["settlement_readback_verified"] is True
    assert state["trading_ready"] is True


def test_managed_settlement_rejects_auto_confirmation_mode_before_write() -> None:
    native_calls = []
    client = TraderClient(
        "tcp://test",
        "9999",
        "account",
        "secret",
        auto_settlement_confirm=True,
    )
    client._api = SimpleNamespace(
        ReqSettlementInfoConfirm=lambda *_args: native_calls.append("confirm") or 0
    )
    client = _read_ready(client)
    client._session_native_api = client._api
    client._session_native_front = client._bound_front
    capability = _core_capability()
    client.configure_execution_gate(capability)

    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_execution_gate_auto_settlement_confirm_enabled",
    ):
        client.confirm_settlement(
            timeout=0,
            _execution_capability=capability,
            _settlement_authorization=_settlement_authorization(client, capability),
            **_settlement_environment_kwargs(),
        )
    assert native_calls == []
    assert client.get_request_counts()["settlement_confirm"] == 0


def test_auto_settlement_configuration_never_issues_implicit_terminal_write() -> None:
    client = TraderClient(
        "tcp://test",
        "9999",
        "account",
        "secret",
        auto_settlement_confirm=True,
    )
    native_calls = []
    client._api = SimpleNamespace(
        ReqSettlementInfoConfirm=lambda *_args: native_calls.append("confirm") or 0
    )
    _read_ready(client)

    assert client.wait_ready(timeout=0.01) is False
    state = client.get_session_state()
    assert state["read_only_ready"] is True
    assert state["trading_ready"] is False
    assert state["settlement_state"] == "not_requested"
    assert state["request_counts"]["settlement_confirm"] == 0
    assert native_calls == []


def test_reentrant_start_revokes_managed_proof_before_rejecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    feed, client, native_calls = _execution_ready_feed()
    capability = _core_capability()
    feed.configure_execution_gate(capability)
    cached_insert = client.api.ReqOrderInsert
    monkeypatch.setattr(client_module, "_check_native_module", lambda: None)

    with pytest.raises(RuntimeError, match="ctp_trader_client_already_started"):
        client.start(block=False)

    state = client.get_execution_gate_state()
    assert state["armed"] is False
    assert state["revocation_reason"] == "ctp_execution_gate_client_start"
    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_execution_gate_native_write_blocked",
    ):
        cached_insert(SimpleNamespace(InstrumentID="SA2609"), 4)
    assert native_calls == []


def test_cached_public_handle_stays_blocked_after_managed_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native_calls = []

    class Api:
        def RegisterSpi(self, _spi):
            return None

        def SubscribePrivateTopic(self, _mode):
            return None

        def SubscribePublicTopic(self, _mode):
            return None

        def RegisterFront(self, _front):
            return None

        def Init(self):
            return None

        def Join(self):
            return None

        def Release(self):
            return None

        def ReqOrderInsert(self, *_args):
            native_calls.append("insert")
            return 0

        def ReqQryOrder(self, *_args):
            native_calls.append("query")
            return 0

    api = Api()
    client = TraderClient(
        "tcp://test",
        "9999",
        "account",
        "secret",
        auto_settlement_confirm=False,
    )
    capability = _core_capability()
    client.configure_execution_gate(capability)
    public_api = client.api
    cached_insert = public_api.ReqOrderInsert
    cached_query = public_api.ReqQryOrder
    monkeypatch.setattr(client_module, "_check_native_module", lambda: None)
    monkeypatch.setattr(
        client_module,
        "CThostFtdcTraderApi",
        SimpleNamespace(CreateFtdcTraderApi=lambda _flow: api),
    )

    client.start(block=False)
    assert client.api is public_api
    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_execution_gate_native_write_blocked",
    ):
        cached_insert(object(), 1)
    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_execution_gate_raw_request_blocked",
    ):
        cached_query(object(), 2)
    assert native_calls == []
    client.stop()


def test_old_spi_callbacks_cannot_restore_state_after_api_swap() -> None:
    feed, client, native_calls = _execution_ready_feed()
    old_api = client._api
    old_spi = _TraderSpi(client, old_api)
    client._spi = old_spi
    capability = _core_capability()
    feed.configure_execution_gate(capability)

    client._api = SimpleNamespace(ReqQryOrder=lambda *_args: 0)
    client._settlement_state = "confirming"
    client._settlement_request_id = 99
    client._settlement_connection_generation = client._connection_generation
    client._settlement_account_fingerprint = client._account_fingerprint
    client._settlement_trading_day = client._trading_day
    connected = client._connected
    generation = client._connection_generation
    trading_day = client._trading_day

    old_spi.OnFrontDisconnected(1)
    old_spi.OnRspUserLogin(
        SimpleNamespace(
            FrontID=9,
            SessionID=9,
            TradingDay="20260910",
            MaxOrderRef="9",
        ),
        None,
        9,
        True,
    )
    old_spi.OnRspSettlementInfoConfirm(
        SimpleNamespace(
            BrokerID="9999",
            InvestorID="account",
            ConfirmDate="20260909",
        ),
        None,
        99,
        True,
    )

    assert client._connected is connected
    assert client._connection_generation == generation
    assert client._trading_day == trading_day
    assert client._settlement_state == "confirming"
    assert client.get_execution_gate_state()["armed"] is False
    assert native_calls == []


def test_managed_feed_rejects_replaced_unmanaged_trader_client() -> None:
    feed, client, native_calls = _execution_ready_feed()
    capability = _core_capability()
    feed.configure_execution_gate(capability)

    replacement = _read_ready(
        TraderClient(
            "tcp://replacement",
            "9999",
            "account",
            "secret",
            auto_settlement_confirm=False,
        )
    )
    replacement._settlement_state = "confirmed"
    replacement._ready = True
    replacement._api = client._api
    feed._trader = replacement

    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_execution_gate_native_contract_unavailable",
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
    assert replacement.get_request_counts()["order_insert"] == 0


def test_query_result_accumulates_only_matching_request_and_terminal_packet() -> None:
    client = _read_ready(TraderClient("tcp://test", "9999", "account", "secret"))

    class Api:
        def ReqQryOrder(self, _field, request_id):
            client._handle_query_callback("orders", {"OrderSysID": "A"}, None, request_id, False)
            client._handle_query_callback("orders", {"OrderSysID": "B"}, None, request_id, True)
            return 0

    client._api = Api()
    result = client.query_orders_result(timeout=0.01)

    assert result.complete is True
    assert [row["OrderSysID"] for row in result.records] == ["A", "B"]
    assert result.request_id == 2 and result.connection_generation == 1
    assert result.evidence_complete is True
    counts = client.get_request_counts()
    assert counts["query_orders"] == 1
    assert counts["settlement_confirm"] == 0
    assert counts["order_insert"] == 0
    assert counts["order_action"] == 0


def test_instrument_query_exposes_expiry_without_inventing_trading_day_ranking() -> None:
    client = _read_ready(TraderClient("tcp://test", "9999", "account", "secret"))

    class Api:
        def ReqQryInstrument(self, _field, request_id):
            client._handle_query_callback(
                "instruments",
                SimpleNamespace(InstrumentID="SA601", ExpireDate="20260115"),
                None,
                request_id,
                True,
            )
            return 0

    client._api = Api()
    result = client.query_instruments_result(timeout=0.01)
    row = result.records[0]
    assert result.complete is True and row["expiry_date"] == "20260115"
    assert row["trading_days_to_expiry"] is None
    assert row["remaining_trading_days"] is None
    assert row["trading_calendar_evidence_complete"] is False
    assert row["ranking_trading_day"] is None
    assert row["prior_trading_day_volume"] is None
    assert row["prior_trading_day_open_interest"] is None
    assert row["prior_day_ranking_evidence_complete"] is False


def test_instrument_query_submits_exact_product_filter() -> None:
    client = _read_ready(TraderClient("tcp://test", "9999", "account", "secret"))
    submitted = {}

    class Api:
        def ReqQryInstrument(self, field, request_id):
            submitted["instrument_id"] = field.InstrumentID
            submitted["exchange_id"] = field.ExchangeID
            submitted["product_id"] = field.ProductID
            client._handle_query_callback(
                "instruments",
                {"InstrumentID": "SA601", "ProductID": "SA"},
                None,
                request_id,
                True,
            )
            return 0

    client._api = Api()
    result = client.query_instruments_result(
        exchange_id="CZCE",
        product_id="SA",
        timeout=0.01,
    )

    assert result.complete is True
    assert submitted == {
        "instrument_id": "",
        "exchange_id": "CZCE",
        "product_id": "SA",
    }
    assert client.get_request_counts()["query_instruments"] == 1


def test_instrument_product_filter_fails_closed_when_native_field_is_not_writable(
    monkeypatch,
) -> None:
    class FieldWithoutProductID:
        def __setattr__(self, name, value):
            if name == "ProductID":
                raise AttributeError("ProductID is unavailable")
            super().__setattr__(name, value)

    client = _read_ready(TraderClient("tcp://test", "9999", "account", "secret"))
    client._api = SimpleNamespace(
        ReqQryInstrument=lambda *_args: pytest.fail("unfiltered native query submitted")
    )
    monkeypatch.setattr(client_module, "CThostFtdcQryInstrumentField", FieldWithoutProductID)

    result = client.query_instruments_result(product_id="SA", timeout=0.01)

    assert result.complete is False
    assert result.unsupported is True
    assert result.error_code == -3
    assert result.error_message == "native_instrument_filter_unsupported:ProductID"
    assert client.get_request_counts()["query_instruments"] == 0


def test_instrument_product_filter_is_forwarded_by_typed_and_public_feed_proxies() -> None:
    seen = []

    class Trader:
        is_read_only_ready = True
        auto_settlement_confirm = False

        @staticmethod
        def query_instruments_result(**kwargs):
            seen.append(kwargs)
            return _result(
                "instruments",
                ({"InstrumentID": "SA601", "ProductID": "SA"},),
            )

    feed = CtpRequestDataFuture()
    feed._trader = Trader()

    typed_result = feed.query_instruments_result(
        exchange_id="CZCE",
        product_id="SA",
        timeout=2,
    )
    public_result = feed.get_instruments(
        exchange_id="CZCE",
        product_id="SA",
        timeout=3,
    )

    assert typed_result.complete is True
    assert public_result.get_status() is True
    assert seen == [
        {
            "instrument_id": "",
            "exchange_id": "CZCE",
            "product_id": "SA",
            "timeout": 2,
        },
        {
            "instrument_id": "",
            "exchange_id": "CZCE",
            "product_id": "SA",
            "timeout": 3,
        },
    ]


def test_instrument_feed_proxies_preserve_legacy_query_when_filter_is_omitted() -> None:
    seen = []

    class LegacyTrader:
        is_read_only_ready = True
        auto_settlement_confirm = False

        @staticmethod
        def query_instruments_result(*, instrument_id, exchange_id, timeout):
            seen.append(
                {
                    "instrument_id": instrument_id,
                    "exchange_id": exchange_id,
                    "timeout": timeout,
                }
            )
            return _result("instruments", ())

    feed = CtpRequestDataFuture()
    feed._trader = LegacyTrader()

    typed_result = feed.query_instruments_result(exchange_id="CZCE", timeout=2)
    public_result = feed.get_instruments(exchange_id="CZCE", timeout=3)

    assert typed_result.complete is True
    assert public_result.get_status() is True
    assert seen == [
        {"instrument_id": "", "exchange_id": "CZCE", "timeout": 2},
        {"instrument_id": "", "exchange_id": "CZCE", "timeout": 3},
    ]


def test_query_timeout_and_late_callback_never_become_empty_success() -> None:
    client = _read_ready(TraderClient("tcp://test", "9999", "account", "secret"))
    client._api = SimpleNamespace(ReqQryTradingAccount=lambda _field, _request_id: 0)

    result = client.query_account_result(timeout=0)
    assert result.complete is False and result.timed_out is True and result.records == ()

    client._handle_query_callback("account", {"Balance": 1}, None, result.request_id, True)
    refreshed = client.get_query_result(result.request_id)
    assert refreshed is not None
    assert refreshed.complete is False and refreshed.late_callback_count == 1
    assert refreshed.records == ()


def test_query_callback_detaches_reused_native_record_objects() -> None:
    client = _read_ready(TraderClient("tcp://test", "9999", "account", "secret"))

    class Record:
        OrderSysID = "A"

    record = Record()

    class Api:
        def ReqQryOrder(self, _field, request_id):
            client._handle_query_callback("orders", record, None, request_id, False)
            record.OrderSysID = "B"
            client._handle_query_callback("orders", record, None, request_id, True)
            return 0

    client._api = Api()
    result = client.query_orders_result(timeout=0.01)
    assert [row.OrderSysID for row in result.records] == ["A", "B"]


def test_query_callback_after_terminal_packet_is_counted_as_late() -> None:
    client = _read_ready(TraderClient("tcp://test", "9999", "account", "secret"))

    class Api:
        def ReqQryOrder(self, _field, request_id):
            client._handle_query_callback(
                "orders", {"OrderSysID": "terminal"}, None, request_id, True
            )
            client._handle_query_callback("orders", {"OrderSysID": "late"}, None, request_id, True)
            return 0

    client._api = Api()
    result = client.query_orders_result(timeout=0.01)
    assert [row.OrderSysID for row in result.records] == ["terminal"]
    assert result.complete is True and result.late_callback_count == 1


def test_old_generation_query_callback_is_orphaned() -> None:
    client = _read_ready(TraderClient("tcp://test", "9999", "account", "secret"))

    class Api:
        def ReqQryInvestorPosition(self, _field, request_id):
            client._connection_generation += 1
            client._handle_query_callback(
                "positions", {"InstrumentID": "IF"}, None, request_id, True
            )
            return 0

    client._api = Api()
    result = client.query_positions_result(timeout=0)
    assert result.complete is False and result.timed_out is True
    assert result.records == ()
    assert client._orphan_query_callbacks[-1]["request_id"] == result.request_id


def test_read_only_login_cannot_insert_or_cancel_and_counts_zero_writes() -> None:
    client = _read_ready(
        TraderClient("tcp://test", "9999", "account", "secret", auto_settlement_confirm=False)
    )
    calls = []
    client._api = SimpleNamespace(
        ReqOrderInsert=lambda *_args: calls.append("insert") or 0,
        ReqOrderAction=lambda *_args: calls.append("cancel") or 0,
    )
    feed = CtpRequestDataFuture(
        queue.Queue(),
        broker_id="9999",
        user_id="account",
        td_front="tcp://test-td",
        md_front="tcp://test-md",
        auto_settlement_confirm=False,
    )
    feed._trader = client

    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_execution_gate_capability_required",
    ):
        feed.make_order("IF2506", 1, 3500, "buy-limit", time_in_force="GFD")
    with pytest.raises(
        client_module.CtpExecutionGateError,
        match="ctp_execution_gate_capability_required",
    ):
        feed.cancel_order("IF2506", order_id="SYS")
    assert calls == []
    assert client.get_request_counts().get("order_insert", 0) == 0
    assert client.get_request_counts().get("order_action", 0) == 0


def test_complete_empty_account_query_fails_account_snapshot() -> None:
    class Trader:
        is_read_only_ready = True
        auto_settlement_confirm = False

        @staticmethod
        def query_account_result(timeout=5):
            return _result("account", ())

    feed = CtpRequestDataFuture(
        queue.Queue(),
        broker_id="9999",
        user_id="account",
        td_front="tcp://test-td",
        md_front="tcp://test-md",
    )
    feed._trader = Trader()
    response = feed.get_account()
    assert response.get_status() is False
    assert response.get_data() == []
    assert response.get_extra_data()["query_complete"] is True
    assert response.get_extra_data()["account_snapshot_complete"] is False
