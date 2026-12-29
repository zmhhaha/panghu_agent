"""Exact recorded export authority fixtures; synthetic stops, no live admission."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError,canonical_bytes,digest
from agent_service.profiles import video_animation_film_module as role
from video_workbench import film_source_runtime_admission_recorded as admission
from video_workbench.film_source_runtime_admission_export_settings import FilmRecordedExportSettings
from video_workbench.production_recording_reuse import _recordings
from video_workbench.production_run_store import packed
from test_production_film_runs import env,begin,audio_phase,finish_module,children,OWNER,current_plan_fixture
from test_production_runs import seed


def seal(value):
    value['sha256']=digest({k:v for k,v in value.items() if k!='sha256'})
    return value


def build_policy(env,source,target_kwargs,source_execution='1'*64,target_execution=None):
    """Freeze actual local rows/packages/WAV metadata; evidence is synthetic."""
    modules=[];configurations={};packages=[]
    with env.store.transaction() as db:
        for item in source['items']:
            child=json.loads(db.execute('SELECT document FROM film_module_operations WHERE id=?',
                (item['module_operation_id'],)).fetchone()[0])
            package=env.creation.module_reuse_material(db,OWNER,item['module_version_id'])['package'];packages.append(package)
            configurations[child['configuration_sha256']]=child['configuration']
            modules.append(dict(scene_id=item['scene_id'],operation_id=child['id'],version_id=item['module_version_id'],
                package_sha256=digest(package),input_sha256=package['input_sha256'],result_sha256=package['result_sha256'],
                module_sha256=item['module_sha256'],configuration_sha256=child['configuration_sha256']))
        audio=_recordings(env.runs,db,source)
        old_render=json.loads(db.execute('SELECT document FROM film_render_operations WHERE id=?',
            (source['draft_render_id'],)).fetchone()[0])
    evidence={name:dict(reference=name+'.json',sha256=digest(dict(kind=name,synthetic=True)))
        for name in admission.EVIDENCE_FIELDS}
    before=env.creation.configuration['trusted_host_sha256'];after=target_kwargs['trusted_host_sha256']
    policy=seal(dict(schema=admission.SCHEMA,status='admitted',scope=admission.SCOPE,
        source=dict(owner=OWNER,project_id=source['project_id'],run_id=source['id'],run_sha256=digest(source),
            binding_sha256=source['binding_sha256'],film_sha256=source['film_sha256'],film=deepcopy(source['film']),
            library_binding=deepcopy(source.get('library_binding')),render_id=old_render['id'],
            snapshot_sha256=old_render['snapshot_sha256'],render_operation_sha256=digest(old_render),
            configuration=deepcopy(env.creation.configuration),configurations=configurations,
            runtime_identity=deepcopy(env.creation.runtime_capabilities['runtime_identity']),
            execution_admission_sha256=source_execution,modules=modules,recordings=audio),
        target=dict(image=target_kwargs['image'],runtime_identity=deepcopy(target_kwargs['runtime_capabilities']['runtime_identity']),
            runtime_fingerprint=deepcopy(target_kwargs['runtime_fingerprint']),
            runtime_capabilities=deepcopy(target_kwargs['runtime_capabilities']),
            trusted_host_sha256=deepcopy(after),execution_admission_sha256=target_execution or target_kwargs['execution_admission_sha256']),
        host_delta=[dict(file=name,source_sha256=before[name],target_sha256=after[name])
            for name in sorted(before) if before[name]!=after[name]],capture_mode=admission.CAPTURE_MODE,
        budget=deepcopy(admission.BUDGET),evidence=evidence))
    return policy,packages


@pytest.fixture
def recorded_bridge(env,monkeypatch):
    """Five 35-second recorded scenes, actual v3 prefix and v4 suffix packages."""
    from video_workbench import film_appearance_context
    from video_workbench.production_sequence_store import ProductionSequenceStore
    env.project=current_plan_fixture(env.store,env.joint,seed(env.store,env.joint,count=5))
    with env.store.transaction() as db:
        project=env.store._project(db,OWNER,env.project['id'])
        for scene in project['scenes']:scene['leading_seconds']=scene['trailing_seconds']=0
        db.execute('UPDATE joint_plan_heads SET applied_binding_sha256=? WHERE project_id=?',
            (env.joint._binding(project),project['id']))
        env.store._save(db,project)
    env.project=env.store.project(OWNER,env.project['id'])
    env.runs.sequence_store=ProductionSequenceStore(env.path/'sequences.db')
    env.creation.runtime_capabilities['runtime_identity']['admission_id']='hyperframes-film-execution-v1@'+'1'*64
    env.creation.configuration['runtime_capabilities']=deepcopy(env.creation.runtime_capabilities)
    env.creation.configuration.update(profile=role.PROFILE,bundle_manifest_sha256=role.BUNDLE_MANIFEST_SHA256)
    seal(env.creation.configuration);env.facade.identity=env.creation.configuration_sha256
    old=deepcopy(env.creation.configuration)
    old['bundle_manifest_sha256']=role.HISTORICAL_BUNDLES['animation-film-module-v3'][1];seal(old)
    def old_appearance(task,package=None,*,placed_module=None):
        assert placed_module is None
        return film_appearance_context.attach_predecessor_appearance(task,package) if package is not None else task

    def finish_recorded_module():
        # The original v1 author inputs predate the mixed rendering offer.
        # Recreate a pending row before freezing the input or any package.
        child=children(env,'film_module_operations')[-1]
        with env.store.transaction() as db:
            op=env.creation._read(db,'module',child['id'])
            assert op['status']=='queued' and op['input_sha256'] is None
            core=op['document']['core_task']
            offer=op.pop('spatial_rendering')
            original=core['constraints'].pop('spatial_rendering')
            assert original==offer
            core['scene']['instruction']=core['scene']['instruction'].replace('\n\n'+'\n'.join(offer['instructions']),'',1)
            env.creation._write(db,op)
        finish_module(env,child['id'])
    with monkeypatch.context() as legacy:
        legacy.setattr(env.creation,'configuration',old);legacy.setattr(env.facade,'identity',old['sha256'])
        legacy.setattr(film_appearance_context,'attach_structured_recording_predecessor_appearance',old_appearance)
        run=begin(env,'recorded-runtime-source')
        # New projects require scene choices. Model an already queued historical
        # recording here, before per-shot routing was part of the run journal.
        with env.store.transaction() as db:
            historical=env.runs._read(db,run['id'],OWNER)
            del historical['rendering_route']
            env.runs._write(db,historical)
        audio_phase(env,seconds=(5,7,12,7,4))
        finish_recorded_module();env.runs.tick()
        finish_recorded_module()
        def reject(*args,**kwargs):raise ServiceError('film_appearance_reference_instruction_too_large',413)
        legacy.setattr(env.facade,'start_module',reject);env.runs.tick();env.runs.tick()
    revision=env.store.project(OWNER,env.project['id'])['revision']
    env.runs.retry_module(OWNER,run['id'],revision,'recorded-runtime-preparation')
    for index in range(2,5):
        env.runs.tick();finish_recorded_module()
    env.runs.tick()
    with env.store.transaction() as db:
        source=env.runs._read(db,run['id'],OWNER)
        child=json.loads(db.execute('SELECT document FROM film_render_operations WHERE id=?',
            (source['draft_render_id'],)).fetchone()[0])
        child.update(status='cancelled',error='media_render_cancelled',stop_proven=True,
            submit_attempted=True,finished_at=child['deadline_at']+2)
        db.execute('UPDATE film_render_operations SET document=? WHERE id=?',(packed(child),child['id']))
    env.runs.tick()
    with env.store.transaction() as db:source=env.runs._read(db,run['id'],OWNER)
    assert source['status']=='failed' and source['phase']=='draft' and source['film']['total_seconds']==35
    target_runtime=deepcopy(env.creation.runtime);target_runtime['image_digest']='sha256:'+'9'*64
    image='registry.internal/renderer:latest@'+target_runtime['image_digest']
    execution=seal(dict(schema='video.hyperframes-film-execution-admission.v1',status='admitted',
        scope='technical_execution_only_not_agent_profile_or_human_approval',image=image,
        runtime_fingerprint=deepcopy(target_runtime),trusted_host_sha256=deepcopy(env.creation.hosts),
        evidence={name:dict(reference='synthetic-'+name,sha256=digest(name)) for name in ('job','media','cancellation')}))
    target_caps=deepcopy(env.creation.runtime_capabilities)
    target_caps['runtime_identity'].update(image_digest=target_runtime['image_digest'],
        admission_id='hyperframes-film-execution-v1@'+execution['sha256'])
    target_kwargs=dict(image=image,
        runtime_fingerprint=target_runtime,runtime_capabilities=target_caps,
        trusted_host_sha256=deepcopy(env.creation.hosts),host_files=deepcopy(env.creation.host_files),
        assets=deepcopy(env.creation.assets),execution_admission_sha256=execution['sha256'])
    policy,packages=build_policy(env,source,target_kwargs)
    folder=env.path/'recorded-export';folder.mkdir()
    for name in admission.EVIDENCE_FIELDS:(folder/(name+'.json')).write_bytes(canonical_bytes(dict(kind=name,synthetic=True)))
    policy_file=folder/'policy.json';policy_file.write_bytes(canonical_bytes(policy))
    release_file=folder/'release.json';release_file.write_bytes(canonical_bytes(dict(schema='video.film-production-release.v1',
        image=image,runtime_fingerprint=target_runtime,runtime_capabilities=target_caps,
        trusted_host_sha256=env.creation.hosts,execution_admission=execution)))
    token_file=folder/'token';token_file.write_text('synthetic-token-for-read-only-tests-'+'a'*32)
    settings_env=dict(VIDEO_FILM_RECORDED_EXPORT_ENABLED='1',VIDEO_FILM_RECORDED_EXPORT_RELEASE_FILE=str(release_file.resolve()),
        VIDEO_FILM_RECORDED_EXPORT_ADMISSION_FILE=str(policy_file.resolve()),VIDEO_FILM_RECORDED_EXPORT_URL='http://recorded-export.invalid',
        VIDEO_FILM_RECORDED_EXPORT_TOKEN_FILE=str(token_file.resolve()))
    settings=FilmRecordedExportSettings.from_env(settings_env)
    return SimpleNamespace(env=env,source=source,policy=policy,packages=packages,target_kwargs=target_kwargs,
        target_configuration=admission.execution_configuration(policy),settings=settings,settings_env=settings_env)


def test_recorded_bridge_keeps_author_identity_and_uses_separate_export_configuration(recorded_bridge):
    case=recorded_bridge
    assert case.settings.validate_author_configuration(case.env.creation.configuration)
    assert case.settings.revalidate()
    assert case.source['film']['total_seconds']==35 and len(case.policy['source']['recordings'])==5
    assert len(case.policy['source']['configurations'])==2
    assert [p['profile']['bundle_revision'] for p in case.packages]==['animation-film-module-v3']*2+['animation-film-module-v4']*3
    assert case.settings.configuration==case.target_configuration
    assert case.settings.configuration['sha256']!=case.env.creation.configuration_sha256
    assert case.source['film_creation_configuration']['configuration_sha256']==case.env.creation.configuration_sha256
    # The exact inventory is operator data; five scenes/35 seconds are this
    # fixture's scope, never an enduring global product limit.
    for count in (1,24):
        policy=deepcopy(case.policy);source=policy['source'];scenes=[];modules=[];audio=[]
        for index in range(count):
            scene=deepcopy(case.policy['source']['film']['scenes'][0]);scene.update(scene_id='scene-'+str(index),
                audio_version_id='audio-version-'+str(index),start_seconds=index*5,end_seconds=(index+1)*5)
            module=deepcopy(case.policy['source']['modules'][0]);module.update(scene_id=scene['scene_id'],
                operation_id='module-op-'+str(index),version_id='module-version-'+str(index))
            recording=deepcopy(case.policy['source']['recordings'][0]);recording.update(scene_id=scene['scene_id'],
                operation_id='audio-op-'+str(index),audio_version_id=scene['audio_version_id'])
            scenes.append(scene);modules.append(module);audio.append(recording)
        source['film'].update(scenes=scenes,total_seconds=count*5)
        source.update(film_sha256=digest(source['film']),modules=modules,recordings=audio)
        seal(policy)
        assert len(admission.validate_policy(policy)['source']['modules'])==count


def test_recorded_receipt_cannot_select_another_run_intent_package_or_wav(recorded_bridge):
    case=recorded_bridge;key='production-run:'+case.source['id']+':draft:retry:'+'a'*32
    receipt=admission.make_receipt(case.policy,case.source,case.source['id'],case.target_configuration,export_intent_key=key)
    arguments=dict(film=case.source['film'],module_targets=case.source['module_targets'],target_run_id=case.source['id'],
        target_configuration_sha256=case.target_configuration['sha256'])
    assert admission.validate_packages(case.policy,receipt,case.packages,**arguments)==case.policy['source']['runtime_identity']
    with case.env.store.transaction() as db:
        recordings=case.env.creation._recordings(db,case.env.store._project(db,OWNER,case.source['project_id']),case.source['film'])
    assert admission.validate_recordings(case.policy,recordings)
    assert receipt['new_scene_modules']==receipt['new_recordings']==0 and receipt['whole_film_renders']==1
    assert receipt['max_timeout_seconds']==3600
    limited=deepcopy(case.policy);limited['budget']['max_timeout_seconds']=1200;seal(limited)
    limited_configuration=admission.execution_configuration(limited)
    limited_receipt=admission.make_receipt(limited,case.source,case.source['id'],limited_configuration,export_intent_key=key)
    assert limited_receipt['max_timeout_seconds']==1200
    over=deepcopy(limited_receipt);over['max_timeout_seconds']=3600;seal(over)
    with pytest.raises(ServiceError):
        admission.validate_receipt(limited,over,target_run_id=case.source['id'],
            target_configuration_sha256=limited_configuration['sha256'])
    for change in ('run','key','configuration','wav'):
        altered=deepcopy(receipt)
        if change=='run':altered['target_run_id']='different-run'
        elif change=='key':altered['export_intent_key']='production-run:'+case.source['id']+':draft:retry:'+'b'*32
        elif change=='configuration':altered['target_configuration_sha256']='0'*64
        else:altered['recording_sha256s'][0]='0'*64
        seal(altered)
        with pytest.raises(ServiceError):
            admission.validate_receipt(case.policy,altered,target_run_id=case.source['id'],
                target_configuration_sha256=case.target_configuration['sha256'],export_intent_key=key)
    with pytest.raises(ServiceError):
        admission.make_receipt(case.policy,case.source,'new-run',case.target_configuration,export_intent_key=key)
    with pytest.raises(ServiceError):
        admission.validate_packages(case.policy,receipt,list(reversed(case.packages)),**arguments)
    changed=deepcopy(recordings);changed[0]['data']=changed[0]['data'][:-1]+bytes([changed[0]['data'][-1]^1])
    with pytest.raises(ServiceError):admission.validate_recordings(case.policy,changed)
    original=deepcopy(case.source);original['library_binding']={'different':True}
    with pytest.raises(ServiceError):admission.validate_source_run(case.policy,original)


def test_recorded_policy_rejects_rehashed_capability_budget_and_inventory_expansion(recorded_bridge):
    case=recorded_bridge
    for change in ('author','recording','exports','timeout','engines','target_resource','module_config','audio','delta','bool_budget','bool_timeout','evidence_path'):
        policy=deepcopy(case.policy)
        if change=='author':policy['budget']['new_scene_modules']=1
        elif change=='recording':policy['budget']['new_recordings']=1
        elif change=='exports':policy['budget']['whole_film_renders']=2
        elif change=='timeout':policy['budget']['max_timeout_seconds']=3601
        elif change=='engines':policy['target']['runtime_capabilities']['allowed_engines'].append('canvas')
        elif change=='target_resource':policy['target']['resource_authoring']={}
        elif change=='module_config':policy['source']['modules'][0]['configuration_sha256']='0'*64
        elif change=='audio':policy['source']['recordings'][0]['audio_sha256']='0'*64
        elif change=='delta':policy['host_delta']=[dict(file='hyperframes_film_browser.mjs',source_sha256='0'*64,target_sha256='1'*64)]
        elif change=='bool_budget':policy['budget']['whole_film_renders']=True
        elif change=='bool_timeout':policy['budget']['max_timeout_seconds']=True
        else:policy['evidence']['runtime_delta']['reference']='subdirectory/report.json'
        seal(policy)
        with pytest.raises(ServiceError):admission.validate_policy(policy)


def test_recorded_settings_keep_ordinary_env_and_reopen_inert_evidence(recorded_bridge):
    case=recorded_bridge;env=deepcopy(case.settings_env)
    env.update(VIDEO_FILM_SOURCE_RUNTIME_ADMISSION_FILE='unused-original-twelve-policy',
        VIDEO_FILM_MANIM_ADMISSION_FILE='unused-original-manim-context')
    before=deepcopy(env);loaded=FilmRecordedExportSettings.from_env(env)
    assert env==before and loaded.configuration==case.settings.configuration
    evidence=Path(loaded.policy_file).parent/next(iter(loaded.policy['evidence'].values()))['reference']
    evidence.write_bytes(canonical_bytes(dict(changed=True)))
    with pytest.raises(ServiceError,match='evidence_changed'):loaded.revalidate()
    with pytest.raises(ValueError):FilmRecordedExportSettings.from_env(env)
    assert FilmRecordedExportSettings.from_env({}) is None
