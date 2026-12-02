"""CTP native ``ExchangeID`` / ``InstrumentID`` identity of a Gateway return row.

The two values identify which contract a native order or trade row belongs to.
This module owns their parsing; it does not read a session, authenticate a
source, build a neutral ``MarketInstrumentKey``, or decide whether the account
may trade the venue. Those remain with the caller.

``parse_return_row_identity`` reproduces, value for value, the parsing the SDK
applied before iteration 12, including how the two fields are read. It is
deliberately stricter than ``gateway_return_projection._text``: the row must
support subscripting, ``bytes`` are refused, an embedded NUL is refused, and
only a trailing NUL and surrounding whitespace are removed before the remaining
text must be printable, bounded and exact. The two parsers serve different
callers and are not interchangeable.
"""

from __future__ import annotations

from typing import Any

_MAX_CHARS = 256
_MAX_UTF8_BYTES = 256


class CtpReturnIdentityError(ValueError):
    """The row does not carry two usable native identity values.

    It carries no field name or value, so a caller may project it into its own
    finite failure without leaking native content.
    """


def _field(row: Any, name: str) -> object:
    # The SDK read these through subscripting; an attribute-only row was
    # refused. Keep that exact access rule rather than accepting a wider
    # set of row shapes.
    return row[name]


def _identity_text(value: object) -> str:
    """One native identity value under the exact SDK input rules."""
    if type(value) is not str:
        raise CtpReturnIdentityError
    text = value.rstrip("\x00").strip()
    if not text or len(text) > _MAX_CHARS or text != text.strip() or not text.isprintable():
        raise CtpReturnIdentityError
    try:
        if len(text.encode("utf-8", errors="strict")) > _MAX_UTF8_BYTES:
            raise CtpReturnIdentityError
    except UnicodeError:
        raise CtpReturnIdentityError from None
    return text


def parse_return_row_identity(row: Any) -> tuple[str, str]:
    """Return ``(ExchangeID, InstrumentID)`` of a native return row.

    Raises :class:`CtpReturnIdentityError` when either value is missing, is not
    ``str``, or fails the text rules above. The order of the two fields is the
    CTP native field order; it is not the caller's neutral key order.
    """
    exchange = _identity_text(_field(row, "ExchangeID"))
    instrument = _identity_text(_field(row, "InstrumentID"))
    return exchange, instrument


__all__ = ["CtpReturnIdentityError", "parse_return_row_identity"]
