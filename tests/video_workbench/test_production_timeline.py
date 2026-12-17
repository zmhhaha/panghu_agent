"""Canonical production frames, explicit holds and duration policy."""
import pytest

from agent_service.contracts import ServiceError
from video_workbench import production_timeline
from video_workbench.production_run_store import ProductionRunStore
from test_production_film_runs import env
from test_production_runs import OWNER


def segment(holds=(), *, audio=9.12, segment_id='guess'):
    return dict(segment_id=segment_id, scene_id='scene-' + segment_id, title='猜谜',
        clock_source='recording', audio_version_id='audio-1', audio_sha256='a' * 64,
        audio_seconds=audio, holds=list(holds))


def test_four_second_hold_is_added_once_and_rounding_remains_separate():
    holds = [dict(event_id='rumination', position='after', seconds=4.0),
             dict(event_id='rumination', position='after', seconds=4.0)]
    timeline = production_timeline.build([segment(holds)])
    row, = timeline['segments']
    assert row['holds'] == [dict(event_id='rumination', position='after', seconds=4.0)]
    assert row['frame_count'] == 315
    assert (row['start_frame'], row['end_frame']) == (0, 315)
    assert row['trailing_seconds'] == 4.0
    assert row['rounding_remainder_seconds'] == pytest.approx(.005)
    assert timeline['total_frames'] == 315
    assert timeline['total_seconds'] == pytest.approx(13.125)


def test_conflicting_duplicate_hold_is_rejected_instead_of_summed():
    holds = [dict(event_id='rumination', position='after', seconds=4.0),
             dict(event_id='rumination', position='after', seconds=3.0)]
    with pytest.raises(ServiceError, match='production_timeline_hold_conflict'):
        production_timeline.build([segment(holds)])


def test_reference_range_records_deviation_and_hard_range_blocks():
    hold = [dict(event_id='rumination', position='after', seconds=4.0)]
    reference = production_timeline.build([segment(hold)], policy=dict(
        mode='reference', range_seconds=[1, 12]))
    assert reference['duration_check']['within'] is False
    assert reference['duration_check']['deviation_seconds'] == pytest.approx(1.125)
    with pytest.raises(ServiceError, match='production_timeline_duration_exceeded'):
        production_timeline.build([segment(hold)], policy=dict(mode='hard', range_seconds=[1, 12]))


def test_timeline_validation_detects_a_changed_frame_clock():
    timeline = production_timeline.build([segment()])
    tampered = dict(timeline, total_frames=timeline['total_frames'] + 1)
    with pytest.raises(ServiceError, match='production_timeline_changed'):
        production_timeline.validate(tampered)


def test_production_run_freezes_the_same_canonical_timeline(env):
    project = env.store.project(OWNER, env.project['id'])
    run = env.runs.start(OWNER, project['id'], dict(
        expected_revision=project['revision'], joint_plan_version_id='adopted-plan-1',
        audio_mode='silent'), 'canonical-timeline-silent')
    timeline = run['production_timeline']
    production_timeline.validate(timeline)
    assert timeline['total_frames'] == 384
    assert [row['frame_count'] for row in timeline['segments']] == [192, 192]
    assert run['production_timeline_sha256'] == timeline['sha256']
    with env.store.transaction() as db:
        journal = env.runs._read(db, run['id'])
    assert journal['film']['total_seconds'] == timeline['total_seconds']
    assert journal['production_timeline'] == timeline


def test_module_request_reuses_the_canonical_timeline_digest(env):
    project = env.store.project(OWNER, env.project['id'])
    run = env.runs.start(OWNER, project['id'], dict(
        expected_revision=project['revision'], joint_plan_version_id='adopted-plan-1',
        audio_mode='silent'), 'canonical-timeline-module')
    with env.store.transaction() as db:
        journal = env.runs._read(db, run['id'])
    journal['module_targets'] = [{} for _ in journal['items']]
    journal['film_creation_configuration'] = dict(configuration_sha256='b' * 64)
    request = ProductionRunStore._film_module_request(journal, 0, 1)
    assert request['production_timeline_sha256'] == journal['production_timeline_sha256']


def test_render_request_reuses_the_canonical_timeline_digest(env):
    project = env.store.project(OWNER, env.project['id'])
    run = env.runs.start(OWNER, project['id'], dict(
        expected_revision=project['revision'], joint_plan_version_id='adopted-plan-1',
        audio_mode='silent'), 'canonical-timeline-render')
    with env.store.transaction() as db:
        journal = env.runs._read(db, run['id'])
    journal['module_targets'] = [{} for _ in journal['items']]
    journal['film_creation_configuration'] = dict(configuration_sha256='b' * 64)
    for index, item in enumerate(journal['items']):
        item['module_version_id'] = f'module-{index}'
    request = ProductionRunStore._film_render_request(journal, 1)
    assert request['production_timeline_sha256'] == journal['production_timeline_sha256']
    assert request['module_version_ids'] == [
        f'module-{index}' for index in range(len(journal['items']))]


def test_film_draft_validation_binds_the_export_to_the_timeline_digest():
    run = dict(production_timeline_sha256='a' * 64,
        film=dict(total_seconds=1), film_sha256='f' * 64)
    child = dict(snapshot_sha256='b' * 64, result=dict(
        visual_mode='hyperframes-film', quality='draft', subtitles=False, fps=24,
        audio_sample_rate=48000, audio_channels=2, snapshot_sha256='b' * 64,
        film_export=dict(film_sha256='f' * 64, concatenated_scene_videos=False,
            clock=dict(fps=24, frame_count=24, sample_rate=48000,
                sample_count=24 * 2000),
            production_timeline_sha256='b' * 64)))
    with pytest.raises(ServiceError, match='production_run_timeline_changed'):
        ProductionRunStore._validate_film_draft(run, child)
