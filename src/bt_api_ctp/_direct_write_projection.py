"""Pure projection of native CTP order/trade/error returns (CTP-Q02-03 / 5.2).

``project_ctp_execution_event`` turns one native return snapshot into a
neutral :class:`~bt_api_base.direct_write_protocol.DirectExecutionEvent` row.
It reads nothing but its arguments: no provider state, no locks, no native
objects, no clock.  It moved here from ``direct_write_provider.py`` so the
conversion can be read and tested on its own; ``direct_write_provider``
re-exports the same function and helper objects under the old names.

The helpers ``_text`` / ``_number`` / ``_int_or_none`` are also used elsewhere
in ``direct_write_provider``; they are defined here once and re-exported there
(no second copy).  ``_order_status`` is only used by the projection.
"""

from __future__ import annotations

from typing import Any

from bt_api_base.direct_write_protocol import (
    DirectExecutionEvent,
    DirectExecutionEventKind,
    DirectOrderStatus,
    NativeOrderIdentity,
)

CTP_DIRECT_WRITE_EXCHANGE = "CTP___FUTURE"

DIRECTION_FLAG = {"0": "buy", "1": "sell"}
OFFSET_FLAG = {
    "0": "open",
    "1": "close",
    "2": "close",  # force close
    "3": "close_today",
    "4": "close_yesterday",
    "5": "close",  # force off
    "6": "close",  # local force close
}


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    return str(value).strip()


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    # CTP reports DBL_MAX for unset prices.
    if abs(number) > 1e300:
        return None
    return number


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _order_status(snapshot: dict[str, Any]) -> DirectOrderStatus:
    submit_status = _text(snapshot.get("OrderSubmitStatus"))
    status = _text(snapshot.get("OrderStatus"))
    traded = _number(snapshot.get("VolumeTraded")) or 0.0
    if submit_status == "4":  # insert rejected
        return DirectOrderStatus.REJECTED
    if status == "0":  # all traded
        return DirectOrderStatus.FILLED
    if status == "1":  # part traded, queueing
        return DirectOrderStatus.PARTIALLY_FILLED
    if status in ("2", "5"):  # part traded not queueing / canceled
        return DirectOrderStatus.CANCELLED
    if status == "4":  # no trade, not queueing
        return DirectOrderStatus.CANCELLED if traded == 0 else DirectOrderStatus.PARTIALLY_FILLED
    if status == "3":  # no trade, queueing
        return DirectOrderStatus.ACCEPTED
    if status in ("a", "b", "c"):  # unknown / not touched / touched
        return DirectOrderStatus.SUBMITTED
    return DirectOrderStatus.UNKNOWN


