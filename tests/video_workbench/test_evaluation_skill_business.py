"""Offline proof that evaluation content is frozen outside immutable business inputs."""
import ast
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from agent_service import evaluation_skills as skills
from agent_service.contracts import ServiceError, canonical_bytes, digest
from video_workbench.picture_learning_service import PictureLearningService
from video_workbench.video_learning_service import VideoLearningService
from test_picture_learning_service import system, start as start_picture, finish as finish_picture
from test_animation_method_service import work, start as start_effect, finish as finish_effect
from test_remote_reference_services import Remote, AnalysisRequestGateway, register
from test_video_learning_service import Gateway as VideoGateway


OWNER = 'developer'


class UnavailableRepository:
    def freeze(self, skill_id):
        raise AssertionError('An existing frozen operation must not read the current repository.')


def revised_repository(tmp_path, skill_id, text):
    root = tmp_path / 'release'
    shutil.copytree(skills.DEFAULT_ROOT, root)
    (root / skill_id / 'references/guidance.md').write_bytes(text.encode())
    catalog = json.loads((root / 'catalog.json').read_bytes())
    catalog.update(content_version='synthetic-business-test-v2', source_commit='c' * 40)
    row = next(item for item in catalog['skills'] if item['id'] == skill_id)
    for item in row['files']:
        raw = (root / skill_id / item['path']).read_bytes()
        item.update(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
    row['package_sha256'] = digest(dict(skill_id=skill_id, files=row['files']))
    raw = canonical_bytes(catalog)
    (root / 'catalog.json').write_bytes(raw)
    return skills.EvaluationSkillRepository(root, hashlib.sha256(raw).hexdigest())


def ready_picture_review(service, project):
    for _ in range(12):
        run = service.store.read('experiments', OWNER, project['latest_experiment_id'])
        if run['stage'] == 'review' and run['active_operation_id'] is None:
            return run
        service.advance(OWNER, run['id'])
    pytest.fail('The fixture did not finish its original author and render stages.')


def test_picture_review_keeps_original_input_and_wikiskill_opt_out_does_not_disable_evaluation(system):
    service, author, reviewer, _ = system
    project, _ = start_picture(service, max_rounds=1, use_wikiskill=False)
    run = ready_picture_review(service, project)
    original = service._document(run, 'review')
    operation = service._operation(run)
    assert operation['input'] == original and operation['input_sha256'] == digest(original)
    assert operation['evaluation_skill_binding'] == skills.freeze('picture-learning-review')
    assert original['knowledge_snapshot'] is None
    assert 'evaluation_skill_binding' not in original
    completed = finish_picture(service, project)
    job = reviewer.jobs[reviewer.submissions[0]]
    assert job['evaluation_skill_binding'] == operation['evaluation_skill_binding']
    assert job['document'] == original and completed['candidates'][0]['review']['score'] == 60
    assert completed['adopted_candidate_id'] is None and completed['published'] is False
    assert all('evaluation_skill_binding' not in job for job in author.jobs.values())


def test_picture_unknown_review_restarts_with_same_frozen_binding_and_one_submission(system):
    service, author, reviewer, renderer = system
    project, _ = start_picture(service, max_rounds=1)
    run = ready_picture_review(service, project)
    reviewer.lose_submit = True
    service.advance(OWNER, run['id'])
    saved_run = service.store.read('experiments', OWNER, run['id'])
    saved = service.store.read('operations', OWNER, saved_run['active_operation_id'])
    assert saved['status'] == 'claimed' and len(reviewer.submissions) == 1
    recovered = PictureLearningService(service.root, author_gateway=author, review_gateway=reviewer,
        renderer=renderer, evaluation_skills=UnavailableRepository())
    completed = finish_picture(recovered, project)
    assert completed['state'] == 'completed' and len(reviewer.submissions) == 1
    assert reviewer.jobs[reviewer.submissions[0]]['evaluation_skill_binding'] == saved['evaluation_skill_binding']


def test_picture_new_missing_skill_fails_before_reserve_and_old_operation_does_not_select_current(system):
    service, _, reviewer, _ = system
    project, _ = start_picture(service, max_rounds=1)
    run = ready_picture_review(service, project)
    service.evaluation_skills = None
    with pytest.raises(ServiceError, match='evaluation_skill_repository_unavailable'):
        service._operation(run)
    assert service.store.read('experiments', OWNER, run['id'])['active_operation_id'] is None
    assert reviewer.submissions == []
    service.evaluation_skills = skills.configured_repository()
    operation = service._operation(run)
    del operation['evaluation_skill_binding']  # Simulate an already persisted historical operation.
    service.store.put('operations', operation)
    service.evaluation_skills = UnavailableRepository()
    assert service._operation(run) == operation
    service.advance(OWNER, run['id'])
    assert 'evaluation_skill_binding' not in reviewer.jobs[reviewer.submissions[0]]


def test_effect_policy_is_actually_loaded_and_default_input_bytes_are_preserved(work, tmp_path):
    service, creator, reviewer, _ = work
    first = finish_effect(service, start_effect(service)['id'])
    operation = next(op for op in service.commissions.operations(OWNER, first['id']) if op['stage'] == 'review')
    doc = operation['input']
    source = (Path(__file__).parents[2] / 'video_workbench/animation_method_service.py').read_text(encoding='utf-8')
    original = next(node.value for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Constant)
        and type(node.value) is str and node.value.startswith('Assess the actual expression requested'))
    assert doc['constraints']['quality_review_policy']['instruction'].encode() == original.encode()
    assert operation['evaluation_skill_policy_receipt']['prompt_delivery_verified'] is True
    assert reviewer.jobs[reviewer.submissions[0]]['evaluation_skill_binding'] == operation['evaluation_skill_binding']
    assert all('evaluation_skill_binding' not in job for job in creator.jobs.values())
    revised = 'Synthetic evaluation guidance: inspect the requested material and preserve the frozen criteria.'
    service.evaluation_skills = revised_repository(tmp_path, 'effect-review', revised)
    second = finish_effect(service, start_effect(service)['id'])
    revised_op = next(op for op in service.commissions.operations(OWNER, second['id']) if op['stage'] == 'review')
    revised_doc = revised_op['input']
    assert revised_doc['constraints']['quality_review_policy']['instruction'] == skills.apply_text(
        original, revised_op['evaluation_skill_binding'], surface=skills.EFFECT_INPUT_POLICY_SURFACE)
    assert revised in revised_doc['constraints']['quality_review_policy']['instruction']
    assert revised_doc['goal'] == doc['goal'] and revised_doc['criteria'] == doc['criteria']
    assert service.commissions.operation(OWNER, operation['id']) == operation
    service.evaluation_skills = UnavailableRepository()
    recreated = deepcopy(revised_doc)
    recreated['constraints']['quality_review_policy']['instruction'] = original
    persisted = service._reserve_effect_review(OWNER, service.commissions.get(OWNER, second['id']),
        recreated, revised_op['idempotency_key'])
    assert persisted == revised_op


