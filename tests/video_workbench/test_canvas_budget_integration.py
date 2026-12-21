"""Shared budget reservations use the real workbench SQLite transaction boundary."""
import pytest

from agent_service.contracts import ServiceError
from video_workbench import canvas_budget as budget
from test_canvas_commission import OWNER, env, setup_project


def quota(tasks=0, requests=0, renders=0, images=0, seconds=0):
    return dict(tasks=tasks, requests=requests, renders=renders, images=images, seconds=seconds)


@pytest.fixture
def account(env):
    studio, pid, _ = setup_project(env)
    grant = dict(limits=quota(5, 10, 10, 100, 100), final_review=quota(1, 2, 1, 5, 10),
                 recovery=quota(1, 2, 1, 5, 10), max_requests_per_task=2,
                 max_output_tokens_per_request=1000)
    job = {'id': 'revision-budget'}
    with env.store.transaction() as db:
        budget.initialize(db)
        budget.freeze(db, OWNER, pid, job, grant)
    return studio, job


def usage(job_id='agent-job', complete=True, cost=None):
    limits = {'max_requests': 2, 'max_output_tokens': 1000}
    return dict(job_id=job_id, stop_proven=True, model_limits=limits,
        attempt=dict(attempt_id='attempt-1',fence=1),
        stop_proof=dict(attempt_id='attempt-1',fence=1,stop_proven=True),
        usage_evidence=dict(job_id=job_id, authoritative=True, all_attempts=True,
            completeness='complete' if complete else 'partial', request_count=1,
            attempt_id='attempt-1',fence=1,stop_proven=True,attempt_count=1,
            model_limits_verified=True, model_limits=limits, cost_status='known' if cost is not None else 'unknown',
            currency='USD', reported_cost=cost))


def snapshot(studio, job):
    with studio.store.transaction() as db:
        return budget.snapshot(db, job['canvas_budget_id'])


def test_reservation_replay_and_unknown_usage_fence_the_next_paid_action(account):
    studio, job = account
    first = budget.reserve(studio, job, 'author', renders=1, images=4, seconds=5)
    assert budget.reserve(studio, job, 'author', renders=1, images=4, seconds=5) == first
    with pytest.raises(ServiceError, match='idempotency_conflict'):
        budget.reserve(studio, job, 'author', renders=2, images=4, seconds=5)
    with pytest.raises(ServiceError, match='usage_unknown'):
        budget.reserve(studio, job, 'director')
    budget.settle(studio, job, 'author', usage(complete=False), renders=1, images=4, seconds=5)
    assert snapshot(studio, job)['usage_complete'] is False
    with pytest.raises(ServiceError, match='usage_unknown'):
        budget.reserve(studio, job, 'director')
    budget.settle(studio, job, 'author', usage(), renders=1, images=4, seconds=5)
    state = snapshot(studio, job)
    assert state['usage_complete'] and state['used']['requests'] == 1
    assert state['cost_status'] == 'unknown'
    assert budget.reserve(studio, job, 'director')['state'] == 'reserved'


def test_final_review_and_recovery_are_held_back(account):
    studio, job = account
    for index in range(3):
        key = f'author-{index}'
        budget.reserve(studio, job, key, renders=1, images=4, seconds=5)
        budget.settle(studio, job, key, usage(key), renders=1, images=4, seconds=5)
    with pytest.raises(ServiceError, match='exhausted'):
        budget.reserve(studio, job, 'extra-author')
    budget.reserve(studio, job, 'final-review', final=True)
    budget.settle(studio, job, 'final-review', usage('final-review'))
    with pytest.raises(ServiceError, match='exhausted'):
        budget.reserve(studio, job, 'second-final', final=True)
    state = snapshot(studio, job)
    assert state['remaining']['tasks'] == 1 and state['usage_complete']


@pytest.mark.parametrize('violation', ['stop', 'attempts', 'authority', 'limits', 'too-many'])
def test_untrusted_usage_never_releases_reservation(account, violation):
    studio, job = account
    budget.reserve(studio, job, 'author')
    remote = usage()
    ev = remote['usage_evidence']
    if violation == 'stop': remote['stop_proven'] = False
    elif violation == 'attempts': ev['all_attempts'] = False
    elif violation == 'authority': ev['authoritative'] = False
    elif violation == 'limits': ev['model_limits'] = {'max_requests': 999}
    else: ev['request_count'] = 3
    budget.settle(studio, job, 'author', remote)
    assert not snapshot(studio, job)['usage_complete']
    with pytest.raises(ServiceError, match='usage_unknown'):
        budget.reserve(studio, job, 'next')
