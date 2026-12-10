import base64
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import wave

import pytest

from agent_service.contracts import ServiceError
from video_workbench.animation_lab_model import VisualModel
from video_workbench import narrative_learning_media
from video_workbench.narrative_learning_engine import NarrativeLearningEngine
from video_workbench.narrative_learning_media import BilibiliNarrativeSource


PUBLIC_URL = 'https://www.bilibili.com/video/BV1XnW26mEaq/?p=1'


class Responses:
    def __init__(self, payloads):
        self.payloads = iter(payloads)
        self.messages = []

    def review(self, messages):
        self.messages.append(messages)
        return json.dumps(next(self.payloads)), {}


class Source:
    def __init__(self, result):
        self.result = result

    def acquire(self, domain, url, *, deadline_at=None):
        assert url == PUBLIC_URL
        return deepcopy(self.result)


def _speech():
    return [
        dict(id='speech-1', start_seconds=0, end_seconds=1, text='先提出问题'),
        dict(id='speech-2', start_seconds=1, end_seconds=2, text='再解释一个条件'),
    ]


def _source():
    return dict(url=PUBLIC_URL, title='科普口播', duration_seconds=2)


def _sha(image):
    return hashlib.sha256(base64.b64decode(image)).hexdigest()


def _storyboard():
    return [
        dict(id='shot-1', start_seconds=0, end_seconds=1, evidence_time=0, frame_sha256=_sha('/9j/'),
             preview_image='data:image/jpeg;base64,/9j/'),
        dict(id='shot-2', start_seconds=1, end_seconds=2, evidence_time=1, frame_sha256=_sha('/9j/AA=='),
             preview_image='data:image/jpeg;base64,/9j/AA=='),
    ]


def _analysis(prefix):
    return dict(topic='日食成因', summary='先抛出问题', sections=[
        dict(title='引入', summary='提问', first_id=prefix + '-1', last_id=prefix + '-1'),
        dict(title='解释', summary='给答案', first_id=prefix + '-2', last_id=prefix + '-2'),
    ], candidates=[dict(title='从问题起笔', technique='让观众预测，再解释原因', applicability='有可推理线索的科普',
                         evidence_ids=[prefix + '-1', prefix + '-2'])])


def test_script_evidence_is_derived_from_source_and_matches_chapters():
    source = Source(dict(source=_source(), transcript=_speech(), shots=[], transcript_kind='platform_captions'))
    engine = NarrativeLearningEngine(source, Responses([_analysis('speech')]))
    study = engine.analyze('owner', 'script', PUBLIC_URL)
    evidence = study['candidates'][0]['evidence'][1]
    assert evidence == dict(start_seconds=1, end_seconds=2, label='再解释一个条件', evidence_id='speech-2')
    assert study['sections'][1]['candidate_ids'] == ['candidate-1']
    assert study['coverage']['transcript_kind'] == 'platform_captions'


def _whole_script_answer(first='speech-1', last='speech-2'):
    return {
        'throughline': '从同一个问题开始，给出条件，再回答问题。',
        'chapters': [
            dict(id='chapter-1', purpose='确定观众要判断的对象', development='先留下一个疑问',
                 transition='需要核对成立条件', pacing='用短开场保留疑问', evidence_ids=[first]),
            dict(id='chapter-2', purpose='说明结果在什么条件下成立', development='比较已有线索',
                 transition='回到开场问题', pacing='给条件留出解释时间', evidence_ids=[last]),
        ],
        'setup_payoffs': [dict(setup_chapter_id='chapter-1', payoff_chapter_id='chapter-2',
                               setup='先留下疑问', payoff='用成立条件回答',
                               setup_evidence_id=first, payoff_evidence_id=last)],
        'reuse': [dict(principle='同一问题贯穿解释', how_to_apply='先给观察，再补判断所需条件',
                       limitations='适合可以逐步验证的疑问', chapter_ids=['chapter-1', 'chapter-2'])],
    }


def _whole_script_study(split=1, end=2):
    return dict(source=dict(_source(), duration_seconds=end), chapters=[
        dict(title='引入', start_seconds=0, end_seconds=split),
        dict(title='解释', start_seconds=split, end_seconds=end),
    ])


