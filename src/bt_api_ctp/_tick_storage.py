"""Shared tick storage primitives for collection and cleaning (CTP-Q02-06).

``collector.sink`` and ``cleaner.merge`` used to be coupled through the
collector's *private* helpers: the cleaner imported ``TICK_ARROW_SCHEMA``,
``_dedup_sort`` and ``_write_atomically`` straight out of ``collector.sink``,
so the cleaning pipeline depended on an implementation detail of the
collection pipeline.  This module is the single owner of those primitives;
both pipelines depend on it and neither depends on the other.

What lives here is deliberately limited to stateless storage facts:

* the fixed on-disk Arrow schema (``TICK_ARROW_SCHEMA``) and the column
  definitions it is built from;
* the duplicate-collapse rule (``_dedup_sort``) keyed on
  ``(action_day, update_time, update_millisec)`` where the row with the
  largest ``local_receive_time`` wins and ties go to the *later* input row;
* the single-file atomic replace (``_write_atomically``).

What deliberately does *not* live here: cross-process locking, compaction,
schema-drift alignment, trading-calendar awareness and any knowledge of the
directory layout.  Callers keep their own lock scope and read–merge–replace
sequence; ``_write_atomically`` alone is not a cross-process or cross-filesystem
guarantee and does not fsync.

The names keep their historical leading underscore because existing callers
(and tests) import them under exactly those names; ``collector.sink`` re-exports
the same objects so the old import path keeps working.
"""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

_LEVEL_COUNT = 5

_QUOTE_COLUMNS: tuple[tuple[str, pa.DataType], ...] = (
    ("last_price", pa.float64()),
    ("pre_settlement", pa.float64()),
    ("pre_close", pa.float64()),
    ("pre_open_interest", pa.float64()),
    ("open_price", pa.float64()),
    ("highest_price", pa.float64()),
    ("lowest_price", pa.float64()),
    ("volume", pa.int64()),
    ("turnover", pa.float64()),
    ("open_interest", pa.float64()),
    ("close_price", pa.float64()),
    ("settlement_price", pa.float64()),
    ("upper_limit", pa.float64()),
    ("lower_limit", pa.float64()),
    ("pre_delta", pa.float64()),
    ("curr_delta", pa.float64()),
    ("average_price", pa.float64()),
    ("banding_upper_price", pa.float64()),
    ("banding_lower_price", pa.float64()),
)

_BOOK_COLUMNS: tuple[tuple[str, pa.DataType], ...] = (
    ("bid_price", pa.float64()),
    ("bid_volume", pa.int64()),
    ("ask_price", pa.float64()),
    ("ask_volume", pa.int64()),
)


def _build_schema() -> pa.Schema:
    fields = [
        pa.field("trading_day", pa.string()),
        pa.field("action_day", pa.string()),
        pa.field("update_time", pa.string()),
        pa.field("update_millisec", pa.int32()),
        pa.field("local_receive_time", pa.int64()),
        pa.field("exchange_id", pa.string()),
        pa.field("instrument_id", pa.string()),
        pa.field("exchange_inst_id", pa.string()),
    ]
    fields.extend(pa.field(name, dtype) for name, dtype in _QUOTE_COLUMNS)
    for prefix, dtype in _BOOK_COLUMNS:
        for level in range(1, _LEVEL_COUNT + 1):
            fields.append(pa.field(f"{prefix}_{level}", dtype))
    return pa.schema(fields)


#: Fixed on-disk schema (NFR-5).  Column order never changes across runs.
TICK_ARROW_SCHEMA = _build_schema()


def _time_key(row: dict[str, Any]) -> tuple[str, str, int]:
    return (row["action_day"] or "", row["update_time"] or "", int(row["update_millisec"] or 0))


def _dedup_sort(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse duplicate (action_day, update_time, update_millisec) keys.

    CTP may re-push a snapshot after a reconnect, so the newest local
    receive wins for an identical time key.  Ties are resolved with ``>=``:
    the row that arrives *later* in the input list replaces the earlier one.
    The result is sorted by time key.
    """
    latest: dict[tuple[str, str, int], dict[str, Any]] = {}
    for row in rows:
        key = _time_key(row)
        current = latest.get(key)
        if current is None or int(row["local_receive_time"] or 0) >= int(
            current["local_receive_time"] or 0
        ):
            latest[key] = row
    return sorted(latest.values(), key=_time_key)


def _write_atomically(path: Path, rows: list[dict[str, Any]]) -> None:
    """Write ``rows`` to ``path`` through a unique temporary file in the same
    directory followed by ``os.replace``.

    The temporary file is removed if writing or replacing raises.  This is a
    single-file atomic *replace* on POSIX/Windows; it is not a cross-process
    lock, not a cross-filesystem move and not an fsync durability guarantee.
    Callers own any locking around the read–merge–replace sequence.
    """
    table = pa.Table.from_pylist(rows, schema=TICK_ARROW_SCHEMA)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique temp name: two processes writing the same instrument must never
    # fight over one scratch file.
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        pq.write_table(table, tmp_path)
        if os.name == "nt":
            for attempt in range(10):
                try:
                    os.replace(tmp_path, path)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.005 * (attempt + 1))
        else:
            os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


__all__ = [
    "TICK_ARROW_SCHEMA",
    "_dedup_sort",
    "_time_key",
    "_write_atomically",
]