def project_ctp_execution_event(
    kind: str, snapshot: dict[str, Any], *, sequence: int
) -> DirectExecutionEvent | None:
    """Convert one native return snapshot into a neutral event (or ``None``)."""

    symbol = _text(snapshot.get("InstrumentID"))
    if not symbol:
        return None
    order_ref = _text(snapshot.get("OrderRef")) or None
    exchange_id = _text(snapshot.get("ExchangeID"))
    trading_day = _text(snapshot.get("TradingDay")) or _text(snapshot.get("_trading_day")) or None
    generation = _int_or_none(snapshot.get("_connection_generation"))
    order_sys_id = _text(snapshot.get("OrderSysID")) or None
    # CTP matches cancels on the exact venue string (right-aligned with
    # spaces); keep it verbatim next to the display form.
    raw_sys = snapshot.get("OrderSysID")
    order_sys_id_raw = (
        str(raw_sys).rstrip("\x00") if raw_sys not in (None, "") and order_sys_id else None
    )
    fields: dict[str, Any] = {"order_ref": order_ref, "exchange_id": exchange_id or None}
    if trading_day:
        fields["trading_day"] = trading_day
    if kind == "order":
        front_id = _int_or_none(snapshot.get("FrontID"))
        session_id = _int_or_none(snapshot.get("SessionID"))
        fields.update(front_id=front_id, session_id=session_id)
        if order_sys_id:
            fields["order_sys_id"] = order_sys_id
            if order_sys_id_raw:
                fields["order_sys_id_raw"] = order_sys_id_raw
        total = _number(snapshot.get("VolumeTotalOriginal"))
        traded = _number(snapshot.get("VolumeTraded"))
        return DirectExecutionEvent(
            kind=DirectExecutionEventKind.ORDER,
            exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
            symbol=symbol,
            identity=NativeOrderIdentity(
                exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
                client_order_id=order_ref,
                fields=fields,
                session_generation=generation,
            ),
            exchange_order_id=order_sys_id,
            status=_order_status(snapshot),
            side=DIRECTION_FLAG.get(_text(snapshot.get("Direction"))),
            offset=OFFSET_FLAG.get(_text(snapshot.get("CombOffsetFlag"))[:1]),
            order_qty=total,
            filled_qty=traded,
            remaining_qty=_number(snapshot.get("VolumeTotal")),
            limit_price=_number(snapshot.get("LimitPrice")),
            trading_day=trading_day,
            raw_status=f"{_text(snapshot.get('OrderSubmitStatus'))}/{_text(snapshot.get('OrderStatus'))}",
            error_message=_text(snapshot.get("StatusMsg")) or None,
            session_generation=generation,
            sequence=sequence,
        )
    if kind == "trade":
        if order_sys_id:
            fields["order_sys_id"] = order_sys_id
            if order_sys_id_raw:
                fields["order_sys_id_raw"] = order_sys_id_raw
        trade_date = _text(snapshot.get("TradeDate"))
        trade_time = _text(snapshot.get("TradeTime"))
        return DirectExecutionEvent(
            kind=DirectExecutionEventKind.TRADE,
            exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
            symbol=symbol,
            identity=NativeOrderIdentity(
                exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
                client_order_id=order_ref,
                fields=fields,
                session_generation=generation,
            ),
            exchange_order_id=order_sys_id,
            side=DIRECTION_FLAG.get(_text(snapshot.get("Direction"))),
            offset=OFFSET_FLAG.get(_text(snapshot.get("OffsetFlag"))[:1]),
            trade_id=_text(snapshot.get("TradeID")) or None,
            trade_price=_number(snapshot.get("Price")),
            trade_qty=_number(snapshot.get("Volume")),
            trade_time=f"{trade_date} {trade_time}".strip() or None,
            trading_day=trading_day,
            session_generation=generation,
            sequence=sequence,
        )
    if kind in ("order_insert_error", "order_action_error"):
        error_code = snapshot.get("_error_code")
        message = _text(snapshot.get("_error_message")) or None
        if kind == "order_insert_error" and snapshot.get("_source") == "OnRspOrderInsert":
            # CThostFtdcInputOrderField has no FrontID/SessionID, so the error
            # alone cannot name the order (OrderRef is unique only within one
            # session).  OnRspOrderInsert answers this session's own request,
            # so this session's login FrontID/SessionID complete the order key.
            # OnErrRtnOrderInsert arrives on the private flow, which other
            # sessions of the account share: it is left without them.
            front_id = _int_or_none(snapshot.get("_login_front_id"))
            session_id = _int_or_none(snapshot.get("_login_session_id"))
            if front_id is not None and session_id is not None:
                fields.update(front_id=front_id, session_id=session_id)
        if kind == "order_action_error":
            fields.update(
                front_id=_int_or_none(snapshot.get("FrontID")),
                session_id=_int_or_none(snapshot.get("SessionID")),
            )
            if order_sys_id:
                fields["order_sys_id"] = order_sys_id
            if order_sys_id_raw:
                fields["order_sys_id_raw"] = order_sys_id_raw
        return DirectExecutionEvent(
            kind=(
                DirectExecutionEventKind.ORDER_ERROR
                if kind == "order_insert_error"
                else DirectExecutionEventKind.CANCEL_ERROR
            ),
            exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
            symbol=symbol,
            identity=NativeOrderIdentity(
                exchange_name=CTP_DIRECT_WRITE_EXCHANGE,
                client_order_id=order_ref,
                fields=fields,
                session_generation=generation,
            ),
            exchange_order_id=order_sys_id,
            status=DirectOrderStatus.REJECTED if kind == "order_insert_error" else None,
            error_code=None if error_code in (None, 0) else str(error_code),
            error_message=message,
            trading_day=trading_day,
            session_generation=generation,
            sequence=sequence,
        )
    return None


__all__ = [
    "CTP_DIRECT_WRITE_EXCHANGE",
    "DIRECTION_FLAG",
    "OFFSET_FLAG",
    "project_ctp_execution_event",
]
