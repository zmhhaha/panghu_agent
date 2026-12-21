"""Offline M3 checks at the HTTP and real film-store boundaries."""
import json
from copy import deepcopy
from hashlib import sha256
from uuid import uuid4
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError, digest
from agent_service.profiles import video_animation_film_module_mixed_contract as contract
from agent_service.skill_tool_evidence import SkillToolObserver
from video_workbench import canvas_candidates, canvas_review
from video_workbench.art_agent import ArtAgent
from video_workbench.direction_studio import register_routes
from video_workbench.film_creation_workflow import FilmCreationWorkflow
from test_canvas_budget_integration import quota, usage
from test_canvas_commission import OWNER, children, env, setup_project
from test_canvas_review import evidence


def app_for(studio, owner=OWNER):
    app = FastAPI()

    @app.exception_handler(ServiceError)
    async def service_error(request, exc):
        return JSONResponse(status_code=exc.status, content={'detail': {'code': exc.code}})

    register_routes(app, studio, lambda: owner, lambda: owner, lambda key: key)
    return app


def grant():
    return dict(limits=quota(20, 40, 20, 100, 20000),
                final_review=quota(3, 6, 4, 26, 3660),
                recovery=quota(1, 2, 1, 2, 30),
                max_requests_per_task=2, max_output_tokens_per_request=1000)


def test_http_two_drafts_create_independent_real_operations(env):
    studio, pid, body = setup_project(env)
    guidance = '【保留】【补看】【修订】【技术阻断】'
    binding = {'files': {'references/guidance.md': guidance}, 'catalog_sha256': 'a' * 64}
    studio.studies.agent = SimpleNamespace(bind=lambda *args: SimpleNamespace(binding=binding),
                                          gateway=SimpleNamespace(task_timeout_seconds=30))
    body.update(approve_review=True, canvas_candidates=2, canvas_budget=grant())
    root = f'/api/v1/projects/{pid}/directions'
    with TestClient(app_for(studio)) as client:
        response = client.post(root, json=body, headers={'Idempotency-Key': 'm3-create'})
        assert response.status_code == 202, response.text
        job = response.json()
        again = client.post(root, json=body, headers={'Idempotency-Key': 'm3-create'})
        assert again.status_code == 202 and again.json()['id'] == job['id']
        assert len(job['canvas_candidates']['items']) == 2
        assert studio.step()
        operations = children(env, 'film_module_operations')
        assert len(operations) == 2, studio.list(OWNER, pid)
        docs = [op['document']['core_task'] for op in operations]
        assert len({op['request_key'] for op in operations}) == 2
        assert len({doc['target']['namespace'] for doc in docs}) == 2
        assert all(doc['constraints']['canvas_candidate'] == 'draft' for doc in docs)
        assert all(not doc.get('base_module') for doc in docs)
        assert docs[0]['film_context'] == docs[1]['film_context']
        with env.store.transaction() as db:
            saved = json.loads(db.execute('SELECT document FROM film_directions WHERE id=?', (job['id'],)).fetchone()[0])
        assert saved['canvas_candidates']['items'][0]['commission']['request_key'] != saved['canvas_candidates']['items'][1]['commission']['request_key']


def test_http_insufficient_final_reserve_rejected_before_any_author(env):
    studio, pid, body = setup_project(env)
    studio.studies.agent = SimpleNamespace(gateway=SimpleNamespace(task_timeout_seconds=30))
    authorization = grant()
    authorization['final_review']['tasks'] = 2
    body.update(approve_review=True, canvas_candidates=2, canvas_budget=authorization)
    with TestClient(app_for(studio)) as client:
        response = client.post(f'/api/v1/projects/{pid}/directions', json=body,
                               headers={'Idempotency-Key':'insufficient-final'})
        assert response.status_code == 403
        assert response.json()['detail']['code'] == 'canvas_candidates_final_budget_required'
    assert not children(env, 'film_module_operations')


