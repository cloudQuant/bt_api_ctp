"""CTP-Q02-05 acceptance: INE shared parent-process transport (T17, T19).

The parent side of the child protocol moved to ``calendar_ine_transport``.  The
old import paths must keep working with the same objects, and the runner
identity that selects the transport assurance level must be unchanged.
"""

from __future__ import annotations

import inspect

import bt_api_ctp.calendar_ine_holiday_fetch as holiday
import bt_api_ctp.calendar_ine_hours_fetch as hours
import bt_api_ctp.calendar_ine_transport as transport


def test_old_paths_reexport_the_same_transport_objects():
    assert hours._decode is transport._decode
    assert hours._unique_pairs is transport._unique_pairs
    assert hours._CHILD_LIMIT == transport._CHILD_LIMIT == 2 * 1024 * 1024
    assert hours._CHILD_STATUSES is transport._CHILD_STATUSES
    assert hours._PARENT_STATUSES is transport._PARENT_STATUSES
    assert holiday._PARENT_STATUSES is transport._PARENT_STATUSES


def test_runner_default_identity_is_preserved():
    # ``collect_ine_hours``/``collect_ine_holiday`` compare ``runner is`` the
    # default to decide SUPERVISED_DEFAULT_TLS_POLICY vs INJECTED_UNVERIFIED;
    # the default must still be the function defined in the hours module.
    hours_default = inspect.signature(hours.collect_ine_hours).parameters["runner"].default
    holiday_default = inspect.signature(holiday.collect_ine_holiday).parameters["runner"].default
    assert hours_default is hours._run_child
    assert holiday_default is holiday._run_holiday_child
    assert hours._run_holiday_child.__module__ == hours.__name__
    assert hours._run_child.__module__ == hours.__name__


def test_child_script_is_the_hours_entry_not_the_shared_module():
    # The launched script must stay ``calendar_ine_hours_fetch.py`` (its
    # ``__main__`` branch is the child), never the shared transport module.
    source = inspect.getsource(hours._run_child)
    assert "_script=__file__" in source
    shared = inspect.getsource(transport._run_child)
    assert '"calendar_ine_hours_fetch.py"' in shared
    assert "calendar_ine_transport" not in shared.replace("calendar_ine_transport.py", "")


def test_default_runner_assurance_and_injected_runner_assurance():
    # The default runner's *assurance label* is decided by identity, not by the
    # transport outcome; the supervised child may legitimately report any
    # parent status on this host (e.g. SUPERVISOR_UNSUPPORTED when the signal
    # environment is restricted), so only the label and vocabulary are pinned.
    supervised = hours.collect_ine_hours(total_timeout=0.1)
    assert supervised.transport_assurance == "SUPERVISED_DEFAULT_TLS_POLICY"
    assert supervised.transport_status in transport._PARENT_STATUSES
    assert supervised.status == supervised.transport_status or supervised.status == "PARSER_ERROR"

    def fake_runner(connect, read, total, max_bytes):
        return "NETWORK_ERROR", None

    injected = hours.collect_ine_hours(runner=fake_runner)
    assert injected.transport_assurance == "INJECTED_UNVERIFIED"
    assert injected.status == "NETWORK_ERROR"

    def fake_holiday_runner(connect, read, total, max_bytes):
        return "NETWORK_ERROR", None

    injected_holiday = holiday.collect_ine_holiday(runner=fake_holiday_runner)
    assert injected_holiday.transport_assurance == "INJECTED_UNVERIFIED"
    # The holiday default runner is still the hours module's function, so it
    # gets the supervised label even when the child reports an error.
    supervised_holiday = holiday.collect_ine_holiday(total_timeout=0.1)
    assert supervised_holiday.transport_assurance == "SUPERVISED_DEFAULT_TLS_POLICY"


def test_status_vocabularies_are_unchanged():
    assert transport._CHILD_STATUSES == {
        "HTTP_OK",
        "HTTP_ERROR",
        "REDIRECT",
        "TLS_ERROR",
        "NETWORK_TIMEOUT",
        "NETWORK_ERROR",
        "RESPONSE_TOO_LARGE",
        "EMPTY_RESPONSE",
    }
    assert transport._PARENT_STATUSES - transport._CHILD_STATUSES == {
        "CHILD_ERROR",
        "CHILD_TIMEOUT",
        "CHILD_CLEANUP_UNCERTAIN",
        "SUPERVISOR_UNSUPPORTED",
    }


def test_decode_rejects_forged_payloads():
    # Supervisor-only statuses cannot be claimed by the child.
    assert transport._decode(b'{"schema":"x","transport":"CHILD_TIMEOUT"}', 100) == (
        "CHILD_ERROR",
        None,
    )
    # Duplicate keys are rejected rather than last-wins.
    assert transport._decode(b'{"schema":1,"schema":1}', 100) == ("CHILD_ERROR", None)
    # Oversized payloads are rejected before parsing.
    assert transport._decode(b"{" * (transport._CHILD_LIMIT + 1), 100) == ("CHILD_ERROR", None)
    # Digest mismatch is rejected.
    import base64
    import hashlib
    import json

    raw = b"<html></html>"
    payload = json.dumps(
        {
            "schema": "bt_api_ctp.ine-hours-raw/1",
            "transport": "HTTP_OK",
            "sha256": "0" * 64,
            "raw_base64": base64.b64encode(raw).decode("ascii"),
        }
    ).encode()
    assert transport._decode(payload, len(raw)) == ("CHILD_ERROR", None)
    # Holiday schema is required when _holiday=True.
    good = dict(
        schema="bt_api_ctp.ine-hours-raw/1",
        transport="HTTP_OK",
        sha256=hashlib.sha256(raw).hexdigest(),
        raw_base64=base64.b64encode(raw).decode("ascii"),
    )
    assert transport._decode(json.dumps(good).encode(), len(raw), _holiday=True) == (
        "CHILD_ERROR",
        None,
    )
    assert transport._decode(json.dumps(good).encode(), len(raw)) == ("HTTP_OK", raw)
