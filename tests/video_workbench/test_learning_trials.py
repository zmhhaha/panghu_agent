"""Local integration using the existing gallery ledger and inert render fixture."""
from copy import deepcopy
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError
from video_workbench import learning_trials as trials
from test_animation_method_service import finish, start, work


OWNER = 'developer'


def _pair(service):
    return [finish(service, start(service, title=t)['id']) for t in ('Red strategy', 'Blue strategy')]


def test_pair_ownership_blinding_idempotence_and_no_side_effects(work, monkeypatch):
    service, creator, reviewer, renderer = work
    first, second = _pair(service)
    calls = len(creator.submissions), len(reviewer.submissions), len(renderer.calls)
    monkeypatch.setattr(service, 'get', lambda *a: pytest.fail('No per-run projection'))
    page = trials.dashboard(service, OWNER)
    assert page['comparisons'][0]['status'] == '未受控'
    assert '实际模型回执' in page['comparisons'][0]['reason']
    blind, = page['blind']
    assert 'Red strategy' not in str(page) and 'Blue strategy' not in str(page)
    assert all(blind[key].startswith('/api/method-lab/') and blind[key].endswith('/media')
               for key in ('left_url', 'right_url'))
    assert blind['left_url'] != blind['right_url']
    assert trials.dashboard(service, 'another')['blind'] == []
    body = dict(id=blind['id'], preference='left', comment='构图更简洁')
    with pytest.raises(ServiceError, match='learning_trial_missing'):
        trials.vote(service, 'another', body)
    outcome = trials.vote(service, OWNER, body)
    assert {outcome['left_title'], outcome['right_title']} == {first['title'], second['title']}
    assert '通过' in outcome['summary']
    assert trials.vote(service, OWNER, body) == outcome
    with pytest.raises(ServiceError, match='already_voted'):
        trials.vote(service, OWNER, dict(body, preference='neither'))
    page = trials.dashboard(service, OWNER)
    assert not page['blind']
    assert page['comparisons'][0]['status'] == '已盲评'
    assert page['calibration']['pairs'] == 1 and page['calibration']['compared'] == 0
    assert page['calibration']['examples'][0]['comment'] == body['comment']
    assert service._feedback(OWNER, first['id']) == service._feedback(OWNER, second['id']) == []
    assert calls == (len(creator.submissions), len(reviewer.submissions), len(renderer.calls))


def test_transfer_does_not_certify_same_technique_with_no_content_proof(work):
    service, *_ = work
    first = finish(service, start(service)['id'])
    transfer = service.transfer(OWNER, first['id'], dict(request_id=str(uuid4()),
        goal='Explain a branching intervention', structural_changes={'relations': {'before': 'chain', 'after': 'branch'}},
        budget=dict(max_rounds=1, max_seconds=300)))
    finish(service, transfer['id'])
    result = trials.dashboard(service, OWNER)
    assert not result['blind']
    transfer, = result['transfers']
    assert transfer['status'] == '待补证'
    assert first['title'] in transfer['reason'] and '结构' in transfer['reason']


def test_only_failed_criteria_are_defects(work):
    service, _, reviewer, _ = work
    reviewer.incomplete = True
    finish(service, start(service)['id'])
    assert not trials.dashboard(service, OWNER)['failures']
    reviewer.incomplete, reviewer.defect = False, True
    finish(service, start(service, goal='Layered buildings')['id'])
    failure, = trials.dashboard(service, OWNER)['failures']
    assert failure['type'] == 'criterion' and 'UNIT TEST' in failure['issue']
    assert '边界' in trials._advice('前后遮挡')


def test_withdrawn_feedback_not_an_aesthetic_signal(work):
    service, *_ = work
    first = finish(service, start(service)['id'])
    record = service.feedback(OWNER, first['id'], dict(kind='comment', request_id='a',
        candidate_id=first['best_candidate_id'], comment='风格统一'))
    assert trials.dashboard(service, OWNER)['calibration']['examples']
    service.withdraw_feedback(OWNER, first['id'], dict(request_id='b', feedback_id=record['id']))
    assert not trials.dashboard(service, OWNER)['calibration']['examples']


def test_pair_requires_distinct_media_same_brief_and_duration(work):
    service, *_ = work
    _pair(service)
    with service.trash.database() as db:
        runs = trials._history(db, OWNER)
    samples, _ = trials._samples(runs)
    assert trials._pairs(OWNER, samples)
    a, b = [r['candidates'][0] for r in runs]
    a['media']['duration_seconds'] += 1
    assert not trials._pairs(OWNER, samples)
    a['media'] = b['media']
    assert not trials._pairs(OWNER, samples)


def test_controlled_delta_and_missing_controls(work):
    service, *_ = work
    records = _pair(service)
    pair, reviews = [], {}
    for i, brief in enumerate(records):
        run = service.commissions.get(OWNER, brief['id'])
        c = run['candidates'][0]
        run['frozen']['library_binding'] = dict(use_wikiskill=True, release_sequence=i+1, release_sha256=str(i)*64)
        render = next(op for op in run['operations'] if op['id'] == c['operation_id'])
        render['result']['runtime']['admission']['evidence_sha256'] = str(i)*64
        reviews[c['id']] = deepcopy(run['reviews'][-1])
        pair.append((run, c))
    first = reviews[pair[0][1]['id']]['criteria_results'][0]
    first['status'] = 'failed'
    assert trials._comparison(pair, reviews)['status'] == '未受控'
    checked = {trials._author_key(*side)['key']: 'a'*64 for side in pair}
    result = trials._comparison(pair, reviews, checked)
    assert result['status'] == '同条件对照', result
    assert result['gained'] == [first['criterion_id']] and not result['lost']
    render['result']['runtime']['actual_image_id'] = 'other'
    assert '渲染环境' in trials._comparison(pair, reviews, checked)['reason']
    render['result']['runtime'].pop('actual_image_id')
    pair[0][0]['frozen']['goal'] += ' new'
    assert trials._comparison(pair, reviews, checked)['status'] == '未受控'
    pair[1][0]['operations'] = []
    assert '实际模型回执' in trials._comparison(pair, reviews)['reason']

