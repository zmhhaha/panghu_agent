"""Real frozen evaluation content through existing formal/CLI adapters.

All executors, media and HTTP peers are bounded fixtures. No paid model,
production service, new evaluation standard, or user acceptance is involved.
"""
from copy import deepcopy
import hashlib
import json
import shutil
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.evaluation_skills import configured_repository, EvaluationSkillRepository
from agent_service.profiles import video_animation_review as visual
from video_workbench.animation_lab_review import build_review_messages, SYSTEM_PROMPT
from video_workbench import animation_lab_evaluate as evaluation
from video_workbench.film_review_proxy import FilmReviewProxy, validate_request
from test_animation_polish import work as polish_work, step as polish_step, coordinator
from test_animation_creation_service import work as creation_work, complete as creation_complete
from test_animation_lab_evaluate import ready, Model
from test_film_creation_workflow import OWNER, env
from test_production_refinement_driver import baseline, state
from test_production_refinement_shared_sampling import driver
from test_visual_sampling_http import env as sampling_env, fake_decoder
from test_film_review_proxy import work as proxy_work, OWNER as PROXY_OWNER, binding as proxy_binding
from test_scene_space_production import gated_scene_env, scene_env, legacy_env, begin, finish, OWNER as SCENE_OWNER
from test_scene_source_recovery import recovery_env, raw_run, request_for as recovery_request
from test_scene_review_continuation import continuation_env, request_for as continuation_request


class NoNewFreeze:
    def freeze(self, skill_id):
        raise AssertionError('a frozen task consulted a newer repository')


def next_release(tmp_path):
    """A second real trusted release with identical evaluation text."""
    original = configured_repository()
    destination = tmp_path/'next-release'
    shutil.copytree(original.root, destination)
    catalog = json.loads((destination/'catalog.json').read_bytes())
    catalog['content_version'] = 'next-test-release'
    raw = canonical_bytes(catalog)
    (destination/'catalog.json').write_bytes(raw)
    return EvaluationSkillRepository(destination, hashlib.sha256(raw).hexdigest())


def test_current_formal_binding_keeps_original_complete_prompt_bytes():
    task = dict(input_sha256='a'*64)
    original = visual.VideoAnimationReviewInputProfile().build_prompt(task)
    binding = configured_repository().freeze('production-review')
    selected = visual.VideoAnimationReviewInputProfile().build_prompt(dict(task, evaluation_skill_binding=binding))
    assert selected.encode('utf-8') == original.encode('utf-8')
    assert visual.VideoAnimationReviewInputProfile.required_tools == ('read_inputs', 'write')
    for profile in (visual.VideoAnimationReviewProfile, visual.VideoAnimationReviewSequenceProfile,
                    visual.VideoAnimationReviewBatchProfile):
        with pytest.raises(ServiceError):
            profile().validate_task(dict(task, evaluation_skill_binding=binding))


def test_formal_context_freezes_before_sampling_and_forwarding_never_changes_input(env, sampling_env, tmp_path, monkeypatch):
    real = driver(env, sampling_env, tmp_path)
    context = real.freeze(OWNER, env.project['id'], baseline(env)); current = state(context)
    frozen = deepcopy(context['evaluation_skill_binding'])
    real.evaluation_skills = NoNewFreeze()
    fake_decoder(monkeypatch, duration=context['film']['total_seconds'])
    captured = []
    real.reviewer.upload = lambda document, files: deepcopy(files)
    def prepare(key, document, deadline, refs, **options):
        captured.append((deepcopy(document), deepcopy(options)))
        return lambda: dict(job_id=key, state='queued')
    real.reviewer.prepare_submission = prepare
    with pytest.raises(ServiceError, match='production_refinement_sampling_pending'):
        real.prepare('review', 'frozen-review', context, current)
    sampling_env.service.advance(OWNER, real._sampling_id('frozen-review', context, current))
    checksum, admission = real.prepare('review', 'frozen-review', context, current)
    assert admission()['state'] == 'queued'
    document, options = captured[-1]
    assert options == dict(evaluation_skill_binding=frozen)
    assert checksum == digest(document)
    assert 'evaluation_skill_binding' not in document
    assert document['goal'].endswith(context['film']['understanding_goal'])
    old_context = deepcopy(context); old_context.pop('evaluation_skill_binding')
    real.prepare('review', 'frozen-review', old_context, current)
    assert captured[-1] == (document, {})


def test_private_film_facade_retains_binding_through_recovery(proxy_work):
    service, gateway, peer, request = proxy_work
    frozen = configured_repository().freeze('production-review')
    request['evaluation_skill_binding'] = frozen
    document = deepcopy(request['document'])
    service.start(PROXY_OWNER, request)
    service.advance(PROXY_OWNER, request['operation_id'])
    assert peer.request['task']['evaluation_skill_binding'] == frozen
    assert peer.request['task']['input_sha256'] == digest(document)
    assert request['document'] == document and 'evaluation_skill_binding' not in document
    reopened = FilmReviewProxy(service.root, gateway, clock=lambda: 1000.)
    assert reopened.start(PROXY_OWNER, request)['state'] == 'queued'
    reopened.advance(PROXY_OWNER, request['operation_id'])
    assert peer.count('POST', '/v1/jobs') == 1
    assert reopened.lookup(PROXY_OWNER, request['operation_id'], proxy_binding(request))['job_id'] == request['operation_id']


