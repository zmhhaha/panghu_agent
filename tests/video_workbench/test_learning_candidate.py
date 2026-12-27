"""Candidate-only WikiSkill checks using inert gateways and the actual effect ledger."""
from copy import deepcopy
import json

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.learning_candidate import candidate_preview, _regression, _techniques
from video_workbench import effect_review_sampling
from test_animation_method_service import work, start, finish
from test_animation_skill_method_service import work as skill_work
from test_effect_review_recovery import OWNER, new_frame, request


def test_reads_only_visible_owner_bound_results_and_never_publishes(work, monkeypatch):
    service, author, reviewer, renderer = work
    identities = [finish(service, start(service)['id'])['id'] for _ in range(2)]
    body = dict(commission_ids=identities)
    calls = len(author.submissions), len(reviewer.submissions), len(renderer.calls)
    before = service.commissions.get(OWNER, identities[0])
    read = service.commissions._operation
    stages = []
    def tracked(*args):
        op = read(*args)
        stages.append(op['stage'])
        return op
    monkeypatch.setattr(service.commissions, '_operation', tracked)
    result = candidate_preview(service, OWNER, body)
    assert stages == ['render', 'review'] * 2
    assert result['publication'] == 'preview_only'
    assert result == candidate_preview(service, OWNER, body)
    assert result['candidate_sha256'] == digest({k: v for k, v in result.items() if k != 'candidate_sha256'})
    assert result['regression']['status'] == 'pending'
    technique, = result['techniques']
    assert technique['maturity'] == '重复验证' and technique['media_verified'] == 2
    assert set(technique['evidence']) == set(identities)
    assert technique['applicable'] == ['Causal explanations']
    assert technique['avoid'] == ['No guarantee for arbitrary tasks']
    assert result['capabilities'][0]['title'] == 'html-svg'
    assert result['costs'][0]['renders'] == 1
    assert result['costs'][0]['model_requests'] is None
    assert result['costs'][0]['implementation_bytes'] > 0
    assert result['examples'][0]['frames'][0]['sha256']
    assert result['examples'][0]['criteria'][0]['status'] == 'passed'
    assert not result['examples'][0]['human_verified']
    assert '<html>' not in json.dumps(result)
    with pytest.raises(ServiceError, match='not_found'):
        candidate_preview(service, 'other', body)
    assert before == service.commissions.get(OWNER, identities[0])
    assert calls == (len(author.submissions), len(reviewer.submissions), len(renderer.calls))
    with service.trash.database() as db:
        assert not db.execute('SELECT 1 FROM methods.animation_method_publications').fetchone()


def test_human_acknowledgement_binds_only_accepted_work(work):
    service, *_ = work
    ids = [finish(service, start(service)['id'])['id'] for _ in range(2)]
    sample = service.commissions.get(OWNER, ids[0])['candidates'][0]
    service.feedback(OWNER, ids[0], dict(request_id='comment', candidate_id=sample['id'], comment='通过'))
    before = candidate_preview(service, OWNER, dict(commission_ids=ids))
    assert not any(s['human_verified'] for s in before['examples'])
    val, = service.methods.list_validations(OWNER, method_version_id=sample['method_versions'][0])
    service.methods.accept(OWNER, dict(validation_id=val['id'], method_content_sha256=val['method_content_sha256'],
        comment='fixture', human_verification=dict(motion_watched=True, audio_listened=False,
                                                  criteria_ids=['causality'])), 'verify')
    result = candidate_preview(service, OWNER, dict(commission_ids=ids))
    assert [s['human_verified'] for s in result['examples']] == [True, False]
    assert result['techniques'][0]['human_validations'] == [val['id']]
    assert '人工认可' in result['techniques'][0]['maturity']
    paired = candidate_preview(service, OWNER, dict(commission_ids=ids[1:], baseline_ids=ids[:1]))
    assert paired['knowledge_regression']['status'] == 'regressed'
    assert '人工验收' in paired['knowledge_regression']['cases'][0]['summary']
    assert paired['regression']['status'] == 'pending'


def test_recheck_is_evidence_for_original_only(skill_work, monkeypatch):
    service, _, reviewer, _ = skill_work
    reviewer.incomplete = True
    original = finish(service, start(service)['id'])
    reviewer.incomplete = False
    monkeypatch.setattr(effect_review_sampling, 'supplemental_review_document', new_frame)
    checked = finish(service, service.start(OWNER, request(original['id']))['id'])
    preview = candidate_preview(service, OWNER, dict(commission_ids=[checked['id']], baseline_ids=[original['id']]))
    sample, = preview['examples']
    assert sample['recheck'] and sample['source_id'] == original['id']
    assert sample['frames'][-1]['id'] == 'c-extra-241'
    assert sample['passed'] == sample['total'] > 0
    assert preview['costs'][0]['renders'] == 0
    assert preview['regression']['status'] == 'pending'
    assert '同一原片' in preview['regression']['cases'][0]['summary']
    combined = candidate_preview(service, OWNER, dict(commission_ids=[checked['id'], original['id']]))
    assert all(t['media_verified'] == 1 for t in combined['techniques'])


