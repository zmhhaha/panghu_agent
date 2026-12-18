"""Layer metadata keeps stable identities, geometry and dependency order."""
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from video_workbench.app import create_app
from video_workbench.production_layers import COMPOSITION_SCHEMA, ProductionLayerStore
from video_workbench.store import Store


OWNER = 'local-developer'


def layer(layer_id='role', order=1, dependencies=None):
    return dict(layer_id=layer_id,
        frame_range=dict(start_frame=0, end_frame=48, clock='shot'),
        coordinate_system=dict(name='screen', viewport=dict(width=1080, height=1920)),
        anchors=[dict(id='eye', space='screen', point=[100.0, 200.0])],
        occlusion_order=order, masks=['mask-1'],
        dependencies=dependencies or [])


def request(layer_id='role', order=1, *, shot_id='shot-1', version_id='v1',
            dependencies=None):
    return dict(shot=dict(run_id='run-1', scene_id='scene-1', shot_id=shot_id,
        version_id=version_id, input_sha256='a' * 64),
        layer=layer(layer_id, order, dependencies), shot_frame_count=96)


def shot():
    return dict(run_id='run-1', scene_id='scene-1', shot_id='shot-1',
        version_id='v1', input_sha256='a' * 64)


def setup(tmp_path):
    store = Store(tmp_path / 'layers.db')
    layers = ProductionLayerStore(store)
    project = store.create_project(OWNER, dict(title='layers', script='write'))
    return layers, project


def test_layer_records_stable_id_geometry_and_anchor(tmp_path):
    layers, project = setup(tmp_path)
    created = layers.create(OWNER, project['id'], request(), 'layer-create-1')
    assert created['layer']['layer_id'] == 'role'
    assert created['layer']['coordinate_system']['name'] == 'screen'
    assert created['layer']['anchors'][0]['id'] == 'eye'
    assert created['shot']['input_sha256'] == 'a' * 64
    assert layers.create(OWNER, project['id'], request(), 'layer-create-1') == created
    assert layers.get(OWNER, created['id']) == created
    assert layers.list(OWNER, project['id']) == [created]


def test_same_layer_id_can_evolve_but_duplicates_and_orders_conflict(tmp_path):
    layers, project = setup(tmp_path)
    layers.create(OWNER, project['id'], request(version_id='v1'), 'layer-v1')
    evolved = layers.create(OWNER, project['id'], request(version_id='v2', order=2),
        'layer-v2')
    assert evolved['layer']['layer_id'] == 'role'
    with pytest.raises(ServiceError, match='production_layer_id_duplicate'):
        layers.create(OWNER, project['id'], request(version_id='v1', order=3),
            'layer-duplicate-id')
    with pytest.raises(ServiceError, match='production_layer_order_duplicate'):
        layers.create(OWNER, project['id'], request(layer_id='other', version_id='v1',
            order=1), 'layer-duplicate-order')


def test_layer_ranges_geometry_anchors_masks_and_dependencies_are_validated(tmp_path):
    layers, project = setup(tmp_path)
    invalid = request()
    invalid['layer']['frame_range']['end_frame'] = 97
    with pytest.raises(ServiceError, match='production_layer_frame_range_invalid'):
        layers.create(OWNER, project['id'], invalid, 'layer-range')
    invalid = request()
    invalid['layer']['coordinate_system']['name'] = 'camera'
    with pytest.raises(ServiceError, match='production_layer_coordinate_invalid'):
        layers.create(OWNER, project['id'], invalid, 'layer-coordinate')
    invalid = request()
    invalid['layer']['anchors'][0]['point'] = [1.0, float('nan')]
    with pytest.raises(ServiceError, match='production_layer_number_invalid'):
        layers.create(OWNER, project['id'], invalid, 'layer-anchor-number')
    invalid = request()
    invalid['layer']['masks'] = ['mask-1', 'mask-1']
    with pytest.raises(ServiceError, match='production_layer_masks_invalid'):
        layers.create(OWNER, project['id'], invalid, 'layer-masks')
    invalid = request()
    invalid['layer']['dependencies'] = [dict(kind='layer', id='role')]
    with pytest.raises(ServiceError, match='production_layer_dependency_cycle'):
        layers.create(OWNER, project['id'], invalid, 'layer-self-dependency')


