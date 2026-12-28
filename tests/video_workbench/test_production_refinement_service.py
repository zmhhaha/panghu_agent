"""Formal rounds execute once, preserve lineage and stop at explicit budgets."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.production_refinement_service import ProductionRefinementService
from video_workbench.production_refinement_driver import ProductionRefinementDriver
from video_workbench.production_review_findings import bind_findings, verification_coverage, verification_results
from video_workbench.production_sequence_store import ProductionSequenceStore


OWNER, PROJECT = 'alice', 'project-1'
SOURCE = dict(run_id='run-1', version_id='render-1', sha256='a' * 64)
ISSUE = dict(start_seconds=3, end_seconds=4, problem='The labels overlap.', change_target='Separate labels.')
ITEMS = [dict(scope=dict(kind='time_range', start_seconds=3, end_seconds=4),
    problem='The labels overlap.', expected='Keep each label legible.')]


class Driver:
    """Explicit synthetic peer; it does not execute or evaluate animation."""
    def __init__(self):
        self.calls, self.children, self.issues = [], {}, [ISSUE]
        self.unknown_once, self.fail_once = False, None
        self.preparation_failure = None
        self.next_output_source = None
        self.verification_reports = True
        self.sampling_stopped = True

    def authorize(self, owner, project):
        if (owner, project) != (OWNER, PROJECT):
            raise ServiceError('not_found', 404)

    def freeze(self, owner, project, source, *, selected_findings=False):
        return dict(owner=owner, project_id=project, source=deepcopy(source),
            module_version_ids=['m0', 'm1', 'm2'],
            film=dict(scenes=[dict(scene_id='s' + str(i), start_seconds=i * 3, end_seconds=(i + 1) * 3)
                              for i in range(3)]))

    validate_request = staticmethod(ProductionRefinementDriver.validate_request)
    verification_findings = staticmethod(ProductionRefinementDriver.verification_findings)

    def verification_context(self, context, output, findings, scope=None):
        return dict(context, source=output['source'], verification_findings=findings, verification_scope=scope)

    def stop_verification_sampling(self, key, context, state):
        return self.sampling_stopped

    def prepare(self, stage, key, context, state):
        if self.preparation_failure:
            raise ServiceError(self.preparation_failure, 422)
        index = next((row['index'] for row in state['children'] if row['key'] == key), None)
        fingerprint = digest(dict(stage=stage, index=index, context=context,
            preceding=state['module_version_ids'][:index] if index is not None else state['module_version_ids']))
        def submit():
            self.calls.append((stage, key, deepcopy(state['module_version_ids'])))
            if stage == 'review':
                output = dict(issues=deepcopy(self.issues), summary='Synthetic review.',
                    limitations=['Sampled frames only; no audio.'], evidence_scope='sampled_frames')
            elif stage == 'module':
                output = dict(version_id='revised-' + str(index))
            elif stage == 'staged_verification':
                output = dict(staged_draft_review=dict(evidence=[]))
            elif stage == 'verification':
                frames = [dict(frame_id=identity, time_seconds=seconds, sha256='d' * 64)
                          for identity, seconds in [('frame-adjacent', 2.5), ('frame-after', 3.5)]]
                original = state['review']['issues']
                reports = [dict(issue_id='resolved-' + issue['id'], problem='Visible separation.',
                                frame_ids=['frame-after']) for issue in original] if self.verification_reports else []
                verification = state['verification_context']
                document = dict(observation=dict(frames=frames))
                output = dict(verification=verification_results(original, reports, document,
                    verification['source'], state['id']), summary='Transition sample available.',
                    limitations=['No continuity-suffix sample.'],
                    coverage=verification_coverage(document, verification['verification_scope'],
                                                   verification['source'], state['id']))
            else:
                output = dict(source=self.next_output_source or dict(SOURCE, version_id='render-' + state['id'], sha256='b' * 64))
            self.children[key] = dict(id=key, state='completed', stop_proven=True, output=output, error=None)
            if self.fail_once == stage:
                self.fail_once = None
                self.children[key].update(state='failed', error='synthetic_failure')
            if self.unknown_once:
                self.unknown_once = False
                raise OSError('The accepted response was lost.')
        return fingerprint, submit

    def lookup(self, stage, key, context, state):
        return deepcopy(self.children.get(key))

    def cancel(self, stage, key, context, state):
        if key in self.children:
            self.children[key].update(state='cancelled', stop_proven=True)


@pytest.fixture
def work(tmp_path):
    sequences = ProductionSequenceStore(tmp_path / 'sequences.sqlite3')
    sequence = sequences.create(OWNER, PROJECT, SOURCE, 'origin')
    driver = Driver()
    service = ProductionRefinementService(tmp_path / 'refinements.sqlite3', sequences, driver)
    return service, sequences, driver, sequence['id']


def start(service, kind='automatic', key='automatic-1', source=None, **kw):
    return service.start(OWNER, PROJECT, source or SOURCE, kind=kind, request_id=key,
        **(dict(instruction='Improve the whole film.') if kind == 'user_requested' else {}), **kw)


def finish(service, operation):
    for _ in range(50):
        service.tick()
        current = service.get(OWNER, operation['id'])
        if current['status'] in {'completed', 'failed', 'cancelled'}:
            return current
    raise AssertionError('did not reach a terminal result')


def test_actual_sequence_budget_drives_one_review_suffix_rewrite_and_render(work):
    service, sequences, driver, sequence_id = work
    operation = start(service)
    result = finish(service, operation)
    assert result['status'] == 'completed'
    assert [stage for stage, _, _ in driver.calls] == ['review', 'module', 'module', 'render']
    assert result['result']['module_version_ids'] == ['m0', 'revised-1', 'revised-2']
    assert driver.calls[2][2] == ['m0', 'revised-1', 'm2']
    assert result['result']['aesthetic_status'] == 'not_accepted'
    assert result['result']['post_revision_agent_review_performed'] is False
    assert sequences.source_for_run(OWNER, PROJECT, SOURCE['run_id'],
        result['result']['source']['version_id'])['sequence']['id'] == sequence_id
    assert sequences.operations(OWNER, PROJECT, sequence_id)[0]['status'] == 'completed'
    for _ in range(5):
        service.tick()
    assert len(driver.calls) == 4


@pytest.mark.parametrize('index,protected', [(2, True), (1, True), (0, False)])
def test_review_preserves_explicit_selection_in_regenerated_suffix(work, monkeypatch, index, protected):
    service, _, driver, _ = work
    freeze = driver.freeze
    monkeypatch.setattr(driver, 'freeze', lambda *a: dict(freeze(*a), staged_draft_beats=dict(manual_selections=[index])))
    monkeypatch.setattr(driver, 'staged_verification_context',
                        lambda context, output: dict(context, source=output['source']), raising=False)
    result = finish(service, start(service))
    assert result['status'] == 'completed'
    assert result['review']['issues'] == [ISSUE]
    if protected:
        assert [stage for stage, _, _ in driver.calls] == ['review']
        assert result['result']['protected_selection_indices'] == [index]
        assert result['result']['revision_performed'] is False
        assert result['result']['source'] == SOURCE
        assert result['aesthetic_status'] == 'not_accepted'
    else:
        assert result['result']['module_version_ids'] == ['m0', 'revised-1', 'revised-2']


def test_no_issues_is_not_permission_to_invent_changes_or_acceptance(work):
    service, sequences, driver, _ = work
    driver.issues = []
    result = finish(service, start(service))
    assert result['status'] == 'completed'
    assert [stage for stage, _, _ in driver.calls] == ['review']
    assert result['result']['source'] == SOURCE
    assert result['result']['revision_performed'] is False
    assert result['review']['limitations'] == ['Sampled frames only; no audio.']
    assert result['aesthetic_status'] == 'not_accepted'


@pytest.fixture
def reviewed(work):
    service, _, driver, _ = work
    frame = dict(frame_id='frame-1', time_seconds=3.5, sha256='c' * 64)
    raw = dict(ISSUE, issue_id='subtitle-safe-area-1', kind='composition',
               severity='major', frame_ids=[frame['frame_id']])
    driver.issues, checks = bind_findings([raw],
        dict(source=SOURCE, film=dict(total_seconds=9), subtitles=False),
        dict(observation=dict(frames=[frame])), 'archive-1')
    assert [row['status'] for row in checks] == ['unavailable', 'findings']
    reference = finish(service, start(service))
    finding = reference['review']['issues'][0]
    selection = dict(review_operation_id=reference['id'], issue_ids=[finding['id']])
    driver.calls.clear()
    return reference, finding, selection


def test_selected_findings_reuse_original_evidence_and_bound_existing_requirements(work, reviewed):
    service, _, driver, _ = work
    reference, finding, selection = reviewed
    assert finding['evidence']['source'] == SOURCE
    assert finding['evidence']['frames'][0]['time_seconds'] == 3.5
    assert 'region' not in finding['evidence']
    with pytest.raises(ServiceError, match='production_refinement_findings_source_changed'):
        start(service, 'requirements', 'wrong-source', source=reference['result']['source'], findings=selection)
    with pytest.raises(ServiceError, match='production_refinement_finding_not_found'):
        start(service, 'requirements', 'unknown-finding', findings=dict(selection, issue_ids=['missing']))
    with pytest.raises(ServiceError, match='production_refinement_findings_budget_insufficient'):
        start(service, 'requirements', 'small-budget', findings=selection,
              budget=dict(max_agent_tasks=1, max_renders=1))
    operation = start(service, 'requirements', 'selected-findings', findings=selection)
    assert operation['impact'] == dict(direct_scene_ids=['s1'], continuity_scene_ids=['s2'])
    assert operation['budget'] == dict(max_agent_tasks=3, max_renders=1)
    assert start(service, 'requirements', 'selected-findings', findings=selection)['id'] == operation['id']
    result = finish(service, operation)
    assert [stage for stage, _, _ in driver.calls] == ['module', 'module', 'render', 'verification']
    assert result['result']['post_revision_agent_review_performed'] is True
    assert result['result']['verification'][0]['issue_id'] == finding['id']
    assert result['result']['verification'][0]['status'] == 'resolved_in_sample'
    assert result['result']['verification'][0]['source'] == result['result']['source']
    assert result['result']['verification'][0]['frames'][0]['time_seconds'] == 3.5
    coverage = result['result']['verification_coverage']
    assert coverage['source'] == result['result']['source']
    assert [(scene['scene_id'], scene['role'], len(scene['frames'])) for scene in coverage['scenes']] == [
        ('s0', 'adjacent', 1), ('s1', 'direct', 1), ('s2', 'continuity', 0)]
    assert [(cut['before_frame_id'], cut['after_frame_id']) for cut in coverage['transitions']] == [
        ('frame-adjacent', 'frame-after'), ('frame-after', None)]
    assert coverage['limitations'] == ['No continuity-suffix sample.']


@pytest.mark.parametrize('failure, status', [('verification', 'unavailable'), (None, 'inconclusive')])
def test_selected_findings_keep_render_if_recheck_fails_or_omits_issue(work, reviewed, failure, status):
    service, sequences, driver, _ = work
    driver.fail_once = failure
    driver.verification_reports = False
    result = finish(service, start(service, 'requirements', 'selected-findings', findings=reviewed[2]))
    assert result['status'] == 'completed'
    assert result['result']['post_revision_agent_review_performed'] == (failure is None)
    assert result['result']['verification'][0]['status'] == status
    revised = result['result']['source']
    assert revised != SOURCE
    assert sequences.source_for_run(OWNER, PROJECT, revised['run_id'], revised['version_id'])['source'] == revised


def test_cancel_during_verification_waits_for_sampling_stop_and_keeps_render(work, reviewed):
    service, sequences, driver, _ = work
    operation = start(service, 'requirements', 'selected-findings', findings=reviewed[2])
    for _ in range(20):
        current = service.get(OWNER, operation['id'])
        if any(child['stage'] == 'render' and child['status'] == 'completed' for child in current['children']):
            break
        service.tick()
    else:
        pytest.fail('render never completed')
    original_prepare = driver.prepare
    def preparing(stage, *args):
        if stage == 'verification':
            raise ServiceError('production_refinement_sampling_pending', 503)
        return original_prepare(stage, *args)
    driver.prepare = preparing
    service.tick()
    service.cancel(OWNER, operation['id'])
    driver.sampling_stopped = False
    service.tick()
    running = service.get(OWNER, operation['id'])
    assert running['status'] == 'running'
    assert running['children'][-1]['stop_proven'] is False
    assert running['result']['verification'][0]['status'] == 'pending'
    driver.sampling_stopped = True
    result = finish(service, operation)
    assert result['status'] == 'cancelled'
    assert result['result']['verification'][0]['status'] == 'unavailable'
    assert result['children'][-1]['stop_proven'] is True
    assert [stage for stage, _, _ in driver.calls] == ['module', 'module', 'render']
    revised = result['result']['source']
    assert sequences.source_for_run(OWNER, PROJECT, revised['run_id'], revised['version_id'])['source'] == revised


def test_oversized_recheck_is_rejected_before_spending(work):
    service, sequences, driver, sequence = work
    frame = dict(frame_id='frame-1', time_seconds=3.5, sha256='c' * 64)
    raw = dict(ISSUE, issue_id='subtitle-safe-area-1', kind='composition', severity='major',
               frame_ids=[frame['frame_id']], problem='x' * 4000, change_target='y' * 4000)
    driver.issues, _ = bind_findings([raw], dict(source=SOURCE, film=dict(total_seconds=9)),
        dict(observation=dict(frames=[frame])), 'archive-1')
    reference = finish(service, start(service))
    findings = dict(review_operation_id=reference['id'], issue_ids=[reference['review']['issues'][0]['id']])
    driver.calls.clear()
    with pytest.raises(ServiceError, match='production_refinement_verification_input_too_large'):
        start(service, 'requirements', 'oversized', findings=findings)
    assert driver.calls == []
    assert [row['kind'] for row in sequences.operations(OWNER, PROJECT, sequence)] == ['automatic']


def test_selected_recheck_resumes_after_ledger_finish_response_is_lost(work, reviewed):
    service, sequences, driver, _ = work
    operation = start(service, 'requirements', 'selected-findings', findings=reviewed[2])
    original = sequences.finish
    def lose_response(*args, **kwargs):
        original(*args, **kwargs)
        sequences.finish = original
        raise OSError('The ledger response was lost.')
    sequences.finish = lose_response
    for _ in range(20):
        service.tick()
        if service.get(OWNER, operation['id'])['error'] == 'production_refinement_reconciliation_interrupted':
            break
    else:
        pytest.fail('the result was never committed to the sequence ledger')
    service = ProductionRefinementService(service.path, sequences, driver)
    service.cancel(OWNER, operation['id'])
    result = finish(service, operation)
    assert result['status'] == 'completed'
    assert result['result']['verification'][0]['status'] == 'resolved_in_sample'
    assert [stage for stage, _, _ in driver.calls] == ['module', 'module', 'render', 'verification']


def test_auto_then_two_user_rounds_then_explicit_requirements(work):
    service, sequences, driver, sequence_id = work
    result = finish(service, start(service))
    for number in (1, 2):
        result = finish(service, start(service, 'user_requested', 'user-' + str(number),
            source=result['result']['source']))
        assert result['status'] == 'completed'
    with pytest.raises(ServiceError, match='production_sequence_allowance_consumed'):
        start(service, 'user_requested', 'user-3', source=result['result']['source'])
    service.tick()  # Rejected outbox becomes a retained failed request.
    # Explicit requirements remain available, on the SAME sequence and budget.
    explicit = start(service, 'requirements', 'requirements-1', source=result['result']['source'],
        items=ITEMS, budget=dict(max_agent_tasks=3, max_renders=1))
    explicit = finish(service, explicit)
    assert explicit['status'] == 'completed'
    operations = sequences.operations(OWNER, PROJECT, sequence_id)
    assert [row['kind'] for row in operations] == ['automatic', 'user_requested', 'user_requested', 'requirements']
    assert all(row['sequence_id'] == sequence_id for row in operations)


def test_user_round_requires_prior_auto_and_viewed_exact_source(work):
    service, sequences, driver, sequence_id = work
    with pytest.raises(ServiceError, match='production_sequence_initial_round_required'):
        start(service, 'user_requested', 'premature')
    with pytest.raises(ServiceError, match='production_sequence_source_not_found'):
        start(service, source=dict(SOURCE, version_id='unknown'))
    with pytest.raises(ServiceError, match='production_refinement_source_not_registered'):
        start(service, source=dict(SOURCE, sha256='c' * 64))
    assert driver.calls == []
    assert sequences.operations(OWNER, PROJECT, sequence_id) == []


def test_restart_reconciles_lost_accepted_response_without_resubmit(work):
    service, sequences, driver, _ = work
    driver.unknown_once = True
    operation = start(service)
    service.tick()
    assert service.get(OWNER, operation['id'])['children'][0]['status'] == 'submission_unknown'
    service = ProductionRefinementService(service.path, sequences, driver)
    assert finish(service, operation)['status'] == 'completed'
    assert len([stage for stage, _, _ in driver.calls if stage == 'review']) == 1


def test_absent_unknown_submission_never_resubmits_or_refunds(work):
    service, sequences, driver, sequence_id = work
    driver.unknown_once = True
    operation = start(service)
    service.tick()
    driver.children.clear()
    for _ in range(4):
        service = ProductionRefinementService(service.path, sequences, driver)
        service.tick()
    assert len(driver.calls) == 1
    assert service.get(OWNER, operation['id'])['children'][0]['status'] == 'submission_unknown'
    assert sequences.operations(OWNER, PROJECT, sequence_id)[0]['status'] == 'submitted'
    with pytest.raises(ServiceError, match='production_sequence_allowance_consumed'):
        start(service, key='another-auto')


def test_failures_consume_round_and_do_not_trigger_automatic_second_review(work):
    service, sequences, driver, sequence_id = work
    driver.fail_once = 'module'
    result = finish(service, start(service))
    assert result['status'] == 'failed'
    assert [stage for stage, _, _ in driver.calls] == ['review', 'module']
    assert sequences.operations(OWNER, PROJECT, sequence_id)[0]['status'] == 'failed'
    with pytest.raises(ServiceError, match='production_sequence_allowance_consumed'):
        start(service, key='retry')


def test_budget_enforced_before_each_task_no_unbounded_requirements_loop(work):
    service, sequences, driver, _ = work
    operation = start(service, 'requirements', 'explicit-budget', items=ITEMS,
        budget=dict(max_agent_tasks=1, max_renders=1))
    result = finish(service, operation)
    assert result['status'] == 'failed'
    assert result['error'] == 'production_refinement_budget_exhausted'
    assert result['usage'] == dict(agent_tasks=1, renders=0)
    assert [stage for stage, _, _ in driver.calls] == ['review']


def test_cancel_before_submission_stops_without_any_paid_child(work):
    service, sequences, driver, sequence_id = work
    operation = start(service)
    service.cancel(OWNER, operation['id'])
    result = finish(service, operation)
    assert result['status'] == 'cancelled'
    assert driver.calls == []
    assert sequences.operations(OWNER, PROJECT, sequence_id)[0]['status'] == 'cancelled'


def test_idempotency_replay_returns_same_task_and_rejects_changed_body(work):
    service, _, driver, _ = work
    original = start(service)
    finish(service, original)
    assert start(service)['id'] == original['id']
    with pytest.raises(ServiceError, match='production_refinement_idempotency_conflict'):
        start(service, source=dict(SOURCE, sha256='e' * 64))
    with pytest.raises(ServiceError, match='not_found'):
        service.get('bob', original['id'])


def test_preparation_rejection_is_unsubmitted_and_definitive(work):
    service, _, driver, _ = work
    driver.preparation_failure = 'film_creation_project_binding_mismatch'
    result = finish(service, start(service))
    assert result['status'] == 'failed'
    assert driver.calls == []
    assert result['children'][0]['stop_proven'] is True


def test_changed_run_id_cannot_launder_refinement_as_new_origin(work):
    service, sequences, driver, sequence_id = work
    driver.next_output_source = dict(SOURCE, run_id='invented-new-origin', version_id='new-render')
    operation = start(service)
    for _ in range(20):
        service.tick()
    result = service.get(OWNER, operation['id'])
    assert result['status'] == 'running'
    assert result['error'] == 'production_refinement_result_lineage_changed'
    assert sequences.source_for_run(OWNER, PROJECT, 'invented-new-origin') is None


def test_point_issue_at_boundary_targets_following_scene(work):
    service, _, driver, _ = work
    driver.issues = [dict(ISSUE, start_seconds=3, end_seconds=3)]
    result = finish(service, start(service))
    assert result['status'] == 'completed'
    assert result['result']['module_version_ids'] == ['m0', 'revised-1', 'revised-2']


def test_explicit_requirements_do_not_expand_to_unrequested_review_issues(work):
    service, _, driver, _ = work
    driver.issues = [dict(ISSUE, start_seconds=0, end_seconds=1)]
    result = finish(service, start(service, 'requirements', 'scoped-work', items=ITEMS,
        budget=dict(max_agent_tasks=3, max_renders=1)))
    assert result['status'] == 'completed'
    assert result['result']['module_version_ids'] == ['m0', 'revised-1', 'revised-2']
    assert result['review']['issues'] == driver.issues


def test_requirements_outside_actual_film_rejected_before_allowance(work):
    service, sequences, driver, sequence_id = work
    items = [dict(ITEMS[0], scope=dict(kind='time_range', start_seconds=8, end_seconds=10))]
    with pytest.raises(ServiceError, match='production_refinement_requirement_outside_film'):
        start(service, 'requirements', 'outside-film', items=items,
            budget=dict(max_agent_tasks=3, max_renders=1))
    assert sequences.operations(OWNER, PROJECT, sequence_id) == []
    assert driver.calls == []


def test_unproven_stopped_child_never_unlocks_next_paid_stage(work):
    service, sequences, driver, _ = work
    operation = start(service)
    original = driver.prepare
    def prepare(*args):
        checksum, submit = original(*args)
        def unproven():
            submit()
            driver.children[args[1]]['stop_proven'] = False
        return checksum, unproven
    driver.prepare = prepare
    for _ in range(6):
        service.tick()
    result = service.get(OWNER, operation['id'])
    assert result['status'] == 'running'
    assert result['error'] == 'production_refinement_stop_not_proven'
    assert [stage for stage, _, _ in driver.calls] == ['review']
    assert result['children'][0]['status'] != 'completed'


def test_competing_workflows_only_one_claimant_submits_same_child(work):
    service, sequences, driver, _ = work
    operation = start(service)
    value = service._read(operation['id'])
    service._allowance(value)
    service._child(value, 'review')
    second = ProductionRefinementService(service.path, sequences, driver)
    barrier = threading.Barrier(2)
    original = driver.prepare
    def prepare(*args):
        ready = original(*args)
        barrier.wait(timeout=10)
        return ready
    driver.prepare = prepare
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda item: item.tick(), [service, second]))
    assert [stage for stage, _, _ in driver.calls] == ['review']
    driver.prepare = original
    assert finish(service, operation)['status'] == 'completed'


@pytest.mark.parametrize('kind', ['user_requested', 'requirements'])
def test_legal_individual_fields_that_exceed_combined_author_budget_fail_before_allowance(work, kind):
    service, sequences, driver, sequence_id = work
    changes = (dict(instruction='x' * 16000) if kind == 'user_requested' else dict(
        items=[dict(scope=dict(kind='whole_film'), problem='x' * 8000, expected='y' * 8000)],
        budget=dict(max_agent_tasks=4, max_renders=1)))
    with pytest.raises(ServiceError, match='production_refinement_user_input_too_large'):
        service.start(OWNER, PROJECT, SOURCE, kind=kind, request_id='oversized-' + kind, **changes)
    assert driver.calls == []
    assert sequences.operations(OWNER, PROJECT, sequence_id) == []
    assert service.list(OWNER, PROJECT) == []


def test_preflight_preserves_user_text_and_reserves_room_for_observed_review(work):
    service, sequences, driver, sequence_id = work
    instruction = '让对象移动自然，原文保留。' * 100
    # Use an explicit requirement before automatic rounds to isolate the input
    # preflight from the independently tested user-round eligibility rule.
    items = [dict(scope=dict(kind='whole_film'), problem=instruction, expected='保留原文中的每个要求。')]
    operation = start(service, 'requirements', 'precise-user-text', items=items,
        budget=dict(max_agent_tasks=4, max_renders=1))
    frozen = service._read(operation['id'])
    assert frozen['request']['items'][0]['problem'] == instruction
    assert sequences.operations(OWNER, PROJECT, sequence_id)[0]['items'][0]['problem'] == instruction
