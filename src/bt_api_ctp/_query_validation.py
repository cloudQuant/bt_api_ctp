"""Stateless request and filter-shape validation for the CTP query service.

CTP-Q02-03 / 5.3: ``_validate_requests`` and ``_validate_futures_filter_shape``
plus the pure text/sequence predicates they need moved here from
``query_service.py``.  They look only at their arguments -- no session, no
route, no clock, no lock -- and return the same values / raise the same
exceptions as before.  ``query_service`` re-exports these names as the same
objects; ``_prepare``, ``_query_native``, ``_project_snapshot``, the cache,
the lease and the RLock stay owned by ``CtpProviderQueryService``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from bt_api_base.market_protocol import MarketInstrumentKey
from bt_api_base.query_protocol import MAX_QUERY_BATCH_REQUESTS, QueryRequest


def _valid_filter_text(value: Any) -> bool:
    if type(value) is not str or not value or value != value.strip() or not value.isprintable():
        return False
    try:
        return len(value.encode("utf-8", errors="strict")) <= 256
    except UnicodeEncodeError:
        return False


def _valid_text_sequence(value: Any, *, nonempty: bool) -> bool:
    if type(value) not in (tuple, list) or (nonempty and not value):
        return False
    return bool(all(_valid_filter_text(item) for item in value) and len(set(value)) == len(value))


def _validate_requests(requests: Sequence[QueryRequest]) -> tuple[QueryRequest, ...]:
    if isinstance(requests, (str, bytes)) or not isinstance(requests, Sequence):
        raise TypeError("requests must be a sequence of QueryRequest values")
    items = tuple(requests)
    if not 1 <= len(items) <= MAX_QUERY_BATCH_REQUESTS:
        raise ValueError("requests exceed the published query batch bounds")
    if any(type(item) is not QueryRequest for item in items):
        raise TypeError("requests must contain exact QueryRequest values")
    refs = tuple(item.request_ref for item in items)
    if len(set(refs)) != len(refs):
        raise ValueError("request_ref values must be unique within a query batch")
    return items


def _validate_futures_filter_shape(
    family: str,
    filters: Mapping[str, Any],
) -> str | None:
    """Validate the complete neutral futures filter shape before dispatch."""

    shared = {"environment", "trading_day", "venues"}
    expected = {
        "futures_session": shared | {"require_active_session"},
        "futures_catalog": shared | {"products", "instruments", "contract_kinds"},
        "futures_product_universe": shared | {"products"},
        "futures_quotes": shared
        | {
            "products",
            "instruments",
            "contract_kinds",
            "required_quote_fields",
            "required_open_interest_unit",
            "required_volume_unit",
            "required_volume_semantics",
        },
        "futures_depth": shared
        | {
            "products",
            "instruments",
            "contract_kinds",
            "depth_levels",
            "required_depth_volume_unit",
        },
    }.get(family)
    if expected is None:
        return "unsupported_family_schema"
    if not isinstance(filters, Mapping) or set(filters) != expected:
        return "unsupported_query_filter"
    if not _valid_filter_text(filters.get("environment")):
        return "invalid_query_filter_value"

    trading_day = filters.get("trading_day")
    if trading_day is not None:
        if type(trading_day) is not str:
            return "invalid_query_filter_value"
        try:
            parsed_day = date.fromisoformat(trading_day)
        except ValueError:
            return "invalid_query_filter_value"
        if parsed_day.isoformat() != trading_day:
            return "invalid_query_filter_value"

    venues = filters.get("venues")
    if venues is not None and not _valid_text_sequence(venues, nonempty=True):
        return "invalid_query_filter_value"

    if family == "futures_session":
        if type(filters.get("require_active_session")) is not bool:
            return "invalid_query_filter_value"
        return None

    from bt_api_base.futures_market_protocol import (
        FuturesProductKey,
        FuturesQuantityUnit,
        FuturesVolumeSemantics,
    )

    products = filters.get("products")
    if products is not None:
        if type(products) not in (tuple, list) or not products:
            return "invalid_query_filter_value"
        try:
            product_rows = tuple(FuturesProductKey.from_dict(item) for item in products)
        except Exception:
            return "invalid_query_filter_value"
        product_ids = tuple((item.venue, item.product_id) for item in product_rows)
        if len(set(product_ids)) != len(product_ids):
            return "invalid_query_filter_value"
        if venues is not None and any(item.venue not in venues for item in product_rows):
            return "invalid_query_filter_value"

    if family == "futures_product_universe":
        return None

    instruments = filters.get("instruments")
    if instruments is not None:
        if type(instruments) not in (tuple, list) or not instruments:
            return "invalid_query_filter_value"
        try:
            instrument_rows = tuple(MarketInstrumentKey.from_dict(item) for item in instruments)
        except Exception:
            return "invalid_query_filter_value"
        identities = tuple(
            (
                item.provider,
                item.venue,
                item.environment,
                item.product_type,
                item.instrument_id,
                item.native_symbol,
            )
            for item in instrument_rows
        )
        if len(set(identities)) != len(identities):
            return "invalid_query_filter_value"
        if any(
            item.provider != "ctp" or item.environment != filters["environment"]
            for item in instrument_rows
        ):
            return "invalid_query_filter_value"
        if venues is not None and any(item.venue not in venues for item in instrument_rows):
            return "invalid_query_filter_value"

    kinds = filters.get("contract_kinds")
    if not _valid_text_sequence(kinds, nonempty=True) or any(
        item not in {"future", "option"} for item in kinds
    ):
        return "invalid_query_filter_value"

    if family == "futures_quotes":
        quote_fields = filters.get("required_quote_fields")
        allowed_fields = {
            "last_price",
            "open_interest",
            "volume",
            "bid_price",
            "bid_volume",
            "ask_price",
            "ask_volume",
        }
        if not _valid_text_sequence(quote_fields, nonempty=True) or any(
            item not in allowed_fields for item in quote_fields
        ):
            return "invalid_query_filter_value"
        for name in ("required_open_interest_unit", "required_volume_unit"):
            value = filters.get(name)
            if value is not None and (
                type(value) is not str
                or value
                not in {item.value for item in FuturesQuantityUnit if item.value != "unknown"}
            ):
                return "invalid_query_filter_value"
        value = filters.get("required_volume_semantics")
        if value is not None and (
            type(value) is not str
            or value
            not in {item.value for item in FuturesVolumeSemantics if item.value != "unknown"}
        ):
            return "invalid_query_filter_value"
    elif family == "futures_depth":
        levels = filters.get("depth_levels")
        if type(levels) is not int or not 1 <= levels <= 1000:
            return "invalid_query_filter_value"
        value = filters.get("required_depth_volume_unit")
        if value is not None and (
            type(value) is not str
            or value not in {item.value for item in FuturesQuantityUnit if item.value != "unknown"}
        ):
            return "invalid_query_filter_value"
    return None


__all__ = [
    "_validate_futures_filter_shape",
    "_validate_requests",
    "_valid_filter_text",
    "_valid_text_sequence",
]
