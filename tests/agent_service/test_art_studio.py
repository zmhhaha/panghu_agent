"""Offline Pi worker, stopped artifact and candidate routing boundaries."""
from base64 import b64decode
from copy import deepcopy
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.contracts import InlineFile, ServiceError, canonical_bytes, digest
from agent_service.deploy.acceptance_probe import candidate_config
from agent_service.deploy.art_studio_catalog import CALLER, measure_art_studio_bundle, prepare_art_studio_catalog
from agent_service.deploy.animation_worker_host import project_animation_worker_host
from agent_service.deploy.evaluation_review_task import review_task_matches
from agent_service.deploy.video_catalog import VideoCatalogError
from agent_service.engines import StopEvidence
from agent_service.evaluation_skills import AESTHETIC_DIMENSIONS
from agent_service.profiles import implementation, video_art_studio as studio
from test_animation_review_catalog import public_config
from test_candidate_scenario import synthetic_source_root_owner, write_scenario


SHEET = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')
CTX = dict(system='Supply an original drawing.',task=dict(brief='painter'))
IMAGE = 'registry.test/worker:latest@sha256:' + 'd'*64


@pytest.fixture
def skills(tmp_path,monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]/'video_workbench'))
    from combined_review_fixture import repository
    return repository(tmp_path)


def staged(tmp_path,mode,*,skill=None,poster=None,revision='1'):
    doc = studio.build_input(mode,CTX,poster)
    refs = [InlineFile.from_bytes(studio.INPUT_NAME,canonical_bytes(doc))]
    if poster:
        refs.append(InlineFile.from_bytes(studio.IMAGE_NAME,poster))
    root = tmp_path/'inputs'
    root.mkdir(exist_ok=True)
    for r in refs:
        (root/r.name).write_bytes(r.content())
    task = dict(input_sha256=digest(doc))
    if skill:
        task.update(evaluation_skill_binding=skill)
    env = SimpleNamespace(task=task,inputs=refs,profile=studio.PROFILE,profile_revision=revision,
                          attempt_id=str(uuid4()),checkpoint_inputs=[],checkpoint_ref=None)
    return implementation(studio.PROFILE, revision),env,doc


def collect(tmp_path,job,result):
    profile,env,doc = job
    proof = StopEvidence(execution_id=env.attempt_id,all_writers_stopped=True,resource_ids=('pi-test',))
    (tmp_path/'output.json').write_bytes(canonical_bytes(result))
    item, = profile.collect_output(tmp_path,env,proof)
    assert item.name==studio.RESULT_NAME
    return studio.validate_result(json.loads(item.content()),env.task['input_sha256'],doc)


@pytest.mark.parametrize('mode,result',[
    ('artwork',dict(proportions={},art={})),
    ('performance',dict(keys=[[0,'happy']])),
    ('character',dict(proportions={},palette={},features={},details=[]))])
def test_modes_bind_original_payload_and_profile(tmp_path,mode,result):
    job = staged(tmp_path,mode,poster=SHEET if mode=='performance' else None)
    profile,env,doc = job
    assert profile.required_tools==('read_inputs','write')
    profile.validate_inputs(tmp_path,env.task)
    assert 'read_inputs' in profile.build_prompt(env.task)
    assert collect(tmp_path,job,result)==dict(schema=studio.RESULT_SCHEMA,mode=mode,
                                              input_sha256=digest(doc),result=result)
    with pytest.raises(ServiceError):
        collect(tmp_path,job,dict(result,source='new module'))
    env.attempt_id = 'new'
    with pytest.raises(ServiceError,match='writers_not_stopped'):
        profile.collect_output(tmp_path,env,None)


def opinion():
    return dict(passed=True,summary='轮廓清晰',issues=[],aesthetics={
        k:dict(status='positive',evidence='visible',suggestion='',frame_ids=['sheet'])
        for k in AESTHETIC_DIMENSIONS})


