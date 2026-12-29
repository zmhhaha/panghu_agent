"""Offline PNG acceptance with the unmodified formal preview and film renderer.

Set VIDEO_PNG_NODE_MODULES to the directory containing hyperframes (0.8.149)
and playwright-core (1.61.1), and VIDEO_PNG_CHROMIUM to a Chrome executable.
Optional VIDEO_PNG_VOICE_WAV supplies a 1.5s mono 24kHz 16-bit PCM count-in.
Optional VIDEO_PNG_REPORT_DIR selects a new directory for MP4s and evidence.
Run with python -m pytest -q tests/video_workbench/test_generated_png_render.py.

Author/stop and release identities are synthetic fixtures. The browser, bundle
verification, FFmpeg export and frame decoding are real in the opt-in test.
"""
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw

from agent_service.contracts import ServiceError, digest
from video_workbench.generated_image_store import asset_path, inspect_png
from video_workbench.film_production_assembly import assemble_film_production, assemble_film_shot_preview
from video_workbench.hyperframes_film_browser import HOST_NAMES
from video_workbench.hyperframes_film_export import export_film_browser_bundle
from video_workbench.hyperframes_film_snapshot import decode_film_execution_snapshot, sha
import test_creative_film_module_contract as author
from test_film_production_shot_preview import release_for


BG = (24, 36, 56)
RED = (230, 60, 44)
GREEN = (36, 200, 112)
CENTERS = [(240, 240, 240), (52, 192, 230), (252, 208, 62)]
FRAMES = 12


def _marker(color):
    picture = Image.new('RGBA', (512, 256))
    draw = ImageDraw.Draw(picture)
    for index, center in enumerate(CENTERS):
        x = 80 + 176 * index
        draw.ellipse((x - 68, 60, x + 68, 196), fill=color)
        draw.rectangle((x - 20, 108, x + 20, 148), fill=center)
    stream = io.BytesIO()
    picture.save(stream, format='PNG')
    raw = stream.getvalue()
    return asset_path(inspect_png(raw)['sha256']), raw


def _source(placements, defect):
    # Even the negative controls fetch, decode and declare the correct PNG.
    # The source rectangle differs on each use within one scene module.
    return """
let stage;
const placements = %s;
const defect = %s;
export async function mount(root) {
  stage = document.createElement('div');
  stage.style.cssText = 'position:absolute;inset:0;background:#182438';
  root.append(stage);
  for (const [i, use] of placements.entries()) {
    const crop = document.createElement('div');
    crop.style.cssText = 'position:absolute;top:280px;width:160px;height:160px;overflow:hidden';
    crop.style.left = (240 + 320*i) + 'px';
    const image = new Image();
    image.src = '/project/' + use.path;
    await image.decode();
    image.style.cssText = 'position:absolute;top:-48px;max-width:none';
    image.style.left = (-176*i) + 'px';
    if (i !== 1 || defect !== 'omitted') crop.append(image);
    if (i === 1 && defect === 'occluded') {
      const cover = document.createElement('div');
      cover.style.cssText = 'position:absolute;inset:0;background:#182438';
      crop.append(cover);
    }
    use.crop = crop;
    stage.append(crop);
  }
}
export async function renderAt(frame) {
  for (const [i, use] of placements.entries()) {
    const local = frame.global_frame - use.start_frame;
    const wrongTime = i === 1 && defect === 'wrong_time';
    use.crop.hidden = wrongTime ? !(local >= -2 && local < 0) : !(local >= 0 && local < 8);
  }
  // Let Chrome commit the newly visible crop before the host's idle-frame
  // check. Neither paint callback changes state or advances the timeline.
  await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
}
export function dispose() { stage.remove(); }
""" % (json.dumps(placements), json.dumps(defect))