@pytest.mark.parametrize('body', [
    {}, {'commission_ids': []}, {'commission_ids': ['x'] * 2},
    {'commission_ids': ['x'], 'baseline_ids': ['x']},
    {'commission_ids': ['id'], 'baseline_ids': ['one', 'two']},
    {'commission_ids': ['id'], 'verified': True}, {'commission_ids': ['../id']},
    {'commission_ids': list(map(str, range(13)))},
])
def test_rejects_unbounded_ambiguous_or_injected_requests(body):
    with pytest.raises(ServiceError, match='learning_candidate_invalid'):
        candidate_preview(None, OWNER, body)


def _sample(name, version, status='passed'):
    return dict(commission_id=name, title=name, media_sha256=digest(name), passed=int(status == 'passed'),
                review_outcome='goal_met' if status == 'passed' else 'inconclusive',
                total=1, frames=[{'id': 'a'}], criteria=[dict(id='glyph', status=status)],
                controls=dict(task='same', runtime='same', model='same', criteria='same',
                              release_sha256=digest(version), release_sequence=version))


def test_fixed_set_detects_downgrades_and_changed_control():
    first, second = _sample('a', 1), _sample('b', 2)
    report = _regression([first], [second], None)
    assert report['status'] == 'passed'
    pin = report['baseline_sha256']
    failed = _sample('b', 2, 'failed')
    regression = _regression([first], [failed], pin)
    assert regression['status'] == 'regressed' and regression['cases'][0]['lost'] == ['glyph']
    assert _regression([first], [_sample('b', 2, 'insufficient_evidence')], pin)['status'] == 'pending'
    with pytest.raises(ServiceError, match='baseline_changed'):
        _regression([_sample('other', 1)], [second], pin)
    for field in ('task', 'runtime', 'model', 'criteria', 'release_sha256', 'release_sequence'):
        for value in (None, first['controls'][field] if field.startswith('release') else 'different'):
            after = deepcopy(second)
            after['controls'][field] = value
            assert _regression([first], [after], pin)['status'] == 'pending'
    assert _regression([first, first], [second, second], None)['status'] == 'pending'


def test_declared_conditions_mixed_runtime_and_cross_topic_evidence():
    def record(name, advice, engine):
        method = dict(id='book', title='画面进入', guidance=advice, applicability='入场', limitations=['慎用'],
                      runtime_requirements=dict(engine=engine), transfers=[], accepted=[])
        return dict(example=_sample(name, 1), goal=name, methods=[method], demos=['demo-' + name])
    first, second = record('a', '错时入场', 'canvas'), record('b', '错峰入场', 'canvas')
    other = record('c', '错峰入场', 'three')
    second['methods'][0]['transfers'] = ['demo-a']
    first['methods'].append(dict(first['methods'][0], guidance='不能错时入场', title='反例'))
    techniques = _techniques([first, second, other])
    assert len(techniques) == 3
    merged, = [m for m in techniques if len(m['evidence']) == 2]
    assert merged['maturity'] == '跨主题验证'
    assert any('互斥' in reason for reason in merged['relations'])
    assert any('同一作品' in reason for reason in merged['relations'])
    second['goal'] = first['goal']
    assert all(m['maturity'] != '跨主题验证' for m in _techniques([first, second]))


def test_classified_review_retains_candidate_and_png_evidence(tmp_path, monkeypatch):
    from test_effect_classified_review_service import system, CONTRACT
    monkeypatch.setattr('video_workbench.learning_review_reliability.require_existing_review_standard', lambda *_: None)
    service, *_ = system(tmp_path)
    created = start(service, duration_seconds=4, use_wikiskill=False, review_contract=CONTRACT,
                    budget=dict(max_rounds=2, max_seconds=3600))
    finish(service, created['id'])
    item, = candidate_preview(service, OWNER, dict(commission_ids=[created['id']]))['examples']
    assert item['passed'] == item['total'] > 0
    assert [f['id'] for f in item['frames']] == ['output-1', 'output-2', 'output-3']
    assert item['review_outcome'] == 'goal_met' and not item['human_verified']


def test_candidate_knowledge_preserves_baseline_independently_of_model(work):
    service, *_ = work
    ids = [finish(service, start(service)['id'])['id'] for _ in range(2)]
    body = dict(commission_ids=ids[1:], baseline_ids=ids[:1])
    result = candidate_preview(service, OWNER, body)
    assert result['regression']['status'] == 'pending'
    assert result['knowledge_regression']['status'] == 'passed'
    pinned = dict(body, baseline_sha256=result['regression']['baseline_sha256'])
    assert result == candidate_preview(service, OWNER, pinned)
    with pytest.raises(ServiceError, match='baseline_changed'):
        candidate_preview(service, OWNER, dict(body, baseline_sha256='c' * 64))


def test_fixed_knowledge_regression_preserves_full_conditions_and_provenance():
    from video_workbench.learning_candidate import _knowledge_regression
    original = dict(id='same', title='test', application_keys=['a'], limitation_keys=['b'],
                    cross_topic=True, media_verified=3, human_validations=['v'])
    assert _knowledge_regression([], [])['status'] == 'pending'
    assert _knowledge_regression([original], [])['status'] == 'regressed'
    for field, value in (('application_keys', []), ('limitation_keys', []), ('cross_topic', False),
                         ('media_verified', 2), ('human_validations', [])):
        result = _knowledge_regression([original], [dict(original, **{field: value})])
        assert result['status'] == 'regressed' and result['cases'][0]['status'] == 'regressed'
