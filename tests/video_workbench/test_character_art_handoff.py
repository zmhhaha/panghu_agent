"""Exercise real Git reads, trial admission, author task freezing and production assets."""
from copy import deepcopy
from hashlib import sha256

import pytest

from agent_service.contracts import ServiceError, digest
from test_art_library import SERIES, repository
from test_production_film_runs import current_plan_fixture, env
from test_production_runs import OWNER, children
from video_workbench.art_library import build_lock
from video_workbench.character_rig import RUNTIME_GUIDE, compile_module, example_design, rig_interface
from video_workbench.film_creation_store import FilmCreationStore


def package():
    design = example_design()
    raw = compile_module(design).encode()
    interface = dict(guide=RUNTIME_GUIDE, online_character='canvas-rig.v1', rig=rig_interface(design))
    actor = dict(id='lead', kind='character', files={'character.mjs': sha256(raw).hexdigest()},
                 entry='character.mjs', interface=interface, runtime={'engine': 'canvas'}, license='test')
    return dict(schema='video.series-art.v1', series_id=SERIES, modules=[actor]), {'character.mjs': raw}


def test_character_interface_must_match_git_version(tmp_path):
    repo = repository(tmp_path)
    manifest, files = package()
    version = repo.publish(manifest, files)
    manifest['modules'][0]['interface']['guide'] = 'forged metadata'
    lock = build_lock(manifest, files, commit=version['commit'], repository=repo.git.remote)
    with pytest.raises(ServiceError, match='locked_module_changed'):
        repo.locked_files(lock)


def test_character_entry_is_a_real_asset_in_the_formal_browser_bundle():
    from test_hyperframes_film_project import inputs, explicit_clock
    from test_hyperframes_film_browser import bundle_inputs
    from video_workbench.art_library import module_assets
    from video_workbench.hyperframes_film_browser import compile_film_browser_bundle, verify_film_browser_bundle
    from video_workbench.hyperframes_film_project import compile_film_project
    manifest, files = package()
    lock = build_lock(manifest, files, commit='b' * 40, repository='test.git')
    work = inputs()
    work['assets'] = module_assets(lock, {'lead':files})
    asset, = work['assets']
    shot = work['modules'][0]
    shot['engine'] = 'canvas'
    shot['assets'] = [asset]
    src = ("import {drawCharacter} from '/project/" + asset + "'; let ctx;"
           "export function mount(root){let c=document.createElement('canvas');"
           "root.appendChild(c);ctx=c.getContext('2d');}"
           "export function renderAt(){drawCharacter(ctx,{x:100,y:125});}"
           "export function dispose(){}")
    shot['files'][shot['entry']] = src
    shot['files_sha256'][shot['entry']] = sha256(src.encode()).hexdigest()
    project = compile_film_project(**explicit_clock(work, {'scene-1'}))
    hosts = bundle_inputs()['host_files']
    bundle = compile_film_browser_bundle(project, width=1280, height=720, host_files=hosts,
        expected_project_manifest_sha256=sha256(project['manifest.json']).hexdigest())
    verify_film_browser_bundle(bundle, expected_bundle_sha256=sha256(bundle['browser-manifest.json']).hexdigest())
    assert bundle['project/' + asset] == files['character.mjs']
    assert asset.encode() in bundle['realms/scene_0/index.html']


def canvas_creation(env, repo, *, revision='2'):
    old = env.creation
    caps = deepcopy(old.runtime_capabilities)
    caps['allowed_engines'] = ['canvas']
    creation = FilmCreationStore(env.store, runtime_capabilities=caps, runtime_fingerprint=old.runtime,
        host_files=old.host_files, trusted_host_sha256=old.hosts, image=old.image,
        assets=old.assets, enabled=True, profile_revision=revision)
    creation.art_repository = repo
    env.facade.creation = env.creation = creation
    env.facade.identity = creation.configuration_sha256
    return creation


def test_workbench_publication_and_film_workflow_share_the_git_repository(env, tmp_path, monkeypatch):
    from video_workbench.app import create_app
    from video_workbench.film_creation_workflow import FilmCreationWorkflow

    repo = repository(tmp_path)
    monkeypatch.setenv('SERVICE_AUTH_ISSUER', 'https://issuer.test')
    monkeypatch.setattr('video_workbench.production_workspace._production_git', lambda: repo.git)
    creation = canvas_creation(env, None)
    workflow = FilmCreationWorkflow(creation, None, None, None)
    app = create_app(db_path=env.store.path, local_mode=True, background=False,
                     film_creation=workflow, trusted_hosts={'testserver'})
    publisher = app.state.character_studies.repository
    assert publisher is workflow.art_repository is creation.art_repository
    manifest, files = package()
    lock = publisher.lock(SERIES, publisher.publish(manifest, files)['commit'])
    assert creation._art_assets_for_lock(lock) == {f'assets/art/{SERIES}/lead/character.mjs': files['character.mjs']}


