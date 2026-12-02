from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent_service.contracts import digest
from video_workbench.production_run_store import ProductionRunStore
from video_workbench.production_shot_previews import ProductionShotPreviews
from video_workbench.store import Store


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


def test_next_module_waits_for_review_and_uses_a_verified_correction(monkeypatch):
    previews = ProductionShotPreviews.__new__(ProductionShotPreviews)
    saved = {}
    calls = []
    item = dict(scene_id='shot', module_version_id='original')
    run = dict(id='run', owner='owner', project_id='project', shot_preview_indices=[0], items=[item])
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

    assert previews.advance(runs, run, project) is True
    assert previews.advance(runs, run, project) is True
    saved['original'].update(status='completed', clip={}, review_progress=dict(clip=dict(issues=[issue])))
    assert previews.advance(runs, run, project) is True
    assert len(calls) == 1
    assert previews.advance(runs, run, project) is True
    assert item['module_version_id'] == 'original'
    saved['revised'].update(status='completed', clip={}, review_progress=dict(
        clip=dict(issues=[]), comparison=dict(aligned_frames=['same-time'], baseline=dict(issues=[issue]))))
    assert previews.advance(runs, run, project) is False
    assert item['module_version_id'] == 'revised'
    assert item['shot_preview']['selected_version_id'] == 'revised'
    assert previews.advance(runs, run, project) is False
    assert len(calls) == 1


def test_revision_requires_observed_baseline_at_the_same_time():
    root = dict(review_progress=dict(clip=dict(issues=[]), comparison=dict(
        aligned_frames=[], baseline=dict(issues=[dict(severity='major')]))))
    assert ProductionShotPreviews._prefer_revision(root) is False
