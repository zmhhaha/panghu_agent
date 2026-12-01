"""Consumer validators preserve frozen source clocks while accepting explicit capture."""
from copy import deepcopy
import json

import pytest

from agent_service.contracts import ServiceError
from video_workbench.hyperframes_film_browser import HOST_NAMES, compile_film_browser_bundle
from video_workbench import hyperframes_film_snapshot as S
from test_hyperframes_film_snapshot import snapshot_fixture, resign


def explicit_bundle():
    old, files, release = snapshot_fixture()
    bundle = compile_film_browser_bundle(
        {name[len('project/'):]: raw for name, raw in files.items() if name.startswith('project/')},
        expected_project_manifest_sha256=old['project_manifest_sha256'],
        width=old['width'], height=old['height'],
        host_files={name: files['host/' + name] for name in HOST_NAMES},
        capture_mode='streaming-png-v2')
    return old, bundle, release


def test_consumer_accepts_explicit_short_stream_without_rewriting_old_sources_or_clock():
    old, bundle, release = explicit_bundle()
    new = S.freeze_film_execution_snapshot(bundle,
        expected_bundle_sha256=S.sha(bundle['browser-manifest.json']),
        project_revision=old['project_revision'], production_run_id=old['production_run_id'],
        timeout_seconds=3600, **release)
    assert S.decode_film_execution_snapshot(new, expected_snapshot_sha256=new['sha256'], **release) == bundle
    assert new['clock'] == old['clock'] and new['recording_sha256'] == old['recording_sha256']
    assert new['module_sha256'] == old['module_sha256'] and old['timeout_seconds'] == 600
    config = json.loads(bundle['host/config.json'])
    assert config['capture_mode'] == 'streaming-png-v2'
    assert config['capture_lifecycle'] == 'persistent-active-modules-v1'


def test_local_window_keeps_full_source_and_rejects_resealed_narration_claim():
    old, bundle, release = explicit_bundle()
    new = S.freeze_film_execution_snapshot(bundle,
        expected_bundle_sha256=S.sha(bundle['browser-manifest.json']),
        project_revision=old['project_revision'], production_run_id=old['production_run_id'],
        timeout_seconds=300, frame_window=dict(start_frame=12, end_frame=24), **release)
    assert new['clock'] == old['clock'] and new['clock']['frame_count'] == 56
    assert new['frame_window'] == dict(start_frame=12, end_frame=24)
    assert S.decode_film_execution_snapshot(new, expected_snapshot_sha256=new['sha256'], **release) == bundle
    modified = deepcopy(new)
    modified['window_contains_narration'] = not modified['window_contains_narration']
    resign(modified)
    with pytest.raises(ServiceError, match='metadata_changed'):
        S.decode_film_execution_snapshot(modified, expected_snapshot_sha256=modified['sha256'], **release)
