"""Exercise storage, adoption, module contracts and whole-film assembly without a live GPU."""
import base64
from copy import deepcopy
from io import BytesIO
import json
import tarfile
from types import SimpleNamespace

from PIL import Image
import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.generated_image_store import GeneratedImageStore, asset_path, inspect_png
from video_workbench.production_run_store import ProductionRunStore
import test_film_creation_workflow as film
from test_film_creation_workflow import env, OWNER, module_request, render_request
from test_generated_image_stage import Batch, _png


def frozen_image(env, *, depth=None):
    raw = _png('orange')
    info = env.creation.images.put(OWNER, env.project['id'], raw)
    scene = env.film['scenes'][0]['scene_id']
    candidate = dict(node_id='A', png=info, objective='Identify the orange field.',
        placements=[dict(placement_id='place-' + str(i), scene_id=scene, shot_id='shot-' + str(i),
                         segment_id='seg', start_frame=12 * i, frame_count=12, fit='cover',
                         asset_version_id='a' * 64, clock_sha256='c' * 64) for i in range(2)])
    manifest = dict(project_id=env.project['id'], run_id='test-run', film_sha256=digest(env.film),
        images=[dict(candidate=candidate, review=dict(passed=True, seen_sha256=info['sha256'],
            candidate_sha256=digest(candidate)))])
    if depth is not None:
        aux = env.creation.images.put(OWNER, env.project['id'], depth)
        candidate.update(postprocess=['upscale', 'depth'], depth_png=aux)
        manifest['images'][0]['review'].update(candidate_sha256=digest(candidate), depth_sha256=aux['sha256'])
    run = dict(id='test-run', owner=OWNER, project_id=env.project['id'], film=deepcopy(env.film),
               image_manifest=manifest, image_manifest_sha256=digest(manifest))
    ref = dict(kind='image', manifest_sha256=digest(manifest))
    return run, ref, asset_path(info['sha256']), raw


def depth_png():
    data = BytesIO()
    Image.linear_gradient('L').save(data, 'PNG')
    return data.getvalue()


@pytest.mark.parametrize('with_depth', [False, True])
def test_offline_png_requires_approval_and_only_reaches_the_selected_scene(env, monkeypatch, with_depth):
    depth = depth_png() if with_depth else None
    run, ref, path, raw = frozen_image(env, depth=depth)
    request = dict(module_request(env), resource_references=[ref])
    def start():
        return env.workflow.start_module(OWNER, env.project['id'], env.film['scenes'][0]['scene_id'],
                                         request, 'image-module-01')
    with pytest.raises(ServiceError, match='generated_image_not_adopted'):
        start()
    with env.store.transaction() as db:
        env.creation.images.adopt(db, run, digest(run['image_manifest']), OWNER)
    original = film.raw_result
    def declare(document):
        result = original(document)
        if document['film_context']['current_scene_index'] == 0:
            result['module']['assets'] = [name for name in document['assets'] if name.startswith('assets/generated/')]
        return result
    monkeypatch.setattr(film, 'raw_result', declare)
    first = start()
    env.workflow.tick()
    first = env.workflow.get_module(OWNER, first['id'])
    assert first['status'] == 'completed', first
    core = env.gateway.documents[first['id']]
    assert core['assets'][path] == inspect_png(raw)['sha256']
    assert all(name in core['scene']['instruction'] for name in ('place-0', 'place-1', path, 'image.decode()'))
    if with_depth:
        sha = inspect_png(depth)['sha256']
        aux = asset_path(sha)
        assert core['assets'][aux] == sha
        instruction = core['scene']['instruction']
        assert all(word in instruction for word in
                   (aux, 'Never display the depth map', 'normalized UV', 'parallax', 'Brighter means nearer',
                    'getImageData on a regular 2D canvas', 'WebGL2 texture', 'SVG feImage',
                    'feDisplacementMap without creating a canvas', 'Never use OffscreenCanvas'))
        assert ("For both images set image.crossOrigin = 'anonymous' before assigning "
                "image.src = '/project/' + path, then await image.decode()" in instruction)
        assert not env.creation.images.is_adopted(OWNER, run['project_id'], sha)
    else:
        assert 'depth map' not in core['scene']['instruction']
        assert 'For both images set image.crossOrigin' not in core['scene']['instruction']
    second = film.start_module(env, 1, first['version_id'])
    env.workflow.tick()
    second = env.workflow.get_module(OWNER, second['id'])
    assert second['status'] == 'completed', second
    assert 'read-only continuity' in env.gateway.documents[second['id']]['scene']['instruction']
    assert path not in env.workflow.module_package(OWNER, second['version_id'])['result']['module']['assets']
    if with_depth:
        assert aux not in env.workflow.module_package(OWNER, second['version_id'])['result']['module']['assets']
    with env.store.transaction() as db:
        assert env.creation._assets_for_operations(db, OWNER, [first['id'], second['id']])[path] == raw
    render = env.workflow.start_render(OWNER, env.project['id'], render_request(env, [first, second]),
                                       'image-whole-render')
    env.workflow.tick()
    assert env.workflow.get_render(OWNER, render['id'])['status'] == 'completed'
    archive = base64.b64decode(env.renderer.calls[0][0]['archive_base64'])
    with tarfile.open(fileobj=BytesIO(archive), mode='r:gz') as files:
        assert files.extractfile('project/' + path).read() == raw
        if with_depth:
            assert files.extractfile('project/' + aux).read() == depth
    with env.store.transaction() as db:
        db.execute('UPDATE generated_image_files SET data=?', (b'broken',))
    with env.store.transaction() as db, pytest.raises(ServiceError, match='generated_image_file_changed'):
        env.creation._assets_for_operations(db, OWNER, [first['id']])


