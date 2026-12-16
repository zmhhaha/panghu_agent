"""Joint authoring can restructure a project without silently approving media."""
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError, digest
from video_workbench.app import create_app
from video_workbench.joint_plan_store import JointPlanStore
from video_workbench.explanation_store import visual_generation_description
from video_workbench.animation_method_production import MethodProductionAdapter


def test_dedicated_joint_client_is_separate_and_closes_without_exposing_credential(tmp_path, monkeypatch):
    import importlib
    module = importlib.import_module('video_workbench.app')
    clients = []
    class Client:
        def __init__(self, url, token):
            self.url, self.token, self.closed = url, token, False
            clients.append(self)
        def close(self): self.closed = True
    monkeypatch.setattr(module, 'AgentClient', Client)
    monkeypatch.setenv('VIDEO_JOINT_PLAN_AGENT_URL', 'http://joint-agent:8000')
    monkeypatch.setenv('VIDEO_JOINT_PLAN_AGENT_TOKEN', 'j' * 32)
    monkeypatch.delenv('VIDEO_JOINT_PLAN_AGENT_TOKEN_FILE', raising=False)
    app = create_app(db_path=tmp_path / 'dedicated.db', gateway=object(), background=False,
        local_mode=True, joint_plan_enabled=True, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        session = client.get('/api/session')
        assert session.json()['joint_plan_configured'] is True and 'j' * 32 not in session.text
        assert app.state.joint_plan_workflow.gateway.client is clients[0]
    assert clients[0].url == 'http://joint-agent:8000' and clients[0].closed


def proposal(document, checksum):
    script = document['project']['script']
    halves = [part + '。' for part in script.split('。') if part]
    result = dict(schema_version='video-joint-plan-result.v1', input_sha256=checksum,
        summary='用请求的旅程说明排队和执行。', understanding_goal='理解任务如何得到处理。',
        visual_style='统一的蓝色任务卡片和清晰的空间关系。',
        continuity='同一张任务卡片从入口经过队列，再抵达执行器。',
        scenes=[dict(segment_id=f'segment-{i}', source_scene_ids=[s['scene_id'] for s in document['scenes']],
            title=f'任务旅程 {i}', narration=text, visual_description='任务卡片进入队列并交给执行器。',
            duration_seconds=8, pronunciation={}, key_points=['先排队', '再处理'],
            expression='跟随同一张卡片在空间中的移动，而不是切换标题页。',
            visual_steps=['卡片从入口进入', '卡片抵达队列'], delivery_note='讲到等待时稍停顿。',
            source_quotes=[text]) for i, text in enumerate(halves)],
        method_decision=(dict(delivery_sha256=document['method_delivery']['sha256'], decisions=[])
                         if document['method_delivery'] is not None else None), warnings=[])
    if document.get('schema_version') == 'video-joint-plan-input.v2':
        from video_workbench.mixed_rendering import default_choices
        result['schema_version'] = 'video-joint-plan-result.v2'
        for scene in result['scenes']:
            scene['rendering_choices'] = default_choices(document['allowed_engines'])
    if document.get('require_communication_objectives'):
        for i, scene in enumerate(result['scenes']):
            scene['communication_objective'] = dict(understanding=f'理解步骤 {i + 1}',
                narration_excerpt=scene['narration'], visual_relation=f'明确显示关系 {i + 1}')
    return result


class Gateway:
    def __init__(self):
        self.submits = 0
        self.uploads = 0
        self.jobs = {}
        self.lose_response = False

    def upload(self, document):
        self.uploads += 1
        return dict(input_id=str(uuid4()), sha256=digest(document),
                    path='joint-plan-input.json', role='joint_plan_input')

    def submit(self, operation_id, document, deadline_at, input_ref=None):
        self.submits += 1
        assert input_ref['sha256'] == digest(document)
        job = dict(job_id=str(uuid4()), state='running')
        self.jobs[operation_id] = job
        if self.lose_response:
            raise ServiceError('service_timeout', 504)
        return job

    def lookup(self, operation_id):
        return self.jobs[operation_id]

    def poll(self, job_id):
        return dict(job_id=job_id, state='completed')

    def collect(self, job_id, input_sha256, input_document):
        return proposal(input_document, input_sha256)

    def cancel(self, job_id):
        return dict(job_id=job_id, state='cancelling')


@pytest.fixture
def env(tmp_path):
    gateway = Gateway()
    app = create_app(db_path=tmp_path / 'db', local_mode=True, background=False,
                     joint_plan_gateway=gateway, joint_plan_enabled=True, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='任务旅程',
            script='任务先进入队列。执行器再处理任务。', style='清晰图解')).json()
        yield client, app, gateway, project


def start(client, project, key='joint-plan-intent-1', **fields):
    return client.post(f'/api/projects/{project["id"]}/joint-plan',
        json=dict(expected_revision=project['revision'], **fields), headers={'Idempotency-Key': key})