def test_whole_script_uses_effective_transcript_and_pins_evidence_times():
    transcript = dict(revision=2, segments=_speech())
    transcript['segments'][1]['text'] = '转写修订后的解释'
    model = Responses([_whole_script_answer()])
    result = NarrativeLearningEngine(None, model).analyze_whole_script(_whole_script_study(), transcript)
    assert result['schema_version'] == 'video.whole-script-study.v1'
    assert result['chapters'][1]['evidence'] == [dict(id='speech-2', start_seconds=1, end_seconds=2)]
    assert result['setup_payoffs'][0]['payoff_evidence'] == result['chapters'][1]['evidence'][0]
    assert result['reuse'][0]['chapter_ids'] == ['chapter-1', 'chapter-2']
    data = json.loads(model.messages[0][1]['content'][0]['text'])
    assert data['speech'][1]['text'] == '转写修订后的解释'
    assert [row['chapter_id'] for row in data['speech']] == ['chapter-1', 'chapter-2']


@pytest.mark.parametrize('location', ['chapter', 'payoff', 'reuse'])
def test_whole_script_rejects_wrong_chapter_evidence_and_unknown_chapter(location):
    answer = _whole_script_answer()
    if location == 'chapter':
        answer['chapters'][0]['evidence_ids'] = ['speech-2']
    elif location == 'payoff':
        answer['setup_payoffs'][0]['setup_evidence_id'] = 'speech-2'
    else:
        answer['reuse'][0]['chapter_ids'] = ['chapter-1', 'chapter-3']
    model = Responses([answer])
    with pytest.raises(ServiceError, match='narrative_(whole_script_result|model_evidence)_invalid'):
        NarrativeLearningEngine(None, model).analyze_whole_script(_whole_script_study(), _speech())


def test_whole_script_preserves_chapter_boundary_evidence_across_summary_chunks():
    speech = [dict(id=f'speech-{index + 1}', start_seconds=index, end_seconds=index + 1, text='资料' * 1750)
              for index in range(6)]
    model = Responses([
        dict(summary='前段', observations=[dict(id='speech-1', summary='提出疑问')]),
        dict(summary='后段', observations=[dict(id='speech-5', summary='回收疑问')]),
        _whole_script_answer(first='speech-2', last='speech-6'),
    ])
    result = NarrativeLearningEngine(None, model).analyze_whole_script(_whole_script_study(2, 6), speech)
    assert [(row['start_seconds'], row['end_seconds']) for row in result['chapters']] == [(0, 2), (2, 6)]
    final_data = json.loads(model.messages[-1][1]['content'][0]['text'])
    assert len(final_data['chunk_summaries']) == 2
    assert [(row['id'], row['chapter_id']) for row in final_data['speech']] == [
        ('speech-1', 'chapter-1'), ('speech-2', 'chapter-1'), ('speech-3', 'chapter-2'),
        ('speech-5', 'chapter-2'), ('speech-6', 'chapter-2'),
    ]
    assert all(len(row['text']) <= 180 for row in final_data['speech'])


def test_whole_script_stops_before_starting_a_model_request():
    model = Responses([])
    with pytest.raises(ServiceError, match='narrative_learning_cancelled'):
        NarrativeLearningEngine(None, model).analyze_whole_script(_whole_script_study(), _speech(),
                                                                  stopping=lambda: True)
    assert model.messages == []


def test_only_narrative_learning_uses_the_longer_model_timeout(monkeypatch):
    monkeypatch.setenv('LLM_SERVICE_TOKEN', 'local-test-token-0000')
    monkeypatch.delenv('LLM_SERVICE_TOKEN_FILE', raising=False)
    monkeypatch.setenv('LLM_BASE_URL', 'https://llm.invalid')
    monkeypatch.setenv('LLM_MODEL', 'test-model')
    monkeypatch.delenv('NARRATIVE_ASR_MODEL_DIR', raising=False)
    engine = NarrativeLearningEngine.from_env(None)
    model = VisualModel.from_env()
    try:
        assert engine.model.client.timeout.read == 120
        assert model.client.timeout.read == 60
    finally:
        engine.close()
        model.close()


