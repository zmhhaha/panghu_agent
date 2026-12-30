from hashlib import sha256
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError
from video_workbench import gpu_render_protocol as gpu
from video_workbench.film_render_adapter import validate_film_render_result
from video_workbench.gpu_render_device import _admitted_release
from video_workbench.hyperframes_film_export import repeat_matches


def fixture():
    h = 'a' * 64
    snap = dict(width=640, height=360, runtime_fingerprint={'schema': 'test'}, sha256=h,
        clock={'frame_count': 24}, bundle_sha256=h, film_sha256=h, project_manifest_sha256=h)
    data = bytes(4) + b'ftyp' + bytes(80)
    receipt = dict(clock=dict(fps=24, frame_count=24, sample_count=48000, sample_rate=48000),
        bundle_sha256=h, film_sha256=h, project_manifest_sha256=h, concatenated_scene_videos=False,
        capture_sha256=h, audio_mix_sha256=h, sha256=h, binaries={'node': h},
        media=dict(full_decode_passed=True, starts_at_zero=True, width=640, height=360,
                   bytes=len(data), sha256=sha256(data).hexdigest()))
    capture = dict(device=dict(gpu='ANGLE RTX 2070 SUPER Direct3D11', chromium='149.0.1', encoder='h264_nvenc'),
        gpu_stability=dict(schema='video.gpu-film-stability.v1', compared_frames=27,
            screenshots=54, full_dwell_ms=100, full_dwell_frames=6, next_paint_frames=21),
        storage={'frame_inventory_sha256': h})
    result = SimpleNamespace(receipt=receipt, capture=capture, data=data, audio_mix={'contains_narration': True})
    return snap, result


def test_valid_packet_is_bound_to_gpu_and_source_snapshot(monkeypatch):
    snap, result = fixture()
    packet = gpu.pack_result(snap, result, 5.0, 'gpu2070super')
    monkeypatch.setattr(gpu, '_probe', lambda *_: None)
    metadata, data = gpu.verify_result(snap, packet, 'gpu2070super')
    assert data == result.data
    with pytest.raises(ServiceError):
        validate_film_render_result(metadata, snap, runtime_fingerprint=snap['runtime_fingerprint'])
    for other, body, name in [
            (snap, packet, 'other'), (snap, packet[:-1], 'gpu2070super'),
            (snap, packet.replace(b'149.0.1', b'149.0.2'), 'gpu2070super'),
            (dict(snap, sha256='b' * 64), packet, 'gpu2070super')]:
        with pytest.raises(ServiceError):
            gpu.verify_result(other, body, name)


def test_reject_missing_dwell_and_invalid_media():
    snap, result = fixture()
    packet = gpu.pack_result(snap, result, 5, 'gpu2070super')
    with pytest.raises(ServiceError):
        gpu.verify_result(snap, packet, 'gpu2070super')
    result.capture['gpu_stability']['screenshots'] = 27
    with pytest.raises(ServiceError):
        gpu.pack_result(snap, result, 5, 'gpu2070super')


def test_confirmations_are_bounded_and_paired():
    snap, result = fixture()
    stats = result.capture['gpu_stability']
    stats.update(settle_screenshots=2, screenshots=56)
    gpu.pack_result(snap, result, 5, 'gpu2070super')
    for extra, total in [(2, 54), (1, 55), (-2, 52), (56, 110), (True, 55)]:
        stats.update(settle_screenshots=extra, screenshots=total)
        with pytest.raises(ServiceError):
            gpu.pack_result(snap, result, 5, 'gpu2070super')


def test_repeat_evidence_binds_both_images_and_limits():
    first, second = 'a' * 64, 'b' * 64
    proof = dict(reference_sha256=first, observed_sha256=second, changed_pixels=1, max_delta=2)
    row = dict(frame_sha256=second, repeat_difference=proof)
    assert repeat_matches(row, first, 40, 25)
    assert not repeat_matches(row, first, 39, 25)
    assert not repeat_matches(dict(frame_sha256=second), first, 40, 25)
    for bad in [dict(reference_sha256=second), dict(observed_sha256=first),
                dict(max_delta=3), dict(changed_pixels=True), dict(changed_pixels=0)]:
        assert not repeat_matches(dict(row, repeat_difference=proof | bad), first, 40, 25)


def test_source_admission_is_exact_and_unambiguous():
    film = dict(image='film', trusted_host_sha256={}, runtime_fingerprint={})
    preview = dict(film, image='preview')
    assert _admitted_release(film, film) == film
    assert _admitted_release([film, preview], preview) == preview
    for sources in [film, [], [preview, preview], [dict(preview, extra=1)]]:
        with pytest.raises(ServiceError):
            _admitted_release(sources, preview)
