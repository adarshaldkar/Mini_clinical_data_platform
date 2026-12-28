"""Disclosure reservations are shared, durable, serialized and fail closed."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import pytest
from clinguard.query import _reserve_disclosure, DisclosureLedgerError


def test_disclosure_ledger_blocks_across_sessions_and_processes(tmp_path: Path):
    snapshot = tmp_path / 'snapshots' / 'snapshot.duckdb'
    snapshot.parent.mkdir()
    assert _reserve_disclosure(snapshot, 'first', 100, 10)
    assert _reserve_disclosure(snapshot, 'first', 100, 10)
    assert not _reserve_disclosure(snapshot, 'second', 109, 10)
    assert _reserve_disclosure(snapshot, 'third', 110, 10)
    code = 'from pathlib import Path; from clinguard.query import _reserve_disclosure; import sys; print(_reserve_disclosure(Path(sys.argv[1]), "restart", 101, 10))'
    result = subprocess.run([sys.executable, '-c', code, str(snapshot)], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == 'False'


def test_concurrent_releases_are_serialized(tmp_path: Path):
    snapshot = tmp_path / 'snapshot.duckdb'
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda pair: _reserve_disclosure(snapshot, pair[0], pair[1], 10), [('a', 100), ('b', 101)]))
    assert sorted(results) == [False, True]


def test_missing_ledger_directory_fails_closed(tmp_path: Path):
    with pytest.raises(DisclosureLedgerError):
        _reserve_disclosure(tmp_path / 'missing' / 'snapshot.duckdb', 'one', 100, 10)


def test_ledger_capacity_fails_closed(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('CLINGUARD_MAX_DISCLOSURE_RELEASES', '1')
    snapshot = tmp_path / 'snapshot.duckdb'
    assert _reserve_disclosure(snapshot, 'a', 100, 10)
    with pytest.raises(DisclosureLedgerError):
        _reserve_disclosure(snapshot, 'b', 200, 10)


def test_floor_ten_allowed_then_eleven_blocked(tmp_path: Path):
    snapshot = tmp_path / "snapshot.duckdb"
    assert _reserve_disclosure(snapshot, "ten", 10, 10)
    assert not _reserve_disclosure(snapshot, "eleven", 11, 10)