def test_joint_plan_refinement_freezes_selected_candidate_and_keeps_an_independent_version(env):
    client, app, gateway, project = env
    owner, project_id = 'local-developer', project['id']
    store = app.state.joint_plan_store
    current_project = lambda: app.state.store.project(owner, project_id)
    original = start(client, project, brief=dict(goal='保留原有目标'), instruction='保持术语一致').json()
    app.state.joint_plan_workflow.tick()
    base = store.project(owner, project_id)['versions'][0]
    start(client, current_project(), 'other-plan', brief=dict(goal='另一个目标'), instruction='另一条创作指令')
    app.state.joint_plan_workflow.tick()

    refinement = dict(version_id=base['id'], notes=[' 缩短第二段的旁白。 ', '保留画面衔接。'])
    expected = dict(refinement, notes=[note.strip() for note in refinement['notes']])
    submission = current_project()
    changed_forms = dict(brief=dict(goal='表单里未提交的目标'), instruction='表单里未提交的指令')
    response = start(client, submission, 'refine-plan', refinement=refinement, **changed_forms)
    assert response.status_code == 202, response.text
    operation = response.json()
    assert operation['refinement'] == expected
    frozen = store.operation(operation['id'])
    assert frozen['document']['brief']['goal'] == '保留原有目标'
    assert frozen['user_instruction'] == '保持术语一致'
    assert frozen['document']['refinement']['previous_plan']['scenes'] == base['result']['scenes']
    assert frozen['input_sha256'] == digest(frozen['document'])
    assert start(client, submission, 'refine-plan', refinement=expected, **changed_forms).json()['id'] == operation['id']
    conflict = start(client, submission, 'refine-plan', refinement=dict(refinement, notes=['另一项修改']))
    assert conflict.status_code == 409
    assert conflict.json()['detail']['code'] == 'idempotency_conflict'

    app.state.joint_plan_workflow.tick()
    state = store.project(owner, project_id)
    assert len(state['versions']) == 3
    assert state['versions'][0] == base
    assert state['versions'][-1]['id'] != base['id']
    assert state['versions'][-1]['refinement'] == expected
    assert state['operation']['refinement'] == expected
    assert state['head_version_id'] is None and current_project()['scenes'] == []
    assert gateway.submits == 3 and original['id'] != operation['id']


def test_joint_plan_refinement_rejects_a_foreign_or_stale_candidate(env):
    client, app, gateway, project = env
    owner, project_id = 'local-developer', project['id']
    store = app.state.joint_plan_store
    assert start(client, project).status_code == 202
    app.state.joint_plan_workflow.tick()
    base = store.project(owner, project_id)['versions'][0]
    request = dict(version_id=base['id'], notes=['缩短第二段。'])
    other_project = client.post('/api/projects', json=dict(title='另一部视频', script='另一段旁白。')).json()
    response = start(client, other_project, 'wrong-project', refinement=request)
    assert response.status_code == 404

    with app.state.store.transaction() as db:
        changed = app.state.store._project(db, owner, project_id)
        changed['script'] = '项目的原稿已改变。'
        app.state.store._save(db, changed)
    assert start(client, project, 'old-revision', refinement=request).json()['detail']['code'] == 'revision_conflict'
    response = start(client, changed, 'stale-source', refinement=request)
    assert response.status_code == 409
    assert response.json()['detail']['code'] == 'joint_plan_stale'
    invalid = start(client, changed, 'blank-note', refinement=dict(request, notes=['   ']))
    assert invalid.status_code == 422 and invalid.json()['detail']['code'] == 'invalid_request'
    assert gateway.submits == 1 and len(store.project(owner, project_id)['versions']) == 1


@pytest.mark.parametrize('prefix', ('/api', '/api/v1'))
@pytest.mark.parametrize('value', (True, False))
def test_joint_plan_request_rejects_removed_field(env, prefix, value):
    client, _, gateway, project = env
    result = client.post(f'{prefix}/projects/{project["id"]}/joint-plan',
        json=dict(expected_revision=project['revision'], preserve_script=value),
        headers={'Idempotency-Key': 'removed-field'})
    assert result.status_code == 422
    assert result.json()['detail']['code'] == 'invalid_request'
    assert gateway.uploads == gateway.submits == 0


def store_retired_script_mode(app, operation_id):
    store = app.state.joint_plan_store
    with app.state.store.transaction() as db:
        operation = store._op(db, operation_id)
        operation['document']['preserve_script'] = True
        operation['input_sha256'] = digest(operation['document'])
        store._write_op(db, operation)
    return operation


