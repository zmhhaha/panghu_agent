"""One-attempt evidence custody and actual deterministic sound synthesis.

Container receipts in adapter tests are deliberately synthetic. They exercise
custody and state transitions, not a claim of real Chromium/MP4 acceptance.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import threading
import wave

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles import video_animation_method as contract
from video_workbench import animation_method_renderer as renderer


IMAGE = 'registry.example/renderer:latest@sha256:' + 'a' * 64
NEW_IMAGE = 'registry.example/renderer:latest@sha256:' + 'd' * 64
SOURCE = dict(engine='html-svg', strategy=dict(description='表达群体变化', tradeoffs='保持对象可跟随'),
    files={'scene.html': '<html><body><script>window.__animationExperiment={seek(t){'
           'document.body.dataset.t=String(t);}};</script></body></html>'})


def document(duration=1):
    return dict(schema=contract.INPUT_SCHEMA, mode='create', goal='解释群体筛选与统计之间的因果',
        criteria=[dict(id='causal', description='留下的群体与数值联系清楚', requires_motion=True)],
        methods=[], constraints=dict(width=320, height=180, fps=24,
            duration_seconds=duration, allowed_engines=['html-svg']),
        feedback='', base_source=None, reference=None, comparison=None, assets={},
        observation=dict(frames=[], audio_observed=False, motion_observed=False,
                         limitations=['没有实际连续视听输入']))


class SyntheticExecution:
    def __init__(self, failure=None):
        self.failure, self.calls = failure, 0
        self.entered = self.release = None

    def __call__(self, directory):
        self.calls += 1
        if self.entered:
            self.entered.set()
            assert self.release.wait(10)
        root = Path(directory)
        binding = json.loads((root / 'binding.json').read_bytes())
        request = binding['request']
        if self.failure == 'unknown':
            raise TimeoutError('synthetic ambiguous result')
        failed = self.failure in {'known', 'cleanup'}
        outcome = dict(schema='video.animation-method-render-outcome.v1',
            request_identity=request['identity'], request_sha256=binding['request_sha256'],
            image=IMAGE, actual_image_id='sha256:' + 'b' * 64, container_id='c' * 64,
            cleanup=dict(status='unconfirmed' if self.failure == 'cleanup' else 'removed_and_confirmed_absent',
                         container_id='c' * 64),
            status='failed' if failed else 'rendered',
            error='synthetic_failure' if failed else None, automatic_retry=False)
        if not failed:
            work = root / 'work'
            (work / 'frames').mkdir(parents=True)
            frame = b'\xff\xd8synthetic-not-real-jpeg\xff\xd9'
            frames, count = [], int(request['constraints']['duration_seconds'] * 24)
            for index in range(count + 1):
                name = f'frame-{index:06d}.jpg' if index < count else 'reverse-initial.jpg'
                (work / 'frames' / name).write_bytes(frame)
                frames.append(dict(name=name, timestamp_seconds=index / 24 if index < count else 0,
                    sha256=hashlib.sha256(frame).hexdigest(), bytes=len(frame)))
            media = b'0000ftypSYNTHETIC-NOT-ENCODED-MEDIA'
            (work / 'output.mp4').write_bytes(media)
            audio_sha = None
            if request['sound_events']:
                audio_file = io.BytesIO()
                with wave.open(audio_file, 'wb') as wav:
                    wav.setnchannels(1)
                    wav.setsampwidth(2)
                    wav.setframerate(48000)
                    wav.writeframes(b'\0\0' * round(request['constraints']['duration_seconds'] * 48000))
                raw = audio_file.getvalue()
                (work / 'sound-effects.wav').write_bytes(raw)
                audio_sha = hashlib.sha256(raw).hexdigest()
            streams = [dict(codec_type='video', codec_name='h264',
                width=request['constraints']['width'], height=request['constraints']['height'],
                avg_frame_rate='24/1')]
            if audio_sha:
                streams.append(dict(codec_type='audio', codec_name='aac'))
            receipt = dict(schema='video.animation-method-render-receipt.v1', status='rendered',
                request_identity=request['identity'], request_sha256=binding['request_sha256'],
                host_sha256=request['host_sha256'], image_digest=binding['image_digest'],
                decode_verified=True, reverse_seek_verified=True, frames=frames, frame_count=count,
                output_sha256=hashlib.sha256(media).hexdigest(), output_bytes=len(media),
                audio_sha256=audio_sha, sound_events_sha256=digest(request['sound_events']),
                probe=dict(streams=streams,
                           format=dict(duration=str(request['constraints']['duration_seconds']))))
            if request.get('engine'):
                engine = request['engine']
                probes = []
                for ordinal in range(4):
                    name = f'probe-{ordinal}.jpg'
                    (work / 'frames' / name).write_bytes(frame)
                    probes.append(dict(frames[0], name=name, reference_name=frames[0]['name'], kind='synthetic'))
                observation = dict(kind='2d' if engine == 'canvas' else 'webgl2',
                                   width=320, height=180, visible=True, connected=True)
                if engine == 'three':
                    observation.update(renderer='ANGLE SwiftShader', software=True,
                                       context_lost=False, gl_error=0)
                receipt.update(schema='video.animation-method-render-receipt.v2', engine=engine,
                    engine_runtime_sha256=request['engine_runtime_sha256'],
                    engine_observation=dict(engine=engine, revision='animation-engine-runtime-1',
                                            contexts=[] if engine == 'html-svg' else [observation]),
                    seek_checks=dict(schema='video.animation-engine-seek-checks.v1', absolute_seek=True,
                        non_monotonic_seek_verified=True, repeated_seek_verified=True,
                        idle_frame_verified=True, fresh_load_verified=True, probes=probes))
            (work / 'render-receipt.json').write_bytes(canonical_bytes(receipt))
        (root / 'render-outcome.json').write_bytes(canonical_bytes(outcome))
        return outcome


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    execution = SyntheticExecution()
    monkeypatch.setattr(renderer, 'execute_method_render', execution)
    value = renderer.MethodAnimationRenderer(tmp_path / 'render', IMAGE, enabled=True)
    return value, execution


def test_disabled_default_and_unadmitted_engines_never_execute(tmp_path, monkeypatch):
    monkeypatch.setattr(renderer, 'execute_method_render', lambda *_: pytest.fail('must not execute'))
    root = tmp_path / 'disabled'
    value = renderer.MethodAnimationRenderer(root, IMAGE)
    with pytest.raises(ServiceError, match='renderer_disabled'):
        value.render('one', SOURCE, document())
    assert not root.exists()
    enabled = renderer.MethodAnimationRenderer(root, IMAGE, enabled=True)
    for engine in ('canvas', 'three'):
        source = dict(SOURCE, engine=engine)
        with pytest.raises(ServiceError, match='engine_not_admitted'):
            enabled.render('one', source, document())
    assert not root.exists()


def test_complete_fragment_can_exceed_old_ten_second_limit(adapter):
    value, execution = adapter
    result = value.render('full-passage', SOURCE, document(14))
    assert result['technical']['status'] == 'passed'
    assert result['media']['duration_seconds'] == 14
    assert result['frame_count'] == 336
    assert result['media']['audio_sha256'] is None
    assert result['runtime']['admission']['status'] == 'admitted'
    assert result['whole_video_watched'] is False and result['audio_observed'] is False
    samples = value.frames('full-passage', max_frames=12)
    assert len(samples) == 12 and samples[0]['timestamp_seconds'] == 0
    assert samples[-1]['timestamp_seconds'] == 335 / 24
    assert all(row['raw'].startswith(b'\xff\xd8') for row in samples)
    restarted = renderer.MethodAnimationRenderer(value.root, IMAGE)
    assert restarted.lookup('full-passage') == result
    assert value.render('full-passage', SOURCE, document(14)) == result
    assert execution.calls == 1


def test_new_renderer_reads_completed_historical_media_and_frames_without_rewriting_or_executing(adapter):
    value, execution = adapter
    result = value.render('historical-complete', SOURCE, document())
    root = value._directory('historical-complete')
    original_files = {name: (root / name).read_bytes() for name in (
        'binding.json', 'input/request.json', 'render-outcome.json', 'work/render-receipt.json')}
    ledger_bytes = value.ledger.read_bytes()
    restarted = renderer.MethodAnimationRenderer(value.root, NEW_IMAGE, enabled=True)
    assert restarted.lookup('historical-complete') == result
    assert restarted.lookup('historical-complete')['runtime']['image'] == IMAGE
    assert restarted.lookup('historical-complete')['runtime']['admission']['id'].endswith('@sha256:' + 'a' * 64)
    assert restarted.media_path('historical-complete').read_bytes() == (root / 'work/output.mp4').read_bytes()
    assert restarted.frames('historical-complete') == value.frames('historical-complete')
    with pytest.raises(ServiceError, match='binding_changed'):
        restarted._row('historical-complete')
    with pytest.raises(ServiceError, match='binding_changed'):
        restarted.render('historical-complete', SOURCE, document())
    assert execution.calls == 1
    assert value.ledger.read_bytes() == ledger_bytes
    assert {name: (root / name).read_bytes() for name in original_files} == original_files


@pytest.mark.parametrize('change', ['binding-image', 'binding-digest', 'request-digest',
                                  'outcome-image', 'receipt-digest', 'proof', 'stored-result'])
def test_historical_pin_and_evidence_tampering_remain_rejected_after_upgrade(adapter, change):
    value, execution = adapter
    sha = value.render('historical-tamper', SOURCE, document())['media']['sha256']
    root = value._directory('historical-tamper')
    if change in {'binding-image', 'binding-digest', 'request-digest', 'proof', 'stored-result'}:
        with sqlite3.connect(value.ledger) as db:
            binding_raw, result_raw = db.execute('SELECT binding,result FROM '
                'animation_method_render_operations WHERE operation_id=?', ('historical-tamper',)).fetchone()
            binding = json.loads(binding_raw)
            if change == 'binding-image':
                binding['image'] = NEW_IMAGE
            elif change == 'binding-digest':
                binding['image_digest'] = 'sha256:' + 'd' * 64
            elif change == 'request-digest':
                binding['request']['image_digest'] = 'sha256:' + 'd' * 64
                binding['request']['identity'] = digest({k: v for k, v in binding['request'].items() if k != 'identity'})
                binding['request_sha256'] = digest(binding['request'])
            elif change == 'proof':
                db.execute('UPDATE animation_method_render_operations SET proof_sha256=?', ('e' * 64,))
            else:
                result = json.loads(result_raw); result['runtime']['image'] = NEW_IMAGE
                db.execute('UPDATE animation_method_render_operations SET result=?', (canonical_bytes(result),))
            if change.startswith(('binding-', 'request-')):
                db.execute('UPDATE animation_method_render_operations SET binding=?,binding_sha256=?',
                           (canonical_bytes(binding), digest(binding)))
    else:
        path = root / ('render-outcome.json' if change == 'outcome-image' else 'work/render-receipt.json')
        record = json.loads(path.read_bytes())
        record['image' if change == 'outcome-image' else 'image_digest'] = (
            NEW_IMAGE if change == 'outcome-image' else 'sha256:' + 'd' * 64)
        path.write_bytes(canonical_bytes(record))
    restarted = renderer.MethodAnimationRenderer(value.root, NEW_IMAGE, enabled=True)
    with pytest.raises(ServiceError):
        restarted.lookup('historical-tamper')
    for read in (restarted.gallery_poster, restarted.gallery_media_path):
        with pytest.raises(ServiceError):
            read('historical-tamper', sha)
    assert execution.calls == 1


def test_gallery_reads_one_frame_and_checks_the_bound_video_once(adapter, monkeypatch):
    value, execution = adapter
    sha = value.render('gallery', SOURCE, document())['media']['sha256']
    root = value._directory('gallery') / 'work'
    watched = []
    original = renderer._read

    def record(path, limit):
        if path.suffix in {'.mp4', '.jpg'}:
            watched.append(path.name)
        return original(path, limit)

    monkeypatch.setattr(renderer, '_read', record)
    restarted = renderer.MethodAnimationRenderer(value.root, NEW_IMAGE)
    monkeypatch.setattr(restarted, 'lookup', lambda *_: pytest.fail('preview ran a full acceptance'))
    poster = root / 'frames/frame-000010.jpg'
    assert restarted.gallery_poster('gallery', sha) == poster.read_bytes()
    assert watched == [poster.name]
    for _ in range(2):
        assert restarted.gallery_media_path('gallery', sha) == root / 'output.mp4'
    assert watched == [poster.name, 'output.mp4']
    for read in (restarted.gallery_poster, restarted.gallery_media_path):
        with pytest.raises(ServiceError):
            read('gallery', 'f' * 64)
    poster.write_bytes(b'\xff\xd8corrupt\xff\xd9')
    with pytest.raises(ServiceError, match='frame_changed'):
        restarted.gallery_poster('gallery', sha)
    media = root / 'output.mp4'
    replacement = root / 'changed.mp4'
    replacement.write_bytes(b'x' * media.stat().st_size)
    replacement.replace(media)
    with pytest.raises(ServiceError, match='media_changed'):
        restarted.gallery_media_path('gallery', sha)
    assert execution.calls == 1


def test_gallery_cannot_seal_a_pending_operation_or_read_hardlinks(adapter):
    value, _ = adapter
    sha = value.render('gallery', SOURCE, document())['media']['sha256']
    root = value._directory('gallery') / 'work'
    original = value.gallery_media_path('gallery', sha)
    (root / 'link.mp4').hardlink_to(original)
    with pytest.raises(ServiceError):
        value.gallery_media_path('gallery', sha)
    with sqlite3.connect(value.ledger) as db:
        db.execute('UPDATE animation_method_render_operations SET proof_sha256=NULL,result=NULL')
    with pytest.raises(ServiceError, match='media_unavailable'):
        value.gallery_poster('gallery', sha)
    with sqlite3.connect(value.ledger) as db:
        assert db.execute('SELECT proof_sha256,result FROM animation_method_render_operations').fetchone() == (None, None)


@pytest.mark.parametrize('column', ['binding', 'result'])
def test_gallery_rejects_malformed_ledger_without_reconciliation(adapter, column):
    value, _ = adapter
    sha = value.render('gallery', SOURCE, document())['media']['sha256']
    with sqlite3.connect(value.ledger) as db:
        db.execute(f'UPDATE animation_method_render_operations SET {column}=?', (b'{',))
    with pytest.raises(ServiceError, match='evidence_invalid'):
        value.gallery_poster('gallery', sha)


def test_historical_read_cannot_borrow_another_renderer_repository(adapter):
    value, execution = adapter
    value.render('historical-repository', SOURCE, document())
    foreign = renderer.MethodAnimationRenderer(value.root,
        'another.example/renderer:latest@sha256:' + 'd' * 64, enabled=True)
    with pytest.raises(ServiceError, match='binding_changed'):
        foreign.lookup('historical-repository')
    assert execution.calls == 1


def test_unknown_historical_attempt_stays_unknown_and_cannot_execute_with_new_pin(adapter):
    value, execution = adapter
    execution.failure = 'unknown'
    assert value.render('historical-unknown', SOURCE, document()) is None
    ledger_bytes = value.ledger.read_bytes()
    restarted = renderer.MethodAnimationRenderer(value.root, NEW_IMAGE, enabled=True)
    assert restarted.lookup('historical-unknown') is None
    with pytest.raises(ServiceError, match='binding_changed'):
        restarted.render('historical-unknown', SOURCE, document())
    assert execution.calls == 1 and value.ledger.read_bytes() == ledger_bytes


def test_sound_event_binding_is_preserved_and_changed_replay_rejected(adapter):
    value, execution = adapter
    events = [dict(time=.1, duration=.2, frequency=440, gain=.2, waveform='sine')]
    result = value.render('sound-demo', SOURCE, document(), events)
    assert result['media']['audio_sha256']
    assert result['technical']['status'] == 'passed'
    assert value.media_path('sound-demo').is_file()
    with pytest.raises(ServiceError, match='operation_conflict'):
        value.render('sound-demo', SOURCE, document(), [])
    assert execution.calls == 1
    (value._directory('sound-demo') / 'work/sound-effects.wav').write_bytes(b'changed')
    with pytest.raises(ServiceError, match='audio_changed'):
        value.lookup('sound-demo')


def test_fractional_sound_values_bind_original_python_request_bytes(adapter):
    value, _ = adapter
    events = [dict(time=.125, duration=.25, frequency=440.0, gain=1e-9, waveform='triangle')]
    result = value.render('fractional-sound', SOURCE, document(1.5), events)
    assert result['technical']['status'] == 'passed'
    request = json.loads((value._directory('fractional-sound') / 'input/request.json').read_bytes())
    assert request['sound_events_sha256'] == digest(events)


def test_formal_method_outputs_keep_rejecting_learning_progress_files(adapter, monkeypatch):
    value, execution = adapter

    def capture(root):
        result = execution(root)
        path = root / 'work/render-receipt.json'
        receipt = json.loads(path.read_bytes())
        receipt['diagnostics'] = dict(schema='video.method-render-diagnostics.v1', stage='media')
        path.write_bytes(canonical_bytes(receipt))
        (root / 'work/render-progress.json').write_bytes(canonical_bytes(receipt['diagnostics']))
        return result

    monkeypatch.setattr(renderer, 'execute_method_render', capture)
    with pytest.raises(ServiceError, match='render_extra_output'):
        value.render('formal-progress-is-not-admitted', SOURCE, document())
    assert execution.calls == 1


@pytest.fixture
def shared_font(tmp_path, monkeypatch):
    raw = b'fixture for pinned shared font'
    sha = hashlib.sha256(raw).hexdigest()
    path = tmp_path / renderer._FONT_NAME
    path.write_bytes(raw)
    monkeypatch.setenv('VIDEO_ANIMATION_SHARED_FONT', '1')
    monkeypatch.setattr(renderer, '_SHARED_FONT', path)
    monkeypatch.setattr(renderer, '_FONT_SHA', sha)
    monkeypatch.setattr(renderer, '_FONT_REF', f'video.shared-font.v1:sha256:{sha}\n'.encode())
    monkeypatch.setitem(renderer.ASSET_SHA256, path.name, sha)
    return path


def test_shared_font_reference_preserves_replay_and_rejects_tampering(tmp_path, monkeypatch, shared_font):
    execution = SyntheticExecution()
    monkeypatch.setattr(renderer, 'execute_method_render', execution)
    assets = tmp_path / 'assets'
    assets.mkdir()
    value = renderer.MethodAnimationRenderer(tmp_path / 'r', IMAGE, assets_dir=assets, enabled=True)
    doc = document()
    doc['assets'] = {shared_font.name: renderer._FONT_SHA}
    result = value.render('shared', SOURCE, doc)
    assert result['technical_passed']
    target, = value.root.rglob(shared_font.name)
    assert target.read_bytes() == renderer._FONT_REF
    assert not target.is_symlink() and target.stat().st_nlink == 1
    assert value.lookup('shared') == result
    raw = shared_font.read_bytes()
    shared_font.write_bytes(b'changed')
    with pytest.raises(ServiceError, match='assets_changed'):
        value.lookup('shared')
    shared_font.write_bytes(raw)
    target.write_bytes(renderer._FONT_REF + b'fake')
    with pytest.raises(ServiceError, match='assets_changed'):
        value.lookup('shared')
    target.write_bytes(renderer._FONT_REF)
    monkeypatch.delenv('VIDEO_ANIMATION_SHARED_FONT')
    with pytest.raises(ServiceError, match='shared_font_missing'):
        value.lookup('shared')
    target.write_bytes(raw)
    assert value.lookup('shared') == result
    monkeypatch.setenv('VIDEO_ANIMATION_SHARED_FONT', '1')
    assert value.lookup('shared') == result
    assert execution.calls == 1


def test_no_implicit_sharing_for_other_assets_or_unconfigured_renderer(tmp_path, monkeypatch, shared_font):
    raw = shared_font.read_bytes()
    target = tmp_path / 'other.ttc'
    renderer._write_render_asset(target, raw)
    assert target.read_bytes() == raw
    assert renderer._font_mount(tmp_path, {'assets_sha256': {target.name: renderer._FONT_SHA}}) == []
    monkeypatch.delenv('VIDEO_ANIMATION_SHARED_FONT')
    assets = tmp_path / 'assets'
    assets.mkdir()
    renderer._write_render_asset(assets / shared_font.name, raw)
    assert (assets / shared_font.name).read_bytes() == raw


def test_container_adapter_grants_frozen_input_read_access_and_bounds_actual_timeout(tmp_path, monkeypatch, shared_font):
    """Exercise the actual launch adapter with synthetic Docker CLI replies."""
    root = tmp_path / 'launch'
    (root / 'input/scene/assets').mkdir(parents=True)
    (root / 'input/scene/scene.html').write_bytes(b'<html></html>')
    (root / 'host.mjs').write_bytes(b'// synthetic trusted host')
    request = dict(identity='d' * 64, assets_sha256={shared_font.name: renderer._FONT_SHA})
    renderer._write_render_asset(root / 'input/scene/assets' / shared_font.name, shared_font.read_bytes())
    request_raw = canonical_bytes(request)
    (root / 'input/request.json').write_bytes(request_raw)
    plan = dict(directory=str(root), image=IMAGE, repository='registry.example/renderer',
                image_digest='sha256:' + 'a' * 64, request_sha256=digest(request),
                timeout_seconds=60, deadline_at=renderer.time.time() + 45)
    (root / 'render-plan.json').write_bytes(canonical_bytes(plan))
    ownership, calls, timeouts = [], [], []
    monkeypatch.setattr(renderer.sys, 'platform', 'linux')
    monkeypatch.setattr(renderer.docker, '_ownership',
                        lambda path, directory=False: ownership.append((Path(path), directory)))

    def checked(args, deadline):
        calls.append(args)
        if args[:2] == ['image', 'inspect']:
            return json.dumps(dict(image_id='sha256:' + 'b' * 64,
                repo_digests=['registry.example/renderer@sha256:' + 'a' * 64]))
        assert args[:2] == ['container', 'create']
        assert '--network=none' in args and '--read-only' in args
        assert '--user=10001:10001' in args
        return 'c' * 64

    monkeypatch.setattr(renderer.docker, '_checked', checked)
    monkeypatch.setattr(renderer.docker, '_container', lambda *_: dict(
        running=False, exit_code=0, oom_killed=False))
    monkeypatch.setattr(renderer.docker, '_owned', lambda *args, **kwargs: True)
    def command(args, timeout, **kwargs):
        timeouts.append(timeout)
        return dict(code=0)
    monkeypatch.setattr(renderer.docker, '_command', command)
    monkeypatch.setattr(renderer.docker, '_cleanup', lambda **kwargs: dict(
        status='removed_and_confirmed_absent', container_id='c' * 64))
    result = renderer.execute_method_render(root)
    assert result['status'] == 'rendered'
    assert result['cleanup']['status'] == 'removed_and_confirmed_absent'
    assert 30 < result['execution_timeout_seconds'] <= 45
    # Fifteen seconds are reserved for verified cleanup inside this remaining
    # commission budget; the render command never receives the global 60s.
    assert len(timeouts) == 1 and 15 < timeouts[0] <= 30
    assert (root / 'input', True) in ownership
    assert (root / 'input/scene/scene.html', False) in ownership
    assert (root / 'input/request.json', False) in ownership
    assert (root / 'host.mjs', False) in ownership
    assert (root / 'work', True) in ownership
    assert len(calls) == 2
    create = calls[-1]
    assert f'type=bind,source={shared_font},target=/input/scene/assets/{shared_font.name},readonly' in create
    assert (shared_font, False) not in ownership
    host_deadline = next(item for item in create if item.startswith('ANIMATION_METHOD_DEADLINE_AT_MS='))
    deadline_ms = int(host_deadline.split('=', 1)[1])
    assert renderer.time.time() * 1000 < deadline_ms <= (plan['deadline_at'] - 18) * 1000 + 5


@pytest.mark.parametrize('store', ['method-renders', 'video-learning-renders', 'picture-renders'])
def test_local_stage_requires_opt_in_and_exact_pvc_parent(tmp_path, monkeypatch, store):
    monkeypatch.setattr(renderer.staging, 'DATA_ROOT', tmp_path)
    root = tmp_path / store / 'scene-space/operations/example'
    monkeypatch.delenv('VIDEO_ANIMATION_LOCAL_STAGE', raising=False)
    assert not renderer.staging.enabled(root)
    monkeypatch.setenv('VIDEO_ANIMATION_LOCAL_STAGE', '1')
    assert renderer.staging.enabled(root)
    assert not renderer.staging.enabled(tmp_path / (store + '-other') / 'operations/example')
    assert not renderer.staging.enabled(tmp_path / 'other' / store / 'operations/example')
    assert not renderer.staging.enabled(tmp_path.parent / store / 'operations/example')


@pytest.mark.parametrize('case', ['success', 'failed', 'unconfirmed', 'linked', 'oversize', 'io'])
def test_staged_docker_publishes_only_after_stop(tmp_path, monkeypatch, shared_font, case):
    root = tmp_path / 'video-learning-renders/operations/example'
    (root / 'input/scene/assets').mkdir(parents=True)
    files = ('host.mjs', 'engine_runtime.mjs', 'hyperframes_project.mjs', 'input/scene/scene.js')
    for name in files:
        (root / name).write_bytes(name.encode())
    request = dict(identity='d' * 64, assets_sha256={shared_font.name: renderer._FONT_SHA},
                   engine_runtime_sha256='a' * 64, project_runtime_sha256='b' * 64)
    renderer._write_render_asset(root / 'input/scene/assets' / shared_font.name, shared_font.read_bytes())
    (root / 'input/request.json').write_bytes(canonical_bytes(request))
    plan = dict(directory=str(root), image=IMAGE, repository='registry.example/renderer',
                image_digest='sha256:' + 'a' * 64, request_sha256=digest(request), timeout_seconds=60)
    (root / 'render-plan.json').write_bytes(canonical_bytes(plan))
    monkeypatch.setenv('VIDEO_ANIMATION_LOCAL_STAGE', '1')
    monkeypatch.setattr(renderer.staging, 'DATA_ROOT', tmp_path)
    monkeypatch.setattr(renderer.sys, 'platform', 'linux')
    ownership = []
    monkeypatch.setattr(renderer.docker, '_ownership', lambda path, **kwargs: ownership.append(path))
    mounts = []

    def checked(args, deadline):
        if args[:2] == ['image', 'inspect']:
            return json.dumps(dict(image_id='sha256:' + 'b' * 64,
                repo_digests=['registry.example/renderer@sha256:' + 'a' * 64]))
        mounts.extend(arg for arg in args if arg.startswith('type=bind,'))
        return 'c' * 64

    def command(*args, **kwargs):
        stage, = (tmp_path / '.render-staging').iterdir()
        for name in files:
            assert (stage / name).read_bytes() == name.encode()
        assert (stage / 'input/scene/assets' / shared_font.name).read_bytes() == renderer._FONT_REF
        work = stage / 'work'
        (work / 'frames').mkdir()
        (work / 'frames/frame-000000.jpg').write_bytes(b'original jpeg')
        (work / 'render-receipt.json').write_bytes(b'original receipt')
        (work / 'output.mp4').write_bytes(b'original mp4')
        if case == 'linked':
            (work / 'untrusted').hardlink_to(shared_font)
        if case == 'oversize':
            monkeypatch.setattr(renderer.staging, '_MAX_BYTES', 25)
        if case == 'io':
            def fail_write(*args):
                raise OSError('simulated PVC full')
            monkeypatch.setattr(renderer.staging, '_write', fail_write)
        return dict(code=1 if case == 'failed' else 0)

    def cleanup(**kwargs):
        assert not (root / 'work').exists()
        if case == 'unconfirmed':
            raise TimeoutError()
        return dict(status='removed_and_confirmed_absent', container_id='c' * 64)

    monkeypatch.setattr(renderer.docker, '_checked', checked)
    monkeypatch.setattr(renderer.docker, '_container', lambda *_: dict(
        running=False, exit_code=0, oom_killed=False))
    monkeypatch.setattr(renderer.docker, '_owned', lambda *args, **kwargs: True)
    monkeypatch.setattr(renderer.docker, '_command', command)
    monkeypatch.setattr(renderer.docker, '_cleanup', cleanup)
    result = renderer.execute_method_render(root)
    stage = tmp_path / '.render-staging' / result['owner_token']
    assert ownership == [stage / 'work']
    assert len(mounts) == 6
    assert f'type=bind,source={shared_font},target=/input/scene/assets/{shared_font.name},readonly' in mounts
    for name in (*files[:3], 'work', 'input'):
        assert any(item.startswith(f'type=bind,source={stage / name},') for item in mounts)
    assert (result['status'] == 'rendered') == (case == 'success')
    assert json.loads((root / 'render-outcome.json').read_bytes()) == result
    assert not list(root.glob('.publishing-*'))
    if case in ('success', 'failed'):
        assert not stage.exists()
        assert (root / 'work/render-receipt.json').read_bytes() == b'original receipt'
        assert (root / 'work/frames/frame-000000.jpg').read_bytes() == b'original jpeg'
        assert (root / 'work/output.mp4').read_bytes() == b'original mp4'
    else:
        assert not (root / 'work').exists()
        assert (stage / 'work/frames/frame-000000.jpg').read_bytes() == b'original jpeg'
        assert result['error'] == ('animation_method_render_cleanup_unconfirmed' if case == 'unconfirmed'
                                   else 'animation_method_render_publish_failed')


@pytest.mark.parametrize('failure', ['exit', 'timeout', 'unowned', 'inspect'])
def test_container_failure_retains_only_verified_exit_state_before_cleanup(tmp_path, monkeypatch, failure):
    root = tmp_path / 'failed-launch'
    (root / 'input').mkdir(parents=True)
    (root / 'host.mjs').write_bytes(b'// frozen fixture host')
    request = dict(identity='f' * 64)
    (root / 'input/request.json').write_bytes(canonical_bytes(request))
    plan = dict(directory=str(root), image=IMAGE, repository='registry.example/renderer',
        image_digest='sha256:' + 'a' * 64, request_sha256=digest(request), timeout_seconds=60)
    (root / 'render-plan.json').write_bytes(canonical_bytes(plan))
    monkeypatch.setattr(renderer.sys, 'platform', 'linux')
    monkeypatch.setattr(renderer.docker, '_ownership', lambda *args, **kwargs: None)
    monkeypatch.setattr(renderer.docker, '_checked', lambda args, deadline:
        json.dumps(dict(image_id='sha256:' + 'b' * 64,
            repo_digests=['registry.example/renderer@sha256:' + 'a' * 64]))
        if args[:2] == ['image', 'inspect'] else 'c' * 64)
    events = []

    def inspect(*args):
        events.append('inspect')
        if len(events) > 1 and failure == 'inspect':
            raise RuntimeError('must-not-copy-private-inspect-error')
        return dict(running=False, exit_code=137, oom_killed=True,
            env=['TOKEN=must-not-copy'], owner='must-not-copy')

    def owned(*args, **kwargs):
        return not (len(events) > 1 and failure == 'unowned')

    def command(*args, **kwargs):
        if failure == 'timeout':
            raise TimeoutError('animation_lab_executor_capture_timeout')
        return dict(code=137, out='must-not-copy', err='must-not-copy')

    def cleanup(**kwargs):
        events.append('cleanup')
        return dict(status='removed_and_confirmed_absent', container_id='c' * 64)

    monkeypatch.setattr(renderer.docker, '_container', inspect)
    monkeypatch.setattr(renderer.docker, '_owned', owned)
    monkeypatch.setattr(renderer.docker, '_command', command)
    monkeypatch.setattr(renderer.docker, '_cleanup', cleanup)
    result = renderer.execute_method_render(root)
    assert result['status'] == 'failed' and events == ['inspect', 'inspect', 'cleanup']
    assert result['automatic_retry'] is False
    assert result['command_exit_code'] == (None if failure == 'timeout' else 137)
    assert result['cleanup']['status'] == 'removed_and_confirmed_absent'
    if failure in {'exit', 'timeout'}:
        assert result['container_state'] == dict(status='observed', running=False, exit_code=137, oom_killed=True)
    else:
        assert result['container_state'] == dict(status='identity_mismatch' if failure == 'unowned' else 'unavailable')
    assert b'must-not-copy' not in canonical_bytes(result)


def test_commission_deadline_freezes_first_timeout_without_breaking_replay(adapter, monkeypatch):
    value, execution = adapter
    now = [1_000_000.0]
    monkeypatch.setattr(renderer.time, 'time', lambda: now[0])
    deadline = now[0] + 45
    first = value.render('budgeted', SOURCE, document(), deadline_at=deadline)
    plan = json.loads((value._directory('budgeted') / 'render-plan.json').read_bytes())
    assert plan['timeout_seconds'] == 45 and plan['deadline_at'] == deadline
    now[0] += 60
    assert value.render('budgeted', SOURCE, document(), deadline_at=deadline) == first
    assert execution.calls == 1
    with pytest.raises(ServiceError, match='operation_conflict'):
        value.render('budgeted', SOURCE, document(), deadline_at=deadline + 10)


def test_insufficient_commission_time_rejects_before_durable_claim_or_container(adapter):
    value, execution = adapter
    with pytest.raises(ServiceError, match='deadline_insufficient'):
        value.render('too-late', SOURCE, document(), deadline_at=renderer.time.time() + 29)
    assert not value.root.exists() and execution.calls == 0


def test_late_start_deadline_is_a_known_failure_without_any_docker_call(tmp_path, monkeypatch):
    root = tmp_path / 'late'
    (root / 'input').mkdir(parents=True)
    request = dict(identity='e' * 64)
    (root / 'input/request.json').write_bytes(canonical_bytes(request))
    plan = dict(directory=str(root), image=IMAGE, repository='registry.example/renderer',
        image_digest='sha256:' + 'a' * 64, request_sha256=digest(request),
        timeout_seconds=60, deadline_at=renderer.time.time() + 29)
    (root / 'render-plan.json').write_bytes(canonical_bytes(plan))
    monkeypatch.setattr(renderer.sys, 'platform', 'linux')
    monkeypatch.setattr(renderer.docker, '_checked', lambda *args: pytest.fail('No container may start'))
    monkeypatch.setattr(renderer.docker, '_ownership', lambda *args, **kwargs: pytest.fail('No preparation after expiry'))
    result = renderer.execute_method_render(root)
    assert result['status'] == 'failed' and result['cleanup']['status'] == 'not_created'
    assert 'deadline_insufficient' in result['error']


@pytest.mark.parametrize('failure,expected', [('unknown', None), ('cleanup', None), ('known', False)])
def test_unknown_or_failed_runs_never_reexecute_after_restart(adapter, failure, expected):
    value, execution = adapter
    execution.failure = failure
    result = value.render('one-attempt', SOURCE, document())
    if expected is False:
        assert result['technical']['status'] == 'failed'
        assert result['media'] is None
    else:
        assert result is None
    restarted = renderer.MethodAnimationRenderer(value.root, IMAGE, enabled=True)
    assert restarted.render('one-attempt', SOURCE, document()) == result
    assert execution.calls == 1


@pytest.mark.parametrize('diagnostic,expected', [
    ('Error: method_absolute_seek_mismatch', 'method_absolute_seek_mismatch'),
    ('Error: method_reverse_seek_mismatch', 'method_reverse_seek_mismatch'),
    ('Error: creative_native_context_missing', 'creative_native_context_missing'),
    ('Error: unknown_failure SOURCE_SECRET', 'animation_method_render_container_failed'),
    ('Error: method_absolute_seek_mismatch\nSOURCE_SECRET', 'animation_method_render_container_failed'),
    ({'code': 'method_absolute_seek_mismatch'}, 'animation_method_render_container_failed'),
])
def test_failed_receipt_projects_only_exact_fixed_codes_without_rewriting_historical_ledger(
        adapter, monkeypatch, diagnostic, expected):
    value, execution = adapter
    execution.failure = 'known'

    def failed_render(directory):
        outcome = execution(directory)
        root = Path(directory)
        binding = json.loads((root / 'binding.json').read_bytes())
        request = binding['request']
        outcome['error'] = 'animation_method_render_container_failed'
        (root / 'render-outcome.json').write_bytes(canonical_bytes(outcome))
        work = root / 'work'
        work.mkdir()
        receipt = dict(schema=request['schema'].replace('-request.', '-receipt.'), status='failed',
            request_identity=request['identity'], request_sha256=binding['request_sha256'],
            image_digest=binding['image_digest'], host_sha256=request['host_sha256'], error=diagnostic)
        (work / 'render-receipt.json').write_bytes(canonical_bytes(receipt))
        return outcome

    monkeypatch.setattr(renderer, 'execute_method_render', failed_render)
    result = value.render('failed-diagnostic', SOURCE, document())
    assert result['error'] == expected and result['technical']['status'] == 'failed'
    assert result['technical_passed'] is False and result['media'] is None
    assert 'SOURCE_SECRET' not in json.dumps(result)
    ledger_before = value.ledger.read_bytes()
    root = value._directory('failed-diagnostic')
    evidence_before = {name: (root / name).read_bytes() for name in (
        'render-outcome.json', 'work/render-receipt.json')}
    with sqlite3.connect(value.ledger) as db:
        stored = json.loads(db.execute('SELECT result FROM animation_method_render_operations').fetchone()[0])
    # The existing private custody shape is retained; only the return value is
    # a diagnostic projection, so reading an old receipt never rewrites proof.
    assert stored['error'] == 'animation_method_render_container_failed'
    restarted = renderer.MethodAnimationRenderer(value.root, NEW_IMAGE, enabled=True)
    assert restarted.lookup('failed-diagnostic') == result
    assert value.ledger.read_bytes() == ledger_before
    assert {name: (root / name).read_bytes() for name in evidence_before} == evidence_before
    assert execution.calls == 1


@pytest.mark.parametrize('change', ['request_identity', 'request_sha256', 'image_digest',
                                  'host_sha256', 'schema', 'status', 'invalid-json', 'oversized'])
def test_unbound_or_invalid_failed_receipt_cannot_supply_a_public_reason(adapter, monkeypatch, change):
    value, execution = adapter
    execution.failure = 'known'

    def failed_render(directory):
        outcome = execution(directory)
        root = Path(directory)
        binding = json.loads((root / 'binding.json').read_bytes())
        request = binding['request']
        outcome['error'] = 'animation_method_render_container_failed'
        (root / 'render-outcome.json').write_bytes(canonical_bytes(outcome))
        (root / 'work').mkdir()
        receipt = dict(schema=request['schema'].replace('-request.', '-receipt.'), status='failed',
            request_identity=request['identity'], request_sha256=binding['request_sha256'],
            image_digest=binding['image_digest'], host_sha256=request['host_sha256'],
            error='Error: method_absolute_seek_mismatch')
        if change in receipt:
            receipt[change] = 'unbound'
        raw = b'{' if change == 'invalid-json' else b'x' * 65537 if change == 'oversized' else canonical_bytes(receipt)
        (root / 'work/render-receipt.json').write_bytes(raw)
        return outcome

    monkeypatch.setattr(renderer, 'execute_method_render', failed_render)
    result = value.render('unbound-diagnostic', SOURCE, document())
    assert result['error'] == 'animation_method_render_container_failed'
    assert result['technical']['status'] == 'failed' and result['media'] is None
    assert result['diagnostic']['category'] == 'runtime_failure_unknown'
    assert result['diagnostic']['receipt_bound'] is False
    assert result['diagnostic']['source_repair_recommended'] is False
    assert execution.calls == 1


def install_failed_report(adapter, monkeypatch, error, *, failure=None, cleanup_mismatch=False, diagnostics=None):
    value, execution = adapter
    execution.failure = 'known'

    def failed_render(directory):
        outcome = execution(directory)
        root = Path(directory)
        binding = json.loads((root / 'binding.json').read_bytes())
        request = binding['request']
        outcome['error'] = 'animation_method_render_container_failed'
        if cleanup_mismatch:
            outcome['cleanup']['container_id'] = 'd' * 64
        (root / 'render-outcome.json').write_bytes(canonical_bytes(outcome))
        (root / 'work').mkdir()
        receipt = dict(schema=request['schema'].replace('-request.', '-receipt.'), status='failed',
            request_identity=request['identity'], request_sha256=binding['request_sha256'],
            image_digest=binding['image_digest'], host_sha256=request['host_sha256'], error=error)
        if failure is not None:
            receipt['failure'] = failure
        if diagnostics is not None:
            receipt['diagnostics'] = diagnostics
        (root / 'work/render-receipt.json').write_bytes(canonical_bytes(receipt))
        return outcome

    monkeypatch.setattr(renderer, 'execute_method_render', failed_render)
    return value, execution


@pytest.mark.parametrize('error,stage,expected,phase', [
    ('Error: method_screenshot_timeout', 'screenshot', 'method_frame_capture_timeout', 'capture'),
    ('Error: method_project_ready_timeout', 'project_ready', 'method_scene_prepare_timeout', 'prepare'),
    ('Error: hyperframes_project_ready_timeout', 'project_ready', 'method_scene_prepare_timeout', 'prepare'),
    ('Error: method_navigation_timeout', 'navigation', 'method_scene_prepare_timeout', 'prepare'),
    ('Error: method_render_deadline_exceeded', 'seek', 'method_render_deadline_exceeded', 'deadline'),
    ('Error: method_screenshot_timeout', 'project_ready', 'animation_method_render_container_failed', 'unknown'),
    ('Error: method_screenshot_timeout', [], 'animation_method_render_container_failed', 'unknown'),
])
def test_bound_stage_timeouts_preserve_source_and_keep_raw_diagnostics_private(
        adapter, monkeypatch, error, stage, expected, phase):
    value, execution = install_failed_report(adapter, monkeypatch, error,
        diagnostics=dict(schema='video.method-render-diagnostics.v1', stage=stage,
            page_errors=['SOURCE_SECRET'], elapsed_ms=120000, frame=dict(index=0), crashed=False))
    result = value.render('stage-failure', SOURCE, document())
    assert result['error'] == expected
    assert result['diagnostic']['phase'] == phase
    assert result['diagnostic']['source_repair_recommended'] is False
    assert 'SOURCE_SECRET' not in json.dumps(result)
    assert result['media'] is None and execution.calls == 1


@pytest.mark.parametrize('error,failure,category,code', [
    ('TimeoutError: page.screenshot: Timeout 10000ms exceeded.\nCall log:\n'
     '  - taking page screenshot\n  - waiting for fonts to load...\n  - fonts loaded\n',
     None, 'frame_capture_timeout', 'method_frame_capture_timeout'),
    ('Error: page.evaluate: Error: hyperframes_legacy_seek_missing\n'
     '    at prepareHyperFramesPage (eval at evaluate (:303:30), <anonymous>:8:67)\n'
     '    at async <anonymous>:329:30',
     None, 'scene_interface_unavailable', 'method_scene_prepare_failed'),
    ('Error: method_reverse_seek_mismatch', None, 'non_deterministic_seek', 'method_reverse_seek_mismatch'),
    ('Error: creative_native_context_missing', None, 'scene_interface_unavailable', 'creative_native_context_missing'),
    ('Error: method_absolute_seek_mismatch', None, 'non_deterministic_seek', 'method_absolute_seek_mismatch'),
])
def test_bound_host_failure_has_safe_actionable_projection_without_mutating_custody(
        adapter, monkeypatch, error, failure, category, code):
    value, execution = install_failed_report(adapter, monkeypatch, error, failure=failure)
    result = value.render('safe-failure', SOURCE, document())
    diagnostic = result['diagnostic']
    assert result['error'] == code and result['technical_passed'] is False
    assert diagnostic['category'] == category
    assert diagnostic['source_repair_recommended'] is (code != 'method_frame_capture_timeout')
    assert diagnostic['operation_id'] == 'safe-failure'
    assert diagnostic['source_sha256'] == result['source_sha256']
    assert diagnostic['input_sha256'] == result['input_sha256']
    assert diagnostic['evidence_sha256'] == result['technical']['evidence_sha256']
    assert diagnostic['receipt_bound'] and len(diagnostic['receipt_sha256']) == 64
    assert diagnostic['evidence_scope'] == 'host_report_not_visual_or_root_cause_validation'
    serialized = json.dumps(diagnostic)
    assert len(serialized) < 2500
    assert 'PRIVATE_LOG_CONTENT' not in serialized and '/private/path' not in serialized
    assert 'fonts loaded' not in serialized
    before = value.ledger.read_bytes()
    assert value.stopping_proof('safe-failure')['stop_proven'] is True
    assert renderer.MethodAnimationRenderer(value.root, NEW_IMAGE).lookup('safe-failure') == result
    assert value.ledger.read_bytes() == before and execution.calls == 1
    with sqlite3.connect(value.ledger) as db:
        stored = json.loads(db.execute('SELECT result FROM animation_method_render_operations').fetchone()[0])
    assert 'diagnostic' not in stored and stored['error'] == 'animation_method_render_container_failed'


@pytest.mark.parametrize('error,failure', [
    ('Error: TimeoutError: page.screenshot: Timeout 10000ms exceeded.\nCall log:\n'
     '  - taking page screenshot\n', None),
    ('Error: page.evaluate: Error: user_error\nTimeoutError: page.screenshot: Timeout 10000ms exceeded.', None),
    ('Error: PRIVATE_LOG_CONTENT', dict(schema='video.animation-host-failure.v1',
     code='method_frame_capture_timeout', phase='prepare')),
    ('Error: PRIVATE_LOG_CONTENT', dict(schema='video.animation-host-failure.v1',
     code='method_frame_capture_timeout', phase='capture')),
    ('Error: PRIVATE_LOG_CONTENT', dict(schema='video.animation-host-failure.v1',
     code='method_scene_seek_failed', phase='seek', guidance='PRIVATE_LOG_CONTENT')),
])
def test_authored_error_substrings_and_invalid_host_markers_do_not_recommend_source_repair(
        adapter, monkeypatch, error, failure):
    value, _ = install_failed_report(adapter, monkeypatch, error, failure=failure)
    result = value.render('unclassified-failure', SOURCE, document())
    assert result['error'] == 'animation_method_render_container_failed'
    assert result['diagnostic']['category'] == 'runtime_failure_unknown'
    assert result['diagnostic']['source_repair_recommended'] is False
    assert 'PRIVATE_LOG_CONTENT' not in json.dumps(result)


@pytest.mark.parametrize('error,category', [
    ('TimeoutError: page.screenshot: Timeout 10000ms exceeded.\nCall log:\n  - taking page screenshot\n',
     'frame_capture_timeout'),
    ('Error: method_absolute_seek_mismatch', 'non_deterministic_seek'),
])
def test_classified_failure_cannot_recommend_another_source_attempt_without_original_cleanup(
        adapter, monkeypatch, error, category):
    value, _ = install_failed_report(adapter, monkeypatch,
        error, cleanup_mismatch=True)
    result = value.render('not-proven-stopped', SOURCE, document())
    assert result['diagnostic']['category'] == category
    assert result['diagnostic']['source_repair_recommended'] is False
    assert value.stopping_proof('not-proven-stopped')['stop_proven'] is False


def test_simultaneous_callers_share_a_single_external_claim(adapter):
    value, execution = adapter
    execution.entered, execution.release = threading.Event(), threading.Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(value.render, 'shared', SOURCE, document())
        assert execution.entered.wait(10)
        assert value.render('shared', SOURCE, document()) is None
        execution.release.set()
        assert first.result(10)['technical']['status'] == 'passed'
    assert execution.calls == 1


@pytest.mark.parametrize('duration', [0, 60.1, 1.01])
def test_unadmitted_duration_budget_rejected_before_creating_state(adapter, duration):
    value, execution = adapter
    with pytest.raises(ServiceError):
        value.render('bad-duration', SOURCE, document(duration))
    assert execution.calls == 0
    assert not value.root.exists()


@pytest.mark.parametrize('change', [
    dict(time=.9, duration=.2), dict(gain=.81), dict(frequency=float('nan')),
    dict(waveform='external-file'), dict(duration=6),
])
def test_sound_events_are_bounded_in_the_same_clock(adapter, change):
    value, execution = adapter
    event = dict(time=.1, duration=.2, frequency=440, gain=.2, waveform='sine')
    event.update(change)
    with pytest.raises(ServiceError, match='sound_event_invalid'):
        value.render('bad-sound', SOURCE, document(), [event])
    assert execution.calls == 0


def test_actual_host_sound_synthesis_is_deterministic_and_keeps_event_offsets():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node runtime is unavailable')
    module = renderer.HOST.as_uri()
    events = [dict(time=.25, duration=.1, frequency=440, gain=.2, waveform='sine'),
              dict(time=.6, duration=.1, frequency=400, gain=.15, waveform='noise')]
    script = ('import {synthesizeSoundEvents} from ' + json.dumps(module) + ';'
              'process.stdout.write(synthesizeSoundEvents(' + json.dumps(events) + ',1));')
    results = [subprocess.run([node, '--input-type=module', '-e', script],
        check=True, capture_output=True, timeout=10).stdout for _ in range(2)]
    assert results[0] == results[1]
    with wave.open(io.BytesIO(results[0]), 'rb') as wav:
        assert wav.getframerate() == 48000 and wav.getnchannels() == 1
        assert wav.getsampwidth() == 2 and wav.getnframes() == 48000
        pcm = wav.readframes(48000)
    assert set(pcm[:round(.25 * 48000) * 2]) == {0}
    assert any(pcm[round(.26 * 48000) * 2:round(.34 * 48000) * 2])
    assert set(pcm[round(.36 * 48000) * 2:round(.59 * 48000) * 2]) == {0}
    assert any(pcm[round(.61 * 48000) * 2:round(.69 * 48000) * 2])


def native_document(engine):
    doc = document()
    doc['constraints']['allowed_engines'] = [engine]
    if engine == 'three':
        doc['assets'] = {name: renderer.ASSET_SHA256[name] for name in ('three.module.min.js', 'three.LICENSE.txt')}
    return doc


def test_html_selected_from_engine_aware_runtime_uses_v2_without_native_contexts(adapter):
    value, execution = adapter
    doc = document()
    doc['constraints']['runtime_identity'] = value.capabilities()['runtime_identity']
    result = value.render('html-new-runtime', SOURCE, doc)
    assert result['technical_passed'] is True
    assert 'method-html-svg-v2@' in result['runtime']['admission']['id']
    assert result['runtime']['engine'] == 'html-svg' and execution.calls == 1


def test_candidate_is_not_advertised_and_proven_exact_renderer_is_required_for_admission(tmp_path, monkeypatch):
    execution = SyntheticExecution()
    monkeypatch.setattr(renderer, 'execute_method_render', execution)
    value = renderer.MethodAnimationRenderer(tmp_path / 'render', IMAGE, enabled=True, candidate_engines=['canvas'])
    assert value.capabilities()['allowed_engines'] == ['html-svg']
    result = value.render('canvas-proof', dict(SOURCE, engine='canvas'), native_document('canvas'))
    assert result['technical_passed'] is True and result['runtime']['engine'] == 'canvas'
    capabilities = value.capabilities()
    admission = dict(schema='video.animation-engine-admission.v1', assets=capabilities['assets'],
        **{key: capabilities['runtime_identity'][key] for key in
           ('image_digest', 'host_sha256', 'engine_runtime_sha256')},
        evidence={'canvas': dict(operation_id='canvas-proof', evidence_sha256=result['technical']['evidence_sha256'])})
    path = tmp_path / 'engine-admission.json'
    path.write_bytes(canonical_bytes(admission))
    admitted = renderer.MethodAnimationRenderer(value.root, IMAGE, enabled=True, engine_admission_file=path)
    assert admitted.capabilities()['allowed_engines'] == ['html-svg', 'canvas']
    admitted.render('canvas-admitted', dict(SOURCE, engine='canvas'), native_document('canvas'))
    with pytest.raises(ServiceError, match='admission_changed'):
        renderer.MethodAnimationRenderer(value.root, NEW_IMAGE, engine_admission_file=path).capabilities()
    admission['evidence']['canvas']['evidence_sha256'] = 'f' * 64
    path.write_bytes(canonical_bytes(admission))
    with pytest.raises(ServiceError, match='admission_unproven'):
        admitted.capabilities()
    assert execution.calls == 2


@pytest.mark.parametrize('tamper', ['engine', 'runtime', 'context', 'reverse', 'idle', 'reload', 'probe'])
def test_native_context_and_seek_evidence_cannot_be_relabelled(tmp_path, monkeypatch, tamper):
    execution = SyntheticExecution()
    monkeypatch.setattr(renderer, 'execute_method_render', execution)
    value = renderer.MethodAnimationRenderer(tmp_path / 'render', IMAGE, enabled=True, candidate_engines=['canvas'])
    value.render('native-evidence', dict(SOURCE, engine='canvas'), native_document('canvas'))
    root = value._directory('native-evidence')
    path = root / 'work/render-receipt.json'
    receipt = json.loads(path.read_bytes())
    if tamper == 'engine':
        receipt['engine'] = 'three'
    elif tamper == 'runtime':
        receipt['engine_runtime_sha256'] = 'f' * 64
    elif tamper == 'context':
        receipt['engine_observation']['contexts'][0]['kind'] = 'webgl2'
    elif tamper in {'reverse', 'idle', 'reload'}:
        receipt['seek_checks'][{'reverse': 'non_monotonic_seek_verified', 'idle': 'idle_frame_verified',
                                'reload': 'fresh_load_verified'}[tamper]] = False
    else:
        (root / 'work/frames' / receipt['seek_checks']['probes'][0]['name']).write_bytes(b'changed')
    path.write_bytes(canonical_bytes(receipt))
    with pytest.raises(ServiceError):
        value.lookup('native-evidence')
    assert execution.calls == 1


@pytest.mark.parametrize('context_count', [500, 501])
def test_native_receipt_context_limit_matches_the_runtime_budget(tmp_path, monkeypatch, context_count):
    def execute(directory):
        outcome = SyntheticExecution()(directory)
        path = Path(directory) / 'work/render-receipt.json'
        receipt = json.loads(path.read_bytes())
        context = receipt['engine_observation']['contexts'][0]
        receipt['engine_observation']['contexts'] = [dict(context) for _ in range(context_count)]
        path.write_bytes(canonical_bytes(receipt))
        return outcome
    monkeypatch.setattr(renderer, 'execute_method_render', execute)
    value = renderer.MethodAnimationRenderer(tmp_path / 'render', IMAGE, enabled=True, candidate_engines=['canvas'])
    if context_count == 500:
        assert value.render('many-native-contexts', dict(SOURCE, engine='canvas'), native_document('canvas'))['technical_passed'] is True
    else:
        with pytest.raises(ServiceError, match='engine_evidence_invalid'):
            value.render('many-native-contexts', dict(SOURCE, engine='canvas'), native_document('canvas'))


def test_engine_runtime_staged_bytes_remain_bound_after_restart(tmp_path, monkeypatch):
    execution = SyntheticExecution()
    monkeypatch.setattr(renderer, 'execute_method_render', execution)
    value = renderer.MethodAnimationRenderer(tmp_path / 'render', IMAGE, enabled=True, candidate_engines=['canvas'])
    result = value.render('native-staged', dict(SOURCE, engine='canvas'), native_document('canvas'))
    restarted = renderer.MethodAnimationRenderer(value.root, NEW_IMAGE)
    assert restarted.lookup('native-staged') == result
    path = value._directory('native-staged') / 'engine_runtime.mjs'
    path.write_bytes(b'changed trusted runtime')
    with pytest.raises(ServiceError, match='runtime_changed'):
        restarted.lookup('native-staged')
    assert execution.calls == 1


def test_hyperframes_new_request_binds_project_source_and_runtime_without_relabelling_native(tmp_path):
    old = renderer.MethodAnimationRenderer(tmp_path / 'old', IMAGE)
    new = renderer.MethodAnimationRenderer(tmp_path / 'new', IMAGE, hyperframes=True)
    legacy = renderer.MethodAnimationRenderer(tmp_path / 'legacy', IMAGE, hyperframes=True, legacy_bridge=True)
    frozen = new._snapshot('hf-native', SOURCE, document(), [])
    request = frozen['request']
    assert request['schema'] == 'video.animation-method-render-request.v3'
    assert request['legacy_bridge'] is False
    assert request['project']['entry'] == 'scene.html'
    assert request['project']['scenes'][0]['source_sha256'] == hashlib.sha256(
        SOURCE['files']['scene.html'].encode()).hexdigest()
    assert request['project_sha256'] == digest(request['project'])
    assert request['project_runtime_sha256'] == hashlib.sha256(renderer.PROJECT_RUNTIME.read_bytes()).hexdigest()
    assert request['hyperframes_core_sha256'] == renderer.HYPERFRAMES_CORE_SHA256
    assert old._snapshot('old-native', SOURCE, document(), [])['request']['schema'].endswith('.v1')
    assert legacy._snapshot('hf-legacy', SOURCE, document(), [])['request']['legacy_bridge'] is True
    assert 'method-hyperframes-v3@' in new.capabilities()['runtime_identity']['admission_id']


def test_hyperframes_cannot_inherit_old_engine_admission_or_unbound_bridge(tmp_path):
    old = renderer.MethodAnimationRenderer(tmp_path / 'old', IMAGE)
    capabilities = old.capabilities()
    admission = dict(schema='video.animation-engine-admission.v1', assets=capabilities['assets'],
        **{key: capabilities['runtime_identity'][key] for key in
           ('image_digest', 'host_sha256', 'engine_runtime_sha256')}, evidence={})
    path = tmp_path / 'old-admission.json'
    path.write_bytes(canonical_bytes(admission))
    with pytest.raises(ServiceError, match='admission_changed'):
        renderer.MethodAnimationRenderer(tmp_path / 'new', IMAGE, hyperframes=True,
                                        engine_admission_file=path).capabilities()
    with pytest.raises(ServiceError, match='config_invalid'):
        renderer.MethodAnimationRenderer(tmp_path / 'invalid', IMAGE, legacy_bridge=True)


def test_hyperframes_stages_bound_module_and_rejects_old_renderer_receipt(tmp_path, monkeypatch):
    execution = SyntheticExecution()
    monkeypatch.setattr(renderer, 'execute_method_render', execution)
    value = renderer.MethodAnimationRenderer(tmp_path / 'render', IMAGE, enabled=True, hyperframes=True)
    with pytest.raises(ServiceError, match='receipt_invalid'):
        value.render('hf-no-old-proof', SOURCE, document())
    root = value._directory('hf-no-old-proof')
    request = json.loads((root / 'input/request.json').read_bytes())
    assert hashlib.sha256((root / 'hyperframes_project.mjs').read_bytes()).hexdigest() == request['project_runtime_sha256']
    assert execution.calls == 1
