"""Frozen short-film modes; real encoding uses synthetic PNG/probe transport.

These tests do not launch Chromium, render user content, submit a Job, contact
a model or establish renderer admission or artwork performance.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import time

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from video_workbench import hyperframes_film_execution as X
from video_workbench import hyperframes_film_export as E
from video_workbench import hyperframes_film_snapshot as S
from video_workbench.hyperframes_film_browser import verify_film_browser_bundle
from video_workbench.hyperframes_film_limits import (EXPLICIT_SHORT_STREAM_MAX_TIMEOUT_SECONDS,
    FRAME_FILES_MODE, PERSISTENT_LIFECYCLE, STREAM_MODE, capture_timeout_cap, frozen_capture_mode, render_timeout)
from test_hyperframes_film_streaming import long_bundle, synthetic_stream_capture


def short_bundle(mode=None):
    return long_bundle((7, 7, 7, 7, 7), capture_mode=mode, narrated=True)


def changed_root(files, change):
    modified = dict(files)
    root = json.loads(modified['host/config.json'])
    change(root)
    modified['host/config.json'] = canonical_bytes(root)
    manifest = json.loads(modified['browser-manifest.json'])
    manifest['root_config'] = root
    manifest['resources']['host/config.json'].update(
        sha256=S.sha(modified['host/config.json']), bytes=len(modified['host/config.json']))
    modified['browser-manifest.json'] = canonical_bytes(manifest)
    return modified, S.sha(modified['browser-manifest.json'])


def test_840_frame_mode_only_changes_trusted_capture_metadata_not_five_modules_clock_or_wavs():
    historical, _, _ = short_bundle()
    files, checksum, release = short_bundle(STREAM_MODE)
    old = json.loads(historical['host/config.json'])
    root = json.loads(files['host/config.json'])
    assert 'capture_mode' not in old and 'capture_lifecycle' not in old
    assert frozen_capture_mode(old, 840) == FRAME_FILES_MODE
    assert root['capture_mode'] == STREAM_MODE and root['capture_lifecycle'] == PERSISTENT_LIFECYCLE
    assert frozen_capture_mode(root, 840) == STREAM_MODE
    assert set(files) == set(historical)
    assert {name: raw for name, raw in files.items() if name not in {'host/config.json', 'browser-manifest.json'}} \
        == {name: raw for name, raw in historical.items() if name not in {'host/config.json', 'browser-manifest.json'}}
    assert len([name for name in files if name.startswith('project/recordings/')]) == 5
    project = json.loads(files['project/manifest.json'])
    assert len(project['modules']) == 5 and project['clock']['frame_count'] == 840
    assert verify_film_browser_bundle(files, expected_bundle_sha256=checksum)['root_config'] == root
    snapshot = S.freeze_film_execution_snapshot(files, expected_bundle_sha256=checksum,
        project_revision=1, production_run_id='short-persistent-test', timeout_seconds=1200, **release)
    assert S.decode_film_execution_snapshot(snapshot, expected_snapshot_sha256=snapshot['sha256'], **release) == files


@pytest.mark.parametrize('mode,cap', [(None, 1200), (STREAM_MODE, 3600), (FRAME_FILES_MODE, 1200)])
def test_only_explicit_short_stream_mode_has_the_3600_second_cap(mode, cap, monkeypatch, tmp_path):
    files, checksum, release = short_bundle(mode)
    root = json.loads(files['host/config.json'])
    assert capture_timeout_cap(root, 840) == cap
    assert render_timeout(840) == 600
    assert EXPLICIT_SHORT_STREAM_MAX_TIMEOUT_SECONDS == 3600
    accepted = S.freeze_film_execution_snapshot(files, expected_bundle_sha256=checksum,
        project_revision=1, production_run_id='short-persistent-test', timeout_seconds=cap, **release)
    assert S.decode_film_execution_snapshot(accepted, expected_snapshot_sha256=accepted['sha256'], **release) == files
    monkeypatch.setattr(E, '_run', lambda *args, **kwargs: pytest.fail('reject before starting a process'))
    with pytest.raises(ServiceError):
        S.freeze_film_execution_snapshot(files, expected_bundle_sha256=checksum,
            project_revision=1, production_run_id='short-persistent-test', timeout_seconds=cap + 1, **release)
    with pytest.raises(ServiceError):
        E.export_film_browser_bundle(files, expected_bundle_sha256=checksum,
            scratch_dir=tmp_path, timeout_seconds=cap + 1)
    assert list(tmp_path.iterdir()) == []


def test_rehashing_a_legacy_short_timeout_does_not_acquire_the_streaming_grant():
    files, checksum, release = short_bundle()
    snapshot = S.freeze_film_execution_snapshot(files, expected_bundle_sha256=checksum,
        project_revision=1, production_run_id='short-persistent-test', timeout_seconds=1200, **release)
    snapshot['timeout_seconds'] = 3600
    snapshot['sha256'] = digest({key: value for key, value in snapshot.items() if key != 'sha256'})
    with pytest.raises(ServiceError):
        S.decode_film_execution_snapshot(snapshot, expected_snapshot_sha256=snapshot['sha256'], **release)


def test_rehashing_stream_mode_to_frame_files_cannot_keep_a_3600_second_grant():
    files, _, release = short_bundle(STREAM_MODE)
    modified, checksum = changed_root(files, lambda root: (root.update(capture_mode=FRAME_FILES_MODE),
        root.pop('capture_lifecycle')))
    with pytest.raises(ServiceError):
        S.freeze_film_execution_snapshot(modified, expected_bundle_sha256=checksum,
            project_revision=1, production_run_id='short-persistent-test', timeout_seconds=3600, **release)


@pytest.mark.parametrize('mode', [None, STREAM_MODE])
def test_default_short_deadline_remains_600_seconds_for_both_modes(mode):
    files, checksum, release = short_bundle(mode)
    snapshot = S.freeze_film_execution_snapshot(files, expected_bundle_sha256=checksum,
        project_revision=1, production_run_id='short-persistent-test', **release)
    assert snapshot['timeout_seconds'] == 600


@pytest.mark.parametrize('change', [
    lambda root: root.update(capture_mode='unknown-mode'),
    lambda root: root.update(capture_mode=None),
    lambda root: root.update(capture_lifecycle='unknown-lifecycle'),
    lambda root: root.pop('capture_lifecycle'),
    lambda root: root.pop('capture_mode'),
    lambda root: root.update(capture_mode=FRAME_FILES_MODE),
])
def test_rehashed_mode_or_lifecycle_tampering_is_not_valid_compiler_output(change):
    files, _, _ = short_bundle(STREAM_MODE)
    modified, checksum = changed_root(files, change)
    with pytest.raises(ServiceError):
        verify_film_browser_bundle(modified, expected_bundle_sha256=checksum)


def test_historical_short_and_long_bundles_keep_their_original_mode_without_new_fields():
    for durations, expected in [((7, 7, 7, 7, 7), FRAME_FILES_MODE), ((30, 31), STREAM_MODE)]:
        files, checksum, _ = long_bundle(durations)
        root = json.loads(files['host/config.json'])
        assert 'capture_mode' not in root
        assert frozen_capture_mode(root, sum(durations) * 24) == expected
        assert verify_film_browser_bundle(files, expected_bundle_sha256=checksum)['root_config'] == root


def test_malformed_capture_is_rejected_as_a_service_error_before_mode_access(tmp_path):
    files, _, _ = short_bundle(STREAM_MODE)
    with pytest.raises(ServiceError, match='capture_invalid'):
        E._validate_frames(None, tmp_path, json.loads(files['browser-manifest.json']),
            S.sha(files['browser-manifest.json']), json.loads(files['project/manifest.json']))


def test_35_second_stream_uses_one_real_encoder_and_passes_executor_custody_without_changing_sources(
        tmp_path, monkeypatch, record_property):
    if not all(shutil.which(name) for name in ('node', 'ffmpeg', 'ffprobe')):
        pytest.skip('Existing runtime tools required; nothing is downloaded')
    files, checksum, release = short_bundle(STREAM_MODE)
    original = dict(files)
    snapshot = S.freeze_film_execution_snapshot(files, expected_bundle_sha256=checksum,
        project_revision=1, production_run_id='short-persistent-test', timeout_seconds=3600, **release)
    scratch, inputs, output = [tmp_path / name for name in ('scratch', 'inputs', 'output')]
    for path in (scratch, inputs, output):
        path.mkdir()
    synthetic_stream_capture(monkeypatch)
    started = time.monotonic()
    exported = E.export_film_browser_bundle(files, expected_bundle_sha256=checksum,
        scratch_dir=scratch, timeout_seconds=3600)
    elapsed = time.monotonic() - started
    record_property('synthetic_transport_real_encoding_seconds', elapsed)
    assert files == original and not list(scratch.iterdir())
    assert exported.receipt['capture_mode'] == exported.capture['capture_mode'] == STREAM_MODE
    assert exported.receipt['clock']['frame_count'] == 840
    assert exported.receipt['media']['full_decode_passed'] is True
    assert exported.capture['storage']['encoder_invocations'] == 1
    assert exported.capture['storage']['frame_files'] == 0
    assert exported.capture['storage']['peak_pending_frames'] == 1
    assert exported.audio_mix['contains_narration'] is True
    assert len(exported.audio_mix['narration_tracks']) == 5
    staged = X.stage_film_execution_snapshot(inputs.resolve(), snapshot,
        expected_snapshot_sha256=snapshot['sha256'], **release)
    completed = X.run_staged_film(staged, output.resolve(), scratch.resolve(),
        expected_snapshot_sha256=snapshot['sha256'], exporter=lambda *args, **kwargs: exported, **release)
    assert completed['snapshot_sha256'] == snapshot['sha256']
    assert X.verify_completed_film_output(output.resolve(), snapshot=snapshot,
        expected_snapshot_sha256=snapshot['sha256'], **release) == completed
    assert X.read_staged_film_snapshot(staged, expected_snapshot_sha256=snapshot['sha256'], **release)[1] == original
    project = json.loads(files['project/manifest.json'])
    config = json.loads(files['host/config.json'])
    for field in ('receipt', 'capture'):
        receipt, capture = deepcopy(exported.receipt), deepcopy(exported.capture)
        (receipt if field == 'receipt' else capture)['capture_mode'] = FRAME_FILES_MODE
        with pytest.raises(ServiceError, match='capture_mode_mismatch'):
            X._verify_receipt_bindings(snapshot, project, completed, receipt, capture, exported.audio_mix,
                capture_config=config)