def test_queued_joint_plan_migrates_to_topic_input(env):
    client, app, gateway, project = env
    operation_id = start(client, project).json()['id']
    previous = store_retired_script_mode(app, operation_id)
    migrated = JointPlanStore(app.state.store).operation(operation_id)
    assert 'preserve_script' not in migrated['document']
    assert migrated['input_sha256'] == digest(migrated['document']) != previous['input_sha256']
    assert migrated['status'] == 'queued'
    app.state.joint_plan_workflow.tick()
    assert gateway.submits == 1


@pytest.mark.parametrize('prior_budget', [600, 1800])
def test_new_joint_plan_has_sixty_minutes_and_replays_prior_deadline(env, prior_budget):
    client, app, _, project = env
    operation = start(client, project)
    assert operation.status_code == 202
    operation_id = operation.json()['id']
    store = app.state.joint_plan_store
    saved = store.operation(operation_id)
    assert saved['deadline_at'] - saved['created_at'] == 3600
    assert client.get(f'/api/projects/{project["id"]}/joint-plan').json()['planning_timeout_seconds'] == 3600

    with app.state.store.transaction() as db:
        saved['deadline_at'] = saved['created_at'] + prior_budget
        store._write_op(db, saved)
        old_hash = digest(dict(project_id=project['id'], timeout=prior_budget,
            request=dict(expected_revision=project['revision'], brief=dict(audience='', goal='', tone='conversational'),
                         instruction='')))
        db.execute('UPDATE joint_plan_operations SET request_hash=? WHERE id=?', (old_hash, operation_id))
    replay = start(client, project)
    assert replay.status_code == 202 and replay.json()['id'] == operation_id
    assert store.operation(operation_id)['deadline_at'] == saved['deadline_at']


def test_completed_joint_plan_archives_exact_execution(env):
    client, app, _, project = env
    operation_id = start(client, project).json()['id']
    app.state.joint_plan_workflow.tick()
    previous = store_retired_script_mode(app, operation_id)
    assert previous['status'] == 'completed'
    store = JointPlanStore(app.state.store)
    migrated = store.operation(operation_id)
    assert 'preserve_script' not in migrated['document']
    assert migrated['input_sha256'] == previous['input_sha256']
    assert migrated['version_id'] == previous['version_id']
    with app.state.store.transaction() as db:
        archived = db.execute('SELECT document FROM joint_plan_execution_archive WHERE operation_id=?',
                              (operation_id,)).fetchone()
    assert json.loads(archived['document']) == previous
    assert JointPlanStore(app.state.store).operation(operation_id) == migrated
    assert 'preserve_script' not in client.get(f'/api/projects/{project["id"]}/joint-plan').json()


def test_migration_waits_for_a_submitted_joint_plan(env):
    client, app, gateway, project = env
    gateway.lose_response = True
    operation_id = start(client, project).json()['id']
    app.state.joint_plan_workflow.tick()
    submitted = store_retired_script_mode(app, operation_id)
    assert submitted['submit_attempted'] is True and not submitted['job_id']
    with pytest.raises(ServiceError, match='joint_plan_legacy_execution_active'):
        JointPlanStore(app.state.store)
    assert app.state.joint_plan_store.operation(operation_id) == submitted


def adopt(client, app, project, candidate):
    current = app.state.store.project('local-developer', project['id'])
    return client.post(f'/api/projects/{project["id"]}/joint-plan/adopt', json=dict(
        expected_revision=current['revision'], version_id=candidate['id'], expected_head_version_id=None))


