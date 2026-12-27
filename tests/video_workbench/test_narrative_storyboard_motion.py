import io
import json
from types import SimpleNamespace

from PIL import Image, ImageDraw
import pytest

from agent_service.contracts import ServiceError
from test_narrative_learning_engine import Responses, _storyboard
from video_workbench.narrative_learning_engine import NarrativeLearningEngine, StoryboardGroundingRejected
from video_workbench.narrative_learning_service import NarrativeLearningService, _pack
from video_workbench.narrative_storyboard_motion import InsufficientMotion, motion_slices, motion_request


SOURCE = dict(url='https://www.bilibili.com/video/BV1XnW26mEaq/?p=1', title='坐标',
              source_snapshot_sha256='a' * 64, duration_seconds=1.5)


def sequence(mode):
    frames = []
    for i in range(36):
        image = Image.new('RGB', (256, 144))
        x = (20 if i < 18 else 166) + (i % 8)*5
        if mode == 'contrast' and i < 18:
            x = 20
        if mode == 'cut':
            x = 20 if i < 12 else 166
        ImageDraw.Draw(image).rectangle((x, 37, x+28, 90), fill='white')
        output = io.BytesIO()
        image.save(output, format='JPEG', quality=85)
        frames.append((i/24, output.getvalue()))
    return frames


@pytest.mark.parametrize('mode', ['attention', 'movement', 'contrast'])
def test_dynamic_case_selects_real_excerpt_and_preserves_frame_references(mode):
    shots = [dict(_storyboard()[0], end_seconds=1.5)]
    target = dict(source=SOURCE, shots=shots, topic='几何')
    model = Responses([
        dict(first_id='shot-1', last_id='shot-1', evidence_mode=mode, motion_start_seconds=0),
        dict(suitable=True, factor='order', goal='何时看向右侧？', selection_reason='两侧轮流运动',
             evidence_ids=['beat-1', 'beat-2'], shots=[
                 dict(id='beat-1', description='左边的方块'), dict(id='beat-2', description='右边的方块')]),
        dict(factor='order', shots=[dict(source_shot_id='beat-2'), dict(source_shot_id='beat-1')],
             changes=[dict(location='beat-2', summary='右侧先动')])
    ])
    def capture(source, start, end, *, deadline_at):
        assert source == SOURCE and (start, end) == (0, 1.5)
        return sequence(mode)
    engine = NarrativeLearningEngine(SimpleNamespace(motion_window=capture), model)
    result = engine.validate_case('user', 'storyboard', dict(topic='手表'), dict(title='动静反差'), target)
    pair = json.loads(_pack(NarrativeLearningService._comparison('storyboard', result)))
    original, revised = pair['original'], pair['revision']
    observed = original['motion_window']
    assert observed['analyzed_frames'] == 36 and observed['mode'] == mode
    assert observed['source_snapshot_sha256'] == SOURCE['source_snapshot_sha256']
    assert len(observed['previews']['beat-1']) >= 6
    assert [row['source_shot_id'] for row in revised['shots']] == ['beat-2', 'beat-1']
    assert original['shots'][-1]['end_seconds'] == revised['shots'][-1]['end_seconds'] == 1.5
    if mode == 'contrast':
        assert original['handoffs'][0]['shift'] is None
    else:
        assert original['handoffs'][0]['shift'] > .4
        assert original['handoffs'][0]['from_center'] == revised['handoffs'][0]['to_center']
    assert 'motion_window' not in revised
    assert 'preview_image' not in model.messages[1][1]['content'][0]['text']
    assert 'strip_times' in model.messages[1][1]['content'][0]['text']


def test_motion_rejects_single_cut_gaps_and_missing_media():
    with pytest.raises(InsufficientMotion):
        motion_slices(SOURCE, ('movement', 0, 1.5), sequence('cut'))
    with pytest.raises(InsufficientMotion):
        motion_slices(SOURCE, ('contrast', 0, 1.5), sequence('movement'))
    with pytest.raises(InsufficientMotion):
        motion_slices(SOURCE, ('movement', 0, 1.5), sequence('movement')[::6])
    plan = dict(first_id='shot-1', last_id='shot-1', evidence_mode='movement')
    model = Responses([plan])
    target = dict(source=SOURCE, shots=_storyboard(), topic='几何')
    with pytest.raises(StoryboardGroundingRejected):
        NarrativeLearningEngine(None, model).validate_case('u', 'storyboard', dict(topic='a'), {}, target)
    with pytest.raises(ServiceError, match='excerpt_invalid'):
        motion_request(dict(plan, motion_start_seconds=-1), target['shots'])
    assert motion_request(dict(plan, motion_start_seconds=.25), target['shots']) == ('movement', .25, 2)
