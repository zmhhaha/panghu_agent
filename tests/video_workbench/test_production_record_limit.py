"""Production record limits cover UTF-8 bytes on both admission and update."""
import sqlite3

import pytest

from agent_service.contracts import ServiceError
from video_workbench.production_run_store import ProductionRunStore, _pack_run, packed


def record(size, *, timeline=None):
    entry = {'id': 'run', 'description': '大雨' * 100}
    if timeline is not None:
        entry['frozen'] = dict(joint_plan=dict(recording_adoption=dict(
            timeline_sha256=timeline, recordings=[dict(audio_version_id='candidate')])))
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


def test_existing_recording_first_run_can_grow_but_cannot_raise_admission_limits():
    db = sqlite3.connect(':memory:')
    try:
        db.execute('CREATE TABLE production_runs(id TEXT PRIMARY KEY, document TEXT)')
        first = record(960 * 1024, timeline='a' * 64)
        raw = _pack_run(first, reserve_growth=True)
        db.execute('INSERT INTO production_runs VALUES (?,?)', ('run', raw))
        with pytest.raises(ServiceError, match='production_run_storage_limit'):
            _pack_run(record(960 * 1024 + 1, timeline='a' * 64), reserve_growth=True)
        larger = record(1024 * 1024 + 1, timeline='a' * 64)
        with pytest.raises(ServiceError, match='production_run_storage_limit'):
            _pack_run(larger)
        ProductionRunStore._write(db, larger)
        assert db.execute('SELECT document FROM production_runs').fetchone() == (packed(larger),)
        final = record(2 * 1024 * 1024, timeline='a' * 64)
        ProductionRunStore._write(db, final)
        with pytest.raises(ServiceError, match='production_run_storage_limit') as failure:
            ProductionRunStore._write(db, record(2 * 1024 * 1024 + 1, timeline='a' * 64))
        assert failure.value.status == 413
        assert db.execute('SELECT document FROM production_runs').fetchone() == (packed(final),)
    finally:
        db.close()


@pytest.mark.parametrize('prior', ('absent', 'ordinary', 'different_recording'))
def test_update_cannot_claim_recording_first_growth_for_another_journal(prior):
    db = sqlite3.connect(':memory:')
    try:
        db.execute('CREATE TABLE production_runs(id TEXT PRIMARY KEY, document TEXT)')
        if prior != 'absent':
            initial = record(8192, timeline='b' * 64 if prior == 'different_recording' else None)
            db.execute('INSERT INTO production_runs VALUES (?,?)', ('run', packed(initial)))
        before = db.execute('SELECT document FROM production_runs').fetchone()
        with pytest.raises(ServiceError, match='production_run_storage_limit') as failure:
            ProductionRunStore._write(db, record(1024 * 1024 + 1, timeline='a' * 64))
        assert failure.value.status == 413
        assert db.execute('SELECT document FROM production_runs').fetchone() == before
    finally:
        db.close()
