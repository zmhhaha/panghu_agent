"""Evidence reporting cannot change the samples, review, or selection."""
from copy import deepcopy
import json
import sqlite3

import pytest

from agent_service.contracts import ServiceError
from video_workbench.production_creative_evidence import cut_coverage, query_evidence


def clip():
    return dict(id='preview', version_id='first', status='completed', index=0,
        snapshot_manifest=dict(frame_window=dict(start_frame=100, end_frame=200),
                               shot_start_frame=100, shot_end_frame=200),
        directed_cuts=[.5], diagnostics=dict(transitions=[50 / 24], motion_peak_frames=[50, 75]),
        review_sampling=dict(frame_indices=[49, 50, 75]), clip=dict(sha256='clip'),
        review_progress=dict(clip=dict(frames=[dict(frame_id='before', time_seconds=49 / 24)],
            issues=[dict(id='issue')], summary='reviewed')))


def test_candidates_record_sources_and_actual_frames_without_changing_input():
    row = clip()
    original = deepcopy(row)
    coverage = cut_coverage(row)
    first, second = coverage['candidates']
    assert first['frame'] == 50
    assert set(first['sources']) == {'director_plan', 'transition_detector', 'motion_peak'}
    assert first['requested_frames'] == [49, 50]
    assert first['observed_frames'] == [dict(frame=49, frame_id='before')]
    assert not first['pair_covered'] and 50 in first['missing_frames']
    assert coverage['supplement_batches'][0]['frame_indices'] == [48, 49, 50, 51]
    assert not coverage['supplement_batches'][0]['submitted']
    assert second['frame'] == 75 and second['classification'] == 'unconfirmed_candidate'
    assert row == original


def test_evidence_query_respects_owner_and_leaves_stored_selection_unchanged(tmp_path):
    path = tmp_path / 'evidence.db'
    run = dict(id='run', project_id='project', items=[dict(scene_id='scene', module_version_id='delivered',
        shot_preview=dict(original_version_id='first', selected_version_id='delivered', status='selected',
                          quality_comparison={'winner': 'delivered'}))])
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE production_runs (id TEXT, owner TEXT, document TEXT)')
        db.execute('CREATE TABLE production_shot_previews (run_id TEXT, owner TEXT, document TEXT)')
        db.execute('CREATE TABLE film_module_versions (id TEXT, owner TEXT, project_id TEXT, operation_id TEXT, package TEXT)')
        db.execute('CREATE TABLE film_module_operations (id TEXT, owner TEXT, document TEXT)')
        db.execute('INSERT INTO production_runs VALUES (?, ?, ?)', ('run', 'owner', json.dumps(run)))
        db.execute('INSERT INTO production_shot_previews VALUES (?, ?, ?)', ('run', 'owner', json.dumps(clip())))
    before = path.read_bytes()
    evidence = query_evidence(path, 'owner', 'run')
    scene, = evidence['scenes']
    assert scene['first_retained_preview_version_id'] == 'first'
    assert scene['author_first_write_available'] is False
    assert scene['delivered_version_id'] == scene['selected_version_id'] == 'delivered'
    assert scene['selection_basis']['quality_comparison'] == {'winner': 'delivered'}
    assert path.read_bytes() == before
    with pytest.raises(ServiceError) as error:
        query_evidence(path, 'another-owner', 'run')
    assert error.value.status == 404
    assert path.read_bytes() == before
