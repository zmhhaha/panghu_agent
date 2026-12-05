import json
import time

from video_workbench.sound_learning_engine import SoundLearningEngine


class Media:
    def __init__(self, windows):
        self.windows = windows
        self.calls = []
        self.settings = []

    def collect(self, source_url, targets, **settings):
        self.calls.append((source_url, targets))
        self.settings.append(settings)
        return {'title': '原片', 'windows': self.windows}


class Model:
    def __init__(self, answers):
        self.answers = iter(answers)
        self.requests = []

    def review(self, messages):
        self.requests.append(messages)
        return json.dumps(next(self.answers)), {}


def test_multiple_targets_share_source_and_keep_independent_outcomes(tmp_path):
    spectrum = tmp_path / 'preview.png'
    spectrum.write_bytes(b'\x89PNG\r\n\x1a\n')
    media = Media([dict(start_seconds=20, end_seconds=28, filename='source-01.m4a',
                        measurements={'peak_dbfs': -10}, spectrogram_path=spectrum)])
    model = Model([dict(summary='配乐实测变化待回听。', candidates=[
        dict(title='先铺陈再进入主节奏', description='回听第二层节奏的进入。', window_id='w1')])])
    targets = ['narration', 'music', 'sound_effects']

    report = SoundLearningEngine(media, model).study('https://www.bilibili.com/video/BV1xx', targets,
                                                     evidence_dir=tmp_path, deadline_at=time.time() + 30)

    assert media.calls == [('https://www.bilibili.com/video/BV1xx', targets)]
    assert 'sample_seconds' not in media.settings[0]
    assert len(model.requests) == 1
    assert report['results']['narration']['state'] == 'insufficient_evidence'
    assert report['results']['sound_effects']['state'] == 'insufficient_evidence'
    music = report['results']['music']
    assert music['state'] == 'completed'
    assert music['evidence'][0]['filename'] == 'source-01.m4a'
    assert music['candidates'][0]['start_seconds'] == 20
    assert 'spectrogram_path' in model.requests[0][1]['content'][2]['text']


def test_selected_minute_reaches_collector_and_model_with_actual_timing(tmp_path):
    window = dict(start_seconds=20, end_seconds=80, filename='source-01.m4a',
                  measurements={'peak_dbfs': -10},
                  speech=[{'start_seconds': 78, 'end_seconds': 80, 'text': '片段末尾的旁白'}])
    media = Media([window])
    model = Model([dict(summary='观察', candidates=[
        dict(title='末尾留白', description='回看片段的后半段。', window_id='w1')])])
    report = SoundLearningEngine(media, model).study('https://www.bilibili.com/video/BV1xx', ['narration'],
                                                     evidence_dir=tmp_path, deadline_at=None, sample_seconds=60)
    assert media.settings[0]['sample_seconds'] == 60
    assert report['results']['narration']['evidence'][0]['end_seconds'] == 80
    context = json.loads(model.requests[0][1]['content'][1]['text'])
    assert (context['start_seconds'], context['end_seconds']) == (20, 80)
    assert context['speech'][0]['start_seconds'] == 78
    assert 'approximate source-time subrange' in model.requests[0][0]['content']


def test_invalid_model_citation_leaves_other_target_usable(tmp_path):
    spectrum = tmp_path / 'preview.png'
    spectrum.write_bytes(b'\x89PNG\r\n\x1a\n')
    media = Media([dict(start_seconds=0, end_seconds=10, filename='source-01.m4a',
                        measurements={'peak_dbfs': -10}, spectrogram_path=spectrum,
                        speech=[{'start_seconds': 0, 'end_seconds': 4, 'text': '示例'}])])
    model = Model([
        dict(summary='越界', candidates=[dict(title='示例', description='示例', window_id='w99')]),
        dict(summary='采样只有口播。', candidates=[]),
    ])

    report = SoundLearningEngine(media, model).study('https://www.bilibili.com/video/BV1xx',
        ['narration', 'music'], evidence_dir=tmp_path, deadline_at=time.time() + 30)

    assert list(report['results']) == ['narration', 'music']
    assert report['results']['narration']['state'] == 'failed'
    assert report['results']['music']['state'] == 'insufficient_evidence'
    assert report['results']['narration']['evidence'][0]['end_seconds'] == 10


def test_effects_require_distinct_frames_and_a_measured_event(tmp_path):
    before, after = tmp_path / 'before.jpg', tmp_path / 'after.jpg'
    before.write_bytes(b'\xff\xd8\xff before')
    after.write_bytes(b'\xff\xd8\xff after')
    window = dict(start_seconds=10, end_seconds=18, filename='source-01.m4a',
                  visual_filename='source-01.mp4',
                  measurements={'peak_dbfs': -10, 'level_changes': [{'at_seconds': 13, 'delta_db': 14}]},
                  frames=[{'at_seconds': 12.7, 'path': before, 'sha256': 'before'},
                          {'at_seconds': 13.2, 'path': after, 'sha256': 'before'}])
    model = Model([dict(summary='对照动作与声音的进入。', candidates=[
        dict(title='动作完成时提示', description='回看动作和声音事件的相对时间。', window_id='w1')])])
    engine = SoundLearningEngine(Media([window]), model)

    result = engine.study('https://www.bilibili.com/video/BV1xx', ['sound_effects'],
                          evidence_dir=tmp_path, deadline_at=time.time() + 30)['results']['sound_effects']
    assert result['state'] == 'insufficient_evidence'
    assert not model.requests

    window['frames'][1]['sha256'] = 'after'
    result = engine.study('https://www.bilibili.com/video/BV1xx', ['sound_effects'],
                          evidence_dir=tmp_path, deadline_at=time.time() + 30)['results']['sound_effects']
    assert result['state'] == 'completed'
    assert result['evidence'][0]['filename'] == 'source-01.mp4'
    assert len([part for part in model.requests[0][1]['content'] if part['type'] == 'image_url']) == 2