def test_layer_dependency_cycle_is_rejected_after_forward_reference(tmp_path):
    layers, project = setup(tmp_path)
    layers.create(OWNER, project['id'], request(layer_id='a',
        dependencies=[dict(kind='layer', id='b')]), 'layer-a-1')
    with pytest.raises(ServiceError, match='production_layer_dependency_cycle'):
        layers.create(OWNER, project['id'], request(layer_id='b', order=2,
            dependencies=[dict(kind='layer', id='a')]), 'layer-b-1')


def test_layer_graph_lists_edges_resources_and_missing_layers(tmp_path):
    layers, project = setup(tmp_path)
    layers.create(OWNER, project['id'], request(layer_id='a',
        dependencies=[dict(kind='layer', id='b'),
            dict(kind='resource', id='resource-1')]), 'layer-graph-a')
    layers.create(OWNER, project['id'], request(layer_id='b', order=2,
        dependencies=[dict(kind='layer', id='missing')]), 'layer-graph-b')
    graph = layers.graph(OWNER, project['id'], 'run-1', 'scene-1', 'shot-1', 'v1')
    assert graph['layer_edges'] == [dict(layer='a', dependency='b')]
    assert graph['resource_dependencies'] == [dict(layer='a', resource='resource-1')]
    assert graph['missing_layer_dependencies'] == [
        dict(layer='b', dependency='missing')]
    assert {row['layer_id'] for row in graph['layers']} == {'a', 'b'}


def test_layer_routes_create_list_read_and_graph(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='layers', script='write')).json()
        created = client.post(f"/api/v1/projects/{project['id']}/production-layers",
            json=request(), headers={'Idempotency-Key': 'layer-http-create'})
        assert created.status_code == 201, created.text
        record = created.json()
        listed = client.get(f"/api/v1/projects/{project['id']}/production-layers")
        assert listed.status_code == 200 and listed.json()['layers'] == [record]
        read = client.get(f"/api/v1/production-layers/{record['id']}")
        assert read.status_code == 200 and read.json() == record
        graph = client.get(f"/api/v1/projects/{project['id']}/production-layers/graph",
            params=dict(run_id='run-1', scene_id='scene-1', shot_id='shot-1', version_id='v1'))
        assert graph.status_code == 200 and graph.json()['layers'][0]['layer_id'] == 'role'


def test_split_scope_reports_dependents_and_whole_shot_scope(tmp_path):
    layers, project = setup(tmp_path)
    layers.create(OWNER, project['id'], request(layer_id='a', order=1), 'layer-split-a')
    layers.create(OWNER, project['id'], request(layer_id='b', order=2,
        dependencies=[dict(kind='layer', id='a')]), 'layer-split-b')
    layers.create(OWNER, project['id'], request(layer_id='c', order=3), 'layer-split-c')
    split = layers.split_scope(OWNER, project['id'], shot(), 'a')
    assert split['independent'] is False
    assert split['dependent_layer_ids'] == ['b']
    assert split['affected_layer_ids'] == ['a', 'b']
    assert split['affected_frame_count'] == 48
    assert split['shot_frame_count'] == 96
    assert split['requires_whole_shot_redraw'] is True
    assert layers.split_scope(OWNER, project['id'], shot(), 'c')['independent'] is True


