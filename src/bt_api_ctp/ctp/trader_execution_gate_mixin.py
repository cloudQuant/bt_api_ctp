"""Runtime SimNow credential binding, execution/settlement authorizations, and gate arming.

Split from ``ctp/client.py``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any

from bt_api_ctp.ctp_env_selector import (
    official_simnow_profile_for_td_front,
    registered_broker_sim_profile_for_td_front,
)
from bt_api_ctp.execution_instrument import (
    canonical_ctp_instrument,
)

from ._client_compat import client_attr as _client_attr
from .client_auth_models import (
    _CTP_EXECUTION_AUTHORIZATION_SEAL,
    _CTP_MANAGED_SIMNOW_PROFILES,
    _CTP_SIMNOW_WRITE_AUTHORIZATION_SEAL,
    CtpExecutionGateError,
    CtpRuntimeSimNowCredentialBinding,
    _canonical_execution_gate_instrument,
    _CtpExecutionAuthorization,
    _CtpRuntimeSimNowWriteAuthorization,
    _CtpSettlementAuthorization,
    _execution_gate_instruments,
    _execution_gate_proof,
    _execution_gate_reason,
    _is_ctp_core_execution_authority,
    _is_ctp_test_execution_authority,
    _is_execution_gate_bundle,
    _issue_ctp_execution_authority_for_core,
    _parse_utc_timestamp,
)
from .client_native_lifecycle import (
    SDK_ADMITTED_PROFILE,
)
from .client_runtime_query_models import (
    _native_text_field,
    _order_action_identity,
    _order_insert_identity,
)

_logger = logging.getLogger("bt_api_ctp.ctp.client")


class _TraderExecutionGateMixin:
    """Runtime SimNow credential binding, execution/settlement authorizations, and gate arming."""

    def _execution_gate_state_locked(self) -> dict[str, Any]:
        proof = self._execution_gate_proof
        return {
            "managed": self._execution_gate_capability is not None,
            "armed": proof is not None,
            "connection_generation": (
                proof.get("connection_generation") if proof is not None else None
            ),
            "trading_day": proof.get("trading_day") if proof is not None else None,
            "instrument": proof.get("instrument") if proof is not None else None,
            "scope_version": proof.get("scope_version") if proof is not None else None,
            "authorized_instruments": (
                list(proof["authorized_instruments"]) if _is_execution_gate_bundle(proof) else None
            ),
            "environment_profile": self._execution_gate_environment_profile,
            "proof_sha256": self._execution_gate_proof_sha256,
            "revocation_reason": self._execution_gate_revocation_reason,
            "runtime_simnow_credential_binding_configured": (
                self._runtime_simnow_credential_binding is not None
            ),
            "runtime_simnow_write_verifier_configured": bool(
                self._runtime_simnow_credential_binding is not None
                and callable(self._runtime_simnow_credential_binding.write_intent_verifier)
            ),
            # Iteration 62: bt_api_py write admission recorded for the bound
            # front (environment-neutral; revalidated on every write).
            "sdk_write_admission": bool(
                self._direct_sim_admission_profile == SDK_ADMITTED_PROFILE
                and self._direct_sim_admission_is_current_locked()
            ),
        }

    def get_execution_gate_state(self) -> dict[str, Any]:
        """Return the managed native-order gate without exposing its capability."""

        with self._query_state_lock:
            return self._execution_gate_state_locked()

    def configure_runtime_simnow_credential_binding(
        self,
        capability: object,
        binding: CtpRuntimeSimNowCredentialBinding,
    ) -> dict[str, Any]:
        """Install a reviewed verifier handle for this exact runtime front pair."""

        if type(binding) is not CtpRuntimeSimNowCredentialBinding:
            raise CtpExecutionGateError("ctp_simnow_credential_binding_required")
        with self._query_state_lock:
            if (
                not _is_ctp_core_execution_authority(capability)
                or capability is not self._execution_gate_capability
            ):
                raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            if self._execution_gate_proof is not None:
                raise CtpExecutionGateError("ctp_simnow_credential_binding_requires_disarmed_gate")
            if binding.environment_profile not in _CTP_MANAGED_SIMNOW_PROFILES:
                raise CtpExecutionGateError("ctp_simnow_bounded_profile_required")
            self._validate_runtime_simnow_credential_binding_locked(binding)
            self._runtime_simnow_credential_binding = binding
            return {
                "configured": True,
                "environment_profile": binding.environment_profile,
                "connection_generation": self._connection_generation,
            }

    def _validate_runtime_simnow_credential_binding_locked(
        self,
        binding: CtpRuntimeSimNowCredentialBinding,
    ) -> None:
        """Refresh the SDK-sealed approval context and bind it to this client."""

        try:
            from bt_api_py.ctp_gate_approval_validation import (
                validate_ctp_gate_approval,
                validate_ctp_gate_selected_front,
            )

            if (
                binding.environment_profile not in _CTP_MANAGED_SIMNOW_PROFILES
                or binding.td_front != self._bound_front
                or (
                    binding.environment_profile == "config_front_pair"
                    and (
                        self._bound_md_front is None or self.ctp_env_profile != "config_front_pair"
                    )
                )
                or (self._bound_md_front is not None and binding.md_front != self._bound_md_front)
                or (
                    self.ctp_env_profile is not None
                    and binding.environment_profile != self.ctp_env_profile
                )
            ):
                raise ValueError("binding identity rejected")
            current, payload, captured, binding_fields = validate_ctp_gate_approval(
                binding,
                now_utc=lambda: _client_attr("datetime", datetime).now(UTC),
                parse_utc_timestamp=_parse_utc_timestamp,
            )

            expected_account = f"acct_{self._account_fingerprint}"
            expected_account_sha256 = hashlib.sha256(
                f"{self._bound_broker_id}:{self._bound_user_id}".encode("utf-8", "strict")
            ).hexdigest()
            if (
                current.get("environment_profile") != binding.environment_profile
                or current.get("account_fingerprint") != expected_account
                or expected_account_sha256[:16] != self._account_fingerprint
                or current.get("trading_day") != self._trading_day
                or current.get("connection_generation") != self._connection_generation
                or self.auto_settlement_confirm is not False
                or self._connected is not True
                or self._session_native_api is None
                or self._session_native_api is not self._api
                or self._current_login_identity_locked() is None
                or self._bound_identity_is_current(require_active_front=True) is not True
                or self._session_native_front != binding.td_front
            ):
                raise ValueError("live CTP identity changed")

            feeds = getattr(binding.owner, "exchange_feeds", None)
            if not isinstance(feeds, Mapping):
                raise ValueError("approval owner feed unavailable")
            matched_feeds = []
            for name, feed in feeds.items():
                if str(name).partition("___")[0].upper() != "CTP":
                    continue
                native_trader = getattr(feed, "_trader", None)
                if native_trader is None:
                    native_trader = getattr(feed, "trader_client", None)
                if native_trader is self:
                    matched_feeds.append((str(name), feed))
            if len(matched_feeds) != 1:
                raise ValueError("approval owner is not bound to this trader")
            exchange_name, feed = matched_feeds[0]
            test_verifier = bool(
                getattr(
                    binding.credential_binding_verifier,
                    "_is_controlled_test_verifier",
                    False,
                )
            )
            if captured.get("exchange_name") != exchange_name and not test_verifier:
                raise ValueError("approval context is bound to a different CTP feed")

            # Bind both configured fronts to the currently active feed pair.
            # The SDK address registry is not the authority for custom fronts;
            # the owner-bound verifier below authenticates the exact pair and
            # its environment/configuration at this native client boundary.
            if test_verifier:
                trader = getattr(feed, "_trader", None)
                if trader is None:
                    trader = getattr(feed, "trader_client", None)
                md_client = getattr(feed, "_md_client", None)
                front_scope = {
                    "td_front": str(getattr(trader, "front", "") or "").strip(),
                    "md_front": str(getattr(md_client, "front", "") or "").strip(),
                    "md_connection_generation": getattr(md_client, "connection_generation", None),
                    "md_stream_generation": getattr(feed, "_md_stream_generation", None),
                }
                if (
                    front_scope["td_front"]
                    != str(getattr(trader, "_bound_front", "") or "").strip()
                    or front_scope["td_front"]
                    != str(getattr(feed, "_execution_bound_td_front", "") or "").strip()
                    or front_scope["md_front"]
                    != str(getattr(feed, "_execution_bound_md_front", "") or "").strip()
                ):
                    raise ValueError("test front scope mismatch")
            else:
                front_reader = getattr(binding.owner, "_ctp_credential_binding_fronts", None)
                if not callable(front_reader):
                    raise ValueError("runtime front proof unavailable")
                front_scope = front_reader(
                    exchange_name,
                    feed,
                    current,
                    binding.credential_binding_verifier,
                    operation="configure_runtime_simnow_credential_binding",
                )
            if (
                not isinstance(front_scope, Mapping)
                or front_scope.get("td_front") != binding.td_front
                or front_scope.get("md_front") != binding.md_front
                or binding.td_front != self._bound_front
            ):
                raise ValueError("runtime-selected front pair mismatch")

            validate_ctp_gate_selected_front(
                binding,
                current=current,
                payload=payload,
                expected_account_sha256=expected_account_sha256,
                front_scope=front_scope,
                binding_fields=binding_fields,
            )
        except CtpExecutionGateError:
            raise
        except Exception as exc:
            raise CtpExecutionGateError("ctp_simnow_credential_binding_rejected") from exc

    def _require_runtime_simnow_credential_binding_locked(
        self,
        *,
        instrument_id: str,
        exchange_id: str,
        runtime_order_id: str | None = None,
        managed_intent_id: str | None = None,
        runtime_action_id: str | None = None,
        managed_cancel_intent_id: str | None = None,
    ) -> None:
        """Revalidate SimNow approval scope/HMAC at the last Python boundary."""

        binding = self._runtime_simnow_credential_binding
        if binding is None:
            raise CtpExecutionGateError("ctp_simnow_execution_not_admitted")
        try:
            if (
                not isinstance(runtime_order_id, str)
                or not runtime_order_id.startswith("bt-managed-v1:")
                or len(runtime_order_id) != len("bt-managed-v1:") + 64
                or any(char not in "0123456789abcdef" for char in runtime_order_id[14:])
                or not isinstance(managed_intent_id, str)
                or not managed_intent_id
                or managed_intent_id != managed_intent_id.strip()
                or len(managed_intent_id) > 256
                or not managed_intent_id.isascii()
                or any(not (char.isalnum() or char in "._:-") for char in managed_intent_id)
                or (
                    runtime_action_id is not None
                    and (
                        not isinstance(runtime_action_id, str)
                        or not runtime_action_id
                        or runtime_action_id != runtime_action_id.strip()
                        or len(runtime_action_id) > 256
                        or not runtime_action_id.isascii()
                        or any(not (char.isalnum() or char in "._:-") for char in runtime_action_id)
                    )
                )
                or (
                    managed_cancel_intent_id is not None
                    and (
                        not isinstance(managed_cancel_intent_id, str)
                        or not managed_cancel_intent_id
                        or managed_cancel_intent_id != managed_cancel_intent_id.strip()
                        or len(managed_cancel_intent_id) > 256
                        or not managed_cancel_intent_id.isascii()
                        or any(
                            not (char.isalnum() or char in "._:-")
                            for char in managed_cancel_intent_id
                        )
                    )
                )
            ):
                raise ValueError("managed CTP identity invalid")
            self._validate_runtime_simnow_credential_binding_locked(binding)
            from bt_api_py.ctp_gate_approval_validation import validate_ctp_gate_write_scope

            validate_ctp_gate_write_scope(
                binding,
                instrument_id=instrument_id,
                exchange_id=exchange_id,
                runtime_action_id=runtime_action_id,
                managed_cancel_intent_id=managed_cancel_intent_id,
                now_utc=lambda: _client_attr("datetime", datetime).now(UTC),
                parse_utc_timestamp=_parse_utc_timestamp,
            )
        except CtpExecutionGateError:
            self._revoke_execution_gate_locked("ctp_simnow_credential_binding_rejected")
            raise
        except Exception as exc:
            self._revoke_execution_gate_locked("ctp_simnow_credential_binding_rejected")
            raise CtpExecutionGateError("ctp_simnow_credential_binding_rejected") from exc

    def _consume_runtime_simnow_write_authorization_locked(
        self,
        authorization: _CtpRuntimeSimNowWriteAuthorization | None,
        *,
        capability: object,
        operation: str,
        native_field: Any,
        request_id: int,
        instrument_id: str,
        exchange_id: str,
        runtime_order_id: str | None,
        managed_intent_id: str | None,
        runtime_action_id: str | None,
        managed_cancel_intent_id: str | None,
    ) -> None:
        """Consume a SimNow grant at the final typed native request boundary."""

        if (
            not self._is_simnow_write_restricted_locked()
            or self._direct_sim_admission_is_current_locked()
        ):
            if authorization is not None:
                raise CtpExecutionGateError("ctp_simnow_write_authorization_scope_mismatch")
            return
        if (
            type(authorization) is not _CtpRuntimeSimNowWriteAuthorization
            or authorization._seal is not _CTP_SIMNOW_WRITE_AUTHORIZATION_SEAL
            or authorization._client_ref() is not self
            or authorization._capability is not capability
            or authorization._used
        ):
            raise CtpExecutionGateError("ctp_simnow_write_authorization_required")
        binding = self._runtime_simnow_credential_binding
        if (
            binding is None
            or authorization._preflight_epoch != self._execution_preflight_epoch
            or authorization._operation != operation
            or authorization._td_front != self._bound_front
            or authorization._td_front != binding.td_front
            or authorization._md_front != binding.md_front
            or authorization._environment_profile != binding.environment_profile
            or binding.environment_profile not in _CTP_MANAGED_SIMNOW_PROFILES
            or authorization._account_fingerprint != f"acct_{self._account_fingerprint}"
            or authorization._trading_day != self._trading_day
            or authorization._connection_generation != self._connection_generation
            or authorization._instrument_id != instrument_id
            or authorization._exchange_id != exchange_id
            or authorization._runtime_order_id != (runtime_order_id or "")
            or authorization._managed_intent_id != (managed_intent_id or "")
            or authorization._runtime_action_id != runtime_action_id
            or authorization._managed_cancel_intent_id != managed_cancel_intent_id
            or capability is not self._execution_gate_capability
            or not self._bound_identity_is_current(require_active_front=True)
            or not self.is_trading_ready
            or self.auto_settlement_confirm is not False
            or self._api is None
            or self._api is not self._session_native_api
        ):
            authorization._used = True
            self._revoke_execution_gate_locked("ctp_simnow_write_authorization_scope_mismatch")
            raise CtpExecutionGateError("ctp_simnow_write_authorization_scope_mismatch")
        verifier = binding.write_intent_verifier
        if not callable(verifier):
            authorization._used = True
            raise CtpExecutionGateError("ctp_simnow_write_verifier_required")

        try:
            self._validate_runtime_simnow_credential_binding_locked(binding)
            if operation == "insert":
                identity = _order_insert_identity(native_field)
                raw_volume = getattr(native_field, "VolumeTotalOriginal", None)
                if isinstance(raw_volume, bool) or type(raw_volume) is not int or raw_volume <= 0:
                    raise ValueError("native order volume invalid")
                try:
                    price = Decimal(str(getattr(native_field, "LimitPrice", "")))
                except (InvalidOperation, TypeError, ValueError):
                    raise ValueError("native limit price invalid") from None
                if not price.is_finite() or price <= 0:
                    raise ValueError("native limit price invalid")
                direction = _native_text_field(native_field, "Direction")
                offset = _native_text_field(native_field, "CombOffsetFlag")
                hedge = _native_text_field(native_field, "CombHedgeFlag")
                order_price_type = _native_text_field(native_field, "OrderPriceType")
                time_condition = _native_text_field(native_field, "TimeCondition")
                volume_condition = _native_text_field(native_field, "VolumeCondition")
                if (
                    direction not in {"0", "1"}
                    or offset not in {"0", "1", "2", "3", "4", "5", "6"}
                    or hedge not in {"1", "2", "3", "5", "6", "7"}
                    or order_price_type != "2"
                    or time_condition != "3"
                    or volume_condition != "1"
                    or identity.instrument_id != instrument_id
                    or identity.exchange_id != exchange_id
                    or identity.field_request_id != request_id
                ):
                    raise ValueError("native order fields invalid")
                operation_scope: dict[str, Any] = {
                    "order_ref": identity.order_ref,
                    "direction": direction,
                    "offset_flag": offset,
                    "hedge_flag": hedge,
                    "volume_total_original": raw_volume,
                    "limit_price": format(price.normalize(), "f"),
                    "order_price_type": order_price_type,
                    "time_condition": time_condition,
                    "volume_condition": volume_condition,
                }
            else:
                identity = _order_action_identity(native_field)
                if (
                    identity.action_flag != "0"
                    or not identity.order_action_ref
                    or not (
                        (identity.order_ref and identity.front_id and identity.session_id)
                        or (identity.order_sys_id and identity.exchange_id)
                    )
                ):
                    raise ValueError("native cancel target invalid")
                operation_scope = {
                    "order_action_ref": identity.order_action_ref,
                    "action_flag": identity.action_flag,
                    "target_order_ref": identity.order_ref,
                    "target_front_id": identity.front_id or 0,
                    "target_session_id": identity.session_id or 0,
                    "target_order_sys_id": identity.order_sys_id,
                }
            scope = MappingProxyType(
                {
                    "schema_version": "ctp-simnow-managed-write-v1",
                    "operation": operation,
                    "td_front": authorization._td_front,
                    "md_front": authorization._md_front,
                    "environment_profile": authorization._environment_profile,
                    "account_fingerprint": authorization._account_fingerprint,
                    "trading_day": authorization._trading_day,
                    "connection_generation": authorization._connection_generation,
                    "instrument_id": authorization._instrument_id,
                    "exchange_id": authorization._exchange_id,
                    "runtime_order_id": authorization._runtime_order_id,
                    "managed_intent_id": authorization._managed_intent_id,
                    "runtime_action_id": authorization._runtime_action_id,
                    "managed_cancel_intent_id": authorization._managed_cancel_intent_id,
                    "request_id": request_id,
                    "approval_id": str(binding.approval.approval_id),
                    "approval_nonce": str(binding.approval.nonce),
                    "approval_payload_sha256": str(binding.approval.payload_sha256),
                    **operation_scope,
                }
            )
            approved = verifier(scope)
        except CtpExecutionGateError:
            authorization._used = True
            raise
        except Exception as exc:
            authorization._used = True
            raise CtpExecutionGateError("ctp_simnow_write_verifier_rejected") from exc
        if approved is not True:
            authorization._used = True
            raise CtpExecutionGateError("ctp_simnow_write_verifier_rejected")
        try:
            # The risk callback is trusted application code but may take time.
            # Refresh the signed environment/account/front binding once more
            # after it returns, immediately before native dispatch.
            self._validate_runtime_simnow_credential_binding_locked(binding)
        except CtpExecutionGateError:
            authorization._used = True
            raise
        authorization._used = True

    def configure_execution_gate(self, capability: object) -> dict[str, Any]:
        """Install the SDK-owned opaque capability and start disarmed."""

        if not _is_ctp_core_execution_authority(capability):
            raise CtpExecutionGateError("ctp_execution_gate_capability_required")
        with self._query_state_lock:
            installed = self._execution_gate_capability
            if installed is not None and installed is not capability:
                raise CtpExecutionGateError("ctp_execution_gate_already_configured")
            if installed is None:
                self._execution_gate_capability = capability
                self._execution_gate_proof = None
                self._execution_gate_proof_sha256 = None
                self._execution_gate_environment_profile = None
                self._execution_gate_strategy_identity_sha256 = None
                self._execution_gate_cycle_id = None
                self._execution_gate_revocation_reason = None
            return self._execution_gate_state_locked()

    def _issue_execution_authorization_for_core(
        self,
        capability: object,
        proof: Mapping[str, Any],
        *,
        environment_profile: str,
        environment_verified: bool,
        strategy_identity_sha256: str,
        execution_cycle_id: str,
    ) -> object:
        """Create one native arm grant after the core has checked preflight.

        This intentionally private method is the only mapping-to-grant bridge.
        ``arm_execution_gate`` itself accepts the returned opaque grant, never
        a caller-provided proof mapping.  The grant is consumed by its first
        arm attempt, including a failed context check.
        """

        with self._query_state_lock:
            self._reject_official_simnow_write_locked()
            if not _is_ctp_core_execution_authority(capability):
                raise CtpExecutionGateError("ctp_execution_gate_capability_required")
            if capability is not self._execution_gate_capability:
                raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            self._require_bound_identity_locked(require_active_front=True)
            normalized, _proof_sha256 = _execution_gate_proof(proof)
            profile = str(environment_profile or "").strip()
            if self.auto_settlement_confirm is not False:
                raise CtpExecutionGateError("ctp_execution_gate_auto_settlement_confirm_enabled")
            if not self.is_trading_ready:
                raise CtpExecutionGateError("ctp_execution_gate_session_not_trading_ready")
            if (
                environment_verified is not True
                or not profile
                or profile != normalized["environment_profile"]
                or normalized["connection_generation"] != self._connection_generation
                or normalized["account_fingerprint"] != f"acct_{self._account_fingerprint}"
                or normalized["trading_day"] != self._trading_day
                or self._api is None
                or self._api is not self._session_native_api
            ):
                raise CtpExecutionGateError("ctp_execution_gate_authorization_context_mismatch")
            if (
                not isinstance(strategy_identity_sha256, str)
                or len(strategy_identity_sha256) != 64
                or any(char not in "0123456789abcdef" for char in strategy_identity_sha256)
                or not isinstance(execution_cycle_id, str)
                or not execution_cycle_id
                or execution_cycle_id != execution_cycle_id.strip()
                or len(execution_cycle_id) > 128
            ):
                raise CtpExecutionGateError("ctp_execution_gate_authorization_identity_invalid")
            return _CtpExecutionAuthorization(
                client=self,
                capability=capability,
                proof=normalized,
                environment_profile=profile,
                strategy_identity_sha256=strategy_identity_sha256,
                execution_cycle_id=execution_cycle_id,
                preflight_epoch=self._execution_preflight_epoch,
            )

    def _issue_settlement_authorization_for_core(
        self,
        capability: object,
        *,
        environment_profile: str,
        environment_verified: bool,
        scope: str = "settlement_confirmation",
        budget: int = 1,
        observation_check: Callable[[], None] | None = None,
        observation_consume: Callable[[], None] | None = None,
    ) -> object:
        """Create one independent, account/day/generation-bound write grant."""

        with self._query_state_lock:
            self._reject_official_simnow_write_locked()
            if not _is_ctp_core_execution_authority(capability):
                raise CtpExecutionGateError("ctp_execution_gate_capability_required")
            if capability is not self._execution_gate_capability:
                raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            self._require_bound_identity_locked(require_active_front=True)
            profile = str(environment_profile or "").strip()
            if self.auto_settlement_confirm is not False:
                raise CtpExecutionGateError("ctp_execution_gate_auto_settlement_confirm_enabled")
            if (
                environment_verified is not True
                or not profile
                or self._execution_gate_proof is not None
                or not self.is_read_only_ready
                or self._connection_generation <= 0
                or not self._trading_day
                or self._api is None
                or self._api is not self._session_native_api
                or scope != "settlement_confirmation"
                or type(budget) is not int
                or budget != 1
                or ((observation_check is None) != (observation_consume is None))
                or (profile == SDK_ADMITTED_PROFILE and observation_check is None)
                or (observation_check is not None and not callable(observation_check))
                or (observation_consume is not None and not callable(observation_consume))
            ):
                raise CtpExecutionGateError("ctp_settlement_authorization_context_mismatch")
            if observation_check is not None:
                observation_check()
            return _CtpSettlementAuthorization(
                client=self,
                capability=capability,
                account_fingerprint=f"acct_{self._account_fingerprint}",
                trading_day=self._trading_day,
                connection_generation=self._connection_generation,
                environment_profile=profile,
                scope=scope,
                budget=budget,
                observation_check=observation_check,
                observation_consume=observation_consume,
            )

    def _issue_execution_authorization_for_test(
        self,
        capability: object,
        proof: Mapping[str, Any],
        *,
        strategy_identity_sha256: str = "0" * 64,
        execution_cycle_id: str = "controlled-test-cycle",
    ) -> object:
        """Explicit offline-only issuer for native contract tests.

        It remains private and requires the separately marked test authority.
        ``arm_execution_gate`` itself never accepts a proof mapping, including
        in tests, so production and fixture call paths exercise the same
        opaque one-shot consumption boundary.
        """

        if not _is_ctp_test_execution_authority(capability):
            raise CtpExecutionGateError("ctp_execution_gate_authorization_required")
        profile = str(proof.get("environment_profile") or "").strip()
        return self._issue_execution_authorization_for_core(
            capability,
            proof,
            environment_profile=profile,
            environment_verified=True,
            strategy_identity_sha256=strategy_identity_sha256,
            execution_cycle_id=execution_cycle_id,
        )

    def _issue_settlement_authorization_for_test(
        self,
        capability: object,
        *,
        environment_profile: str = "controlled-test-environment",
    ) -> object:
        """Explicit offline-only issuer for a single settlement write."""

        if not _is_ctp_test_execution_authority(capability):
            raise CtpExecutionGateError("ctp_settlement_authorization_required")
        return self._issue_settlement_authorization_for_core(
            capability,
            environment_profile=environment_profile,
            environment_verified=True,
        )

    def _revoke_execution_gate_locked(self, reason: Any) -> None:
        if self._execution_gate_capability is None:
            return
        # A revocation must invalidate every independently issued, unconsumed
        # arm grant from this native preflight.  The issuer permits more than
        # one opaque grant for controlled core workflows, so clearing only the
        # currently armed proof would otherwise leave a sibling grant usable
        # on the same account/day/generation.
        self._execution_preflight_epoch = getattr(self, "_execution_preflight_epoch", 0) + 1
        self._execution_gate_proof = None
        self._execution_gate_proof_sha256 = None
        self._execution_gate_environment_profile = None
        self._execution_gate_strategy_identity_sha256 = None
        self._execution_gate_cycle_id = None
        self._execution_gate_native_api = None
        self._runtime_simnow_credential_binding = None
        self._execution_gate_revocation_reason = _execution_gate_reason(reason)

    def _require_execution_write_locked(
        self,
        capability: object | None,
        instrument: Any,
        exchange_id: Any = None,
        *,
        operation: str | None = None,
        runtime_order_id: str | None = None,
        managed_intent_id: str | None = None,
        runtime_action_id: str | None = None,
        managed_cancel_intent_id: str | None = None,
    ) -> _CtpRuntimeSimNowWriteAuthorization | None:
        if (
            self._execution_gate_environment_profile == SDK_ADMITTED_PROFILE
            or self._direct_sim_admission_is_current_locked()
        ) and any(
            value is not None
            for value in (
                runtime_order_id,
                managed_intent_id,
                runtime_action_id,
                managed_cancel_intent_id,
            )
        ):
            raise CtpExecutionGateError("ctp_sdk_managed_identity_forbidden")
        if (
            self._is_simnow_write_restricted_locked()
            and not self._direct_sim_admission_is_current_locked()
        ):
            if operation not in {"insert", "cancel"}:
                raise CtpExecutionGateError("ctp_simnow_managed_operation_required")
            if operation == "insert" and (
                runtime_action_id is not None or managed_cancel_intent_id is not None
            ):
                raise CtpExecutionGateError("ctp_simnow_managed_operation_scope_mismatch")
            if operation == "cancel" and (not runtime_action_id or not managed_cancel_intent_id):
                raise CtpExecutionGateError("ctp_simnow_managed_operation_scope_mismatch")
            installed = self._execution_gate_capability
            if (
                not _is_ctp_core_execution_authority(capability)
                or installed is None
                or capability is not installed
            ):
                raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            self._require_bound_identity_locked(require_active_front=True)
            if (
                self.auto_settlement_confirm is not False
                or not self.is_trading_ready
                or self._api is None
                or self._api is not self._session_native_api
            ):
                raise CtpExecutionGateError("ctp_execution_gate_session_not_trading_ready")
            self._require_runtime_simnow_credential_binding_locked(
                instrument_id=str(instrument or ""),
                exchange_id=str(exchange_id or ""),
                runtime_order_id=runtime_order_id,
                managed_intent_id=managed_intent_id,
                runtime_action_id=runtime_action_id,
                managed_cancel_intent_id=managed_cancel_intent_id,
            )
            binding = self._runtime_simnow_credential_binding
            if binding is None:
                raise CtpExecutionGateError("ctp_simnow_execution_not_admitted")
            canonical_instrument = canonical_ctp_instrument(instrument, exchange_id)
            if not canonical_instrument:
                raise CtpExecutionGateError("ctp_execution_gate_instrument_mismatch")
            return _CtpRuntimeSimNowWriteAuthorization(
                client=self,
                capability=capability,
                operation=operation,
                binding=binding,
                instrument_id=str(instrument or ""),
                exchange_id=str(exchange_id or ""),
                runtime_order_id=str(runtime_order_id or ""),
                managed_intent_id=str(managed_intent_id or ""),
                runtime_action_id=runtime_action_id,
                managed_cancel_intent_id=managed_cancel_intent_id,
                preflight_epoch=self._execution_preflight_epoch,
            )
        installed = self._execution_gate_capability
        if installed is None:
            raise CtpExecutionGateError("ctp_execution_gate_capability_required")
        if capability is not installed:
            raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
        self._require_bound_identity_locked(require_active_front=True)
        proof = self._execution_gate_proof
        if proof is None:
            raise CtpExecutionGateError("ctp_execution_gate_unarmed")
        mismatches = (
            (
                self._api is None
                or self._api is not self._execution_gate_native_api
                or self._api is not self._session_native_api,
                "ctp_execution_gate_native_api_mismatch",
            ),
            (
                self._connection_generation != proof["connection_generation"],
                "ctp_execution_gate_connection_generation_mismatch",
            ),
            (
                f"acct_{self._account_fingerprint}" != proof["account_fingerprint"],
                "ctp_execution_gate_account_fingerprint_mismatch",
            ),
            (
                self._trading_day != proof["trading_day"],
                "ctp_execution_gate_trading_day_mismatch",
            ),
            (
                not self.is_trading_ready,
                "ctp_execution_gate_session_not_trading_ready",
            ),
            (
                _canonical_execution_gate_instrument(
                    proof,
                    instrument,
                    exchange_id,
                    native_wire=True,
                )
                not in _execution_gate_instruments(proof),
                "ctp_execution_gate_instrument_mismatch",
            ),
        )
        for mismatched, code in mismatches:
            if mismatched:
                self._revoke_execution_gate_locked(code)
                raise CtpExecutionGateError(code)

    def require_execution_write(
        self,
        capability: object | None,
        instrument: Any,
        exchange_id: Any = None,
    ) -> None:
        """Reject a managed order write before request IDs or native calls change."""

        with self._query_state_lock:
            self._require_execution_write_locked(capability, instrument, exchange_id)

    def arm_execution_gate(
        self,
        capability: object,
        authorization: object,
        *,
        _environment_profile: object | None = None,
        _environment_verified: object = False,
    ) -> dict[str, Any]:
        """Consume one core-issued grant to bind native order writes.

        A proof mapping is intentionally rejected here.  Public session state
        and its hashes are evidence only; they cannot establish a native write
        permission without the private, one-shot authorization created by the
        core-owned issuer above.
        """

        with self._query_state_lock:
            self._reject_official_simnow_write_locked()
            if (
                not _is_ctp_core_execution_authority(capability)
                or capability is not self._execution_gate_capability
            ):
                raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            try:
                if (
                    type(authorization) is not _CtpExecutionAuthorization
                    or authorization._seal is not _CTP_EXECUTION_AUTHORIZATION_SEAL
                    or authorization._client_ref() is not self
                    or authorization._capability is not capability
                    or authorization._used
                ):
                    raise CtpExecutionGateError("ctp_execution_gate_authorization_required")
                self._require_bound_identity_locked(require_active_front=True)
                normalized, proof_sha256 = _execution_gate_proof(authorization._proof)
                profile = authorization._environment_profile
                if (
                    authorization._preflight_epoch != self._execution_preflight_epoch
                    or not profile
                    or profile != normalized["environment_profile"]
                    or _environment_verified is not True
                    or str(_environment_profile or "").strip() != profile
                ):
                    raise CtpExecutionGateError("ctp_execution_gate_environment_profile_mismatch")
                if self.auto_settlement_confirm is not False:
                    raise CtpExecutionGateError(
                        "ctp_execution_gate_auto_settlement_confirm_enabled"
                    )
                if normalized["connection_generation"] != self._connection_generation:
                    raise CtpExecutionGateError("ctp_execution_gate_connection_generation_mismatch")
                if normalized["account_fingerprint"] != f"acct_{self._account_fingerprint}":
                    raise CtpExecutionGateError("ctp_execution_gate_account_fingerprint_mismatch")
                if normalized["trading_day"] != self._trading_day:
                    raise CtpExecutionGateError("ctp_execution_gate_trading_day_mismatch")
                if self._api is None or self._api is not self._session_native_api:
                    raise CtpExecutionGateError("ctp_execution_gate_native_api_mismatch")
                if not self.is_trading_ready:
                    raise CtpExecutionGateError("ctp_execution_gate_session_not_trading_ready")
                if self._execution_gate_proof is not None:
                    raise CtpExecutionGateError("ctp_execution_gate_already_armed")
            except CtpExecutionGateError as exc:
                if type(authorization) is _CtpExecutionAuthorization:
                    authorization._used = True
                self._revoke_execution_gate_locked(exc.code)
                raise
            authorization._used = True
            self._execution_gate_proof = normalized
            self._execution_gate_proof_sha256 = proof_sha256
            self._execution_gate_environment_profile = profile
            self._execution_gate_strategy_identity_sha256 = authorization._strategy_identity_sha256
            self._execution_gate_cycle_id = authorization._execution_cycle_id
            self._execution_gate_native_api = self._api
            self._execution_gate_revocation_reason = None
            return self._execution_gate_state_locked()

    def disarm_execution_gate(
        self,
        capability: object,
        reason: str = "execution_arm_revoked",
    ) -> dict[str, Any]:
        """Idempotently revoke managed native order writes."""

        with self._query_state_lock:
            if capability is not self._execution_gate_capability:
                raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            bounded_reason = _execution_gate_reason(reason)
            if self._execution_gate_proof is not None:
                self._revoke_execution_gate_locked(bounded_reason)
            else:
                # An explicit disarm is also a revocation boundary when no
                # proof is currently armed: sibling opaque grants may still
                # exist and must require a new preflight.
                self._execution_preflight_epoch = getattr(self, "_execution_preflight_epoch", 0) + 1
                if self._execution_gate_revocation_reason is None:
                    self._execution_gate_revocation_reason = bounded_reason
            return self._execution_gate_state_locked()

    def arm_execution_for_registered_sim(
        self,
        *,
        instrument_id: str,
        exchange_id: str = "",
        md_front: str = "",
        strategy_identity_sha256: str,
        execution_cycle_id: str,
        preflight_sha256: str,
        settlement_timeout: float = 15.0,
    ) -> tuple[object, dict[str, Any]]:
        """Arm native order writes for a frozen simulation front.

        This is the typed admission entry for direct (non-SDK-managed) CTP
        callers that run against a *simulation* front whose endpoint pair is
        frozen in ``ctp_env_selector``: either a registered broker simulation
        or an official SimNow whitelist pair.  It grants the same invariants
        the SimNow demo path grants — bound identity, settlement-confirm
        disabled, a trading-ready session, a one-shot arm, and per-write
        revalidation — and can never arm a production front because the
        session's TD front must match a frozen registry entry exactly.

        Sequence (each step fail-closed):
          1. prove bound identity + registered front pair (disarmed);
          2. install the core capability;
          3. if the session is not trading-ready yet, submit the explicitly
             authorized settlement confirmation and verify the server
             readback (settlement grants require a disarmed gate);
          4. issue the one-shot execution authorization and arm.

        Returns ``(capability, gate_state)``; the opaque capability must be
        passed to ``submit_order_insert``/``submit_order_action``.  Arming is
        idempotent while the current arm already authorizes the instrument.
        """
        from bt_api_ctp.ctp_env_selector import (
            verify_official_simnow_profile,
            verify_registered_broker_sim_profile,
        )

        def _require_hash(value: Any, code: str) -> str:
            text = str(value or "").strip().lower()
            if len(text) != 64 or any(char not in "0123456789abcdef" for char in text):
                raise CtpExecutionGateError(code)
            return text

        # ---- Phase 1: identity/environment proof, capability, idempotency ----
        with self._query_state_lock:
            self._require_bound_identity_locked(require_active_front=True)
            profile = registered_broker_sim_profile_for_td_front(self._bound_front)
            official_simnow = False
            if not profile:
                profile = official_simnow_profile_for_td_front(self._bound_front)
                official_simnow = bool(profile)
            if not profile:
                raise CtpExecutionGateError("ctp_execution_gate_environment_unverified")
            if md_front:
                pair_ok = (
                    verify_official_simnow_profile(self._bound_front, md_front, profile)
                    if official_simnow
                    else verify_registered_broker_sim_profile(self._bound_front, md_front, profile)
                )
                if not pair_ok:
                    raise CtpExecutionGateError("ctp_execution_gate_environment_unverified")
            self._direct_sim_admission_profile = profile
            if self.auto_settlement_confirm is not False:
                raise CtpExecutionGateError("ctp_execution_gate_auto_settlement_confirm_enabled")

            instrument = canonical_ctp_instrument(instrument_id, exchange_id)
            if not instrument:
                raise CtpExecutionGateError("ctp_execution_gate_invalid_proof")

            capability = self._execution_gate_capability
            if capability is None:
                capability = _issue_ctp_execution_authority_for_core()
                self.configure_execution_gate(capability)
            if (
                self._execution_gate_proof is not None
                and self._execution_gate_revocation_reason is None
                and self._execution_gate_environment_profile == profile
                and instrument in _execution_gate_instruments(self._execution_gate_proof)
            ):
                return capability, dict(self._execution_gate_state_locked())

        # ---- Phase 2: settlement confirmation (needs a disarmed gate) ----
        # Both calls wait on server callbacks, so they must not run under the
        # query lock.
        if not self.is_trading_ready:
            with self._query_state_lock:
                settlement_authorization = self._issue_settlement_authorization_for_core(
                    capability,
                    environment_profile=profile,
                    environment_verified=True,
                )
            confirmed = self.confirm_settlement(
                max(float(settlement_timeout), 0.0),
                _execution_capability=capability,
                _settlement_authorization=settlement_authorization,
                _settlement_environment_profile=profile,
                _settlement_environment_verified=True,
            )
            if confirmed:
                self.verify_settlement_confirmation(timeout=max(float(settlement_timeout), 0.0))
            if not self.is_trading_ready:
                raise CtpExecutionGateError("ctp_execution_gate_settlement_not_confirmed")

        # ---- Phase 3: one-shot execution authorization + arm ----
        with self._query_state_lock:
            self._require_bound_identity_locked(require_active_front=True)
            resolved_profile = registered_broker_sim_profile_for_td_front(self._bound_front)
            if not resolved_profile:
                resolved_profile = official_simnow_profile_for_td_front(self._bound_front)
            if resolved_profile != profile:
                raise CtpExecutionGateError("ctp_execution_gate_environment_unverified")
            if not self.is_trading_ready:
                raise CtpExecutionGateError("ctp_execution_gate_session_not_trading_ready")

            preflight = _require_hash(preflight_sha256, "ctp_execution_gate_invalid_proof")
            strategy_identity = _require_hash(
                strategy_identity_sha256,
                "ctp_execution_gate_authorization_identity_invalid",
            )
            cycle_id = str(execution_cycle_id or "").strip()
            if not cycle_id or cycle_id != execution_cycle_id or len(cycle_id) > 128:
                raise CtpExecutionGateError("ctp_execution_gate_authorization_identity_invalid")

            native_digest = self._registered_sim_file_digest(
                "bt_api_ctp.ctp._ctp", "ctp_execution_gate_sim_measurement_unavailable"
            )
            package_digest = self._registered_sim_file_digest(
                "bt_api_ctp.ctp.client", "ctp_execution_gate_sim_measurement_unavailable"
            )
            source_digest = self._registered_sim_file_digest(
                "bt_api_ctp.ctp_env_selector",
                "ctp_execution_gate_sim_measurement_unavailable",
            )
            receipt = hashlib.sha256(
                "|".join(
                    (
                        "registered-sim",
                        strategy_identity,
                        cycle_id,
                        profile,
                        instrument,
                        str(self._trading_day),
                        str(self._connection_generation),
                    )
                ).encode("utf-8")
            ).hexdigest()
            dependency_digest = hashlib.sha256(
                (native_digest + package_digest + source_digest).encode("ascii")
            ).hexdigest()
            proof = {
                "account_fingerprint": f"acct_{self._account_fingerprint}",
                "trading_day": self._trading_day,
                "instrument": instrument,
                "connection_generation": self._connection_generation,
                "environment_profile": profile,
                "preflight_sha256": preflight,
                "receipt_sha256": receipt,
                "native_sha256": native_digest,
                "ctp_package_sha256": package_digest,
                "source_hashes_sha256": source_digest,
                "dependency_hashes_sha256": dependency_digest,
            }
            authorization = self._issue_execution_authorization_for_core(
                capability,
                proof,
                environment_profile=profile,
                environment_verified=True,
                strategy_identity_sha256=strategy_identity,
                execution_cycle_id=cycle_id,
            )
            state = self.arm_execution_gate(
                capability,
                authorization,
                _environment_profile=profile,
                _environment_verified=True,
            )
            return capability, dict(state)

    def record_sdk_write_admission(self) -> None:
        """Record that bt_api_py write admission admitted writes for this session.

        The SDK made the admission decision; this provider only records the
        bound TD front it applies to.  No front registry is consulted: the
        same code path serves simulation and production accounts (D62-01).
        The record is revalidated on every write against the bound front.
        """

        with self._query_state_lock:
            self._require_bound_identity_locked(require_active_front=True)
            if self.auto_settlement_confirm is not False:
                raise CtpExecutionGateError("ctp_execution_gate_auto_settlement_confirm_enabled")
            self._sdk_admitted_front = self._bound_front
            self._direct_sim_admission_profile = SDK_ADMITTED_PROFILE

    def clear_sdk_write_admission(self) -> None:
        with self._query_state_lock:
            if self._direct_sim_admission_profile == SDK_ADMITTED_PROFILE:
                self._direct_sim_admission_profile = None
            self._sdk_admitted_front = None

    def login_clock_observation(self) -> dict[str, Any]:
        """Exchange clocks from the last login response plus local receive instants."""

        with self._query_state_lock:
            return {
                "exchange_times": dict(self._login_exchange_times),
                "local_received_ns": self._login_local_received_ns,
                "local_monotonic_ns": self._login_local_monotonic_ns,
                "trading_day": self._trading_day,
                "connection_generation": self._connection_generation,
            }

    def confirm_settlement_for_sdk_admission(
        self,
        capability: object,
        *,
        observation_check: Callable[[], None],
        observation_consume: Callable[[], None],
        timeout: float = 15.0,
    ) -> bool:
        """Confirm today's settlement after SDK admission (D62-20).

        Requires :meth:`record_sdk_write_admission` and a disarmed gate holding
        ``capability``.  Returns True only after the server readback shows the
        confirmation for this account and trading day.
        """

        with self._query_state_lock:
            if not self._direct_sim_admission_is_current_locked():
                raise CtpExecutionGateError("ctp_execution_gate_environment_unverified")
            if not callable(observation_check) or not callable(observation_consume):
                raise CtpExecutionGateError("ctp_settlement_authorization_required")
            observation_check()
            original_scope = (
                self._connection_generation,
                self._account_fingerprint,
                self._trading_day,
                self._api,
                self._spi,
            )
            settlement_authorization = self._issue_settlement_authorization_for_core(
                capability,
                environment_profile=SDK_ADMITTED_PROFILE,
                environment_verified=True,
                observation_check=observation_check,
                observation_consume=observation_consume,
            )
            if (
                self._settlement_state == "confirmed"
                and not self._has_current_settlement_readback_locked()
            ):
                self._settlement_state = "not_requested"
        confirmed = self.confirm_settlement(
            max(float(timeout), 0.0),
            _execution_capability=capability,
            _settlement_authorization=settlement_authorization,
            _settlement_environment_profile=SDK_ADMITTED_PROFILE,
            _settlement_environment_verified=True,
        )
        if confirmed:
            with self._query_state_lock:
                if (
                    (self._connection_generation, self._account_fingerprint, self._trading_day)
                    != original_scope[:3]
                    or self._api is not original_scope[3]
                    or self._spi is not original_scope[4]
                ):
                    return False
            readback = self._read_direct_settlement_status(timeout=max(float(timeout), 0.0))
            with self._query_state_lock:
                return bool(
                    readback == "confirmed"
                    and (self._connection_generation, self._account_fingerprint, self._trading_day)
                    == original_scope[:3]
                    and self._api is original_scope[3]
                    and self._spi is original_scope[4]
                    and self.is_trading_ready
                )
        return False

    def arm_execution_for_sdk_admission(
        self,
        *,
        capability: object,
        instrument_id: str,
        exchange_id: str,
        strategy_identity_sha256: str,
        execution_cycle_id: str,
        preflight_sha256: str,
    ) -> dict[str, Any]:
        """Arm native writes for one instrument after SDK admission.

        Same native invariants as :meth:`arm_execution_for_registered_sim`
        (bound identity, trading-ready session, one-shot authorization,
        per-write revalidation) without any front registry decision: the SDK
        already decided admission.  Settlement must be confirmed beforehand
        (:meth:`confirm_settlement_for_sdk_admission`).
        """

        def _require_hash(value: Any, code: str) -> str:
            text = str(value or "").strip().lower()
            if len(text) != 64 or any(char not in "0123456789abcdef" for char in text):
                raise CtpExecutionGateError(code)
            return text

        with self._query_state_lock:
            self._require_bound_identity_locked(require_active_front=True)
            if not self._direct_sim_admission_is_current_locked():
                raise CtpExecutionGateError("ctp_execution_gate_environment_unverified")
            if self.auto_settlement_confirm is not False:
                raise CtpExecutionGateError("ctp_execution_gate_auto_settlement_confirm_enabled")
            instrument = canonical_ctp_instrument(instrument_id, exchange_id)
            if not instrument:
                raise CtpExecutionGateError("ctp_execution_gate_invalid_proof")
            if self._execution_gate_capability is not capability:
                raise CtpExecutionGateError("ctp_execution_gate_capability_mismatch")
            if (
                self._execution_gate_proof is not None
                and self._execution_gate_revocation_reason is None
                and self._execution_gate_environment_profile == SDK_ADMITTED_PROFILE
                and instrument in _execution_gate_instruments(self._execution_gate_proof)
            ):
                return dict(self._execution_gate_state_locked())
            if not self.is_trading_ready:
                raise CtpExecutionGateError("ctp_execution_gate_session_not_trading_ready")
            preflight = _require_hash(preflight_sha256, "ctp_execution_gate_invalid_proof")
            strategy_identity = _require_hash(
                strategy_identity_sha256,
                "ctp_execution_gate_authorization_identity_invalid",
            )
            cycle_id = str(execution_cycle_id or "").strip()
            if not cycle_id or cycle_id != execution_cycle_id or len(cycle_id) > 128:
                raise CtpExecutionGateError("ctp_execution_gate_authorization_identity_invalid")
            native_digest = self._registered_sim_file_digest(
                "bt_api_ctp.ctp._ctp", "ctp_execution_gate_sim_measurement_unavailable"
            )
            package_digest = self._registered_sim_file_digest(
                "bt_api_ctp.ctp.client", "ctp_execution_gate_sim_measurement_unavailable"
            )
            source_digest = self._registered_sim_file_digest(
                "bt_api_ctp.ctp_env_selector",
                "ctp_execution_gate_sim_measurement_unavailable",
            )
            receipt = hashlib.sha256(
                "|".join(
                    (
                        SDK_ADMITTED_PROFILE,
                        strategy_identity,
                        cycle_id,
                        instrument,
                        str(self._trading_day),
                        str(self._connection_generation),
                    )
                ).encode("utf-8")
            ).hexdigest()
            dependency_digest = hashlib.sha256(
                (native_digest + package_digest + source_digest).encode("ascii")
            ).hexdigest()
            proof = {
                "account_fingerprint": f"acct_{self._account_fingerprint}",
                "trading_day": self._trading_day,
                "instrument": instrument,
                "connection_generation": self._connection_generation,
                "environment_profile": SDK_ADMITTED_PROFILE,
                "preflight_sha256": preflight,
                "receipt_sha256": receipt,
                "native_sha256": native_digest,
                "ctp_package_sha256": package_digest,
                "source_hashes_sha256": source_digest,
                "dependency_hashes_sha256": dependency_digest,
            }
            authorization = self._issue_execution_authorization_for_core(
                capability,
                proof,
                environment_profile=SDK_ADMITTED_PROFILE,
                environment_verified=True,
                strategy_identity_sha256=strategy_identity,
                execution_cycle_id=cycle_id,
            )
            state = self.arm_execution_gate(
                capability,
                authorization,
                _environment_profile=SDK_ADMITTED_PROFILE,
                _environment_verified=True,
            )
            return dict(state)

    @staticmethod
    def _registered_sim_file_digest(module_name: str, error_code: str) -> str:
        """Measure one shipped module file for the registered-sim proof."""
        module = sys.modules.get(module_name)
        if module is None:
            import importlib

            try:
                module = importlib.import_module(module_name)
            except Exception as exc:  # pragma: no cover - measurement is optional at import time
                raise CtpExecutionGateError(error_code) from exc
        path = getattr(module, "__file__", "")
        if not path or not os.path.isfile(path):
            raise CtpExecutionGateError(error_code)
        digest = hashlib.sha256()
        try:
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(chunk)
        except OSError as exc:
            raise CtpExecutionGateError(error_code) from exc
        return digest.hexdigest()
