"""Directed first shots with a character from the project's own Git archive."""
from copy import deepcopy
from hashlib import sha256

import pytest

from agent_service.contracts import ServiceError, digest
from test_character_art_handoff import canvas_creation
from test_film_direction import prepare, ready_cast
from test_production_film_runs import env
from test_production_runs import OWNER, children
from video_workbench.app import ProductionRunRequest
from video_workbench.art_library import build_lock

ORIGINAL = b'function paint(ctx){ctx.fillRect(1,2,3,4)}\n'
SOURCE = ORIGINAL + b'export function drawCharacter(ctx,pose){paint(ctx)}\n'
GUIDE = 'Call drawCharacter(ctx,{x:10,y:20}) for the archived actor.'


def archive(repo, pid, *, allowed=None):
    module = dict(id='painter', kind='character', entry='character.mjs',
        interface=dict(online_character='canvas-rig.v1', guide=GUIDE),
        runtime=dict(engine='canvas'), license='Project use only',
        files={'character.mjs': sha256(SOURCE).hexdigest()},
        source=dict(kind='project-archive', sha256=sha256(ORIGINAL).hexdigest()),
        allowed_projects=[pid] if allowed is None else allowed)
    manifest = dict(schema='video.series-art.v1', series_id='project-cast-' + pid, modules=[module])
    commit = repo.publish(manifest, {'character.mjs': SOURCE})['commit']
    return repo.lock(manifest['series_id'], commit)


def trial(p, job, lock):
    return ProductionRunRequest(expected_revision=p['revision'], direction_id=job['id'],
        joint_plan_version_id='adopted-plan-1', audio_mode='silent',
        production_scope=dict(mode='trial'), art_lock=lock).model_dump(exclude_none=True)


def test_archived_actor_is_the_only_character_in_the_first_module(env, monkeypatch, tmp_path):
    project, job, repo = ready_cast(env, monkeypatch, tmp_path, publish=False)
    pid = project['id']
    old = env.runs.character_studies.lock_for(OWNER, pid, job['candidate_id'])
    creation = canvas_creation(env, repo, revision='4')
    lock = archive(repo, pid)
    request = trial(project, job, lock)
    request.pop('direction_id')
    run = env.runs.start(OWNER, pid, request, 'archive-first')
    assert env.runs.start(OWNER, pid, request, 'archive-first')['id'] == run['id']
    assert run['direction_sha256'] == digest(job['plan'])
    assert run['art_lock'] == lock and run['art_lock_sha256'] == lock['manifest_sha256']
    assert not run.get('character_candidate_id')
    assert run['production_scope']['authorized_indices'] == [0]
    assert run['production_scope']['requires_selection']
    env.runs.tick()
    child, = children(env, 'film_module_operations')
    assert child['configuration']['profile_revision'] == '4'
    assert child['deadline_at'] - child['created_at'] == 3600
    assert child['request']['current_scene_index'] == 0 and child['request']['art_lock'] == lock
    assert child['request']['require_online_character'] is True
    prepared = creation.prepare_module(child['id'], env.adapter)
    doc = prepared['document']
    path = f'assets/art/project-cast-{pid}/painter/character.mjs'
    assert doc['art_direction']['scene_plan']['action'] == job['plan']['scenes'][0]['action']
    assert doc['constraints']['online_characters'] == dict(required=True, sources={path: SOURCE.decode()})
    assert GUIDE in doc['scene']['instruction'] and f"'/project/{path}'" in doc['scene']['instruction']
    assert doc['assets'][path] == sha256(SOURCE).hexdigest() and prepared['input_sha256'] == digest(doc)
    with env.store.transaction() as db:
        assets = creation._assets_for_operations(db, OWNER, [child['id']])
    assert assets[path] == SOURCE
    assert env.runs.character_studies.lock_for(OWNER, pid, job['candidate_id']) == old


