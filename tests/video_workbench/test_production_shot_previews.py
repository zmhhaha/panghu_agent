from copy import deepcopy
from hashlib import sha256
import json
import time
from types import SimpleNamespace

import pytest

from agent_service.contracts import digest
from video_workbench.production_run_store import ProductionRunStore
from video_workbench.production_shot_previews import ProductionShotPreviews
from video_workbench.store import Store


REQUIRED_CHECKS = [
    dict(id='spatial_structure', description='The window and floor read as planes in the same room.'),
    dict(id='lighting', description='The four-pane window casts a legible shadow on the floor.'),
]


@pytest.mark.parametrize('source', ['frozen', 'legacy_film', 'visual_intent'])
def test_reserve_reads_the_adopted_objective_without_rewriting_film_or_prior_reservation(tmp_path, source):
    previews = ProductionShotPreviews(Store(tmp_path / 'workbench.db'), None, None)
    objective = dict(understanding='Show why the lit edge faces the Sun.',
                     narration_excerpt='Light travels.', visual_relation='The illuminated edge faces the Sun.')
    shot = dict(id='shot', title='Earth', visual_intent='Show a blue sphere in space.', duration_seconds=7)
    item = dict(scene_id='shot', module_version_id='first', audio_status='not_requested',
                audio_seconds=0, audio_operation_id=None, audio_version_id=None, audio_sha256=None)
    run = dict(id='run', owner='owner', project_id='project', joint_plan_version_id='plan',
               audio_mode='silent', continuity_schema='fixture', binding_sha256='b' * 64,
               items=[item], frozen=dict(title='Earth', script='Light travels.', style='diagram', scenes=[shot]))
    if source == 'frozen':
        shot['communication_objective'] = objective
    ProductionRunStore._freeze_film(run)
    assert 'communication_objective' not in run['film']['scenes'][0]
    if source == 'legacy_film':
        run['film']['scenes'][0]['communication_objective'] = objective
        run['film_sha256'] = digest(run['film'])

    before = deepcopy(run)
    reservation = previews.reserve(run, 0, 'first')
    assert reservation['narration'] == ''
    assert reservation['visual_relation'] == (shot['visual_intent'] if source == 'visual_intent'
                                               else objective['visual_relation'])
    assert reservation['original_film_sha256'] == digest(run['film'])
    assert run == before

    shot['communication_objective'] = dict(objective, visual_relation='A different input.')
    assert previews.reserve(run, 0, 'first') == reservation


@pytest.fixture
def preview_flow(monkeypatch):
    previews = ProductionShotPreviews.__new__(ProductionShotPreviews)
    saved = {}
    calls = []
    item = dict(scene_id='shot', module_version_id='original')
    run = dict(id='run', owner='owner', project_id='project', shot_preview_indices=[0], items=[item],
               status='running', frozen=dict(scenes=[{}]))
    project = {'revision': 4}
    issue = {'severity': 'major', 'frame_ids': ['frame-01']}
    children = {}

    def reserve(run, index, version, *, baseline=None):
        return saved.setdefault(version, dict(id=version, status='queued', version_id=version))

    def start(run, item, original, request, key):
        assert request['base_module_version_id'] == 'original'
        children[key] = dict(id='correction', version_id='revised', status='completed', stop_proven=True)
        calls.append(key)

    def bind(run, index, child, package, predecessor):
        assert package['ready'] and predecessor is None
        item['module_version_id'] = child['version_id']

    previews.reserve = reserve
    previews.get = lambda owner, run_id, preview_id: saved[preview_id]
    previews._module = lambda owner, key: children.get(key)
    previews._start_correction = start
    previews.film = SimpleNamespace(module_package=lambda owner, version_id: dict(ready=True))
    from video_workbench import creative_film_module_contract
    monkeypatch.setattr(creative_film_module_contract, 'validate_module_package', lambda package: package)
    runs = SimpleNamespace(_save=lambda run: None, _bind_module_result=bind,
                          _film_module_request=lambda run, index, rev: dict(instruction='', expected_revision=rev))
    return SimpleNamespace(advance=lambda: previews.advance(runs, run, project), saved=saved,
                           calls=calls, item=item, run=run, issue=issue)


