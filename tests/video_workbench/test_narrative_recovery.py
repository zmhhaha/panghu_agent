"""Replacement workers, uncertain requests and bounded validation fallback."""
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError
from video_workbench.narrative_checkpoints import LEASE_SECONDS, UNKNOWN
from video_workbench.narrative_learning_engine import NarrativeLearningEngine, StoryboardGroundingRejected
from video_workbench.narrative_learning_service import NarrativeLearningService
from test_narrative_learning_service import Engine, URLS, learn


class PodLost(BaseException):
    pass


@pytest.fixture
def environment(tmp_path):
    now = [1000]
    engine = Engine()

    def open_service():
        return NarrativeLearningService(tmp_path / 'jobs.db', engine, clock=lambda: now[0])
    return now, open_service, open_service()


def _validate(service, domain='script', pin=False):
    src = learn(service, domain, 0)
    other = learn(service, domain, 3)
    target = learn(service, domain, 4)
    job = service.begin_validation('alice', domain, 'start', src['id'], src['candidates'][0]['id'],
                                   target_source_id=target['id'] if pin else None)
    return job['id'], target, other


def test_lease_takeover_fences_stale_publication(environment):
    now, reopen, old = environment
    source = old.submit_source('alice', 'script', 'learn', URLS[0])
    table, old_row = old._claim()
    new = reopen()
    assert not new.advance()
    now[0] += LEASE_SECONDS + 1
    _, replacement = new._claim()
    assert replacement['deadline_at'] == old_row['deadline_at']
    assert old_row['token'] != replacement['token']
    with old._db(write=True) as db:
        assert not old._finish(db, table, old_row, state='failed', stage='failed')
    new._learn(replacement)
    assert new.get_source('alice', 'script', source['id'])['state'] == 'completed'
    assert not new.advance()


def test_restart_reuses_selected_target_and_model_answers(environment, monkeypatch):
    now, reopen, old = environment
    job, target, _ = _validate(old)
    validate = old.engine.validate_case
    calls = []

    def review(messages):
        calls.append(messages)
        return '{"approved":true}', {}

    model = NarrativeLearningEngine(None, SimpleNamespace(review=review))
    attempts = []

    def interrupted(*args, **kwargs):
        attempts.append(True)
        assert model._ask('inspect', {'target': target['id']}) == {'approved': True}
        if len(attempts) == 1:
            raise PodLost
        return validate(*args, **kwargs)

    monkeypatch.setattr(old.engine, 'validate_case', interrupted)
    with pytest.raises(PodLost):
        old.advance()
    now[0] += LEASE_SECONDS + 1
    new = reopen()
    assert new.advance()
    result = new.get_validation('alice', 'script', job)
    assert result['state'] == 'ready' and result['target_source_id'] == target['id']
    assert len(calls) == len(old.engine.selections) == 1
    with new._db() as db:
        assert not db.execute('SELECT 1 FROM narrative_answers').fetchone()


def test_uncertain_whole_script_request_requires_explicit_scoped_retry(environment, monkeypatch):
    now, reopen, old = environment
    source = learn(old, 'script', 0)
    job = old.submit_whole_script('alice', 'script', 'analyze', source['id'])['id']
    calls = []

    def review(messages):
        calls.append(messages)
        if len(calls) == 2:
            raise PodLost
        return '{"text":"ok"}', {}

    model = NarrativeLearningEngine(None, SimpleNamespace(review=review))

    def analyze(*args, **kwargs):
        model._ask('summary', {})
        return model._ask('chapter', {})

    monkeypatch.setattr(old.engine, 'analyze_whole_script', analyze)
    with pytest.raises(PodLost):
        old.advance()
    now[0] += LEASE_SECONDS + 1
    new = reopen()
    assert not new.advance() and len(calls) == 2
    assert new.get_source('alice', 'script', source['id'])['whole_script']['error'] == UNKNOWN
    with pytest.raises(ServiceError, match='record_not_found'):
        new.resume_interrupted('bob', 'script', 'resume', 'whole_scripts', job)
    for _ in range(2):
        new.resume_interrupted('alice', 'script', 'resume', 'whole_scripts', job)
    assert new.advance() and not new.advance()
    assert len(calls) == 3 and calls[2] == calls[1]
    assert new.get_source('alice', 'script', source['id'])['whole_script']['status'] == 'completed'