def test_storyboard_grounding_sends_both_actual_frames():
    source = Source(dict(source=_source(), transcript=[], shots=_storyboard()))
    messages = Responses([dict(shots=[dict(id='shot-1', description='月亮'),
                                     dict(id='shot-2', description='地球')]), _analysis('shot')])
    engine = NarrativeLearningEngine(source, messages)
    study = engine.analyze('owner', 'storyboard', PUBLIC_URL)
    actual = [part['image_url']['url'] for part in messages.messages[0][1]['content'] if part['type'] == 'image_url']
    assert actual == [row['preview_image'] for row in _storyboard()]
    assert study['candidates'][0]['evidence'][-1]['start_seconds'] == 1
    assert study['coverage']['storyboard_analysis_version'] == 2


def _board_samples():
    return [
        dict(row, id=f'sample-{index + 1}', evidence_time=index + .25)
        for index, row in enumerate(_storyboard())
    ]


def test_sparse_storyboard_uses_observations_without_creating_new_cuts():
    shots = [dict(_storyboard()[0], end_seconds=2)]
    samples = _board_samples()
    source = Source(dict(source=_source(), transcript=[], shots=shots, visual_samples=samples))
    model = Responses([
        dict(frames=[dict(id='sample-1', description='先看完整机舱', onscreen_text='登机顺序'),
                     dict(id='sample-2', description='固定机舱的一角逐层点亮', onscreen_text='')]),
        dict(shots=[dict(id='shot-1', description='机舱总览')]),
        _analysis('sample'),
    ])
    study = NarrativeLearningEngine(source, model).analyze('owner', 'storyboard', PUBLIC_URL)
    assert study['coverage']['frame_scope'] == 'cut_start_frames_and_visual_samples'
    assert study['coverage']['storyboard_analysis_version'] == 2
    assert study['coverage']['supplemental_vision_frames'] == 2
    assert [row['id'] for row in study['shots']] == ['shot-1']
    assert study['visual_evidence'][0]['onscreen_text'] == '登机顺序'
    assert study['visual_evidence'][0]['preview_image'] == samples[0]['preview_image']
    candidate, = study['candidates']
    assert candidate['evidence_kind'] == 'storyboard_visual_sample'
    assert [row['evidence_time'] for row in candidate['evidence']] == [.25, 1.25]
    assert candidate['evidence'][0]['frame_sha256'] == samples[0]['frame_sha256']
    sent = json.loads(model.messages[-1][1]['content'][0]['text'])
    assert sent['detected_cuts'] == []
    assert all('preview_image' not in row for row in sent['evidence'])


def test_identical_samples_do_not_support_a_visual_change_candidate():
    shots = [dict(_storyboard()[0], end_seconds=2)]
    samples = _board_samples()
    samples[1].update(preview_image=samples[0]['preview_image'], frame_sha256=samples[0]['frame_sha256'])
    source = Source(dict(source=_source(), transcript=[], shots=shots, visual_samples=samples))
    model = Responses([
        dict(frames=[dict(id='sample-1', description='同一画面'), dict(id='sample-2', description='同一画面')]),
        dict(shots=[dict(id='shot-1', description='固定画面')]),
        _analysis('sample'),
    ])
    study = NarrativeLearningEngine(source, model).analyze('owner', 'storyboard', PUBLIC_URL)
    assert study['candidates'] == []
    assert len(study['chapters']) == 2


@pytest.mark.parametrize('measured_shots', [False, True])
def test_storyboard_validation_uses_samples_when_detected_shots_are_insufficient(measured_shots):
    shots = _storyboard() if measured_shots else [dict(_storyboard()[0], end_seconds=2)]
    samples = _board_samples()
    first, last = ('shot-1', 'shot-2') if measured_shots else ('sample-1', 'sample-2')
    target = dict(source={'url': 'another', 'title': '异题材'}, topic='潮汐', shots=shots, transcript=[],
                  visual_evidence=samples, coverage={'frame_scope': 'cut_start_frames_and_visual_samples'})
    model = Responses([
        dict(goal='明确解释', selection_reason='异题材可对照', first_id=first, last_id=last),
        dict(suitable=True, factor='order', goal='哪版更清楚？', selection_reason='画面各有不同明暗',
             evidence_ids=[first, last], shots=[
                 dict(id=first, description='深色背景'), dict(id=last, description='浅色背景')]),
        dict(factor='order', shots=[dict(source_shot_id=last), dict(source_shot_id=first)],
             changes=[dict(location=first, summary='改变揭示时点')]),
    ])
    result = NarrativeLearningEngine(None, model).validate_case(
        'owner', 'storyboard', dict(topic='日食'), dict(title='从总览推进局部'), target)
    assert [row['id'] for row in result['original']['shots']] == [first, last]
    assert result['revised']['shots'][0]['source_shot_id'] == last
    planned = json.loads(model.messages[0][1]['content'][0]['text'])
    if measured_shots:
        assert 'evidence_scope' not in result['original']
        assert 'visual_evidence' not in planned['target']
    else:
        assert result['original']['evidence_scope'] == result['revised']['evidence_scope'] == 'sampled_target_visual_sequence'
        assert all('preview_image' not in row for row in planned['target']['visual_evidence'])


