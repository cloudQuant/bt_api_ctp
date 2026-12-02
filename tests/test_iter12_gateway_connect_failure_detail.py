"""Narrow read-only CTP Gateway connect-failure diagnosis (iteration 12, M02).

The SDK keeps its exact-type source check and finite projection; the provider
owns this bounded, value-free category read. Nothing here attests a live
source, authorizes an account, or replaces real-account acceptance.
"""

import threading

import pytest

from bt_api_ctp.gateway_session import CtpGatewaySession


def _bare_session():
    """An exact ``CtpGatewaySession`` without running any native client."""
    session = object.__new__(CtpGatewaySession)
    session._state = "new"
    session._gateway_connect_failure_detail = "UNKNOWN"
    session._owner_pid = -1
    session._owner_thread = threading.current_thread()
    return session


@pytest.mark.parametrize("state", ["new", "starting", "connected", "closed"])
def test_detail_is_unknown_unless_the_connect_attempt_failed(state):
    session = _bare_session()
    session._state = state
    session._gateway_connect_failure_detail = "NATIVE_START_FAILED"
    assert session.gateway_connect_failure_detail() == "UNKNOWN"


def test_failed_connect_reports_only_the_locally_observed_category():
    session = _bare_session()
    session._state = "failed"
    for detail in (
        "FEED_FACTORY_FAILED",
        "FEED_PREFLIGHT_FAILED",
        "NATIVE_START_FAILED",
        "NATIVE_WAIT_FAILED",
        "READINESS_FALSE",
        "SCOPE_UNTRUSTED",
        "SESSION_BINDING_CHANGED",
    ):
        session._gateway_connect_failure_detail = detail
        assert session.gateway_connect_failure_detail() == detail


@pytest.mark.parametrize(
    "value",
    [
        "UNKNOWN",
        "secret /private/path native-payload",
        "native_start_failed",
        "",
        None,
        7,
        b"NATIVE_START_FAILED",
        ["NATIVE_START_FAILED"],
    ],
)
def test_failed_connect_keeps_unknown_for_unbounded_or_foreign_values(value):
    session = _bare_session()
    session._state = "failed"
    session._gateway_connect_failure_detail = value
    assert session.gateway_connect_failure_detail() == "UNKNOWN"


def test_detail_read_is_side_effect_free_and_never_raises():
    session = _bare_session()
    session._state = "failed"
    session._gateway_connect_failure_detail = "NATIVE_WAIT_FAILED"
    assert session.gateway_connect_failure_detail() == "NATIVE_WAIT_FAILED"
    # The read changes neither lifecycle state nor the retained category.
    assert session._state == "failed"
    assert session._gateway_connect_failure_detail == "NATIVE_WAIT_FAILED"
    # An unexpected internal shape reads UNKNOWN instead of raising.
    del session._gateway_connect_failure_detail
    assert session.gateway_connect_failure_detail() == "UNKNOWN"
    del session._state
    assert session.gateway_connect_failure_detail() == "UNKNOWN"
