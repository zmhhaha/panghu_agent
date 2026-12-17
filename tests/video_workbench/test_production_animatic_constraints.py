"""Animatic beat-to-pose association, canvas constraints and background images."""
from copy import deepcopy
from pathlib import Path
import shutil

import pytest

from agent_service.contracts import ServiceError
from video_workbench.production_animatic import ProductionAnimaticStore
from video_workbench.production_animatic_render import pose_sequence, render_variant
from video_workbench.store import Store
from test_production_animatic_render import (OWNER, png_bytes, project_with_audio,
    wav_bytes)


def comparison(project, audio, pose_shas, background_sha, canvas):
    def beats(prefix, rows):
        return [dict(beat_id=f'{prefix}-{index + 1}', start_frame=start,
            end_frame=end, description=f'beat {index + 1}', pose_id=pose_id)
            for index, (start, end, pose_id) in enumerate(rows)]
    def variant(identifier, rows):
        return dict(id=identifier, key_poses=[
            dict(pose_id=f'pose-{index}', sha256=pose_shas[index],
                description=f'pose {index}') for index in range(len(pose_shas))],
            background=dict(simplified=True, description='paper', sha256=background_sha),
            beats=beats(identifier, rows))
    return dict(shot_id='shot-1', segment_id='segment-1',
        problem='show where the drop lands', risk_reasons=['attention'],
        audio=dict(audio_version_id=audio['id'], audio_sha256=audio['sha256'],
            audio_seconds=audio['duration_seconds']),
        frame_window=dict(start_frame=0, end_frame=48, clock='film'),
        content_sha256='b' * 64, budget_sha256='c' * 64, canvas=canvas,
        variants=[
            variant('A', [(0, 20, 'pose-0'), (24, 36, 'pose-1'),
                (40, 48, 'pose-2')]),
            variant('B', [(0, 16, 'pose-0'), (20, 36, 'pose-1'),
                (44, 48, 'pose-2')]),
        ])


def setup(tmp_path, *, renderer=None):
    store = Store(tmp_path / 'animatic-constraints.db')
    project, audio = project_with_audio(store)
    animatics = ProductionAnimaticStore(store, renderer=renderer)
    pose_shas = [animatics.store_asset(OWNER, project['id'], 'image/png',
        png_bytes(color))['sha256'] for color in ('red', 'green', 'blue')]
    background_sha = animatics.store_asset(OWNER, project['id'], 'image/png',
        png_bytes('white'))['sha256']
    canvas = dict(width=960, height=540, font_size_px=40)
    request = comparison(project, audio, pose_shas, background_sha, canvas)
    return store, project, audio, animatics, request, pose_shas, background_sha, canvas


def test_pose_sequence_uses_beat_pose_association():
    variant = dict(key_poses=[dict(pose_id=f'pose-{index}')
        for index in range(3)], beats=[
        dict(beat_id='A-1', start_frame=0, end_frame=20, description='', pose_id='pose-0'),
        dict(beat_id='A-2', start_frame=24, end_frame=36, description='', pose_id='pose-1'),
        dict(beat_id='A-3', start_frame=40, end_frame=48, description='', pose_id='pose-2'),
    ])
    assert pose_sequence(variant, dict(start_frame=0, end_frame=48)) == pytest.approx([
        ('pose-0', 1.0), ('pose-1', 16 / 24), ('pose-2', 8 / 24)])
    variant['beats'][0].pop('pose_id')
    with pytest.raises(ServiceError, match='production_animatic_pose_association_required'):
        pose_sequence(variant, dict(start_frame=0, end_frame=48))


def test_comparison_accepts_canvas_and_pose_association_in_selection(tmp_path):
    store, project, audio, animatics, request, _, _, canvas = setup(tmp_path)
    created = animatics.create(OWNER, project['id'], request, 'constraint-compare-1')
    assert created['canvas'] == canvas
    assert created['variants'][0]['beats'][0]['pose_id'] == 'pose-0'
    selection = animatics.select(OWNER, created['id'], dict(variant_id='A',
        selected_beats=['A-1', 'A-2'], acceptance_conditions=['show the drop first'],
        review_ref='review-1', review_kind='model'), 'constraint-select-1')
    assert selection['formal_source_eligible'] is False
    handoffs = animatics.selected_for_project(OWNER, project['id'])
    assert handoffs[0]['canvas'] == canvas
    assert handoffs[0]['selected_beat_details'][0]['pose_id'] == 'pose-0'
    bad = deepcopy(request)
    bad['canvas']['width'] = 961
    with pytest.raises(ServiceError, match='production_animatic_canvas_invalid'):
        animatics.create(OWNER, project['id'], bad, 'constraint-bad-canvas')
    bad = deepcopy(request)
    bad['variants'][0]['beats'][0].pop('pose_id')
    with pytest.raises(ServiceError, match='production_animatic_pose_association_incomplete'):
        animatics.create(OWNER, project['id'], bad, 'constraint-bad-association')
    bad = deepcopy(request)
    bad['variants'][0]['beats'][0]['pose_id'] = 'pose-9'
    with pytest.raises(ServiceError, match='production_animatic_beat_pose_missing'):
        animatics.create(OWNER, project['id'], bad, 'constraint-bad-pose')


def test_render_uses_pose_sequence_canvas_and_background(tmp_path):
    captured = []

    def renderer(image_paths, durations, audio_path, offset, duration, output_path,
                 **options):
        captured.append(dict(images=[Path(path).name for path in image_paths],
            durations=list(durations), options=dict(options),
            background_exists=Path(options['background_path']).is_file()))
        Path(output_path).write_bytes(b'fake-mp4')

    store, project, audio, animatics, request, pose_shas, background_sha, canvas = \
        setup(tmp_path, renderer=renderer)
    created = animatics.create(OWNER, project['id'], request, 'constraint-render-compare')
    batch = animatics.render(OWNER, project['id'], created['id'],
        'constraint-render-1')
    assert batch['canvas'] == canvas
    assert all(row['canvas'] == canvas for row in batch['variants'])
    assert all(row['background_sha256'] == background_sha
        for row in batch['variants'])
    assert len(captured) == 2
    assert captured[0]['images'] == [sha + '.png' for sha in pose_shas]
    assert captured[0]['durations'] == pytest.approx([1.0, 16 / 24, 8 / 24])
    assert captured[1]['durations'] == pytest.approx([20 / 24, 1.0, 4 / 24])
    assert captured[0]['options']['width'] == 960
    assert captured[0]['options']['height'] == 540
    assert captured[0]['background_exists'] is True


@pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='ffmpeg is required')
def test_real_renderer_accepts_a_background_image(tmp_path):
    poses = []
    for index, color in enumerate(('red', 'green')):
        path = tmp_path / f'pose-{index}.png'
        path.write_bytes(png_bytes(color))
        poses.append(path)
    background = tmp_path / 'background.png'
    background.write_bytes(png_bytes('white'))
    audio = tmp_path / 'audio.wav'
    audio.write_bytes(wav_bytes(1.0))
    output = tmp_path / 'animatic.mp4'
    render_variant(poses, [0.5, 0.5], audio, 0, 1.0, output, width=160, height=90,
        background_path=background)
    video = output.read_bytes()
    assert len(video) > 0 and b'ftyp' in video[:64]