def test_reject_model_hallucinated_evidence():
    answer = _analysis('speech')
    answer['candidates'][0]['evidence_ids'] = ['speech-3']
    source = Source(dict(source=_source(), transcript=_speech(), shots=[]))
    engine = NarrativeLearningEngine(source, Responses([answer]))
    with pytest.raises(ServiceError, match='narrative_model_evidence_invalid'):
        engine.analyze('owner', 'script', PUBLIC_URL)


def test_build_storyboard_ab_from_learned_script():
    source = dict(source=_source(), topic='日食', shots=[], transcript=_speech())
    target = dict(source={'url': 'another', 'title': '潮汐'}, topic='潮汐', shots=[], transcript=_speech())
    candidate = dict(title='从问题起笔')
    model = Responses([
        dict(goal='明确解释', selection_reason='新科普选题', first_id='speech-1', last_id='speech-2'),
        dict(suitable=True, factor='order', goal='哪版更容易先看到浅色区域？', selection_reason='画面各有不同明暗',
             evidence_ids=['baseline-1', 'baseline-2'], shots=[
                 dict(id='baseline-1', description='深色背景'), dict(id='baseline-2', description='浅色背景')]),
        dict(factor='order', shots=[dict(source_shot_id='baseline-2'), dict(source_shot_id='baseline-1')],
             changes=[dict(location='baseline-1', summary='改变揭示时点')]),
    ])
    class Stills:
        def illustrate_storyboard(self, source, shots, *, deadline_at):
            for shot, observed in zip(shots, _storyboard(), strict=True):
                shot.update(preview_image=observed['preview_image'], frame_sha256=observed['frame_sha256'])

    result = NarrativeLearningEngine(Stills(), model).validate_case('owner', 'storyboard', source, candidate, target)
    assert result['original']['evidence_scope'] == 'drafted_from_target_transcript'
    assert result['original']['shots'][1]['end_seconds'] == 2
    assert result['revised']['shots'][0]['source_shot_id'] == 'baseline-2'
    assert result['revised']['shots'][0]['preview_image'] == result['original']['shots'][1]['preview_image']
    assert result['goal'] == '哪版更容易先看到浅色区域？'
    assert result['selection_reason'] == '画面各有不同明暗'
    assert result['original']['shots'][0]['description'] == '深色背景'
    assert result['review'] is None
    assert len(model.messages) == 3


def test_script_validation_displays_actual_excerpt_and_authored_revision():
    target = dict(source={'url': 'another', 'title': '潮汐'}, topic='潮汐', shots=[], transcript=_speech())
    model = Responses([
        dict(goal='明确解释', selection_reason='异题材', first_id='speech-1', last_id='speech-2'),
        dict(paragraphs=['把问题交给观众。', '再给出条件。'],
             changes=[dict(location='speech-1', summary='把问题放在第一句')]),
        dict(summary='对照', items=[dict(location='speech-2', kind='fidelity', comment='关键条件保留')]),
    ])
    result = NarrativeLearningEngine(None, model, review_calibrated=True).validate_case(
        'owner', 'script', dict(topic='日食'), dict(title='从问题起笔'), target)
    assert result['original']['text'] == '先提出问题\n\n再解释一个条件'
    assert result['revised']['text'] == '把问题交给观众。\n\n再给出条件。'
    assert result['review']['items'][0]['location'] == 'speech-2'


