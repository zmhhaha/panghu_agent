"""Real isolated candidate ledgers, mocked supplier bytes; no live admission."""
import base64
from copy import deepcopy
import hashlib
import json

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.deploy.evaluation_review_task import REVIEW_SKILLS
from agent_service.deploy.candidate_model_budget import verify_evaluation_review_budget
from agent_service.model_proxy import image_evidence_for_job
from test_candidate_scenario import synthetic_source_root_owner
from test_picture_review_v2_probe import VISUAL_REVIEWS, candidate


def reseal(record):
    evidence = record['model_budget_evidence']
    evidence['job_request_sha256'] = digest(evidence['job_request'])
    evidence['sha256'] = digest({key: value for key, value in evidence.items() if key != 'sha256'})


@pytest.fixture(params=tuple(REVIEW_SKILLS))
def real_budget(candidate, request):
    run = candidate(profile=request.param)
    authority = run.authority
    connection = authority.proxy.respond(authority.grant, run.body)
    images = [dict(type='input_image', image_url='data:image/png;base64,'+base64.b64encode(raw).decode())
        for name, raw in authority.scenario.files.items() if name.endswith('.png')]
    if request.param in VISUAL_REVIEWS:
        assert images
        content = images
    else:
        assert not images
        content = [dict(type='input_text', text='Review the submitted draft against the brief.')]
    authority.proxy.respond(authority.grant, dict(run.body,
        input=[dict(role='user', content=content)], max_output_tokens=8192))
    image_receipt = image_evidence_for_job(authority.store,
        authority.store.get_job('candidate-probe', 'administrator', authority.envelope.job_id))
    assert len(image_receipt['images']) == len(images)
    return dict(run=run, record=dict(model_budget_evidence=authority.model_budget_evidence(),
            model_image_evidence=image_receipt),
        envelope=authority.envelope, calls=authority.calls(),
        observation=dict(model_round_trip=dict(api_mode='responses', status=200,
            response_sha256=hashlib.sha256(connection[2]).hexdigest())))


def test_visual_and_editorial_reviews_verify_real_raw_supplier_usage_and_enforced_limits(real_budget):
    data = real_budget
    before = deepcopy(data['record'])
    proof = verify_evaluation_review_budget(data['record'], data['envelope'], data['calls'], data['observation'])
    assert proof['provider_usage_complete'] is True
    assert proof['request_count'] == 2
    assert proof['model_limits'] == dict(max_requests=8, max_output_tokens=8192)
    assert proof['totals'] == dict(input_tokens=20, output_tokens=2, total_tokens=22,
        cache_read_tokens=None, cache_write_tokens=None)
    assert proof['stop_scope'] == 'external_operator_required'
    assert proof['production_control_stop_verified'] is False
    assert data['record'] == before


@pytest.mark.parametrize('mutation', ['missing_receipt', 'profile', 'task', 'raw_response',
    'limit_row', 'usage_claim', 'raw_missing_usage', 'connectivity_as_review'])
def test_resealed_claim_cannot_replace_matching_task_limits_and_actual_supplier_bytes(real_budget, mutation):
    data = real_budget
    record, calls = deepcopy(data['record']), deepcopy(data['calls'])
    evidence = record['model_budget_evidence']
    if mutation == 'missing_receipt':
        record.clear()
    elif mutation == 'profile':
        evidence['job_request']['profile'] = next(profile for profile in REVIEW_SKILLS
            if profile != data['envelope'].profile)
    elif mutation == 'task':
        evidence['job_request']['task'].pop('evaluation_skill_binding')
    elif mutation == 'raw_response':
        evidence['requests'][1]['response_base64'] = base64.b64encode(b'Unrelated supplier bytes').decode()
    elif mutation == 'limit_row':
        evidence['requests'][1]['enforced_model_limits'] = None
    elif mutation == 'usage_claim':
        evidence['requests'][1]['usage']['output_tokens'] += 1
    elif mutation == 'connectivity_as_review':
        proof = verify_evaluation_review_budget(record, data['envelope'], calls, data['observation'])
        if data['envelope'].profile in VISUAL_REVIEWS:
            record['model_image_evidence']['images'][0]['model_request_sha256'] = proof['connectivity_body_sha256']
        else:
            # A connection alone cannot count as a completed text review.
            calls[:] = [row for row in calls if row['body_sha256'] == proof['connectivity_body_sha256']]
            evidence['requests'] = [row for row in evidence['requests']
                if row['body_sha256'] == proof['connectivity_body_sha256']]
            evidence['request_count'] = 1
            evidence['totals'] = dict(input_tokens=10, output_tokens=1, total_tokens=11,
                cache_read_tokens=None, cache_write_tokens=None)
    else:
        row = evidence['requests'][1]
        raw = json.loads(base64.b64decode(row['response_base64']))
        raw.pop('usage')
        raw = canonical_bytes(raw)
        row.update(response_base64=base64.b64encode(raw).decode(),
            response_sha256=hashlib.sha256(raw).hexdigest(), response_bytes=len(raw))
        next(call for call in calls if call['body_sha256'] == row['body_sha256'])['response_sha256'] = row['response_sha256']
        # Even a resealed "complete" claim with invented per-call usage must
        # fail when the archived actual supplier response omitted usage.
    if record:
        reseal(record)
    with pytest.raises(ServiceError):
        verify_evaluation_review_budget(record, data['envelope'], calls, data['observation'])


@pytest.mark.parametrize('profile', VISUAL_REVIEWS)
def test_unbound_original_candidate_keeps_original_acceptance_semantics(candidate, profile):
    run = candidate(profile=profile, binding=False)
    assert verify_evaluation_review_budget({}, run.authority.envelope, [], {}) is None
    assert run.calls == []
