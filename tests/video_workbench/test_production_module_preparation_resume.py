"""Resume real local WAV/package custody after a known pre-admission failure."""
from copy import deepcopy
import json

import pytest

from agent_service.contracts import ServiceError,digest
from video_workbench.production_recording_reuse import configuration_edge,SCHEMA
from video_workbench.production_run_store import packed,ProductionRunStore
from test_production_film_runs import env,begin,audio_phase,finish_module,children,OWNER,deadline_cancel_module
from test_production_runs import seed,wav


def journal(env,run_id):
    with env.store.transaction() as db:return env.runs._read(db,run_id,OWNER)


def failed_preparation(env,monkeypatch,*,prior_deadline_retry=False):
    env.project=seed(env.store,env.joint,count=5)
    run=begin(env,'five-recordings-retained-source')
    audio_phase(env,seconds=(1,1.25,1.5,1.75,2))
    finish_module(env,children(env,'film_module_operations')[-1]['id'])
    env.runs.tick()
    if prior_deadline_retry:
        deadline_cancel_module(env,children(env,'film_module_operations')[-1])
        revision=env.store.project(OWNER,env.project['id'])['revision']
        env.runs.retry_module(OWNER,run['id'],revision,'prior-stopped-module-retry')
        env.runs.tick()
    finish_module(env,children(env,'film_module_operations')[-1]['id'])
    native_start=env.facade.start_module
    def reject(*args,**kwargs):
        raise ServiceError('film_appearance_reference_instruction_too_large',413)
    monkeypatch.setattr(env.facade,'start_module',reject)
    env.runs.tick();env.runs.tick()
    monkeypatch.setattr(env.facade,'start_module',native_start)
    source=journal(env,run['id'])
    assert source['status']=='failed' and source['phase']=='module' and source['draining'] is False
    assert len(children(env,'audio_operations'))==5
    assert len(children(env,'film_module_operations'))==(3 if prior_deadline_retry else 2)
    assert source['items'][2]['module_operation_id'] is None
    return source


def snapshot(env):
    with env.store.transaction() as db:
        return {table:[tuple(row) for row in db.execute('SELECT * FROM '+table+' ORDER BY rowid')]
            for table in ('production_runs','audio_operations','audio_versions','film_module_operations','film_module_versions','film_render_operations','projects')}


def retry(env,source,key='explicit-preparation-resume'):
    revision=env.store.project(OWNER,source['project_id'])['revision']
    return env.runs.retry_module(OWNER,source['id'],revision,key)


def fail_first_module_preflight(env, monkeypatch):
    run = begin(env)

    def unavailable(*args, **kwargs):
        raise ServiceError('skill_production_preflight_unavailable', 503)

    with monkeypatch.context() as patch:
        patch.setattr(env.facade, 'start_module', unavailable)
        audio_phase(env)
    env.runs.tick()
    source = journal(env, run['id'])
    assert source['status'] == 'failed' and source['phase'] == 'module'
    assert source['error'] == 'skill_production_preflight_unavailable'
    assert source['draining'] is False and not children(env, 'film_module_operations')
    return source


def test_first_module_preflight_retry_reuses_all_recordings_on_same_run(env, monkeypatch):
    source = fail_first_module_preflight(env, monkeypatch)
    before = snapshot(env)
    report = env.runs.module_retry_preflight(OWNER, source['id'])
    assert report['eligible'] is True and report['prefix_count'] == 0 and len(report['recordings']) == 2
    assert report['source_configuration_sha256'] == report['target_configuration_sha256']
    assert snapshot(env) == before

    queued = retry(env, source)
    assert queued['id'] == source['id'] and queued['status'] == 'queued'
    receipt = queued['module_retries'][0]
    assert receipt['source_run_sha256'] == digest(source)
    assert receipt['previous_error'] == source['error'] and receipt['previous_finished_at'] == source['finished_at']
    assert receipt['previous_intent'] == source['intents']['module:0']
    assert receipt['source_configuration'] == receipt['target_configuration']
    assert receipt['work_budget'] == dict(new_recordings=0, reused_recordings=2, reused_scene_modules=0,
        new_scene_modules=2, whole_film_renders=1)
    assert retry(env, source) == queued

    env.runs = ProductionRunStore(env.store, env.joint, env.motion, env.production, film_creation=env.facade)
    env.runs.tick()
    child, = children(env, 'film_module_operations')
    assert child['request_key'] == receipt['replacement_intent_key']
    assert child['request_sha256'] == receipt['previous_request_sha256']
    after = snapshot(env)
    assert after['audio_operations'] == before['audio_operations']
    assert after['audio_versions'] == before['audio_versions']


