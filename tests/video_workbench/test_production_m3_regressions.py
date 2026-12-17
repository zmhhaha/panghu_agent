"""M3 regressions for memory references, layer revision and cut continuity."""
import pytest

from agent_service.contracts import ServiceError
from agent_service.production_continuity import FIELDS, check_cut, check_seams
from video_workbench.production_layers import ProductionLayerStore
from video_workbench.production_references import ProductionReferenceStore
from video_workbench.store import Store
from test_production_layers import request as layer_request
from test_production_references import request as reference_request


OWNER = 'local-developer'


def setup(tmp_path):
    store = Store(tmp_path / 'm3-regressions.db')
    layers = ProductionLayerStore(store)
    references = ProductionReferenceStore(store)
    project = store.create_project(OWNER, dict(title='M3 回归', script='write'))
    return store, project, layers, references


def shot(shot_id, version_id='v1'):
    return dict(run_id='run-1', scene_id='scene-1', shot_id=shot_id,
        version_id=version_id, input_sha256='a' * 64)


def continuity_state(**changes):
    value = {field: f'{field}-value' for field in FIELDS}
    value.update(changes)
    return value


def test_shot_nine_references_shot_three_without_duplicating_audio(tmp_path):
    _, project, _, references = setup(tmp_path)
    payload = reference_request(source_project=project['id'], target_project=project['id'],
        source_shot='shot-3', target_shot='shot-9',
        source_segment='segment-3', target_segment='segment-9')
    reference = references.create(OWNER, project['id'], payload, 'reference-3-to-9')
    assert reference['source']['mode_data'] == dict(clip_sha256='b' * 64, crop=None)
    assert reference['target']['event_mapping']
    assert 'audio_version_id' not in reference['source']
    assert 'audio_sha256' not in reference['source']
    assert 'audio_version_id' not in reference['target']


def test_moving_the_memory_frame_does_not_change_the_source_or_reference(tmp_path):
    _, project, layers, references = setup(tmp_path)
    source = layers.create(OWNER, project['id'],
        layer_request(layer_id='shoe', order=1, shot_id='shot-3', version_id='v1'),
        'layer-source-shoe')
    target = layers.create(OWNER, project['id'],
        layer_request(layer_id='memory-frame', order=1, shot_id='shot-9', version_id='v1'),
        'layer-target-memory')
    reference = references.create(OWNER, project['id'],
        reference_request(source_project=project['id'], target_project=project['id'],
            source_shot='shot-3', target_shot='shot-9',
            source_segment='segment-3', target_segment='segment-9'),
        'reference-memory-frame')
    revised = layers.apply(OWNER, project['id'], dict(shot=shot('shot-9'),
        kind='hide', target_layer_id='memory-frame'), 'layer-hide-memory-frame')
    assert revised['affected_layer_ids'] == ['memory-frame']
    assert layers.get(OWNER, source['id']) == source
    assert references.get(OWNER, reference['id']) == reference
    revisions = layers.revisions(OWNER, project['id'])
    assert len(revisions) == 1 and revisions[0]['shot']['shot_id'] == 'shot-9'
    assert layers.get(OWNER, target['id'])['layer']['layer_id'] == 'memory-frame'


def test_unallowed_shoe_color_change_is_rejected_by_the_reference(tmp_path):
    _, project, _, references = setup(tmp_path)
    payload = reference_request(mode='object_reentry', source_project=project['id'],
        target_project=project['id'], source_shot='shoe-3', target_shot='shoe-9',
        source_segment='segment-3', target_segment='segment-9')
    payload['source']['mode_data']['allowed_changes'] = ['scale']
    reference = references.create(OWNER, project['id'], payload, 'reference-object-shoe')
    with pytest.raises(ServiceError, match='production_reference_change_not_allowed'):
        references.check_object_changes(OWNER, reference['id'], {'color': 'red'})
    accepted = references.check_object_changes(OWNER, reference['id'], {'scale': 1.1})
    assert accepted['accepted'] is True
    assert accepted['allowed_changes'] == ['scale']


def test_continuity_locates_jump_hand_swap_and_lighting_change():
    previous = continuity_state()
    changed = continuity_state(stance='jumped position', props='swapped hand',
        lighting='lighting reversed')
    seam = check_seams([
        dict(shot_id='shot-3', exit_state=previous),
        dict(shot_id='shot-9', entry_state=changed, exit_state=changed),
    ])[0]
    assert seam['status'] == 'failed'
    assert {row['field'] for row in seam['issues']} == {'stance', 'props', 'lighting'}
    declared = check_cut(previous, changed, change_reason='the memory deliberately jumps')
    assert declared['status'] == 'declared'
