"""Only a proven interruption before image delivery permits one replacement."""
import pytest

from agent_service.contracts import ServiceError
from video_workbench import effect_review_recovery as recovery, effect_review_sampling as sampling
from test_animation_method_service import finish, start, work
from test_effect_review_recovery import OWNER, advance_until, new_frame, request


def _attempt(service, source, *, delivered=False, count=1):
    body = request(source)
    child = service.start(OWNER, body)
    assert service.start(OWNER, body)['id'] == child['id']
    run = advance_until(service, child['id'], lambda r: bool(r['operations']))
    op, = run['operations']
    assert op['stage'] == 'review' and op['status'] == 'reserved'
    store = service.commissions
    ref = dict(operation_id='sample-' + op['id'], manifest_sha256='a' * 64)
    store.record_sampling(OWNER, op['id'], ref)
    store.claim(OWNER, op['id'])
    job = 'job-' + op['id']
    store.mark_submitted(OWNER, op['id'], job)
    store.observe_agent(OWNER, op['id'], dict(job_id=job, state='failed', error_code='engine_error',
        created_at=1000, effect_timing=dict(terminal_at=1002), usage_evidence=dict(request_count=count)))
    if delivered:
        store.record_sampling(OWNER, op['id'], ref, delivery=dict(image_parts=2))
    store.fail(OWNER, op['id'], 'animation_method_agent_failed')
    detail = finish(service, child['id'])
    assert detail['stop_reason'] == 'needs_evidence'
    assert detail['usage'] == dict(creator=0, render=0, review=1)
    return store.get(OWNER, child['id'])


@pytest.mark.parametrize('case', ['preimage', 'delivered', 'unknown', 'multiple', 'judged'])
def test_only_one_known_preimage_replacement(work, monkeypatch, case):
    service, creator, reviewer, renderer = work
    reviewer.incomplete = True
    source = finish(service, start(service)['id'])
    assert source['can_recheck_evidence']
    original = service.commissions.get(OWNER, source['id'])
    counts = len(creator.submissions), len(renderer.calls)
    reviewer.incomplete = False
    monkeypatch.setattr(sampling, 'supplemental_review_document', new_frame)
    if case == 'judged':
        child = service.start(OWNER, request(source['id']))
        assert finish(service, child['id'])['reviews']
        first = service.commissions.get(OWNER, child['id'])
    else:
        first = _attempt(service, source['id'], delivered=case == 'delivered',
                         count={'unknown': None, 'multiple': 2}.get(case, 1))
    assert recovery.interrupted_delivery(first) is (case == 'preimage')
    available = service.get(OWNER, source['id'])['can_recheck_evidence']
    if case == 'preimage':
        assert not recovery.interrupted_delivery(dict(first, reviews=[dict(id='opinion')]))
        assert not recovery.interrupted_delivery(dict(first, state='running'))
        for field in ('terminal_at', 'retrieved_at', 'error_code', 'model_request_count', 'state'):
            op, = first['operations']
            observation = dict(op['agent_observation'])
            observation.pop(field)
            assert not recovery.interrupted_delivery(dict(first, operations=[dict(op, agent_observation=observation)]))
        # Even the replacement itself failing before delivery cannot buy a third job.
        second = _attempt(service, source['id'])
        assert second['id'] != first['id'] and recovery.interrupted_delivery(second)
    assert not service.get(OWNER, source['id'])['can_recheck_evidence']
    with pytest.raises(ServiceError, match='recheck_unavailable'):
        service.start(OWNER, request(source['id']))
    assert (len(creator.submissions), len(renderer.calls)) == counts
    assert service.commissions.get(OWNER, source['id']) == original
    assert service.commissions.get(OWNER, first['id']) == first
    assert available is (case == 'preimage')