def test_hide_and_rollback_create_immutable_layer_revisions(tmp_path):
    layers, project = setup(tmp_path)
    layers.create(OWNER, project['id'], request(layer_id='a', order=1), 'layer-hide-a')
    layers.create(OWNER, project['id'], request(layer_id='b', order=2,
        dependencies=[dict(kind='layer', id='a')]), 'layer-hide-b')
    hidden = layers.apply(OWNER, project['id'], dict(shot=shot(), kind='hide',
        target_layer_id='a'), 'layer-revision-hide')
    manifest = {row['layer_id']: row for row in hidden['manifest']}
    assert manifest['a']['visible'] is False and manifest['b']['visible'] is False
    assert hidden['affected_layer_ids'] == ['a', 'b']
    assert hidden['requires_recheck'] is True
    assert hidden['split_scope']['requires_whole_shot_redraw'] is True
    assert layers.apply(OWNER, project['id'], dict(shot=shot(), kind='hide',
        target_layer_id='a'), 'layer-revision-hide') == hidden
    rolled = layers.apply(OWNER, project['id'], dict(shot=shot(), kind='rollback',
        rollback_revision_id=None), 'layer-revision-rollback')
    assert all(row['visible'] for row in rolled['manifest'])
    assert rolled['affected_layer_ids'] == ['a', 'b']
    assert len(layers.list(OWNER, project['id'])) == 2
    assert layers.revisions(OWNER, project['id']) == [hidden, rolled]


def test_replace_uses_a_new_layer_record_without_mutating_the_base_layer(tmp_path):
    layers, project = setup(tmp_path)
    original = layers.create(OWNER, project['id'], request(layer_id='a', order=1),
        'layer-replace-a')
    layers.create(OWNER, project['id'], request(layer_id='b', order=2,
        dependencies=[dict(kind='layer', id='a')]), 'layer-replace-b')
    replacement_request = request(layer_id='a', order=1, version_id='v2')
    replacement_request['layer']['anchors'][0]['point'] = [1.0, 2.0]
    replacement = layers.create(OWNER, project['id'], replacement_request,
        'layer-replacement-record')
    replaced = layers.apply(OWNER, project['id'], dict(shot=shot(), kind='replace',
        target_layer_id='a', replacement_layer_record_id=replacement['id']),
        'layer-revision-replace')
    entry = next(row for row in replaced['manifest'] if row['layer_id'] == 'a')
    assert entry['record_id'] == replacement['id']
    assert entry['source'] == 'replacement'
    assert entry['anchors'][0]['point'] == [1.0, 2.0]
    assert replaced['affected_layer_ids'] == ['a', 'b']
    assert layers.get(OWNER, original['id'])['layer']['anchors'][0]['point'] == [100.0, 200.0]


def test_layer_revision_rejects_missing_and_mismatched_operations(tmp_path):
    layers, project = setup(tmp_path)
    layers.create(OWNER, project['id'], request(layer_id='a', order=1), 'layer-invalid-a')
    with pytest.raises(ServiceError, match='production_layer_not_found'):
        layers.apply(OWNER, project['id'], dict(shot=shot(), kind='hide',
            target_layer_id='missing'), 'layer-revision-missing-target')
    bad_shot = shot()
    bad_shot['input_sha256'] = 'f' * 64
    with pytest.raises(ServiceError, match='production_layer_input_changed'):
        layers.apply(OWNER, project['id'], dict(shot=bad_shot, kind='rollback',
            rollback_revision_id=None), 'layer-revision-bad-input')
    with pytest.raises(ServiceError, match='production_layer_revision_not_found'):
        layers.apply(OWNER, project['id'], dict(shot=shot(), kind='rollback',
            rollback_revision_id='missing-revision'), 'layer-revision-bad-rollback')


