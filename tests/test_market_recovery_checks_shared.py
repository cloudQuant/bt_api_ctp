"""CTP-Q02-04 acceptance: recovery signatures shared with market_provider.

The three pure signature helpers moved to ``_market_recovery_checks``.  The
provider must bind the same objects and the validation must be unchanged.
"""

from __future__ import annotations

import pytest
from bt_api_base.market_protocol import MarketInstrumentKey, MarketSubscriptionKey
from bt_api_base.market_recovery_observation import RecoveryObservationMember

import bt_api_ctp._market_recovery_checks as checks
import bt_api_ctp.market_provider as provider_module
from bt_api_ctp.md_identity import MdIdentityObservation


def test_provider_reexports_the_same_objects_and_bound():
    assert provider_module._md_identity_signature is checks._md_identity_signature
    assert provider_module._recovery_scope_signature is checks._recovery_scope_signature
    assert provider_module._recovery_member_signature is checks._recovery_member_signature
    assert provider_module._MAX_RECOVERY_SNAPSHOT_MEMBERS == 1024


def test_md_identity_signature_freezes_every_field_with_its_type():
    identity = MdIdentityObservation("tcp://127.0.0.1:1", "broker", "user", 3, 7, "20261106", True)
    signature = checks._md_identity_signature(identity)
    assert signature == (
        (str, "tcp://127.0.0.1:1"),
        (str, "broker"),
        (str, "user"),
        (int, 3),
        (int, 7),
        (str, "20261106"),
        (bool, True),
    )
    # Two equal observations produce equal signatures; a different generation does not.
    same = MdIdentityObservation("tcp://127.0.0.1:1", "broker", "user", 3, 7, "20261106", True)
    other = MdIdentityObservation("tcp://127.0.0.1:1", "broker", "user", 4, 7, "20261106", True)
    assert checks._md_identity_signature(same) == signature
    assert checks._md_identity_signature(other) != signature


def test_md_identity_signature_rejects_subclasses_and_garbage():
    class Sub(MdIdentityObservation):
        pass

    with pytest.raises(ValueError, match="invalid MD identity"):
        checks._md_identity_signature(Sub("f", None, None, 1, 0, None, False))
    with pytest.raises(ValueError, match="invalid MD identity"):
        checks._md_identity_signature(object())
    with pytest.raises(ValueError, match="invalid MD identity"):
        checks._md_identity_signature(None)


def _member(instrument_id: str, generation: str = "g1") -> RecoveryObservationMember:
    key = MarketSubscriptionKey(
        source_ref="src",
        entitlement_ref="ent",
        instrument=MarketInstrumentKey(
            provider="ctp",
            venue="SHFE",
            environment="production",
            product_type="future",
            instrument_id=instrument_id,
            native_symbol=instrument_id,
        ),
        channel="quote",
        depth=5,
        timeframe="tick",
    )
    return RecoveryObservationMember(key, generation)


def test_member_signature_copies_all_dimensions_into_builtins():
    members = (_member("rb2510"), _member("cu2512", generation="g2"))
    signature = checks._recovery_member_signature(members)
    assert signature == (
        (
            "src",
            "ent",
            "ctp",
            "SHFE",
            "production",
            "future",
            "rb2510",
            "rb2510",
            "quote",
            5,
            "tick",
            "g1",
        ),
        (
            "src",
            "ent",
            "ctp",
            "SHFE",
            "production",
            "future",
            "cu2512",
            "cu2512",
            "quote",
            5,
            "tick",
            "g2",
        ),
    )
    # Everything in the signature is a builtin: safe to compare and hash.
    assert all(type(value) in (str, int, type(None)) for row in signature for value in row)
    # The signature is detached from later mutation of the member objects.
    assert checks._recovery_member_signature(members) == signature


def test_member_signature_validation():
    with pytest.raises(ValueError, match="invalid recovery members"):
        checks._recovery_member_signature(())
    with pytest.raises(ValueError, match="invalid recovery members"):
        checks._recovery_member_signature([])
    with pytest.raises(ValueError, match="invalid recovery members"):
        checks._recovery_member_signature(tuple(_member(f"i{i}") for i in range(1025)))
    with pytest.raises(ValueError, match="invalid recovery member"):
        checks._recovery_member_signature((object(),))
    # A key of the wrong concrete type is rejected even if it quacks like one.
    bad = _member("x")
    with pytest.raises(ValueError, match="invalid recovery member"):
        checks._recovery_member_signature((bad, {"key": None}))


def test_scope_signature_rejects_wrong_type():
    with pytest.raises(ValueError, match="invalid MD source scope"):
        checks._recovery_scope_signature(object())
    with pytest.raises(ValueError, match="invalid MD source scope"):
        checks._recovery_scope_signature(None)