def test_video_analysis_detail_and_restart_reuse_one_binding_without_creation(tmp_path):
    remote, reviewer, author = Remote(), AnalysisRequestGateway(), VideoGateway()
    service = VideoLearningService(tmp_path / 'videos', author_gateway=author, review_gateway=reviewer,
        renderer=object(), remote_media_adapter=remote)
    ref, _ = register(service, picture=False)
    body = dict(request_id=uuid4().hex, max_seconds=900)
    analysis = service.analyze_reference(OWNER, ref['id'], body)
    frozen = service.store.analysis(OWNER, analysis['id'])['evaluation_skill_binding']
    service.evaluation_skills = UnavailableRepository()
    assert service.analyze_reference(OWNER, ref['id'], body)['id'] == analysis['id']
    for _ in range(12):
        analysis = service.advance(OWNER, analysis['id'])
        if analysis['state'] in {'failed', 'cancelled', 'completed'}:
            break
    assert analysis['state'] == 'completed', analysis
    assert len(reviewer.submissions) == 2 and author.submissions == []
    assert all(job['evaluation_skill_binding'] == frozen for job in reviewer.jobs.values())
    saved = service.store.analysis(OWNER, analysis['id'])
    assert all(row['evaluation_skill_binding'] == frozen for row in saved['role_operations'])
    assert all('evaluation_skill_binding' not in upload[0] for upload in reviewer.uploads)


