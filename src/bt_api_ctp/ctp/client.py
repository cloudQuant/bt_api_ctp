"""
高层封装 / High-level CTP Client Wrappers

提供简洁的 API，减少样板代码。3 行即可收行情或完成交易登录。

用法 / Usage:

    # 行情客户端
    from bt_api_ctp.ctp.client import MdClient

    def on_tick(data):
        print(data.InstrumentID, data.LastPrice)

    client = MdClient("tcp://182.254.243.31:30011", "9999", "user", "pass")
    client.on_tick = on_tick
    client.subscribe(["IF2603", "IC2603"])
    client.start()  # 阻塞

    # 交易客户端
    from bt_api_ctp.ctp.client import TraderClient

    client = TraderClient("tcp://182.254.243.31:30001", "9999", "user", "pass",
                          app_id="simnow_client_test", auth_code="0000000000000000")
    client.start()
    client.wait_ready(timeout=15)
    print(client.query_account())
"""


# ruff: noqa: F401

from __future__ import annotations

import hashlib
import importlib.machinery
import json
import logging
import math
import os
import queue
import re
import sys
import tempfile
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import urlsplit

from bt_api_ctp.ctp_env_selector import (
    is_official_simnow_td_front,
    official_simnow_profile_for_td_front,
    registered_broker_sim_profile_for_td_front,
)
from bt_api_ctp.execution_instrument import (
    canonical_ctp_bundle_instrument,
    canonical_ctp_instrument,
)
from bt_api_ctp.execution_instrument import (
    canonical_ctp_bundle_wire_instrument as _canonical_ctp_bundle_wire_instrument,
)
from bt_api_ctp.instrument import normalize_ctp_instrument
from bt_api_ctp.md_diagnostics import (
    MdLoginBrokerIdShape,
    MdLoginCallbackDiagnostic,
    MdLoginCallbackDisposition,
    MdLoginNativeFieldShape,
    MdLoginRequestIdRelation,
    MdLoginResponseErrorStatus,
    MdLoginTradingDayShape,
    MdLoginUserIdShape,
    identity_shape,
    request_id_relation,
    response_error_status,
    source_text,
    trading_day_shape,
)
from bt_api_ctp.md_identity import MdIdentityObservation
from bt_api_ctp.native_session_id import is_ctp_session_id
from bt_api_ctp.order_action import CtpOrderActionEvidence
from bt_api_ctp.query import (
    QUERY_COMPLETION_ORIGINS,
    QueryResult,
    _attach_query_source,
    _new_query_session_scope,
    _new_query_source,
    _query_records_digest,
    _QuerySessionScope,
    native_account_query_filters,
)
from bt_api_ctp.trusted_flow import flow_binding, trusted_flow

from . import _ctp_base