def test_private_film_facade_rejects_bad_skill_without_storing_or_calling(proxy_work):
    service, _, peer, request = proxy_work
    request['evaluation_skill_binding'] = configured_repository().freeze('capability-review')
    with pytest.raises(ServiceError):
        validate_request(request)
    with pytest.raises(ServiceError):
        service.start(PROXY_OWNER, request)
    assert peer.calls == [] and service.pending() == []


def test_private_film_facade_cannot_switch_valid_releases_on_existing_operation(proxy_work, tmp_path):
    service, _, peer, request = proxy_work
    request['evaluation_skill_binding'] = configured_repository().freeze('production-review')
    service.start(PROXY_OWNER, request)
    changed = deepcopy(request)
    changed['evaluation_skill_binding'] = next_release(tmp_path).freeze('production-review')
    with pytest.raises(ServiceError, match='film_review_operation_conflict'):
        service.start(PROXY_OWNER, changed)
    assert peer.calls == []


def test_polish_freezes_and_resumes_exact_content_without_latest(polish_work, monkeypatch):
    assert polish_step(polish_work)['state'] == 'submitted'
    operation = polish_work['store'].operation(polish_work['lineage']['id']+':review')
    frozen = operation['media_versions'][0]['evaluation_skill_binding']
    assert polish_work['reviewer'].evaluation_skill_binding == frozen
    monkeypatch.setattr('agent_service.evaluation_skills.configured_repository', lambda: NoNewFreeze())
    polish_work['reviewer'].complete()
    assert polish_step(polish_work)['state'] == 'stage_completed'
    assert polish_work['store'].operation(operation['id'])['media_versions'][0]['evaluation_skill_binding'] == frozen
    assert polish_work['reviewer'].count('submit') == 1
    changed = deepcopy(frozen)
    changed['files']['references/guidance.md'] += '\nchanged after reservation'
    with pytest.raises(ServiceError, match='idempotency_conflict'):
        coordinator(polish_work).step(polish_work['lineage']['id'], **polish_work['kwargs'],
            evaluation_skill_binding=changed)


def test_creation_run_keeps_its_binding_after_release_becomes_unavailable(creation_work):
    service = creation_work['svc']
    frozen = deepcopy(service._read('alice', creation_work['run']['id'])['frozen']['evaluation_skill_binding'])
    service.evaluation_skills = NoNewFreeze()
    assert service.start('alice', creation_work['body'])['id'] == creation_work['run']['id']
    completed = creation_complete(creation_work)
    review_job = next(iter(creation_work['reviewer'].jobs.values()))
    assert review_job['evaluation_skill_binding'] == frozen
    saved = service._read('alice', completed['id'])
    review = service.revisions.operation(saved['lineage_id']+':review')
    assert review['media_versions'][0]['evaluation_skill_binding'] == frozen


def test_new_creation_run_uses_new_release_without_reinterpreting_existing_run(creation_work, tmp_path):
    service = creation_work['svc']
    original = service._read('alice', creation_work['run']['id'])
    repository = next_release(tmp_path)
    service.evaluation_skills = repository
    created = service.start('alice', dict(creation_work['body'], request_id=str(uuid4())))
    current = service._read('alice', created['id'])
    assert current['frozen']['evaluation_skill_binding'] == repository.freeze('production-review')
    assert current['frozen']['evaluation_skill_binding']['content_version'] == 'next-test-release'
    assert service._read('alice', original['id']) == original
    assert current['frozen']['creation_input'] != original['frozen']['creation_input']  # distinct creation ID
    assert current['frozen']['creation_input']['goal'] == original['frozen']['creation_input']['goal']
    assert creation_work['reviewer'].calls == creation_work['creator'].calls == []


def test_scene_static_review_uses_original_picture_package_and_frozen_gate(gated_scene_env):
    env = gated_scene_env
    run = begin(env, key='frozen-scene-evaluation')
    env.adapter.evaluation_skills = NoNewFreeze()
    finish(env)
    row = env.adapter._read(SCENE_OWNER, run['id'])
    assert row['status'] == 'completed', row.get('error')
    frozen = row['configuration']['evaluation_skill_binding']
    assert frozen['skill_id'] == 'picture-learning-review'
    assert row['review']['evaluation_skill_binding'] == frozen
    assert row['configuration']['preview_min_score'] == 80
    assert row['configuration']['max_pre_export_repairs'] == 1
    job = next(iter(env.reviewer.jobs.values()))
    assert job['evaluation_skill_binding'] == frozen
    assert 'evaluation_skill_binding' not in job['document']