def test_next_module_waits_for_review_and_uses_a_verified_correction(preview_flow):
    advance, saved = preview_flow.advance, preview_flow.saved
    item, calls = preview_flow.item, preview_flow.calls

    assert advance() is True
    assert advance() is True
    saved['original'].update(status='completed', clip={}, review_progress=dict(clip=dict(issues=[preview_flow.issue])))
    assert advance() is True
    assert len(calls) == 1
    assert advance() is True
    assert item['module_version_id'] == 'original'
    saved['revised'].update(status='completed', clip={}, review_progress=dict(
        clip=dict(issues=[]), comparison=dict(aligned_frames=['same-time'], baseline=dict(issues=[preview_flow.issue]))))
    assert advance() is False
    assert item['module_version_id'] == 'revised'
    assert item['shot_preview']['selected_version_id'] == 'revised'
    assert advance() is False
    assert len(calls) == 1


def test_revision_requires_observed_baseline_at_the_same_time():
    root = dict(review_progress=dict(clip=dict(issues=[]), comparison=dict(
        aligned_frames=[], baseline=dict(issues=[dict(severity='major')]))))
    assert ProductionShotPreviews._prefer_revision(root) is False


def test_select_includes_every_required_shot_beyond_ordinary_preview_slots():
    run = dict(frozen=dict(scenes=[
        dict(communication_objective=True), dict(communication_objective=True),
        dict(communication_objective=True), dict(spatial_review=REQUIRED_CHECKS),
        dict(spatial_review=REQUIRED_CHECKS),
    ]))
    assert set(ProductionShotPreviews.select(run)) >= {3, 4}


def complete_spatial_review(row, lighting_status, *, lighting_frame=31):
    clip = dict(version_id=row['id'], sha256='a' * 64)
    snapshot_manifest = dict(shot_start_frame=24, shot_end_frame=48, source_clock=dict(fps=24, frame_count=72),
        frame_window=dict(start_frame=21, end_frame=48), incoming_transition=dict(start_frame=21, end_frame=30))
    frames = [dict(frame_id='frame-01', absolute_seconds=31 / 24),
              dict(frame_id='frame-02', absolute_seconds=lighting_frame / 24)]
    checks = [
        dict(id='spatial_structure', status='passed', frame_ids=['frame-01'], reason='Plane relationship is legible.'),
        dict(id='lighting', status=lighting_status, frame_ids=['frame-02'], reason='Observed the cast shadow.'),
    ]
    row.update(status='completed', clip=clip, stop_proven=True, snapshot_manifest=snapshot_manifest,
               review_progress=dict(state='completed', clip=dict(state='completed', issues=[], frames=frames,
                   visual_checks=checks, source=dict(version_id=clip['version_id'], sha256=clip['sha256']))))


@pytest.mark.parametrize('critical', [False, True])
def test_review_worker_failure_can_only_fall_back_for_an_ordinary_shot(preview_flow, critical):
    if critical:
        preview_flow.run['frozen']['scenes'][0]['spatial_review'] = REQUIRED_CHECKS
    assert preview_flow.advance() is True
    preview_flow.saved['original'].update(status='failed', error='worker_output_invalid', stop_proven=True)
    preview_flow.advance()
    state = preview_flow.item['shot_preview']
    assert state['selected_version_id'] == (None if critical else 'original')
    assert state.get('spatial_review', {}).get('status') != 'passed'
    assert not preview_flow.calls


def test_successful_generic_review_cannot_replace_the_required_checks(preview_flow):
    preview_flow.run['frozen']['scenes'][0]['spatial_review'] = REQUIRED_CHECKS
    assert preview_flow.advance() is True
    preview_flow.saved['original'].update(status='completed', clip={}, review_progress=dict(clip=dict(issues=[])))
    preview_flow.advance()
    state = preview_flow.item['shot_preview']
    assert state['selected_version_id'] is None
    assert state['spatial_review']['status'] == 'insufficient_evidence'
    assert not preview_flow.calls


@pytest.mark.parametrize(('lighting_frame', 'passed'), [(23, False), (29, False), (30, True), (48, False)])
def test_all_required_checks_need_evidence_after_the_transition_in_the_current_shot(preview_flow, lighting_frame, passed):
    preview_flow.run['frozen']['scenes'][0]['spatial_review'] = REQUIRED_CHECKS
    assert preview_flow.advance() is True
    complete_spatial_review(preview_flow.saved['original'], 'passed', lighting_frame=lighting_frame)
    preview_flow.advance()
    state = preview_flow.item['shot_preview']
    assert state['selected_version_id'] == ('original' if passed else None)
    assert state['spatial_review']['status'] == ('passed' if passed else 'insufficient_evidence')
    assert not preview_flow.calls


