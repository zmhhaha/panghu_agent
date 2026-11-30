"""Real SQLite/WAV/packages/assembly custody; no live model or media rendering."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.app import create_app
from video_workbench.film_creation_workflow import FilmCreationWorkflow
from video_workbench.film_source_runtime_admission_export_settings import FilmRecordedExportSettings
from video_workbench.production_export_retry import source_document, verify, validate_child_request
from video_workbench.production_run_store import ProductionRunStore, packed
from video_workbench.production_refinement_workflow import ProductionRefinementWorkflow
from test_film_source_runtime_recorded import env, recorded_bridge
from test_production_film_runs import children, OWNER
from test_production_module_preparation_resume import journal, snapshot


class SyntheticNarratedRenderer:
    """Nonmedia output exercises the real completion validator, not aesthetics."""
    def __init__(self):
        self.calls = []

    def render(self, snapshot, directory, **options):
        self.calls.append(options['operation_id'])
        data = b'synthetic-export-only-custody-not-a-media-file'
        path = Path(directory) / 'video.mp4'; path.write_bytes(data)
        count = snapshot['clock']['frame_count']
        return dict(path=str(path), sha256=hashlib.sha256(data).hexdigest(), bytes=len(data),
            snapshot_sha256=snapshot['sha256'], runtime_fingerprint=snapshot['runtime_fingerprint'],
            visual_mode='hyperframes-film', quality='draft', silent=False, contains_narration=True,
            subtitles=False, audio_sample_rate=48000, audio_channels=2, width=snapshot['width'],
            height=snapshot['height'], fps=24, video_codec='h264', audio_codec='aac',
            duration_seconds=count/24, expected_duration_seconds=count/24,
            film_export=dict(bundle_sha256=snapshot['bundle_sha256'], film_sha256=snapshot['film_sha256'],
                project_manifest_sha256=snapshot['project_manifest_sha256'], concatenated_scene_videos=False,
                clock=dict(fps=24, frame_count=count, sample_rate=48000, sample_count=count*2000),
                **{k:'b'*64 for k in ('export_receipt_sha256','capture_sha256','audio_mix_sha256',
                    'job_result_sha256','job_binding','admission_sha256')}))


@pytest.fixture
def continuation(recorded_bridge, monkeypatch):
    bridge = recorded_bridge; env = bridge.env; target = bridge.target_kwargs
    env.sequences = env.runs.sequence_store
    settings = bridge.settings
    env.creation.recorded_export = settings
    renderer = SyntheticNarratedRenderer()
    def forbidden(*args, **kwargs):
        pytest.fail('export-only continuation must not call an author, speech or the ordinary renderer/readiness')
    workflow = FilmCreationWorkflow(env.creation, SimpleNamespace(preflight=forbidden), env.adapter,
        SimpleNamespace(render=forbidden), enabled=True, render_readiness=forbidden,
        recorded_export_renderer=renderer, recorded_export_readiness=lambda: {'available':True})
    env.runs.film_creation = workflow
    monkeypatch.setattr(env.store, 'start_audio', forbidden)
    monkeypatch.setattr(workflow, 'start_module', forbidden)
    env.workflow = workflow; env.export_renderer = renderer
    env.request = dict(expected_revision=env.store.project(OWNER, bridge.source['project_id'])['revision'],
        timeout_seconds=3600, execution_mode='streaming-png-v2')
    return bridge


def retry(bridge, key='one-explicit-export-retry', **overrides):
    return bridge.env.runs.retry_export(OWNER, bridge.source['id'], dict(bridge.env.request, **overrides), key)


def restarted(env):
    return ProductionRunStore(env.store, env.joint, env.motion, env.production,
        film_creation=env.workflow, sequence_store=getattr(env, 'sequences', None))


def test_same_run_export_keeps_five_original_packages_and_wavs_and_survives_all_progress(continuation):
    bridge=continuation; env=bridge.env; source=bridge.source; before=snapshot(env)
    old=deepcopy(env.creation.operation('render', source['draft_render_id']))
    old_snapshot=env.creation.render_snapshot(old['id'])
    for _ in range(2):
        preflight=env.runs.export_retry_preflight(OWNER,source['id'])
        assert preflight['eligible'] is True and preflight['admission_readiness_checked'] is False
        assert preflight['maximum_timeout_seconds']==3600
        assert len(preflight['recordings'])==len(preflight['modules'])==5
    assert snapshot(env)==before
    queued=retry(bridge); receipt=queued['export_retries'][0]
    assert queued['id']==source['id'] and queued['status']=='queued' and queued['phase']=='draft'
    assert receipt['work_budget']==dict(new_recordings=0,new_scene_modules=0,reused_recordings=5,
        reused_scene_modules=5,whole_film_renders=1)
    assert receipt['source_run']==source and receipt['source_run_sha256']==digest(source)
    assert len({row['configuration_sha256'] for row in bridge.policy['source']['modules']})==2
    assert retry(bridge)==queued
    env.runs=restarted(env)
    env.runs.tick()
    current=journal(env,source['id'])
    renders=children(env,'film_render_operations')
    assert len(renders)==2 and current['draft_render_id']!=old['id']
    fresh=renders[-1]; frozen=env.creation.render_snapshot(fresh['id'])
    assert fresh['request']['timeout_seconds']==3600 and fresh['request']['execution_mode']=='streaming-png-v2'
    assert fresh['deadline_at']==fresh['created_at']+3600
    assert old['request']['timeout_seconds']==old_snapshot['timeout_seconds']==600
    assert fresh['configuration']==bridge.target_configuration
    assert current['film_creation_configuration']==source['film_creation_configuration']
    assert frozen['clock']['frame_count']==840 and len(frozen['recording_sha256'])==5
    assert frozen['module_sha256']==old_snapshot['module_sha256']
    assert frozen['recording_sha256']==old_snapshot['recording_sha256']
    with env.store.transaction() as db:
        assert verify(env.runs,db,current)['sha256']==receipt['sha256']
        assert source_document(current,receipt)==source
        validate_child_request(env.creation,db,OWNER,source['project_id'],fresh['request'],fresh['request_key'])
    env.workflow.tick()
    assert env.creation.operation('render',fresh['id'])['status']=='completed'
    env.runs.tick()
    completed=env.runs.get(OWNER,source['id'])
    assert completed['status']=='completed' and completed['review_status']=='not_reviewed'
    if hasattr(env,'sequences'):
        assert completed['sequence_registration']['status']=='registered'
        assert completed['sequence_registration']['source']['version_id']==fresh['id']
    assert env.export_renderer.calls==[fresh['id']]
    current=journal(env,source['id'])
    with env.store.transaction() as db:
        assert verify(env.runs,db,current)['sha256']==receipt['sha256']
    assert source_document(current,receipt)==source
    assert current['items']==source['items'] and current['film']==source['film']
    assert env.creation.operation('render',old['id'])==old and env.creation.render_snapshot(old['id'])==old_snapshot
    after=snapshot(env)
    for table in ('audio_operations','audio_versions','film_module_operations','film_module_versions','projects'):
        assert after[table]==before[table]
    env.runs=restarted(env);env.runs.tick();env.workflow.tick()
    assert len(children(env,'film_render_operations'))==2 and env.export_renderer.calls==[fresh['id']]
    refinement=SimpleNamespace(calls=[],tick=lambda:None)
    refinement.start=lambda *a,**k:refinement.calls.append((a,k))
    flow=ProductionRefinementWorkflow(env.store,getattr(env,'sequences',None),refinement,enabled=True,clock=lambda:0)
    flow.tick()
    assert refinement.calls==[]


def test_lost_local_admission_response_reuses_one_new_intent_after_restart(continuation,monkeypatch):
    bridge=continuation;env=bridge.env;retry(bridge)
    original=env.workflow.start_render
    def interrupted(*args,**kwargs):
        original(*args,**kwargs)
        raise RuntimeError('synthetic response loss after local commit')
    monkeypatch.setattr(env.workflow,'start_render',interrupted)
    env.runs.tick()
    assert len(children(env,'film_render_operations'))==2
    monkeypatch.setattr(env.workflow,'start_render',original)
    env.runs=restarted(env);env.runs.tick();env.runs.tick()
    assert len(children(env,'film_render_operations'))==2
    assert retry(bridge)['id']==bridge.source['id']
    with pytest.raises(ServiceError,match='idempotency_conflict'):
        retry(bridge,timeout_seconds=3599)
    with pytest.raises(ServiceError):retry(bridge,key='another-export-budget-is-not-allowed')
    assert len(children(env,'film_render_operations'))==2


@pytest.mark.parametrize('change',['stop','active','request','snapshot','wav','module_stop','orphan_render','revision'])
def test_changed_or_ambiguous_original_custody_rejects_before_new_work(continuation,change):
    bridge=continuation;env=bridge.env;source=bridge.source
    with env.store.transaction() as db:
        if change in {'stop','active','request'}:
            row=db.execute('SELECT document FROM film_render_operations WHERE id=?',(source['draft_render_id'],)).fetchone()
            child=json.loads(row[0])
            if change=='stop':child['stop_proven']=False
            elif change=='active':child['status']='running'
            else:child['request']['timeout_seconds']+=1
            db.execute('UPDATE film_render_operations SET document=? WHERE id=?',(packed(child),child['id']))
        elif change=='snapshot':
            row=db.execute('SELECT snapshot FROM film_render_operations WHERE id=?',(source['draft_render_id'],)).fetchone()
            value=json.loads(row[0]);value['timeout_seconds']+=1
            db.execute('UPDATE film_render_operations SET snapshot=? WHERE id=?',(packed(value),source['draft_render_id']))
        elif change=='wav':
            db.execute('UPDATE audio_versions SET data=? WHERE id=?',(b'changed-original',source['items'][0]['audio_version_id']))
        elif change=='module_stop':
            row=db.execute('SELECT document FROM film_module_operations WHERE id=?',(source['items'][0]['module_operation_id'],)).fetchone()
            child=json.loads(row[0]);child['stop_proven']=False
            db.execute('UPDATE film_module_operations SET document=? WHERE id=?',(packed(child),child['id']))
        elif change=='orphan_render':
            row=db.execute('SELECT * FROM film_render_operations WHERE id=?',(source['draft_render_id'],)).fetchone()
            values=list(row);child=json.loads(values[5]);child.update(id='unknown-stopped-render',request_key='production-run:'+source['id']+':unknown')
            values[0]=child['id'];values[3]=child['request_key'];values[5]=packed(child)
            db.execute('INSERT INTO film_render_operations VALUES(?,?,?,?,?,?,?,?)',values)
        else:
            project=env.store._project(db,OWNER,source['project_id']);project['scenes'][0]['narration']='changed narration'
            env.store._save(db,project)
    before=snapshot(env)
    assert env.runs.export_retry_preflight(OWNER,source['id'])['eligible'] is False
    with pytest.raises((ServiceError,ValueError)):
        retry(bridge)
    assert snapshot(env)==before and env.export_renderer.calls==[]


def test_missing_independent_admission_and_invalid_budgets_cannot_queue(continuation):
    bridge=continuation;env=bridge.env;before=snapshot(env)
    for request in (dict(env.request,timeout_seconds=3601),dict(env.request,timeout_seconds=True),
            dict(env.request,execution_mode='legacy'),dict(env.request,film={'replacement':True})):
        with pytest.raises(ServiceError):env.runs.retry_export(OWNER,bridge.source['id'],request,'explicit-export-key')
    env.creation.recorded_export=None
    with pytest.raises(ServiceError,match='not_configured'):retry(bridge)
    assert snapshot(env)==before


def test_explicit_streaming_budget_cannot_exceed_a_smaller_exact_policy(continuation):
    bridge=continuation;env=bridge.env
    policy=deepcopy(bridge.policy)
    policy['budget']['max_timeout_seconds']=1800
    policy['sha256']=digest({k:v for k,v in policy.items() if k!='sha256'})
    Path(bridge.settings.policy_file).write_text(json.dumps(policy),encoding='utf-8')
    env.creation.recorded_export=FilmRecordedExportSettings.from_env(bridge.settings_env)
    before=snapshot(env)
    with pytest.raises(ServiceError):retry(bridge)
    assert snapshot(env)==before and len(children(env,'film_render_operations'))==1
    queued=retry(bridge,timeout_seconds=1800)
    assert queued['export_retries'][0]['request']['timeout_seconds']==1800
    env.runs.tick()
    fresh=children(env,'film_render_operations')[-1]
    assert fresh['request']['timeout_seconds']==1800 and fresh['deadline_at']==fresh['created_at']+1800
    assert env.creation.render_snapshot(fresh['id'])['timeout_seconds']==1800


@pytest.mark.parametrize('change',['old_stop','frozen_source','evidence'])
def test_custody_is_rechecked_after_queue_and_before_independent_dispatch(continuation,change):
    bridge=continuation;env=bridge.env
    retry(bridge);env.runs.tick()
    fresh=children(env,'film_render_operations')[-1]
    assert fresh['id']!=bridge.source['draft_render_id'] and fresh['submit_attempted'] is False
    if change=='evidence':
        row=next(iter(bridge.settings.policy['evidence'].values()))
        (Path(bridge.settings.policy_file).parent/row['reference']).write_bytes(b'{"changed":true}')
    else:
        with env.store.transaction() as db:
            if change=='old_stop':
                old=env.creation._read(db,'render',bridge.source['draft_render_id'])
                old['stop_proven']=False
                db.execute('UPDATE film_render_operations SET document=? WHERE id=?',(packed(old),old['id']))
            else:
                run=env.runs._read(db,bridge.source['id'],OWNER)
                receipt=run['export_retries'][0]
                receipt['source_run']['error']='changed frozen source'
                receipt['source_run_sha256']=digest(receipt['source_run'])
                receipt['sha256']=digest({k:v for k,v in receipt.items() if k!='sha256'})
                env.runs._write(db,run)
    env.workflow.tick()
    failed=env.creation.operation('render',fresh['id'])
    assert failed['status']=='failed' and failed['submit_attempted'] is False and failed['stop_proven'] is True
    assert env.export_renderer.calls==[] and len(children(env,'film_render_operations'))==2


@pytest.mark.parametrize('prefix',['/api','/api/v1'])
def test_http_exposes_readonly_preflight_and_strict_same_run_request(continuation,prefix):
    bridge=continuation;env=bridge.env
    app=create_app(db_path=env.store.path,local_mode=True,background=False,film_creation=env.workflow,
        production_runs_enabled=True,refinement_enabled=False,trusted_hosts={'testserver'})
    before=snapshot(env)
    with TestClient(app,base_url='https://testserver',headers={'origin':'https://testserver'}) as client:
        path=prefix+'/production-runs/'+bridge.source['id']+'/retry-export'
        checked=client.get(path)
        assert checked.status_code==200,checked.text
        assert checked.json()['eligible'] is True
        assert snapshot(env)==before
        assert client.post(path,json=env.request,headers={'Idempotency-Key':'http-explicit-export'}).status_code==403
        client.headers['x-csrf-token']=client.get('/api/session').json()['csrf_token']
        for body in (dict(env.request,timeout_seconds=3601),dict(env.request,timeout_seconds=True),
                dict(env.request,execution_mode='legacy'),dict(env.request,film={})):
            assert client.post(path,json=body,headers={'Idempotency-Key':'http-explicit-export'}).status_code==422
        assert client.post(path,json=env.request).status_code==422
        response=client.post(path,json=env.request,headers={'Idempotency-Key':'http-explicit-export'})
        assert response.status_code==202,response.text
        assert response.json()['id']==bridge.source['id']
        assert client.post(path,json=env.request,headers={'Idempotency-Key':'http-explicit-export'}).json()==response.json()
        assert client.get(prefix+'/production-runs/not-owned/retry-export').status_code==404
    assert len(children(env,'film_render_operations'))==1 and env.export_renderer.calls==[]