def _fixture(tmp_path, last_color, defect='none'):
    film, _ = author.recordings_and_film()
    film.update(schema=author.C.FILM_CLOCK_SCHEMA, total_seconds=1.5, script='', scenes=film['scenes'][:1])
    row = film['scenes'][0]
    row.update(narration='', clock_source='silent', audio_version_id=None, audio_sha256=None,
               audio_seconds=0, end_seconds=1.5, trailing_silence_seconds=1.5)
    task = author.core()
    task['scene'].update(narration='', beats=None, alignment=None, audio_sha256=None)
    recordings = []
    if os.environ.get('VIDEO_PNG_VOICE_WAV'):
        data = Path(os.environ['VIDEO_PNG_VOICE_WAV']).read_bytes()
        text = '一，二，三。'
        row.update(narration=text, clock_source='recording', audio_version_id='count-in',
                   audio_sha256=sha(data), audio_seconds=1.5, trailing_silence_seconds=0)
        film['script'] = text
        beats = author.make_beats(text)
        task['scene'].update(narration=text, beats=beats, audio_sha256=sha(data),
                             alignment=author.estimated_alignment(beats, sha(data), 1.5))
        recordings.append(dict(scene_id=row['scene_id'], audio_version_id='count-in',
                               data=data, sha256=sha(data), spoken_text=text))
    task['constraints']['duration_seconds'] = 1.5
    task['film_context'].update(schema=author.C.EXPLICIT_CONTEXT_SCHEMA, film=film, film_sha256=digest(film))
    red, last = _marker(RED), _marker(last_color)
    assets = dict([red, last])
    task['assets'] = {name: sha(raw) for name, raw in assets.items()}
    placements = [dict(placement_id=f'placement-{i}', path=pair[0], start_frame=i * FRAMES + 2)
                  for i, pair in enumerate((red, red, last))]
    # Substitute only the fixture author's task. No renderer or validation patches.
    with patch.object(author, 'core', return_value=task):
        staged = author.stage(tmp_path)
    result = author.raw_result(staged[1])
    module = result['module']
    module['assets'] = list(assets)
    module['files'][module['entry']] = _source(placements, defect)
    package = author.collected(staged, result)[2]
    root = Path(__file__).resolve().parents[2] / 'video_workbench/motion_renderer'
    hosts = {name: (root / name).read_bytes() for name in HOST_NAMES}
    return dict(packages=[package], film=film, film_sha256=digest(film), recordings=recordings, assets=assets,
                runtime_fingerprint=deepcopy(author.RUNTIME), module_targets=[task['target']], host_files=hosts,
                runtime_identity=task['constraints']['runtime_identity'],
                trusted_host_sha256={name: sha(raw) for name, raw in hosts.items()},
                image='registry.internal/video-motion-renderer:latest@' + author.RUNTIME['image_digest'],
                project_revision=2, production_run_id='png-reuse')


def test_generated_png_freezes_once_and_rejects_changed_bytes(tmp_path):
    original = _fixture(tmp_path / 'original', RED)
    replacement = _fixture(tmp_path / 'replacement', GREEN)
    baseline = assemble_film_production(**original)
    final = assemble_film_production(**replacement)
    preview = assemble_film_shot_preview(**original, preview_release=release_for(original))
    red, green = _marker(RED)[0], _marker(GREEN)[0]
    assert set(preview['manifest']['project_asset_sha256']) == {red}
    assert set(baseline['manifest']['project_asset_sha256']) == {red}
    assert set(final['manifest']['project_asset_sha256']) == {red, green}
    assert baseline['snapshot']['recording_sha256'] == final['snapshot']['recording_sha256']
    replacement['assets'][green] = replacement['assets'][red]
    with pytest.raises(ServiceError, match='film_production_asset_binding_mismatch'):
        assemble_film_production(**replacement)


def _export(snapshot, release, work):
    files = decode_film_execution_snapshot(snapshot, expected_snapshot_sha256=snapshot['sha256'], **release)
    modules = Path(os.environ['VIDEO_PNG_NODE_MODULES']).resolve(strict=True)
    try:
        result = export_film_browser_bundle(files, expected_bundle_sha256=snapshot['bundle_sha256'],
            scratch_dir=work.resolve(), frame_window=snapshot.get('frame_window'),
            playwright_module=(modules / 'playwright-core/index.mjs').as_uri(),
            chromium_path=os.environ['VIDEO_PNG_CHROMIUM'],
            hyperframes_dist=str(modules / 'hyperframes/dist'))
    except ServiceError as exc:
        if hasattr(exc, 'process_diagnostic'):
            pytest.fail(exc.process_diagnostic)
        raise
    assert result.receipt['media']['full_decode_passed']
    assert result.audio_mix['contains_narration'] == bool(snapshot['recording_sha256'])
    assert not result.receipt['sound_effects_mixed']
    return result


