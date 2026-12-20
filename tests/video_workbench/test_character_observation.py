"""Self-drawing shot evidence is bounded by the real 24 fps scene and cut points."""
import json
import pytest

from agent_service.contracts import ServiceError
from video_workbench.character_drawing import character_observation


def observe(action, *, seconds=4, cuts=(0,.5)):
    task = dict(role='a child', style='ink', action=action, blocking='foreground',
                shots=[dict(at=t, camera='same') for t in cuts])
    film = dict(scenes=[dict(start_seconds=7,end_seconds=7+seconds)])
    return character_observation('frozen\n'+json.dumps(task)+'\ntrailing guidance',
                                 dict(film=film, current_scene_index=0))


@pytest.mark.parametrize('action,expected', [
    ('跑向桌子拿起毛笔', ['gait','contact']),
    ('伸手接住纸飞机然后跑回教室', ['contact','gait']),
    ('running to the desk', ['gait']),
    ('在桌前握笔', ['contact']),
    ('站在原地，不跑步', ['motion']),
    ('quiet smile', ['motion']),
])
def test_preview_frames_are_real_ordered_and_contained_in_one_shot(action,expected):
    direction,notes=observe(action)
    windows=direction['character_windows']
    assert list(windows)==expected and direction['scene_plan']['action']==action
    for kind,frames in windows.items():
        assert len(set(frames))==(5 if kind=='gait' else 3)
        assert frames==sorted(frames) and (frames[-1]<48 or frames[0]>=48)
        assert 'frames='+json.dumps(frames) in notes
    if len(expected)==2:
        assert max(windows[expected[0]])<min(windows[expected[1]])


def test_explicit_motion_never_claims_unobservable_samples():
    with pytest.raises(ServiceError,match='film_module_art_shots_invalid'):
        observe('跑步',cuts=())
    with pytest.raises(ServiceError,match='gait_window_too_short'):
        observe('跑步',seconds=8/24)
    with pytest.raises(ServiceError,match='contact_window_too_short'):
        observe('拿起毛笔',seconds=4/24)
    assert observe('微笑',seconds=1/24,cuts=(0,))[0]['character_windows']=={'motion':[0]}
    assert observe('拿起毛笔',seconds=3/24,cuts=(0,))[0]['character_windows']=={'contact':[0,1,2]}
