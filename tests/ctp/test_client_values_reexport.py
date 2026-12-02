"""CTP-Q02-02 acceptance: lifecycle value types re-exported from ``ctp.client``.

The five frozen dataclasses moved to ``ctp/_client_values.py``; ``ctp.client``
must keep exposing the *same* objects and their ``complete`` semantics must be
unchanged (T08).
"""

from __future__ import annotations

import pytest

import bt_api_ctp.ctp._client_values as values
import bt_api_ctp.ctp.client as client

_VALUE_TYPES = (
    "CtpNativeJoinObservation",
    "CtpNativeJoinWaitResult",
    "CtpNativeStopReceipt",
    "CtpNativeStartupAttempt",
    "CtpNativeStartupStopReceipt",
)


@pytest.mark.parametrize("name", _VALUE_TYPES)
def test_old_and_new_imports_are_the_same_class(name):
    assert getattr(client, name) is getattr(values, name)


def test_stop_receipt_complete_requires_release_join_and_no_thread_and_no_timeout():
    complete = values.CtpNativeStopReceipt(
        connection_generation=3,
        join_required=True,
        join_completed=True,
        native_released=True,
        thread_alive=False,
        timed_out=False,
    )
    assert complete.complete is True
    # join not required -> join_completed irrelevant
    assert values.CtpNativeStopReceipt(3, False, False, True, False, False).complete is True
    # each failing dimension alone breaks completeness
    assert not values.CtpNativeStopReceipt(3, True, False, True, False, False).complete
    assert not values.CtpNativeStopReceipt(3, True, True, False, False, False).complete
    assert not values.CtpNativeStopReceipt(3, True, True, True, True, False).complete
    assert not values.CtpNativeStopReceipt(3, True, True, True, None, False).complete
    assert not values.CtpNativeStopReceipt(3, True, True, True, False, True).complete


def test_stop_receipt_is_frozen():
    receipt = values.CtpNativeStopReceipt(0, False, True, True, False, False)
    with pytest.raises(Exception):
        receipt.native_released = False  # type: ignore[misc]


def test_startup_stop_receipt_rejects_non_generation_zero_and_bad_types():
    binding = object()
    base = dict(
        api_attempt_id=None,
        outcome="preflight_no_owner",
        connection_generation=0,
        native_released=None,
        join_required=False,
        join_completed=True,
        thread_alive=False,
        timed_out=False,
        _client_binding=binding,
    )
    assert values.CtpNativeStartupStopReceipt(**base).complete is True
    # Non-zero generation can never be complete.
    assert not values.CtpNativeStartupStopReceipt(**{**base, "connection_generation": 1}).complete
    assert not values.CtpNativeStartupStopReceipt(
        **{**base, "connection_generation": True}
    ).complete
    # Wrong field types are rejected even when the outcome matches.
    assert not values.CtpNativeStartupStopReceipt(**{**base, "api_attempt_id": "x"}).complete
    assert not values.CtpNativeStartupStopReceipt(**{**base, "join_required": 0}).complete
    # ``api_created_released`` needs a 32-hex attempt id and a real release.
    released = dict(
        api_attempt_id="0123456789abcdef0123456789abcdef",
        outcome="api_created_released",
        connection_generation=0,
        native_released=True,
        join_required=False,
        join_completed=False,
        thread_alive=False,
        timed_out=False,
        _client_binding=binding,
    )
    assert values.CtpNativeStartupStopReceipt(**released).complete is True
    assert not values.CtpNativeStartupStopReceipt(
        **{**released, "api_attempt_id": "not-hex"}
    ).complete
    assert not values.CtpNativeStartupStopReceipt(**{**released, "native_released": False}).complete
    # Unconfirmed / uncertain outcomes are never complete.
    assert not values.CtpNativeStartupStopReceipt(
        **{**released, "outcome": "api_created_unconfirmed"}
    ).complete
    assert not values.CtpNativeStartupStopReceipt(
        **{**base, "outcome": "factory_uncertain"}
    ).complete


def test_startup_attempt_and_join_value_types_keep_their_fields():
    attempt = values.CtpNativeStartupAttempt("abc", "api_created", object())
    assert attempt.api_attempt_id == "abc" and attempt.phase == "api_created"
    observation = values.CtpNativeJoinObservation("returned", return_code=0)
    assert observation.state == "returned" and observation.return_code == 0
    result = values.CtpNativeJoinWaitResult(True, observation)
    assert result.join_call_finished is True and result.observation is observation


def test_client_module_does_not_own_a_second_copy_of_the_value_types():
    # The classes must not be defined twice (once per module); the client
    # module only binds aliases.
    import inspect

    assert inspect.getfile(client.CtpNativeStopReceipt) == inspect.getfile(
        values.CtpNativeStopReceipt
    )
    source = inspect.getsource(client)
    assert "class CtpNativeStopReceipt" not in source
