"""Attempt-local author previews. No network, live model, or production job."""
import base64
import hashlib
import json
from pathlib import Path
import tarfile
import threading
import time
from types import SimpleNamespace

import pytest

from agent_service import film_preview as broker, film_preview_renderer as renderer
from agent_service.build_image import SERVICE, context_archive
from agent_service.contracts import ServiceError, canonical_bytes
from agent_service.domain_runtime import DomainExecutionProfile
from agent_service.profiles import video_animation_film_module_mixed as film
from agent_service.runtime.adapter import PiRuntime
from agent_service.skill_tools import FILM_PREVIEW_ENVIRONMENT_NAME, FILM_PREVIEW_TOOLS
from test_mixed_rendering_contracts import module_document, raw_result


def profile():
    policy = SimpleNamespace(name=film.PROFILE, revision='2', execution_binding=SimpleNamespace(
        tool_environment_name=FILM_PREVIEW_ENVIRONMENT_NAME, bundle_revision=film.BUNDLE_REVISION))
    return DomainExecutionProfile(policy, film.BUNDLE_REVISION)


def write(folder, draft):
    raw = canonical_bytes(draft)
    (folder / 'output.json').write_bytes(raw)
    return dict(output_sha256=hashlib.sha256(raw).hexdigest(), frames=[2, 4, 6])


def event(request, response):
    return dict(type='tool_execution_end', toolName='inspect_frames', isError=False,
                result=dict(details=request, content=[dict(type='image', mimeType='image/jpeg', data=image)
                    for image in response['images']]))


@pytest.fixture
def session(tmp_path, monkeypatch):
    actor = profile()
    context = module_document('canvas')
    preview = broker.FilmPreview(tmp_path, context, actor, time.time()+60)
    actor._film_preview = preview
    draft = raw_result(context, 'canvas', ['canvas'])
    def fake(payload):
        req = json.loads(payload)
        assert req['start_frame'] == 0 and req['end_frame'] == 24
        return dict(images=[base64.b64encode(b'\xff\xd8\xff'+bytes([frame])+b'\xff\xd9').decode()
                            for frame in req['frames']])
    monkeypatch.setattr(preview, '_render', fake)
    return actor, preview, draft


def test_render_failure_explains_only_same_final_draft(session, tmp_path, monkeypatch):
    actor, preview, draft = session
    original = preview._render
    request = write(tmp_path, draft)
    monkeypatch.setattr(preview, '_render', lambda _: {'error': 'preview_mount_failed'})
    assert preview.request(request)['error'] == 'preview_mount_failed'
    with pytest.raises(ServiceError, match='final_draft_unseen') as failure:
        preview.verify_final()
    assert failure.value.details == {'preview_error': 'preview_mount_failed'}
    write(tmp_path, dict(draft, strategy={'description': 'new', 'tradeoffs': 'new'}))
    with pytest.raises(ServiceError, match='final_draft_unseen') as changed:
        preview.verify_final()
    assert not getattr(changed.value, 'details', None)
    assert write(tmp_path, draft) == request
    monkeypatch.setattr(preview, '_render', original)
    actor.observe_native_tool_event(event(request, preview.request(request)))
    assert not preview.render_errors
    preview.verify_final()


def test_admission_and_final_version_are_bound_to_host_returned_images(session, tmp_path):
    actor, preview, draft = session
    assert set(actor.allowed_tools) == set(FILM_PREVIEW_TOOLS) | {'read_inputs','skill_search','skill_read','write'}
    request = write(tmp_path, draft)
    result = preview.request(request)
    assert result['remaining'] == 3
    with pytest.raises(ServiceError, match='final_draft_unseen'):
        preview.verify_final()
    with pytest.raises(ServiceError, match='receipt_mismatch'):
        preview.observe(event(request, dict(images=result['images'][::-1])))
    actor.observe_native_tool_event(event(request, result))
    assert len(actor.film_preview_receipts) == 1
    preview.verify_final()
    with pytest.raises(ServiceError, match='receipt_mismatch'):
        preview.observe(event(request, result))
    write(tmp_path, dict(draft, strategy=dict(description='changed')))
    with pytest.raises(ServiceError, match='final_draft_unseen'):
        actor.collect_tool_evidence('unseen')
    assert preview.request(request)['error'] == 'preview_file_changed'
    write(tmp_path, draft)
    preview.verify_final()


