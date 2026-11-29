"""Independent bounded candidate provider-response verification; no execution.

Original v2 callers retain their exact error and proof contracts. Frozen content
candidates use the same raw-byte/limit/identity checks on their original roles.
"""
import base64
import binascii
from collections import Counter
from copy import deepcopy
import hashlib
import re

from agent_service.contracts import JobRequest, ServiceError, digest

MODEL_LIMITS = dict(max_requests=8, max_output_tokens=8192)
MAX_RAW_RESPONSES = 8*1024*1024
SHA = re.compile(r'[0-9a-f]{64}\Z')


def require(value, code):
    if not value:
        raise ServiceError(code, 422)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def verify_model_budget(record,envelope,calls,observation,*,profile,profile_revision='1',
        error_prefix='candidate_admission',proof_schema='agent-candidate-model-budget-proof.v1'):
    """Recompute exported provider usage; claim no invented control closure."""
    from agent_service.model_proxy import _response_usage
    require(type(calls) is list and 2<=len(calls)<=8
        and all(type(row) is dict and set(row)=={'body_sha256','response_sha256','state','status'}
            and type(row['body_sha256']) is str and SHA.fullmatch(row['body_sha256'])
            and type(row['response_sha256']) is str and SHA.fullmatch(row['response_sha256'])
            and row['state']=='complete' and type(row['status']) is int and row['status']==200 for row in calls)
        and len({row['body_sha256'] for row in calls})==len(calls),
        error_prefix+'_model_requests_incomplete')
    evidence=record.get('model_budget_evidence');code=error_prefix+'_model_budget_missing'
    require(type(evidence) is dict and set(evidence)=={'schema','job_id','attempt_id','fence',
        'execution_request_sha256','execution_binding_sha256','grant_sha256','job_request','job_request_sha256','model_limits','proxy_limits',
        'request_count','requests','usage_completeness','totals','physical_stop_scope','cost_status','sha256'},code)
    require(evidence['schema']=='agent-candidate-model-budget.v1'
        and evidence['sha256']==digest({k:v for k,v in evidence.items() if k!='sha256'})
        and evidence['job_id']==envelope.job_id and evidence['attempt_id']==envelope.attempt_id
        and type(evidence['fence']) is int and evidence['fence']==envelope.fence
        and evidence['execution_request_sha256']==envelope.request_sha256
        and evidence['execution_binding_sha256']==envelope.execution_binding.sha256
        and type(evidence['grant_sha256']) is str and SHA.fullmatch(evidence['grant_sha256'])
        and evidence['grant_sha256']!='0'*64
        and evidence['model_limits']==MODEL_LIMITS
        and evidence['proxy_limits']==dict(max_calls_per_attempt=8,max_output_tokens=8192)
        and evidence['physical_stop_scope']=='external_operator_required' and evidence['cost_status']=='unknown'
        and evidence['usage_completeness']=='complete',error_prefix+'_model_budget_binding_mismatch')
    for limits in (evidence['model_limits'],evidence['proxy_limits']):
        require(type(limits) is dict and all(type(value) is int for value in limits.values()),
            error_prefix+'_model_limits_unproven')
    require(type(evidence['job_request']) is dict and evidence['job_request_sha256']==digest(evidence['job_request']),
        error_prefix+'_job_request_unbound')
    try:job_request=JobRequest.model_validate(evidence['job_request'])
    except ValueError:raise ServiceError(error_prefix+'_job_request_unbound',422) from None
    require(job_request.model_dump(mode='json')==evidence['job_request']
        and job_request.profile==envelope.profile==profile
        and job_request.profile_revision==envelope.profile_revision==profile_revision
        and job_request.task==envelope.task and job_request.checkpoint_ref is None
        and job_request.model_limits is not None and job_request.model_limits.model_dump(mode='json')==MODEL_LIMITS
        and Counter(item.sha256 for item in job_request.inputs)==Counter(item.sha256 for item in envelope.inputs),
        error_prefix+'_job_request_unbound')
    rows=evidence['requests']
    require(type(rows) is list and type(evidence['request_count']) is int
        and 2<=len(rows)==evidence['request_count']==len(calls)<=8,
        error_prefix+'_model_requests_incomplete')
    fields={'attempt_id','fence','execution_request_sha256','body_sha256','state','status','response_sha256',
        'response_media_type','response_bytes','response_base64','enforced_model_limits','usage'}
    require(all(type(row) is dict and set(row)==fields and type(row['body_sha256']) is str
        and SHA.fullmatch(row['body_sha256']) for row in rows)
        and len({row['body_sha256'] for row in rows})==len(rows),
        error_prefix+'_model_requests_incomplete')
    calls_by_body={row['body_sha256']:row for row in calls}
    require(set(calls_by_body)=={row['body_sha256'] for row in rows},
        error_prefix+'_model_requests_incomplete')
    actual_usage=[];response_bytes=0
    for row in rows:
        require(row['attempt_id']==envelope.attempt_id and type(row['fence']) is int and row['fence']==envelope.fence
            and row['execution_request_sha256']==envelope.request_sha256
            and row['state']=='complete' and type(row['status']) is int and row['status']==200
            and type(row['response_sha256']) is str and SHA.fullmatch(row['response_sha256'])
            and type(row['response_bytes']) is int and 0<row['response_bytes']<=MAX_RAW_RESPONSES
            and type(row['response_media_type']) is str
            and row['response_media_type'].split(';',1)[0].strip() in {'application/json','text/event-stream'}
            and type(row['response_base64']) is str
            and len(row['response_base64'])==4*((row['response_bytes']+2)//3),
            error_prefix+'_model_response_unbound')
        measured=row['enforced_model_limits']
        require(type(measured) is dict and set(measured)==set(MODEL_LIMITS)
            and all(type(value) is int for value in measured.values())
            and measured['max_requests']==8 and 1<=measured['max_output_tokens']<=8192,
            error_prefix+'_model_limits_unproven')
        try:raw=base64.b64decode(row['response_base64'],validate=True)
        except (ValueError,binascii.Error):raise ServiceError(error_prefix+'_model_response_unbound',422) from None
        response_bytes+=len(raw)
        require(len(raw)==row['response_bytes'] and sha(raw)==row['response_sha256']
            and response_bytes<=MAX_RAW_RESPONSES,error_prefix+'_model_response_unbound')
        require(all(calls_by_body[row['body_sha256']].get(key)==row[key]
            for key in ('state','status','response_sha256')),
            error_prefix+'_model_response_unbound')
        usage=_response_usage(raw,row['response_media_type'])
        require(type(usage) is dict and type(row['usage']) is dict and set(row['usage'])==set(usage)
            and all(type(row['usage'][key]) is type(value) and row['usage'][key]==value for key,value in usage.items())
            and usage['output_tokens']<=measured['max_output_tokens'],
            error_prefix+'_provider_usage_incomplete')
        actual_usage.append(usage)
    totals={key:sum(row[key] for row in actual_usage) for key in ('input_tokens','output_tokens','total_tokens')}
    for key in ('cache_read_tokens','cache_write_tokens'):
        totals[key]=sum(row[key] for row in actual_usage) if all(row.get(key) is not None for row in actual_usage) else None
    require(all(value is None or type(value) is int and 0<=value<=2**63-1 for value in totals.values()),
        error_prefix+'_provider_totals_mismatch')
    require(type(evidence['totals']) is dict and set(evidence['totals'])==set(totals)
        and all(type(evidence['totals'][key]) is type(value) and evidence['totals'][key]==value for key,value in totals.items()),
        error_prefix+'_provider_totals_mismatch')
    trip=observation.get('model_round_trip',{})
    connectivity=[row for row in rows if row['response_sha256']==trip.get('response_sha256')]
    require(len(connectivity)==1,error_prefix+'_connectivity_unbound')
    return dict(schema=proof_schema,
        evidence_sha256=digest(evidence),job_request_sha256=evidence['job_request_sha256'],
        model_limits=deepcopy(MODEL_LIMITS),request_count=len(rows),
        provider_usage_complete=True,totals=totals,response_bytes_verified=response_bytes,
        connectivity_body_sha256=connectivity[0]['body_sha256'],cost_status='unknown',
        request_usage_scope='all_candidate_requests_including_connectivity',
        stop_scope='external_operator_required',
        production_control_stop_verified=False)

def verify_evaluation_review_budget(record, envelope, calls, observation):
    """Require actual bounded spending only for the four frozen review tasks."""
    from agent_service.deploy.evaluation_review_task import REVIEW_SKILLS
    from agent_service.profiles.evaluation_skill_task import FIELD
    if FIELD not in envelope.task:
        return None
    require(envelope.profile in REVIEW_SKILLS, 'evaluation_review_admission_budget_role_invalid')
    from agent_service.evaluation_skills import validate_binding
    validate_binding(envelope.task[FIELD], expected_skill_id=REVIEW_SKILLS[envelope.profile])
    proof = verify_model_budget(record, envelope, calls, observation,
        profile=envelope.profile, profile_revision=envelope.profile_revision,
        error_prefix='evaluation_review_admission',
        proof_schema='video.evaluation-review-model-budget-proof.v1')
    receipt = record.get('model_image_evidence')
    require(type(receipt) is dict and type(receipt.get('images')) is list
        and all(type(row) is dict and row.get('model_request_sha256') != proof['connectivity_body_sha256']
            for row in receipt['images']), 'evaluation_review_admission_connectivity_not_visual_review')
    return proof