def keep_historical_scene_configuration(monkeypatch):
    from video_workbench.scene_space_production import SceneSpaceProductionAdapter
    original = SceneSpaceProductionAdapter.freeze_configuration
    def unbound(self, owner, project_id, **options):
        options['freeze_evaluation'] = False
        return original(self, owner, project_id, **options)
    monkeypatch.setattr(SceneSpaceProductionAdapter, 'freeze_configuration', unbound)


@pytest.mark.parametrize('historical', [False, True])
def test_scene_source_recovery_inherits_binding_or_original_absence(request, monkeypatch, historical):
    if historical:
        keep_historical_scene_configuration(monkeypatch)
    env = request.getfixturevalue('recovery_env')
    parent = raw_run(env, env.source['id'])
    frozen = deepcopy(parent['scene_space_configuration'].get('evaluation_skill_binding'))
    env.adapter.evaluation_skills = NoNewFreeze()
    run = env.runs.recover_scene_source(SCENE_OWNER, parent['id'], recovery_request(env), 'keep-review-content')
    finish(env)
    assert env.runs.get(SCENE_OWNER, run['id'])['status'] == 'completed'
    saved = env.adapter._read(SCENE_OWNER, run['id'])
    assert saved['configuration'] == parent['scene_space_configuration']
    job = next(iter(env.reviewer.jobs.values()))
    assert job.get('evaluation_skill_binding') == frozen
    assert ('evaluation_skill_binding' in job) is not historical
    assert len(env.author.submissions) == 1


@pytest.mark.parametrize('historical', [False, True])
def test_scene_review_continuation_reuses_samples_and_original_review_content(request, monkeypatch, historical):
    if historical:
        keep_historical_scene_configuration(monkeypatch)
    env = request.getfixturevalue('continuation_env')
    parent = raw_run(env, env.parent['id'])
    old = env.adapter._read(SCENE_OWNER, parent['id'])
    frozen = deepcopy(parent['scene_space_configuration'].get('evaluation_skill_binding'))
    env.adapter.evaluation_skills = NoNewFreeze()
    run = env.runs.continue_scene_review(SCENE_OWNER, parent['id'], continuation_request(env),
        'keep-review-continuation-content')
    finish(env)
    assert env.runs.get(SCENE_OWNER, run['id'])['status'] == 'completed'
    saved = env.adapter._read(SCENE_OWNER, run['id'])
    assert saved['configuration'] == parent['scene_space_configuration']
    assert saved['previews'] == old['previews'] and saved['source'] == old['source']
    job = env.reviewer._job(saved['review']['job_id'])
    assert job.get('evaluation_skill_binding') == frozen
    assert ('evaluation_skill_binding' in job) is not historical
    assert len(env.author.submissions) == 1


def test_capability_default_system_is_byte_identical_and_recovery_does_not_freeze(ready, monkeypatch):
    root, run, technical, request = ready
    images = evaluation._review_images(root, run, technical)
    original = build_review_messages(request, images)
    bound = build_review_messages(request, images, evaluation_skill_binding=run['evaluation_skill_binding'])
    assert bound == original and bound[0]['content'] == SYSTEM_PROMPT
    assert bound[1]['content'] == original[1]['content']
    monkeypatch.setattr('agent_service.evaluation_skills.configured_repository', lambda: NoNewFreeze())
    model = Model(root, request)
    result = evaluation.model_review(root, model=model)
    assert result['status'] == 'suggestion_only' and model.calls == 1
    delivery = json.loads((root/'evaluation-skill-delivery.json').read_bytes())
    assert delivery['evaluation_skill_binding_sha256'] == digest(run['evaluation_skill_binding'])
    assert delivery['system_prompt_sha256'] == hashlib.sha256(SYSTEM_PROMPT.encode('utf-8')).hexdigest()
    assert not delivery['model_understanding_verified']


def test_new_capability_task_missing_package_fails_before_artifacts_or_model(tmp_path, monkeypatch):
    from test_animation_lab_evaluate import RUNTIME
    monkeypatch.setenv('EVALUATION_SKILLS_ROOT', str(tmp_path/'missing-release'))
    monkeypatch.setenv('EVALUATION_SKILLS_CATALOG_SHA256', '0'*64)
    root = tmp_path/'new-run'
    with pytest.raises(ServiceError) as failure:
        evaluation.prepare(root, RUNTIME)
    assert failure.value.status == 503 and not root.exists()


def test_capability_missing_actual_prompt_receipt_cannot_become_a_review(ready):
    root, _, _, request = ready
    model = Model(root, request)
    original = model.review
    def missing(messages):
        raw, receipt = original(messages)
        receipt.pop('system_prompt_sha256')
        return raw, receipt
    model.review = missing
    with pytest.raises(ValueError, match='skill_delivery_unproven'):
        evaluation.model_review(root, model=model)
    assert model.calls == 1 and not (root/'model-review.json').exists()
    with pytest.raises(FileExistsError):
        evaluation.model_review(root, model=model)
    assert model.calls == 1
