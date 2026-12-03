from copy import deepcopy
import hashlib
import json

import pytest

from agent_service.contracts import ServiceError
from video_workbench.narrative_learning_engine import NarrativeLearningEngine


URL = 'https://www.bilibili.com/video/BV1XnW26mEaq/?p=1'


class Samples:
    def __init__(self, frames):
        self.frames = frames

    def acquire(self, domain, url, *, deadline_at=None):
        assert domain == 'script'
        return dict(source=dict(url=url, title='寻找铃铛', duration_seconds=4), shots=deepcopy(self.frames),
                    transcript=[], transcript_kind=None)


class Responses:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.messages = []

    def review(self, messages):
        self.messages.append(messages)
        return json.dumps(next(self.replies)), {}


def _frames():
    first = dict(id='visual-1', start_seconds=0, end_seconds=2, evidence_time=.7,
                 preview_image='data:image/jpeg;base64,/9j/',
                 frame_sha256=hashlib.sha256(b'\xff\xd8\xff').hexdigest())
    last = dict(id='visual-2', start_seconds=2, end_seconds=4, evidence_time=3.8,
                preview_image='data:image/jpeg;base64,/9j/AA==',
                frame_sha256=hashlib.sha256(b'\xff\xd8\xff\x00').hexdigest())
    return [first, last]


def test_visual_script_promotes_time_bound_story_evidence_without_inventing_transcript():
    frames = _frames()
    model = Responses(
        dict(frames=[
            dict(id='visual-1', description='女孩挂起空线圈', onscreen_text='铃响就回家'),
            dict(id='visual-2', description='女孩把铃铛重新挂在线圈上', onscreen_text=''),
        ]),
        dict(topic='寻找铃铛', summary='找回铃铛兑现开场约定', tutorial=True, sections=[
            dict(title='约定', summary='画内文字立下约定', first_id='visual-1', last_id='visual-1'),
            dict(title='兑现', summary='女孩重新挂上铃铛', first_id='visual-2', last_id='visual-2'),
        ], candidates=[dict(title='用道具兑现承诺', technique='先展示缺失，结束时让道具回到原处',
                            applicability='动作推动的短片', evidence_ids=['visual-2', 'visual-1'])]),
    )
    study = NarrativeLearningEngine(Samples(frames), model).analyze('owner', 'script', URL)

    assert study['transcript'] == study['shots'] == []
    assert study['tutorial'] is False
    assert study['coverage'] == dict(frame_scope='script_visual_samples', transcript_kind=None, evidence_count=2,
                                     supplemental_vision_frames=0, human_verified=False)
    assert study['visual_evidence'][0]['onscreen_text'] == '铃响就回家'
    assert all('preview_image' not in row for row in study['visual_evidence'])
    candidate = study['candidates'][0]
    assert candidate['evidence_kind'] == 'visual_sample'
    assert [item['evidence_id'] for item in candidate['evidence']] == ['visual-1', 'visual-2']
    assert [item['evidence_time'] for item in candidate['evidence']] == [.7, 3.8]
    assert candidate['evidence'][1]['frame_sha256'] == frames[1]['frame_sha256']
    assert study['chapters'][-1]['end_seconds'] == 4
    sent_images = [part['image_url']['url'] for part in model.messages[0][1]['content'] if part['type'] == 'image_url']
    assert sent_images == [frame['preview_image'] for frame in frames]
    assert 'Do not infer or invent dialogue' in model.messages[1][0]['content']
    assert '铃响就回家' in model.messages[1][1]['content'][0]['text']


def test_visual_script_rejects_unverified_images_before_asking_the_model():
    frames = _frames()
    frames[1]['frame_sha256'] = 'a' * 64
    model = Responses()

    with pytest.raises(ServiceError, match='narrative_script_visual_evidence_invalid'):
        NarrativeLearningEngine(Samples(frames), model).analyze('owner', 'script', URL)
    assert not model.messages


@pytest.mark.parametrize('domain', ['script', 'storyboard'])
def test_visual_only_study_is_not_used_as_a_validation_baseline(domain):
    model = Responses(dict(target_id='existing', reason='原始证据可用于对照'))
    source = dict(source=dict(url='source'), topic='源题材')
    visual = dict(source=dict(url='visual', title='无字幕短片'), topic='视觉题材',
                  coverage=dict(frame_scope='script_visual_samples'))
    existing = dict(source=dict(url='existing', title='旧记录'), topic='其他题材')
    engine = NarrativeLearningEngine(None, model)
    selection = engine.select_target('owner', domain, source, dict(title='线索'), [
        dict(id='visual', study=visual), dict(id='existing', study=existing),
    ])
    assert selection['target_id'] == 'existing'
    data = json.loads(model.messages[0][1]['content'][0]['text'])
    assert [row['id'] for row in data['targets']] == ['existing']