def test_script_can_validate_distant_setup_and_payoff_as_one_use():
    speech = [dict(id=f'line-{i}', start_seconds=i, end_seconds=i+1, text=f'原文 {i}') for i in range(80)]
    target = dict(source={'title':'潮汐'}, topic='潮汐', transcript=speech)
    model = Responses([
        dict(goal='整片铺垫', selection_reason='开场与结尾有照应', passages=[
            dict(first_id='line-0', last_id='line-1'), dict(first_id='line-78', last_id='line-79')]),
        dict(passages=[dict(first_id='line-0', text='先看水位刻度。'), dict(first_id='line-78', text='回到开头的刻度。')],
             changes=[dict(location='line-78', summary='结尾回扣水位变化')]),
    ])
    result = NarrativeLearningEngine(None, model).validate_case(
        'owner', 'script', dict(topic='日食'), dict(title='伏笔', goal='前后呼应'), target)
    assert result['goal'] == '前后呼应'
    assert [p['start_seconds'] for p in result['original']['passages']] == [0, 78]
    assert [p['end_seconds'] for p in result['revised']['passages']] == [2, 80]
    assert '原文 45' not in result['original']['text']


def test_caption_rows_use_original_cue_times_and_protect_track_origin():
    class Bilibili:
        max_fetch_bytes = 1024 * 1024

        def _bilibili(self, url, budget, *, include_tracks):
            assert include_tracks
            return dict(source_url=url, source_id='bilibili:BV1XnW26mEaq:p1', title='标题',
                        duration_seconds=2, source_snapshot_sha256='a' * 64), 'video', {}, 1, []

        def _json(self, url, budget):
            if 'api.bilibili.com' in url:
                return dict(data=dict(subtitle=dict(subtitles=[
                    dict(lan='zh-CN', subtitle_url='https://invalid.test/ignore'),
                    dict(lan='ai-zh', subtitle_url='//i0.hdslb.com/metadata.caption'),
                ])))
            assert url == 'https://i0.hdslb.com/metadata.caption'
            return dict(body=[{'from': .2, 'to': 1.3, 'content': '实际字幕'}])

    result = BilibiliNarrativeSource(Bilibili()).acquire('script', PUBLIC_URL)
    assert result['source']['request_url'] == PUBLIC_URL
    assert result['transcript_kind'] == 'platform_auto_captions'
    assert result['transcript'][0]['start_seconds'] == .2
    assert result['transcript'][0]['text'] == '实际字幕'


@pytest.mark.parametrize(('primary', 'backups'), [('baseUrl', 'backupUrl'), ('base_url', 'backup_url')])
def test_script_uses_safe_audio_backup_when_primary_uses_unsupported_port(tmp_path, monkeypatch, primary, backups):
    class Bilibili:
        root = tmp_path
        max_fetch_bytes = 1024 * 1024
        transport = object()
        ffmpeg = 'ffmpeg'

        def _bilibili(self, url, budget, *, include_tracks):
            audio = [{primary: 'https://cdn.bilivideo.com:8082/primary.m4a', backups: [
                'https://bilivideo.com.invalid/audio.m4a', 'https://cdn.bilivideo.com:8082/backup.m4a',
                '//cdn.bilivideo.com/backup.m4a',
            ]}]
            descriptor = dict(_source(), source_url=url, source_id='bilibili:BV1XnW26mEaq:p1',
                              source_snapshot_sha256='a' * 64)
            return descriptor, 'video', {}, 1, audio

        def _json(self, url, budget):
            return {}

        def _demuxer_options(self, proxy):
            return []

        def _run(self, command, budget, proxy):
            with wave.open(command[-1], 'wb') as output:
                output.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                output.writeframes(b'\0' * 64000)

    @contextmanager
    def open_track(transport, url, budget, headers):
        assert url == 'https://cdn.bilivideo.com/backup.m4a'
        yield SimpleNamespace(url='http://127.0.0.1:1/media')

    def transcribe(wav_path, *, deadline_at):
        assert Path(wav_path).is_file()
        return _speech()

    monkeypatch.setattr(narrative_learning_media, '_RangeProxy', open_track)
    result = BilibiliNarrativeSource(Bilibili(), SimpleNamespace(transcribe=transcribe)).acquire('script', PUBLIC_URL)
    assert result['transcript_kind'] == 'automatic_speech_recognition'
    assert [row['text'] for row in result['transcript']] == ['先提出问题', '再解释一个条件']


