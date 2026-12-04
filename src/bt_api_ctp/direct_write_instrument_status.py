"""Instrument status bridge and recovery fence mixin for CTP direct write provider.

Split from ``direct_write_provider.py`` so read-only instrument status observation
and return-recovery fencing live in a focused module.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any
from uuid import uuid4

_logger = logging.getLogger("bt_api_ctp.direct_write_provider")


class _CtpDirectWriteInstrumentStatusMixin:
    """Instrument-status listener binding, recovery fence, and view projection."""

    def _instrument_status_trader(self, trader: Any) -> None:
        """Attach the read-only instrument-status tap once per trader.

        The tap only receives already-built ingress payloads.  A trader without
        the listener contract leaves the port inert; it never falls back to
        reading native state or a calendar.
        """
        with self._instrument_status_lock:
            if self._instrument_status_closed or trader is self._instrument_status_listening_trader:
                return
        add = getattr(trader, "add_instrument_status_listener", None)
        if not callable(add):
            return

        def listener(
            payload: object,
            *,
            _source_generation: object = None,
            _source_trading_day: object = None,
            _source_spi: object = None,
        ) -> object:
            return self._on_instrument_status_payload(
                payload,
                trader=trader,
                source_generation=_source_generation,
                source_trading_day=_source_trading_day,
                source_spi=_source_spi,
            )

        def source_failed(generation: int, trading_day: object, spi: object) -> None:
            # Native invokes this with its query lock held. Never reacquire it
            # from here; session sampling elsewhere occurs outside this lock.
            from bt_api_ctp.instrument_status_observation import CODE_SOURCE_UNAVAILABLE

            with self._instrument_status_lock:
                scope = self._instrument_status_scope
                if (
                    not self._instrument_status_closed
                    and self._instrument_status_listening_trader is trader
                    and self._instrument_status_listener is listener
                    and self._feed.trader_client is trader
                    and scope is not None
                    and scope[:2] == (str(generation), trading_day)
                    and scope[2] is spi
                    and self._instrument_status_bridge is not None
                ):
                    # Invalidate previously issued gateway snapshots even if
                    # an exceptional bridge cannot record its stale state.
                    self._invalidate_prior_pauses_locked(CODE_SOURCE_UNAVAILABLE)
                    self._instrument_status_version += 1
                    self._instrument_status_bridge.mark_source_unavailable()

        # Native registration can take _query_state_lock. Never hold our lock
        # across it: managed callbacks may already hold the native lock.
        add_provider = getattr(trader, "_add_instrument_status_provider_listener", None)
        if callable(add_provider):
            add_provider(listener, source_failed)
        else:
            add(listener)
        with self._instrument_status_lock:
            if self._instrument_status_closed or trader is not self._feed.trader_client:
                old_trader, old_listener = trader, listener
            else:
                from bt_api_ctp.instrument_status_observation import CODE_SOURCE_UNAVAILABLE

                old_trader = self._instrument_status_listening_trader
                old_listener = self._instrument_status_listener
                if old_trader is not None and old_trader is not trader:
                    self._invalidate_prior_pauses_locked(CODE_SOURCE_UNAVAILABLE)
                self._instrument_status_listening_trader = trader
                self._instrument_status_listener = listener
                self._instrument_status_bridge = None
                self._instrument_status_scope = None
                self._instrument_status_recovery_scope = None
                self._instrument_status_version += 1
        if old_trader is not None and old_listener is not None:
            remove = getattr(old_trader, "remove_instrument_status_listener", None)
            if callable(remove):
                try:
                    remove(old_listener)
                except Exception:
                    _logger.debug("ctp direct old instrument-status listener removal failed")

    def _instrument_status_session_facts(self) -> tuple[str, str, object] | None:
        """Return trusted generation, day and original SPI identity or ``None``.

        Both values come from the accepted login session facts the provider
        already uses for order identity.  They are never derived from the
        status callback, its stamp or a clock.
        """
        from bt_api_ctp.instrument_status_observation import _valid_trading_day

        try:
            trader = self._feed.trader_client
            if trader is None:
                return None
            listener = self._instrument_status_listener
            if trader is not self._instrument_status_listening_trader or listener is None:
                return None
            state = trader.get_session_state()
            if not isinstance(state, dict):
                return None
            day = state.get("trading_day")
            generation = state.get("connection_generation")
            if (
                state.get("connected") is not True
                or state.get("read_only_ready") is not True
                or not _valid_trading_day(day)
                or type(generation) is not int
                or generation < 0
            ):
                return None
            health_reader = getattr(trader, "instrument_status_listener_state", None)
            if not callable(health_reader):
                return None
            health = health_reader(listener)
            if (
                type(health) is not tuple
                or len(health) != 5
                or type(health[0]) is not int
                or health[0] != generation
                or type(health[1]) is not str
                or health[1] != day
                or health[2] is not True
                or health[3] is not True
                or health[4] is None
            ):
                return None
            return str(generation), day, health[4]
        except Exception:
            return None

    @staticmethod
    def _same_instrument_status_scope(first: object, second: object) -> bool:
        return (
            type(first) is tuple
            and len(first) == 3
            and type(second) is tuple
            and len(second) == 3
            and first[:2] == second[:2]
            and first[2] is second[2]
        )

    def _instrument_status_token_locked(self, prefix: str, obj: Any) -> str | None:
        if obj is None:
            return None
        try:
            token = self._instrument_status_instance_tokens.get(obj)
            if token is None:
                token = f"{prefix}-{uuid4().hex[:16]}"
                self._instrument_status_instance_tokens[obj] = token
            return token
        except TypeError:
            entry = self._instrument_status_fallback_tokens.get(id(obj))
            if entry is not None and entry[0] is obj:
                return entry[1]
            token = f"{prefix}-{uuid4().hex[:16]}"
            self._instrument_status_fallback_tokens[id(obj)] = (obj, token)
            return token

    def _invalidate_prior_pauses_locked(self, reason: str) -> None:
        from bt_api_ctp.instrument_status_observation import InstrumentStatusPriorPause

        bridge = self._instrument_status_bridge
        if bridge is not None:
            self._sync_prior_pauses_locked(bridge)
        for key, prior in list(self._instrument_status_prior_pauses.items()):
            self._instrument_status_prior_pauses[key] = InstrumentStatusPriorPause(
                venue=prior.venue,
                native_symbol=prior.native_symbol,
                status_category=prior.status_category,
                native_status_code=prior.native_status_code,
                enter_reason=prior.enter_reason,
                session_generation=prior.session_generation,
                trading_day=prior.trading_day,
                source_sequence=prior.source_sequence,
                invalidated=True,
                invalidation_reason=reason,
            )
        self._instrument_status_recovery_scope = None

    def _sync_prior_pauses_locked(self, bridge: Any) -> None:
        for key in list(self._instrument_status_prior_pauses):
            current_view = bridge.view(key[0], key[1])
            if (
                current_view.state == "current"
                and current_view.effective_status_category == "continuous"
            ):
                self._instrument_status_prior_pauses.pop(key, None)
        for prior in bridge.export_prior_pauses():
            self._instrument_status_prior_pauses[(prior.venue, prior.native_symbol)] = prior

    def _instrument_status_switch_scope(self, facts: tuple[str, str, object]) -> Any:
        """Create or advance the ledger for the current trusted scope."""

        from bt_api_ctp.instrument_status_ingress import InstrumentStatusIngressBridge
        from bt_api_ctp.instrument_status_observation import (
            CODE_SOURCE_UNAVAILABLE,
            CODE_STALE_GENERATION,
            CODE_STALE_TRADING_DAY,
        )

        with self._instrument_status_lock:
            if self._instrument_status_bridge is None:
                bridge = InstrumentStatusIngressBridge(
                    session_generation=facts[0], trading_day=facts[1]
                )
                if self._instrument_status_prior_pauses:
                    self._invalidate_prior_pauses_locked(CODE_STALE_GENERATION)
                    bridge.seed_prior_pauses(self._instrument_status_prior_pauses.values())
                self._instrument_status_bridge = bridge
                self._instrument_status_scope = facts
                self._instrument_status_recovery_scope = None
                self._instrument_status_version += 1
                return bridge
            bridge = self._instrument_status_bridge
            previous = self._instrument_status_scope
            if previous is not None and previous[2] is not facts[2]:
                reason = (
                    CODE_STALE_GENERATION
                    if previous[0] != facts[0]
                    else CODE_STALE_TRADING_DAY
                    if previous[1] != facts[1]
                    else CODE_SOURCE_UNAVAILABLE
                )
                bridge.mark_source_unavailable()
                self._invalidate_prior_pauses_locked(reason)
                next_bridge = InstrumentStatusIngressBridge(
                    session_generation=facts[0], trading_day=facts[1]
                )
                next_bridge.carry_forward_from(bridge, reason=reason)
                next_bridge.seed_prior_pauses(
                    self._instrument_status_prior_pauses.values(), reason=reason
                )
                self._sync_prior_pauses_locked(next_bridge)
                self._instrument_status_bridge = next_bridge
                self._instrument_status_scope = facts
                self._instrument_status_recovery_scope = None
                self._instrument_status_version += 1
                return next_bridge
            if not self._same_instrument_status_scope(previous, facts):
                reason = (
                    CODE_STALE_GENERATION
                    if previous is None or previous[0] != facts[0]
                    else CODE_STALE_TRADING_DAY
                )
                self._invalidate_prior_pauses_locked(reason)
                bridge.begin_session_generation(facts[0], facts[1])
                self._sync_prior_pauses_locked(bridge)
                self._instrument_status_scope = facts
                self._instrument_status_recovery_scope = None
                self._instrument_status_version += 1
            return bridge

    @staticmethod
    def _instrument_status_old_payload(
        payload: object, generation: str, *, check_generation: bool = True
    ) -> bool:
        """Ignore only a complete, independently validated old native record."""
        from bt_api_ctp.ctp.callback_ingress import CtpTraderCallbackPhase
        from bt_api_ctp.instrument_status_ingress import _record_from_snapshot, _snapshot_payload

        try:
            record = _record_from_snapshot(_snapshot_payload(payload))
            return (
                record.callback_name == "OnRtnInstrumentStatus"
                and record.capture_complete
                and (
                    (check_generation and str(record.connection_generation) != generation)
                    or record.source_phase is not CtpTraderCallbackPhase.ACTIVE
                )
            )
        except Exception:
            return False

    def _on_instrument_status_payload(
        self,
        payload: object,
        *,
        trader: Any,
        source_generation: object = None,
        source_trading_day: object = None,
        source_spi: object = None,
    ) -> object:
        """Consume one native ingress payload; never raise into the callback."""

        from bt_api_ctp.instrument_status_observation import CODE_SOURCE_UNAVAILABLE

        version = None
        facts = None
        try:
            for _ in range(3):
                with self._instrument_status_lock:
                    if (
                        self._instrument_status_closed
                        or trader is not self._instrument_status_listening_trader
                        or trader is not self._feed.trader_client
                    ):
                        return
                    version = self._instrument_status_version
                facts = self._instrument_status_session_facts()
                with self._instrument_status_lock:
                    if (
                        self._instrument_status_closed
                        or trader is not self._instrument_status_listening_trader
                        or trader is not self._feed.trader_client
                    ):
                        return
                    if version != self._instrument_status_version:
                        continue
                    bridge = self._instrument_status_bridge
                    if facts is None:
                        if (
                            source_generation is not None
                            and self._instrument_status_scope is not None
                            and (
                                (str(source_generation), source_trading_day)
                                != self._instrument_status_scope[:2]
                                or source_spi is not self._instrument_status_scope[2]
                            )
                        ):
                            return
                        if bridge is not None:
                            self._invalidate_prior_pauses_locked(CODE_SOURCE_UNAVAILABLE)
                            bridge.mark_source_unavailable()
                            self._instrument_status_version += 1
                        return
                    if source_generation is not None and (
                        type(source_generation) is not int
                        or (str(source_generation), source_trading_day) != facts[:2]
                        or source_spi is not facts[2]
                    ):
                        return
                    bridge = self._instrument_status_switch_scope(facts)
                    version = self._instrument_status_version
                    result = bridge.observe_payload(payload)
                    if result.applied:
                        self._sync_prior_pauses_locked(bridge)
                    if (
                        not result.applied
                        and result.action not in {"duplicate", "out_of_order"}
                        and not self._instrument_status_old_payload(
                            payload, facts[0], check_generation=source_generation is None
                        )
                    ):
                        self._invalidate_prior_pauses_locked(CODE_SOURCE_UNAVAILABLE)
                        bridge.mark_source_unavailable()
                    self._instrument_status_version += 1
                    version = self._instrument_status_version
                current = self._instrument_status_session_facts()
                with self._instrument_status_lock:
                    if (
                        version != self._instrument_status_version
                        or trader is not self._instrument_status_listening_trader
                    ):
                        return
                    if current is None:
                        self._invalidate_prior_pauses_locked(CODE_SOURCE_UNAVAILABLE)
                        bridge.mark_source_unavailable()
                        self._instrument_status_version += 1
                    elif not self._same_instrument_status_scope(current, facts):
                        self._instrument_status_switch_scope(current)
                return
            with self._instrument_status_lock:
                if (
                    trader is self._instrument_status_listening_trader
                    and trader is self._feed.trader_client
                    and not self._instrument_status_closed
                    and self._instrument_status_bridge is not None
                    and self._instrument_status_scope is not None
                    and (
                        source_generation is None
                        or (
                            type(source_generation) is int
                            and (str(source_generation), source_trading_day)
                            == self._instrument_status_scope[:2]
                            and source_spi is self._instrument_status_scope[2]
                        )
                    )
                ):
                    # Revalidate ordering against the current ledger. Only a
                    # newer candidate can have been lost during contention.
                    # Unavailable remains sticky for this scope; a new session
                    # generation/day or trader binding is needed to recover.
                    bridge = self._instrument_status_bridge
                    facts = self._instrument_status_scope
                    version = self._instrument_status_version
                    result = bridge.observe_payload(payload)
                    if result.applied:
                        self._sync_prior_pauses_locked(bridge)
                    if result.applied or (
                        result.action not in {"duplicate", "out_of_order"}
                        and not self._instrument_status_old_payload(
                            payload,
                            self._instrument_status_scope[0],
                            check_generation=source_generation is None,
                        )
                    ):
                        self._invalidate_prior_pauses_locked(CODE_SOURCE_UNAVAILABLE)
                        bridge.mark_source_unavailable()
                        self._instrument_status_version += 1
        except BaseException:
            # A callback thread must never surface provider text or an
            # exception. Only the still-matching version and scope may be
            # invalidated: a newer callback may already have advanced them.
            try:
                with self._instrument_status_lock:
                    scope = self._instrument_status_scope
                    if (
                        source_generation is None
                        and scope is not None
                        and version == self._instrument_status_version
                        and (facts is None or self._same_instrument_status_scope(scope, facts))
                        and trader is self._instrument_status_listening_trader
                        and trader is self._feed.trader_client
                        and not self._instrument_status_closed
                        and self._instrument_status_bridge is not None
                    ):
                        self._invalidate_prior_pauses_locked(CODE_SOURCE_UNAVAILABLE)
                        self._instrument_status_bridge.mark_source_unavailable()
                        self._instrument_status_version += 1
            except BaseException:
                pass
            try:
                _logger.debug("ctp direct instrument-status callback was not usable")
            except BaseException:
                pass
            return False

    def bind_instrument_status_recovery_fence(self, fence: Any) -> None:
        """Bind a same-generation return-recovery predicate for D67-16."""
        if fence is not None and not callable(fence):
            raise ValueError("instrument status recovery fence must be callable or None")
        with self._instrument_status_lock:
            self._instrument_status_recovery_fence = fence
            self._instrument_status_version += 1

    def mark_instrument_status_return_recovery_completed(
        self,
        *,
        session_generation: object = None,
        trading_day: object = None,
        recovery_fence: str = "return_recovery_completed",
    ) -> bool:
        """Certify return/session recovery completion for the current session."""
        from bt_api_ctp.instrument_status_observation import _identifier

        if not _identifier(recovery_fence, 128):
            return False
        facts = self._instrument_status_session_facts()
        if facts is None:
            with self._instrument_status_lock:
                self._instrument_status_recovery_scope = None
            return False
        if session_generation is not None and str(session_generation) != facts[0]:
            return False
        if trading_day is not None and trading_day != facts[1]:
            return False
        with self._instrument_status_lock:
            if self._instrument_status_closed:
                return False
            trader = self._feed.trader_client
            if (
                trader is None
                or trader is not self._instrument_status_listening_trader
                or self._instrument_status_listener is None
            ):
                self._instrument_status_recovery_scope = None
                return False
            bridge = self._instrument_status_switch_scope(facts)
            if not bridge.source_available:
                self._instrument_status_recovery_scope = None
                return False
            self._instrument_status_recovery_scope = (
                trader,
                facts[0],
                facts[1],
                facts[2],
                recovery_fence,
            )
            self._instrument_status_version += 1
            return True

    def clear_instrument_status_return_recovery(self) -> None:
        """Clear any recorded same-generation return recovery proof."""
        with self._instrument_status_lock:
            self._instrument_status_recovery_scope = None
            self._instrument_status_version += 1

    def _sample_recovery_fence(self, facts: tuple[str, str, object]) -> tuple[bool, str | None]:
        from bt_api_ctp.instrument_status_observation import _identifier

        with self._instrument_status_lock:
            fence = self._instrument_status_recovery_fence
            scope = self._instrument_status_recovery_scope
            trader = self._instrument_status_listening_trader
        if fence is not None:
            try:
                outcome = fence()
            except Exception:
                return False, None
            if outcome is True:
                return True, "bound_recovery_fence"
            if type(outcome) is str and _identifier(outcome, 128):
                return True, outcome
            if type(outcome) is tuple and len(outcome) == 2:
                gen_or_ok, fence_name = outcome
                gen_ok = gen_or_ok is True or (
                    type(gen_or_ok) in (int, str) and str(gen_or_ok) == facts[0]
                )
                if gen_ok and _identifier(fence_name, 128):
                    return True, fence_name
            return False, None
        if (
            scope is not None
            and trader is not None
            and scope[0] is trader
            and scope[1] == facts[0]
            and scope[2] == facts[1]
            and scope[3] is facts[2]
            and _identifier(scope[4], 128)
        ):
            return True, scope[4]
        return False, None

    def _build_recovery_state_locked(
        self,
        venue: object,
        native_symbol: object,
        *,
        facts: tuple[str, str, object] | None,
        prior: Any,
        recovered: bool,
        fence_name: str | None,
        listener_healthy: bool,
        reason_code: str | None = None,
    ) -> Any:
        from bt_api_ctp.instrument_status_observation import (
            _MAX_EXCHANGE_ID_LENGTH,
            _MAX_INSTRUMENT_ID_LENGTH,
            InstrumentStatusRecoveryState,
            _identifier,
        )

        valid_venue = venue if _identifier(venue, _MAX_EXCHANGE_ID_LENGTH) else None
        valid_symbol = (
            native_symbol if _identifier(native_symbol, _MAX_INSTRUMENT_ID_LENGTH) else None
        )
        trader = self._instrument_status_listening_trader
        listener = self._instrument_status_listener
        trader_id = (
            self._instrument_status_token_locked("trader", trader) if facts is not None else None
        )
        listener_id = (
            self._instrument_status_token_locked("listener", listener)
            if facts is not None
            else None
        )
        spi_id = (
            self._instrument_status_token_locked("spi", facts[2]) if facts is not None else None
        )
        return InstrumentStatusRecoveryState(
            venue=valid_venue,
            native_symbol=valid_symbol,
            session_generation=facts[0] if facts is not None else None,
            trading_day=facts[1] if facts is not None else None,
            prior_pause_observed=prior is not None,
            prior_pause_invalidated=bool(prior.invalidated) if prior is not None else False,
            prior_pause_generation=prior.session_generation if prior is not None else None,
            prior_pause_trading_day=prior.trading_day if prior is not None else None,
            prior_pause_status=prior.status_category if prior is not None else None,
            return_recovery_completed=bool(recovered and listener_healthy and facts is not None),
            listener_healthy=bool(listener_healthy and facts is not None),
            trader_id=trader_id,
            listener_id=listener_id,
            spi_id=spi_id,
            recovery_fence=fence_name
            if (recovered and listener_healthy and facts is not None)
            else None,
            reason_code=reason_code,
        )

    def instrument_status_listener_health(self) -> Any:
        """Return same-generation status listener binding and health."""
        from bt_api_ctp.instrument_status_observation import (
            CODE_SOURCE_UNAVAILABLE,
            InstrumentStatusListenerHealth,
        )

        with self._instrument_status_lock:
            if self._instrument_status_closed:
                return InstrumentStatusListenerHealth(
                    healthy=False,
                    trader_bound=False,
                    listener_registered=False,
                    reason_code=CODE_SOURCE_UNAVAILABLE,
                )
        facts = self._instrument_status_session_facts()
        with self._instrument_status_lock:
            trader = self._feed.trader_client
            listening_trader = self._instrument_status_listening_trader
            listener = self._instrument_status_listener
            trader_bound = trader is not None and trader is listening_trader
            if (
                self._instrument_status_closed
                or facts is None
                or not trader_bound
                or listener is None
            ):
                return InstrumentStatusListenerHealth(
                    healthy=False,
                    trader_bound=trader_bound,
                    listener_registered=False,
                    reason_code=CODE_SOURCE_UNAVAILABLE,
                )
            bridge = self._instrument_status_bridge
            scope = self._instrument_status_scope
            if (
                bridge is not None
                and self._same_instrument_status_scope(scope, facts)
                and not bridge.source_available
            ):
                return InstrumentStatusListenerHealth(
                    healthy=False,
                    trader_bound=True,
                    listener_registered=True,
                    session_generation=facts[0],
                    trading_day=facts[1],
                    trader_id=self._instrument_status_token_locked("trader", listening_trader),
                    listener_id=self._instrument_status_token_locked("listener", listener),
                    spi_id=self._instrument_status_token_locked("spi", facts[2]),
                    reason_code=CODE_SOURCE_UNAVAILABLE,
                )
            return InstrumentStatusListenerHealth(
                healthy=True,
                trader_bound=True,
                listener_registered=True,
                session_generation=facts[0],
                trading_day=facts[1],
                trader_id=self._instrument_status_token_locked("trader", listening_trader),
                listener_id=self._instrument_status_token_locked("listener", listener),
                spi_id=self._instrument_status_token_locked("spi", facts[2]),
                reason_code=None,
            )

    def instrument_status_recovery_state(self, venue: object, native_symbol: object) -> Any:
        """Sample same-generation D67-16 recovery and listener-health state."""
        from bt_api_ctp.instrument_status_observation import (
            _MAX_EXCHANGE_ID_LENGTH,
            _MAX_INSTRUMENT_ID_LENGTH,
            CODE_FIELDS_INVALID,
            CODE_SOURCE_UNAVAILABLE,
            _identifier,
        )

        if not _identifier(venue, _MAX_EXCHANGE_ID_LENGTH) or not _identifier(
            native_symbol, _MAX_INSTRUMENT_ID_LENGTH
        ):
            with self._instrument_status_lock:
                return self._build_recovery_state_locked(
                    None,
                    None,
                    facts=None,
                    prior=None,
                    recovered=False,
                    fence_name=None,
                    listener_healthy=False,
                    reason_code=CODE_FIELDS_INVALID,
                )
        key = (venue, native_symbol)
        for _ in range(3):
            with self._instrument_status_lock:
                if self._instrument_status_closed:
                    prior = self._instrument_status_prior_pauses.get(key)
                    return self._build_recovery_state_locked(
                        venue,
                        native_symbol,
                        facts=None,
                        prior=prior,
                        recovered=False,
                        fence_name=None,
                        listener_healthy=False,
                        reason_code=CODE_SOURCE_UNAVAILABLE,
                    )
                version = self._instrument_status_version
            facts = self._instrument_status_session_facts()
            if facts is None:
                with self._instrument_status_lock:
                    if version != self._instrument_status_version:
                        continue
                    prior = self._instrument_status_prior_pauses.get(key)
                    return self._build_recovery_state_locked(
                        venue,
                        native_symbol,
                        facts=None,
                        prior=prior,
                        recovered=False,
                        fence_name=None,
                        listener_healthy=False,
                        reason_code=CODE_SOURCE_UNAVAILABLE,
                    )
            recovered, fence_name = self._sample_recovery_fence(facts)
            current = self._instrument_status_session_facts()
            with self._instrument_status_lock:
                if version != self._instrument_status_version:
                    continue
                if current is None or not self._same_instrument_status_scope(current, facts):
                    prior = self._instrument_status_prior_pauses.get(key)
                    return self._build_recovery_state_locked(
                        venue,
                        native_symbol,
                        facts=None,
                        prior=prior,
                        recovered=False,
                        fence_name=None,
                        listener_healthy=False,
                        reason_code=CODE_SOURCE_UNAVAILABLE,
                    )
                bridge = self._instrument_status_switch_scope(facts)
                self._sync_prior_pauses_locked(bridge)
                prior = bridge.prior_pause(
                    venue, native_symbol
                ) or self._instrument_status_prior_pauses.get(key)
                listener_healthy = bridge.source_available and (
                    self._feed.trader_client is self._instrument_status_listening_trader
                    and self._instrument_status_listener is not None
                )
                return self._build_recovery_state_locked(
                    venue,
                    native_symbol,
                    facts=facts,
                    prior=prior,
                    recovered=recovered,
                    fence_name=fence_name,
                    listener_healthy=listener_healthy,
                    reason_code=None if listener_healthy else CODE_SOURCE_UNAVAILABLE,
                )
        with self._instrument_status_lock:
            prior = self._instrument_status_prior_pauses.get(key)
            return self._build_recovery_state_locked(
                venue,
                native_symbol,
                facts=None,
                prior=prior,
                recovered=False,
                fence_name=None,
                listener_healthy=False,
                reason_code=CODE_SOURCE_UNAVAILABLE,
            )

    def instrument_status_view(self, venue: object, native_symbol: object) -> Any:
        """Return the provider ledger's view for one identity.

        ``None`` means this provider has no proven session scope yet, which
        callers must treat as an explicit absence.  A previously usable bridge
        whose session facts can no longer be read is marked unavailable so its
        observations become stale instead of being reused.
        """
        from bt_api_ctp.instrument_status_observation import (
            _MAX_EXCHANGE_ID_LENGTH,
            _MAX_INSTRUMENT_ID_LENGTH,
            CODE_SOURCE_UNAVAILABLE,
            STATE_STALE,
            STATUS_UNKNOWN,
            InstrumentStatusView,
            _identifier,
        )

        valid_key = (
            (venue, native_symbol)
            if _identifier(venue, _MAX_EXCHANGE_ID_LENGTH)
            and _identifier(native_symbol, _MAX_INSTRUMENT_ID_LENGTH)
            else None
        )
        for _ in range(3):
            with self._instrument_status_lock:
                bridge = self._instrument_status_bridge
                if self._instrument_status_closed:
                    if bridge is None:
                        prior = (
                            self._instrument_status_prior_pauses.get(valid_key)
                            if valid_key is not None
                            else None
                        )
                        if prior is None:
                            return None
                        rec = self._build_recovery_state_locked(
                            venue,
                            native_symbol,
                            facts=None,
                            prior=prior,
                            recovered=False,
                            fence_name=None,
                            listener_healthy=False,
                            reason_code=CODE_SOURCE_UNAVAILABLE,
                        )
                        return InstrumentStatusView(
                            venue,
                            native_symbol,
                            STATE_STALE,
                            STATUS_UNKNOWN,
                            prior.status_category,
                            False,
                            prior.invalidation_reason or CODE_SOURCE_UNAVAILABLE,
                            None,
                            None,
                            None,
                            prior_pause=prior,
                            recovery_state=rec,
                        )
                    return bridge.view(venue, native_symbol)
                version = self._instrument_status_version
            facts = self._instrument_status_session_facts()
            if facts is None:
                with self._instrument_status_lock:
                    if version != self._instrument_status_version:
                        continue
                    bridge = self._instrument_status_bridge
                    self._invalidate_prior_pauses_locked(CODE_SOURCE_UNAVAILABLE)
                    if bridge is None:
                        prior = (
                            self._instrument_status_prior_pauses.get(valid_key)
                            if valid_key is not None
                            else None
                        )
                        if prior is None:
                            return None
                        rec = self._build_recovery_state_locked(
                            venue,
                            native_symbol,
                            facts=None,
                            prior=prior,
                            recovered=False,
                            fence_name=None,
                            listener_healthy=False,
                            reason_code=CODE_SOURCE_UNAVAILABLE,
                        )
                        return InstrumentStatusView(
                            venue,
                            native_symbol,
                            STATE_STALE,
                            STATUS_UNKNOWN,
                            prior.status_category,
                            False,
                            prior.invalidation_reason or CODE_SOURCE_UNAVAILABLE,
                            None,
                            None,
                            None,
                            prior_pause=prior,
                            recovery_state=rec,
                        )
                    bridge.mark_source_unavailable()
                    self._instrument_status_version += 1
                    view = bridge.view(venue, native_symbol)
                    rec = self._build_recovery_state_locked(
                        venue,
                        native_symbol,
                        facts=None,
                        prior=view.prior_pause,
                        recovered=False,
                        fence_name=None,
                        listener_healthy=False,
                        reason_code=CODE_SOURCE_UNAVAILABLE,
                    )
                    return replace(view, recovery_state=rec)
            recovered, fence_name = self._sample_recovery_fence(facts)
            with self._instrument_status_lock:
                if version != self._instrument_status_version:
                    continue
                bridge = self._instrument_status_switch_scope(facts)
                view = bridge.view(venue, native_symbol)
                version = self._instrument_status_version
            current = self._instrument_status_session_facts()
            with self._instrument_status_lock:
                if version != self._instrument_status_version:
                    continue
                if current is None:
                    self._invalidate_prior_pauses_locked(CODE_SOURCE_UNAVAILABLE)
                    bridge.mark_source_unavailable()
                    self._instrument_status_version += 1
                    view = bridge.view(venue, native_symbol)
                    rec = self._build_recovery_state_locked(
                        venue,
                        native_symbol,
                        facts=None,
                        prior=view.prior_pause,
                        recovered=False,
                        fence_name=None,
                        listener_healthy=False,
                        reason_code=CODE_SOURCE_UNAVAILABLE,
                    )
                    return replace(view, recovery_state=rec)
                if not self._same_instrument_status_scope(current, facts):
                    bridge = self._instrument_status_switch_scope(current)
                    view = bridge.view(venue, native_symbol)
                    facts = current
                    recovered = False
                    fence_name = None
                listener_healthy = bridge.source_available and (
                    self._feed.trader_client is self._instrument_status_listening_trader
                    and self._instrument_status_listener is not None
                )
                self._sync_prior_pauses_locked(bridge)
                prior = view.prior_pause
                if prior is None and valid_key is not None:
                    prior = self._instrument_status_prior_pauses.get(valid_key)
                rec = self._build_recovery_state_locked(
                    venue,
                    native_symbol,
                    facts=facts,
                    prior=prior,
                    recovered=recovered,
                    fence_name=fence_name,
                    listener_healthy=listener_healthy,
                    reason_code=None if listener_healthy else CODE_SOURCE_UNAVAILABLE,
                )
                return replace(view, prior_pause=prior, recovery_state=rec)
        return None
