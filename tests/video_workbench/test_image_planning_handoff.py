from copy import deepcopy

from video_workbench.resource_planning_coordinator import image_shots
from video_workbench.resource_producer_catalog import with_image_producer
from video_workbench.generated_image_placement import freeze_placements
from video_workbench.production_resource_stage import production_plan
from agent_service.contracts import digest
from test_staged_preview_run_store import staged_preview_candidate
from test_resource_planning import environment, OWNER, planning_result


def test_real_adapted_board_uses_only_host_ids_and_timing(staged_preview_candidate):
    production, run, _ = staged_preview_candidate
    mapping = run['frozen']['joint_plan']['scene_adaptation']
    rows = mapping['scenes']
    version = dict(staged_adaptation=dict(mapping=deepcopy(mapping)), result=dict(
        scenes=[dict(segment_id=r['scene_segment_id'], rendering_choices={'options':['canvas']}) for r in rows]))
    shots = image_shots(version)
    assert [s['shot_id'] for s in shots] == ['shot-1','shot-2']
    assert not image_shots(dict(version, direction={'cast': ['host']}))
    assert not image_shots(dict(version, staged_adaptation=None))
    assert not with_image_producer([], revision=None, shots=shots)
    offered, = with_image_producer([], revision='qwen-1', shots=shots)
    assert offered['limits']['shots'] == shots
    with production.store.transaction() as db:
        production._freeze_staged_preview_review(db, run)
    film = dict(fps=24, scenes=[dict(scene_id=row['project_scene_id'], start_seconds=i,
        end_seconds=i+1) for i, row in enumerate(rows)])
    run.update(film=film, film_sha256=digest(film))
    uses = [dict(placement_id=f'u{i}', segment_id=s['segment_id'], shot_id=s['shot_id'], fit='contain',
        scene_id=rows[i]['project_scene_id'], timing='whole-shot') for i,s in enumerate(shots)]
    node = dict(id='shell', kind='image', producer='generated-image', objective='Inside the shell',
                inputs=dict(prompt='A shell'), required_capabilities=['static-png'], local_timing={},
                key_effects=[], placement=dict(placements=uses))
    plan = production_plan(dict(nodes=[node]), dict(scenes=[dict(id=r['project_scene_id']) for r in rows]),
                           audio_mode='silent', deadline_at=2000)
    frozen = freeze_placements(run, plan['nodes'][0]['placement'], 'version1')
    assert [p['frame_count'] for p in frozen] == [24,24]
    assert [p['scene_id'] for p in frozen] == ['scene-1','scene-2']


def test_planner_to_adopted_project_keeps_the_identifiers(environment, monkeypatch):
    business, project, store, _, planner, coordinator, workflow, _ = environment
    workflow.tick()
    coordinator.image_revision = 'qwen-1'
    # Isolate the sidecar from technical adaptation, tested above with a real storyboard.
    shot = dict(scene_segment_id='queue', segment_id='intro', shot_id='queue-b')
    monkeypatch.setattr('video_workbench.resource_planning_coordinator.image_shots', lambda v: [shot])
    def collect(job_id, checksum, document):
        offer = next(row for row in document['producer_catalog'] if row['id'] == 'generated-image')
        assert offer['limits']['shots'] == [shot]
        result = planning_result(document, with_node=False)
        result['resource_plan']['nodes'] = [dict(id='plate', kind='image', producer='generated-image',
            inputs=dict(prompt='Blue shells'), dependencies=[], objective='Introduce the subject',
            required_capabilities=['static-png'], key_effects=[], local_timing={},
            placement=dict(placements=[dict(shot, placement_id='use1', fit='cover')]))]
        return result
    monkeypatch.setattr(planner, 'collect', collect)
    workflow.tick()
    candidate = store.project(OWNER, project['id'])['versions'][0]
    assert candidate['adoptable']
    adopted = store.adopt(OWNER, project['id'], dict(expected_revision=business.project(OWNER, project['id'])['revision'],
        version_id=candidate['id'], expected_head_version_id=None))
    mapped = adopted['joint_plan']['resource_plan']
    use, = mapped['nodes'][0]['placement']['placements']
    assert use == dict(scene_id=adopted['scenes'][0]['id'], segment_id='intro', shot_id='queue-b',
                       placement_id='use1', fit='cover', timing='whole-shot')
    assert adopted['joint_plan']['resource_plan_source']['requirements_sha256'] == digest(mapped)
    assert 'scene_segment_id' in candidate['resource_plan']['nodes'][0]['placement']['placements'][0]
