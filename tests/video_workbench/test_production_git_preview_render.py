from hashlib import sha256
import json

import pytest

from agent_service.contracts import ServiceError
from video_workbench.hyperframes_film_snapshot import decode_film_execution_snapshot
from video_workbench.production_git_preview_render import build_git_preview_snapshot, overlay_git_source
from test_hyperframes_film_snapshot import snapshot_fixture


def test_git_edit_preserves_original_timeline_hosts_assets_and_other_modules():
    base, files, release = snapshot_fixture()
    original = json.loads(files['project/manifest.json'])
    index = 1
    module_id = original['scenes'][index]['module_id']
    module = next(row for row in original['modules'] if row['module_id'] == module_id)
    entry = 'project/' + module['entry']
    candidate = files[entry] + b'\n// exact Git edit\n'

    updated = overlay_git_source(base, files, index, entry, candidate, 5)
    changed = decode_film_execution_snapshot(updated, expected_snapshot_sha256=updated['sha256'], **release)
    manifest = json.loads(changed['project/manifest.json'])
    assert updated['clock'] == base['clock']
    assert updated['film_sha256'] == base['film_sha256']
    assert updated['recording_sha256'] == base['recording_sha256']
    assert updated['project_revision'] == 5
    assert changed[entry] == candidate and files[entry] != candidate
    assert updated['module_sha256'][module_id] != base['module_sha256'][module_id]
    assert {name for name, old in base['module_sha256'].items()
            if updated['module_sha256'][name] != old} == {module_id}
    assert all(changed[path] == value for path, value in files.items()
               if path.startswith(('host/hyperframes_', 'project/recordings/', 'project/assets/')))
    changed_hash = updated['module_sha256'][module_id]
    assert manifest['boundaries'][index - 1]['to_module_sha256'] == changed_hash
    assert manifest['boundaries'][index]['from_module_sha256'] == changed_hash
    assert next(row for row in manifest['modules'] if row['module_id'] == module_id)['files_sha256'][module['entry']] == sha256(candidate).hexdigest()


def test_git_edit_refuses_another_shot_entry_and_non_utf8_source():
    base, files, _ = snapshot_fixture()
    manifest = json.loads(files['project/manifest.json'])
    first = next(row for row in manifest['modules'] if row['module_id'] == manifest['scenes'][0]['module_id'])
    path = 'project/' + first['entry']
    with pytest.raises(ServiceError, match='production_git_preview_source_invalid'):
        overlay_git_source(base, files, 1, path, b'export const edit = true', 5)
    with pytest.raises(ServiceError, match='production_git_preview_source_invalid'):
        overlay_git_source(base, files, 0, path, b'\xff', 5)


def test_local_git_snapshot_keeps_source_assets_and_global_clock_on_admitted_preview_image():
    base, files, release = snapshot_fixture()
    variant = dict(release, image='renderer-preview:latest@sha256:' + 'a' * 64,
                   runtime_fingerprint=dict(release['runtime_fingerprint'], image_digest='sha256:' + 'a' * 64))
    frame_window = dict(start_frame=5, end_frame=18)
    scoped = build_git_preview_snapshot(base, frame_window=frame_window, preview_release=variant)
    decoded = decode_film_execution_snapshot(scoped, expected_snapshot_sha256=scoped['sha256'], **variant)
    assert scoped['frame_window'] == frame_window and scoped['clock'] == base['clock']
    assert scoped['module_sha256'] == base['module_sha256']
    assert all(decoded[key] == value for key, value in files.items() if key.startswith(
        ('project/modules/', 'project/recordings/', 'project/assets/', 'host/hyperframes_')))
    with pytest.raises(ServiceError, match='production_git_preview_release_unavailable'):
        build_git_preview_snapshot(base, frame_window=frame_window, preview_release=dict(variant,
            trusted_host_sha256=dict.fromkeys(release['trusted_host_sha256'], 'f' * 64)))