# CTP-Q02-02: lifecycle value types moved to ``ctp/_client_values.py``; direct
# aliases keep the same class objects under the ``bt_api_ctp.ctp.client`` path.
from ._client_values import (
    CtpNativeJoinObservation,
    CtpNativeJoinWaitResult,
    CtpNativeStartupAttempt,
    CtpNativeStartupStopReceipt,
    CtpNativeStopReceipt,
)
from ._ctp_base import (
    CtpNativeAbiError,
)
from ._ctp_base import (
    get_ctp_native_diagnostics as _get_vendored_ctp_native_diagnostics,
)
from ._ctp_base import (
    is_ctp_native_loaded as _is_vendored_ctp_native_loaded,
)
from .callback_events import CtpTraderCallbackSourceEvent, snapshot_exact_fields
from .callback_ingress import SKIP_ORIGINAL_CALLBACK as _CALLBACK_INGRESS_SKIP_ORIGINAL
from .client_auth_models import (
    _CTP_CORE_EXECUTION_AUTHORITY_SEAL as _CTP_CORE_EXECUTION_AUTHORITY_SEAL,
)
from .client_auth_models import (
    _CTP_DIRECT_NATIVE_WRITE_AUTHORIZATION_SEAL as _CTP_DIRECT_NATIVE_WRITE_AUTHORIZATION_SEAL,
)
from .client_auth_models import (
    _CTP_EXECUTION_AUTHORIZATION_SEAL as _CTP_EXECUTION_AUTHORIZATION_SEAL,
)
from .client_auth_models import (
    _CTP_EXECUTION_GATE_BUNDLE_PROOF_FIELDS as _CTP_EXECUTION_GATE_BUNDLE_PROOF_FIELDS,
)
from .client_auth_models import (
    _CTP_EXECUTION_GATE_BUNDLE_SCOPE_VERSION as _CTP_EXECUTION_GATE_BUNDLE_SCOPE_VERSION,
)
from .client_auth_models import (
    _CTP_EXECUTION_GATE_HASH_FIELDS as _CTP_EXECUTION_GATE_HASH_FIELDS,
)
from .client_auth_models import (
    _CTP_EXECUTION_GATE_PROOF_FIELDS as _CTP_EXECUTION_GATE_PROOF_FIELDS,
)
from .client_auth_models import (
    _CTP_GATE_REASON_RE as _CTP_GATE_REASON_RE,
)
from .client_auth_models import (
    _CTP_MANAGED_ACTION_ID_RE as _CTP_MANAGED_ACTION_ID_RE,
)
from .client_auth_models import (
    _CTP_MANAGED_INTENT_ID_RE as _CTP_MANAGED_INTENT_ID_RE,
)
from .client_auth_models import (
    _CTP_MANAGED_NATIVE_ACTION_REF_RE as _CTP_MANAGED_NATIVE_ACTION_REF_RE,
)
from .client_auth_models import (
    _CTP_MANAGED_ORDER_REF_RE as _CTP_MANAGED_ORDER_REF_RE,
)
from .client_auth_models import (
    _CTP_MANAGED_ORDER_SYS_ID_RE as _CTP_MANAGED_ORDER_SYS_ID_RE,
)
from .client_auth_models import (
    _CTP_MANAGED_RUNTIME_ORDER_ID_RE as _CTP_MANAGED_RUNTIME_ORDER_ID_RE,
)
from .client_auth_models import (
    _CTP_MANAGED_SIMNOW_PROFILES as _CTP_MANAGED_SIMNOW_PROFILES,
)
from .client_auth_models import (
    _CTP_PUBLIC_NATIVE_READ_CALLS as _CTP_PUBLIC_NATIVE_READ_CALLS,
)
from .client_auth_models import (
    _CTP_SIMNOW_WRITE_AUTHORIZATION_SEAL as _CTP_SIMNOW_WRITE_AUTHORIZATION_SEAL,
)
from .client_auth_models import (
    CtpExecutionGateError as CtpExecutionGateError,
)
from .client_auth_models import (
    CtpNativeCallbackConsumerError as CtpNativeCallbackConsumerError,
)
from .client_auth_models import (
    CtpRuntimeSimNowCredentialBinding as CtpRuntimeSimNowCredentialBinding,
)
from .client_auth_models import (
    _canonical_execution_gate_instrument as _canonical_execution_gate_instrument,
)
from .client_auth_models import (
    _copy_managed_order_action_field as _copy_managed_order_action_field,
)
from .client_auth_models import (
    _CtpCoreExecutionAuthority as _CtpCoreExecutionAuthority,
)
from .client_auth_models import (
    _CtpDirectNativeWriteAuthorization as _CtpDirectNativeWriteAuthorization,
)
from .client_auth_models import (
    _CtpExecutionAuthorization as _CtpExecutionAuthorization,
)
from .client_auth_models import (
    _CtpNativeRequestDeadlineExpired as _CtpNativeRequestDeadlineExpired,
)
from .client_auth_models import (
    _CtpNativeRequestDispatchOutcome as _CtpNativeRequestDispatchOutcome,
)
from .client_auth_models import (
    _CtpRuntimeSimNowWriteAuthorization as _CtpRuntimeSimNowWriteAuthorization,
)
from .client_auth_models import (
    _CtpSettlementAuthorization as _CtpSettlementAuthorization,
)
from .client_auth_models import (
    _execution_gate_instruments as _execution_gate_instruments,
)
from .client_auth_models import (
    _execution_gate_proof as _execution_gate_proof,
)
from .client_auth_models import (
    _execution_gate_reason as _execution_gate_reason,
)
from .client_auth_models import (
    _is_ctp_core_execution_authority as _is_ctp_core_execution_authority,
)
from .client_auth_models import (
    _is_ctp_test_execution_authority as _is_ctp_test_execution_authority,
)
from .client_auth_models import (
    _is_execution_gate_bundle as _is_execution_gate_bundle,
)
from .client_auth_models import (
    _issue_ctp_execution_authority_for_core as _issue_ctp_execution_authority_for_core,
)
from .client_auth_models import (
    _issue_ctp_execution_authority_for_test as _issue_ctp_execution_authority_for_test,
)
from .client_auth_models import (
    _ManagedTraderApiView as _ManagedTraderApiView,
)
from .client_auth_models import (
    _NativeCallbackEventConsumerLease as _NativeCallbackEventConsumerLease,
)
from .client_auth_models import (
    _NativeCallbackEventConsumerToken as _NativeCallbackEventConsumerToken,
)
from .client_auth_models import (
    _parse_utc_timestamp as _parse_utc_timestamp,
)
from .client_auth_models import (
    _validate_managed_cancel_identity as _validate_managed_cancel_identity,
)
from .client_auth_models import (
    _validate_managed_cancel_native_fields as _validate_managed_cancel_native_fields,
)
from .client_auth_models import (
    _validate_managed_cancel_target_values as _validate_managed_cancel_target_values,
)
from .client_auth_models import (
    empty_ctp_request_counts as empty_ctp_request_counts,
)
from .client_md import (
    MdClient as MdClient,
)
from .client_md_diagnostic import (
    OneShotMdDiagnosticClient as OneShotMdDiagnosticClient,
)
from .client_md_diagnostic import (
    _one_shot_md_callback as _one_shot_md_callback,
)
from .client_md_diagnostic import (
    _OneShotMdDiagnosticSpi as _OneShotMdDiagnosticSpi,
)
from .client_md_spi import (
    _fence_md_spi_callback as _fence_md_spi_callback,
)
from .client_md_spi import (
    _MdLoginError as _MdLoginError,
)
from .client_md_spi import (
    _MdSpi as _MdSpi,
)
from .client_native_lifecycle import (
    _CLAIMED_CTP_NATIVE_JOIN_API_IDS as _CLAIMED_CTP_NATIVE_JOIN_API_IDS,
)
from .client_native_lifecycle import (
    _CTP_QUERY_SLOT_POLL_SECONDS as _CTP_QUERY_SLOT_POLL_SECONDS,
)
from .client_native_lifecycle import (
    _CTP_STOP_POLL_SECONDS as _CTP_STOP_POLL_SECONDS,
)
from .client_native_lifecycle import (
    _MAX_CTP_STOP_WAIT_SECONDS as _MAX_CTP_STOP_WAIT_SECONDS,
)
from .client_native_lifecycle import (
    _MAX_NATIVE_JOIN_WAIT_SECONDS as _MAX_NATIVE_JOIN_WAIT_SECONDS,
)
from .client_native_lifecycle import (
    _MAX_QUERY_RECORDS as _MAX_QUERY_RECORDS,
)
from .client_native_lifecycle import (
    _MD_NATIVE_REQUEST_NOT_STARTED as _MD_NATIVE_REQUEST_NOT_STARTED,
)
from .client_native_lifecycle import (
    _NO_EXPECTED_NATIVE_API as _NO_EXPECTED_NATIVE_API,
)
from .client_native_lifecycle import (
    _POISONED_CTP_NATIVE_SESSION_API_IDS as _POISONED_CTP_NATIVE_SESSION_API_IDS,
)
from .client_native_lifecycle import (
    _QUERY_FILTER_UNSET as _QUERY_FILTER_UNSET,
)
from .client_native_lifecycle import (
    _RELEASED_CTP_NATIVE_SESSION_API_IDS as _RELEASED_CTP_NATIVE_SESSION_API_IDS,
)
from .client_native_lifecycle import (
    _RELEASED_CTP_NATIVE_SESSION_APIS as _RELEASED_CTP_NATIVE_SESSION_APIS,
)
from .client_native_lifecycle import (
    _RELEASING_CTP_NATIVE_SESSION_API_IDS as _RELEASING_CTP_NATIVE_SESSION_API_IDS,
)
from .client_native_lifecycle import (
    _RETIRED_CTP_NATIVE_SESSIONS as _RETIRED_CTP_NATIVE_SESSIONS,
)
from .client_native_lifecycle import (
    _RETIRED_CTP_NATIVE_SESSIONS_LOCK as _RETIRED_CTP_NATIVE_SESSIONS_LOCK,
)
from .client_native_lifecycle import (
    _RETURNED_CTP_NATIVE_JOIN_API_IDS as _RETURNED_CTP_NATIVE_JOIN_API_IDS,
)
from .client_native_lifecycle import (
    _TRADER_CALLBACK_RSP_INFO_FIELDS as _TRADER_CALLBACK_RSP_INFO_FIELDS,
)
from .client_native_lifecycle import (
    _TRADER_LOGIN_CLOCK_SEAL as _TRADER_LOGIN_CLOCK_SEAL,
)
from .client_native_lifecycle import (
    _TRADER_LOGIN_IDENTITY_SEAL as _TRADER_LOGIN_IDENTITY_SEAL,
)
from .client_native_lifecycle import (
    _TRADER_ORDER_ACTION_CALLBACK_FIELDS as _TRADER_ORDER_ACTION_CALLBACK_FIELDS,
)
from .client_native_lifecycle import (
    _TRADER_ORDER_CALLBACK_FIELDS as _TRADER_ORDER_CALLBACK_FIELDS,
)
from .client_native_lifecycle import (
    CTP_REQUEST_COUNT_KEYS as CTP_REQUEST_COUNT_KEYS,
)
from .client_native_lifecycle import (
    SDK_ADMITTED_PROFILE as SDK_ADMITTED_PROFILE,
)
from .client_native_lifecycle import (
    _claim_ctp_native_join as _claim_ctp_native_join,
)
from .client_native_lifecycle import (
    _clear_ctp_native_join_observer_policy as _clear_ctp_native_join_observer_policy,
)
from .client_native_lifecycle import (
    _ctp_native_api_release_confirmed as _ctp_native_api_release_confirmed,
)
from .client_native_lifecycle import (
    _ctp_native_api_release_poisoned as _ctp_native_api_release_poisoned,
)
from .client_native_lifecycle import (
    _ctp_native_api_released_locked as _ctp_native_api_released_locked,
)
from .client_native_lifecycle import (
    _ctp_native_deferred_owner_cleanup_pending as _ctp_native_deferred_owner_cleanup_pending,
)
from .client_native_lifecycle import (
    _ctp_native_join_claimed as _ctp_native_join_claimed,
)
from .client_native_lifecycle import (
    _ctp_native_join_observer_policy as _ctp_native_join_observer_policy,
)
from .client_native_lifecycle import (
    _ctp_native_join_returned as _ctp_native_join_returned,
)
from .client_native_lifecycle import (
    _CtpNativeJoinTracker as _CtpNativeJoinTracker,
)
from .client_native_lifecycle import (
    _gateway_partial_source_change as _gateway_partial_source_change,
)
from .client_native_lifecycle import (
    _make_ctp_native_stop_receipt as _make_ctp_native_stop_receipt,
)
from .client_native_lifecycle import (
    _mark_ctp_native_join_returned as _mark_ctp_native_join_returned,
)
from .client_native_lifecycle import (
    _poison_ctp_native_session_after_detach_failure as _poison_ctp_native_session_after_detach_failure,
)
from .client_native_lifecycle import (
    _register_ctp_native_api as _register_ctp_native_api,
)
from .client_native_lifecycle import (
    _release_ctp_native_api_immediately as _release_ctp_native_api_immediately,
)
from .client_native_lifecycle import (
    _release_ctp_native_api_once as _release_ctp_native_api_once,
)
from .client_native_lifecycle import (
    _release_retired_ctp_native_session_after_join as _release_retired_ctp_native_session_after_join,
)
from .client_native_lifecycle import (
    _release_retired_ctp_native_session_without_join as _release_retired_ctp_native_session_without_join,
)
from .client_native_lifecycle import (
    _retain_live_ctp_native_session as _retain_live_ctp_native_session,
)
from .client_native_lifecycle import (
    _set_retired_ctp_native_session_join_thread as _set_retired_ctp_native_session_join_thread,
)
from .client_runtime_query_models import (
    _CTP_RUNTIME_SOURCE as _CTP_RUNTIME_SOURCE,
)
from .client_runtime_query_models import (
    _NONBLOCKING_QUERY_KINDS as _NONBLOCKING_QUERY_KINDS,
)
from .client_runtime_query_models import (
    _QUERY_RECORD_FIELD_ALLOWLIST as _QUERY_RECORD_FIELD_ALLOWLIST,
)
from .client_runtime_query_models import (
    CtpInstrumentQueryHandle as CtpInstrumentQueryHandle,
)
from .client_runtime_query_models import (
    CtpOrderInsertEvidence as CtpOrderInsertEvidence,
)
from .client_runtime_query_models import (
    CtpQueryHandle as CtpQueryHandle,
)
from .client_runtime_query_models import (
    _AsyncInstrumentQuery as _AsyncInstrumentQuery,
)
from .client_runtime_query_models import (
    _check_native_module as _check_native_module,
)
from .client_runtime_query_models import (
    _ctp_python_package_identity as _ctp_python_package_identity,
)
from .client_runtime_query_models import (
    _ctp_python_package_identity_report as _ctp_python_package_identity_report,
)
from .client_runtime_query_models import (
    _flow_dir as _flow_dir,
)
from .client_runtime_query_models import (
    _format_selected_native_diagnostics as _format_selected_native_diagnostics,
)
from .client_runtime_query_models import (
    _is_native_extension_path as _is_native_extension_path,
)
from .client_runtime_query_models import (
    _is_vendored_native_trader_api as _is_vendored_native_trader_api,
)
from .client_runtime_query_models import (
    _managed_order_action_field_snapshot as _managed_order_action_field_snapshot,
)
from .client_runtime_query_models import (
    _ManagedOrderActionFieldSnapshot as _ManagedOrderActionFieldSnapshot,
)
from .client_runtime_query_models import (
    _native_callback_flag as _native_callback_flag,
)
from .client_runtime_query_models import (
    _native_field_value as _native_field_value,
)
from .client_runtime_query_models import (
    _native_int_field as _native_int_field,
)
from .client_runtime_query_models import (
    _native_int_value as _native_int_value,
)
from .client_runtime_query_models import (
    _native_text_field as _native_text_field,
)
from .client_runtime_query_models import (
    _native_text_value as _native_text_value,
)
from .client_runtime_query_models import (
    _NonblockingQuery as _NonblockingQuery,
)
from .client_runtime_query_models import (
    _order_action_identity as _order_action_identity,
)
from .client_runtime_query_models import (
    _order_insert_identity as _order_insert_identity,
)
from .client_runtime_query_models import (
    _OrderActionIdentity as _OrderActionIdentity,
)
from .client_runtime_query_models import (
    _OrderInsertIdentity as _OrderInsertIdentity,
)
from .client_runtime_query_models import (
    _progressive_query_wait_limits as _progressive_query_wait_limits,
)
from .client_runtime_query_models import (
    _query_filter_items as _query_filter_items,
)
from .client_runtime_query_models import (
    _query_lock_until as _query_lock_until,
)
from .client_runtime_query_models import (
    _query_parameter_items as _query_parameter_items,
)
from .client_runtime_query_models import (
    _QueryAccumulator as _QueryAccumulator,
)
from .client_runtime_query_models import (
    _QueryRecordSnapshot as _QueryRecordSnapshot,
)
from .client_runtime_query_models import (
    _read_native_query_filter_items as _read_native_query_filter_items,
)
from .client_runtime_query_models import (
    _read_native_query_parameter_items as _read_native_query_parameter_items,
)
from .client_runtime_query_models import (
    _restrict_query_record as _restrict_query_record,
)
from .client_runtime_query_models import (
    _rsp_error as _rsp_error,
)
from .client_runtime_query_models import (
    _runtime_module_prefix as _runtime_module_prefix,
)
from .client_runtime_query_models import (
    _select_ctp_runtime_source as _select_ctp_runtime_source,
)
from .client_runtime_query_models import (
    _selected_runtime_modules as _selected_runtime_modules,
)
from .client_runtime_query_models import (
    _sha256_file as _sha256_file,
)
from .client_runtime_query_models import (
    _snapshot_ctp_field as _snapshot_ctp_field,
)
from .client_runtime_query_models import (
    _snapshot_query_record as _snapshot_query_record,
)
from .client_runtime_query_models import (
    _submit_trader_user_login as _submit_trader_user_login,
)
from .client_runtime_query_models import (
    get_ctp_native_diagnostics as get_ctp_native_diagnostics,
)
from .client_runtime_query_models import (
    get_ctp_runtime_source as get_ctp_runtime_source,
)
from .client_runtime_query_models import (
    is_ctp_native_loaded as is_ctp_native_loaded,
)
from .client_trader_ingress_helpers import (
    _CTP_INGRESS_SAFE_REQUEST_METHODS as _CTP_INGRESS_SAFE_REQUEST_METHODS,
)
from .client_trader_ingress_helpers import (
    _CTP_MANAGED_BINDING_PAYLOAD_KEYS as _CTP_MANAGED_BINDING_PAYLOAD_KEYS,
)
from .client_trader_ingress_helpers import (
    _CTP_MANAGED_CANCEL_OPTIONAL_FIELDS as _CTP_MANAGED_CANCEL_OPTIONAL_FIELDS,
)
from .client_trader_ingress_helpers import (
    _CTP_MANAGED_CANCEL_REQUIRED_FIELDS as _CTP_MANAGED_CANCEL_REQUIRED_FIELDS,
)
from .client_trader_ingress_helpers import (
    _CTP_MANAGED_INTEGER_FIELDS as _CTP_MANAGED_INTEGER_FIELDS,
)
from .client_trader_ingress_helpers import (
    _CTP_MANAGED_NATIVE_CALL_LEASE_SEAL as _CTP_MANAGED_NATIVE_CALL_LEASE_SEAL,
)
from .client_trader_ingress_helpers import (
    _CTP_MANAGED_PRICE_FIELDS as _CTP_MANAGED_PRICE_FIELDS,
)
from .client_trader_ingress_helpers import (
    _CTP_MANAGED_SUBMIT_OPTIONAL_FIELDS as _CTP_MANAGED_SUBMIT_OPTIONAL_FIELDS,
)
from .client_trader_ingress_helpers import (
    _CTP_MANAGED_SUBMIT_REQUIRED_FIELDS as _CTP_MANAGED_SUBMIT_REQUIRED_FIELDS,
)
from .client_trader_ingress_helpers import (
    CtpManagedNativeCallLeaseV2 as CtpManagedNativeCallLeaseV2,
)
from .client_trader_ingress_helpers import (
    _copy_managed_native_field as _copy_managed_native_field,
)
from .client_trader_ingress_helpers import (
    _is_callback_ingress_poison_receipt as _is_callback_ingress_poison_receipt,
)
from .client_trader_ingress_helpers import (
    _managed_native_binding_payload as _managed_native_binding_payload,
)
from .client_trader_ingress_helpers import (
    _managed_native_field_scalar as _managed_native_field_scalar,
)
from .client_trader_ingress_helpers import (
    _managed_payload_scalar as _managed_payload_scalar,
)
from .client_trader_ingress_helpers import (
    _TraderCallbackIngressState as _TraderCallbackIngressState,
)
from .client_trader_ingress_helpers import (
    _TraderLoginClockObservation as _TraderLoginClockObservation,
)
from .client_trader_ingress_helpers import (
    _TraderLoginError as _TraderLoginError,
)
from .client_trader_ingress_helpers import (
    _TraderLoginIdentityObservation as _TraderLoginIdentityObservation,
)
from .client_trader_ingress_helpers import (
    _TraderSessionRetryBinding as _TraderSessionRetryBinding,
)
from .client_trader_spi import (
    _DIRECT_LOGIN_CAPTURE_CUSTODY as _DIRECT_LOGIN_CAPTURE_CUSTODY,
)
from .client_trader_spi import (
    _DIRECT_LOGIN_CAPTURE_CUSTODY_LOCK as _DIRECT_LOGIN_CAPTURE_CUSTODY_LOCK,
)
from .client_trader_spi import (
    _ERROR_CAPTURE_CUSTODY as _ERROR_CAPTURE_CUSTODY,
)
from .client_trader_spi import (
    _ERROR_CAPTURE_CUSTODY_LOCK as _ERROR_CAPTURE_CUSTODY_LOCK,
)
from .client_trader_spi import (
    _MANAGED_LOGIN_CAPTURE_CUSTODY as _MANAGED_LOGIN_CAPTURE_CUSTODY,
)
from .client_trader_spi import (
    _MANAGED_LOGIN_CAPTURE_CUSTODY_LOCK as _MANAGED_LOGIN_CAPTURE_CUSTODY_LOCK,
)
from .client_trader_spi import (
    _ORDER_TRADE_CAPTURE_CUSTODY as _ORDER_TRADE_CAPTURE_CUSTODY,
)
from .client_trader_spi import (
    _ORDER_TRADE_CAPTURE_CUSTODY_LOCK as _ORDER_TRADE_CAPTURE_CUSTODY_LOCK,
)
from .client_trader_spi import (
    _ctp_query_callback_name as _ctp_query_callback_name,
)
from .client_trader_spi import (
    _direct_login_capture_scoped as _direct_login_capture_scoped,
)
from .client_trader_spi import (
    _DirectLoginCaptureRegistration as _DirectLoginCaptureRegistration,
)
from .client_trader_spi import (
    _DirectLoginCaptureSource as _DirectLoginCaptureSource,
)
from .client_trader_spi import (
    _DirectLoginCaptureStatus as _DirectLoginCaptureStatus,
)
from .client_trader_spi import (
    _dispatch_trader_spi_callback as _dispatch_trader_spi_callback,
)
from .client_trader_spi import (
    _error_capture_scoped as _error_capture_scoped,
)
from .client_trader_spi import (
    _ErrorCaptureRegistration as _ErrorCaptureRegistration,
)
from .client_trader_spi import (
    _ErrorCaptureStatus as _ErrorCaptureStatus,
)
from .client_trader_spi import (
    _fence_trader_spi_callback as _fence_trader_spi_callback,
)
from .client_trader_spi import (
    _ManagedLoginCaptureRegistration as _ManagedLoginCaptureRegistration,
)
from .client_trader_spi import (
    _ManagedLoginCaptureSource as _ManagedLoginCaptureSource,
)
from .client_trader_spi import (
    _ManagedLoginCaptureStatus as _ManagedLoginCaptureStatus,
)
from .client_trader_spi import (
    _OrderTradeCaptureRegistration as _OrderTradeCaptureRegistration,
)
from .client_trader_spi import (
    _OrderTradeCaptureStatus as _OrderTradeCaptureStatus,
)
from .client_trader_spi import (
    _OrderTradeSpiAdmission as _OrderTradeSpiAdmission,
)
from .client_trader_spi import (
    _release_direct_login_capture_if_complete as _release_direct_login_capture_if_complete,
)
from .client_trader_spi import (
    _release_error_capture_if_complete as _release_error_capture_if_complete,
)
from .client_trader_spi import (
    _release_managed_login_capture_if_complete as _release_managed_login_capture_if_complete,
)
from .client_trader_spi import (
    _release_order_trade_capture_if_complete as _release_order_trade_capture_if_complete,
)
from .client_trader_spi import (
    _retain_direct_login_capture as _retain_direct_login_capture,
)
from .client_trader_spi import (
    _retain_error_capture as _retain_error_capture,
)
from .client_trader_spi import (
    _retain_managed_login_capture as _retain_managed_login_capture,
)
from .client_trader_spi import (
    _retain_order_trade_capture as _retain_order_trade_capture,
)
from .client_trader_spi import (
    _TraderSpi as _TraderSpi,
)
from .client_trader_spi import (
    _validate_explicit_ctp_front as _validate_explicit_ctp_front,
)
from .ctp_md_api import CThostFtdcMdApi, CThostFtdcMdSpi
from .ctp_structs_common import (
    CThostFtdcReqAuthenticateField,
    CThostFtdcReqUserLoginField,
    CThostFtdcSettlementInfoConfirmField,
)
from .ctp_structs_query import (
    CThostFtdcQryDepthMarketDataField,
    CThostFtdcQryInstrumentCommissionRateField,
    CThostFtdcQryInstrumentField,
    CThostFtdcQryInstrumentMarginRateField,
    CThostFtdcQryInvestorField,
    CThostFtdcQryInvestorPositionField,
    CThostFtdcQryOptionInstrCommRateField,
    CThostFtdcQryOptionInstrTradeCostField,
    CThostFtdcQryOrderField,
    CThostFtdcQryProductField,
    CThostFtdcQrySettlementInfoConfirmField,
    CThostFtdcQryTradeField,
    CThostFtdcQryTradingAccountField,
    CThostFtdcQryTradingCodeField,
)
from .ctp_trader_api import CThostFtdcTraderApi, CThostFtdcTraderSpi
from .session_relogin import (
    LoginRefusal,
    relogin_delay,
    should_log_refusal,
    transient_provider_refusal,
    transient_submit_code,
)
from .trader_callback_ingress_mixin import _TraderCallbackIngressMixin
from .trader_capture_custody_mixin import _TraderCaptureCustodyMixin
from .trader_events_shutdown_mixin import _TraderEventsShutdownMixin
from .trader_execution_gate_mixin import _TraderExecutionGateMixin
from .trader_ingress_dispatch_mixin import _TraderIngressDispatchMixin
from .trader_orders_mixin import _TraderOrdersMixin
from .trader_query_engine_mixin import _TraderQueryEngineMixin
from .trader_query_nonblocking_mixin import _TraderQueryNonblockingMixin
from .trader_query_reference_mixin import _TraderQueryReferenceMixin
from .trader_session_lifecycle_mixin import _TraderSessionLifecycleMixin

