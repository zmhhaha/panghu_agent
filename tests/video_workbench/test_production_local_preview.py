from copy import deepcopy
from hashlib import sha256
import json
import shutil
import subprocess
from types import SimpleNamespace

from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.production_local_preview import LocalPreviews, LocalRequest, window_for, register_routes
from video_workbench.production_shot_previews import ProductionShotPreviews
from video_workbench.production_overlays import apply_layers
from video_workbench.hyperframes_film_snapshot import decode_film_execution_snapshot
from test_film_creation_workflow import OWNER, env, completed_modules, render_request
from test_film_production_shot_preview import release_for


@pytest.fixture
def local(env, monkeypatch):
    monkeypatch.delenv('GPU_RENDER_DEVICE_ID', raising=False)
    modules = completed_modules(env)
    data = render_request(env, modules)
    run = dict(id=data['production_run_id'], project_id=env.project['id'], owner=OWNER, status='failed',
        film=env.film, film_sha256=digest(env.film), module_targets=data['module_targets'],
        production_scope={'authorized_indices':[0, 1]}, production_timeline_sha256='c'*64,
        items=[dict(scene_id=scene['scene_id'], module_version_id=module['version_id'])
               for module, scene in zip(modules, env.film['scenes'])])
    release = release_for(dict(runtime_fingerprint=env.creation.runtime, trusted_host_sha256=env.creation.hosts))
    calls = []
    raw = b'local-preview-fixture'
    def render(snapshot, **kwargs):
        calls.append((snapshot, kwargs))
        return dict(bytes=len(raw), sha256=sha256(raw).hexdigest()), raw
    film = SimpleNamespace(creation=env.creation, git_preview_release=release, check_git_preview_readiness=lambda: None,
                           render_git_preview=render)
    shots = ProductionShotPreviews(env.store, film, None)
    def read(db, run_id, owner):
        if (run_id,owner) != (run['id'],OWNER):
            raise ServiceError('not_found', 404)
        return run
    runs = SimpleNamespace(_read=read, _matches=lambda *a: True)
    service = LocalPreviews(runs, shots)
    body = LocalRequest(index=1, mode='cut', version_id=modules[1]['version_id'])
    args = (OWNER, run['id'])
    return SimpleNamespace(**locals())


def test_cut_retains_two_recordings_while_formal_run_stays_failed(local):
    p = local
    before = deepcopy(p.run)
    row = p.service.create(*p.args, p.body, 'request-key')
    assert row['frame_window'] == {'start_frame':0, 'end_frame':48}
    assert row['snapshot_sha256'] != row['parent_snapshot_sha256']
    assert row['versions'] == [m['version_id'] for m in p.modules]
    assert p.service.create(*p.args, p.body)['id'] == row['id']
    p.service.tick()
    snap, call = p.calls[0]
    assert call['operation_id'] == row['id'] and snap['frame_window'] == row['frame_window']
    files = decode_film_execution_snapshot(snap, expected_snapshot_sha256=row['snapshot_sha256'], **p.release)
    assert len(json.loads(files['project/manifest.json'])['narration_tracks']) == 2
    assert snap['production_timeline_sha256'] == p.run['production_timeline_sha256']
    assert p.service.get(*p.args, row['id'], video=True) == p.raw
    assert p.service.create(*p.args, p.body, 'request-key')['status'] == 'completed'
    with pytest.raises(ServiceError, match='production_shot_preview_not_found'):
        p.shots.get(*p.args, row['id'])
    assert p.run == before and len(p.calls) == 1


def test_range_ownership_and_version(local):
    p = local
    request = LocalRequest(index=1, version_id=p.body.version_id, mode='range', start_frame=26, end_frame=36)
    row = p.service.create(*p.args, request, 'local-preview-id')
    assert row['frame_window'] == dict(start_frame=26,end_frame=36)
    with pytest.raises(ServiceError, match='idempotency_conflict'):
        p.service.create(*p.args, p.body, 'local-preview-id')
    with pytest.raises(ServiceError, match='not_found'):
        p.service.cancel('other', p.run['id'], row['id'])
    with pytest.raises(ServiceError, match='version_changed'):
        p.service.create(*p.args, p.body.model_copy(update={'version_id':'old'}))
    p.run['production_scope']['authorized_indices'] = [0]
    with pytest.raises(ServiceError, match='not_authorized'):
        p.service.create(*p.args, p.body)
    assert p.service.cancel(*p.args, row['id'])['status'] == 'cancelled'
    p.service.tick()
    assert not p.calls


def test_recovery_reuses_id_and_waits_for_cancel_proof(local):
    p = local
    row = p.service.create(*p.args, p.body)
    seen = []
    def render(snapshot, **options):
        seen.append(options['operation_id'])
        if len(seen) == 1:
            raise ServiceError('unavailable', 503)
        assert options['stopping'].is_set()
        error = ServiceError('media_render_cancelled', 409)
        error.stop_proven = True
        raise error
    p.film.render_git_preview = render
    p.service.tick()
    assert p.service.get(*p.args, row['id'])['status'] == 'rendering'
    assert p.service.cancel(*p.args, row['id'])['status'] == 'cancelling'
    restarted = LocalPreviews(p.runs, p.shots)
    restarted.tick()
    assert restarted.get(*p.args, row['id'])['status'] == 'cancelled'
    assert seen == [row['id'],row['id']]