def test_composition_exposes_current_layers_and_redraw_summary(tmp_path):
    layers, project = setup(tmp_path)
    layers.create(OWNER, project['id'], request(layer_id='a', order=1),
        'layer-composition-a')
    layers.create(OWNER, project['id'], request(layer_id='b', order=2,
        dependencies=[dict(kind='layer', id='a')]), 'layer-composition-b')
    base = layers.composition(OWNER, project['id'], shot())
    assert base['schema'] == COMPOSITION_SCHEMA
    assert base['revision_id'] is None and base['redraw'] is None
    assert [row['layer_id'] for row in base['layers']] == ['a', 'b']
    hidden = layers.apply(OWNER, project['id'], dict(shot=shot(), kind='hide',
        target_layer_id='a'), 'layer-composition-hide')
    composition = layers.composition(OWNER, project['id'], shot())
    assert composition['revision_id'] == hidden['id']
    assert composition['revision_kind'] == 'hide'
    assert composition['requires_recheck'] is True
    assert all(row['visible'] is False for row in composition['layers'])
    assert composition['redraw']['affected_layer_ids'] == ['a', 'b']
    assert composition['redraw']['affected_frame_count'] == 48
    assert composition['redraw']['estimated_layer_frame_renders'] == 0
    assert composition['redraw']['full_shot_redraw'] is True
    layers.apply(OWNER, project['id'], dict(shot=shot(), kind='rollback',
        rollback_revision_id=None), 'layer-composition-rollback')
    restored = layers.composition(OWNER, project['id'], shot())
    assert restored['revision_kind'] == 'rollback'
    assert all(row['visible'] for row in restored['layers'])
    assert restored['redraw']['affected_layer_ids'] == ['a', 'b']
    assert restored['redraw']['estimated_layer_frame_renders'] == 96


def test_layer_revision_routes_list_read_and_split_scope(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='layers', script='write')).json()
        layer_response = client.post(f"/api/v1/projects/{project['id']}/production-layers",
            json=request(layer_id='a'), headers={'Idempotency-Key': 'layer-http-a'})
        assert layer_response.status_code == 201, layer_response.text
        client.post(f"/api/v1/projects/{project['id']}/production-layers",
            json=request(layer_id='b', order=2,
                dependencies=[dict(kind='layer', id='a')]),
            headers={'Idempotency-Key': 'layer-http-b'})
        split = client.post(f"/api/v1/projects/{project['id']}/production-layer-split-scope",
            json=dict(shot=shot(), layer_id='a'))
        assert split.status_code == 200 and split.json()['independent'] is False
        created = client.post(f"/api/v1/projects/{project['id']}/production-layer-revisions",
            json=dict(shot=shot(), kind='hide', target_layer_id='a'),
            headers={'Idempotency-Key': 'layer-http-hide'})
        assert created.status_code == 201, created.text
        revision = created.json()
        listed = client.get(f"/api/v1/projects/{project['id']}/production-layer-revisions")
        assert listed.status_code == 200 and listed.json()['revisions'] == [revision]
        read = client.get(f"/api/v1/production-layer-revisions/{revision['id']}")
        assert read.status_code == 200 and read.json() == revision
        composition = client.post(
            f"/api/v1/projects/{project['id']}/production-layers/composition",
            json=dict(shot=shot()))
        assert composition.status_code == 200, composition.text
        assert composition.json()['revision_id'] == revision['id']
        assert all(not row['visible'] for row in composition.json()['layers'])
        assert composition.json()['redraw']['full_shot_redraw'] is True


def test_replacement_cycle_and_author_visibility(tmp_path):
    layers, project = setup(tmp_path)
    key = project['id']
    layers.create(OWNER, key, request('a', 1), 'layer-graph-a')
    layers.create(OWNER, key, request('b', 2, dependencies=[dict(kind='layer', id='a')]),
        'layer-graph-b')
    replacement = layers.create(OWNER, key, request('a', 1, version_id='v2',
        dependencies=[dict(kind='layer', id='b')]), 'layer-graph-a-new')
    with pytest.raises(ServiceError, match='dependency_cycle'):
        layers.apply(OWNER, key, dict(shot=shot(), kind='replace', target_layer_id='a',
            replacement_layer_record_id=replacement['id']), 'layer-graph-cycle')
    layers.apply(OWNER, key, dict(shot=shot(), kind='hide', target_layer_id='a'),
        'layer-graph-hide')
    graph, = layers.scene_graphs(OWNER, key, 'run-1', 'scene-1', 'v1')
    assert graph['layers'] == []
    assert graph['hidden_layer_ids'] == ['a', 'b']