@pytest.mark.parametrize('frames', [[], [-1], [24], [True], [1,1], [4,2], list(range(7))])
def test_host_rejects_unscoped_frames_and_extra_arguments(session, tmp_path, frames):
    _, preview, draft = session
    request = write(tmp_path, draft)
    for invalid in (dict(request, path='other'), dict(request, frames=frames)):
        assert preview.request(invalid)['error'] == 'preview_invalid_request'
    draft['module']['scene_id'] = 'other'
    assert preview.request(write(tmp_path, draft))['error'] == 'preview_invalid_draft'
    assert preview.remaining == 4


def test_failed_render_is_charged_and_cannot_waive_final_preview(session, tmp_path, monkeypatch):
    _, preview, draft = session
    request = write(tmp_path, draft)
    monkeypatch.setattr(preview, '_render', lambda _: dict(error='preview_timeout'))
    for _ in range(4):
        assert preview.request(request)['error'] == 'preview_timeout'
    assert preview.request(request)['error'] == 'preview_budget_exhausted'
    with pytest.raises(ServiceError, match='final_draft_unseen'):
        preview.verify_final()


def test_only_declared_host_only_assets_can_defer_to_formal_review(session, tmp_path, monkeypatch):
    _, preview, draft = session
    monkeypatch.setattr(preview, '_render', lambda _: dict(error='preview_asset_unavailable'))
    assert preview.request(write(tmp_path,draft))['error'] == 'preview_renderer_unavailable'
    with pytest.raises(ServiceError, match='final_draft_unseen'):
        preview.verify_final()
    asset = 'assets/frame-00001.png'
    preview.context['assets'][asset] = 'a'*64
    draft['module']['assets'] = [asset]
    assert preview.request(write(tmp_path,draft))['error'] == 'preview_asset_unavailable'
    preview.verify_final()
    assert not preview.profile.film_preview_receipts
    draft['module']['files'][draft['module']['entry']] += '\n'
    write(tmp_path, draft)
    with pytest.raises(ServiceError, match='final_draft_unseen'):
        preview.verify_final()


def test_cancel_closes_preview_admission_even_on_pi_error(session, tmp_path):
    actor, preview, draft = session
    def cancelled(*args):
        raise RuntimeError('stop')
    runtime = SimpleNamespace(_lock=threading.Lock(), _execute=cancelled, profile=actor)
    with pytest.raises(RuntimeError, match='stop'):
        PiRuntime.execute(runtime, {}, tmp_path, None, threading.Event())
    assert preview.closed.is_set() and not runtime._lock.locked()
    assert preview.request(write(tmp_path, draft))['error'] == 'preview_timeout'


def test_preview_in_worker_archive_is_self_contained(tmp_path):
    archive = tmp_path / 'pi.tar'
    context_archive(SERVICE, 'pi', archive)
    with tarfile.open(archive) as packed:
        for file in ('film_preview.py', 'film_preview_renderer.py', 'film_preview_extension.mjs'):
            assert packed.extractfile('agent_service/'+file).read() == (SERVICE / file).read_bytes()
        for path in [*renderer.LIBRARIES.values(), renderer.ASSETS / 'hyperframes_film_realm_guard.mjs']:
            name = path.relative_to(renderer.ASSETS).as_posix()
            assert packed.extractfile('agent_service/film_preview_assets/'+name).read() == path.read_bytes()
        assert not any(name.startswith('video_workbench/') for name in packed.getnames())


def test_scene_drafts_produce_distinct_actual_frames_then_restore(session, tmp_path, monkeypatch):
    pytest.importorskip('playwright.sync_api')
    actor, preview, draft = session
    monkeypatch.setattr(preview, '_render', renderer.render)
    source = """let ctx;
    export function mount(root) {
      const c = document.createElement('canvas'); c.width=1280; c.height=720;
      root.appendChild(c); ctx=c.getContext('2d');
    }
    export function renderAt(f) {
      ctx.fillStyle='COLOR'; ctx.fillRect(f.local_frame * 10, 0, 360, 360);
    }
    export function dispose() {}"""
    for color in ('red', 'blue'):
        draft['module']['files'][draft['module']['entry']] = source.replace('COLOR', color)
        request = write(tmp_path, draft)
        response = preview.request(request)
        if response.get('error') == 'preview_renderer_unavailable':
            pytest.skip('Playwright Chromium is not installed')
        actor.observe_native_tool_event(event(request, response))
        preview.verify_final()
    first, second = actor.film_preview_receipts
    assert first['frames'] == second['frames'] and set(first['image_sha256s']).isdisjoint(second['image_sha256s'])
    draft['module']['files'][draft['module']['entry']] = source.replace('COLOR', 'red')
    assert write(tmp_path, draft)['output_sha256'] == first['output_sha256']
    preview.verify_final()