@pytest.mark.parametrize('change', ['configuration', 'operation', 'unrelated_error'])
def test_first_module_preflight_retry_requires_exact_untouched_admission(env, monkeypatch, change):
    source = fail_first_module_preflight(env, monkeypatch)
    if change == 'configuration':
        env.creation.configuration['image'] = 'registry.invalid/new:latest@sha256:' + 'c' * 64
        env.creation.configuration['sha256'] = digest({
            key: value for key, value in env.creation.configuration.items() if key != 'sha256'})
    elif change == 'operation':
        intent = source['intents']['module:0']
        request = env.runs._film_module_request(source, 0, intent['request']['expected_revision'])
        env.facade.start_module(OWNER, source['project_id'], source['items'][0]['scene_id'], request, intent['key'])
    else:
        with env.store.transaction() as db:
            source['error'] = 'film_appearance_reference_instruction_too_large'
            env.runs._write(db, source)

    before = snapshot(env)
    assert env.runs.module_retry_preflight(OWNER, source['id'])['eligible'] is False
    with pytest.raises(ServiceError):
        retry(env, source)
    assert snapshot(env) == before


def test_readonly_preflight_and_resume_preserve_five_wavs_and_two_modules_then_author_three(env,monkeypatch):
    source=failed_preparation(env,monkeypatch);before=snapshot(env)
    from video_workbench.production_recording_reuse import inspect_preparation
    with env.store.transaction() as db:
        inspect_preparation(env.runs,db,source,env.store._project(db,OWNER,source['project_id']))
    for _ in range(2):
        preflight=env.runs.module_retry_preflight(OWNER,source['id'])
        assert preflight['eligible'] is True and preflight['prefix_count']==2
        assert len(preflight['recordings'])==5 and preflight['new_scene_modules']==3
        assert preflight['admission_readiness_checked'] is False
    assert snapshot(env)==before
    queued=retry(env,source)
    assert queued['id']==source['id'] and queued['status']=='queued'
    receipt=queued['module_retries'][-1]
    assert receipt['schema']==SCHEMA and receipt['source_run_sha256']==digest(source)
    assert receipt['failed_before_local_admission'] is True and receipt['stop_proof_claimed'] is False
    assert receipt['previous_operation_id'] is receipt['previous_job_id'] is None
    assert receipt['work_budget']==dict(new_recordings=0,reused_recordings=5,reused_scene_modules=2,new_scene_modules=3,whole_film_renders=1)
    resumed=journal(env,source['id'])
    for key in ('film','film_sha256','frozen','binding_sha256','module_targets','library_binding'):
        assert resumed.get(key)==source.get(key)
    assert resumed['items'][:2]==source['items'][:2]
    assert [x['audio_version_id'] for x in resumed['items']]==[x['audio_version_id'] for x in source['items']]
    assert retry(env,source)==queued
    # Reconstruct the real run service to prove the receipt survives a restart.
    env.runs=ProductionRunStore(env.store,env.joint,env.motion,env.production,film_creation=env.facade)
    for index in range(2,5):
        env.runs.tick()
        operation=children(env,'film_module_operations')[-1]
        assert operation['request']['current_scene_index']==index
        assert len(children(env,'film_module_operations'))==index+1
        finish_module(env,operation['id'])
    env.runs.tick()
    after=snapshot(env)
    assert len(children(env,'audio_operations'))==5 and len(children(env,'film_module_operations'))==5
    assert len(children(env,'film_render_operations'))==1
    assert after['audio_operations']==before['audio_operations'] and after['audio_versions']==before['audio_versions']
    assert after['film_module_operations'][:2]==before['film_module_operations']
    assert after['film_module_versions'][:2]==before['film_module_versions']
    export=env.creation.render_snapshot(children(env,'film_render_operations')[0]['id'])
    assert len(export['recording_sha256'])==5 and len(export['module_sha256'])==5
    env.runs.tick()
    assert env.runs.get(OWNER,source['id'])['status']=='running'
    assert len(children(env,'film_render_operations'))==1


