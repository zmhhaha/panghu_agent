"""Recheck is one new review of the old pixels, with an explicitly selected Skill."""
from copy import deepcopy
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError
from video_workbench.picture_learning_service import PictureLearningService
from video_workbench.video_learning_service import VideoLearningService
from video_workbench.visual_sampling import VisualSamplingService
from test_picture_learning_service import system, start as picture_start, finish as picture_finish
from test_video_learning_service import system as video_system, real_mp4, start as video_start, finish as video_finish
from test_evaluation_skill_business import revised_repository, UnavailableRepository
from test_native_sampling import receipt


OWNER = 'developer'


def failed_review(work, *, raw=None, historical=True):
    service, author, reviewer, renderer = work
    project, _ = (video_start(service, raw, max_rounds=3, max_seconds=900) if raw else
                  picture_start(service, max_rounds=3, max_seconds=900))
    for _ in range(15):
        run = service.store.read('experiments', OWNER, project['latest_experiment_id'])
        if run['stage'] == 'review' and run['active_operation_id'] is None:
            break
        service.advance(OWNER, run['id'])
    assert run['stage'] == 'review'
    operation = service._operation(run)
    if historical:
        operation.pop('evaluation_skill_binding')
        service.store.put('operations', operation)
    service.advance(OWNER, run['id'])
    reviewer.jobs[operation['id']].update(state='failed', stop_proven=True, error_code='model_error')
    service.advance(OWNER, run['id'])
    run = service.store.read('experiments', OWNER, run['id'])
    assert run['state'] == 'failed' and run['stop_proven'] is True
    operation = service.store.read('operations', OWNER, operation['id'])
    return project, run, operation


def sampling(service, reviewer, root):
    service.sampling_service = VisualSamplingService(root)
    def delivered(job_id):
        document = reviewer._job(job_id)['document']
        files = next(files for candidate, files in reviewer.uploads if candidate == document)
        return receipt(document['observation']['frames'], files)
    reviewer.model_frame_receipt = delivered


@pytest.mark.parametrize('family', ['picture', 'video'])
def test_recheck_reuses_original_goal_pixels_and_work_with_current_skill_once(
        request, real_mp4, tmp_path, family):
    work = request.getfixturevalue('system' if family == 'picture' else 'video_system')
    service, author, reviewer, renderer = work
    project, old, operation = failed_review(work, raw=real_mp4 if family == 'video' else None)
    service.evaluation_skills = revised_repository(tmp_path, service.evaluation_skill_id,
        'Synthetic newer review wording, retaining the supplied original goal and criteria.')
    current = service.evaluation_skills.freeze(service.evaluation_skill_id)
    sampling(service, reviewer, tmp_path/'shared-sampling')
    counts = len(author.submissions), len(renderer.calls)
    request = dict(request_id=uuid4().hex, mode='recheck')
    accepted = service.next_experiment(OWNER, project['id'], request)
    run = service.store.read('experiments', OWNER, accepted['latest_experiment_id'])
    assert run['budget'] == dict(max_rounds=1, max_seconds=3600) and run['stage'] == 'review'
    assert run['frozen'] == old['frozen'] and run['frozen_sha256'] == old['frozen_sha256']
    assert run['evaluation_recheck']['source_evaluation_skill_binding_sha256'] is None
    assert run['evaluation_recheck']['evaluation_skill_binding_sha256'] == current['sha256']
    service.evaluation_skills = UnavailableRepository()
    assert service.next_experiment(OWNER, project['id'], request)['latest_experiment_id'] == run['id']
    complete = (picture_finish if family == 'picture' else video_finish)(service, accepted)
    assert complete['state'] == 'completed' and complete['experiments'][-1]['stop_reason'] == 'recheck_complete'
    assert (len(author.submissions), len(renderer.calls)) == counts and len(reviewer.submissions) == 2
    job = reviewer.jobs[reviewer.submissions[-1]]
    expected = deepcopy(operation['input']); expected['experiment_id'] = run['id']
    assert job['document'] == expected and job['evaluation_skill_binding'] == current
    saved = service.store.read('experiments', OWNER, run['id'])
    review = service.store.read('operations', OWNER, saved['operation_ids'][0])
    assert review['sampling_ref'] and review['sampling_delivery']['encoded_bytes_verified'] is True
    assert review['sampling_delivery']['evidence_scope'] == 'completed_upstream_transport'
    assert service.store.read('experiments', OWNER, old['id']) == old
    assert service.store.read('operations', OWNER, operation['id']) == operation
    assert complete['adopted_candidate_id'] is None and complete['published'] is False


@pytest.mark.parametrize('change', ['completed', 'unproven', 'author', 'criteria', 'budget', 'missing-review'])
def test_recheck_rejects_scope_or_content_changes_before_new_attempt(system, change):
    service = system[0]
    project, old, operation = failed_review(system)
    body = dict(request_id=uuid4().hex, mode='recheck')
    if change == 'completed': old['state'] = 'completed'
    elif change == 'unproven': old['stop_proven'] = False
    elif change == 'author': old['stage'] = 'author'
    elif change == 'criteria': body['feedback'] = 'Replace the requested content.'
    elif change == 'budget': body['max_seconds'] = 3600
    else:
        operation['status'] = 'completed'; service.store.put('operations', operation)
    service.store.put('experiments', old)
    with pytest.raises(ServiceError):
        service.next_experiment(OWNER, project['id'], body)
    assert len(service.store.list('experiments', OWNER, project_id=project['id'])) == 1


def test_recheck_unknown_submission_and_technical_retry_keep_new_binding(system, tmp_path):
    service, author, reviewer, renderer = system
    project, old, operation = failed_review(system)
    request = dict(request_id=uuid4().hex, mode='recheck')
    current = service.next_experiment(OWNER, project['id'], request)
    eid = current['latest_experiment_id']
    binding = service.store.read('experiments', OWNER, eid)['technical_retry_context']['evaluation_skill_binding']
    reviewer.lose_submit = True
    service.advance(OWNER, eid)
    assert service.get(OWNER, project['id'])['state'] == 'submission_unknown'
    recovered = PictureLearningService(service.root, author_gateway=author, review_gateway=reviewer,
        renderer=renderer, evaluation_skills=UnavailableRepository())
    reviewer.jobs[reviewer.submissions[-1]].update(state='failed', stop_proven=True)
    recovered.advance(OWNER, eid)
    recovered.advance(OWNER, eid)
    assert recovered.get(OWNER, project['id'])['state'] == 'failed'
    reviewer.lose_submit = False
    retry = recovered.next_experiment(OWNER, project['id'], dict(request_id=uuid4().hex, mode='retry'))
    completed = picture_finish(recovered, retry)
    assert completed['state'] == 'completed' and reviewer.jobs[reviewer.submissions[-1]]['evaluation_skill_binding'] == binding
    assert len(author.submissions) == 1 and len(renderer.calls) == 1 and len(reviewer.submissions) == 3