def test_analysis_creation_crash_reuses_prepared_identity_deadline_and_frozen_bytes(tmp_path, monkeypatch):
    remote, reviewer = Remote(), VideoGateway()
    service = VideoLearningService(tmp_path / 'videos', author_gateway=VideoGateway(),
        review_gateway=reviewer, renderer=object(), remote_media_adapter=remote)
    ref, _ = register(service, picture=False)
    body = dict(request_id=uuid4().hex, max_seconds=900)
    now = [1000.0]
    service.clock = lambda: now[0]
    original_save = service.store.save_analysis
    calls = []

    def crash(value, **kwargs):
        calls.append(deepcopy(value))
        raise ServiceError('synthetic_creation_crash', 503)

    monkeypatch.setattr(service.store, 'save_analysis', crash)
    with pytest.raises(ServiceError, match='synthetic_creation_crash'):
        service.analyze_reference(OWNER, ref['id'], body)
    assert len(calls) == 1 and reviewer.submissions == [] and remote.reads == []
    service.evaluation_skills = UnavailableRepository()
    now[0] = 1100.0
    monkeypatch.setattr(service.store, 'save_analysis', original_save)
    recovered = service.analyze_reference(OWNER, ref['id'], body)
    saved = service.store.analysis(OWNER, recovered['id'])
    assert saved['id'] == calls[0]['id'] and saved['deadline_at'] == calls[0]['deadline_at'] == 1900.0
    assert saved['created_at'] == 1000.0 and saved['evaluation_skill_binding'] == calls[0]['evaluation_skill_binding']


@pytest.mark.parametrize('historical', [False, True])
def test_picture_technical_review_retry_preserves_original_binding_or_original_absence(system, historical):
    service, author, reviewer, renderer = system
    project, _ = start_picture(service, max_rounds=1)
    run = ready_picture_review(service, project)
    operation = service._operation(run)
    if historical:
        del operation['evaluation_skill_binding']
    original = deepcopy(operation)
    operation['status'] = 'failed'
    service.store.put('operations', operation)
    service._finish(run, 'synthetic_review_transport_failure', 'failed')
    counts = len(author.submissions), len(renderer.calls)
    retry = service.next_experiment(OWNER, project['id'], dict(request_id=uuid4().hex, mode='retry'))
    service.evaluation_skills = UnavailableRepository()
    completed = finish_picture(service, retry)
    assert completed['state'] == 'completed'
    assert (len(author.submissions), len(renderer.calls)) == counts
    job = reviewer.jobs[reviewer.submissions[0]]
    assert job.get('evaluation_skill_binding') == original.get('evaluation_skill_binding')
    assert ('evaluation_skill_binding' in job) is not historical
    assert job['document']['goal'] == original['input']['goal']


@pytest.mark.parametrize('historical', [False, True])
def test_effect_technical_review_retry_preserves_original_binding_or_original_absence(work, historical):
    service, creator, reviewer, renderer = work
    started = start_effect(service)
    for _ in range(30):
        run = service.commissions.get(OWNER, started['id'])
        operation = next((row for row in run['operations'] if row['stage'] == 'review'), None)
        if operation is not None:
            break
        service.advance(OWNER, started['id'])
    assert operation is not None
    if historical:
        with service.commissions._transaction() as db:
            old = deepcopy(operation)
            old.pop('evaluation_skill_binding')
            old.pop('evaluation_skill_policy_receipt')
            db.execute('UPDATE animation_method_commission_operations SET document=? WHERE id=?',
                (json.dumps(old), old['id']))
        operation = old
    service.commissions.claim(OWNER, operation['id'])
    service.commissions.fail(OWNER, operation['id'], 'synthetic_review_transport_failure')
    assert finish_effect(service, started['id'])['state'] == 'failed'
    counts = len(creator.submissions), len(renderer.calls)
    service.evaluation_skills = UnavailableRepository()
    retry = start_effect(service, retry_of_commission_id=started['id'])
    completed = finish_effect(service, retry['id'])
    assert completed['state'] == 'completed'
    assert (len(creator.submissions), len(renderer.calls)) == counts
    job = reviewer.jobs[reviewer.submissions[0]]
    assert job.get('evaluation_skill_binding') == operation.get('evaluation_skill_binding')
    assert ('evaluation_skill_binding' in job) is not historical
    assert job['document']['constraints']['quality_review_policy'] == operation['input']['constraints']['quality_review_policy']