@pytest.mark.parametrize('a,b', [(0,500), (239,241), (300,480), (480,769), (500,500), (900,961)])
def test_window_must_touch_current_scene_and_use_at_most_288_frames(a,b):
    film = dict(scenes=[dict(start_seconds=i*10, end_seconds=(i+1)*10) for i in range(4)])
    with pytest.raises(ServiceError, match='window_invalid'):
        window_for(film, LocalRequest(index=2, version_id='v', mode='range', start_frame=a, end_frame=b))
    assert window_for(film,LocalRequest(index=2, version_id='v', mode='cut')) == dict(start_frame=408,end_frame=552)


def test_http_create_retrieve_and_play(local):
    p = local
    app = FastAPI()
    register_routes(app, p.service, identity=lambda: OWNER, mutation=lambda: OWNER,
                    media_response=lambda raw,*a: Response(raw, media_type='video/mp4'))
    url = '/api/v1/production-runs/' + p.run['id'] + '/local-previews'
    with TestClient(app) as client:
        assert client.post(url, json=dict(p.body.model_dump(),index=False)).status_code == 422
        row = client.post(url, json=p.body.model_dump()).json()
        assert client.get(url).json()['items'] == [row]
        p.service.tick()
        complete = client.get(url + '/' + row['id']).json()
        assert client.get(complete['video_url']).content == p.raw


def test_gpu_provenance_is_exclusive_to_local_preview(local, monkeypatch):
    p = local
    def route(row, snapshot):
        row['gpu_render'] = dict(request_id=row['id'])
    def gpu(row, snapshot, *, first, cancel, stopping, save):
        assert first and row['gpu_render']['request_id'] == row['id']
        row['gpu_provenance'] = dict(device_id='test-device')
        save()
        return dict(bytes=len(p.raw), sha256=sha256(p.raw).hexdigest()), p.raw
    monkeypatch.setattr('video_workbench.gpu_render_client.plan', route)
    monkeypatch.setattr('video_workbench.gpu_render_client.render', gpu)
    row = p.service.create(*p.args, p.body)
    p.service.tick()
    assert not p.calls
    with p.env.store.transaction() as db:
        assert p.service._row(db, *p.args, row['id'])['gpu_provenance'] == {'device_id':'test-device'}
        assert not db.execute('SELECT 1 FROM production_shot_previews').fetchone()


def test_local_capacity_and_cached_identity(local):
    p = local
    req = lambda a: LocalRequest(index=1,version_id=p.body.version_id,mode='range',start_frame=a,end_frame=41)
    rows = [p.service.create(*p.args, req(a)) for a in range(24,28)]
    assert p.service.create(*p.args, req(24))['id'] == rows[0]['id']
    with pytest.raises(ServiceError, match='queue_full'):
        p.service.create(*p.args, req(28))
    p.service.cancel(*p.args, rows[0]['id'])
    assert p.service.create(*p.args, req(28))['status'] == 'queued'


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='ffmpeg unavailable')
def test_window_starts_mid_overlay_at_correct_frame(tmp_path):
    from video_workbench.store import Store
    store = Store(tmp_path / 'local.db')
    def run(*args):
        return subprocess.check_output(['ffmpeg', '-v', 'error', '-nostdin', *args], cwd=tmp_path, timeout=20)
    run('-f','lavfi','-i','color=c=black:s=64x64:r=24:d=0.5','-c:v','libx264','base.mp4')
    run('-f','lavfi','-i','color=c=red:s=64x64:r=24:d=1',
        '-vf',"drawbox=color=blue:t=fill:enable='gte(n,12)'",'-c:v','qtrle','overlay.mov')
    mov = (tmp_path/'overlay.mov').read_bytes()
    sha = sha256(mov).hexdigest()
    with store.transaction() as db:
        db.execute('CREATE TABLE production_overlays(owner,project_id,sha256,data)')
        db.execute('INSERT INTO production_overlays VALUES(?,?,?,?)', ('owner','project',sha,mov))
    args = (store,'owner','project',(tmp_path/'base.mp4').read_bytes(),
            [dict(sha256=sha,start_frame=0,end_frame=24)],12)
    with pytest.raises(ServiceError,match='production_overlay_clock_changed'):
        apply_layers(*args)
    (tmp_path/'clip.mp4').write_bytes(apply_layers(*args,trim_started=True))
    raw = run('-i','clip.mp4','-frames:v','1','-f','rawvideo','-pix_fmt','rgb24','pipe:1')
    assert raw[2] > 210 and raw[0] < 20