def test_real_png_composition_and_hide(tmp_path):
    import io
    import shutil
    from video_workbench.production_animatic import ProductionAnimaticStore
    image = pytest.importorskip('PIL.Image')
    if not shutil.which('ffmpeg'):
        pytest.skip('ffmpeg unavailable')
    layers, project = setup(tmp_path)
    assets = ProductionAnimaticStore(layers.store)
    for index, color in enumerate([(255,0,0,255), (0,0,255,128)]):
        raw = io.BytesIO()
        image.new('RGBA', (256,256), color).save(raw, format='PNG')
        saved = assets.store_asset(OWNER, project['id'], 'image/png', raw.getvalue())
        body = request(layer_id=['red','blue'][index], order=index+1,
            dependencies=[dict(kind='resource', id=saved['sha256'])])
        body['layer']['coordinate_system']['viewport'] = dict(width=256, height=256)
        body['layer']['masks'] = []
        layers.create(OWNER, project['id'], body, 'png-preview-' + str(index))
    def pixel(**params):
        raw = layers.preview_frame(OWNER, project['id'], dict(shot=shot(), frame=1, **params))
        return image.open(io.BytesIO(raw)).getpixel((10,10))
    assert pixel(revision_id=None, layer_id='red') == (255,0,0,255)
    from video_workbench.production_compositor import render, decode
    clip = render(layers, OWNER, project['id'], dict(shot=shot(), revision_id=None,
        start_frame=0,end_frame=6,tracks={'blue':dict(keys=[[0,0,0,1,0,1],[5,256,0,1,0,1]])}))
    assert decode(clip, 0, None).getpixel((50,50))[2] > 105
    assert decode(clip, 5, None).getpixel((50,50))[2] < 10
    import json
    from hashlib import sha256
    from video_workbench.production_references import ProductionReferenceStore
    from video_workbench.production_shot_previews import ProductionShotPreviews
    references = ProductionReferenceStore(layers.store)
    ProductionShotPreviews(layers.store, None, None)
    checksum = sha256(clip).hexdigest()
    src = dict(project_id=project['id'], run_id='src', version_id='v2', segment_id='earlier',
        shot_id='shot-0', input_sha256='c'*64, approval=dict(status='approved',ref='preview'),
        source_range=dict(start_frame=0,end_frame=6,clock='shot'),
        mode_data=dict(clip_sha256=checksum,crop=None))
    ref = references.create(OWNER, project['id'], dict(mode='frame_replay',source=src,
        target=dict(project_id=project['id'], segment_id='later',shot_id='shot-2',
            target_range=src['source_range'],event_mapping=[dict(source_frame=0,target_frame=0)]),
        bounds=dict(source_frame_count=6,target_frame_count=6),
        authorization=dict(cross_project=False,grant_id=None)), 'reference-replay')
    with layers.store.transaction() as db:
        db.execute('CREATE TABLE production_runs (id TEXT,owner TEXT,project_id TEXT,document TEXT)')
        preview = dict(scene_id='s', version_id='v2',status='completed',
                       clip=dict(sha256=checksum,source_sha256='c'*64))
        db.execute('INSERT INTO production_shot_previews VALUES(?,?,?,?,?)',
            ('preview',OWNER,'src',json.dumps(preview),clip))
        db.execute('INSERT INTO production_runs VALUES(?,?,?,?)', ('src',OWNER,project['id'],'{}'))
    red, _, blue, _ = pixel(revision_id=None)
    assert 125 <= red <= 130 and 125 <= blue <= 130
    replay_layer = request(layer_id='memory', order=3,shot_id='shot-2',dependencies=[dict(kind='resource',id='replay:'+ref['id'])])
    replay_layer['layer']['coordinate_system']['viewport'] = dict(width=256,height=256)
    replay_layer['layer']['masks'] = []
    layers.create(OWNER,project['id'],replay_layer,'replay-memory')
    args = dict(shot=replay_layer['shot'],revision_id=None,start_frame=0,end_frame=6,solo='memory')
    with pytest.raises(ServiceError,match='production_reference_source_changed'):
        render(layers, OWNER, project['id'], args)
    with layers.store.transaction() as db:
        proof = dict(production_scope=dict(adopted=dict(s=dict(module_version_id='v2'))))
        db.execute('UPDATE production_runs SET document=?',(json.dumps(proof),))
    replayed = render(layers, OWNER, project['id'], args)
    assert decode(replayed, 0, None).getpixel((50,50))[2] > 100
    assert decode(replayed, 5, None).getpixel((50,50))[2] < 12
    red, _, blue, _ = pixel(revision_id=None, layer_id='blue')
    assert red == 0 and blue == 255
    hidden = layers.apply(OWNER, project['id'], dict(shot=shot(), kind='hide',
        target_layer_id='blue'), 'png-hide-blue')
    assert pixel(revision_id=hidden['id']) == (255,0,0,255)
    with pytest.raises(ServiceError, match='production_layer_revision_changed'):
        pixel(revision_id=None)