@pytest.mark.parametrize('change',['wav','audio_stop','audio_owner','audio_input','clock','module_stop','module_project','module_source','runtime','orphan','stale'])
def test_ambiguous_or_changed_custody_rejects_before_any_resume_or_new_child(env,monkeypatch,change):
    source=failed_preparation(env,monkeypatch)
    with env.store.transaction() as db:
        run=env.runs._read(db,source['id'])
        if change=='wav':
            db.execute('UPDATE audio_versions SET data=? WHERE id=?',(wav(1.1),run['items'][0]['audio_version_id']))
        elif change.startswith('audio_'):
            item=run['items'][0];row=db.execute('SELECT document FROM audio_operations WHERE id=?',(item['audio_operation_id'],)).fetchone();child=json.loads(row[0])
            if change=='audio_stop':child['upstream_stop_confirmed']=False
            elif change=='audio_owner':child['owner']='other-owner'
            else:child['input']['spoken_text']='different spoken input'
            db.execute('UPDATE audio_operations SET document=? WHERE id=?',(packed(child),child['id']))
        elif change=='clock':
            run['film']['scenes'][0]['end_seconds']+=1
            run['film_sha256']=digest(run['film']);env.runs._write(db,run)
        elif change in {'module_stop','module_project'}:
            row=db.execute('SELECT document FROM film_module_operations WHERE id=?',(run['items'][0]['module_operation_id'],)).fetchone();child=json.loads(row[0])
            if change=='module_stop':child['stop_proven']=False
            else:child['project_id']='wrong-project'
            db.execute('UPDATE film_module_operations SET document=? WHERE id=?',(packed(child),child['id']))
        elif change=='module_source':
            row=db.execute('SELECT package FROM film_module_versions WHERE id=?',(run['items'][0]['module_version_id'],)).fetchone();package=json.loads(row[0]);module=package['result']['module'];module['files'][module['entry']]+='\n// changed'
            db.execute('UPDATE film_module_versions SET package=? WHERE id=?',(packed(package),run['items'][0]['module_version_id']))
        elif change=='runtime':
            env.creation.configuration['image']='registry.invalid/other:latest@sha256:'+'d'*64
            env.creation.configuration['sha256']=digest({k:v for k,v in env.creation.configuration.items() if k!='sha256'})
            env.facade.identity=env.creation.configuration_sha256
        elif change=='orphan':
            row=db.execute('SELECT * FROM film_module_operations WHERE id=?',(run['items'][0]['module_operation_id'],)).fetchone();values=list(row);child=json.loads(values[-1]);child.update(id='orphan-local-child',request_key='production-run:'+run['id']+':module:4',status='running',stop_proven=False);values[0]=child['id'];values[4]=child['request_key'];values[-1]=packed(child)
            db.execute('INSERT INTO film_module_operations VALUES(?,?,?,?,?,?,?)',values)
        else:
            project=env.store._project(db,OWNER,source['project_id']);project['scenes'][0]['narration']='different narration';env.store._save(db,project)
    before=snapshot(env)
    assert env.runs.module_retry_preflight(OWNER,source['id'])['eligible'] is False
    assert snapshot(env)==before
    with pytest.raises(ServiceError):retry(env,source)
    assert snapshot(env)==before


@pytest.mark.parametrize('change', ['attempts', 'output', 'active_task'])
def test_same_configuration_recovery_rechecks_registered_recordings(env, monkeypatch, change):
    # Keep the original admitted configuration while rejecting scene 2 before submission.
    run = begin(env)
    audio_phase(env)
    finish_module(env, children(env, 'film_module_operations')[0]['id'])
    with monkeypatch.context() as patch:
        def fail_preparation(*args, **kwargs):
            raise ServiceError('film_appearance_reference_instruction_too_large', 413)
        patch.setattr(env.facade, 'start_module', fail_preparation)
        env.runs.tick()
    env.runs.tick()
    source = journal(env, run['id'])
    ledger = env.runs.resource_stage.ledger
    actual = ledger.get(OWNER, run['id'])
    assert actual['status'] == 'completed' and actual['usage']['attempts'] == 0
    assert env.runs.module_retry_preflight(OWNER, run['id'])['eligible']
    bad = deepcopy(actual)
    node = next(iter(bad['nodes'].values()))
    if change == 'attempts':
        bad['usage']['attempts'] = 1
    elif change == 'output':
        node['output']['content']['audio_sha256'] = '0' * 64
    else:
        node['task'] = {'id': 'unexpected-task'}
    before = snapshot(env)
    with monkeypatch.context() as patch:
        patch.setattr(ledger, 'get', lambda owner, run_id: bad)
        assert env.runs.module_retry_preflight(OWNER, run['id'])['eligible'] is False
        with pytest.raises(ServiceError, match='production_run_module_recovery_resources_unverified'):
            retry(env, source)
    assert snapshot(env) == before
    queued = retry(env, source)
    assert queued['status'] == 'queued' and retry(env, source) == queued
    assert queued['module_retries'][-1]['source_configuration'] == queued['module_retries'][-1]['target_configuration']
    assert ledger.get(OWNER, run['id']) == actual