def test_unreviewed_depth_cannot_be_adopted(env):
    run, _, _, _ = frozen_image(env, depth=depth_png())
    manifest = run['image_manifest']
    manifest['images'][0]['review']['depth_sha256'] = '0' * 64
    run['image_manifest_sha256'] = digest(manifest)
    with env.store.transaction() as db, pytest.raises(ServiceError, match='generated_image_manifest_changed'):
        env.creation.images.adopt(db, run, digest(manifest), OWNER)
    assert 'adopted_image_manifest_sha256' not in run


def test_required_png_must_be_declared_by_module(env):
    run, ref, _, _ = frozen_image(env)
    with env.store.transaction() as db:
        env.creation.images.adopt(db, run, run['image_manifest_sha256'], OWNER)
    op = env.workflow.start_module(OWNER, env.project['id'], env.film['scenes'][0]['scene_id'],
        dict(module_request(env), resource_references=[ref]), 'png-missing-declaration')
    env.workflow.tick()
    result = env.workflow.get_module(OWNER, op['id'])
    assert result['status'] == 'failed' and result['error'] == 'film_resource_not_declared_by_module'


def test_image_store_reopens_isolates_and_refuses_corruption(env):
    run, ref, path, raw = frozen_image(env)
    images = GeneratedImageStore(env.store)
    sha = inspect_png(raw)['sha256']
    assert images.put(OWNER, run['project_id'], raw) == inspect_png(raw)
    assert images.read(OWNER, run['project_id'], sha) == raw
    with pytest.raises(ServiceError):
        images.read('stranger', run['project_id'], sha)
    with pytest.raises(ServiceError):
        images.read(OWNER, env.store.create_project(OWNER, {})['id'], sha)
    with pytest.raises(ValueError):
        images.read(OWNER, run['project_id'], '../' + path)
    oversized = BytesIO()
    Image.new('RGB', (1537, 1)).save(oversized, 'PNG')
    animation = BytesIO()
    Image.new('RGB', (64, 64), 'red').save(animation, 'PNG', save_all=True,
        append_images=[Image.new('RGB', (64, 64), 'blue')])
    for invalid in (b'', raw[:-1], raw + b'extra', raw[:51] + b'X' + raw[52:],
                    oversized.getvalue(), animation.getvalue(), bytes(6 * 1024 * 1024 + 1)):
        with pytest.raises(ValueError):
            images.put(OWNER, run['project_id'], invalid)


def journal(batch, run):
    runs = ProductionRunStore(batch.business, None, None, None, resource_stage=batch.stage,
        film_creation=SimpleNamespace(images=batch.images))
    runs._matches = lambda *args: True
    run.update(status='running', phase='resources', cancel_requested=False, draining=False,
        workflow_mode='manual', workflow_stages=['assets', 'shots'], workflow_approved=[],
        film_creation_configuration=dict(max_seconds=60))
    for scene in run['frozen']['scenes']:
        scene['duration_seconds'] = 1
    with batch.business.transaction() as db:
        db.execute('INSERT INTO production_runs VALUES(?,?,?,?,?,?)',
            (run['id'], run['owner'], run['project_id'], 'test', 'sha', json.dumps(run)))
    return runs