class EditorialGateway:
    profile = 'video.joint-plan-editorial-review.v1'
    profile_revision = '1'

    def __init__(self, verdict, lose_response=False):
        self.verdict = verdict
        self.lose_response = lose_response
        self.jobs = {}
        self.submits = 0

    def freeze_skill(self):
        import hashlib
        from agent_service.evaluation_skills import BINDING_SCHEMA, EDITORIAL_SKILL_ID, SOURCE_REPOSITORY
        from agent_service.profiles.video_joint_plan_editorial import BUNDLE_MANIFEST_SHA256
        files = {'SKILL.md': 'Editorial review', 'references/guidance.md': 'Use evidence'}
        manifest = [dict(path=path, bytes=len(value), sha256=hashlib.sha256(value.encode()).hexdigest())
                    for path, value in files.items()]
        skill = dict(schema=BINDING_SCHEMA, skill_id=EDITORIAL_SKILL_ID, content_version='test-1',
            source_repository=SOURCE_REPOSITORY, source_commit='a' * 40, catalog_sha256='b' * 64,
            package_sha256=digest(dict(skill_id=EDITORIAL_SKILL_ID, files=manifest)), provenance_sha256='c' * 64,
            framework_recipe_sha256=BUNDLE_MANIFEST_SHA256, file_manifest=manifest, files=files)
        return dict(skill, sha256=digest(skill))

    def document(self, brief, draft, skill):
        from video_workbench.joint_plan_editorial_gateway import JointPlanEditorialAgentGateway
        return JointPlanEditorialAgentGateway.document(brief, draft, skill)

    def upload(self, document):
        self.uploaded_document = document
        return dict(input_id=str(uuid4()), sha256=digest({
            key: value for key, value in document.items() if key != 'evaluation_skill_binding'}))

    def submit(self, operation_id, document, deadline_at, input_ref=None):
        assert document['draft']['shots'][0]['narration'] == '任务先进入队列。'
        assert document['brief']['goal'] == '理解队列'
        self.submits += 1
        job = dict(job_id=str(uuid4()), state='running')
        self.jobs[operation_id] = job
        if self.lose_response:
            raise ServiceError('service_timeout', 504)
        return job

    def lookup(self, operation_id):
        return self.jobs[operation_id]

    def poll(self, job_id):
        attempt_id = str(uuid4())
        return dict(job_id=job_id, state='completed', stop_proven=True,
            attempt=dict(attempt_id=attempt_id, fence=1), pins=dict(profile=self.profile, profile_revision='1'),
            stop_proof=dict(stop_proven=True, attempt_id=attempt_id, fence=1, request_sha256='a' * 64,
                result_sha256='b' * 64, resource_ids=['worker'], observed_at=1))

    def collect(self, job_id, checksum, document):
        from video_workbench.joint_plan_editorial_gateway import JointPlanEditorialAgentGateway
        from agent_service.profiles.video_joint_plan_editorial import OUTPUT_SCHEMA
        findings = [] if self.verdict == 'approve' else [dict(severity='blocking', category='pacing',
            shot_id='segment-0', evidence='任务先进入队列。', impact='旁白重复首镜画面', recommendation='压缩重复的解释')]
        result = dict(schema_version=OUTPUT_SCHEMA, input_sha256=checksum, skill_sha256=document['skill_sha256'],
                      review=dict(verdict=self.verdict, summary='评审意见', findings=findings))
        return JointPlanEditorialAgentGateway.result_validator(result, checksum, document)


def test_joint_plan_refinement_runs_editorial_and_resource_contracts(tmp_path):
    from test_resource_planning import ResourceGateway
    from video_workbench.resource_planning_gateway import ResourcePlanningAgentGateway

    editorial = EditorialGateway('approve')
    resources = ResourceGateway()
    resources.with_node = False
    app = create_app(db_path=tmp_path / 'refinement-review.db', local_mode=True, background=False,
        joint_plan_gateway=Gateway(), joint_plan_enabled=True, trusted_hosts={'testserver'},
        joint_plan_editorial_gateway=editorial, joint_plan_editorial_enabled=True,
        resource_planning_gateway=resources, resource_producer_catalog=lambda owner: [])
    workflow = app.state.joint_plan_workflow
    owner = 'local-developer'
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='任务旅程',
            script='任务先进入队列。执行器再处理任务。')).json()
        initial = start(client, project, brief=dict(goal='理解队列'), use_wikiskill=False)
        assert initial.status_code == 202, initial.text
        for _ in range(3):
            workflow.tick()
        source = workflow.store.project(owner, project['id'])['versions'][0]
        assert source['adoptable']

        notes = ['压缩第二段。 https://example.test/comment']
        project = app.state.store.project(owner, project['id'])
        metadata = dict(version_id=source['id'], notes=notes)
        refined = start(client, project, 'refine-with-sidecars', refinement=metadata, use_wikiskill=False)
        assert refined.status_code == 202, refined.text
        operation_id = refined.json()['id']
        workflow.tick()
        pending = workflow.store.operation(operation_id)
        assert pending['editorial_review']['status'] == 'pending' and 'resource_planning' not in pending
        workflow.tick()
        assert editorial.uploaded_document['brief']['refinement_notes'] == notes
        assert workflow.store.operation(operation_id)['resource_planning']['status'] == 'pending'
        workflow.tick()

        completed = workflow.store.operation(operation_id)
        child_input = completed['resource_planning']['document']
        assert child_input == resources.document
        assert ResourcePlanningAgentGateway.input_validator(child_input) == child_input
        assert child_input['joint_input']['refinement']['previous_plan']['scenes'] == source['result']['scenes']
        assert all('https://example.test/comment' not in scene['visual_description']
                   for scene in child_input['joint_result']['scenes'])
        candidate = workflow.store.version(owner, completed['version_id'])
        assert completed['status'] == 'completed' and candidate['adoptable']
        assert candidate['refinement'] == metadata and candidate['library_binding']['use_wikiskill'] is False
        assert candidate['editorial_review']['status'] == 'approved'
        assert candidate['resource_planning']['status'] == 'completed'
        assert editorial.submits == resources.submissions == 2


