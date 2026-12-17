"""Animatic rendering binds key-pose assets, the original recording and two variants."""
import base64
from io import BytesIO
import math
from pathlib import Path
import shutil
import wave

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from agent_service.contracts import ServiceError
from video_workbench.app import create_app
from video_workbench.production_animatic import ProductionAnimaticStore
from video_workbench.production_animatic_render import pose_durations, render_variant
from video_workbench.store import Store


OWNER = 'local-developer'


def wav_bytes(seconds=2.0, rate=8000):
    buffer = BytesIO()
    with wave.open(buffer, 'wb') as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(rate)
        frames = b''.join(int(16000 * math.sin(2 * math.pi * 440 * index / rate)
            ).to_bytes(2, 'little', signed=True) for index in range(int(rate * seconds)))
        stream.writeframes(frames)
    return buffer.getvalue()


def png_bytes(color):
    buffer = BytesIO()
    Image.new('RGB', (64, 36), color).save(buffer, format='PNG')
    return buffer.getvalue()


def project_with_audio(store):
    project = store.create_project(OWNER, dict(title='animatic', script='write'))
    project = store.save_scene(OWNER, project['id'], dict(title='scene', narration='Hello.',
        visual_description='show the drop', duration_seconds=2, format='html'))
    scene = project['scenes'][0]
    project = store.upload_audio(OWNER, scene['id'],
        dict(expected_revision=project['revision']), 'animatic-audio-1', wav_bytes(2))
    scene = project['scenes'][0]
    return project, scene['audio_versions'][-1]


def comparison_request(project, audio, pose_shas):
    def variant(identifier, beats):
        return dict(id=identifier, key_poses=[
            dict(pose_id=f'pose-{index}', sha256=pose_shas[index],
                description=f'pose {index}')
            for index in range(len(pose_shas))],
            background=dict(simplified=True, description='paper'),
            beats=beats)
    return dict(shot_id='shot-1', segment_id='segment-1', problem='show where the drop lands',
        risk_reasons=['attention'],
        audio=dict(audio_version_id=audio['id'], audio_sha256=audio['sha256'],
            audio_seconds=audio['duration_seconds']),
        frame_window=dict(start_frame=0, end_frame=48, clock='film'),
        content_sha256='b' * 64, budget_sha256='c' * 64,
        variants=[
            variant('A', [dict(beat_id='A-1', start_frame=0, end_frame=20,
                description='first'), dict(beat_id='A-2', start_frame=24, end_frame=48,
                description='second')]),
            variant('B', [dict(beat_id='B-1', start_frame=0, end_frame=16,
                description='first'), dict(beat_id='B-2', start_frame=20, end_frame=48,
                description='second')]),
        ])


def fake_renderer(image_paths, durations, audio_path, offset, duration, output_path,
                  **options):
    assert len(image_paths) == 3
    assert abs(sum(durations) - duration) < 1e-6
    assert Path(audio_path).is_file()
    Path(output_path).write_bytes(b'fake-mp4')


def test_pose_durations_use_beat_boundaries_and_cover_the_window():
    beats = [dict(beat_id='b1', start_frame=0, end_frame=10, description=''),
        dict(beat_id='b2', start_frame=10, end_frame=20, description=''),
        dict(beat_id='b3', start_frame=20, end_frame=30, description=''),
        dict(beat_id='b4', start_frame=30, end_frame=48, description='')]
    variant = dict(key_poses=[dict() for _ in range(3)], beats=beats)
    durations = pose_durations(variant, dict(start_frame=0, end_frame=48))
    assert durations == pytest.approx([10 / 24, 20 / 24, 18 / 24])
    equal = pose_durations(dict(key_poses=[dict() for _ in range(3)], beats=beats[:2]),
        dict(start_frame=0, end_frame=48))
    assert equal == pytest.approx([2 / 3, 2 / 3, 2 / 3])


def test_store_render_creates_both_variant_videos_and_remains_unreviewed(tmp_path):
    store = Store(tmp_path / 'render.db')
    project, audio = project_with_audio(store)
    animatics = ProductionAnimaticStore(store, renderer=fake_renderer)
    poses = [animatics.store_asset(OWNER, project['id'], 'image/png',
        png_bytes(color))['sha256'] for color in ('red', 'green', 'blue')]
    comparison = animatics.create(OWNER, project['id'],
        comparison_request(project, audio, poses), 'animatic-render-compare')
    batch = animatics.render(OWNER, project['id'], comparison['id'], 'animatic-render-1')
    assert batch['schema'] == 'video.production-animatic-render-batch.v1'
    assert [row['variant_id'] for row in batch['variants']] == ['A', 'B']
    assert all(row['formal_source_eligible'] is False for row in batch['variants'])
    assert all(row['bytes'] > 0 for row in batch['variants'])
    first = animatics.render_media(OWNER, batch['variants'][0]['render_id'])
    assert first['video'] == b'fake-mp4'
    assert first['document']['formal_source_eligible'] is False
    assert animatics.render(OWNER, project['id'], comparison['id'],
        'animatic-render-1') == batch
    assert animatics.get(OWNER, comparison['id'])['status'] == 'unreviewed'


@pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='ffmpeg is required')
def test_real_animatic_renderer_produces_a_playable_mp4(tmp_path):
    images = []
    for index, color in enumerate(('red', 'green')):
        path = tmp_path / f'pose-{index}.png'
        path.write_bytes(png_bytes(color))
        images.append(path)
    audio = tmp_path / 'audio.wav'
    audio.write_bytes(wav_bytes(1.0))
    output = tmp_path / 'animatic.mp4'
    render_variant(images, [0.5, 0.5], audio, 0, 1.0, output, width=160, height=90)
    video = output.read_bytes()
    assert len(video) > 0 and b'ftyp' in video[:64]


def test_animatic_render_routes_upload_assets_render_and_serve_media(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    app.state.production_animatic_store.renderer = fake_renderer
    project, audio = project_with_audio(app.state.store)
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        pose_shas = []
        for index, color in enumerate(('red', 'green', 'blue')):
            uploaded = client.post(f"/api/v1/projects/{project['id']}/animatic-assets",
                json=dict(mime_type='image/png',
                    data_base64=base64.b64encode(png_bytes(color)).decode('ascii')))
            assert uploaded.status_code == 201, uploaded.text
            pose_shas.append(uploaded.json()['sha256'])
        created = client.post(f"/api/v1/projects/{project['id']}/animatic-comparisons",
            json=comparison_request(project, audio, pose_shas),
            headers={'Idempotency-Key': 'animatic-http-render-compare'})
        assert created.status_code == 201, created.text
        comparison = created.json()
        rendered = client.post(
            f"/api/v1/projects/{project['id']}/animatic-comparisons/"
            f"{comparison['id']}/render", headers={'Idempotency-Key': 'animatic-http-render'})
        assert rendered.status_code == 200, rendered.text
        batch = rendered.json()
        media_url = batch['variants'][0]['media_url']
        media = client.get(media_url)
        assert media.status_code == 200 and media.content == b'fake-mp4'
        metadata = client.get(f"/api/v1/animatic-render-batches/{batch['id']}")
        assert metadata.status_code == 200 and metadata.json()['status'] == 'rendered'
