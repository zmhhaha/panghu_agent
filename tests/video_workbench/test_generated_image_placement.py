from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.generated_image_placement import freeze_placements, validate_placements
from video_workbench.staged_preview_evidence import freeze_preview_beats, freeze_silent_preview_beats


def use(**changes):
    return dict(placement_id='p1', segment_id='segment', scene_id='scene', shot_id='first',
                start_frame=0, frame_count=24, fit='cover') | changes


@pytest.fixture
def run():
    # The scene starts a second into the film. Placement frames are scene-local.
    film = dict(joint_plan_version_id='adopted', scenes=[
        dict(scene_id='intro', start_seconds=0, end_seconds=1),
        dict(scene_id='scene', start_seconds=1, end_seconds=3)])
    adaptation = dict(scenes=[dict(project_scene_id='scene', segment_id='segment',
        start_seconds=0, end_seconds=2, shot_ids=['first', 'second'])])
    board = dict(shots=[dict(shot_id=name, segment_id='segment', start_seconds=i, end_seconds=i+1,
        cue=dict(id=name, at_seconds=i), technique_priority='ordinary')
        for i, name in enumerate(('first', 'second'))])
    return dict(film=film, film_sha256=digest(film), joint_plan_version_id='adopted',
                staged_review=dict(candidate_version_id='adopted', beats=freeze_preview_beats(adaptation, board)))


def test_multiple_shots_share_version_and_clock_without_mutating_input(run):
    placement = dict(placements=[use(), use(placement_id='p2', shot_id='second', start_frame=24, fit='contain')])
    original = deepcopy((run, placement))
    frozen = freeze_placements(run, placement, 'version-1')
    assert (run, placement) == original
    expected = digest(dict(fps=24, film_sha256=digest(run['film']), scene_id='scene',
                           shots=dict(first=('segment', 0, 24), second=('segment', 24, 48))))
    assert frozen == [dict(row, asset_version_id='version-1', clock_sha256=expected)
                      for row in placement['placements']]
    changed = freeze_placements(run, dict(placements=[placement['placements'][1]]), 'version-2')
    assert changed == [dict(frozen[1], asset_version_id='version-2')]


def test_host_fills_the_real_shot_window_after_recording(run):
    row = use(shot_id='second', timing='whole-shot')
    del row['start_frame'], row['frame_count']
    item, = freeze_placements(run, dict(placements=[row]), 'adopted-image')
    assert (item['start_frame'], item['frame_count']) == (24, 24)
    assert 'timing' not in item and 'start_frame' not in row
    with pytest.raises(ServiceError):
        freeze_placements(run, dict(placements=[dict(row, start_frame=1)]), 'adopted-image')


@pytest.mark.parametrize('placement', [
    None, {}, {'placements': []}, {'placements': [use(), use()]},
    {'placements': [use()], 'scene_id': 'scene'}, {'placements': [use(asset_version_id='v')]},
    {'placements': [use(fit='stretch')]}, {'placements': [use(placement_id='../x')]},
    {'placements': [use(frame_count=True)]}, {'placements': [use(start_frame=0.0)]},
    {'placements': [use(start_frame=-1)]}, {'placements': [use(frame_count=0)]},
])
def test_closed_placement_schema(placement):
    with pytest.raises(ServiceError):
        validate_placements(placement)


@pytest.mark.parametrize('changes', [dict(scene_id='intro'), dict(segment_id='wrong'), dict(shot_id='unknown'),
    dict(start_frame=1), dict(shot_id='second', start_frame=23, frame_count=1), dict(start_frame=24)])
def test_full_interval_must_belong_to_named_shot(run, changes):
    with pytest.raises(ServiceError):
        freeze_placements(run, dict(placements=[use(**changes)]), 'v')


def test_clock_binds_film_and_shot_assignment_and_matches_sample_rounding(run):
    placement = dict(placements=[use()])
    def clock():
        return freeze_placements(run, placement, 'v')[0]['clock_sha256']
    initial = clock()
    run['film']['scenes'][0]['title'] = 'Updated'
    with pytest.raises(ServiceError):
        clock()
    run['film_sha256'] = digest(run['film'])
    changed = clock()
    assert changed != initial
    first, second = run['staged_review']['beats']['scene']
    first['end_fraction'] = second['start_fraction'] = 24.2 / 48
    assert clock() != changed
    # The sample at frame 24 still belongs to the first shot.
    freeze_placements(run, dict(placements=[use(frame_count=25)]), 'v')
    with pytest.raises(ServiceError):
        freeze_placements(run, dict(placements=[use(frame_count=26)]), 'v')


def test_extra_event_window_does_not_authorize_placing_across_the_cut(run):
    beats = run['staged_review']['beats']['scene']
    beats.append(dict(beats[0], beat_id='required-event', start_fraction=.4, end_fraction=.8))
    freeze_placements(run, dict(placements=[use()]), 'v')
    with pytest.raises(ServiceError):
        freeze_placements(run, dict(placements=[use(frame_count=25)]), 'v')


@pytest.mark.parametrize('defect', ['absent', 'stale', 'overlap', 'nan', 'fps', 'subframe', 'duplicate'])
def test_no_unverified_clock_fallback(run, defect):
    beats = run['staged_review']['beats']['scene']
    film = run['film']
    if defect == 'absent':
        del run['staged_review']
    elif defect == 'stale':
        run['staged_review']['candidate_version_id'] = 'old'
    elif defect == 'overlap':
        beats[1]['start_fraction'] = .25
    elif defect == 'nan':
        beats[0]['end_fraction'] = float('nan')
    elif defect == 'fps':
        film['fps'] = 30
    elif defect == 'subframe':
        film['scenes'][1]['start_seconds'] = 1.01
    else:
        film['scenes'].append(film['scenes'][1])
    run['film_sha256'] = digest(film)
    with pytest.raises(ServiceError):
        freeze_placements(run, dict(placements=[use()]), 'v')


def test_silent_visual_beats_with_gaps_use_the_frozen_shot_clock(run):
    run['film']['scenes'][1]['clock_source'] = 'silent'
    run['film_sha256'] = digest(run['film'])
    handoff = dict(scenes=[dict(project_scene_id='scene', segment_id='segment',
        start_frame=24, end_frame=72, shot_ids=['first'])],
        shot_clock=dict(first=dict(scene_start_frame=0, frame_count=48, cues=[], visual_beats=[
            dict(id='a', start_frame=3, end_frame=9, description='In'),
            dict(id='b', start_frame=25, end_frame=40, description='Out')])))
    board = dict(shots=[dict(shot_id='first', technique_priority='key', visual_relation='Tracking')])
    run['staged_review']['beats'] = freeze_silent_preview_beats(handoff, board)
    run['frozen'] = dict(joint_plan=dict(silent_handoff=handoff))
    placement = dict(placements=[use(frame_count=48)])
    assert freeze_placements(run, placement, 'v')[0]['frame_count'] == 48
    del handoff['shot_clock']['first']
    with pytest.raises(ServiceError):
        freeze_placements(run, placement, 'v')
