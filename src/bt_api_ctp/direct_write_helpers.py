"""Ticket DTOs, position-row projection, and query filter helpers for CTP direct write provider.

Split from ``direct_write_provider.py`` so pure ticket dataclasses, position-row
anomaly validation, and query filter validators stay separated from order/settlement
lifecycle management.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from bt_api_base.direct_cancel_protocol import PreparedCancelRequest
from bt_api_base.direct_place_protocol import PreparedPlaceRequest
from bt_api_base.direct_write_protocol import (
    DirectPositionFact,
    DirectWriteError,
    SettlementObservation,
    SettlementStatus,
)

from bt_api_ctp._direct_write_projection import _text


@dataclass(repr=False)
class _SettlementObservationTicket:
    observation: SettlementObservation
    status: SettlementStatus
    observation_id: str
    trader: Any
    binding: Any
    result: Any
    api: Any
    spi: Any
    epoch: int
    pid: int
    expires_at: float
    consumed: bool = False


@dataclass(repr=False)
class _PreparedCancelTicket:
    prepared: PreparedCancelRequest
    digest: str
    trader: Any
    api: Any
    spi: Any
    session: tuple[Any, ...]
    owner_thread: threading.Thread
    pid: int


@dataclass(repr=False)
class _PreparedPlaceTicket:
    prepared: PreparedPlaceRequest
    digest: str
    trader: Any
    api: Any
    spi: Any
    session: tuple[Any, ...]
    owner_thread: threading.Thread
    pid: int


_ACTIVE_ORDER_STATUS = frozenset({"1", "3", "a", "b", "c"})
#: Every OrderStatus value CTP defines (THOST_FTDC_OST_*): the active
#: set above plus the four terminal states (0/2/4/5).  Anything else is a row
#: whose state cannot be interpreted (CTP-Q01-03).
_KNOWN_ORDER_STATUS = _ACTIVE_ORDER_STATUS | frozenset({"0", "2", "4", "5"})


def _row_value(row: Any, name: str) -> Any:
    if isinstance(row, dict):
        return row.get(name)
    return getattr(row, name, None)


def _row_mapping(row: Any) -> dict[str, Any]:
    if isinstance(row, dict):
        return dict(row)
    names = [name for name in dir(row) if name[:1].isupper()]
    return {name: getattr(row, name, None) for name in names}


def _float_or_none(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


_POSI_DIRECTION = {"1": "net", "2": "long", "3": "short"}


def _project_position_rows(
    rows: Any,
) -> tuple[tuple[DirectPositionFact, ...], tuple[str, ...]]:
    """Aggregate native position rows into neutral facts per symbol/venue/side.

    Zero rows are skipped.  The second value names rows that could not be
    projected although they may hold a position: unknown ``PosiDirection``,
    unreadable ``Position``, a negative ``Position`` (CTP never reports one,
    so the row cannot be trusted), or a missing ``InstrumentID`` together
    with a non-zero or unreadable quantity (the row could be the account's or
    the target's position).  Both readers block on these, so such a row can
    never make an account or instrument look flat (CTP-Q01-02).  A row with
    no instrument *and* a readable zero quantity cannot hide a position and
    is skipped.
    """
    totals: dict[tuple[str, str, str], list[float]] = {}
    anomalies: list[str] = []
    for row in rows:
        symbol = _text(_row_value(row, "InstrumentID"))
        venue = _text(_row_value(row, "ExchangeID"))
        side = _POSI_DIRECTION.get(_text(_row_value(row, "PosiDirection")))
        raw_quantity = _float_or_none(_row_value(row, "Position"))
        quantity = raw_quantity or 0.0
        if not symbol:
            if raw_quantity is None or quantity != 0:
                anomalies.append("position_row_instrument_missing")
            continue
        if raw_quantity is not None and quantity < 0:
            anomalies.append("position_row_quantity_negative")
            continue
        if side is None or quantity <= 0:
            if raw_quantity is None:
                anomalies.append("position_row_quantity_unreadable")
            elif side is None and quantity > 0:
                anomalies.append("position_row_direction_unknown")
            continue
        today = _float_or_none(_row_value(row, "TodayPosition"))
        bucket = totals.setdefault((symbol, venue, side), [0.0, 0.0, 0.0])
        bucket[0] += quantity
        if today is None:
            bucket[2] = 1.0  # split unknown for this key
        else:
            bucket[1] += min(max(today, 0.0), quantity)
    facts = tuple(
        DirectPositionFact(
            symbol=symbol,
            venue=venue or None,
            side=side,
            total=values[0],
            today=None if values[2] else values[1],
            yesterday=None if values[2] else values[0] - values[1],
        )
        for (symbol, venue, side), values in sorted(totals.items())
    )
    return facts, tuple(sorted(set(anomalies)))


_MAX_DROPPED_INSTRUMENTS_REPORTED = 32


def _valid_instrument_filter(value: Any) -> bool:
    # CTP InstrumentID is char[81]; combination ids contain spaces and '&'.
    return (
        type(value) is str
        and 0 < len(value) <= 80
        and value == value.strip()
        and value.isascii()
        and value.isprintable()
    )


def _valid_exchange_filter(value: Any) -> bool:
    # CTP ExchangeID is char[9]: SHFE, DCE, CZCE, CFFEX, INE, GFEX, ...
    return type(value) is str and 0 < len(value) <= 8 and value.isascii() and value.isalnum()


_MAX_PERMISSION_SYMBOLS = 32


def _permission_symbols(symbols: Any) -> tuple[str, ...]:
    """Unique, valid instrument ids in request order (bounded)."""
    if symbols is None or isinstance(symbols, (str, bytes, Mapping)):
        raise DirectWriteError("ctp_trading_permissions_symbols_invalid")
    try:
        items = tuple(symbols)
    except TypeError:
        raise DirectWriteError("ctp_trading_permissions_symbols_invalid") from None
    if not items:
        raise DirectWriteError("ctp_trading_permissions_symbols_invalid")
    if any(not _valid_instrument_filter(item) for item in items):
        raise DirectWriteError("ctp_trading_permissions_symbol_invalid")
    names = tuple(dict.fromkeys(items))
    if len(names) > _MAX_PERMISSION_SYMBOLS:
        raise DirectWriteError("ctp_trading_permissions_too_many_symbols")
    return names


def _permission_venues(exchange_ids: Any, names: tuple[str, ...]) -> dict[str, str]:
    """Caller-given order venue per requested symbol (empty values ignored)."""
    if exchange_ids is None:
        return {}
    if not isinstance(exchange_ids, Mapping):
        raise DirectWriteError("ctp_trading_permissions_exchange_invalid")
    venues: dict[str, str] = {}
    for symbol, venue in exchange_ids.items():
        if symbol not in names:
            raise DirectWriteError("ctp_trading_permissions_exchange_invalid")
        if venue in (None, ""):
            continue
        if not _valid_exchange_filter(venue):
            raise DirectWriteError("ctp_trading_permissions_exchange_invalid")
        venues[symbol] = venue
    return venues


def _query_blocker(result: Any, name: str, generation: Any) -> str | None:
    """``None`` when ``result`` is a complete query of the current session."""
    ok = (
        getattr(result, "complete", False) is True
        and getattr(result, "timed_out", False) is not True
        and getattr(result, "error_code", None) in (None, 0)
        and getattr(result, "connection_generation", generation) == generation
    )
    if ok:
        return None
    detail = "{}:{}:{}:{}".format(
        getattr(result, "error_code", None),
        "timeout" if getattr(result, "timed_out", False) else "",
        "complete" if getattr(result, "complete", False) else "partial",
        str(getattr(result, "error_message", "") or "")[:60],
    )
    return f"{name}_query_incomplete[{detail}]"


def _native_filter_evidence(
    result: Any, symbol: str, venue: str | None
) -> tuple[bool | None, str | None]:
    """Read the request-filter readback of a filtered query, if any.

    Returns ``(verified, blocker)``: evidence naming a *different* instrument or
    venue is a blocker; evidence without the filter is ``False``; no evidence
    at all is ``None``.  Local row filtering applies in every case.
    """
    source = getattr(result, "query_source", None)
    if source is None:
        return None, None
    try:
        filters = dict(getattr(source, "request_filters", ()) or ())
    except (TypeError, ValueError):
        return None, "positions_filter_evidence_unreadable"
    expected = {"InstrumentID": symbol}
    if venue is not None:
        expected["ExchangeID"] = venue
    verified = True
    for name, value in expected.items():
        if name not in filters:
            verified = False
        elif filters[name] != value:
            return None, "positions_filter_mismatch"
    return verified, None
