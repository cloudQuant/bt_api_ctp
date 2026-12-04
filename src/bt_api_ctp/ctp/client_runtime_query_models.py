"""Runtime native diagnostics, field snapshotting, and query accumulator models.

Split from ``ctp/client.py`` so native extension diagnostics, field snapshot
helpers, query filter inspection, and query accumulators live in a focused module.
"""

from __future__ import annotations

import hashlib
import importlib.machinery
import json
import logging
import math
import os
import sys
import tempfile
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime
from pathlib import Path
from typing import Any

from bt_api_ctp.query import (
    QUERY_COMPLETION_ORIGINS,
    QueryResult,
    _attach_query_source,
    _new_query_source,
)

from . import _ctp_base
from ._client_compat import client_attr as _client_attr
from ._ctp_base import (
    get_ctp_native_diagnostics as _get_vendored_ctp_native_diagnostics,
)
from ._ctp_base import (
    is_ctp_native_loaded as _is_vendored_ctp_native_loaded,
)
from .ctp_md_api import CThostFtdcMdApi, CThostFtdcMdSpi
from .ctp_structs_common import CThostFtdcReqUserLoginField
from .ctp_structs_query import CThostFtdcQryProductField
from .ctp_trader_api import CThostFtdcTraderApi, CThostFtdcTraderSpi

_logger = logging.getLogger("bt_api_ctp.ctp.client")


def _select_ctp_runtime_source() -> str:
    """Use only bt_api_ctp's bundled native extension at runtime.

    Switching a stateful CTP session between unrelated Python bindings changes
    callback ownership and native ABI assumptions.  The package therefore owns
    its runtime rather than accepting external ``ctp`` or ``openctp_ctp``
    process overrides.
    """
    return "vendored_bt_api_py"


_CTP_RUNTIME_SOURCE = _select_ctp_runtime_source()


def _is_native_extension_path(path: Path) -> bool:
    path_text = str(path)
    return any(path_text.endswith(suffix) for suffix in importlib.machinery.EXTENSION_SUFFIXES)


