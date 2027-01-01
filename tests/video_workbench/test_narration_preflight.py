"""Writing-stage checks must agree with the speech queue's input contract."""
from copy import deepcopy

import pytest

from video_workbench import candidate_recording as rec, gpu_speech


def gpu_state(**overrides):
    return dict(model=gpu_speech.MODEL, voice='Serena', speed=1.0, **overrides)


def line(key, text, **rules):
    return dict(segment_id=key, narration=text, pronunciation=rules)


@pytest.mark.parametrize('state', [None, {}, {'model': 'kokoro-rk3588'}])
def test_preflight_ignores_non_gpu_projects(state):
    assert rec.narration_preflight(state, dict(segments=[line('one', '甲'*161)])) is None


def test_device_only_adds_speech_limits_and_reports_actual_errors_in_scope():
    common = rec.writing_guidance(dict(model='kokoro-rk3588'))
    assert rec.writing_guidance(gpu_state()) == common + '\n' + rec.GPU_INPUT_LIMITS
    assert not any(term in rec.GPU_INPUT_LIMITS for term in
                   ('留给画面', '时间间隔', '事件', '资料', '日期', '精简', '建议', '剧本', '出处'))
    text = '1961年4月发生了猪湾事件。次年10月爆发了古巴导弹危机。'
    notes = ['保持原有先后关系。']
    before = notes.copy()
    for length in (160, 161, 240, 2000):
        rows = [line(f's{i}', text.ljust(length, '甲')) for i in range(24)]
        check = rec.narration_preflight(gpu_state(), dict(segments=rows))
        assert check['status'] == ('ready' if length <= 240 else 'blocked')
        feedback = rec.revision_notes(notes, check)
        if length <= 240:
            assert feedback == notes == before
            continue
        assert feedback[:-1] == notes == before
        guidance = feedback[-1]
        assert guidance.startswith(rec.GPU_INPUT_LIMITS)
        assert len(guidance) <= 600
        assert '第24段2000字' in guidance
        assert rec.revision_notes(notes, check, 'unrelated') == notes
        scoped = rec.revision_notes(notes, check, 's1')[-1]
        assert '第2段2000字' in scoped and '第24段' not in scoped


def test_preflight_uses_expanded_spoken_text_and_checks_every_segment(monkeypatch):
    monkeypatch.setattr(gpu_speech, 'exchange', lambda **kw: pytest.fail('speech request'))
    state = gpu_state(status='writing', units=[], calls=0, alignment_calls=0, revision=2)
    narration = dict(segments=[
        line('exact', '  ' + '字'*157 + ' '),
        line('expanded', '字'*155 + '638次', **{'638次': '六百三十八次'}),
        line('shortened', '字'*159 + '缩写', 缩='伸长', 缩写='词', 词='不应重复替换'),
        line('long', '字'*213),
        line('last', '好。'),
        line('limit', '文'*240),
        line('expanded_over', '文'*235+'638次', **{'638次': '六百三十八次'}),
    ])
    before = deepcopy((state, narration))
    result = rec.narration_preflight(state, narration)
    assert result == dict(model=gpu_speech.MODEL, limit=240, warning_threshold=160, status='blocked', segments=[
        dict(segment_id='exact', spoken_length=160, error=None, warning=None),
        dict(segment_id='expanded', spoken_length=161, error=None, warning='candidate_gpu_text_long'),
        dict(segment_id='shortened', spoken_length=160, error=None, warning=None),
        dict(segment_id='long', spoken_length=213, error=None, warning='candidate_gpu_text_long'),
        dict(segment_id='last', spoken_length=2, error=None, warning=None),
        dict(segment_id='limit', spoken_length=240, error=None, warning='candidate_gpu_text_long'),
        dict(segment_id='expanded_over', spoken_length=241, error='candidate_gpu_text_too_long', warning=None),
    ])
    assert (state, narration) == before
    assert rec.narration_preflight(state, dict(segments=narration['segments'][:-1]))['status'] == 'ready'


def test_unusable_lines_and_retained_delivery_do_not_mask_later_results():
    state = gpu_state(units=[dict(segment_id='edited', voice='Dylan', instruction='invalid<|')])
    narration = dict(segments=[
        line('spaces', ' '), line('escaped', '甲\n乙'), line('rule', '符号', 符号='<|'),
        line('edited', '一段。'), line('ok', '读完。')
    ])
    result = rec.narration_preflight(state, narration)
    assert result['status'] == 'blocked'
    assert [(s['spoken_length'], s['error']) for s in result['segments']] == [
        (None, 'speech_invalid_input'), (3, 'candidate_gpu_text_invalid'), (2, 'candidate_gpu_text_invalid'),
        (3, 'candidate_gpu_instruction_invalid'), (3, None)]