def test_depth_preview_is_bound_to_this_run_and_project(tmp_path):
    batch = Batch(tmp_path)
    run = batch.start('manual')
    run['prepared_resource_references'] = batch.stage.module_references(run, batch.finish(run))
    item = run['image_manifest']['images'][0]
    raw = BytesIO()
    Image.new('L', (512, 512), 128).save(raw, format='PNG')
    depth = batch.images.put('owner', batch.project, raw.getvalue())
    item['candidate'].update(postprocess=['depth'], depth_png=depth)
    item['review']['candidate_sha256'] = digest(item['candidate'])
    run['image_manifest_sha256'] = digest(run['image_manifest'])
    runs = journal(batch, run)
    assert runs.image_bytes('owner', 'manual', depth['sha256']) == raw.getvalue()
    with pytest.raises(ServiceError):
        runs.image_bytes('stranger', 'manual', depth['sha256'])
    for mutation in ('foreign', 'stale', 'cancelled', 'unlisted'):
        changed = deepcopy(run)
        if mutation == 'foreign':
            changed['image_manifest']['run_id'] = 'another-run'
        elif mutation == 'cancelled':
            changed['cancel_requested'] = True
        elif mutation == 'unlisted':
            changed['image_manifest']['images'][0]['candidate'].pop('depth_png')
        changed['image_manifest_sha256'] = '0' * 64 if mutation == 'stale' else digest(changed['image_manifest'])
        with batch.business.transaction() as db:
            db.execute('UPDATE production_runs SET document=? WHERE id=?', (json.dumps(changed), 'manual'))
        with pytest.raises(ServiceError, match='not_found'):
            runs.image_bytes('owner', 'manual', depth['sha256'])


def test_manual_checkpoint_rejects_stale_approval_and_unrelated_image(tmp_path):
    batch = Batch(tmp_path)
    run = batch.start('manual')
    run['prepared_resource_references'] = batch.stage.module_references(run, batch.finish(run))
    run['workflow_checkpoint'] = 'assets'
    runs = journal(batch, run)
    sha = run['image_manifest']['images'][0]['candidate']['png']['sha256']
    assert runs.image_bytes('owner', 'manual', sha) == batch.pixels['A']
    with pytest.raises(ServiceError):
        runs.image_bytes('owner', 'manual', '0' * 64)
    with pytest.raises(ServiceError):
        runs.image_bytes('stranger', 'manual', sha)
    def approve(value):
        return runs.approve_checkpoint('owner', 'manual', 'assets', image_manifest_sha256=value)
    for invalid in (None, '0' * 64):
        with pytest.raises(ServiceError, match='generated_image_manifest_changed'):
            approve(invalid)
    assert not batch.images.is_adopted('owner', batch.project, sha)
    first = approve(run['image_manifest_sha256'])
    assert first == approve(run['image_manifest_sha256'])
    assert batch.images.is_adopted('owner', batch.project, sha)
    with pytest.raises(ServiceError, match='generated_image_manifest_changed'):
        approve('1' * 64)


def test_retry_checkpoint_resumes_failed_image_and_preserves_prior_result(tmp_path):
    batch = Batch(tmp_path)
    batch.fail_b = True
    run = batch.start('resume')
    runs = journal(batch, run)
    runs._freeze_film = lambda run: None
    runs._audio_ready = lambda run: True
    for _ in range(10):
        runs._step_film(run, {}, admit=True)
        if run.get('image_pause'):
            break
    assert run['image_pause']['node_id'] == 'B' and run['status'] == 'running'
    with pytest.raises(ServiceError, match='generated_image_retry_unavailable'):
        runs.retry_image('owner', 'resume', '0' * 64)
    batch.fail_b = False
    batch.stage.ledger.clock = lambda: 86400
    for _ in range(2):
        assert 'image_pause' not in runs.retry_image('owner', 'resume', run['image_pause']['sha256'])
    assert batch.stage.ledger.get('owner', 'resume')['deadline_at'] == 86500
    with batch.business.transaction() as db:
        resumed = runs._read(db, 'resume')
    for _ in range(12):
        runs._step_film(resumed, {}, admit=True)
        if resumed.get('workflow_checkpoint'):
            break
    assert resumed['workflow_checkpoint'] == 'assets'
    assert batch.calls == ['A', 'B', 'B', 'C']