def test_configuration_edge_accepts_only_exact_known_author_bundle_delta(env):
    from agent_service.profiles import video_animation_film_module as role
    target=deepcopy(env.creation.configuration);source=deepcopy(target)
    source['bundle_manifest_sha256']=role.HISTORICAL_BUNDLES['animation-film-module-v1'][1]
    source['sha256']=digest({k:v for k,v in source.items() if k!='sha256'})
    configuration_edge(source,target)
    source['image']='registry.invalid/changed:latest@sha256:'+'a'*64
    source['sha256']=digest({k:v for k,v in source.items() if k!='sha256'})
    with pytest.raises(ServiceError,match='configuration_changed'):configuration_edge(source,target)


@pytest.mark.parametrize('tamper',[None,'owner','request_hash','cancel_attempts'])
def test_prior_stopped_deadline_child_is_preserved_and_cannot_hide_tampered_custody(env,monkeypatch,tamper):
    source=failed_preparation(env,monkeypatch,prior_deadline_retry=True)
    retry_receipt=source['module_retries'][0]
    if tamper is not None:
        with env.store.transaction() as db:
            row=db.execute('SELECT document FROM film_module_operations WHERE id=?',(retry_receipt['previous_operation_id'],)).fetchone()
            child=json.loads(row[0])
            if tamper=='owner':child['owner']='wrong-owner'
            elif tamper=='request_hash':child['request']['instruction']='changed'
            else:child['cancel_attempts']+=1
            db.execute('UPDATE film_module_operations SET document=? WHERE id=?',(packed(child),child['id']))
    before=snapshot(env)
    if tamper is None:
        assert env.runs.module_retry_preflight(OWNER,source['id'])['eligible'] is True
        queued=retry(env,source)
        assert queued['module_retries'][0]==retry_receipt and len(queued['module_retries'])==2
    else:
        assert env.runs.module_retry_preflight(OWNER,source['id'])['eligible'] is False
        with pytest.raises(ServiceError):retry(env,source)
        assert snapshot(env)==before


def historical_preparation(env,monkeypatch):
    """Freeze validated v3 fixtures before enabling the v4 author configuration."""
    from agent_service.profiles import video_animation_film_module as role
    from video_workbench import film_appearance_context,film_creation_store
    from video_workbench.creative_film_module_contract import validate_module_package
    from test_film_author_context_v4_recording import historical_profile
    target=deepcopy(env.creation.configuration)
    historical=deepcopy(target)
    historical['bundle_manifest_sha256']=role.HISTORICAL_BUNDLES['animation-film-module-v3'][1]
    historical['sha256']=digest({k:v for k,v in historical.items() if k!='sha256'})
    collect=film_creation_store.collect_module_result
    def historical_result(*args,**kwargs):
        package=collect(*args,**kwargs)
        package['profile']=historical_profile(package,'animation-film-module-v3')
        return validate_module_package(package)
    with monkeypatch.context() as old:
        old.setattr(env.creation,'configuration',historical)
        old.setattr(env.facade,'identity',historical['sha256'])
        old.setattr(film_appearance_context,'attach_structured_recording_predecessor_appearance',
            lambda task,package=None: film_appearance_context.attach_predecessor_appearance(task,package)
                if package is not None else task)
        old.setattr(film_creation_store,'collect_module_result',historical_result)
        source=failed_preparation(env,old)
    assert env.creation.configuration==target
    for item in source['items'][:2]:
        package=env.creation.module_package(OWNER,item['module_version_id'])
        assert package['profile']['bundle_revision']=='animation-film-module-v3'
        assert package['input_document']['film_context']['schema']=='video.hyperframes-film-author-context.v1'
    return source


