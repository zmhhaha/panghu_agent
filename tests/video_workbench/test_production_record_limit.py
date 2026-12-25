"""Production record limits cover UTF-8 bytes on both admission and update."""
import sqlite3

import pytest

from agent_service.contracts import ServiceError
from video_workbench.production_run_store import ProductionRunStore, _pack_run, packed


def record(size):
    entry = {'id': 'run', 'description': '大雨' * 100}
    entry['description'] += 'x' * (size - len(packed(entry).encode()))
    assert len(packed(entry).encode()) == size
    return entry


@pytest.mark.parametrize('reserve,limit', [(False, 1024 * 1024), (True, 960 * 1024)])
def test_run_boundary_in_bytes(reserve, limit):
    assert len(_pack_run(record(limit), reserve_growth=reserve).encode()) == limit
    with pytest.raises(ServiceError, match='production_run_storage_limit') as failure:
        _pack_run(record(limit + 1), reserve_growth=reserve)
    assert failure.value.status == 413


def test_large_trial_can_grow_and_overflow_preserves_previous_record():
    db = sqlite3.connect(':memory:')
    try:
        db.execute('CREATE TABLE production_runs(id TEXT PRIMARY KEY, document TEXT)')
        raw = _pack_run(record(551490), reserve_growth=True)
        db.execute('INSERT INTO production_runs VALUES (?,?)', ('run', raw))
        final = record(1024 * 1024)
        ProductionRunStore._write(db, final)
        with pytest.raises(ServiceError, match='production_run_storage_limit'):
            ProductionRunStore._write(db, record(1024 * 1024 + 1))
        assert db.execute('SELECT document FROM production_runs').fetchone() == (packed(final),)
    finally:
        db.close()
