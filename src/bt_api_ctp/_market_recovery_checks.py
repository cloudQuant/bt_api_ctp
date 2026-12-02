"""Immutable-snapshot signatures for market recovery (CTP-Q02-04 / 6).

These three helpers freeze the identity of a market-data login, a clock
source scope and a recovery member set into plain tuples of builtins.  They
read only their argument, validate the exact types (``type(...) is``) and
raise ``ValueError`` on anything else.  They moved out of ``market_provider``
so the recovery decision inputs can be read and tested on their own;
``market_provider`` binds the same objects under the old names.

The state machine that *uses* these signatures -- ``_SourceRecovery``, the
owner thread, the stream/handle custody, pending stop receipts and
``_drive_source_recovery`` -- stays in ``market_provider``; nothing here owns
state, a lock or a thread.
"""

from __future__ import annotations

from bt_api_base.market_protocol import MarketSubscriptionKey
from bt_api_base.market_recovery_observation import RecoveryObservationMember

from bt_api_ctp.feeds.live_ctp_feed import CtpQuoteClockSourceScope
from bt_api_ctp.md_identity import MdIdentityObservation

#: Upper bound on members in one recovery snapshot (shared with the provider).
_MAX_RECOVERY_SNAPSHOT_MEMBERS = 1024


def _md_identity_signature(identity: MdIdentityObservation) -> tuple:
    """Freeze all native login observation fields independently of its object."""
    if type(identity) is not MdIdentityObservation:
        raise ValueError("invalid MD identity")
    values = (
        identity.front,
        identity.broker_id,
        identity.user_id,
        identity.connection_generation,
        identity.request_id,
        identity.trading_day,
        identity.authenticated,
    )
    MdIdentityObservation(*values)
    return tuple((type(value), value) for value in values)


def _recovery_scope_signature(scope: CtpQuoteClockSourceScope) -> tuple:
    """Freeze the public source identity without copying private capabilities."""
    if type(scope) is not CtpQuoteClockSourceScope:
        raise ValueError("invalid MD source scope")
    values = (
        scope.source,
        scope.clock_domain_id,
        scope.clock_source_session_id,
        scope.clock_source,
        scope.connection_generation,
    )
    if any(type(value) is not str for value in values[:4]) or type(values[4]) is not int:
        raise ValueError("invalid MD source scope")
    return values


def _recovery_member_signature(members: tuple) -> tuple:
    """Copy and validate every member dimension into immutable builtins."""
    if type(members) is not tuple or not 1 <= len(members) <= _MAX_RECOVERY_SNAPSHOT_MEMBERS:
        raise ValueError("invalid recovery members")
    result = []
    for member in members:
        if (
            type(member) is not RecoveryObservationMember
            or type(member.key) is not MarketSubscriptionKey
        ):
            raise ValueError("invalid recovery member")
        key = MarketSubscriptionKey.from_dict(member.key.to_dict())
        RecoveryObservationMember(key, member.generation)
        instrument = key.instrument
        result.append(
            (
                key.source_ref,
                key.entitlement_ref,
                instrument.provider,
                instrument.venue,
                instrument.environment,
                instrument.product_type,
                instrument.instrument_id,
                instrument.native_symbol,
                key.channel,
                key.depth,
                key.timeframe,
                member.generation,
            )
        )
    return tuple(result)


__all__ = [
    "_MAX_RECOVERY_SNAPSHOT_MEMBERS",
    "_md_identity_signature",
    "_recovery_member_signature",
    "_recovery_scope_signature",
]
