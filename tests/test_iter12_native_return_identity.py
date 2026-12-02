"""Native return-row identity parsing (iteration 12, M01).

These tests pin the provider's own contract. They are offline source evidence
only: nothing here reads a live row, attests a source, or builds a neutral key.
"""

import pytest

from bt_api_ctp.native_return_identity import CtpReturnIdentityError, parse_return_row_identity


class _SubscriptOnly:
    """The row shape the SDK always read: subscriptable, no attributes."""

    def __init__(self, **values):
        self._values = values

    def __getitem__(self, name):
        return self._values[name]


class _AttributeOnly:
    __slots__ = ("ExchangeID", "InstrumentID")

    def __init__(self, exchange, instrument):
        self.ExchangeID, self.InstrumentID = exchange, instrument


def test_returns_native_field_order_exchange_then_instrument():
    assert parse_return_row_identity({"InstrumentID": "au2612", "ExchangeID": "SHFE"}) == (
        "SHFE",
        "au2612",
    )
    assert parse_return_row_identity(_SubscriptOnly(ExchangeID="SHFE", InstrumentID="au2612")) == (
        "SHFE",
        "au2612",
    )


@pytest.mark.parametrize(
    "row",
    [
        {"InstrumentID": "au2612", "ExchangeID": "SHFE"},
        {"ExchangeID": "SHFE", "InstrumentID": "au2612"},
        _SubscriptOnly(ExchangeID="SHFE", InstrumentID="au2612"),
    ],
)
def test_accepts_subscriptable_rows_regardless_of_key_order(row):
    assert parse_return_row_identity(row) == ("SHFE", "au2612")


def test_removes_only_a_trailing_nul_and_surrounding_whitespace():
    assert parse_return_row_identity(
        {"InstrumentID": "au2612\x00\x00", "ExchangeID": " SHFE\x00"}
    ) == ("SHFE", "au2612")


@pytest.mark.parametrize(
    "value",
    [
        "au\x002612",  # embedded NUL
        "\x00au2612",
        "",
        "   ",
        "a" * 257,
        "合" * 86,  # 258 UTF-8 bytes
        "😀" * 65,  # 260 UTF-8 bytes
        "au2612\u200b",
        "au2612\ud800",  # unpaired surrogate cannot encode
    ],
)
def test_refuses_text_that_fails_the_identity_rules(value):
    for row in (
        {"InstrumentID": value, "ExchangeID": "SHFE"},
        {"InstrumentID": "au2612", "ExchangeID": value},
    ):
        with pytest.raises(CtpReturnIdentityError):
            parse_return_row_identity(row)


def test_accepts_text_at_both_length_bounds():
    assert (
        parse_return_row_identity({"InstrumentID": "a" * 256, "ExchangeID": "SHFE"})[1] == "a" * 256
    )
    assert (
        parse_return_row_identity({"InstrumentID": "合" * 85, "ExchangeID": "SHFE"})[1] == "合" * 85
    )


@pytest.mark.parametrize(
    "value", [b"au2612", b"au2612\x00", None, 123, 1.5, True, ["au2612"], ("au2612",)]
)
def test_refuses_every_non_str_value_including_bytes(value):
    for row in (
        {"InstrumentID": value, "ExchangeID": "SHFE"},
        {"InstrumentID": "au2612", "ExchangeID": value},
    ):
        with pytest.raises(CtpReturnIdentityError):
            parse_return_row_identity(row)


@pytest.mark.parametrize(
    "row",
    [
        {},
        {"InstrumentID": "au2612"},
        {"ExchangeID": "SHFE"},
        None,
        5,
        "au2612",
        ["au2612"],
        object(),
        _AttributeOnly("SHFE", "au2612"),  # attributes alone were never a readable row
    ],
)
def test_refuses_rows_without_both_subscriptable_fields(row):
    with pytest.raises(Exception):  # noqa: B017 - the caller maps any failure to its own code
        parse_return_row_identity(row)


def test_error_carries_no_field_name_or_value():
    # An unpaired surrogate is refused by the UTF-8 rule and is the kind of
    # native content a caller must never find in an error.
    secret = "secret-token\ud800/private/path"
    with pytest.raises(CtpReturnIdentityError) as caught:
        parse_return_row_identity({"InstrumentID": secret, "ExchangeID": "SHFE"})
    assert str(caught.value) == ""
    assert caught.value.args == ()
    assert "secret-token" not in repr(caught.value)


def test_parsing_does_not_mutate_the_row():
    row = {"InstrumentID": " au2612\x00", "ExchangeID": " SHFE\x00"}
    before = dict(row)
    assert parse_return_row_identity(row) == ("SHFE", "au2612")
    assert row == before
