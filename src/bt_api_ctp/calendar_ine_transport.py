"""Parent-process transport shared by the two INE fetch entry points (CTP-Q02-05).

``calendar_ine_hours_fetch`` and ``calendar_ine_holiday_fetch`` each run one
supervised child and decode its private pipe protocol.  The *parent* side of
that protocol -- the child invocation, the strict decoder and the status
vocabularies -- is identical for both and lives here so the two entry points
do not diverge.

Deliberately **not** here:

* ``_fetch_bytes`` and the ``__main__`` child entry.  The child is launched as
  ``Path(__file__).absolute()`` of ``calendar_ine_hours_fetch`` and runs under
  ``run_name="__main__"``, where importing ``bt_api_ctp`` is not allowed (the
  script's ``__main__`` branch keeps its own imports).  Moving the child
  entry would change which file is executed and break that contract.
* Any HTTP, TLS or parsing behaviour.  The parent only decodes bytes the child
  already produced.

Status vocabulary and protocol limits are module-level constants so both entry
points (and their tests) keep observing the same objects.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path

from bt_api_ctp._calendar_child_supervisor import supervise

#: Largest payload the parent will accept from the child's private pipe.
_CHILD_LIMIT = 2 * 1024 * 1024

#: Wire schemas for the two pages; ``_holiday`` selects between them.
_HOURS_SCHEMA = "bt_api_ctp.ine-hours-raw/1"
_HOLIDAY_SCHEMA = "bt_api_ctp.ine-holiday-raw/1"

#: Transport outcomes the *child* is allowed to report.
_CHILD_STATUSES = frozenset(
    {
        "HTTP_OK",
        "HTTP_ERROR",
        "REDIRECT",
        "TLS_ERROR",
        "NETWORK_TIMEOUT",
        "NETWORK_ERROR",
        "RESPONSE_TOO_LARGE",
        "EMPTY_RESPONSE",
    }
)

#: Everything the *parent* may surface: child statuses plus supervisor outcomes.
_PARENT_STATUSES = _CHILD_STATUSES | {
    "CHILD_ERROR",
    "CHILD_TIMEOUT",
    "CHILD_CLEANUP_UNCERTAIN",
    "SUPERVISOR_UNSUPPORTED",
}


def _unique_pairs(pairs):
    """``json.loads`` hook that rejects duplicate keys instead of last-wins."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _decode(data: bytes, max_bytes: int, *, _holiday: bool = False) -> tuple[str, bytes | None]:
    """Reject child attempts to claim supervisor-only statuses or forge bytes.

    Any protocol violation collapses to ``("CHILD_ERROR", None)``; the parent
    never trusts a payload it cannot fully verify (schema, status, digest and
    canonical base64 all have to agree).
    """
    try:
        if type(data) is not bytes or len(data) > _CHILD_LIMIT:
            raise ValueError("invalid protocol size")
        item = json.loads(data, object_pairs_hook=_unique_pairs)
        if type(item) is not dict or set(item) != {"schema", "transport", "sha256", "raw_base64"}:
            raise ValueError("invalid protocol")
        status = item["transport"]
        schema = _HOLIDAY_SCHEMA if _holiday else _HOURS_SCHEMA
        if item["schema"] != schema or type(status) is not str or status not in _CHILD_STATUSES:
            raise ValueError("invalid status")
        if status != "HTTP_OK":
            if item["sha256"] is not None or item["raw_base64"] is not None:
                raise ValueError("invalid failed response")
            return status, None
        encoded, digest = item["raw_base64"], item["sha256"]
        if type(encoded) is not str or len(encoded) > 4 * ((max_bytes + 2) // 3):
            raise ValueError("invalid encoded bytes")
        raw = base64.b64decode(encoded, validate=True)
        if (
            not raw
            or len(raw) > max_bytes
            or base64.b64encode(raw).decode("ascii") != encoded
            or type(digest) is not str
            or hashlib.sha256(raw).hexdigest() != digest
        ):
            raise ValueError("invalid raw digest")
        return status, raw
    except Exception:
        return "CHILD_ERROR", None


def _run_child(
    connect_timeout,
    read_timeout,
    total_timeout,
    max_bytes,
    *,
    _holiday=False,
    _script: str | Path | None = None,
):
    """Launch the supervised child and decode its private stdout pipe.

    ``_script`` is the child entry script and defaults to
    ``calendar_ine_hours_fetch.py`` next to this module.  The child entry
    point (``--child`` / ``--child-holiday``) must stay in that file because
    the ``__main__`` branch is executed by path and does not import the
    package; callers pass ``__file__`` explicitly so the launched path is the
    caller's own file, exactly as before the extraction.
    """
    script = (
        Path(_script)
        if _script is not None
        else Path(__file__).with_name("calendar_ine_hours_fetch.py")
    )
    command = [
        sys.executable,
        str(script.absolute()),
        "--child-holiday" if _holiday else "--child",
        str(connect_timeout),
        str(read_timeout),
        str(max_bytes),
    ]
    return supervise(
        command,
        total_timeout,
        _CHILD_LIMIT,
        lambda output: _decode(output, max_bytes, _holiday=_holiday),
        oversize="CHILD_ERROR",
    )


__all__ = [
    "_CHILD_LIMIT",
    "_CHILD_STATUSES",
    "_PARENT_STATUSES",
    "_decode",
    "_run_child",
    "_unique_pairs",
]