@pytest.mark.parametrize('verdict,resource,lose_response', [
    ('approve', False, False), ('approve', True, True), ('revise', True, False),
])
def test_independent_editorial_stage_controls_adoption_and_resource_dispatch(tmp_path, verdict, resource, lose_response):
    editorial = EditorialGateway(verdict, lose_response)
    app = create_app(db_path=tmp_path / 'review.db', local_mode=True, background=False,
        joint_plan_gateway=Gateway(), joint_plan_enabled=True, trusted_hosts={'testserver'},
        joint_plan_editorial_gateway=editorial, joint_plan_editorial_enabled=True,
        resource_planning_gateway=object() if resource else None)
    workflow = app.state.joint_plan_workflow
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='任务旅程',
            script='任务先进入队列。执行器再处理任务。', style='清晰图解')).json()
        request = start(client, project, brief=dict(audience='成人', goal='理解队列', tone='conversational'),
                        use_wikiskill=False)
        assert request.status_code == 202, request.text
        operation_id = request.json()['id']
        workflow.tick()
        version_id = workflow.store.operation(operation_id)['version_id']
        pending = workflow.store.version('local-developer', version_id)
        assert pending['editorial_review']['status'] == 'pending'
        assert pending['adoptable'] is False
        assert 'resource_planning' not in workflow.store.operation(operation_id)
        assert adopt(client, app, project, pending).status_code == 409
        workflow.tick()
        if lose_response:
            assert workflow.store.operation(operation_id)['editorial_review']['status'] == 'submission_unknown'
            workflow.tick()
        assert editorial.submits == 1
        finished = workflow.store.version('local-developer', version_id)
        review = finished['editorial_review']
        assert review['status'] == ('approved' if verdict == 'approve' else 'revision_required')
        assert review['skill']['source_commit'] == 'a' * 40
        assert review['report']['verdict'] == verdict
        assert review['draft_sha256'] == digest(finished['result'])
        assert review['report_sha256'] == digest(review['report'])
        assert ('resource_planning' in workflow.store.operation(operation_id)) == (verdict == 'approve' and resource)
        allowed = verdict == 'approve' and not resource
        assert finished['adoptable'] == allowed
        response = adopt(client, app, project, finished)
        assert response.status_code == (200 if allowed else 409), response.text
@pytest.mark.parametrize('instruction,scope_fits,continuity_fits', [
    ('请保留原稿。', True, True),
    ('字' * 1800, True, False),
    ('字' * 2000, False, False),
])
def test_planner_freezes_optional_guidance_after_knowledge_matching(
        env, monkeypatch, instruction, scope_fits, continuity_fits):
    client, app, _, project = env
    matched = []

    def record_matching(document, owner, domains, *, snapshots=None):
        matched.append(document['instruction'])
        return []

    monkeypatch.setattr(app.state.store, 'add_narrative_references', record_matching)
    response = start(client, project, instruction=instruction)
    assert response.status_code == 202
    operation_id = response.json()['id']
    store = app.state.joint_plan_store
    op = store.operation(operation_id)
    assert matched == [instruction]
    assert 'preserve_script' not in op['document']
    frozen = op['document']['instruction']
    assert frozen.startswith(instruction) and len(frozen) <= 2000
    assert ('关键条件不符时跳过' in frozen) is scope_fits
    assert ('标出原镜号和可复用的布置、地标与光向' in frozen) is continuity_fits
    if scope_fits:
        assert '核对技法的适用条件、失效边界、代价和案例的证据范围' in frozen
        assert '需要调整时写明改法和待验证点' in frozen
    else:
        assert frozen == instruction
    assert op['input_sha256'] == digest(op['document'])
    endpoint = f'/api/projects/{project["id"]}/joint-plan'
    assert client.get(endpoint).json()['instruction'] == instruction
    replay = start(client, project, instruction=instruction)
    assert replay.status_code == 202 and replay.json()['id'] == operation_id
    assert store.operation(operation_id)['document']['instruction'] == frozen
    assert matched == [instruction]


