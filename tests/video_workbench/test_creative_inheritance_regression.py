"""Cross-segment references distinguish plans from verified selected evidence."""
from copy import deepcopy
import sqlite3
import json

import pytest

from agent_service.contracts import ServiceError
from video_workbench.creative_inheritance import freeze, instruction
from test_production_shot_previews import staged_preview


def test_prior_plan_is_optional_and_never_claimed_as_visible():
    run = dict(id='run', owner='owner', project_id='project', joint_plan_version_id='plan',
        creative_inheritance=True, items=[dict(scene_id='a'), dict(scene_id='b')],
        frozen={'joint_plan': {'scene_adaptation': {
            'scenes': [dict(project_scene_id='a', segment_id='s1'), dict(project_scene_id='b', segment_id='s2')],
            'storyboard_shots': [dict(segment_id='s1', shot_id='opening', visual_description='A card',
                                      visual_relation='The card falls')]}}})
    with sqlite3.connect(':memory:') as db:
        freeze(db, run, 0)
        first = run['items'][0]['creative_inheritance_context']
        assert first['planned'] == first['verified_visible'] == []
        freeze(db, run, 1)
        second = run['items'][1]['creative_inheritance_context']
        assert second['verified_visible'] == []
        assert second['planned'][0]['source']['shot_id'] == 'opening'
        text = instruction(run, 1)
        assert 'not proof' in text and 'opening' in text
        old = deepcopy(second)
        run['frozen']['joint_plan']['scene_adaptation']['storyboard_shots'][0]['visual_relation'] = 'changed'
        freeze(db, run, 1)
        assert run['items'][1]['creative_inheritance_context'] == old
        second['planned'][0]['visual_relation'] = 'tampered'
        with pytest.raises(ServiceError, match='creative_inheritance_context_changed'):
            instruction(run, 1)


def test_large_optional_history_is_bounded_and_only_complete_records_are_included():
    shots = [dict(segment_id='s1', shot_id=f'shot-{i}', visual_description='X' * 500,
                  visual_relation=f'完整记录-{i}') for i in range(100)]
    run = dict(id='run', owner='owner', project_id='p', joint_plan_version_id='plan',
        creative_inheritance=True, items=[dict(scene_id='a'), dict(scene_id='b')],
        frozen={'joint_plan': {'scene_adaptation': {'scenes': [dict(project_scene_id='a', segment_id='s1')],
                                                  'storyboard_shots': shots}}})
    with sqlite3.connect(':memory:') as db:
        freeze(db, run, 1)
    context = run['items'][1]['creative_inheritance_context']
    assert context['omitted']['planned'] > 0
    text = instruction(run, 1, available_chars=3000)
    payload = json.loads(text[text.index('{'):])
    assert payload['planned'] and payload['omitted']['planned'] >= context['omitted']['planned']
    assert all(row['visual_description'] == 'X' * 500 and row['visual_relation'].startswith('完整记录-')
               for row in payload['planned'])
    assert instruction(run, 1, available_chars=1) == ''


def test_only_selected_reviewed_preview_becomes_verified_visible(staged_preview):
    store, previews, run = staged_preview
    preview = previews.reserve(run, 0, 'module')
    clip = dict(run_id='run', version_id=preview['id'], sha256='a' * 64,
                source_sha256='b' * 64, offset_seconds=.75, duration_seconds=4.25)
    manifest = dict(snapshot_sha256='b' * 64, production_run_id='run', film_sha256=run['film_sha256'],
        scene_id='scene', shot_start_frame=24, shot_end_frame=120, frame_window=dict(start_frame=18, end_frame=120),
        incoming_transition=dict(end_frame=31), sources=[dict(scene_id='scene', package_sha256='e' * 64)])
    review = dict(state='completed', stop_proven=True,
        frames=[dict(frame_id='in-range', absolute_seconds=1.5, time_seconds=.75, sha256='d' * 64)],
        visual_checks=[dict(id='staged_beat_1', status='passed', frame_ids=['in-range'], reason='Observed.'),
            dict(id='staged_beat_2', status='insufficient_evidence', frame_ids=[], reason='Not sampled.'),
            dict(id='staged_technique_1', status='passed', frame_ids=['in-range'], reason='Observed.')],
        source=dict(run_id='run', version_id=preview['id'], sha256=clip['sha256']),
        input_sha256='f' * 64, sampling_manifest_sha256='1' * 64, model_frame_receipt_sha256='2' * 64)
    preview.update(status='completed', stop_proven=True, clip=clip, snapshot_sha256='b' * 64,
        snapshot_manifest=manifest, review_progress=dict(clip=review),
        staged_beat_check_ids=dict(staged_beat_1='reveal', staged_beat_2='resolve', staged_technique_1='reveal'))
    with store.transaction() as db:
        previews._save(db, preview)
    run['creative_inheritance'] = True
    run['items'].append(dict(scene_id='later'))
    run['production_scope'] = {'adopted': {'scene': deepcopy(run['items'][0])}}
    run['frozen']['joint_plan'] = {'scene_adaptation': {'scenes': [], 'storyboard_shots': []}}
    with store.transaction() as db:
        freeze(db, run, 1)
    context = run['items'][1]['creative_inheritance_context']
    assert len(context['verified_visible']) == 1
    assert context['verified_visible'][0]['frames'][0]['frame_id'] == 'in-range'
    assert context['verified_visible'][0]['source']['module_version_id'] == 'module'
    del run['items'][1]['creative_inheritance_context']
    run['production_scope']['adopted']['scene']['module_version_id'] = 'unselected-other-version'
    with store.transaction() as db:
        freeze(db, run, 1)
    assert run['items'][1]['creative_inheritance_context']['verified_visible'] == []
