"""CTP-Q02 cleanup candidate ``instrument_rules_projection`` (T07).

``lot`` and ``price_filter`` were assigned but never read; the only filter
the projection consults is ``MIN_NOTIONAL``/``NOTIONAL`` as a fallback for
``min_notional``.  These tests pin the observable behaviour so removing the
two dead assignments can be proven not to change any output.
"""

from __future__ import annotations

import pytest

from bt_api_ctp.instrument_rules_projection import project_instrument_rules


class _Error(Exception):
    def __init__(self, api: str, code: str) -> None:
        super().__init__(f"{api}:{code}")
        self.api = api
        self.code = code


def _pick(row, name, *aliases, default=None):
    for key in (name, *aliases):
        if key in row and row[key] is not None:
            return row[key]
    return default


def _complete_row(**overrides):
    row = {
        "metadata_complete": True,
        "evidence_complete": True,
        "contract_value": 10.0,
        "price_tick": 1.0,
        "quantity_step": 1.0,
        "min_quantity": 1.0,
        "max_quantity": 1000.0,
        "min_notional": None,
        "filters": [],
    }
    row.update(overrides)
    return row


def test_direct_fields_win_and_tuple_shape_is_stable():
    required, max_q, unit, min_notional, flag = project_instrument_rules(
        _complete_row(), pick=_pick, normalized_error=_Error
    )
    assert required == {
        "contract_value": 10.0,
        "contract_multiplier": "1",
        "price_tick": 1.0,
        "quantity_step": 1.0,
        "min_quantity": 1.0,
    }
    assert max_q == 1000.0 and unit == "lots" and min_notional is None and flag is False


def test_min_notional_falls_back_to_filters():
    row = _complete_row(
        min_notional=None,
        filters=[{"filterType": "MIN_NOTIONAL", "notional": 20000.0}],
    )
    _, _, _, min_notional, _ = project_instrument_rules(row, pick=_pick, normalized_error=_Error)
    assert min_notional == 20000.0

    row = _complete_row(
        min_notional=None,
        filters=[{"filterType": "NOTIONAL", "minNotional": 30000.0}],
    )
    _, _, _, min_notional, _ = project_instrument_rules(row, pick=_pick, normalized_error=_Error)
    assert min_notional == 30000.0

    # An explicit row value wins over any filter.
    row = _complete_row(
        min_notional=5000.0,
        filters=[{"filterType": "MIN_NOTIONAL", "notional": 20000.0}],
    )
    _, _, _, min_notional, _ = project_instrument_rules(row, pick=_pick, normalized_error=_Error)
    assert min_notional == 5000.0


def test_lot_size_and_price_filter_do_not_affect_output():
    """LOT_SIZE / PRICE_FILTER are read by nothing; outputs ignore them.

    This is the behaviour the dead ``lot`` / ``price_filter`` assignments
    obscured.  If a future change maps them (Q01 behaviour fix), this test must
    be revised together with that decision -- not silently.
    """
    with_filters = _complete_row(
        filters=[
            {"filterType": "LOT_SIZE", "stepSize": 7.0, "minQty": 3.0, "maxQty": 9.0},
            {"filterType": "PRICE_FILTER", "tickSize": 0.5},
        ]
    )
    without = _complete_row(filters=[])
    assert project_instrument_rules(with_filters, pick=_pick, normalized_error=_Error) == (
        project_instrument_rules(without, pick=_pick, normalized_error=_Error)
    )
    required, max_q, _, _, _ = project_instrument_rules(
        with_filters, pick=_pick, normalized_error=_Error
    )
    assert required["quantity_step"] == 1.0 and required["min_quantity"] == 1.0
    assert required["price_tick"] == 1.0 and max_q == 1000.0


def test_incomplete_metadata_or_evidence_raises_normalized_error():
    for row in (
        _complete_row(metadata_complete=False),
        _complete_row(evidence_complete=False),
        _complete_row(metadata_complete=None),
    ):
        with pytest.raises(_Error) as info:
            project_instrument_rules(row, pick=_pick, normalized_error=_Error)
        assert info.value.api == "get_instrument_spec"
        assert info.value.code == "ctp_metadata_incomplete"


def test_aliases_and_defaults():
    row = _complete_row(
        contract_value=None,
        volume_multiple=20.0,
        price_tick=None,
        tick_size=0.25,
        quantity_step=None,
        min_quantity=None,
        max_quantity=None,
    )
    required, max_q, _, _, _ = project_instrument_rules(row, pick=_pick, normalized_error=_Error)
    assert required["contract_value"] == 20.0
    assert required["price_tick"] == 0.25
    assert required["quantity_step"] == "1" and required["min_quantity"] == "1"
    assert max_q is None


def test_non_dict_filter_entries_are_ignored():
    row = _complete_row(
        min_notional=None,
        filters=["junk", None, {"filterType": "MIN_NOTIONAL", "notional": 1.0}],
    )
    _, _, _, min_notional, _ = project_instrument_rules(row, pick=_pick, normalized_error=_Error)
    assert min_notional == 1.0