def test_rag_joint_plan_pins_relevant_whole_script_case(env, monkeypatch):
    client, app, gateway, project = env
    case = dict(source_id='gpu-explainer', source_title='GPU 和 CPU 到底哪里不一样',
        source_url='https://www.bilibili.com/video/BV1abc12345A/',
        source_href='/dev/scripts/?view=sources&id=gpu-explainer',
        analysis_id='gpu-analysis', analysis_sha256='a' * 64, transcript_revision=2,
        chapters=[dict(id='chapter-1', title='先给速度反差'), dict(id='chapter-2', title='走完一次生成'),
                  dict(id='chapter-3', title='拆解读写耗时')], setup_payoffs=[],
        reuse=[dict(principle='先给出同一任务的反差，再固定任务规模、拆开各环节的耗时。',
            how_to_apply='用同一个模型的同一个字作为共同参照，检验哪一步解释了差距。',
            limitations='如果两条路径的内容不同，单个比例不能归因。',
            chapter_ids=['chapter-1', 'chapter-3'])])
    unrelated = dict(case, source_id='unrelated', source_title='用色温组织画面',
        reuse=[dict(principle='用冷暖色突出材质。', how_to_apply='用柔和的光线区分背景。',
                    limitations='只有具备统一布光时适用。')])
    release = dict(id='script-v5', sequence=5, sha256='b' * 64, targets=[],
        content=dict(whole_scripts=[unrelated, case]))

    class Library:
        snapshots = 0

        def narrative_snapshots(self, owner, domains):
            self.snapshots += 1
            assert domains == ('script', 'storyboard')
            return {'script': (release, ()), 'storyboard': (None, ())}

        def search_skills(self, *args, **kwargs):
            return []

        def planning_release_metadata(self, owner):
            return {'script': dict(sequence=release['sequence'], id=release['id'],
                                   technique_count=0, whole_script_count=2), 'storyboard': None}

    library = Library()
    monkeypatch.setattr(app.state.store, 'narrative_library', library)
    monkeypatch.setattr(app.state.joint_plan_store, 'narrative_attribution', True)
    brief = dict(goal='同一个问题怎样随证据改变，如何核对答案。')
    instruction = '用同一问题和两份版本资料做视觉对照。'
    submitted = start(client, project, brief=brief, instruction=instruction)
    assert submitted.status_code == 202, submitted.text
    operation_id = submitted.json()['id']
    expected = dict(release_id='script-v5', release_sequence=5, release_sha256='b' * 64,
        cases=[{key: value for key, value in case.items() if key not in {'chapters', 'setup_payoffs', 'reuse'}}])
    expected['cases'][0]['matched_goals'] = ['围绕同一参照比较差异', '逐步讲清作用机制', '检验证据与结论的适用范围']
    assert submitted.json()['whole_script_references'] == expected
    frozen = app.state.joint_plan_store.operation(operation_id)
    assert frozen['document']['project']['script'] == project['script']
    assert frozen['document']['project']['style'] == project['style']
    assert frozen['document']['instruction'].startswith(instruction)
    assert case['reuse'][0]['principle'] in frozen['document']['instruction']
    assert '第1章「先给速度反差」→第2章「走完一次生成」→第3章「拆解读写耗时」' in frozen['document']['instruction']
    assert case['source_url'] not in frozen['document']['instruction']
    assert unrelated['source_title'] not in frozen['document']['instruction']
    assert frozen['document']['narrative_wikiskill_sources'] == [
        dict(id=case['analysis_id'], library='whole_script', title=case['source_title'])]
    assert frozen['input_sha256'] == digest(frozen['document'])

    # Advance the active release before upload. The request must still use the recorded edition.
    release['id'] = 'script-v6'
    release['sequence'] = 6
    assert start(client, project, brief=brief, instruction=instruction).json()['whole_script_references'] == expected
    assert library.snapshots == 1
    app.state.joint_plan_workflow.tick()
    response = client.get(f'/api/projects/{project["id"]}/joint-plan').json()
    assert gateway.submits == 1
    assert response['instruction'] == instruction
    assert response['planning_narrative_releases'] == {
        'script': dict(sequence=6, id='script-v6', technique_count=0, whole_script_count=2),
        'storyboard': None,
    }
    assert response['operation']['whole_script_references'] == expected
    assert response['versions'][0]['whole_script_references'] == expected


def test_empty_project_can_plan_before_any_storyboard_then_explicitly_adopt(env):
    client, app, gateway, project = env
    assert client.get('/api/session').json()['joint_plan_configured'] is True
    response = start(client, project)
    assert response.status_code == 202
    app.state.joint_plan_workflow.tick()
    state = client.get(f'/api/projects/{project["id"]}/joint-plan').json()
    assert state['operation']['status'] == 'completed'
    assert 'preserve_script' not in state
    candidate = state['versions'][0]
    assert candidate['adoptable'] and not candidate['stale']
    assert app.state.store.project('local-developer', project['id'])['scenes'] == []
    result = adopt(client, app, project, candidate)
    assert result.status_code == 200
    adopted = result.json()
    assert len(adopted['scenes']) == 2
    assert ''.join(s['narration'] for s in adopted['scenes']) == project['script']
    assert all(s['head_version_id'] is None and s['head_audio_version_id'] is None for s in adopted['scenes'])
    assert all(s['joint_plan']['expression'] in visual_generation_description(s) for s in adopted['scenes'])
    assert all('跨段衔接意图' in visual_generation_description(s) for s in adopted['scenes'])
    assert not app.state.joint_plan_store.project('local-developer', project['id'])['head_stale']
    assert gateway.submits == 1
    assert app.state.store.active_operations() == []
    assert app.state.store.active_audio_operations() == []


