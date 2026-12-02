"""CTP native instrument-rule projection."""


def project_instrument_rules(row, *, pick, normalized_error):
    NormalizedApiError = normalized_error
    filters = {
        item.get("filterType"): item for item in row.get("filters", []) if isinstance(item, dict)
    }
    # CTP-Q02: ``LOT_SIZE``/``PRICE_FILTER`` were once parsed here (``lot`` /
    # ``price_filter``) but never read; the rule fields below come from the row
    # itself.  Only ``MIN_NOTIONAL``/``NOTIONAL`` is consulted, as the fallback
    # for ``min_notional``.  Mapping the lot/price filters onto
    # ``quantity_step``/``min_quantity``/``price_tick`` would be a behaviour
    # change and is tracked separately (Q01), not a cleanup.
    notional_filter = filters.get("MIN_NOTIONAL") or filters.get("NOTIONAL") or {}
    if row.get("metadata_complete") is not True or row.get("evidence_complete") is not True:
        raise NormalizedApiError("get_instrument_spec", "ctp_metadata_incomplete")
    required = {
        "contract_value": pick(row, "contract_value", "volume_multiple"),
        "contract_multiplier": pick(row, "contract_multiplier", default="1"),
        "price_tick": pick(row, "price_tick", "tick_size"),
        "quantity_step": pick(row, "quantity_step", default="1"),
        "min_quantity": pick(row, "min_quantity", default="1"),
    }
    max_quantity_raw = pick(row, "max_quantity")
    quantity_unit = "lots"
    min_notional_raw = pick(
        row, "min_notional", default=pick(notional_filter, "notional", "minNotional")
    )
    return (required, max_quantity_raw, quantity_unit, min_notional_raw, False)