def test_http_drafts_review_selection_and_promotion(env, monkeypatch):
    studio, pid, body = setup_project(env)
    guidance = '【保留】【补看】【修订】【技术阻断】'
    binding = {'files': {'references/guidance.md': guidance}, 'catalog_sha256': 'a' * 64}
    studio.studies.agent = SimpleNamespace(bind=lambda *args: SimpleNamespace(binding=binding),
                                          gateway=SimpleNamespace(task_timeout_seconds=30))
    ArtAgent(env.store, None)
    views = {}

    class Boundary:
        profile = 'video.animation-film-module.v2'
        profile_revision = '2'
        def __init__(self): self.client = self
        def preflight(self, *args): return None
        def for_profile_revision(self, *args): return self
        def with_model_limits(self, *args): return self
        def character_views(self, key): return deepcopy(views[key])
        def get_job(self, key): return usage(key)

    studio.film = FilmCreationWorkflow(env.creation, Boundary(), env.adapter, object(), enabled=True,
                                       render_readiness=lambda: True)
    monkeypatch.setattr(canvas_candidates, 'validate_binding', lambda binding, **kwargs: binding)
    monkeypatch.setattr(canvas_review, 'validate_binding', lambda binding, **kwargs: binding)
    calls = []
    def execute(self, mode, prompt, task, image):
        name = 'review-' + str(len(calls))
        calls.append((name, task))
        result = dict(summary='【风格评分 3/3/3】成立', passed=True, issues=[])
        receipt = dict(job_id=name, operation_id=name, mode=mode, skill_sha256='a'*64, result_sha256=digest(result),
                       model_image_evidence={'images':[dict(model_request_completed=True, media_type='image/png', sha256=sha256(image).hexdigest())]},
                       usage_receipt=usage(name))
        with env.store.transaction() as db:
            db.execute('INSERT INTO art_studio_calls VALUES(?,?,?,?,?,?,?,?,?)',
                       (name,self.study,mode,'b'*64,'a'*64,name,'completed',digest(result),digest(receipt)))
        return result, receipt
    from video_workbench.art_agent import Commission
    monkeypatch.setattr(Commission, 'execute', execute)
    body.update(approve_review=True, canvas_candidates=2, canvas_budget=grant())
    root = f'/api/v1/projects/{pid}/directions'
    with TestClient(app_for(studio)) as client:
        response = client.post(root, json=body, headers={'Idempotency-Key': 'm3-full'})
        assert response.status_code == 202, response.text
        job_id = response.json()['id']
        assert studio.step()
        for n, op in enumerate(children(env, 'film_module_operations')):
            doc = env.creation.prepare_module(op['id'], env.adapter)['document']
            ns = doc['target']['namespace']
            actor = f'modules/{ns}/art/character.mjs'
            entry = f'modules/{ns}/entry.mjs'
            source = f'export function draw(ctx,frame){{ctx.fillRect({n+5},5,8,8)}}'
            module = dict(schema=contract.MODULE_SCHEMA, module_id=ns, namespace=ns, role='scene',
                scene_id=doc['scene']['scene_id'], film_sha256=doc['film_context']['film_sha256'],
                engine='canvas', entry=entry,
                files={entry: "import {draw} from './art/character.mjs'; export function mount(){}; export function renderAt(){}; export function dispose(){}", actor: source},
                lifecycle=deepcopy(contract.LIFECYCLE), assets=[], states=dict(entry={}, exit={}))
            raw = dict(schema=contract.RESULT_SCHEMA, input_sha256=digest(doc), module=module,
                strategy=dict(description='Synthetic draft', tradeoffs='Offline'), incoming_boundary=None,
                skill_decisions=[], rendering_selection=dict(primary_engine='canvas',
                techniques=[dict(engine='canvas', purpose='Draw character')], reason='Canvas'))
            delivery = env.adapter.freeze(OWNER, 'video-film-module:'+op['id'], op['document']['core_task'], ['canvas'])
            proof = SkillToolObserver(delivery['catalog'], delivery['packages'], input_sha256=digest(doc)).finish(str(uuid4()))
            result = contract.normalize_agent_result(raw, doc, tool_evidence_sha256=proof['sha256'])
            name = 'author-'+str(n)
            env.creation.update_operation('module', op['id'], job_id=name)
            completed = env.creation.complete_module(op['id'], dict(result=result, evidence=proof, skill_delivery=delivery))
            package = env.creation.module_package(OWNER, completed['version_id'])
            sample = evidence(dict(job_id=name, input_sha256=digest(doc)), {'motion':[0]})
            sample['source_sha256'] = package['result']['module']['files_sha256'][actor]
            for view in sample['views']: view['source_sha256'] = sample['source_sha256']
            views[name] = sample
        for _ in range(8):
            with env.store.transaction() as db:
                db.execute('UPDATE film_directions SET next_check=0 WHERE id=?', (job_id,))
            assert studio.step()
            state, = studio.list(OWNER, pid)
            assert state['status'] != 'failed', state.get('error')
            if state['phase'] == 'canvas_candidate_selection': break
        assert state['phase'] == 'canvas_candidate_selection', state
        candidates = state['canvas_candidates']['items']
        assert len(calls) == 4 and sum(task == {} for _, task in calls) == 2
        assert all(c['review']['passed'] for c in candidates)
        url = root+'/'+job_id+'/canvas/candidates/selection'
        selection = dict(approve=True, candidate_id=candidates[1]['id'], rejected_ids=[candidates[0]['id']],
                         selection_sha256=state['canvas_candidates']['selection_sha256'])
        with env.store.transaction() as db:
            frozen_job = json.loads(db.execute('SELECT document FROM film_directions WHERE id=?', (job_id,)).fetchone()[0])
        chosen_child = next(c for c in frozen_job['canvas_candidates']['items'] if c['id'] == candidates[1]['id'])
        key = chosen_child['author_job']
        original_views = deepcopy(views[key])
        views[key]['output_sha256'] = '0'*64
        assert client.post(url, json=selection, headers={'Idempotency-Key':'changed-evidence'}).status_code == 409
        views[key] = original_views
        assert client.post(url, json=dict(selection, selection_sha256='0'*64),
                           headers={'Idempotency-Key':'stale'}).status_code == 409
        sheet_url = root+'/'+job_id+'/canvas/candidates/'+candidates[0]['id']+'/blind.png'
        sheet = client.get(sheet_url)
        assert sheet.status_code == 200 and sheet.content.startswith(b'\x89PNG')
        with TestClient(app_for(studio, 'another-owner')) as outsider:
            assert outsider.get(sheet_url).status_code == 404
            assert outsider.post(url, json=selection, headers={'Idempotency-Key':'outsider'}).status_code == 404
        invalid = dict(selection, rejected_ids=[candidates[1]['id']])
        assert client.post(url, json=invalid, headers={'Idempotency-Key':'bad'}).status_code == 409
        rejection = dict(approve=False, candidate_id=None, rejected_ids=[candidates[0]['id']],
                         selection_sha256=state['canvas_candidates']['selection_sha256'])
        rejected = client.post(url, json=rejection, headers={'Idempotency-Key':'reject'})
        assert rejected.status_code == 202, rejected.text
        assert client.post(url, json=rejection, headers={'Idempotency-Key':'reject'}).status_code == 202
        selection['selection_sha256'] = rejected.json()['canvas_candidates']['selection_sha256']
        chosen = client.post(url, json=selection, headers={'Idempotency-Key':'choose'})
        assert chosen.status_code == 202, chosen.text
        assert chosen.json()['canvas_candidates']['selected_id'] == candidates[1]['id']
        assert client.post(url, json=selection, headers={'Idempotency-Key':'choose'}).status_code == 202
        assert client.post(url, json=selection, headers={'Idempotency-Key':'other'}).status_code == 409
        studio.canvas_candidates_enabled = False
        assert client.post(root, json=body, headers={'Idempotency-Key':'m3-full'}).json()['id'] == job_id
        assert client.post(url, json=rejection, headers={'Idempotency-Key':'reject'}).status_code == 202
        assert client.post(url, json=selection, headers={'Idempotency-Key':'choose'}).status_code == 202
        with env.store.transaction() as db:
            replayed_job = json.loads(db.execute('SELECT document FROM film_directions WHERE id=?', (job_id,)).fetchone()[0])
        assert replayed_job['canvas_candidates']['original_commission'] == frozen_job['canvas_candidates']['original_commission']
        for _ in range(2):
            with env.store.transaction() as db:
                db.execute('UPDATE film_directions SET next_check=0 WHERE id=?', (job_id,))
            assert studio.step()
        operations = children(env, 'film_module_operations')
        assert len(operations) == 3
        promoted = next(op for op in operations if op['request'].get('base_module_version_id'))
        assert promoted['request']['base_module_version_id'] == candidates[1]['version_id']
        assert promoted['document']['core_task']['constraints']['canvas_candidate'] == 'promotion'
        doc = env.creation.prepare_module(promoted['id'], env.adapter)['document']
        parent = env.creation.module_package(OWNER, candidates[1]['version_id'])
        module = deepcopy(parent['result']['module'])
        module.pop('files_sha256')
        raw = dict(schema=contract.RESULT_SCHEMA, input_sha256=digest(doc), module=module,
            strategy=dict(description='Synthetic promoted character', tradeoffs='Offline'), incoming_boundary=None,
            skill_decisions=[], rendering_selection=dict(primary_engine='canvas',
            techniques=[dict(engine='canvas', purpose='Draw character')], reason='Canvas'))
        delivery = env.adapter.freeze(OWNER, 'video-film-module:'+promoted['id'], promoted['document']['core_task'], ['canvas'])
        proof = SkillToolObserver(delivery['catalog'], delivery['packages'], input_sha256=digest(doc)).finish(str(uuid4()))
        result = contract.normalize_agent_result(raw, doc, tool_evidence_sha256=proof['sha256'])
        env.creation.update_operation('module', promoted['id'], job_id='promoted-author')
        done = env.creation.complete_module(promoted['id'], dict(result=result, evidence=proof, skill_delivery=delivery))
        package = env.creation.module_package(OWNER, done['version_id'])
        actor = 'modules/'+doc['target']['namespace']+'/art/character.mjs'
        sample = evidence(dict(job_id='promoted-author', input_sha256=digest(doc)), doc['art_direction']['character_windows'])
        sample['source_sha256'] = package['result']['module']['files_sha256'][actor]
        for view in sample['views']: view['source_sha256'] = sample['source_sha256']
        views['promoted-author'] = sample
        for _ in range(5):
            with env.store.transaction() as db:
                db.execute('UPDATE film_directions SET next_check=0 WHERE id=?', (job_id,))
            assert studio.step()
            state, = studio.list(OWNER, pid)
            assert state['status'] != 'failed', state.get('error')
            if state['status'] == 'awaiting_review': break
        assert state['status'] == 'awaiting_review' and state['canvas_review']['passed'], state