def test_tutorial_distinguishes_explanation_demonstration_and_uncertainty():
    answer = _analysis('speech')
    answer['tutorial'] = True
    answer['sections'][0].update(explanation_ids=['speech-1'], demonstration_request_ids=['speech-1'])
    answer['sections'][1].update(explanation_ids=['speech-2'], demonstration_request_ids=[])

    class Tutorial(Source):
        def observe_tutorial(self, source, cues, *, deadline_at=None):
            assert [row['id'] for row in cues] == ['speech-1']
            return [dict(id='frame-1', speech_ids=['speech-1'], frame_sha256='c' * 64,
                         evidence_time=.45, preview_image='data:image/jpeg;base64,/9j/')]

    engine = NarrativeLearningEngine(Tutorial(dict(source=_source(), transcript=_speech(), shots=[])),
        Responses([answer, dict(demonstrations=[
            dict(frame_id='frame-1', speech_id='speech-1', description='操作结果出现在屏幕中')])]))
    study = engine.analyze('owner', 'script', PUBLIC_URL)
    first, second = study['sections']
    assert first['explanation_ranges'] == [dict(start_seconds=0, end_seconds=1, evidence_id='speech-1')]
    assert first['demonstration_status'] == 'sampled_evidence'
    assert first['demonstration_ranges'][0]['evidence_time'] == .45
    assert second['demonstration_status'] == 'none_indicated'
    assert study['coverage']['supplemental_vision_frames'] == 1



def test_storyboard_declines_if_the_actual_images_do_not_show_the_technique():
    target = dict(source={'url': 'another', 'title': '潮汐'}, topic='潮汐', shots=_storyboard(), transcript=[])
    model = Responses([
        dict(goal='显示新标注和数据', selection_reason='计划增加标注', first_id='shot-1', last_id='shot-2'),
        dict(suitable=False, reason='两张图都没有规模数字'),
    ])
    engine = NarrativeLearningEngine(None, model)
    with pytest.raises(ServiceError, match='narrative_validation_technique_not_visible') as error:
        engine.validate_case('owner', 'storyboard', dict(topic='日食'), dict(title='展示规模数字'), target)
    assert error.value.selection_reason == '两张图都没有规模数字'
    assert len(model.messages) == 2
    assert sum(part['type'] == 'image_url' for part in model.messages[-1][1]['content']) == 2


def test_grounding_layout_choice_on_a_new_subject_keeps_source_examples_out_of_the_target_evidence():
    candidate = dict(title='按任务选择版式', technique='用网格对比符号，在并列表里逐项对比端子。',
                     evidence=[dict(evidence_id='sample-10', description='六个管脚符号。')])
    # The two studies can independently assign the same sample IDs to unrelated images.
    shots = [dict(row, id=f'sample-{index}') for index, row in enumerate(_storyboard(), 10)]
    reason = 'sample-10、sample-11 已有登机队列与计时的对照。改变顺序或时长无法单独改变它们的版式。'
    model = Responses([dict(suitable=False, reason=reason)])
    with pytest.raises(ServiceError, match='narrative_validation_technique_not_visible') as error:
        NarrativeLearningEngine(None, model)._ground_storyboard(candidate, shots, None)
    assert error.value.selection_reason == reason
    _, message = model.messages[0]
    data = json.loads(message['content'][0]['text'])
    assert data['reference_candidate'] == candidate
    assert data['stipulated_use_goal'] is None
    assert data['target_frames'] == [dict(id=row['id'], source_time=row['evidence_time']) for row in shots]
    assert [part['image_url']['url'] for part in message['content'] if part['type'] == 'image_url'] == [
        row['preview_image'] for row in shots]


def test_storyboard_rejects_altered_image_before_visual_model_call():
    shots = _storyboard()
    shots[1]['frame_sha256'] = shots[0]['frame_sha256']
    model = Responses([])
    with pytest.raises(ServiceError, match='narrative_validation_frame_unverified'):
        NarrativeLearningEngine(None, model)._ground_storyboard({}, shots, None)
    assert not model.messages



def test_storyboard_samples_two_independent_moments_inside_one_asr_cue():
    transcript = [dict(id='speech-1', start_seconds=20, end_seconds=36, text='一段解说')]
    baseline = NarrativeLearningEngine._storyboard_from_script(transcript)
    assert [item['evidence_time'] for item in baseline] == [24, 32]
    assert [item['end_seconds'] for item in baseline] == [8, 16]
    assert [item['evidence_ids'] for item in baseline] == [['speech-1'], ['speech-1']]
