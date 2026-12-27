"""Technical retry of a failed effect creator never imports partial Agent writes."""
from copy import deepcopy
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError
from video_workbench.effect_creator_recovery import validate_checkpoint
from test_animation_method_service import work, start, finish
from test_animation_skill_method_service import work as skill_work


def fail_at(service, author, run_id, key):
    for _ in range(80):
        run = service.commissions.get('developer', run_id)
        op = next((row for row in run['operations']
                   if row['idempotency_key'] == key and row['status'] == 'submitted'), None)
        if op:
            author.jobs[op['id']].update(state='failed', error_code='model_error', stop_proven=True)
            result = finish(service, run_id)
            assert result['state'] == 'failed'
            assert result['error'] == 'animation_method_creator_model_error'
            assert result['creator_recovery']['input_sha256'] == op['input_sha256']
            assert result['creator_recovery']['stage'] == op['input']['mode']
            assert result['creator_recovery']['automatic_retry'] is False
            return op
        service.advance('developer', run_id)
    pytest.fail('creator did not submit')


@pytest.mark.parametrize('fixture', ['work', 'skill_work'])
@pytest.mark.parametrize('key,completed,expected', [
    ('plan', 0, ['plan', 'create']),
    ('create-0', 1, ['create']),
    ('create-1', 2, ['create']),
])
def test_explicit_creator_recovery_preserves_exact_stage_and_genuine_input(request, fixture, key, completed, expected):
    service, author, reviewer, renderer = request.getfixturevalue(fixture)
    # A second creation requires an observable defect. Missing evidence must
    # never be used to drive the fixture into another paid creator round.
    reviewer.defect = key == 'create-1'
    original = start(service, budget=dict(max_rounds=2, max_seconds=300))
    failed = fail_at(service, author, original['id'], key)
    stopped = service.commissions.get('developer', original['id'])
    old_submissions = len(author.submissions)
    old_renders = len(renderer.calls)
    assert service.get('developer', original['id'])['creator_recovery']['completed_creator_steps'] == completed
    if key == 'create-1':
        review = next(op for op in stopped['operations'] if op['stage'] == 'review')
        assert review['result']['review']['criteria_results'][0]['status'] == 'failed'
        assert failed['input']['feedback'] == 'Try a different staging.'
    reviewer.defect = False
    body = dict(request_id=str(uuid4()), retry_of_commission_id=original['id'],
                budget=dict(max_rounds=1, max_seconds=300))
    queued = service.start('developer', body)
    assert service.start('developer', body)['id'] == queued['id']
    assert len(author.submissions) == old_submissions
    assert finish(service, queued['id'])['state'] == 'completed'
    documents = [author.jobs[op]['document'] for op in author.submissions[old_submissions:]]
    assert [doc['mode'] for doc in documents] == expected
    assert 'final answer' in failed['input']['constraints']['author_delivery']
    assert 'final answer' in documents[0]['constraints']['author_delivery']
    assert documents[0]['constraints']['creator_recovery']['previous_input_sha256'] == failed['input_sha256']
    for field in ('goal', 'criteria', 'methods', 'feedback', 'base_source'):
        assert documents[0][field] == failed['input'][field]
    assert len(renderer.calls) == old_renders + 1
    assert service.commissions.get('developer', original['id']) == stopped
    assert service.start('developer', body)['id'] == queued['id']
    assert len(author.submissions) == old_submissions + len(expected)


def test_unvalidated_failed_output_or_corrupt_stage_never_becomes_recovery_input(work):
    service, creator, _, _ = work
    old = start(service)
    fail_at(service, creator, old['id'], 'create-0')
    previous = service.commissions.get('developer', old['id'])
    for change in [dict(result={'source': 'partial'}), dict(input_sha256='f' * 64),
                   dict(idempotency_key='create-3')]:
        damaged = deepcopy(previous)
        damaged['operations'][-1].update(change)
        with pytest.raises(ServiceError, match='checkpoint_invalid'):
            validate_checkpoint(damaged, service._protocol(previous))
