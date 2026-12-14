import json
import wave

import pytest

from agent_service.contracts import digest
from video_workbench import preproduction_trials as trials


@pytest.fixture
def sample(tmp_path, monkeypatch):
    monkeypatch.setattr(trials, '_probe', lambda _: 24)
    (tmp_path / 'render.py').write_text("import skia\nraise AssertionError('private code')\n")
    (tmp_path / 'film.mp4').write_bytes(b'candidate')
    (tmp_path / 'seg1').mkdir()
    for path in (tmp_path / 'original.wav', tmp_path / 'seg1/audio.wav'):
        with wave.open(str(path), 'wb') as audio:
            audio.setparams((1, 2, 8000, 0, 'NONE', 'none'))
            audio.writeframes(bytes(16000))
    shot = dict(shot_id='shot', segment_id='seg1')
    narration = dict(text='private words')
    timeline = dict(narration_sha256=digest(narration), segments=[dict(segment_id='seg1', duration_seconds=1,
        recording_sha256=trials._sha(tmp_path / 'seg1/audio.wav'))])
    board = dict(shots=[shot], timeline_sha256=digest(timeline))
    plan = dict(fps=24, frames=24, duration_seconds=1, shots=[dict(shot, start_frame=0, end_frame=24)],
                storyboard_sha256=digest(board))
    for key, data in dict(narration=narration, timeline=timeline, storyboard=board, technical=plan).items():
        (tmp_path / (key + '.json')).write_text(json.dumps(data))
    return tmp_path


def inspect(folder):
    return trials.inspect_candidate(folder, group='fixture', topic='fixture')


def test_fingerprints_not_text_or_file_paths_and_never_execute_source(sample):
    row = inspect(sample)
    assert row['status'] == 'awaiting_approval' and not row['learning_authorized']
    assert row['imported_libraries'] == ['skia']
    assert 'private' not in json.dumps(row) and sample.name not in json.dumps(row)
    assert row['candidate_sha256'] == digest(row['evidence'])
    (sample / 'render.py').write_text('import skia')
    assert inspect(sample)['candidate_sha256'] != row['candidate_sha256']


@pytest.mark.parametrize('part', ['narration.json', 'storyboard.json', 'seg1/audio.wav', 'original.wav'])
def test_unrelated_inputs_rejected(sample, part):
    file = sample / part
    if part.endswith('.json'):
        file.write_text('{}')
    else:
        file.write_bytes(file.read_bytes()[:-1] + b'X')
    with pytest.raises(ValueError, match='mismatch'):
        inspect(sample)


def test_incomplete_shot_and_unsafe_recording_paths_rejected(sample):
    plan = sample / 'technical.json'
    doc = json.loads(plan.read_bytes())
    doc['shots'][0]['start_frame'] = 1
    plan.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match='non-contiguous'):
        inspect(sample)
    timeline = sample / 'timeline.json'
    doc = json.loads(timeline.read_bytes())
    doc['segments'][0]['segment_id'] = '../other'
    timeline.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match='mismatch'):
        inspect(sample)


def study(kind='method', producer='python2d'):
    protocol = dict(kind=kind, producer=producer, candidate_sha256=digest('candidate'), method_sha256=digest('method'),
                    policy_sha256=digest('frozen rubric'), training_sha256=[digest('original')],
                    holdout_sha256=[digest('new one'), digest('new two')])
    rows = []
    for i, topic in enumerate(protocol['holdout_sha256']):
        common = dict(producer=producer, model='frozen', audio_sha256=digest(i), keyframes_sha256=digest(i),
                      runtime_sha256=digest('runtime'), budget_sha256=digest('budget'), within_budget=True,
                      technical_passed=True, consumed=True, visible=True, played_continuously=True,
                      storyboard_sha256=digest(i), capabilities_sha256=digest('caps'), decision_sha256=digest(i))
        control = dict(common, video_sha256=digest(['a', i]), method_sha256=None)
        treatment = dict(common, video_sha256=digest(['b', i]), method_sha256=protocol['method_sha256'],
                         read=True, adopted=True)
        rows.append(dict(protocol_sha256=digest(protocol), topic_sha256=topic, blind=True, critical_regression=False,
                         control=control, treatment=treatment, verdict='better' if i else 'equal'))
    return protocol, rows


def summarize(protocol, rows):
    return trials.summarize_transfer(protocol, rows, approved_protocol_sha256=digest(protocol),
                                     trusted_reviews={digest(row) for row in rows})


@pytest.mark.parametrize('producer', ['python2d', 'manim'])
def test_only_explicit_authority_and_independent_receipts_threshold_not_publication(producer):
    protocol, rows = study(producer=producer)
    assert trials.summarize_transfer(protocol, rows)['status'] == 'awaiting_approval'
    grant = digest(protocol)
    assert trials.summarize_transfer(protocol, rows, approved_protocol_sha256=grant)['evaluated'] == 0
    result = summarize(protocol, rows)
    assert result['status'] == 'pilot_threshold_met' and not result['eligible_for_publication']
    protocol['candidate_sha256'] = digest('other')
    assert trials.summarize_transfer(protocol, rows, approved_protocol_sha256=grant)['status'] == 'awaiting_approval'


@pytest.mark.parametrize('field,value', [('read', False), ('adopted', 1), ('consumed', False), ('visible', False),
    ('model', 'other'), ('producer', 'manim'), ('played_continuously', False), ('within_budget', False),
    ('technical_passed', False), ('audio_sha256', digest('other'))])
def test_ineligible_method_evidence_is_not_a_win(field, value):
    protocol, rows = study()
    rows[1]['treatment'][field] = value
    assert summarize(protocol, rows)['status'] == 'insufficient_evidence'


def test_selection_permits_producer_change_but_not_different_brief_or_capabilities():
    protocol, rows = study('selection')
    rows[0]['control']['producer'] = 'manim'
    assert summarize(protocol, rows)['status'] == 'pilot_threshold_met'
    rows[0]['control']['storyboard_sha256'] = digest('another')
    assert summarize(protocol, rows)['status'] == 'insufficient_evidence'


def test_no_critical_regression_and_at_least_one_real_improvement():
    protocol, rows = study()
    rows[0]['critical_regression'] = True
    assert summarize(protocol, rows)['status'] == 'insufficient_evidence'
    rows[0]['critical_regression'] = False
    rows[1]['verdict'] = 'equal'
    assert summarize(protocol, rows)['status'] == 'no_improvement'
    rows[1]['blind'] = False
    assert summarize(protocol, rows)['status'] == 'insufficient_evidence'


def test_reused_topics_and_replayed_artifacts_are_not_holdouts():
    protocol, rows = study()
    with pytest.raises(ValueError, match='unexpected holdout'):
        summarize(protocol, [rows[0], rows[0]])
    rows[1]['control']['video_sha256'] = rows[0]['control']['video_sha256']
    with pytest.raises(ValueError, match='duplicate'):
        summarize(protocol, rows)
    protocol['training_sha256'] = protocol['holdout_sha256'][:1]
    with pytest.raises(ValueError, match='invalid holdouts'):
        summarize(protocol, rows)