@pytest.mark.parametrize('story_action',[None, '抬眼后伸手取笔'])
def test_performance_motion_bound_to_story_direction(story_action):
    context = dict(CTX,task=dict(CTX['task'],story_action=story_action))
    source = studio.build_input('performance',context,SHEET)
    value = dict(schema=studio.RESULT_SCHEMA,mode='performance',input_sha256=digest(source),
                 result=dict(keys=[[0,'happy']]))
    with_motion = dict(value,result=dict(value['result'],motion={}))
    right, wrong = (with_motion,value) if story_action else (value,with_motion)
    assert studio.validate_result(right,digest(source),source)==right
    with pytest.raises(ServiceError,match='art_studio_acting_invalid'):
        studio.validate_result(wrong,digest(source),source)


@pytest.mark.parametrize('mode',list(studio.REVIEWS))
def test_skill_and_original_sheet_bound_to_exact_role(tmp_path,skills,mode):
    binding = skills.freeze(studio.REVIEWS[mode])
    job = staged(tmp_path,mode,skill=binding,poster=SHEET)
    profile,env,doc = job
    expected = dict(input_sha256=digest(doc))
    assert review_task_matches(studio.PROFILE,env.task,expected)
    prompt = profile.build_prompt(env.task)
    assert binding['files']['references/guidance.md'] in prompt
    assert binding['aesthetics']['files']['references/guidance.md'] in prompt
    assert collect(tmp_path,job,opinion())['result']['passed']
    for bad in (None,skills.freeze('production-review'),skills.freeze(
                next(skill for skill in studio.REVIEWS.values() if skill!=binding['skill_id']))):
        with pytest.raises(ServiceError):
            profile.validate_inputs(tmp_path,dict(expected,evaluation_skill_binding=bad) if bad else expected)
    wrong = opinion()
    wrong['aesthetics']['style']['frame_ids']=['invented']
    with pytest.raises(ServiceError,match='evidence_invalid'):
        collect(tmp_path,job,wrong)
    with pytest.raises(ServiceError):
        collect(tmp_path,job,dict(opinion(),issues=['problem']))
    (tmp_path/'inputs'/'sheet.png').write_bytes(SHEET[:32]+b'!' +SHEET[33:])
    with pytest.raises(ServiceError,match='sheet_changed'):
        collect(tmp_path,job,opinion())


def test_unexpected_files_skill_and_mismatched_mode_are_blocked(tmp_path,skills):
    with pytest.raises(ServiceError):
        studio.build_input('art-review',CTX,None)
    for planner_mode in ('guide', 'sequence'):
        with pytest.raises(ServiceError):
            studio.build_input(planner_mode,CTX)
    with pytest.raises(ServiceError):
        studio.build_input('art-review',CTX,b'no image')
    job = staged(tmp_path,'artwork',skill=skills.freeze(studio.REVIEWS['art-review']))
    with pytest.raises(ServiceError,match='skill_mismatch'):
        job[0].validate_inputs(tmp_path,job[1].task)
    job = staged(tmp_path,'artwork')
    (tmp_path/'inputs'/'unlisted.json').write_text('{}')
    with pytest.raises(ServiceError,match='files_invalid'):
        job[0].validate_inputs(tmp_path,job[1].task)


def prepare(base,**options):
    values = dict(source_pool_id='existing-pool',worker_image=IMAGE,resource_manifests=measure_art_studio_bundle()[0])
    values.update(options)
    return prepare_art_studio_catalog(base,**values)