def test_adoption_freezes_edited_objective_as_new_version_without_mixing_adjacent_shots(env):
    client, app, gateway, project = env
    path = f'/api/v1/projects/{project["id"]}/joint-plan'
    assert start(client, project).status_code == 202
    app.state.joint_plan_workflow.tick()
    original = client.get(path).json()['versions'][0]
    first, second = original['result']['scenes']
    edited = dict(first['communication_objective'], understanding='理解任务为何进入队列')
    current = app.state.store.project('local-developer', project['id'])
    body = dict(expected_revision=current['revision'], version_id=original['id'], expected_head_version_id=None)
    incompatible = dict(edited, narration_excerpt=second['narration'])
    rejected = client.post(path + '/adopt', json=dict(body,
        communication_objectives={first['segment_id']: incompatible}))
    assert rejected.status_code == 422, rejected.json()
    assert len(client.get(path).json()['versions']) == 1

    response = client.post(path + '/adopt', json=dict(body,
        communication_objectives={first['segment_id']: edited}))
    assert response.status_code == 200, response.json()
    adopted = response.json()
    state = client.get(path).json()
    versions = {row['id']: row for row in state['versions']}
    active = versions[state['head_version_id']]
    assert active['id'] == adopted['joint_plan']['version_id'] != original['id']
    assert active['source_version_id'] == original['id']
    assert versions[original['id']]['result']['scenes'] == [first, second]
    objectives = [edited, second['communication_objective']]
    assert [scene['joint_plan']['communication_objective'] for scene in adopted['scenes']] == objectives
    from video_workbench.production_film_context import freeze_production_inputs
    from video_workbench.production_run_store import ProductionRunStore
    frozen = freeze_production_inputs(app.state.store, adopted, film_aware=True)
    run = dict(project_id=project['id'], joint_plan_version_id=active['id'], binding_sha256=digest(frozen),
        continuity_schema='video.film-context.v1', frozen=frozen,
        items=[dict(scene_id=scene['id'], audio_seconds=2,
                    audio_version_id=f'audio-{i}', audio_sha256='0' * 64)
               for i, scene in enumerate(adopted['scenes'])])
    ProductionRunStore._freeze_film(run)
    assert [shot['joint_plan']['communication_objective'] for shot in run['frozen']['scenes']] == objectives
    assert all('communication_objective' not in shot for shot in run['film']['scenes'])
    assert run['film_sha256'] == digest(run['film'])
    assert [shot['narration'] for shot in run['film']['scenes']] == [first['narration'], second['narration']]
    assert gateway.submits == 1


def test_old_planner_result_without_objectives_can_still_validate():
    from agent_service.profiles.video_joint_plan_contract import validate_joint_plan_result
    doc = dict(schema_version='video-joint-plan-input.v1',
        project=dict(title='队列', script='先进入队列。', style='', voice='voice'),
        scenes=[], brief=dict(audience='', goal='', tone='precise'), instruction='',
        method_delivery=None, allowed_engines=['html-svg'])
    result = proposal(doc, digest(doc))
    assert 'communication_objective' not in validate_joint_plan_result(result, digest(doc), doc)['scenes'][0]
    current = dict(doc, require_communication_objectives=True)
    result['input_sha256'] = digest(current)
    with pytest.raises(ServiceError, match='joint_plan_shot_objective_invalid'):
        validate_joint_plan_result(result, digest(current), current)


def test_restructure_keeps_historical_media_and_archives_original_scenes(env):
    client, app, _, project = env
    store = app.state.store
    project = store.save_scene('local-developer', project['id'], dict(title='旧结构',
        narration=project['script'], visual_description='旧卡片', duration_seconds=15, format='svg'))
    old_id = project['scenes'][0]['id']
    op = store.start('local-developer', project['id'], 'scene', {'expected_revision': project['revision']},
                     'historical-static', scene_id=old_id)
    source = '<svg xmlns="http://www.w3.org/2000/svg"><text>历史画面</text></svg>'
    store.complete(op['id'], dict(format='svg', source=source, summary='旧画面'))
    project = store.project('local-developer', project['id'])
    media_id = project['scenes'][0]['versions'][0]['id']
    assert start(client, project).status_code == 202
    app.state.joint_plan_workflow.tick()
    candidate = app.state.joint_plan_store.project('local-developer', project['id'])['versions'][0]
    result = adopt(client, app, project, candidate)
    assert result.status_code == 200
    assert old_id not in [s['id'] for s in result.json()['scenes']]
    assert store.version('local-developer', media_id)['source'] == source
    with store.transaction() as db:
        archived = json.loads(db.execute('SELECT document FROM joint_plan_adoptions').fetchone()[0])
        assert archived['scenes'][0]['id'] == old_id
        assert archived['scenes'][0]['versions'][0]['id'] == media_id
    with pytest.raises(ServiceError) as error:
        store.version('other-owner', media_id)
    assert error.value.status == 404