@pytest.mark.parametrize('failed_index',[2,3])
def test_historical_preparation_then_deadline_retry_keeps_prefix_and_finishes_same_run(env,monkeypatch,failed_index):
    source=historical_preparation(env,monkeypatch)
    before=snapshot(env)
    queued=retry(env,source)
    preparation=queued['module_retries'][-1]
    for index in range(2,failed_index+1):
        env.runs.tick()
        child=children(env,'film_module_operations')[-1]
        assert child['request']['current_scene_index']==index
        if index<failed_index:finish_module(env,child['id'])
    deadline_cancel_module(env,child)
    failed=journal(env,source['id'])
    assert failed['error']=='production_run_child_cancelled'
    revision=env.store.project(OWNER,source['project_id'])['revision']
    queued=env.runs.retry_module(OWNER,source['id'],revision,'post-preparation-deadline-retry')
    assert queued['id']==source['id'] and queued['status']=='queued'
    assert queued['module_retries'][0]==preparation and len(queued['module_retries'])==2
    assert env.runs.retry_module(OWNER,source['id'],revision,'post-preparation-deadline-retry')==queued
    env.runs=ProductionRunStore(env.store,env.joint,env.motion,env.production,film_creation=env.facade)
    for index in range(failed_index,5):
        env.runs.tick()
        operation=children(env,'film_module_operations')[-1]
        assert operation['request']['current_scene_index']==index
        finish_module(env,operation['id'])
    env.runs.tick()
    assert len(children(env,'film_render_operations'))==1
    after=snapshot(env)
    assert after['audio_operations']==before['audio_operations'] and after['audio_versions']==before['audio_versions']
    assert after['film_module_operations'][:2]==before['film_module_operations']
    assert after['film_module_versions'][:2]==before['film_module_versions']
    assert journal(env,source['id'])['film']==source['film']


@pytest.mark.parametrize('change',['checksum','source_configuration','prefix'])
def test_preparation_receipt_tampering_blocks_later_deadline_retry_before_write(env,monkeypatch,change):
    source=historical_preparation(env,monkeypatch)
    retry(env,source)
    env.runs.tick()
    deadline_cancel_module(env,children(env,'film_module_operations')[-1])
    with env.store.transaction() as db:
        run=env.runs._read(db,source['id'],OWNER)
        receipt=run['module_retries'][0]
        if change=='checksum':receipt['sha256']='0'*64
        elif change=='source_configuration':
            receipt['source_configuration']['image']='registry.invalid/changed:latest@sha256:'+'a'*64
            receipt['source_configuration']['sha256']=digest({k:v for k,v in receipt['source_configuration'].items() if k!='sha256'})
            receipt['sha256']=digest({k:v for k,v in receipt.items() if k!='sha256'})
        else:
            receipt['prefix'][0]['package_sha256']='0'*64
            receipt['sha256']=digest({k:v for k,v in receipt.items() if k!='sha256'})
        env.runs._write(db,run)
    before=snapshot(env)
    revision=env.store.project(OWNER,source['project_id'])['revision']
    with pytest.raises(ServiceError):
        env.runs.retry_module(OWNER,source['id'],revision,'tampered-preparation-deadline-retry')
    assert snapshot(env)==before


def test_preparation_does_not_allow_two_real_deadline_retries_of_one_scene(env,monkeypatch):
    source=historical_preparation(env,monkeypatch)
    retry(env,source)
    env.runs.tick()
    deadline_cancel_module(env,children(env,'film_module_operations')[-1])
    revision=env.store.project(OWNER,source['project_id'])['revision']
    env.runs.retry_module(OWNER,source['id'],revision,'first-real-deadline-retry')
    env.runs.tick()
    deadline_cancel_module(env,children(env,'film_module_operations')[-1])
    before=snapshot(env)
    with pytest.raises(ServiceError,match='production_run_module_retry_exhausted'):
        env.runs.retry_module(OWNER,source['id'],revision,'second-real-deadline-retry')
    assert snapshot(env)==before