def _probe(mp4, first, count, last_color):
    # Decode all frames. Crop to the strip containing the three possible
    # marker positions to bound memory without resampling the pixel values.
    raw = subprocess.check_output([
        'ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(mp4), '-map', '0:v:0',
        '-vf', 'crop=1280:160:0:280', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'
    ], timeout=30)
    stride = 1280 * 160 * 3
    assert len(raw) == stride * count
    failures = []
    for ordinal in range(count):
        index = first + ordinal
        shot, local = divmod(index, FRAMES)
        image = Image.frombytes('RGB', (1280, 160), raw[ordinal * stride:(ordinal + 1) * stride])
        for position in range(3):
            x = 320 * (position + 1)
            visible = position == shot and 2 <= local < 10
            color = RED if shot != 2 else last_color
            for point, expected in [((x, 80), CENTERS[position] if visible else BG),
                                    ((x + 44, 80), color if visible else BG),
                                    ((x - 72, 8), BG)]:
                actual = image.getpixel(point)
                if max(abs(a - b) for a, b in zip(actual, expected)) > 15:
                    failures.append(dict(frame=index, point=point, expected=expected, actual=actual))
    return failures


@pytest.mark.skipif(not os.environ.get('VIDEO_PNG_NODE_MODULES') or not os.environ.get('VIDEO_PNG_CHROMIUM'),
                    reason='Set VIDEO_PNG_NODE_MODULES and VIDEO_PNG_CHROMIUM for offline browser export')
def test_generated_png_real_preview_and_mp4(tmp_path):
    output = Path(os.environ.get('VIDEO_PNG_REPORT_DIR', tmp_path / 'evidence'))
    output.mkdir()

    def render(label, assembly, release, color, bad_frames=()):
        snapshot = assembly['snapshot']
        result = _export(snapshot, release, tmp_path)
        target = output / (label + '.mp4')
        target.write_bytes(result.data)
        errors = _probe(target, 0, 3 * FRAMES, color)
        loaded = result.capture['probe']['loaded_resources']
        assets = assembly['manifest']['project_asset_sha256']
        assert all('/project/' + path in loaded for path in assets)
        audio = subprocess.check_output([
            'ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(target),
            '-map', '0:a:0', '-f', 's16le', '-'], timeout=30)
        if snapshot['recording_sha256']:
            assert any(audio)
        evidence = dict(scope='offline_synthetic_shots_real_browser_and_mp4',
                        snapshot_sha256=snapshot['sha256'], modules=snapshot['module_sha256'],
                        decoded_audio_sha256=sha(audio),
                        recording_sha256=snapshot['recording_sha256'], assets=assets, export=result.receipt,
                        frames=[row['sha256'] for row in result.capture['frames']],
                        expected_bad_frames=list(bad_frames), pixel_errors=errors)
        target.with_suffix('.json').write_text(json.dumps(evidence, indent=2), encoding='utf-8')
        assert {e['frame'] for e in errors} == set(bad_frames), errors[:3]
        return evidence

    original = _fixture(tmp_path / 'original', RED)
    replacement = _fixture(tmp_path / 'replacement', GREEN)
    release = {k: original[k] for k in ('image', 'runtime_fingerprint', 'trusted_host_sha256')}
    preview = release_for(original)
    window = assemble_film_shot_preview(**replacement, preview_release=preview)
    assert window['snapshot']['frame_window'] == dict(start_frame=0, end_frame=36)
    before = render('reuse-film', assemble_film_production(**original), release, RED)
    shot = render('replacement-preview', window, preview, GREEN)
    frozen = assemble_film_production(**replacement)
    after = render('replacement-film', frozen, release, GREEN)
    assert before['export']['delivery_wav_sha256'] == after['export']['delivery_wav_sha256']
    assert before['decoded_audio_sha256'] == after['decoded_audio_sha256']
    assert shot['frames'] == after['frames']
    changed = [i for i, pair in enumerate(zip(before['frames'], after['frames'], strict=True))
               if pair[0] != pair[1]]
    assert changed == list(range(26, 34))
    # A fresh browser receives only the saved snapshot and pinned host files.
    restored = json.loads(json.dumps(frozen))
    replay = render('offline-replay', restored, release, GREEN)
    assert replay['frames'] == after['frames']
    assert replay['export']['delivery_wav_sha256'] == after['export']['delivery_wav_sha256']
    for defect in ('occluded', 'omitted', 'wrong_time'):
        value = _fixture(tmp_path / defect, RED, defect)
        candidate = assemble_film_shot_preview(**value, preview_release=preview)
        render(defect, candidate, preview, RED,
               bad_frames=range(12, 22) if defect == 'wrong_time' else range(14, 22))