def _sha256_file(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _is_vendored_native_trader_api(api: Any) -> bool:
    if _client_attr("_CTP_RUNTIME_SOURCE", _CTP_RUNTIME_SOURCE) != "vendored_bt_api_py":
        return False
    try:
        return isinstance(api, _client_attr("CThostFtdcTraderApi", CThostFtdcTraderApi))
    except TypeError:
        return False


def _submit_trader_user_login(api: Any, field: CThostFtdcReqUserLoginField, request_id: int) -> Any:
    """Submit Trader login through the shared public ABI guard."""

    if not _client_attr("_is_vendored_native_trader_api", _is_vendored_native_trader_api)(api):
        return api.ReqUserLogin(field, request_id)
    return _client_attr("_ctp_base", _ctp_base)._submit_public_trader_user_login(
        api, field, request_id
    )


def _ctp_python_package_identity(
    package_root: Path | None = None,
) -> tuple[list[dict[str, str]], str]:
    """Hash every controlled Python source under the installed CTP package."""

    manifest, package_sha256, _read_status = _ctp_python_package_identity_report(package_root)
    return manifest, package_sha256


def _ctp_python_package_identity_report(
    package_root: Path | None = None,
) -> tuple[list[dict[str, str]], str, dict[str, Any]]:
    """Package manifest, its digest and how completely the files were read.

    Never raises on a file-system error (iteration 62, defect 25: an unreadable
    package directory must not break a diagnostics caller).  A file whose
    content cannot be read keeps its path with ``sha256 == ""``; a directory
    or entry that cannot be listed makes the listing incomplete.  The status
    holds ``unreadable_files``, ``listing_complete`` and ``read_error`` (the
    first error's class name, or ``""``); never a path or an error text.
    """

    if package_root is None:
        import bt_api_ctp

        package_root = Path(bt_api_ctp.__file__).resolve().parent
    else:
        package_root = Path(package_root).resolve()
    errors: list[str] = []
    listing_complete = True

    def listing_failed(exc: OSError) -> None:
        nonlocal listing_complete
        listing_complete = False
        errors.append(type(exc).__name__)

    paths: list[Path] = []
    for directory, dirnames, filenames in os.walk(package_root, onerror=listing_failed):
        dirnames[:] = [name for name in dirnames if name != "__pycache__"]
        for name in filenames:
            if not name.endswith(".py"):
                continue
            path = Path(directory) / name
            try:
                if path.is_file():
                    paths.append(path)
            except OSError as exc:
                listing_failed(exc)
    paths.sort(key=lambda path: path.relative_to(package_root).as_posix())
    manifest: list[dict[str, str]] = []
    unreadable_files = 0
    for path in paths:
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            digest = ""
            unreadable_files += 1
            errors.append(type(exc).__name__)
        manifest.append({"path": path.relative_to(package_root).as_posix(), "sha256": digest})
    read_status = {
        "unreadable_files": unreadable_files,
        "listing_complete": listing_complete,
        "read_error": errors[0] if errors else "",
    }
    serialized = json.dumps(
        manifest,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return manifest, hashlib.sha256(serialized).hexdigest(), read_status


def _runtime_module_prefix() -> str:
    return "bt_api_ctp.ctp"


def _selected_runtime_modules() -> dict[str, str]:
    prefix = _runtime_module_prefix()
    paths: dict[str, str] = {}
    for module_name, module in tuple(sys.modules.items()):
        if module_name != prefix and not module_name.startswith(f"{prefix}."):
            continue
        origin = str(getattr(module, "__file__", "") or "")
        if origin:
            paths[module_name] = str(Path(origin).resolve())
    return dict(sorted(paths.items()))


def get_ctp_native_diagnostics() -> dict[str, Any]:
    """Report exact native binaries loaded for the selected CTP runtime."""
    if _client_attr("_CTP_RUNTIME_SOURCE", _CTP_RUNTIME_SOURCE) == "vendored_bt_api_py":
        diagnostics: dict[str, Any] = dict(_get_vendored_ctp_native_diagnostics())
    else:
        diagnostics = {}

    package_manifest, package_sha256, package_read = _ctp_python_package_identity_report()
    runtime_modules = _client_attr("_selected_runtime_modules", _selected_runtime_modules)()
    native_modules = {
        module_name: module_path
        for module_name, module_path in runtime_modules.items()
        if _is_native_extension_path(Path(module_path))
    }
    native_hashes = {
        module_path: _sha256_file(Path(module_path))
        for module_path in sorted(set(native_modules.values()))
    }
    native_hashes = {path: digest for path, digest in native_hashes.items() if digest}
    binding_classes = {
        name: {
            "module": cls.__module__,
            "module_path": runtime_modules.get(cls.__module__, ""),
        }
        for name, cls in (
            ("CThostFtdcMdApi", _client_attr("CThostFtdcMdApi", CThostFtdcMdApi)),
            ("CThostFtdcMdSpi", CThostFtdcMdSpi),
            ("CThostFtdcTraderApi", _client_attr("CThostFtdcTraderApi", CThostFtdcTraderApi)),
            ("CThostFtdcTraderSpi", CThostFtdcTraderSpi),
        )
    }
    native_loaded = _client_attr("_is_vendored_ctp_native_loaded", _is_vendored_ctp_native_loaded)()
    loaded_paths = sorted(set(native_modules.values()))
    selected_path = loaded_paths[0] if loaded_paths else ""
    diagnostics_override = {
        "runtime_source": _client_attr("_CTP_RUNTIME_SOURCE", _CTP_RUNTIME_SOURCE),
        "native_loaded": native_loaded,
        "reason": (
            "native_loaded" if native_loaded else "selected_runtime_has_no_native_extension"
        ),
        "runtime_module_paths": runtime_modules,
        "native_module_paths": native_modules,
        "native_module_sha256": native_hashes,
        "binding_classes": binding_classes,
        "ctp_package_manifest": package_manifest,
        "ctp_package_sha256": package_sha256,
        # An unreadable file has sha256 "" in the manifest; the package
        # identity is then unproven (counts and an error class only).
        "ctp_package_unreadable_files": package_read["unreadable_files"],
        "ctp_package_listing_complete": package_read["listing_complete"],
        "ctp_package_read_error": package_read["read_error"],
        "loaded_module_path": selected_path,
        "loaded_module_sha256": native_hashes.get(selected_path, ""),
    }
    diagnostics.update(diagnostics_override)
    return diagnostics


def is_ctp_native_loaded() -> bool:
    """Return whether the selected runtime has a verified loaded native binary."""
    return bool(get_ctp_native_diagnostics()["native_loaded"])


def _format_selected_native_diagnostics(diagnostics: dict[str, Any]) -> str:
    if diagnostics["native_loaded"]:
        return (
            f"CTP runtime {diagnostics['runtime_source']} loaded native module "
            f"{diagnostics['loaded_module_path']}"
        )
    detail = str(diagnostics.get("import_error") or diagnostics.get("reason") or "unknown")
    return f"CTP runtime {diagnostics['runtime_source']} has no verified native extension: {detail}"


def _check_native_module():
    """Raise ImportError early if the selected CTP native runtime is unavailable.

    Decided by the in-memory loaded-module check alone, so a start reads no
    package file (iteration 62, defect 25: an MD replacement start failed
    before Init while the package directory could not be read).  The full
    diagnostics are built only to explain the failure.
    """
    if _client_attr("_is_vendored_ctp_native_loaded", _is_vendored_ctp_native_loaded)():
        return
    diagnostics = get_ctp_native_diagnostics()
    raise ImportError(
        f"{_format_selected_native_diagnostics(diagnostics)}. "
        "Install a native extension matching this OS, Python ABI, and selected CTP runtime."
    )


def get_ctp_runtime_source() -> str:
    return _client_attr("_CTP_RUNTIME_SOURCE", _CTP_RUNTIME_SOURCE)


def _flow_dir(prefix):
    """Create a temp directory for CTP flow files."""
    h = hashlib.md5(prefix.encode("utf-8"), usedforsecurity=False).hexdigest()
    path = os.path.join(tempfile.gettempdir(), "ctp_client", h) + os.sep
    os.makedirs(path, exist_ok=True)
    return path


def _snapshot_ctp_field(field):
    """Create a plain dict snapshot from a SWIG field.

    Order / trade callbacks arrive on CTP's background thread. Converting the
    field to a plain dict inside the callback avoids leaking thread-bound SWIG
    objects to other threads or test assertions.
    """
    if field is None:
        return {}

    result = {}
    for attr in dir(field):
        if attr.startswith("_") or attr in {"this", "thisown"}:
            continue
        try:
            value = getattr(field, attr)
        except Exception:
            continue
        if not callable(value):
            result[attr] = value
    return result


def _native_text_field(field: Any, name: str) -> str:
    value = _native_field_value(field, name, "")
    return _native_text_value(value)


def _native_field_value(field: Any, name: str, default: Any = None) -> Any:
    try:
        return getattr(field, name, default) if field is not None else default
    except Exception:
        return default


def _native_text_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _native_callback_flag(value: Any) -> bool | None:
    """Normalize SWIG callback flags without accepting coercible strings."""
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    return None


def _native_int_field(field: Any, name: str) -> int | None:
    return _native_int_value(_native_field_value(field, name, 0))


def _native_int_value(value: Any) -> int | None:
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class _OrderActionIdentity:
    broker_id: str
    investor_id: str
    order_action_ref: str
    order_ref: str
    field_request_id: int | None
    front_id: int | None
    session_id: int | None
    exchange_id: str
    order_sys_id: str
    action_flag: str
    instrument_id: str


@dataclass(frozen=True)
class _ManagedOrderActionFieldSnapshot:
    """One read of caller-owned fields plus the normalized callback identity."""

    identity: _OrderActionIdentity
    user_id: str
    request_id_value: Any
    front_id_value: Any
    session_id_value: Any
    order_action_ref_value: Any


def _managed_order_action_field_snapshot(field: Any) -> _ManagedOrderActionFieldSnapshot:
    """Read every field used by managed validation exactly once."""

    raw = {
        name: _native_field_value(field, name, default)
        for name, default in (
            ("BrokerID", ""),
            ("InvestorID", ""),
            ("UserID", ""),
            ("OrderActionRef", ""),
            ("OrderRef", ""),
            ("RequestID", 0),
            ("FrontID", 0),
            ("SessionID", 0),
            ("ExchangeID", ""),
            ("OrderSysID", ""),
            ("ActionFlag", ""),
            ("InstrumentID", ""),
        )
    }
    identity = _OrderActionIdentity(
        broker_id=_native_text_value(raw["BrokerID"]),
        investor_id=_native_text_value(raw["InvestorID"]),
        order_action_ref=_native_text_value(raw["OrderActionRef"]),
        order_ref=_native_text_value(raw["OrderRef"]),
        field_request_id=_native_int_value(raw["RequestID"]),
        front_id=_native_int_value(raw["FrontID"]),
        session_id=_native_int_value(raw["SessionID"]),
        exchange_id=_native_text_value(raw["ExchangeID"]),
        order_sys_id=_native_text_value(raw["OrderSysID"]),
        action_flag=_native_text_value(raw["ActionFlag"]),
        instrument_id=_native_text_value(raw["InstrumentID"]),
    )
    return _ManagedOrderActionFieldSnapshot(
        identity=identity,
        user_id=_native_text_value(raw["UserID"]),
        request_id_value=raw["RequestID"],
        front_id_value=raw["FrontID"],
        session_id_value=raw["SessionID"],
        order_action_ref_value=raw["OrderActionRef"],
    )


def _order_action_identity(field: Any) -> _OrderActionIdentity:
    return _OrderActionIdentity(
        broker_id=_native_text_field(field, "BrokerID"),
        investor_id=_native_text_field(field, "InvestorID"),
        order_action_ref=_native_text_field(field, "OrderActionRef"),
        order_ref=_native_text_field(field, "OrderRef"),
        field_request_id=_native_int_field(field, "RequestID"),
        front_id=_native_int_field(field, "FrontID"),
        session_id=_native_int_field(field, "SessionID"),
        exchange_id=_native_text_field(field, "ExchangeID"),
        order_sys_id=_native_text_field(field, "OrderSysID"),
        action_flag=_native_text_field(field, "ActionFlag"),
        instrument_id=_native_text_field(field, "InstrumentID"),
    )


@dataclass(frozen=True)
class _OrderInsertIdentity:
    broker_id: str
    investor_id: str
    user_id: str
    instrument_id: str
    exchange_id: str
    order_ref: str
    field_request_id: int | None


def _order_insert_identity(field: Any) -> _OrderInsertIdentity:
    return _OrderInsertIdentity(
        broker_id=_native_text_field(field, "BrokerID"),
        investor_id=_native_text_field(field, "InvestorID"),
        user_id=_native_text_field(field, "UserID"),
        instrument_id=_native_text_field(field, "InstrumentID"),
        exchange_id=_native_text_field(field, "ExchangeID"),
        order_ref=_native_text_field(field, "OrderRef"),
        field_request_id=_native_int_field(field, "RequestID"),
    )


@dataclass(frozen=True)
class CtpOrderInsertEvidence:
    """Immutable evidence from one native CTP order-insert callback.

    ``accepted`` records a successful, exact ``OnRspOrderInsert`` response
    only. It is not an exchange order acknowledgement or fill; callers must
    use native order/trade readback for those facts. A local ReqOrderInsert
    return code without a matching callback remains ``unknown``.
    """

    request_id: int
    order_ref: str
    status: str
    account_fingerprint: str = dataclass_field(repr=False)
    trading_day: str
    connection_generation: int
    instrument_id: str
    exchange_id: str
    evidence_source: str
    callback_received: bool
    evidence_received: bool
    error_code: int | None
    error_message: str
    reason: str
    submitted_at_utc: datetime
    observed_at_utc: datetime | None
    submit_code: int | None

    @property
    def is_known(self) -> bool:
        """Whether an exact callback produced a non-UNKNOWN result."""

        return self.evidence_received and self.status != "unknown"

    def as_dict(self, *, include_error_message: bool = False) -> dict[str, Any]:
        """Return a detached JSON-friendly snapshot with secrets redacted."""

        result = {
            "request_id": self.request_id,
            "order_ref": self.order_ref,
            "status": self.status,
            "account_fingerprint": "<redacted>",
            "trading_day": self.trading_day,
            "connection_generation": self.connection_generation,
            "instrument_id": self.instrument_id,
            "exchange_id": self.exchange_id,
            "evidence_source": self.evidence_source,
            "callback_received": self.callback_received,
            "evidence_received": self.evidence_received,
            "error_code": self.error_code,
            "error_message": self.error_message if include_error_message else "",
            "reason": self.reason,
            "submitted_at_utc": self.submitted_at_utc.isoformat(),
            "observed_at_utc": (
                self.observed_at_utc.isoformat() if self.observed_at_utc is not None else None
            ),
            "submit_code": self.submit_code,
            "is_known": self.is_known,
        }
        return result


class _QueryRecordSnapshot(dict[str, Any]):
    """Detached CTP query row retaining legacy attribute-style reads."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _snapshot_query_record(record: Any) -> _QueryRecordSnapshot:
    if isinstance(record, dict):
        return _QueryRecordSnapshot(record)
    return _QueryRecordSnapshot(_client_attr("_snapshot_ctp_field", _snapshot_ctp_field)(record))


# Query kinds whose native rows carry personal data (CThostFtdcInvestorField:
# name, identity document, telephone, address ...) keep only these fields;
# every other query kind keeps its full native row as before.
_QUERY_RECORD_FIELD_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "investor": (
        "BrokerID",
        "InvestorID",
        "InvestorGroupID",
        "IsActive",
        "CommModelID",
        "MarginModelID",
        "IsOrderFreq",
        "IsOpenVolLimit",
    ),
    "trading_code": (
        "BrokerID",
        "InvestorID",
        "ExchangeID",
        "ClientID",
        "IsActive",
        "ClientIDType",
        "BranchID",
        "BizType",
        "InvestUnitID",
    ),
}


def _restrict_query_record(
    request_type: str, snapshot: _QueryRecordSnapshot
) -> _QueryRecordSnapshot:
    allowed = _QUERY_RECORD_FIELD_ALLOWLIST.get(request_type)
    if allowed is None:
        return snapshot
    return _QueryRecordSnapshot({name: snapshot[name] for name in allowed if name in snapshot})


def _rsp_error(rsp_info: Any) -> tuple[int | None, str]:
    if rsp_info is None:
        return None, ""
    try:
        error_id = int(getattr(rsp_info, "ErrorID", 0) or 0)
    except (TypeError, ValueError):
        error_id = -1
    return error_id, str(getattr(rsp_info, "ErrorMsg", "") or "")


def _query_filter_items(filters: Mapping[str, str] | None) -> tuple[tuple[str, str], ...]:
    if filters is None:
        return ()
    if not isinstance(filters, Mapping):
        raise TypeError("query request intent filters must be a mapping")
    if any(type(name) is not str or type(value) is not str for name, value in filters.items()):
        raise TypeError("query request intent filters must contain exact strings")
    return tuple(sorted(filters.items()))


def _read_native_query_filter_items(
    field: Any,
    request_intent_items: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str], ...]:
    """Read back only intended filter fields from the populated native request.

    Missing getters, non-string wrapper results and any setter normalization
    reject the request before a native query API is called. Unset fields are
    not added to the returned evidence.
    """
    if field is None:
        raise TypeError("native query filter field is required")
    readback: list[tuple[str, str]] = []
    for name, intended_value in request_intent_items:
        try:
            actual_value = getattr(field, name)
        except Exception as exc:
            raise ValueError(f"native query filter getter unavailable:{name}") from exc
        if type(actual_value) is not str:
            raise TypeError(f"native query filter getter type invalid:{name}")
        # In the pinned CTP headers ProductClass is a single char, unlike the
        # string-array filters on this request. SWIG stores an assigned empty
        # string as '\\0'; normalize only that exact encoding for this exact
        # request field while retaining the original empty intent separately.
        if (
            type(field) is _client_attr("CThostFtdcQryProductField", CThostFtdcQryProductField)
            and name == "ProductClass"
            and intended_value == ""
            and actual_value == "\x00"
        ):
            actual_value = ""
        if actual_value != intended_value:
            raise ValueError(f"native query filter readback mismatch:{name}")
        readback.append((name, actual_value))
    return tuple(readback)


def _query_parameter_items(
    parameters: Mapping[str, float] | None,
) -> tuple[tuple[str, float], ...]:
    """Validate typed numeric query inputs without mixing them into filters."""
    if parameters is None:
        return ()
    if not isinstance(parameters, Mapping):
        raise TypeError("query request intent parameters must be a mapping")
    if any(
        type(name) is not str or type(value) is not float or not math.isfinite(value)
        for name, value in parameters.items()
    ):
        raise TypeError("query request intent parameters must contain finite floats")
    return tuple(sorted(parameters.items()))


def _progressive_query_wait_limits(
    timeout: Any,
    max_duration: Any,
) -> tuple[float | None, float | None]:
    """Validate the opt-in idle timeout and total query duration."""
    if max_duration is None:
        return None, None
    if type(timeout) not in (int, float):
        raise ValueError("invalid progressive CTP query idle timeout")
    if type(max_duration) not in (int, float):
        raise ValueError("invalid progressive CTP query maximum duration")
    try:
        idle_timeout = float(timeout)
        hard_duration = float(max_duration)
    except (OverflowError, ValueError):
        raise ValueError("invalid progressive CTP query wait limits") from None
    if not math.isfinite(idle_timeout) or idle_timeout <= 0:
        raise ValueError("invalid progressive CTP query idle timeout")
    if not math.isfinite(hard_duration) or hard_duration <= 0:
        raise ValueError("invalid progressive CTP query maximum duration")
    return idle_timeout, hard_duration


@contextmanager
def _query_lock_until(lock: Any, deadline_monotonic: float | None):
    """Acquire one query lane without spending past its caller's deadline."""
    if deadline_monotonic is None:
        with lock:
            yield True
        return
    remaining = deadline_monotonic - _client_attr("time", time).monotonic()
    acquired = remaining > 0 and lock.acquire(timeout=remaining)
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


def _read_native_query_parameter_items(
    field: Any,
    request_intent_items: tuple[tuple[str, float], ...],
) -> tuple[tuple[str, float], ...]:
    """Read back numeric request parameters before submission, exactly typed."""
    if field is None:
        raise TypeError("native query parameter field is required")
    readback: list[tuple[str, float]] = []
    for name, intended_value in request_intent_items:
        try:
            actual_value = getattr(field, name)
        except Exception as exc:
            raise ValueError(f"native query parameter getter unavailable:{name}") from exc
        if type(actual_value) is not float or not math.isfinite(actual_value):
            raise TypeError(f"native query parameter getter type invalid:{name}")
        if actual_value != intended_value:
            raise ValueError(f"native query parameter readback mismatch:{name}")
        readback.append((name, actual_value))
    return tuple(readback)


@dataclass
class _QueryAccumulator:
    request_type: str
    request_id: int
    connection_generation: int
    account_fingerprint: str
    started_at_utc: datetime
    event: threading.Event = dataclass_field(default_factory=threading.Event)
    records: list[Any] = dataclass_field(default_factory=list)
    completed_at_utc: datetime | None = None
    is_last_seen: bool = False
    error_code: int | None = None
    error_message: str = ""
    timed_out: bool = False
    sealed: bool = False
    late_callback_count: int = 0
    unsupported: bool = False
    submit_code: int | None = None
    source_issuer: object | None = None
    request_intent_filters: tuple[tuple[str, str], ...] = ()
    request_filters: tuple[tuple[str, str], ...] = ()
    request_intent_parameters: tuple[tuple[str, float], ...] = ()
    request_parameters: tuple[tuple[str, float], ...] = ()
    explicit_request_filters: tuple[str, ...] = ()
    trading_day: str = ""
    broker_id: str = ""
    investor_id: str = ""
    started_monotonic: float = 0.0
    last_callback_monotonic: float | None = None
    completed_monotonic: float | None = None
    source_records_sha256: str | None = None
    source_tags: tuple[str, str, str, str, int, int] | None = None
    first_completion_origin: str = "unknown"
    completion_origin: str = "unknown"
    record_limit: int | None = None
    record_limit_exceeded: bool = False
    record_limit_callback_pending: bool = False
    callback_dispatch_lock: Any = dataclass_field(default_factory=threading.RLock, repr=False)
    gateway_order_cut: Any = dataclass_field(default=None, repr=False)

    def record_completion_origin(self, origin: str) -> None:
        if type(origin) is not str or origin not in QUERY_COMPLETION_ORIGINS:
            raise ValueError("invalid query completion origin")
        if self.first_completion_origin == "unknown":
            self.first_completion_origin = origin
        self.completion_origin = origin

    def result(self) -> QueryResult[Any]:
        complete = (
            self.sealed
            and self.is_last_seen
            and not self.timed_out
            and not self.unsupported
            and not self.record_limit_exceeded
            and self.error_code in (None, 0)
        )
        result = QueryResult(
            request_type=self.request_type,
            request_id=self.request_id,
            connection_generation=self.connection_generation,
            account_fingerprint=self.account_fingerprint,
            started_at_utc=self.started_at_utc,
            completed_at_utc=self.completed_at_utc,
            is_last_seen=self.is_last_seen,
            error_code=self.error_code,
            error_message=self.error_message,
            timed_out=self.timed_out,
            complete=complete,
            records=tuple(self.records),
            late_callback_count=self.late_callback_count,
            unsupported=self.unsupported,
            submit_code=self.submit_code,
            first_completion_origin=self.first_completion_origin,
            completion_origin=self.completion_origin,
            record_limit=self.record_limit,
            record_limit_exceeded=self.record_limit_exceeded,
        )
        if self.source_issuer is None:
            return result
        return _attach_query_source(
            result,
            _new_query_source(
                issuer=self.source_issuer,
                request_type=self.request_type,
                request_id=self.request_id,
                account_fingerprint=self.account_fingerprint,
                connection_generation=self.connection_generation,
                trading_day=self.trading_day,
                broker_id=self.broker_id,
                investor_id=self.investor_id,
                request_intent_filters=self.request_intent_filters,
                started_at_utc=self.started_at_utc,
                completed_at_utc=self.completed_at_utc,
                started_monotonic=self.started_monotonic,
                completed_monotonic=self.completed_monotonic,
                records_sha256=self.source_records_sha256,
                request_filters=self.request_filters,
                request_intent_parameters=self.request_intent_parameters,
                request_parameters=self.request_parameters,
                explicit_request_filters=self.explicit_request_filters,
                source_tags=self.source_tags,
                record_limit=self.record_limit,
                record_limit_exceeded=self.record_limit_exceeded,
            ),
        )


class CtpInstrumentQueryHandle:
    """Opaque instance-bound token; ownership and state stay in TraderClient."""

    __slots__ = ()


@dataclass
class _AsyncInstrumentQuery:
    pid: int
    thread: threading.Thread
    api: Any
    spi: Any
    session_api: Any
    login: Any
    generation: int
    fingerprint: str
    trading_day: str
    source_tags: Any
    deadline: float
    instrument_id: str
    exchange_id: str
    max_records: int
    accumulator: _QueryAccumulator | None = None
    result: QueryResult[Any] | None = None
    native_may_have_entered: bool = False
    submit_status: str | None = None
    submit_code: int | None = None
    submit_finished: float | None = None


class CtpQueryHandle:
    """Opaque owner-bound token of one request/response query (I63-E130)."""

    __slots__ = ()


# Unfiltered whole-account queries that ``TraderClient.begin_query`` offers.
_NONBLOCKING_QUERY_KINDS = frozenset({"account", "positions", "orders", "trades"})


@dataclass
class _NonblockingQuery:
    """One whole-account query sent and answered over several owner polls."""

    pid: int
    thread: threading.Thread
    kind: str
    api: Any
    spi: Any
    session_api: Any
    login: Any
    generation: int
    fingerprint: str
    trading_day: str
    source_tags: Any
    timeout: float
    send_by: float
    record_limit: int | None
    answer_by: float = 0.0
    accumulator: _QueryAccumulator | None = None
    gateway_order_cut: Any = None


# ===========================================================================
#  MdClient - 行情客户端
# ===========================================================================