@pytest.mark.parametrize(('key', 'wrong_value'), [('version_id', 'different-preview'), ('sha256', 'b' * 64)])
def test_required_checks_are_bound_to_the_preview_media(preview_flow, key, wrong_value):
    preview_flow.run['frozen']['scenes'][0]['spatial_review'] = REQUIRED_CHECKS
    assert preview_flow.advance() is True
    preview = preview_flow.saved['original']
    complete_spatial_review(preview, 'passed')
    preview['review_progress']['clip']['source'][key] = wrong_value
    preview_flow.advance()
    state = preview_flow.item['shot_preview']
    assert state['selected_version_id'] is None
    assert state['spatial_review']['status'] == 'insufficient_evidence'


def test_critical_review_retries_same_preview_once_after_a_stopped_worker_failure(tmp_path):
    store = Store(tmp_path / 'workbench.db')
    raw = b'original-rendered-preview-fixture'
    clip = dict(version_id='preview', sha256=sha256(raw).hexdigest())
    claims = []
    observations = []
    outcomes = iter([
        dict(state='failed', stop_proven=True, error='worker_output_invalid'),
        dict(state='timed_out', stop_proven=True, error='review_timed_out'),
    ])

    def freeze(owner, project_id, operation_id, source, **options):
        intent = dict(operation_id=operation_id, source_sha256=source['sha256'])
        claims.append((intent, deepcopy(source), deepcopy(options['required_visual_checks'])))
        return intent

    def advance(intent, media, *, baseline_media, submit):
        observations.append((intent, media, baseline_media, submit))
        return next(outcomes)

    previews = ProductionShotPreviews(store, None, SimpleNamespace(freeze=freeze, advance=advance))
    row = dict(id='preview', run_id='run', owner='owner', project_id='project', status='reviewing', clip=clip,
               deadline_at=time.time() + 600, required_visual_checks=REQUIRED_CHECKS, baseline_id=None,
               narration='Daylight enters.', visual_relation='The window casts a shadow.')
    original_intent = row['review_intent'] = previews._freeze_review(row, clip, None)
    with store.transaction() as db:
        db.execute('INSERT INTO production_shot_previews VALUES(?,?,?,?,?)',
                   (row['id'], row['owner'], row['run_id'], json.dumps(row), raw))

    previews._review(row)
    retry, media = previews.get('owner', 'run', 'preview', media=True)
    assert retry['status'] == 'reviewing' and retry['review_retry_error'] == 'worker_output_invalid'
    assert retry['review_intent'] != claims[0][0] and retry['clip'] == clip and media == raw

    previews._review(retry)
    terminal, media = previews.get('owner', 'run', 'preview', media=True)
    assert terminal['status'] == 'timed_out' and terminal['stop_proven'] is True
    assert terminal['error'] == 'review_timed_out' and media == raw
    retry_intent = retry['review_intent']
    assert claims == [(original_intent, clip, REQUIRED_CHECKS), (retry_intent, clip, REQUIRED_CHECKS)]
    assert observations == [(original_intent, raw, None, True), (retry_intent, raw, None, True)]


@pytest.mark.parametrize('revised_lighting', ['passed', 'needs_revision', 'insufficient_evidence', 'review_failed'])
def test_required_lighting_must_pass_on_the_selected_revision(preview_flow, revised_lighting):
    preview_flow.run['frozen']['scenes'][0]['spatial_review'] = REQUIRED_CHECKS
    assert preview_flow.advance() is True
    complete_spatial_review(preview_flow.saved['original'], 'needs_revision')
    assert preview_flow.advance() is True
    assert len(preview_flow.calls) == 1
    assert preview_flow.advance() is True
    revised = preview_flow.saved['revised']
    if revised_lighting == 'review_failed':
        revised.update(status='failed', error='worker_output_invalid', stop_proven=True)
    else:
        complete_spatial_review(revised, revised_lighting)
    preview_flow.advance()

    item = preview_flow.item
    state = item['shot_preview']
    assert state['spatial_review']['version_id'] == 'revised'
    assert state['spatial_review']['status'] == revised_lighting
    if revised_lighting == 'passed':
        assert state['selected_version_id'] == item['module_version_id'] == 'revised'
    else:
        assert state['selected_version_id'] is None
        assert item['module_version_id'] == 'original'
    preview_flow.advance()
    assert len(preview_flow.calls) == 1