def test_archive_cannot_override_direction_scope_or_git_identity(env, monkeypatch, tmp_path):
    project, job, repo = ready_cast(env, monkeypatch, tmp_path, publish=False)
    pid = project['id']
    canvas_creation(env, repo, revision='4')
    lock = archive(repo, pid)
    request = trial(project, job, lock)
    package = repo.read(lock['series_id'], lock['modules']['painter']['commit'])
    forged = deepcopy(package['manifest'])
    forged['modules'][0]['interface']['guide'] = 'changed after publication'
    fake = build_lock(forged, package['files'], repository=repo.git.remote, commit=package['commit'])
    wrong_remote = build_lock(package['manifest'], package['files'], repository='other.git',
        commit=package['commit'])
    for label, changes, error in [
        ('chapter', dict(production_scope=dict(mode='chapter')), 'direction_cast_required'),
        ('batch', dict(production_scope=dict(mode='batch', count=1)), 'direction_cast_required'),
        ('other-direction', dict(direction_id='a' * 32), 'direction_not_found'),
        ('old-candidate', dict(character_candidate_id=job['candidate_id']), 'direction_incompatible'),
        ('other-project', dict(art_lock=archive(repo, 'another-project', allowed=[pid])), 'direction_cast_required'),
        ('forged', dict(art_lock=fake), 'series_art_locked_module_changed'),
        ('other-remote', dict(art_lock=wrong_remote), 'series_art_repository_invalid'),
    ]:
        with pytest.raises(ServiceError, match=error):
            env.runs.start(OWNER, pid, dict(request, **changes), 'archive-' + label)
    for missing in ('production_scope',):
        with pytest.raises(ServiceError, match='direction_cast_required'):
            env.runs.start(OWNER, pid, {k: v for k, v in request.items() if k != missing}, 'missing-' + missing)
    assert not children(env, 'production_runs') and not children(env, 'film_module_operations')


def test_no_direction_id_requires_authorized_lock(env, monkeypatch, tmp_path):
    project, job, repo = ready_cast(env, monkeypatch, tmp_path, publish=False)
    pid = project['id']
    canvas_creation(env, repo, revision='4')
    request = trial(project, job, archive(repo, pid))
    request.pop('direction_id')
    for label, changes in [
        ('missing-lock', {'art_lock': None}),
        ('no-permission', {'art_lock': archive(repo, pid, allowed=['other'])}),
        ('cross-project', {'art_lock': archive(repo, 'other', allowed=[pid])}),
        ('chapter', {'production_scope': {'mode': 'chapter'}}),
        ('batch', {'production_scope': {'mode': 'batch', 'count': 1}}),
    ]:
        with pytest.raises(ServiceError):
            env.runs.start(OWNER, pid, dict(request, **changes), 'no-direction-' + label)
    assert not children(env, 'production_runs') and not children(env, 'film_module_operations')


def test_archive_trial_uses_adopted_plan_without_a_ready_direction_job(env, monkeypatch, tmp_path):
    studio, project, job = prepare(env, lead='artist')
    from test_art_library import repository
    repo = repository(tmp_path)
    canvas_creation(env, repo, revision='4')
    request = trial(project, job, archive(repo, project['id']))
    request.pop('direction_id')
    run = env.runs.start(OWNER, project['id'], request, 'archive-pending-direction')
    assert run['direction_sha256'] == digest(job['plan'])
    env.runs.tick()
    child, = children(env, 'film_module_operations')
    assert child['request']['current_scene_index'] == 0
    assert child['request']['art_lock'] == request['art_lock']


def test_archive_requires_this_project_on_the_allowlist(env, monkeypatch, tmp_path):
    project, job, repo = ready_cast(env, monkeypatch, tmp_path, publish=False)
    pid = project['id']
    canvas_creation(env, repo, revision='4')
    request = trial(project, job, archive(repo, pid, allowed=['another-project']))
    with pytest.raises(ServiceError, match='direction_cast_required'):
        env.runs.start(OWNER, pid, request, 'archive-permission')
    assert not children(env, 'production_runs')


def test_archive_requires_a_lead_on_the_first_shot(env, monkeypatch, tmp_path):
    project, job, repo = ready_cast(env, monkeypatch, tmp_path, publish=True)
    pid = project['id']
    canvas_creation(env, repo, revision='4')
    assert not job['plan']['scenes'][0]['actor']
    with pytest.raises(ServiceError, match='direction_cast_required'):
        env.runs.start(OWNER, pid, trial(project, job, archive(repo, pid)), 'archive-no-lead')
    assert not children(env, 'production_runs')
