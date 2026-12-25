"""Technical implementation survives cross-shot scene adaptation."""
from test_joint_plan_staged_scenes import adapt, scene_group, staged_shots


def test_visibility_advice_survives_merged_shots(staged_shots):
    script, narration, storyboard, selections, _ = staged_shots
    advice = '取物期间手越过容器沿时，保住所抓物体和手的接触关系。'
    selections[1]['implementation'] = advice
    merged = scene_group(['wait', 'take'], 0, len(narration['segments'][0]['narration']),
                         'canvas', features=['coverage'])
    scenes, adaptation = adapt((script, narration, storyboard, selections, [merged]))
    assert len(scenes) == 1 and advice in scenes[0]['expression']
    assert len(scenes[0]['expression']) <= 2000
    assert adaptation['scenes'][0]['shot_ids'] == ['wait', 'take']