def test_cached_multi_engine_sequence(tmp_path):
    pytest.importorskip('playwright.sync_api')
    from video_workbench.production_layer_producers import produce
    from video_workbench.production_animatic import ProductionAnimaticStore
    from video_workbench.production_compositor import render, decode
    from video_workbench.python2d_renderer import example_recipe
    layers, project = setup(tmp_path)
    assets = ProductionAnimaticStore(layers.store)
    for order,engine in enumerate(['python2d','canvas','svg','three']):
        spec = (dict(engine=engine, recipe=example_recipe(256,256,4))
            if engine=='python2d' else dict(engine=engine,width=256,height=256,frame_count=4,
                shape='box',color='#4090ff'))
        receipt = produce(assets, OWNER,project['id'],spec)
        assert len(receipt['frames']) == 4 and not receipt['hit']
        assert produce(assets, OWNER,project['id'],spec)['hit']
        body = request(layer_id=engine,order=order,dependencies=[
            dict(kind='resource',id='prefab:'+receipt['cache_key'])])
        body['layer']['masks'] = []
        body['layer']['coordinate_system']['viewport'] = dict(width=256,height=256)
        layers.create(OWNER,project['id'],body,'multi-engine-'+engine)
    output=render(layers, OWNER,project['id'],dict(shot=shot(),revision_id=None,start_frame=0,end_frame=4))
    assert decode(output,0,None).tobytes()!=decode(output,3,None).tobytes()


def test_frozen_overlay_keeps_audio_and_exact_window(tmp_path):
    import hashlib,subprocess
    from video_workbench.production_overlays import apply_layers
    from video_workbench.production_compositor import decode
    layers, project = setup(tmp_path)
    store = layers.store
    def encode(args, path):
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i',*args,str(path)],check=True)
        return path.read_bytes()
    base = encode(['color=black:s=256x256:r=24:d=1','-f','lavfi','-i','sine=duration=1',
                   '-c:v','libx264','-c:a','aac'],tmp_path/'base.mp4')
    raw = encode(['color=red:s=128x128:r=24:d=0.25','-c:v','png'],tmp_path/'layer.mov')
    sha = hashlib.sha256(raw).hexdigest()
    with store.transaction() as db:
        db.execute('CREATE TABLE production_overlays (owner, project_id,sha256,data)')
        db.execute('INSERT INTO production_overlays VALUES (?,?,?,?)',(OWNER,project['id'],sha,raw))
    layer = dict(start_frame=6,end_frame=12,sha256=sha)
    result = apply_layers(store,OWNER,project['id'],base,[layer])
    path = tmp_path/'result.mp4'
    path.write_bytes(result)
    def audio(file):
        return subprocess.check_output(['ffmpeg','-v','error','-i',str(file),'-map','0:a','-c:a','copy','-f','adts','-'])
    assert audio(path)==audio(tmp_path/'base.mp4')
    assert [decode(result,i,None).getpixel((200,200))[0]>200 for i in [5,6,11,12]] == [False,True,True,False]
    with pytest.raises(ServiceError, match='production_overlay_changed'):
        apply_layers(store,'unrelated',project['id'],base,[layer])