_logger = logging.getLogger(__name__)


class TraderClient(
    _TraderCallbackIngressMixin,
    _TraderIngressDispatchMixin,
    _TraderExecutionGateMixin,
    _TraderOrdersMixin,
    _TraderCaptureCustodyMixin,
    _TraderSessionLifecycleMixin,
    _TraderQueryEngineMixin,
    _TraderQueryNonblockingMixin,
    _TraderQueryReferenceMixin,
    _TraderEventsShutdownMixin,
):
    """交易客户端封装

    Args:
        front: 交易前置地址
        broker_id: 经纪商代码
        user_id: 投资者代码
        password: 密码
        app_id: 客户端 AppID
        auth_code: 认证码
    """

    @property
    def trusted_flow_binding(self):
        return flow_binding(self._trusted_flow)

    def __init__(
        self,
        front,
        broker_id,
        user_id,
        password,
        app_id="simnow_client_test",
        auth_code="0000000000000000",
        auto_settlement_confirm=False,
        *,
        md_front: str | None = None,
        ctp_env_profile: str | None = None,
        trusted_flow_root=None,
        flow_account_scope=None,
    ):
        self._trusted_flow = trusted_flow(trusted_flow_root, flow_account_scope)
        if (md_front is None) != (ctp_env_profile is None):
            raise ValueError("explicit CTP front pair and profile must be supplied together")
        if ctp_env_profile is not None:
            if (
                type(ctp_env_profile) is not str
                or not ctp_env_profile
                or ctp_env_profile != ctp_env_profile.strip()
            ):
                raise ValueError("invalid CTP environment profile")
            _validate_explicit_ctp_front(front)
            _validate_explicit_ctp_front(md_front)
        # Keep the identity and TD front that created this client separate
        # from the historically public compatibility attributes below.  A
        # caller can mutate ``broker_id``/``user_id``/``front`` on a Python
        # object, but that must not retarget a session whose preflight proof
        # was bound to the original account and native front.
        self._bound_front = str(front or "").strip()
        self.__bound_md_front = md_front
        self.__bound_ctp_env_profile = ctp_env_profile
        self._bound_broker_id = str(broker_id or "").strip()
        self._bound_user_id = str(user_id or "").strip()
        self.front = front
        self.md_front = md_front
        self.broker_id = broker_id
        self.user_id = user_id
        self.password = password
        self.app_id = app_id
        self.auth_code = auth_code
        self.auto_settlement_confirm = bool(auto_settlement_confirm)
        self._account_fingerprint = hashlib.sha256(
            f"{self._bound_broker_id}:{self._bound_user_id}".encode()
        ).hexdigest()[:16]

        self.on_login = None  # callback(CThostFtdcRspUserLoginField)
        self.on_order = None  # callback(CThostFtdcOrderField)
        self.on_trade = None  # callback(CThostFtdcTradeField)
        self.on_error = None  # callback(CThostFtdcRspInfoField)

        self._connected = False
        # Selected TD callbacks and submit-refusal paths only; this is not a
        # complete session-source coverage capability.
        self._gateway_td_dispatch_coordinator = None
        self._ready = False
        self._authentication_state = "disconnected"
        self._login_state = "disconnected"
        self._settlement_state = "unknown"
        self._settlement_observation_epoch = 0
        self._trading_day = ""
        self._last_session_error: dict[str, Any] = {}
        self._connection_generation = 0
        self._req_id = 0
        self._front_id = 0
        self._session_id = 0
        self._api_view = _ManagedTraderApiView(self)
        self._native_api_generation = 0
        self._native_client_epoch: str | None = None
        self._native_api_source_id: str | None = None
        self._api = None
        self._session_native_api = None
        self._session_native_front: str | None = None
        # Retry a transient authentication/login refusal on the same
        # connection with bounded backoff (iteration 62, continuity-7).  Off by
        # default; the CTP request feed's own session turns it on.
        self.session_retry_enabled = False
        self._session_retry_timer: Any = None
        self._session_retry_token: object | None = None
        self._session_retry_binding: _TraderSessionRetryBinding | None = None
        self._session_retry_timer_factory: Callable[..., Any] = threading.Timer
        self._session_retry_generation: int | None = None
        self._session_retry_failures = 0
        self._last_login_trading_day: str | None = None
        self._spi = None
        self._thread = None
        self._join_active = False
        self._native_init_started = False
        self._native_join_tracker = _CtpNativeJoinTracker()
        self._pending_native_join_api_ids: set[int] = set()
        self._last_stopped_native_api = None
        self._last_stopped_connection_generation = 0
        self._last_stop_join_required = False
        self._last_stop_join_thread: threading.Thread | None = None
        self._last_stop_join_tracker: _CtpNativeJoinTracker | None = None
        self._startup_api_attempt_id: str | None = None
        self._startup_api_phase: Literal[
            "preflight_no_owner", "factory_uncertain", "api_created"
        ] = "preflight_no_owner"
        self._startup_native_api: Any | None = None
        self._startup_api_client_binding = object()
        self._startup_base_connection_generation = 0
        self._lifecycle_generation = 0
        self._starting_generation: int | None = None
        self._startup_cancel_event = threading.Event()
        self._settlement_done = threading.Event()
        self._settlement_request_id: int | None = None
        self._settlement_connection_generation: int | None = None
        self._settlement_account_fingerprint: str | None = None
        self._settlement_trading_day: str | None = None
        self._settlement_late_callback_count = 0
        self._settlement_proof_source = "none"
        self._settlement_proof_query_request_id: int | None = None
        self._settlement_readback_verified = False
        self._authentication_request_id: int | None = None
        self._authentication_connection_generation: int | None = None
        self._authentication_late_callback_count = 0
        self._login_request_id: int | None = None
        self._login_connection_generation: int | None = None
        self._login_late_callback_count = 0
        self._login_identity_observation: _TraderLoginIdentityObservation | None = None
        self._query_done = threading.Event()
        self._last_account = None
        self._last_positions = []
        self._last_orders = []
        self._last_instrument = None
        self._last_margin_rate = None
        self._last_commission_rate = None
        self._query_lock = threading.Lock()
        self._query_state_lock = threading.RLock()
        self._order_trade_capture_registration: _OrderTradeCaptureRegistration | None = None
        self._order_trade_spi_admission_local = threading.local()
        self._legacy_order_callback_inflight = 0
        self._error_capture_registration: _ErrorCaptureRegistration | None = None
        self._legacy_error_callback_inflight = 0
        self._error_capture_local = threading.local()
        self._direct_login_capture_registration: _DirectLoginCaptureRegistration | None = None
        self._direct_login_capture_local = threading.local()
        self._managed_login_capture_registration: _ManagedLoginCaptureRegistration | None = None
        self._managed_login_capture_local = threading.local()
        self._gateway_return_buffer = None
        self._gateway_return_environment = None
        self._query_history: dict[int, _QueryAccumulator] = {}
        self._async_instrument_queries: dict[CtpInstrumentQueryHandle, _AsyncInstrumentQuery] = {}
        self._nonblocking_queries: dict[CtpQueryHandle, _NonblockingQuery] = {}
        # The vendor keeps one outstanding ReqQry* per session until its
        # terminal packet, even after a local timeout sealed the accumulator.
        # ``(request_id, request_type, connection_generation)`` or ``None``.
        self._query_native_inflight: tuple[int, str, int] | None = None
        self._order_action_history: dict[tuple[int, str], CtpOrderActionEvidence] = {}
        self._order_insert_history: dict[tuple[int, str], CtpOrderInsertEvidence] = {}
        self._order_insert_identities: dict[tuple[int, str], _OrderInsertIdentity] = {}
        self._order_insert_late_callback_count = 0
        self._order_action_identities: dict[tuple[int, str], _OrderActionIdentity] = {}
        self._managed_cancel_actions_seen: set[str] = set()
        self._order_action_late_callback_count = 0
        # Every typed query source and session scope from this client share an
        # opaque issuer.  Equal account strings from a different object or a
        # hand-built mapping can therefore never certify the same query.
        self._query_evidence_issuer = object()
        self._orphan_query_callbacks: list[dict[str, Any]] = []
        self._request_counts: dict[str, int] = empty_ctp_request_counts()
        self._execution_gate_capability: object | None = None
        self._execution_gate_proof: dict[str, Any] | None = None
        self._execution_gate_proof_sha256: str | None = None
        self._execution_gate_environment_profile: str | None = None
        self._execution_gate_strategy_identity_sha256: str | None = None
        self._execution_gate_cycle_id: str | None = None
        self._execution_gate_revocation_reason: str | None = None
        self._execution_gate_native_api = None
        self._runtime_simnow_credential_binding: CtpRuntimeSimNowCredentialBinding | None = None
        # Records the frozen simulation profile admitted through
        # ``arm_execution_for_registered_sim``.  It is revalidated against the
        # bound TD front on every use, so a mutated or rebound client cannot
        # ride a stale admission.
        self._direct_sim_admission_profile: str | None = None
        # Iteration 62 (D62-01/02): the SDK decides write admission.  When it
        # admits writes for this session it records the bound TD front here;
        # ``_direct_sim_admission_is_current_locked`` accepts the
        # ``SDK_ADMITTED_PROFILE`` sentinel only while that front is still bound.
        self._sdk_admitted_front: str | None = None
        # Exchange clocks reported by the login response, with the local
        # receive instants, for SDK clock cross-checks (D62-21).
        self._login_exchange_times: dict[str, str] = {}
        self._login_local_received_ns: int | None = None
        self._login_local_monotonic_ns: int | None = None
        self._login_clock_observation: _TraderLoginClockObservation | None = None
        # Private/public flow resume type (THOST_TERT_*): 0 RESTART, 1 RESUME,
        # 2 QUICK.  Defaults keep the historical QUICK; direct hosts may ask
        # for RESTART (I62-01) before connecting.
        self.private_topic_resume_type = 2
        self.public_topic_resume_type = 2
        # Additional observers of native order/trade/error returns.  Each is
        # called on the SPI thread with ``(kind, snapshot)`` and must not block.
        self._execution_listeners: list[Any] = []
        # Iteration 67.06: read-only observers of the exact
        # OnRtnInstrumentStatus ingress payload.  They never see raw native
        # objects and are called after the callback record (when one exists)
        # was built; the direct provider feeds its neutral ledger from here.
        self._instrument_status_listeners: list[Any] = []
        self._instrument_status_provider_listeners: dict[int, tuple[Any, Any]] = {}
        self._instrument_status_source_sequence = 0
        self._instrument_status_source_id = uuid.uuid4().hex
        self._instrument_status_unavailable_scope = None
        # A settlement confirmation deliberately invalidates every arm proof
        # issued before it.  It is a terminal account write, so a subsequent
        # order arm must be based on a fresh preflight rather than a cached
        # public session snapshot.
        self._execution_preflight_epoch = 0
        self._last_query_submitted_at = 0.0
        try:
            self._query_interval = max(
                0.0, float(os.environ.get("BT_API_PY_CTP_QUERY_INTERVAL_SEC") or 1.05)
            )
        except ValueError:
            self._query_interval = 1.05
        self._max_order_ref = 0
        self._order_ref_lock = threading.Lock()
        self._order_events = queue.Queue()
        self._trade_events = queue.Queue()
        self._error_events = queue.Queue()
        self._callback_source_instance_id = uuid.uuid4().hex
        self._callback_source_sequence = 0
        self._native_callback_queue_generation = 0
        self._native_callback_events = queue.Queue()
        self._native_callback_event_condition = threading.Condition(self._query_state_lock)
        self._native_callback_consumer_lease: _NativeCallbackEventConsumerLease | None = None
        self._native_callback_legacy_waiters = 0
        self._native_callback_released_consumer_tokens = weakref.WeakSet()
        self._callback_ingress: _TraderCallbackIngressState | None = None
        self._managed_native_call_leases: dict[str, CtpManagedNativeCallLeaseV2] = {}
        self._managed_callback_thread_state = threading.local()
        self._join_observer_policy_by_api_id: dict[int, tuple[Any, bool]] = {}
        self._callback_ingress_deferred_cleanup: tuple[Any, Any, bool, bool, bool] | None = None
        self._callback_ingress_cleanup_scheduled = False
        self._native_stop_in_progress = False
        self._native_request_inflight_refs = 0
        self._callback_inflight_refs = 0
        self._native_callback_thread_state = threading.local()

    @property
    def _bound_md_front(self) -> str | None:
        return self.__bound_md_front

    @property
    def ctp_env_profile(self) -> str | None:
        return self.__bound_ctp_env_profile

    @property
    def _api(self) -> Any:
        return getattr(self, "_TraderClient__native_api", None)

    @_api.setter
    def _api(self, value: Any) -> None:
        current = getattr(self, "_TraderClient__native_api", None)
        if current is value:
            return
        lock = getattr(self, "_query_state_lock", None)
        if lock is None:
            self.__native_api = value
            if current is not None and hasattr(self, "_login_identity_observation"):
                self._login_identity_observation = None
            self._native_api_generation = getattr(self, "_native_api_generation", 0) + 1
            self._native_callback_queue_generation = (
                getattr(self, "_native_callback_queue_generation", 0) + 1
            )
            self._native_client_epoch = uuid.uuid4().hex if value is not None else None
            self._native_api_source_id = uuid.uuid4().hex if value is not None else None
            return
        # Lifecycle paths already holding this lock perform invalidation at
        # their lock-free entry. A direct setter reached while the caller
        # already owns the lock remains an explicit coverage gap; invoking the
        # coordinator there would reverse the lock order.
        if (
            getattr(self, "_gateway_td_dispatch_coordinator", None) is not None
            and not lock._is_owned()
        ):
            with self._gateway_td_connection_change():
                self._replace_native_api_locked(value, current, lock)
            return
        self._replace_native_api_locked(value, current, lock)

    def _replace_native_api_locked(self, value: Any, current: Any, lock: Any) -> None:
        with lock:
            ingress = getattr(self, "_callback_ingress", None)
            if ingress is not None and current is not None and current is not value:
                self._poison_callback_ingress_locked(
                    "owner_stop" if value is None else "source_replaced"
                )
                if not getattr(self, "_native_stop_in_progress", False):
                    spi = getattr(self, "_spi", None)
                    join_thread = getattr(self, "_thread", None)
                    join_claimed = _ctp_native_join_claimed(current)
                    join_observer = _ctp_native_join_observer_policy(
                        self._join_observer_policy_by_api_id, current
                    )
                    join_required = bool(
                        getattr(self, "_join_active", False)
                        or join_claimed
                        or (join_thread is not None and join_thread.is_alive())
                    )
                    if join_required or not join_observer:
                        # A replacement can race an active Join just like
                        # stop(). Keep the exact old director alive in the
                        # retired-session registry until Join proves return;
                        # the deferred cleanup tuple only spans callback/Req
                        # reference drain and may be cleared earlier.
                        _retain_live_ctp_native_session(
                            current, spi, join_thread if join_required else None
                        )
                    self._callback_ingress_deferred_cleanup = (
                        current,
                        spi,
                        join_required,
                        join_claimed,
                        join_observer,
                    )
                    self._maybe_finish_deferred_native_release_locked()
            self._revoke_native_callback_event_consumer_locked(
                "ctp_native_callback_consumer_native_api_changed"
            )
            if getattr(self, "_execution_gate_capability", None) is not None:
                self._revoke_execution_gate_locked("ctp_execution_gate_native_api_changed")
            if hasattr(self, "_execution_preflight_epoch"):
                self._execution_preflight_epoch += 1
            self._session_native_api = None
            self._session_native_front = None
            if current is not None and hasattr(self, "_login_identity_observation"):
                self._login_identity_observation = None
            # Any callbacks from the previous SPI become stale immediately.
            self._spi = None
            self.__native_api = value
            self._native_api_generation = getattr(self, "_native_api_generation", 0) + 1
            self._native_callback_queue_generation = (
                getattr(self, "_native_callback_queue_generation", 0) + 1
            )
            self._native_client_epoch = uuid.uuid4().hex if value is not None else None
            self._native_api_source_id = uuid.uuid4().hex if value is not None else None
            condition = getattr(self, "_native_callback_event_condition", None)
            if condition is not None:
                condition.notify_all()
