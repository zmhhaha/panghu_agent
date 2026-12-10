import pytest

from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from agent_service.profiles.video_joint_plan_mixed_contract import validate_joint_plan_result
from test_joint_plan_api import Gateway, proposal, start
from test_narrative_learning_service import Engine, learn
from video_workbench.app import create_app
from video_workbench.narrative_learning_service import NarrativeLearningService


class RewriteGateway(Gateway):
    def collect(self, job_id, input_sha256, input_document):
        result = proposal(input_document, input_sha256)
        scene = result['scenes'][0]
        scene['narration'] = '先观察现象，再提出解释。'
        scene['communication_objective']['narration_excerpt'] = scene['narration']
        source = next(row for row in input_document['narrative_wikiskill_sources'] if row['library'] == 'script')
        result['narrative_wikiskill_uses'] = [dict(id=source['id'], library=source['library'],
            segment_id=scene['segment_id'], excerpt=scene['narration'], reason='先让观众观察，再交代解释。')]
        return result


@pytest.mark.parametrize('api_prefix', ['/api', '/api/v1'])
def test_usage_is_scoped_to_actual_version_and_frozen_techniques(tmp_path, monkeypatch, api_prefix):
    monkeypatch.setenv('SERVICE_AUTH_ISSUER', 'https://issuer.test')
    monkeypatch.setenv('VIDEO_JOINT_PLAN_NARRATIVE_ATTRIBUTION_ENABLED', '1')
    monkeypatch.setenv('VIDEO_NARRATIVE_AGENT_INPUT_MODE', 'style')
    owner = 'example/producer'
    library = NarrativeLearningService(tmp_path / 'learning.db', Engine(), publication_mode='automatic')
    learn(library, 'script', 0, owner=owner)
    learn(library, 'storyboard', 0, owner=owner)
    app = create_app(db_path=tmp_path / 'workbench.db', narrative_learning=library, background=False,
                     joint_plan_enabled=True, joint_plan_gateway=RewriteGateway(), trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-Forwarded-User'] = owner
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(
            title='科普开场', script='先判断。再揭晓。', style='清晰图解')).json()
        started = start(client, project)
        assert started.status_code == 202
        app.state.joint_plan_workflow.tick()
        prefix = f"{api_prefix}/projects/{project['id']}"
        version, = client.get(prefix + '/joint-plan').json()['versions']
        techniques = {row['library']: row for row in version['offered_narrative_wikiskills']}
        result = version['result']
        use, = result['narrative_wikiskill_uses']
        assert use['id'] == techniques['script']['id']
        assert use['excerpt'] == result['scenes'][0]['narration']
        operation = app.state.joint_plan_store.operation(started.json()['id'])
        frozen = operation['document']
        assert 'narrative_wikiskills' not in frozen
        assert {row['id'] for row in frozen['narrative_wikiskill_sources']} == {
            row['id'] for row in techniques.values()}
        for updated, code in [(dict(use, id='missing'), 'joint_plan_wikiskill_use_unbound'),
                              (dict(use, segment_id='missing'), 'joint_plan_wikiskill_use_unbound'),
                              (dict(use, excerpt='不在成稿中。'), 'joint_plan_wikiskill_use_excerpt_mismatch')]:
            with pytest.raises(ServiceError) as invalid:
                validate_joint_plan_result(dict(result, narrative_wikiskill_uses=[updated]),
                                           operation['input_sha256'], frozen)
            assert invalid.value.code == code
        path = prefix + f"/joint-plan-versions/{version['id']}/wikiskill-usage"
        assert client.get(path).json()['records'] == []
        script = dict(stage='script', technique_id=techniques['script']['id'], mode='as_is',
            target='让观众先观察，再形成解释', position=dict(segment_id='segment-0', kind='setup'),
            before='先判断。', after='先观察现象，再提出解释。', decision='延后解释',
            core_relationship='先观察后解释', adjustable_parameters='措辞与停顿')
        headers = {'Idempotency-Key': 'script-usage-1'}
        created = client.post(path, json=script, headers=headers)
        assert created.status_code == 200, created.text
        record = created.json()
        assert record['position']['before_range'] == {'start': 0, 'end': len(script['before'])}
        assert record['position']['after_range'] == {'start': 0, 'end': len(script['after'])}
        assert record['technique']['sha256'] == techniques['script']['sha256']
        assert client.post(path, json=script, headers=headers).json() == record
        assert client.post(path, json=dict(script, decision='其他意图'), headers=headers).status_code == 409
        assert client.post(path, json=dict(script, after='版本中不存在。'),
                           headers={'Idempotency-Key': 'wrong-excerpt'}).status_code == 422
        new_line = dict(script, before=None, decision='添加过渡旁白')
        addition = client.post(path, json=new_line, headers={'Idempotency-Key': 'added-narration'})
        assert addition.status_code == 200
        assert addition.json()['position']['before_source'] == 'new_narration'

        cut = dict(stage='storyboard', technique_id=techniques['storyboard']['id'],
            mode='parameter_adaptation', target='先看现象，再看到另一证据',
            position=dict(segment_id='segment-1', kind='cut', seconds=3.25),
            before='两条线同时展示', after='观察后切换对照', decision='将切点移到提问之后',
            core_relationship='保持共同参照', adjustable_parameters='停留时长',
            evidence=dict(kind='production_comparison', scope='同旁白的两版连续预览', reference='第 2 镜',
                          finding='仍需核对观众能否复述', verdict='insufficient'))
        result = client.post(path, json=cut, headers={'Idempotency-Key': 'storyboard-use-1'})
        assert result.status_code == 200, result.text
        assert result.json()['position']['seconds'] == 3.25
        assert result.json()['position']['timeline'] == 'planned'
        assert result.json()['position']['project_seconds'] == 11.25
        assert result.json()['evidence']['verdict'] == 'insufficient'
        evidence_path = path + '/' + result.json()['id'] + '/evidence'
        update = dict(evidence=dict(cut['evidence'], finding='连续播放可辨认前后关系。', verdict='supported'),
                      condition_revision='下一轮核对更短的停留。')
        update_headers = {'Idempotency-Key': 'storyboard-evidence-1'}
        amended = client.post(evidence_path, json=update, headers=update_headers)
        assert amended.status_code == 200, amended.text
        assert amended.json()['evidence_updates'][0]['evidence'] == update['evidence']
        assert client.post(evidence_path, json=update, headers=update_headers).json() == amended.json()
        assert client.post(path, json=dict(cut, position=dict(cut['position'], seconds=25)),
                           headers={'Idempotency-Key': 'out-of-bounds'}).status_code == 422
        assert [row['stage'] for row in client.get(path).json()['records']] == ['storyboard', 'script', 'script']
        client.headers['X-Forwarded-User'] = 'example/other'
        assert client.get(path).status_code == 404