def test_planned_animation_splits_and_renders(tmp_path):
    pytest.importorskip('playwright.sync_api')
    from video_workbench.production_layer_producers import create_program_layers
    from video_workbench.production_animatic import ProductionAnimaticStore
    from video_workbench.production_compositor import render,decode
    layers, project = setup(tmp_path)
    program=[dict(shape=shape,role=role,color='#da462b',keys=[[0,.1,.25,.12,0,1],[1,.6,.75,.25,180,1]])
        for shape,role in [('ring','effect'),('box','prop'),('ball','character')]]
    records=create_program_layers(layers,ProductionAnimaticStore(layers.store),OWNER,project['id'],shot(),program,4)
    assert [r['engine'] for r in records]==['svg','canvas','three']
    raw=render(layers,OWNER,project['id'],dict(shot=shot(),revision_id=None,start_frame=0,end_frame=4))
    assert decode(raw,0,None).tobytes()!=decode(raw,3,None).tobytes()


@pytest.mark.parametrize('engine,code', [
    ('canvas', 'ctx.fillRect(frame,0,4,4);'),
    ('svg', """return '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"><circle cx="'+frame+'" cy="20" r="4"/></svg>';"""),
    ('three', 'const m=new THREE.Mesh(new THREE.BoxGeometry(),new THREE.MeshNormalMaterial()); m.position.x=frame-32; scene.add(m);')
])
def test_code_frames(engine, code):
    from video_workbench.production_layer_producers import browser_frames
    spec=dict(width=64,height=64,frame_count=34,engine=engine,code=code)
    a,b=browser_frames(spec,32,34)
    assert a!=b


def test_worker_windows(tmp_path,monkeypatch):
    from video_workbench import production_layer_producers as prod
    from video_workbench.layer_runtime import worker_frames
    from PIL import Image
    from io import BytesIO
    windows=[]
    def fetch(url,spec,start,end):
        windows.append((start,end))
        folder=tmp_path/str(start)
        folder.mkdir()
        return worker_frames(spec,folder,(start,end))
    monkeypatch.setattr(prod,'_fetch',fetch)
    spec=dict(width=64,height=64,frame_count=49,engine='canvas',code='ctx.fillRect(frame,0,1,1);',
              shape='box',color='#000000')
    images=list(prod.remote_frames('local',spec,49))
    assert windows==[(0,24),(24,48),(48,49)]
    for frame in (0,23,24,32,47,48):
        assert Image.open(BytesIO(images[frame])).getbbox()==(frame,0,frame+1,1)
    with pytest.raises(ServiceError):
        list(prod.browser_frames(dict(spec,code='while(true){}'),0,1))


def test_plan_auto_overlay_and_repair(tmp_path):
    from video_workbench.production_layer_revision import prepare
    layers,project=setup(tmp_path)
    actors=[dict(role='prop',engine='canvas',code=f'ctx.fillRect({x},12,20,20);') for x in (15,80)]
    scene=dict(project_scene_id='scene-1',layer_program=actors)
    item=dict(scene_id='scene-1',module_sha256='a'*64)
    run=dict(id='run-1',items=[item],frozen=dict(joint_plan=dict(scene_adaptation=dict(scenes=[scene]))))
    row=dict(owner=OWNER,project_id=project['id'],index=0,version_id='v1')
    manifest=dict(shot_start_frame=12,shot_end_frame=16)
    base=item['overlay']=prepare(layers.store,run,row,manifest)
    a,b=base['reusable']
    repair=dict(base=base['sha256'],layer_id=a,keys=[[0,40,0,1,0,1]])
    new=prepare(layers.store,run,dict(row,layer_repair=repair),manifest)
    assert new['sha256']!=base['sha256']
    assert new['reusable'][b]==base['reusable'][b]
    assert new['reusable'][a]['cache_key']==base['reusable'][a]['cache_key']
    assert item['overlay']['reusable'][a]['track']=={}
    with pytest.raises(ServiceError):
        prepare(layers.store,run,dict(row,layer_repair=dict(repair,base='wrong')),manifest)
