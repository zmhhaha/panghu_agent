import pytest

from video_workbench.catalog_history import _location, _steps


def view(phase='completed', status='completed', selected=None, **fields):
    run = dict(phase=phase, status=status, items=[dict(scene_id='a', audio_version_id='wav')],
               resource_progress=dict(nodes=[dict(id='asset')]), **fields)
    plan = dict(script='brief', adopted_plan=dict(summary='script'),
                scenes=[dict(id='a', title='scene', visual_intent='visual', audio_input=dict(narration='line'))])
    position, _ = _location(run, selected)
    steps = _steps(run, plan, position, selected, lambda kind, key: key,
                   [dict(id='v', label='first', video_url='video')] if status == 'completed' else [], [])
    assert [s['label'] for s in steps] == ['需求确认', '文稿策划', '配音与对齐', '画面策划',
                                          '镜头制作', '重点预演', '草稿渲染与审阅', '成片交付']
    return steps


def test_archived_recording_has_no_invented_alignment_or_delivery():
    steps = view()
    assert steps[2]['state'] == 'partial'
    assert steps[2]['artifacts'][0]['text'] == '未记录'
    assert steps[2]['artifacts'][1]['audio_url'] == 'wav'
    assert steps[5]['state'] == 'unknown'
    assert steps[6]['state'] == 'current' and steps[7]['state'] == 'pending'
    assert steps[6]['artifacts'][-1]['video_url'] == 'video'
    assert view(audio_mode='silent')[2]['state'] == 'skipped'
    delivered = view(selected='v')
    assert delivered[6]['state'] == 'partial'
    assert delivered[7]['state'] == 'completed'


def test_existing_artifacts_are_preserved_at_audio_checkpoint():
    steps = view('audio', 'running', workflow_checkpoint='audio')
    assert steps[2]['state'] == 'current'
    assert steps[1]['artifacts'][-1]['text'] == 'line'
    assert steps[3]['artifacts'][0]['text'] == 'visual'
    assert steps[4]['artifacts'][-1]['label'] == '素材 · asset'


@pytest.mark.parametrize('phase,index', [('audio', 2), ('resources', 4), ('module', 4),
    ('shot_preview', 5), ('draft', 6), ('review', 6)])
def test_failures_and_cancellations_stay_at_the_real_stage(phase, index):
    for status in ('failed', 'cancelled'):
        assert view(phase, status)[index]['state'] == status
