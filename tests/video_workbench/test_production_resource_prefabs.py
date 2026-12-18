"""Completed production resources are registered through the prefab protocol."""
from video_workbench.production_prefabs import prefab_cache_key
from video_workbench.production_resource_stage import ProductionResourceStage


class Prefabs:
    def __init__(self, found=None):
        self.calls = []
        self.found = found or {}

    def find(self, owner, project_id, cache_key):
        return self.found.get(cache_key)

    def record(self, owner, project_id, request, idem):
        self.calls.append(dict(owner=owner, project_id=project_id,
            request=request, idem=idem))
        return dict(schema='test', request=request, idem=idem)


def recording_definition():
    return dict(id='audio_scene-1', kind='narration', producer='verified-recording',
        inputs=dict(scene_id='scene-1', input_sha256='c' * 64), dependencies=[],
        objective='Use the original measured recording', required_capabilities=['measured-recording'],
        key_effects=[], local_timing={}, placement=dict(scene_id='scene-1', start_frame=0))


def picture_definition():
    return dict(id='picture', kind='animation', producer='manim',
        inputs=dict(guidance='draw the drop'), dependencies=['audio_scene-1'],
        objective='Draw the drop at the measured moment', required_capabilities=['manim'],
        key_effects=[], local_timing=dict(fps=24, frame_count=12),
        placement=dict(scene_id='scene-1', start_frame=0))


def output(kind, *, audio_sha='b' * 64):
    if kind == 'recording':
        return dict(content=dict(scene_id='scene-1', audio_version_id='audio-1',
            audio_sha256=audio_sha), local_timing=dict(duration_seconds=2.0),
            capabilities=['measured-recording'], key_effects=[])
    return dict(content=dict(operation_id='op-1', descriptor=dict(frame_count=12)),
        local_timing=dict(fps=24, frame_count=12), capabilities=['manim'],
        key_effects=[])


def run():
    return dict(owner='owner', project_id='project', id='run-1', created_at=1000.0,
        items=[dict(scene_id='scene-1', audio_version_id='audio-1',
            audio_sha256='b' * 64, audio_seconds=2.0, audio_status='ready')],
        film=dict(scenes=[dict(scene_id='scene-1', start_seconds=0.0,
            end_seconds=2.0)], total_seconds=2.0))


def view():
    recording = dict(definition=recording_definition(), output=output('recording'),
        attempts=[], status='completed')
    picture = dict(definition=picture_definition(), output=output('picture'),
        attempts=[dict(status='completed', created_at=1001.0, updated_at=1003.5)],
        status='completed')
    return dict(status='completed', stop_proven=True,
        nodes={'audio_scene-1': recording, 'picture': picture})


def test_reference_stage_registers_recording_and_generated_prefabs():
    prefabs = Prefabs()
    stage = ProductionResourceStage(None, None, ledger=object(), prefab_store=prefabs)
    stage._register_prefabs(run(), view())
    assert [call['request']['definition']['id'] for call in prefabs.calls] == [
        'audio_scene-1', 'picture']
    recording, picture = [call['request'] for call in prefabs.calls]
    assert recording['definition'] == recording_definition()
    assert recording['output'] == output('recording')
    assert recording['dependencies'] == {}
    assert recording['identity_source'] == 'imported'
    assert recording['source_sha256'] == 'b' * 64
    assert recording['rebuild_conditions'] == ['source_changed', 'timeline_changed']
    assert recording['built_at'] == 1000.0
    assert recording['cost'] == dict(wall_seconds=0.0, cost_micros=0)
    assert recording['composition_quality']['status'] == 'pending'
    recording_key = prefab_cache_key(recording_definition(), {}, 'imported', 'b' * 64)
    assert picture['definition'] == picture_definition()
    assert picture['dependencies'] == {'audio_scene-1': recording_key}
    assert picture['identity_source'] == 'generated'
    assert picture['source_sha256'] is None
    assert picture['rebuild_conditions'] == ['inputs_changed', 'producer_changed',
        'dependencies_changed']
    assert picture['built_at'] == 1003.5
    assert picture['cost'] == dict(wall_seconds=2.5, cost_micros=0)
    assert all(call['idem'].startswith('p:') and len(call['idem']) == 66
        for call in prefabs.calls)
    assert len({call['idem'] for call in prefabs.calls}) == 2


def test_module_references_registers_adopted_recording_prefab():
    prefabs = Prefabs()
    stage = ProductionResourceStage(None, None, ledger=object(), prefab_store=prefabs)
    recording = view()
    recording['nodes'] = {'audio_scene-1': recording['nodes']['audio_scene-1']}
    assert stage.module_references(run(), recording) == {'scene-1': []}
    assert len(prefabs.calls) == 1
    assert prefabs.calls[0]['request']['definition']['id'] == 'audio_scene-1'
    assert prefabs.calls[0]['request']['identity_source'] == 'imported'


def test_reference_stage_reports_cache_hits_without_reregistering():
    recording_key = prefab_cache_key(recording_definition(), {}, 'imported',
        'b' * 64)
    picture_key = prefab_cache_key(picture_definition(),
        {'audio_scene-1': recording_key}, 'generated', None)
    prefabs = Prefabs({recording_key: dict(id='prefab-recording',
        output=output('recording'))})
    stage = ProductionResourceStage(None, None, ledger=object(),
        prefab_store=prefabs)
    run_document = run()
    stage._register_prefabs(run_document, view())
    assert [call['request']['definition']['id']
        for call in prefabs.calls] == ['picture']
    plan = run_document['prefab_cache_plan']
    assert plan['hits'] == 1 and plan['misses'] == 1
    rows = {row['node_id']: row for row in plan['nodes']}
    assert rows['audio_scene-1']['hit'] is True
    assert rows['audio_scene-1']['prefab_id'] == 'prefab-recording'
    assert rows['picture']['hit'] is False
    assert rows['picture']['cache_key'] == picture_key


def test_resource_batch_only_prepares_current_dependencies():
    def node(scene, deps):
        return dict(definition=dict(producer='manim', placement=dict(scene_id=scene), dependencies=deps))
    run = dict(items=[dict(scene_id='first'),dict(scene_id='last')],
               production_scope=dict(authorized_indices=[0]))
    view = dict(nodes=dict(later=node('last', [])))
    assert ProductionResourceStage._batch_nodes(run, view) == set()
    view['nodes']['front'] = node('first', ['shared'])
    view['nodes']['shared'] = node('last', [])
    assert ProductionResourceStage._batch_nodes(run, view) == {'front', 'shared'}
    run['production_scope']['authorized_indices'].append(1)
    assert ProductionResourceStage._batch_nodes(run, view) is None
