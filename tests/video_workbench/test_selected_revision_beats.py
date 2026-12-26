"""Revalidate a selected preview while retaining its unresolved, nonblocking observations."""
from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.production_recording_reuse import _verify_selected_beats
from video_workbench.staged_preview_evidence import assess_preview, preview_binding
from test_production_shot_previews import staged_preview


def _preview(run, module, outcome, *, second_beat=False, technique='passed'):
    binding = preview_binding(run, 0, module=module)
    identity = 'preview-' + module['module_version_id']
    snapshot = digest(identity)
    source = dict(run_id=run['id'], version_id=identity, sha256=digest([identity, 'video']))
    clip = dict(source, offset_seconds=1, duration_seconds=4, source_sha256=snapshot)
    manifest = dict(snapshot_sha256=snapshot, production_run_id=run['id'], film_sha256=run['film_sha256'],
        scene_id='scene', shot_start_frame=24, shot_end_frame=120, frame_window=dict(start_frame=24, end_frame=120),
        sources=[dict(scene_id='scene', package_sha256=module['module_package_sha256'])])
    frames = [dict(frame_id='cue', absolute_seconds=1.5, sha256=digest('cue'))]
    checks = [dict(id='staged_beat_1', status=outcome, frame_ids=['cue'], reason='Check the arrow.'),
              dict(id='staged_technique_1', status=technique, frame_ids=['cue'], reason='Review the technique.')]
    if second_beat:
        frames.append(dict(frame_id='end', absolute_seconds=4.5, sha256=digest('end')))
        checks.append(dict(id='staged_beat_2', status='passed', frame_ids=['end'], reason='Arrow stops.'))
    report = dict(state='completed', stop_proven=True, source=source, frames=frames, visual_checks=checks,
                  input_sha256=digest('input'), sampling_manifest_sha256=digest('manifest'),
                  model_frame_receipt_sha256=digest('frame-delivery'))
    return dict(id=identity, run_id=run['id'], scene_id='scene', original_film_sha256=run['film_sha256'],
        version_id=module['module_version_id'], status='completed', stop_proven=True, clip=clip,
        staged_review_binding=binding, staged_review_binding_sha256=binding['sha256'],
        snapshot_manifest=manifest, snapshot_sha256=snapshot, review_stage='professional',
        review_progress=dict(state='completed', clip=report), independent_report=dict(summary='An arrow turns.'),
        staged_beat_check_ids=dict(staged_beat_1='reveal', staged_technique_1='reveal', staged_beat_2='resolve'))


def _state(row):
    assessment, _ = assess_preview(row['staged_review_binding'], row)
    return dict(staged_review=assessment, revised_staged_review=deepcopy(assessment))


@pytest.mark.parametrize('complete', (False, True))
def test_verified_repair_keeps_outstanding_beat_status(staged_preview, complete):
    _, _, run = staged_preview
    module = run['items'][0]
    first = _preview(run, dict(module, module_version_id='original'), 'needs_revision')
    second = _preview(run, module, 'passed', second_beat=complete)
    state = _state(second)
    before = deepcopy((run, state, first, second))
    _verify_selected_beats(run, 0, state, first, second)
    assert (run, state, first, second) == before
    assert state['staged_review']['action'] == ('continue' if complete else 'observe_remaining_beats')
    assert state['staged_review']['beats'][0]['beat_status'] == 'passed'
    assert state['staged_review']['beats'][1]['beat_status'] == ('passed' if complete else 'insufficient_evidence')


@pytest.mark.parametrize('problem', (
    'missing_model_receipt', 'missing_independent', 'missing_professional', 'baseline_unverified',
    'repair_unsampled', 'repair_failed', 'technique_failed', 'option_changed', 'forged_pass',
))
def test_remaining_beats_cannot_hide_unverified_repairs(staged_preview, problem):
    _, _, run = staged_preview
    module = run['items'][0]
    original = dict(module, module_version_id='original')
    if problem == 'option_changed':
        original['module_engine'] = 'canvas2d'
    first = _preview(run, original, 'needs_revision')
    outcome = 'needs_revision' if problem in ('repair_failed', 'technique_failed') else 'passed'
    technique = 'needs_revision' if problem == 'technique_failed' else 'passed'
    second = _preview(run, module, outcome, technique=technique)
    if problem == 'missing_model_receipt':
        second['review_progress']['clip'].pop('model_frame_receipt_sha256')
    if problem == 'missing_independent':
        second.pop('independent_report')
    if problem == 'missing_professional':
        second['review_progress']['state'] = 'timed_out'
    if problem == 'baseline_unverified':
        first['review_progress']['clip'].pop('sampling_manifest_sha256')
    if problem == 'repair_unsampled':
        second['review_progress']['clip']['frames'] = []
    state = _state(second)
    if problem == 'forged_pass':
        state['revised_staged_review']['status'] = 'passed'
    with pytest.raises(ServiceError):
        _verify_selected_beats(run, 0, state, first, second)