def test_catalog_uses_measured_input_tools_and_no_inherited_acceptance():
    initial = public_config(vision=True)
    original = deepcopy(initial)
    candidate,hosts,report = prepare(initial)
    assert initial==original
    host = hosts[studio.PROFILE]
    config,policy,binding = candidate_config(host)
    assert host['profile']['max_timeout_seconds'] == 1800
    assert next(row for row in candidate['task_contracts'] if row['name'] == studio.PROFILE)['max_timeout_seconds'] == 1800
    assert binding.acceptance is None and not policy.enabled
    assert project_animation_worker_host(host)==host
    assert not candidate['routes'][-1]['enabled'] and not candidate['kubernetes_workers'][-1]['enabled']
    assert candidate['callers'][-1]==dict(caller=CALLER,tenant='internal',token_ref=CALLER,profiles=[studio.PROFILE])
    assert report['model_requests']==0 and not report['acceptance_created']
    assert prepare(candidate)[0]==candidate
    assert set(candidate['tool_environments'][-1]['tools'])=={'read_inputs','write'}
    with pytest.raises(VideoCatalogError):
        prepare(public_config(vision=False))
    with pytest.raises(VideoCatalogError):
        prepare(initial,worker_image=IMAGE.replace('latest','v1'))
    with pytest.raises(VideoCatalogError):
        prepare(initial,resource_manifests={})
    initial['callers'][0]['token_ref']=CALLER
    with pytest.raises(VideoCatalogError):
        prepare(initial)


def test_catalog_upgrade_keeps_revision_one_contract_and_route(monkeypatch):
    with monkeypatch.context() as old:
        old.setattr(studio, 'PROFILE_REVISION', '1')
        old.setattr(studio, 'TASK_TIMEOUT_SECONDS', 600)
        previous, _, _ = prepare(public_config(vision=True))
    previous_contract = next(row for row in previous['task_contracts'] if row['name'] == studio.PROFILE)
    previous_route = next(row for row in previous['routes'] if row['profile'] == studio.PROFILE)
    upgraded, hosts, _ = prepare(previous)
    assert previous_contract in upgraded['task_contracts'] and previous_contract['max_timeout_seconds'] == 600
    assert previous_route in upgraded['routes'] and previous_route['profile_revision'] == '1'
    assert hosts[studio.PROFILE]['profile']['revision'] == '2'
    assert next(row for row in upgraded['task_contracts'] if row['name'] == studio.PROFILE
                and row['revision'] == '2')['max_timeout_seconds'] == 1800


def test_candidate_scenario_uses_frozen_image_and_binding(tmp_path,skills,synthetic_source_root_owner):
    from agent_service.deploy.candidate_scenario import load_scenario
    _,hosts,_ = prepare(public_config(vision=True))
    _,policy,_ = candidate_config(hosts[studio.PROFILE])
    skill = skills.freeze('character-performance-review')
    profile,env,doc = staged(tmp_path,'performance-review',skill=skill,poster=SHEET)
    files = {item.name:item.content() for item in env.inputs}
    path,src,_ = write_scenario(tmp_path/'scenario',studio.PROFILE,env.task,files)
    scenario = load_scenario(path,src,None,policy)
    assert scenario.files==files and scenario.document['task']==env.task
    assert scenario.metadata['production_acceptance_created'] is False


def test_original_png_reaches_measured_pi_reader(tmp_path,skills):
    from agent_service.input_tools import verified_read_inputs_extension
    node = shutil.which('node')
    if not node:
        pytest.skip('Node required for Pi reader execution')
    profile,env,doc = staged(tmp_path,'art-review',skill=skills.freeze('art-design-review'),poster=SHEET)
    profile.validate_inputs(tmp_path,env.task)
    module = verified_read_inputs_extension().resolve().as_uri()
    script = ('import {readInputs} from ' + json.dumps(module) + ';'
              'process.stdout.write(JSON.stringify(await readInputs({})));')
    completed = subprocess.run([node,'--input-type=module','-e',script],cwd=tmp_path,
                               check=True,capture_output=True,timeout=15)
    manifest,label,image = json.loads(completed.stdout)['content']
    assert canonical_bytes(doc).decode() in manifest['text'] and 'sheet.png' in label['text']
    assert image['mimeType']=='image/png' and b64decode(image['data'])==SHEET
