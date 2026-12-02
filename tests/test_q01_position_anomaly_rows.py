"""CTP-Q01-02 acceptance: anomalous position rows must never read as flat.

Review evidence (baseline d9f7efc): a fake position query returning a row
with a quantity but no instrument id, or a negative quantity, made
``account_facts`` answer ``complete=True, positions=()`` and
``instrument_positions`` answer ``instrument_flat=True``.  Both turn a row
that may hold a position into a flat account / instrument.

Contract (Q01-02):
- a row that may concern the account or the target instrument but whose
  identity or quantity cannot be validated yields a reason code and makes
  the corresponding position reading unavailable;
- genuine zero positions and rows clearly attributable to another instrument
  keep their current behaviour.
"""

from __future__ import annotations

import pytest
from test_iter62_instrument_positions import _provider, _result, _row

# --------------------------------------------------------------------------
# account_facts(positions=True): unfiltered whole-account read
# --------------------------------------------------------------------------


def test_account_missing_instrument_row_with_quantity_blocks():
    provider, _t, _c = _provider(lambda kw: _result([_row("", "2", 3, 0)]))
    facts = provider.account_facts(positions=True, active_orders=False, balance=False)
    assert facts.complete is False
    assert facts.positions is None
    assert "positions_position_row_instrument_missing" in facts.blockers


def test_account_negative_quantity_blocks():
    provider, _t, _c = _provider(lambda kw: _result([_row("rb2701", "2", -4, 0)]))
    facts = provider.account_facts(positions=True, active_orders=False, balance=False)
    assert facts.complete is False
    assert facts.positions is None
    assert "positions_position_row_quantity_negative" in facts.blockers


def test_account_missing_instrument_row_with_zero_quantity_is_ignored():
    # A row with no instrument *and* no quantity cannot hide a position.
    provider, _t, _c = _provider(lambda kw: _result([_row("", "2", 0, 0)]))
    facts = provider.account_facts(positions=True, active_orders=False, balance=False)
    assert facts.complete is True
    assert facts.positions == ()


def test_account_zero_quantity_row_for_a_known_instrument_is_a_real_zero():
    provider, _t, _c = _provider(lambda kw: _result([_row("rb2701", "2", 0, 0)]))
    facts = provider.account_facts(positions=True, active_orders=False, balance=False)
    assert facts.complete is True
    assert facts.positions == ()


def test_account_anomalous_row_next_to_a_valid_one_still_blocks_whole_account():
    provider, _t, _c = _provider(
        lambda kw: _result([_row("ag2512", "2", 5, 5), _row("", "2", 1, 0)])
    )
    facts = provider.account_facts(positions=True, active_orders=False, balance=False)
    assert facts.complete is False and facts.positions is None


# --------------------------------------------------------------------------
# instrument_positions(symbol, venue): filtered single-instrument read
# --------------------------------------------------------------------------


def test_instrument_missing_instrument_row_with_quantity_blocks():
    provider, _t, _c = _provider(lambda kw: _result([_row("", "2", 3, 0)]))
    facts = provider.instrument_positions("rb2701", "SHFE")
    assert facts.complete is False
    assert facts.positions is None
    assert "position_row_instrument_missing" in facts.blockers
    # The row was not silently counted as "another instrument".
    assert facts.dropped_rows == 0


def test_instrument_negative_quantity_for_target_blocks():
    provider, _t, _c = _provider(lambda kw: _result([_row("rb2701", "2", -1, 0)]))
    facts = provider.instrument_positions("rb2701", "SHFE")
    assert facts.complete is False
    assert facts.positions is None
    assert "position_row_quantity_negative" in facts.blockers


def test_instrument_row_of_another_instrument_is_still_dropped():
    provider, _t, _c = _provider(lambda kw: _result([_row("ag2512", "2", 5, 5)]))
    facts = provider.instrument_positions("rb2701", "SHFE")
    assert facts.complete is True
    assert facts.positions == ()
    assert facts.dropped_rows == 1
    assert facts.dropped_instruments == ("ag2512",)


def test_instrument_empty_result_is_a_real_zero():
    provider, _t, _c = _provider(lambda kw: _result([]))
    facts = provider.instrument_positions("rb2701", "SHFE")
    assert facts.complete is True
    assert facts.positions == ()
    assert facts.dropped_rows == 0


def test_instrument_valid_position_is_projected():
    provider, _t, _c = _provider(lambda kw: _result([_row("rb2701", "2", 7, 2)]))
    facts = provider.instrument_positions("rb2701", "SHFE")
    assert facts.complete is True
    assert [(p.side, p.total, p.today) for p in facts.positions] == [("long", 7.0, 2.0)]


@pytest.mark.parametrize("quantity", ["abc", None, float("nan")])
def test_instrument_unreadable_quantity_blocks(quantity):
    row = dict(_row("rb2701", "2", 1, 0), Position=quantity)
    provider, _t, _c = _provider(lambda kw: _result([row]))
    facts = provider.instrument_positions("rb2701", "SHFE")
    assert facts.complete is False
    assert "position_row_quantity_unreadable" in facts.blockers