def test_input_change_blocks_old_candidate_and_keeps_scene_direction_binding(env):
    client, app, _, project = env
    assert start(client, project).status_code == 202
    app.state.joint_plan_workflow.tick()
    candidate = app.state.joint_plan_store.project('local-developer', project['id'])['versions'][0]
    with app.state.store.transaction() as db:
        changed = app.state.store._project(db, 'local-developer', project['id'])
        changed['script'] += '这是后来增加的内容。'
        app.state.store._save(db, changed)
    response = adopt(client, app, project, candidate)
    assert response.status_code == 409
    assert response.json()['detail']['code'] == 'joint_plan_stale'
    assert app.state.joint_plan_store.project('local-developer', project['id'])['versions'][0]['stale']


def test_one_paid_submit_survives_lost_response_and_idempotent_replay(env):
    client, app, gateway, project = env
    gateway.lose_response = True
    first = start(client, project)
    assert first.status_code == 202
    replay = start(client, project)
    assert replay.json()['id'] == first.json()['id']
    app.state.joint_plan_workflow.tick()
    assert app.state.joint_plan_store.operation(first.json()['id'])['error'] == 'submission_uncertain'
    app.state.joint_plan_workflow.tick()
    assert gateway.submits == gateway.uploads == 1
    assert app.state.joint_plan_store.operation(first.json()['id'])['status'] == 'completed'


def test_cancel_before_submit_never_calls_agent(env):
    client, app, gateway, project = env
    operation = start(client, project).json()
    assert client.post(f'/api/joint-plan-operations/{operation["id"]}/cancel').status_code == 200
    app.state.joint_plan_workflow.tick()
    assert gateway.submits == gateway.uploads == 0
    state = app.state.joint_plan_store.project('local-developer', project['id'])
    assert state['operation']['status'] == 'cancelled' and not state['versions']


def test_adoption_blocks_pending_project_render_without_partial_scene_write(env):
    client, app, _, project = env
    start(client, project)
    app.state.joint_plan_workflow.tick()
    candidate = app.state.joint_plan_store.project('local-developer', project['id'])['versions'][0]
    with app.state.store.transaction() as db:
        db.execute('INSERT INTO video_renders VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                   ('render-busy', 'local-developer', project['id'], 'busy', 'hash',
                    json.dumps({'status': 'queued'}), '{}', None))
    response = adopt(client, app, project, candidate)
    assert response.status_code == 409
    assert response.json()['detail']['code'] == 'render_in_progress'
    assert app.state.store.project('local-developer', project['id'])['scenes'] == []


def test_published_method_delivery_is_durable_and_bound_before_agent_upload(env, tmp_path):
    client, app, gateway, project = env
    catalogs = []
    def catalog(owner):
        catalogs.append(owner)
        return []
    adapter = MethodProductionAdapter(catalog, lambda *args: pytest.fail('empty shortlist must not fetch'),
                                      ledger_path=tmp_path / 'freezes.db')
    app.state.joint_plan_workflow.method_adapter = adapter
    operation = start(client, project).json()
    app.state.joint_plan_workflow.tick()
    durable = app.state.joint_plan_store.operation(operation['id'])
    delivery = durable['document']['method_delivery']
    assert durable['method_prepared'] is True
    assert delivery['consumer_id'] == 'video-joint-plan:' + operation['id']
    assert delivery['allowed_engines'] == ['html-svg']
    assert durable['input_ref']['sha256'] == durable['input_sha256'] == digest(durable['document'])
    candidate = app.state.joint_plan_store.project('local-developer', project['id'])['versions'][0]
    assert candidate['result']['method_decision'] == dict(delivery_sha256=delivery['sha256'], decisions=[])
    assert catalogs == ['local-developer'] and gateway.submits == 1


def test_csrf_owner_and_disabled_admission_do_not_create_hidden_work(tmp_path, monkeypatch):
    monkeypatch.setenv('SERVICE_AUTH_ISSUER', 'https://id.example.invalid')
    gateway = Gateway()
    app = create_app(db_path=tmp_path / 'db', background=False, joint_plan_gateway=gateway,
                     joint_plan_enabled=True, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-Forwarded-User'] = 'alice'
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='队列', script='任务先排队。')).json()
        csrf = client.headers.pop('X-CSRF-Token')
        assert start(client, project).status_code == 403
        client.headers['X-CSRF-Token'] = csrf
        operation = start(client, project).json()
        client.headers['X-Forwarded-User'] = 'bob'
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        assert client.get(f'/api/projects/{project["id"]}/joint-plan').status_code == 404
        assert client.post(f'/api/joint-plan-operations/{operation["id"]}/cancel').status_code == 404
        app.state.joint_plan_workflow.enabled = False
        assert start(client, project, key='disabled-new-plan').status_code == 503
        assert gateway.submits == 0
