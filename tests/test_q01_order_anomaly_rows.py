"""CTP-Q01-03 acceptance: anomalous order rows must never read as "no active orders".

Review evidence (baseline d9f7efc): a fake order query returning an active
order without an instrument id, or an order with status ``?``, made
``account_facts`` answer ``complete=True, active_orders=()``.

Contract (Q01-03):
- validate the CTP order status and the identity fields each row relies on;
- an unrecognised status blocks the *active orders* conclusion, a row that
  cannot be projected blocks the *all orders* conclusion;
- keep per-section completeness and specific reason codes;
- a genuinely empty result and a batch of known terminal states stay complete.
"""

from __future__ import annotations

from test_iter62_instrument_positions import _account_row, _order_row, _provider, _result

BLOCKERS = "active_orders"


def _facts(rows):
    provider, _t, _c = _provider(lambda kw: _result([_account_row()]))
    feed = provider._feed

    def query_orders_result(**kwargs):
        return _result(rows)

    feed.query_orders_result = query_orders_result
    return provider.account_facts(
        positions=False, active_orders=True, all_orders=True, balance=False
    )


# ---------------------------------------------------------------- active orders


def test_active_order_without_instrument_blocks_active_conclusion():
    row = dict(_order_row(status="3"), InstrumentID="")
    facts = _facts([row])
    assert facts.complete is False
    assert facts.active_orders is None
    assert "orders_order_row_instrument_missing" in facts.blockers


def test_unknown_order_status_blocks_active_conclusion():
    facts = _facts([_order_row(status="?")])
    assert facts.complete is False
    assert facts.active_orders is None
    assert "orders_order_row_status_unknown" in facts.blockers


def test_empty_order_status_blocks_active_conclusion():
    facts = _facts([_order_row(status="")])
    assert facts.complete is False
    assert facts.active_orders is None
    assert "orders_order_row_status_unknown" in facts.blockers


def test_known_terminal_status_is_not_active_and_stays_complete():
    facts = _facts([_order_row(status="0"), _order_row(ref="000000000042", status="5")])
    assert facts.complete is True
    assert facts.active_orders == ()
    assert len(facts.orders) == 2


def test_active_order_next_to_a_terminal_one_keeps_both_sections_complete():
    facts = _facts([_order_row(status="3"), _order_row(ref="000000000042", status="2")])
    assert facts.complete is True
    assert [e.identity.fields["order_ref"] for e in facts.active_orders] == ["000000000041"]
    assert len(facts.orders) == 2


def test_anomalous_row_next_to_a_valid_active_order_blocks():
    facts = _facts([_order_row(status="3"), dict(_order_row(ref="9", status="?"))])
    assert facts.complete is False
    assert facts.active_orders is None


# ------------------------------------------------------------------ all orders


def test_instrument_missing_row_blocks_whichever_section_is_requested():
    # The only way an order row fails to project is a missing InstrumentID;
    # such a row cannot be attributed to any instrument and may be active, so
    # it blocks both sections regardless of which one is requested.
    for active, all_orders in ((True, False), (False, True), (True, True)):
        provider, _t, _c = _provider(lambda kw: _result([_account_row()]))
        provider._feed.query_orders_result = lambda **kwargs: _result(
            [dict(_order_row(status="0"), InstrumentID="")]
        )
        facts = provider.account_facts(
            positions=False, active_orders=active, all_orders=all_orders, balance=False
        )
        assert facts.complete is False
        assert facts.blockers == ("orders_order_row_instrument_missing",)
        if active:
            assert facts.active_orders is None
        if all_orders:
            assert facts.orders is None


# ------------------------------------------------------------------- empty / ok


def test_empty_order_result_is_a_real_no_active_orders():
    facts = _facts([])
    assert facts.complete is True
    assert facts.active_orders == () and facts.orders == ()


def test_normal_active_order_is_projected():
    facts = _facts([_order_row(status="3")])
    assert facts.complete is True
    assert len(facts.active_orders) == 1
    assert facts.active_orders[0].symbol == "rb2701"