def test_deleted_sample_and_stale_blind_form(work, monkeypatch):
    from test_animation_method_trash import delete, restore, stop_reader
    service, _, _, renderer = work
    stop_reader(renderer, monkeypatch)
    first, _ = _pair(service)
    blind, = trials.dashboard(service, OWNER)['blind']
    item = delete(service, first['id'])
    assert not trials.dashboard(service, OWNER)['blind']
    with pytest.raises(ServiceError, match='learning_trial_missing'):
        trials.vote(service, OWNER, dict(id=blind['id'], preference='right'))
    restore(service, item)
    assert trials.dashboard(service, OWNER)['blind'] == [blind]


def test_human_disagreement_counted_once_for_a_direct_model_preference(work):
    service, _, reviewer, _ = work
    first = finish(service, start(service)['id'])
    reviewer.choose_baseline = True
    finish(service, start(service, base_commission_id=first['id'],
        base_candidate_id=first['best_candidate_id'], feedback='Try a behavioral alternative')['id'])
    blind, = trials.dashboard(service, OWNER)['blind']
    # Vote for the new clip independently of the model's baseline preference.
    side = 'right' if first['best_candidate_id'] in blind['left_url'] else 'left'
    trials.vote(service, OWNER, dict(id=blind['id'], preference=side))
    metrics = trials.dashboard(service, OWNER)['calibration']
    assert metrics['pairs'] == 1 and metrics['compared'] == 1 and metrics['agreed'] == 0
    assert '人工选择' in metrics['examples'][0]['comment']


def test_dashboard_bounded_and_malformed_votes_are_rejected(work, monkeypatch):
    service, *_ = work
    _pair(service)
    pin = trials.dashboard(service, OWNER)['blind'][0]['id']
    for extra in [dict(owner=OWNER), dict(preference=[]), dict(comment='z' * 501), dict(id='bad')]:
        body = {'id': pin, 'preference': 'equal', **extra}
        with pytest.raises(ServiceError, match='learning_trial_invalid'):
            trials.vote(service, OWNER, body)
    monkeypatch.setattr(trials, 'RUN_LIMIT', 1)
    assert not trials.dashboard(service, OWNER)['blind']
    monkeypatch.setattr(trials, 'HISTORY_BYTES', 12)
    assert '0 条' in trials.dashboard(service, OWNER)['summary']


def test_explicit_model_check_tied_to_the_revealed_jobs(work):
    service, *_ = work
    first, _ = _pair(service)
    page = trials.dashboard(service, OWNER)
    assert not page['model_checks']
    trials.vote(service, OWNER, dict(id=page['blind'][0]['id'], preference='equal'))
    form, = trials.dashboard(service, OWNER)['model_checks']
    assert form['left_job_id'] != form['right_job_id']
    body = dict(id=form['id'], confirmed=True, left_model='Model-6.3-a', right_model='model-6.3-a',
                left_evidence='98153700', right_evidence=str(uuid4()))
    for extra in [dict(confirmed=False), dict(left_model='custom'), dict(left_model='custom-1'),
                  dict(right_evidence='not a receipt'), dict(right_evidence=body['left_evidence'])]:
        with pytest.raises(ServiceError, match='learning_trial_invalid'):
            trials.verify_models(service, OWNER, dict(body, **extra))
    with pytest.raises(ServiceError, match='learning_trial_missing'):
        trials.verify_models(service, 'another', body)
    outcome = trials.verify_models(service, OWNER, body)
    assert '同一型号' in outcome['summary'] and trials.verify_models(service, OWNER, body) == outcome
    with pytest.raises(ServiceError, match='model_conflict'):
        trials.verify_models(service, OWNER, dict(body, right_model='Different-6.4'))
    page = trials.dashboard(service, OWNER)
    assert not page['model_checks']
    assert '人工核验' in page['comparisons'][-1]['reason']
    assert page['comparisons'][-1]['status'] == '未受控'  # release still missing
    run = service.commissions.get(OWNER, first['id'])
    c = run['candidates'][0]
    with service.trash.database() as db:
        import sqlite3
        db.row_factory = sqlite3.Row
        controls = trials.controls(run, c, db=db, owner=OWNER)
        assert controls['model_source'] == 'human' and controls['model']
        assert trials.controls(run, c, db=db, owner='another')['model'] is None
        op = next(x for x in run['operations'] if x['id'] == c['provenance']['author_operation_id'])
        op['job_id'] = 'changed'
        assert trials.controls(run, c, db=db, owner=OWNER)['model'] is None
        rows = db.execute('select * from learning_trial_model_checks').fetchall()
        assert len(rows) == 2 and body['left_evidence'] not in str([tuple(row) for row in rows])