@pytest.mark.parametrize('pin', [False, True])
def test_rejected_images_only_replace_an_automatic_target(environment, monkeypatch, pin):
    _, _, service = environment
    job, selected, other = _validate(service, 'storyboard', pin)
    evaluate = service.engine.validate_case

    def validate(*args, **kwargs):
        if args[4]['topic'] == selected['topic']:
            raise StoryboardGroundingRejected('缺少需要的近景')
        return evaluate(*args, **kwargs)

    monkeypatch.setattr(service.engine, 'validate_case', validate)
    assert service.advance()
    result = service.get_validation('alice', 'storyboard', job)
    if pin:
        assert result['state'] == 'failed' and result['target_source_id'] == selected['id']
        assert result['skipped_targets'] == [] and result['target_pinned']
    else:
        assert result['state'] == 'ready' and result['target_source_id'] == other['id']
        assert result['skipped_targets'][0]['reason'] == '缺少需要的近景'
        assert service.engine.selections == [['月亮', '珊瑚'], ['珊瑚']]


def test_summary_miss_requires_a_real_excerpt_and_does_not_force_match(environment, monkeypatch):
    _, _, service = environment
    job, target, other = _validate(service)
    monkeypatch.setattr(service.engine, 'select_target', lambda *a, **k: None)
    engine = NarrativeLearningEngine(None, None)

    def choose(prompt, data, **kwargs):
        assert set(data['excerpts']) == {target['id'], other['id']}
        return dict(target_id=other['id'], evidence_id='speech-1', reason='片段有改进空间')

    monkeypatch.setattr(engine, '_ask', choose)
    monkeypatch.setattr(service.engine, 'select_from_excerpts', engine.select_from_excerpts, raising=False)
    assert service.advance()
    assert service.get_validation('alice', 'script', job)['target_source_id'] == other['id']


def test_waiting_pin_changes_only_with_explicit_id_and_preserves_history(environment):
    _, _, service = environment
    source = learn(service, 'script', 0)
    skipped = learn(service, 'script', 2)
    match = learn(service, 'script', 3)
    args = source['id'], source['candidates'][0]['id']
    old = service.begin_validation('alice', 'script', 'start', *args, target_source_id=skipped['id'])
    assert service.advance() and not service.advance()
    assert service.begin_validation('alice', 'script', 'again', *args)['id'] == old['id']
    with pytest.raises(ServiceError, match='validation_active'):
        service.begin_validation('alice', 'script', 'bad', *args, replace_pinned_id='0' * 32)
    new = service.begin_validation('alice', 'script', 'replace', *args, replace_pinned_id=old['id'])
    assert new['id'] != old['id'] and service.advance()
    assert service.get_validation('alice', 'script', new['id'])['target_source_id'] == match['id']
    assert service.get_validation('alice', 'script', old['id'])['stage'] == 'superseded'


def test_exhausted_search_waits_for_new_evidence_and_no_error_retry(environment, monkeypatch):
    _, _, service = environment
    job, _, _ = _validate(service)

    def reject(*args, **kwargs):
        raise StoryboardGroundingRejected('画面不足')

    monkeypatch.setattr(service.engine, 'validate_case', reject)
    assert service.advance() and not service.advance()
    result = service.get_validation('alice', 'script', job)
    assert len(result['skipped_targets']) == 2 and result['state'] == 'waiting'
    learn(service, 'script', 5)

    def fail(*args, **kwargs):
        raise ServiceError('narrative_model_call_failed', 502)

    monkeypatch.setattr(service.engine, 'validate_case', fail)
    assert service.advance()
    assert service.get_validation('alice', 'script', job)['error'] == 'narrative_model_call_failed'
    assert service.engine.selections[-1] == ['气象']
