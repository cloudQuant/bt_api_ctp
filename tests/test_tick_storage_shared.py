"""CTP-Q02-06 acceptance: shared tick storage layer (T20–T22).

The schema, dedup and atomic-write primitives moved from ``collector.sink`` to
``bt_api_ctp._tick_storage``.  These tests pin the contract that both the
collection and cleaning pipelines now share.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import bt_api_ctp._tick_storage as tick_storage
from bt_api_ctp._tick_storage import TICK_ARROW_SCHEMA, _dedup_sort, _time_key, _write_atomically
from bt_api_ctp.cleaner import merge as cleaner_merge
from bt_api_ctp.collector import sink as collector_sink


def _row(
    action_day: str = "20261106",
    update_time: str = "09:30:00",
    update_millisec: int = 0,
    local_receive_time: int = 1,
    **overrides,
) -> dict:
    row = {
        "trading_day": "20261106",
        "action_day": action_day,
        "update_time": update_time,
        "update_millisec": update_millisec,
        "local_receive_time": local_receive_time,
        "exchange_id": "SHFE",
        "instrument_id": "rb2510",
        "exchange_inst_id": "rb2510",
    }
    row.update(overrides)
    return row


class TestSharedLayerIdentity:
    """T20: old and new import paths resolve to the *same* objects."""

    def test_old_sink_path_reexports_same_objects(self):
        assert collector_sink.TICK_ARROW_SCHEMA is TICK_ARROW_SCHEMA
        assert collector_sink._dedup_sort is _dedup_sort
        assert collector_sink._write_atomically is _write_atomically
        assert collector_sink._time_key is _time_key

    def test_cleaner_merge_no_longer_depends_on_collector_privates(self):
        # The cleaner must take the primitives from the shared layer, not from
        # the collector's implementation module.
        assert cleaner_merge.TICK_ARROW_SCHEMA is TICK_ARROW_SCHEMA
        assert cleaner_merge._dedup_sort is _dedup_sort
        assert cleaner_merge._write_atomically is _write_atomically
        source = Path(cleaner_merge.__file__).read_text(encoding="utf-8")
        assert "from bt_api_ctp.collector.sink import" not in source

    def test_schema_shape_is_unchanged(self):
        names = TICK_ARROW_SCHEMA.names
        # 8 identity columns + 19 quote columns + 4 book columns x 5 levels.
        assert len(names) == 8 + 19 + 4 * 5 == 47
        assert names[:8] == [
            "trading_day",
            "action_day",
            "update_time",
            "update_millisec",
            "local_receive_time",
            "exchange_id",
            "instrument_id",
            "exchange_inst_id",
        ]
        assert names[-1] == "ask_volume_5"
        assert TICK_ARROW_SCHEMA.field("update_millisec").type == pa.int32()
        assert TICK_ARROW_SCHEMA.field("local_receive_time").type == pa.int64()
        assert TICK_ARROW_SCHEMA.field("volume").type == pa.int64()

    def test_write_then_read_round_trip_preserves_schema_and_rows(self, tmp_path: Path):
        rows = [_row(local_receive_time=10), _row(update_time="09:30:01", local_receive_time=20)]
        target = tmp_path / "day" / "SHFE" / "rb2510.parquet"
        _write_atomically(target, rows)
        table = pq.read_table(target)
        assert table.schema.equals(TICK_ARROW_SCHEMA, check_metadata=False)
        # Rows written through the fixed schema come back with every column
        # present (missing ones as null), which is exactly what the collector
        # produces for the same input.
        assert table.to_pylist() == pa.Table.from_pylist(rows, schema=TICK_ARROW_SCHEMA).to_pylist()
        # No scratch file survives a successful write.
        assert [p.name for p in target.parent.iterdir()] == ["rb2510.parquet"]

    def test_time_key_treats_none_values_as_empty(self):
        # The historical implementation reads the keys directly (KeyError on a
        # missing key) and maps ``None`` to the empty/zero key; that behaviour
        # is preserved verbatim by the shared layer.
        assert _time_key({"action_day": None, "update_time": None, "update_millisec": None}) == (
            "",
            "",
            0,
        )
        with pytest.raises(KeyError):
            _time_key({})


class TestDedupTieBreak:
    """T21: newest ``local_receive_time`` wins; ties go to the later input row."""

    def test_larger_receive_time_wins_regardless_of_input_order(self):
        early = _row(local_receive_time=100, last_price=1.0)
        late = _row(local_receive_time=200, last_price=2.0)
        assert _dedup_sort([early, late]) == [late]
        assert _dedup_sort([late, early]) == [late]

    def test_equal_receive_time_goes_to_the_later_input_row(self):
        first = _row(local_receive_time=100, last_price=1.0)
        second = _row(local_receive_time=100, last_price=2.0)
        assert _dedup_sort([first, second]) == [second]
        assert _dedup_sort([second, first]) == [first]

    def test_result_is_sorted_by_time_key(self):
        rows = [
            _row(update_time="09:30:02", local_receive_time=1),
            _row(update_time="09:30:00", local_receive_time=1),
            _row(update_time="09:30:01", update_millisec=500, local_receive_time=1),
            _row(update_time="09:30:01", update_millisec=0, local_receive_time=1),
        ]
        out = _dedup_sort(rows)
        assert [r["update_time"] for r in out] == ["09:30:00", "09:30:01", "09:30:01", "09:30:02"]
        assert [r["update_millisec"] for r in out] == [0, 0, 500, 0]

    def test_empty_time_keys_are_deduplicated_together(self):
        # Missing exchange timestamps collapse into the ("", "", 0) key; the
        # newest receive time still wins so data is not duplicated.
        rows = [
            _row(action_day=None, update_time=None, update_millisec=None, local_receive_time=5),
            _row(action_day=None, update_time=None, update_millisec=None, local_receive_time=7),
        ]
        out = _dedup_sort(rows)
        assert len(out) == 1 and out[0]["local_receive_time"] == 7

    def test_different_action_days_are_never_merged(self):
        # Night-session ticks cross midnight: same wall clock, different
        # action_day, must stay distinct.
        rows = [
            _row(action_day="20261105", update_time="21:00:00", local_receive_time=1),
            _row(action_day="20261106", update_time="21:00:00", local_receive_time=1),
        ]
        assert len(_dedup_sort(rows)) == 2

    def test_dedup_scope_is_the_given_rows_only(self):
        # The function is pure: it never widens the dedup scope beyond input.
        rows = [_row(local_receive_time=1)]
        assert _dedup_sort(rows) == rows


class TestAtomicWrite:
    """T22: failures are visible and never leave a scratch file behind."""

    def test_parquet_write_failure_cleans_temp_and_raises(self, tmp_path: Path, monkeypatch):
        target = tmp_path / "x.parquet"

        def boom(*_args, **_kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(tick_storage.pq, "write_table", boom)
        with pytest.raises(OSError, match="disk full"):
            _write_atomically(target, [_row()])
        assert list(tmp_path.iterdir()) == []
        assert not target.exists()

    def test_os_replace_failure_cleans_temp_and_raises(self, tmp_path: Path, monkeypatch):
        target = tmp_path / "x.parquet"
        monkeypatch.setattr(
            tick_storage.os, "replace", lambda *_a, **_k: (_ for _ in ()).throw(OSError("replace"))
        )
        with pytest.raises(OSError, match="replace"):
            _write_atomically(target, [_row()])
        assert list(tmp_path.iterdir()) == []
        assert not target.exists()

    def test_replace_overwrites_previous_file_completely(self, tmp_path: Path):
        target = tmp_path / "x.parquet"
        _write_atomically(target, [_row(local_receive_time=1), _row(update_time="09:30:01")])
        _write_atomically(target, [_row(local_receive_time=2)])
        table = pq.read_table(target)
        assert table.num_rows == 1
        assert table.to_pylist()[0]["local_receive_time"] == 2

    def test_two_concurrent_writers_to_the_same_target_leave_one_valid_file(self, tmp_path: Path):
        # This is *not* a locking test: it checks that two writers using the
        # primitive concurrently never corrupt the target and never share a
        # scratch file.  Mutual exclusion itself belongs to the caller's lock.
        target = tmp_path / "x.parquet"
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def worker(index: int) -> None:
            try:
                barrier.wait(timeout=5)
                for _ in range(20):
                    _write_atomically(target, [_row(local_receive_time=index)])
            except BaseException as exc:  # pragma: no cover - surfaced via errors
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert errors == []
        table = pq.read_table(target)
        assert table.num_rows == 1
        assert table.schema.equals(TICK_ARROW_SCHEMA, check_metadata=False)
        assert [p.name for p in tmp_path.iterdir()] == ["x.parquet"]

    def test_creates_parent_directory(self, tmp_path: Path):
        target = tmp_path / "a" / "b" / "x.parquet"
        _write_atomically(target, [_row()])
        assert target.exists()


class TestCleanerAndCollectorAgree:
    """T20/T21: the cleaner's merge produces exactly what the collector's rule
    says it should, given the same rows."""

    def test_merge_instrument_uses_shared_dedup_rule(self, tmp_path: Path):
        target = tmp_path / "SHFE" / "rb2510.parquet"
        target.parent.mkdir(parents=True)
        pq.write_table(
            pa.Table.from_pylist(
                [_row(local_receive_time=100, last_price=1.0)], schema=TICK_ARROW_SCHEMA
            ),
            target,
        )
        source = tmp_path / "hostA.parquet"
        pq.write_table(
            pa.Table.from_pylist(
                [_row(local_receive_time=200, last_price=2.0)], schema=TICK_ARROW_SCHEMA
            ),
            source,
        )
        stat, drift = cleaner_merge.merge_instrument(target, [source])
        assert drift == []
        assert stat.deduped == 1 and stat.total == 1 and stat.added == 0
        rows = pq.read_table(target).to_pylist()
        assert rows[0]["local_receive_time"] == 200
        assert rows[0]["last_price"] == 2.0
