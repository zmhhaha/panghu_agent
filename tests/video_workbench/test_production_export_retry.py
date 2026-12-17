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
                    'job_result_sha256','job_binding','admission_sha256')},
                **({'production_timeline_sha256': snapshot['production_timeline_sha256']}
                   if snapshot.get('production_timeline_sha256') else {})))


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


@pytest.fixture
def corrective_registration(env, tmp_path, monkeypatch, request):
    from agent_service.contracts import canonical_bytes
    from video_workbench import production_corrective_registration as operator
    from video_workbench.production_sequence_store import ProductionSequenceStore
    from test_production_film_runs import audio_phase, begin, current_plan_fixture, finish_module
    from test_production_runs import seed

    scene_count = getattr(request, 'param', 2)
    if scene_count != len(env.project['scenes']):
        env.project = current_plan_fixture(env.store, env.joint, seed(env.store, env.joint, count=scene_count))
    env.runs.sequence_store = env.sequences = ProductionSequenceStore(tmp_path / 'corrective-sequences.db')
    run = begin(env, 'corrective-registration-source')
    audio_phase(env, seconds=range(1, scene_count + 1))
    for _ in env.project['scenes']:
        finish_module(env, children(env, 'film_module_operations')[-1]['id'])
        env.runs.tick()
    draft_id = journal(env, run['id'])['draft_render_id']
    with env.store.transaction() as db:
        failed_render = env.creation._read(db, 'render', draft_id)
        failed_render.update(status='timed_out', error='media_render_timeout', stop_proven=True,
                             submit_attempted=True, finished_at=failed_render['deadline_at'] + 1)
        env.creation._write(db, failed_render)
    env.runs.tick()
    source = journal(env, run['id'])
    assert source['status'] == 'failed' and source['phase'] == 'draft'
    env.workflow = env.facade
    env.export_renderer = SyntheticNarratedRenderer()
    old = env.creation.operation('render', source['draft_render_id'])
    frozen_snapshot = env.creation.render_snapshot(old['id'])
    project = env.store.project(OWNER, source['project_id'])
    artifacts = tmp_path / 'corrective-artifacts'
    artifacts.mkdir()
    candidate = SyntheticNarratedRenderer().render(frozen_snapshot, artifacts, operation_id='corrective-fixture')
    raw = Path(candidate.pop('path')).read_bytes()
    identities = {name: dict(bytes=1, sha256=digest(name)) for name in operator.FILES}
    identities['video.mp4'] = dict(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    receipt = dict(schema='video.production-corrective-registration.v1',
        source=dict(owner=OWNER, project_id=project['id'], run_id=source['id'],
            expected_revision=project['revision'], run_sha256=digest(source), render_id=old['id'],
            render_sha256=digest(old), snapshot_sha256=frozen_snapshot['sha256'], film_sha256=source['film_sha256']),
        runtime=dict(image=old['configuration']['image'], original_browser_sha256='a' * 64,
            applied_browser_sha256='b' * 64, entrypoint_sha256='c' * 64),
        job=dict(metadata=dict(uid='synthetic-corrective-job')), pods=dict(items=[]), artifacts=identities)
    receipt_path = artifacts / 'operator-receipt.json'
    receipt_path.write_bytes(canonical_bytes(receipt))
    receipt_sha256 = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
    export = candidate['film_export']
    del export['admission_sha256'], export['job_binding']
    export['corrective_registration'] = dict(receipt_sha256=receipt_sha256, execution_sha256='d' * 64)
    calls = []

    def verify_artifacts(path, snapshot, observation, checksum):
        assert Path(path) == artifacts and snapshot == frozen_snapshot
        assert observation == receipt and checksum == receipt_sha256
        calls.append(checksum)
        return deepcopy(candidate), raw

    monkeypatch.setattr(operator, 'verify_bundle', verify_artifacts)

    def register(runs=None):
        return operator.register(runs or env.runs, artifacts, receipt_path, receipt_sha256)

    def unexpected(*args, **kwargs):
        pytest.fail('Corrective registration cannot start a worker, new generation, or speech.')

    monkeypatch.setattr(env.workflow, 'start_render', unexpected)
    monkeypatch.setattr(env.workflow, 'start_module', unexpected)
    monkeypatch.setattr(env.store, 'start_audio', unexpected)
    return SimpleNamespace(env=env, source=source, original=old, snapshot=frozen_snapshot,
        operator=operator, register=register, receipt=receipt, receipt_sha256=receipt_sha256,
        receipt_path=receipt_path, calls=calls, raw=raw)


def test_corrective_registration_preserves_failed_custody_and_allows_refinement_replay(
        corrective_registration, tmp_path, monkeypatch):
    from agent_service.profiles.video_animation_review import REVIEW_PACKED_PROFILE
    from video_workbench.film_render_adapter import validate_film_render_result
    from video_workbench.production_refinement_driver import ProductionRefinementDriver

    case = corrective_registration
    env, source = case.env, case.source
    before = snapshot(env)
    completed = case.register()
    assert completed['id'] == source['id'] and completed['status'] == 'completed'
    render_id = completed['draft_render_id']
    assert render_id != case.original['id']
    registration = completed['sequence_registration']
    review_source = dict(run_id=source['id'], version_id=render_id, sha256=hashlib.sha256(case.raw).hexdigest())
    assert registration['status'] == 'registered' and registration['source'] == review_source
    assert env.workflow.video(OWNER, render_id) == case.raw
    assert env.creation.render_snapshot(render_id) == case.snapshot
    assert case.register(restarted(env)) == completed
    assert case.calls == [case.receipt_sha256]

    after = snapshot(env)
    assert after['film_render_operations'][0] == before['film_render_operations'][0]
    assert len(after['film_render_operations']) == 2 and len(after['production_runs']) == 1
    for table in ('projects', 'audio_operations', 'audio_versions', 'film_module_operations', 'film_module_versions'):
        assert after[table] == before[table]
    current = journal(env, source['id'])
    assert current['items'] == source['items'] and current['film'] == source['film']
    assert current['corrective_registration']
    operation = env.creation.operation('render', render_id)
    assert operation['corrective_receipt_sha256'] == case.receipt_sha256
    with pytest.raises(ServiceError, match='film_render_response_invalid'):
        validate_film_render_result(operation['result'], case.snapshot,
            runtime_fingerprint=case.snapshot['runtime_fingerprint'])

    # The registered source must be usable by the existing explicit refinement path.
    monkeypatch.setattr(env.workflow, 'readiness',
        lambda: {'configuration_sha256': case.original['configuration_sha256']})
    context = ProductionRefinementDriver(env.store, env.workflow,
        SimpleNamespace(profile=REVIEW_PACKED_PROFILE, preflight=lambda deadline: {'ready': True}),
        tmp_path / 'refinement-evidence').freeze(OWNER, source['project_id'], review_source)
    assert context['source'] == review_source and context['snapshot_sha256'] == case.snapshot['sha256']

    def unexpected(*args, **kwargs):
        pytest.fail('Registration does not grant automatic refinement.')

    flow = ProductionRefinementWorkflow(env.store, env.sequences, SimpleNamespace(tick=lambda: None, start=unexpected),
                                        enabled=True, clock=lambda: 0)
    flow.tick()
    assert env.export_renderer.calls == []


@pytest.mark.parametrize('change', ['revision_before_verification', 'original_changed_during_verification'])
def test_corrective_registration_rechecks_source_before_insert(corrective_registration, monkeypatch, change):
    case = corrective_registration
    env, source = case.env, case.source
    before = snapshot(env)
    if change == 'revision_before_verification':
        with env.store.transaction() as db:
            project = env.store._project(db, OWNER, source['project_id'])
            env.store._save(db, project)
    else:
        verify_artifacts = case.operator.verify_bundle

        def competing_edit(*args):
            verified = verify_artifacts(*args)
            with env.store.transaction() as db:
                original = env.creation._read(db, 'render', case.original['id'])
                original['error'] = 'competing_change_after_verification'
                env.creation._write(db, original)
            return verified

        monkeypatch.setattr(case.operator, 'verify_bundle', competing_edit)

    with pytest.raises(ServiceError):
        case.register()
    after = snapshot(env)
    assert after['production_runs'] == before['production_runs']
    assert len(after['film_render_operations']) == len(before['film_render_operations']) == 1
    assert len(case.calls) == (1 if change == 'original_changed_during_verification' else 0)
    assert env.export_renderer.calls == []


def test_corrective_registration_rejects_unpinned_receipt_before_artifact_verification(corrective_registration):
    case = corrective_registration
    case.receipt_path.write_bytes(case.receipt_path.read_bytes() + b'\n')
    before = snapshot(case.env)
    with pytest.raises(ServiceError):
        case.register()
    assert snapshot(case.env) == before
    assert case.calls == []


def test_corrective_registration_requires_stopped_job_and_matching_pod_identity():
    from datetime import datetime, timedelta, timezone
    from video_workbench import production_corrective_registration as operator

    now = datetime.now(timezone.utc).replace(microsecond=0)
    created, started, finished = (now - timedelta(seconds=offset) for offset in (30, 25, 10))
    snapshot_sha256 = 'a' * 64
    image = 'registry.internal/renderer:latest@sha256:' + 'b' * 64
    browser_sha256 = 'c' * 64
    entrypoint = f'expected_browser_sha256 = "{browser_sha256}"'
    job_uid = '35e8cb4a-3a99-4d43-8a87-9d268976a71e'
    pod_uid = 'ff3ccf53-cc61-44b5-9474-46a70fed2657'
    namespace, job_name, pod_name = 'renderers', 'rain-final', 'rain-final-fixture'
    output_subpath = 'hyperframes-films/diagnostics/rain-final'
    container = dict(name='renderer', image=image, command=['python3', '-u', '-c', entrypoint],
        args=['--expected-snapshot-sha256', snapshot_sha256, '--image', image],
        volumeMounts=[dict(name='render-data', mountPath='/input', readOnly=True,
                          subPath=operator.INPUT_PREFIX + '/' + snapshot_sha256),
                      dict(name='render-data', mountPath='/output', subPath=output_subpath)])
    workload = dict(restartPolicy='Never', containers=[container])
    job = dict(apiVersion='batch/v1', kind='Job',
        metadata=dict(uid=job_uid, namespace=namespace, name=job_name, creationTimestamp=created.isoformat(),
            annotations={operator.LABEL + 'snapshot-sha256': snapshot_sha256}),
        spec=dict(activeDeadlineSeconds=60, backoffLimit=0, template=dict(spec=workload)),
        status=dict(succeeded=1, conditions=[dict(type='Complete', status='True')]))
    stopped = dict(exitCode=0, reason='Completed', startedAt=started.isoformat(), finishedAt=finished.isoformat())
    pod = dict(kind='Pod',
        metadata=dict(uid=pod_uid, namespace=namespace, name=pod_name,
            ownerReferences=[dict(controller=True, uid=job_uid, name=job_name, kind='Job')]),
        spec=deepcopy(workload),
        status=dict(phase='Succeeded', containerStatuses=[dict(name='renderer', ready=False, restartCount=0,
            state=dict(terminated=stopped), imageID=image)]))
    runtime = dict(image=image, original_browser_sha256=browser_sha256, applied_browser_sha256='d' * 64,
                   entrypoint_sha256=hashlib.sha256(entrypoint.encode()).hexdigest())
    receipt = dict(source=dict(snapshot_sha256=snapshot_sha256), runtime=runtime,
                   job=job, pods=dict(kind='PodList', items=[pod]))
    frozen = dict(sha256=snapshot_sha256, image=image, timeout_seconds=60)

    proof = operator._execution(receipt, frozen)
    assert proof == dict(job_uid=job_uid, pod_uid=pod_uid, namespace=namespace,
        job_name=job_name, pod_name=pod_name, started=started.timestamp(), finished=finished.timestamp(),
        output_subpath=output_subpath, active_deadline_seconds=60, runtime=runtime)

    active_job, running_pod, wrong_owner, wrong_image = (deepcopy(receipt) for _ in range(4))
    active_job['job']['status']['active'] = 1
    running_pod['pods']['items'][0]['status']['phase'] = 'Running'
    wrong_owner['pods']['items'][0]['metadata']['ownerReferences'][0]['uid'] = pod_uid
    wrong_image['pods']['items'][0]['status']['containerStatuses'][0]['imageID'] = (
        'registry.internal/renderer@sha256:' + 'e' * 64)
    for invalid in (active_job, running_pod, wrong_owner, wrong_image):
        with pytest.raises(ServiceError, match=operator.INVALID):
            operator._execution(invalid, frozen)


def test_corrective_overlay_registers_formal_source_with_original_authored_packages(
        corrective_registration, tmp_path, monkeypatch):
    from agent_service.contracts import canonical_bytes
    from agent_service.profiles.video_animation_review import REVIEW_PACKED_PROFILE
    from video_workbench.hyperframes_film_snapshot import decode_film_execution_snapshot
    from video_workbench.production_refinement_driver import ProductionRefinementDriver

    case = corrective_registration
    env, source, original = case.env, case.source, case.snapshot
    runtime = {key: original[key] for key in ('runtime_fingerprint', 'trusted_host_sha256', 'image')}
    files = decode_film_execution_snapshot(original, expected_snapshot_sha256=original['sha256'], **runtime)
    scene_index = 1
    authored = env.creation.module_package(OWNER, source['items'][scene_index]['module_version_id'])
    entry = 'project/' + authored['result']['module']['entry']
    source_bytes = files[entry] + b'\n// Fixture-only corrective render overlay.\n'
    derived, proof = case.operator.build_overlay(original, scene_index, entry, source_bytes)
    overlay_path = tmp_path / 'corrective-entry.mjs'
    overlay_path.write_bytes(source_bytes)
    receipt = dict(case.receipt, overlay=proof)
    case.receipt_path.write_bytes(canonical_bytes(receipt))
    receipt_sha256 = hashlib.sha256(case.receipt_path.read_bytes()).hexdigest()

    before = snapshot(env)
    artifact_dir = case.receipt_path.parent
    metadata = SyntheticNarratedRenderer().render(derived, artifact_dir, operation_id='corrective-overlay-fixture')
    raw = Path(metadata.pop('path')).read_bytes()
    export = metadata['film_export']
    del export['admission_sha256'], export['job_binding']
    export['corrective_registration'] = dict(receipt_sha256=receipt_sha256, execution_sha256='d' * 64)

    def verify_artifacts(path, snapshot, observation, checksum):
        assert Path(path) == artifact_dir and snapshot == derived
        assert observation == receipt and checksum == receipt_sha256
        return deepcopy(metadata), raw

    monkeypatch.setattr(case.operator, 'verify_bundle', verify_artifacts)
    completed = case.operator.register(env.runs, artifact_dir, case.receipt_path, receipt_sha256,
                                       overlay_source=overlay_path)
    render_id = completed['draft_render_id']
    review_source = dict(run_id=source['id'], version_id=render_id, sha256=hashlib.sha256(raw).hexdigest())
    assert completed['id'] == source['id'] and completed['status'] == 'completed'
    assert completed['sequence_registration']['status'] == 'registered', completed['sequence_registration']
    assert completed['sequence_registration']['source'] == review_source
    assert env.workflow.video(OWNER, render_id) == raw
    assert env.creation.render_snapshot(render_id) == derived
    assert derived['sha256'] != original['sha256']
    assert derived['recording_sha256'] == original['recording_sha256']
    assert {module_id for module_id, checksum in derived['module_sha256'].items()
            if checksum != original['module_sha256'][module_id]} == {authored['result']['module']['module_id']}
    assert env.creation.module_package(OWNER, source['items'][scene_index]['module_version_id']) == authored
    assert journal(env, source['id'])['items'] == source['items']
    after = snapshot(env)
    assert after['film_render_operations'][0] == before['film_render_operations'][0]
    for table in ('projects', 'audio_operations', 'audio_versions', 'film_module_operations', 'film_module_versions'):
        assert after[table] == before[table]

    context = ProductionRefinementDriver(env.store, env.workflow,
        SimpleNamespace(profile=REVIEW_PACKED_PROFILE, preflight=lambda deadline: {'ready': True}),
        tmp_path / 'overlay-refinement-evidence').freeze(OWNER, source['project_id'], review_source)
    assert context['snapshot_sha256'] == derived['sha256'] and context['source'] == review_source
    assert context['module_version_ids'] == [item['module_version_id'] for item in source['items']]
    assert context['corrective_overlay'] == proof
    with pytest.raises(ServiceError, match='production_refinement_corrected_source_requires_git_revision'):
        ProductionRefinementDriver.validate_request(context, dict(kind='requirements',
            instruction='Correct the existing shot.'))


@pytest.mark.parametrize('corrective_registration', [2, 3], indirect=True)
def test_corrective_adjacent_overlays_register_in_order_and_freeze_all_proofs(
        corrective_registration, tmp_path, monkeypatch):
    from agent_service.contracts import canonical_bytes
    from agent_service.profiles.video_animation_review import REVIEW_PACKED_PROFILE
    from video_workbench.hyperframes_film_snapshot import decode_film_execution_snapshot
    from video_workbench.production_refinement_driver import ProductionRefinementDriver

    case = corrective_registration
    env, source, original = case.env, case.source, case.snapshot
    runtime = {key: original[key] for key in ('runtime_fingerprint', 'trusted_host_sha256', 'image')}
    files = decode_film_execution_snapshot(original, expected_snapshot_sha256=original['sha256'], **runtime)
    edits, paths, expected_modules = [], [], set()
    for index, item in enumerate(source['items']):
        module = env.creation.module_package(OWNER, item['module_version_id'])['result']['module']
        entry = 'project/' + module['entry']
        candidate = files[entry] + f'\n// Test overlay for adjacent scene {index}.\n'.encode()
        path = tmp_path / f'corrective-entry-{index}.mjs'
        path.write_bytes(candidate)
        edits.append((index, entry, candidate))
        paths.append(path)
        expected_modules.add(module['module_id'])
    assert len(edits) == len(expected_modules) == len(source['items'])
    derived, proofs = case.operator.build_overlays(original, edits)
    assert len(proofs) == len(edits)
    if len(edits) == 3:
        with pytest.raises(ServiceError, match=case.operator.INVALID):
            case.operator.build_overlays(original, [*edits, edits[-1]])
    assert {module_id for module_id, checksum in derived['module_sha256'].items()
            if checksum != original['module_sha256'][module_id]} == expected_modules
    assert derived['recording_sha256'] == original['recording_sha256']

    receipt = dict(case.receipt, overlays=proofs)
    case.receipt_path.write_bytes(canonical_bytes(receipt))
    receipt_sha256 = hashlib.sha256(case.receipt_path.read_bytes()).hexdigest()
    artifact_dir = case.receipt_path.parent
    metadata = SyntheticNarratedRenderer().render(derived, artifact_dir, operation_id='adjacent-overlays-fixture')
    raw = Path(metadata.pop('path')).read_bytes()
    export = metadata['film_export']
    del export['admission_sha256'], export['job_binding']
    export['corrective_registration'] = dict(receipt_sha256=receipt_sha256, execution_sha256='d' * 64)
    verified = []

    def verify_artifacts(path, actual_snapshot, observation, checksum):
        assert Path(path) == artifact_dir and actual_snapshot == derived
        assert observation == receipt and checksum == receipt_sha256
        verified.append(checksum)
        return deepcopy(metadata), raw

    monkeypatch.setattr(case.operator, 'verify_bundle', verify_artifacts)
    before = snapshot(env)
    with pytest.raises(ServiceError, match=case.operator.INVALID):
        case.operator.register(env.runs, artifact_dir, case.receipt_path, receipt_sha256,
                               overlay_source=paths[::-1])
    assert snapshot(env) == before and verified == []

    completed = case.operator.register(env.runs, artifact_dir, case.receipt_path, receipt_sha256,
                                       overlay_source=paths)
    assert completed['id'] == source['id'] and completed['status'] == 'completed'
    registered = completed['sequence_registration']
    assert registered['status'] == 'registered', registered
    render_id = completed['draft_render_id']
    media_source = dict(run_id=source['id'], version_id=render_id, sha256=hashlib.sha256(raw).hexdigest())
    assert registered['source'] == media_source and verified == [receipt_sha256]
    assert env.creation.render_snapshot(render_id) == derived
    after = snapshot(env)
    assert after['film_render_operations'][0] == before['film_render_operations'][0]
    for table in ('projects', 'audio_operations', 'audio_versions', 'film_module_operations', 'film_module_versions'):
        assert after[table] == before[table]

    context = ProductionRefinementDriver(env.store, env.workflow,
        SimpleNamespace(profile=REVIEW_PACKED_PROFILE, preflight=lambda deadline: {'ready': True}),
        tmp_path / 'adjacent-overlay-refinement-evidence').freeze(OWNER, source['project_id'], media_source)
    assert context['source'] == media_source and context['snapshot_sha256'] == derived['sha256']
    assert context['corrective_overlays'] == proofs
