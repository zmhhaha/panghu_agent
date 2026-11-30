"""Candidate-only staged handoff; real HTTP/Store/inbox, no model or native run."""
from dataclasses import replace
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest

from agent_service.contracts import ServiceError, StagedInputFile
from agent_service.deploy import acceptance_probe as probe
from agent_service.worker_api import WorkerHost
from test_candidate_scenario import synthetic_source_root_owner
from test_large_input_staging import InputDriver, KEY
from test_wikiskill_candidate_limits import compiler, authority
from test_model_checked_candidate import reader, REVISION
from agent_service.model_route_readiness import WIKISKILL_CONTRACT


@pytest.mark.parametrize('corrupt', [False, True])
def test_candidate_does_not_claim_start_until_host_inbox_has_verified_every_file(compiler, tmp_path, corrupt):
    value = authority(compiler, tmp_path/'authority')
    driver = InputDriver()
    host = WorkerHost(replace(value.policy, enabled=True), driver,
        tmp_path/'control', tmp_path/'workspace', KEY)
    host.initialize()
    try:
        with TestClient(probe.proxy_app(value)) as app:
            assert app.get('/probe/inputs/0').status_code == 401
            pod = str(uuid4())
            registered = value.register(pod)
            assert registered['envelope']['inputs'][0]['kind'] == 'staged-input.v1'
            assert not value.store.get_worker_allocation(value.envelope.attempt_id)['worker_start_claimed']
            with pytest.raises(ServiceError, match='candidate_staged_inputs_incomplete'):
                value.admit_staged(pod, value.envelope.request_sha256)
            provider_calls=[]
            value.proxy.client.close()
            def provider(request):
                provider_calls.append(json.loads(request.content))
                return httpx.Response(200,json=dict(id='synthetic-response',object='response',status='completed',
                    model='gpt-6.2-sol',output=[],usage=dict(input_tokens=10,output_tokens=1,total_tokens=11)))
            value.proxy.client=httpx.Client(transport=httpx.MockTransport(provider))
            model_headers={'Authorization':'Bearer '+value.grant}
            model_body=dict(model='llm-trusted',store=False,max_output_tokens=2048,input='Synthetic offline request')
            rejected=app.post('/v1/responses',headers=model_headers,json=model_body)
            assert rejected.status_code in (409,422)
            assert rejected.json()['error']['code']=='candidate_staged_model_not_admitted'
            assert provider_calls==[] and value.calls()==[]
            calls = []
            def forward(request):
                assert request.url.path.startswith('/probe/'), 'No model request is authorized by this test'
                calls.append((request.method,request.url.path))
                response = app.request(request.method, request.url.path,
                    content=request.content, headers=dict(request.headers))
                raw = response.content
                if corrupt and request.url.path == '/probe/inputs/0' and response.status_code == 200:
                    raw = raw[:-1] + bytes([raw[-1] ^ 1])
                return httpx.Response(response.status_code, content=raw, headers=dict(response.headers))
            observations = {}
            with httpx.Client(transport=httpx.MockTransport(forward)) as client:
                run = lambda: probe._stage_candidate_inputs(host,value.envelope,client,'http://candidate',
                    {'Authorization':'Bearer '+value.bootstrap},pod,observations)
                if corrupt:
                    with pytest.raises(ServiceError, match='file_integrity_invalid'):
                        run()
                    assert not value.store.get_worker_allocation(value.envelope.attempt_id)['worker_start_claimed']
                    assert ('POST','/probe/admit') not in calls
                else:
                    admitted = run()
                    assert admitted.request_sha256 == value.envelope.request_sha256
                    assert all(isinstance(item,StagedInputFile) for item in admitted.inputs)
                    assert host.staging_status(admitted.attempt_id)['complete']
                    assert value.store.get_worker_allocation(admitted.attempt_id)['worker_start_claimed']
                    assert value.admit_staged(pod,admitted.request_sha256)['request_sha256'] == admitted.request_sha256
                    assert observations['staged_inputs']['files'] == len(admitted.inputs)
                    assert observations['staged_inputs']['complete'] is True
                    allowed=app.post('/v1/responses',headers=model_headers,json=model_body)
                    assert allowed.status_code==200 and len(provider_calls)==1
            assert len(value.calls())==(0 if corrupt else 1) and driver.calls == 0 and host._thread is None
    finally:
        host.close(); value.proxy.client.close(); value.store.close()


def test_new_compiler_cold_deadlines_cover_its_one_hour_execution_without_widening_scenario(compiler):
    config,options,reservation = compiler
    manifest = probe.render_probe(config,**options,uid_start=reservation['uid_start'],
        model_route_contract=WIKISKILL_CONTRACT,model_route_revision=REVISION,model_route_reader=reader())
    pods = {row['metadata']['namespace']:row for row in manifest['items'] if row['kind']=='Pod'}
    assert pods['agent-workers']['spec']['activeDeadlineSeconds'] == 3690
    assert pods['agent-service']['spec']['activeDeadlineSeconds'] == 3780
    from agent_service.deploy.candidate_scenario import MAX_SCENARIO_BYTES
    assert MAX_SCENARIO_BYTES == 8 * 1024 * 1024