@pytest.mark.parametrize('revision', ['2', '4'])
def test_same_character_bytes_in_frozen_trial_and_production(env, tmp_path, revision):
    repo = repository(tmp_path)
    manifest, files = package()
    commit = repo.publish(manifest, files)['commit']
    lock = repo.lock(SERIES, commit)
    creation = canvas_creation(env, repo, revision=revision)
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, env.project['id'])
        project['series_id'] = SERIES
        env.store._save(db, project)
    project = current_plan_fixture(env.store, env.joint, project, engines=('canvas',))
    env.runs.start(OWNER, project['id'], dict(expected_revision=project['revision'],
        joint_plan_version_id='adopted-plan-1', audio_mode='silent', production_scope={'mode':'trial'},
        art_lock=lock), 'character-trial')
    env.runs.tick()
    operation, = children(env, 'film_module_operations')
    assert operation['request']['require_online_character'] is True
    op = creation.prepare_module(operation['id'], env.adapter)
    doc = op['document']
    assert op['input_sha256'] == digest(doc)
    asset = f'assets/art/{SERIES}/lead/character.mjs'
    assert doc['constraints']['online_characters'] == dict(
        required=True, sources={asset:files['character.mjs'].decode()})
    assert RUNTIME_GUIDE in doc['scene']['instruction']
    instruction = doc['scene']['instruction']
    if revision == '4':
        assert 'Shot staging:' in instruction
        assert 'unspecified anatomical left/right hands' in instruction
        assert 'Explicit user requirements' in instruction
        assert 'predecessor continuity' in instruction
    else:
        assert 'Shot staging:' not in instruction
    assert f"'/project/{asset}'" in doc['scene']['instruction']
    with env.store.transaction() as db:
        rendered = creation._assets_for_operations(db, OWNER, [op['id']])
    assert rendered[asset] == files['character.mjs']
    assert sha256(rendered[asset]).hexdigest() == doc['assets'][asset]


def test_unrelated_series_not_needed_for_published_study_trial(env, tmp_path):
    from video_workbench import character_author
    from video_workbench.character_studies import CharacterStudies

    repo = repository(tmp_path)
    creation = canvas_creation(env, repo)
    project = current_plan_fixture(env.store, env.joint, env.project, engines=('canvas',))
    pid = project['id']
    assert not project.get('series_id')
    design = example_design()
    poster = b'fixture-sheet'

    class Client:
        def execute(self, mode, system, task, image):
            if not image:
                return design, {}
            receipt = dict(sha256=sha256(poster).hexdigest(), model_request_completed=True)
            return (dict(summary='手臂完整', passed=True, issues=[]),
                    dict(model_image_evidence=dict(images=[receipt])))

    def author(*args, **kwargs):
        return character_author.author(*args, **kwargs, client=Client(),
                                       render=lambda _: (poster, b'fixture-movie'))

    studies = env.runs.character_studies = CharacterStudies(env.store, repo, author=author)
    study = studies.create(OWNER, pid, dict(brief='A test character', count=1), 'first-drawing')
    assert studies.step()
    completed, = studies.list(OWNER, pid)
    assert completed['status'] == 'completed', completed
    candidate, = completed['candidates']
    cid = candidate['id']
    trial = dict(expected_revision=project['revision'], joint_plan_version_id='adopted-plan-1',
                 audio_mode='silent', production_scope={'mode': 'trial'}, character_candidate_id=cid)
    with pytest.raises(ServiceError, match='character_not_published'):
        env.runs.start(OWNER, pid, trial, 'unpublished-trial')
    published = studies.publish(OWNER, pid, study['id'], cid)
    assert published['selected_candidate_id'] == cid
    from test_production_film_resources import plan
    with pytest.raises(ServiceError, match='character_preview_prefab_conflict'):
        env.runs.start(OWNER, pid, dict(trial, resource_plan=plan(env, index=0)), 'unavailable-prefab')
    assert not children(env, 'film_module_operations')
    admitted = env.runs.start(OWNER, pid, trial, 'published-trial')
    with env.store.transaction() as db:
        run = env.runs._read(db, admitted['id'], OWNER)
    assert run['character_candidate_id'] == cid
    assert run['production_scope']['authorized_indices'] == [0]
    assert run['art_lock'] == studies.lock_for(OWNER, pid, cid)
    env.runs.tick()
    child, = children(env, 'film_module_operations')
    assert child['request']['require_online_character'] is True
    assert child['request']['art_lock'] == run['art_lock']
    doc = creation.prepare_module(child['id'], env.adapter)['document']
    path = f'assets/art/cast-{cid}/character/character.mjs'
    assert doc['constraints']['online_characters'] == dict(
        required=True, sources={path:compile_module(design)})
    assert not env.store.project(OWNER, pid).get('series_id')
    with env.store.transaction() as db:
        assets = creation._assets_for_operations(db, OWNER, [child['id']])
    assert assets[path] == compile_module(design).encode()
