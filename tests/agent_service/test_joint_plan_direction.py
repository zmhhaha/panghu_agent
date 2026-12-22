"""Direction is time-bound, isolated by scene group and conditional on real production needs."""
from copy import deepcopy
import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_joint_plan_direction import validate_direction, compile_direction
from agent_service.profiles.video_joint_plan_staged_contract import validate_narration_storyboard_scope


def test_staging_guidance_is_fixed_and_only_reaches_visual_steps():
    from agent_service.profiles.video_joint_plan_direction import ACTOR_STAGING_GUIDANCE
    from agent_service.profiles.video_joint_plan_staged_contract import make_creative_input, creative_step_input
    from test_joint_plan_profile import document
    source = dict(document(), schema_version='video-joint-plan-input.v2', visual_cast='auto')
    binding = dict(project_id='p', actor_staging_guidance=ACTOR_STAGING_GUIDANCE)
    creative = make_creative_input(source, binding)
    for step in ('script', 'narration', 'storyboard', 'technical'):
        view = creative_step_input(creative, step)
        assert ('actor_staging_guidance' in view['binding']) == (step in ('storyboard', 'technical'))
    with pytest.raises(ServiceError, match='joint_plan_actor_staging_invalid'):
        make_creative_input(source, dict(binding, actor_staging_guidance='force a specific hand'))
    with pytest.raises(ServiceError, match='joint_plan_actor_staging_invalid'):
        make_creative_input(dict(source, visual_cast='none'), binding)


def fixtures():
    board = dict(shots=[dict(shot_id='door',segment_id='a',start_seconds=0,end_seconds=1),
                        dict(shot_id='sit',segment_id='b',start_seconds=0,end_seconds=0.5),
                        dict(shot_id='stand',segment_id='b',start_seconds=0.5,end_seconds=2.1)])
    board['direction'] = dict(lead='driver',guide=dict(style='warm',continuity='green chair',
        assets=[dict(id='chair',kind='prop',brief='green oak chair')]),
        shots=[dict(shot_id=shot['shot_id'],action='move',blocking='sit then stand',camera=camera,
                    actor=i>0, uses=['chair'] if i else [],handoff='face right')
               for i,(shot,camera) in enumerate(zip(board['shots'], ['long','medium','close']))])
    work = dict(direction_work=dict(depth='performance',reason='Driver needs to sit'),
                scene_groups=[dict(shot_ids=['door'], rendering_choices=dict(options=[dict(engine='html-svg')])),
                              dict(shot_ids=['sit','stand'], rendering_choices=dict(options=[dict(engine='canvas')]))])
    timeline = dict(segments=[dict(segment_id='a',duration_seconds=1,frame_count=24),
                              dict(segment_id='b',duration_seconds=2.1,leading_seconds=.25,
                                   trailing_seconds=.5,frame_count=69)])
    return board, work, timeline


def test_direction_respects_actual_first_actor_and_existing_frame_clock():
    board,work,timeline = fixtures()
    validate_direction(board, dict(allowed_engines=['canvas','html-svg']))
    original = deepcopy((board,work,timeline))
    compiled = compile_direction(board,work,recording_timeline=timeline)
    assert compiled.pop('sha256') == digest(compiled)
    assert not compiled['plan']['scenes'][0]['actor']
    row = compiled['plan']['scenes'][1]
    assert row['actor'] and row['uses'] == ['chair']
    assert row['shots'] == [dict(at=0,camera='medium'),dict(at=18/69,camera='close')]
    assert original == (board,work,timeline)


def test_direction_silent_projection_uses_group_local_clock_and_does_not_invent_actors():
    board,work,_ = fixtures()
    for i,(start,end) in enumerate([(0,45),(45,53),(53,80)]):
        board['shots'][i].update(start_frame=start,end_frame=end)
        board['direction']['shots'][i]['actor'] = False
    board['direction']['lead']=''
    work['direction_work']['depth']='assets'
    validate_direction(board, dict(allowed_engines=['canvas','html-svg']))
    rows = compile_direction(board,work)['plan']['scenes']
    assert rows[1]['shots'][1]['at'] == 8/35
    assert not any(row['actor'] for row in rows)


@pytest.mark.parametrize('problem',['orphan','missing','wrong_id','actor','engine','override','script'])
def test_direction_rejects_inconsistent_or_executable_track(problem):
    board,_,_ = fixtures()
    direction = board['direction']
    if problem == 'orphan':
        direction['guide']['assets'].append(dict(id='ghost',kind='scene',brief='unused'))
    if problem == 'missing':
        direction['shots'][0]['uses']=['missing']
    if problem == 'wrong_id':
        direction['shots'].reverse()
    if problem == 'actor':
        direction['lead']=''
    if problem == 'override':
        direction['shots'][0]['start_seconds']=2
    if problem == 'script':
        direction['guide']['assets'][0]['brief']='<script>bad</script>'
    with pytest.raises(ServiceError):
        validate_direction(board, dict(allowed_engines=['html-svg'] if problem == 'engine' else ['canvas']))


def test_stage_42_checks_plan_against_rendering_options_and_prefabs():
    board,work,timeline = fixtures()
    work['resource_placements'] = [dict(shot_id='stand')]
    with pytest.raises(ServiceError,match='prefab_conflict'):
        compile_direction(board,work,recording_timeline=timeline)
    work['resource_placements'] = []
    work['scene_groups'][1]['rendering_choices']['options'][0]['engine']='three'
    with pytest.raises(ServiceError,match='canvas_required'):
        compile_direction(board,work,recording_timeline=timeline)


def test_director_track_local_revision_cannot_restyle_the_project_or_restage_other_segments():
    board, _, _ = fixtures()
    revised = deepcopy(board)
    revised['direction']['shots'][2]['blocking'] = 'Lean forward'
    validate_narration_storyboard_scope(board, revised, ['b'])
    with pytest.raises(ServiceError, match='outside_target'):
        validate_narration_storyboard_scope(board, revised, ['a'])
    revised['direction']['guide']['style'] = 'new look'
    with pytest.raises(ServiceError, match='outside_target'):
        validate_narration_storyboard_scope(board, revised, ['b'])


@pytest.mark.parametrize('audio_mode', ['narration', 'silent'])
def test_explicit_no_cast_rejects_performers_independent_of_audio(audio_mode):
    board, work, timeline = fixtures()
    planning = dict(allowed_engines=['canvas'], visual_cast='none', audio_mode=audio_mode)
    with pytest.raises(ServiceError, match='visual_cast_forbidden'):
        validate_direction(board, planning)
    board['direction']['lead'] = ''
    for row in board['direction']['shots']:
        row['actor'] = False
    validate_direction(board, planning)
    work['direction_work']['depth'] = 'assets'
    compiled = compile_direction(board, work, recording_timeline=timeline)
    assert compiled['depth'] == 'assets'
    assert compiled['plan']['guide']['assets']


@pytest.mark.parametrize('visual_cast', [None, 'auto'])
def test_auto_preserves_requested_performers_with_or_without_narration(visual_cast):
    board, _, _ = fixtures()
    planning = dict(allowed_engines=['canvas'])
    if visual_cast:
        planning['visual_cast'] = visual_cast
    validate_direction(board, planning)
