"""Formal preview assembly checks against the existing execution contract."""
from copy import deepcopy
import json

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.film_production_assembly import assemble_film_shot_preview
from video_workbench.hyperframes_film_project import frame_context
from video_workbench.hyperframes_film_snapshot import decode_film_execution_snapshot
import test_creative_film_module_contract as module_fixtures
import test_film_production_assembly as assembly_fixtures


def release_for(value):
    preview_digest = 'sha256:' + '6' * 64
    return dict(image='registry.internal/film-preview:latest@' + preview_digest,
        runtime_fingerprint=dict(value['runtime_fingerprint'], image_digest=preview_digest),
        trusted_host_sha256=deepcopy(value['trusted_host_sha256']))


def decoded(result, release):
    snapshot = result['snapshot']
    return decode_film_execution_snapshot(snapshot, expected_snapshot_sha256=snapshot['sha256'], **release)


def prefix_fixture(tmp_path, monkeypatch):
    film, recordings = module_fixtures.recordings_and_film()
    third = dict(film['scenes'][1], scene_id='scene-2', audio_version_id='audio-2',
        start_seconds=2, end_seconds=3)
    film['scenes'].append(third)
    film['total_seconds'] = 3
    recordings.append(dict(recordings[1], scene_id='scene-2', audio_version_id='audio-2'))

    def complete_film():
        return deepcopy(film), deepcopy(recordings)

    monkeypatch.setattr(module_fixtures, 'recordings_and_film', complete_film)
    monkeypatch.setattr(assembly_fixtures, 'recordings_and_film', complete_film)
    return assembly_fixtures.assembly_input(tmp_path, transform=True)


def test_pre_successor_preview_preserves_source_audio_and_incoming_global_frames(tmp_path, monkeypatch):
    value = prefix_fixture(tmp_path, monkeypatch)
    release = release_for(value)
    before = deepcopy(value)
    result = assemble_film_shot_preview(**value, preview_release=release)
    assert value == before
    snapshot, manifest = result['snapshot'], result['manifest']
    files = decoded(result, release)
    project = json.loads(files['project/manifest.json'])
    assert snapshot['clock']['frame_count'] == 48
    assert manifest['source_clock'] == {'fps': 24, 'frame_count': 72}
    assert manifest['frame_window'] == snapshot['frame_window'] == {'start_frame': 21, 'end_frame': 48}
    assert (manifest['scene_id'], manifest['shot_start_frame'], manifest['shot_end_frame']) == ('scene-1', 24, 48)
    assert manifest['outgoing_transition_available'] is False
    assert manifest['film_sha256'] == value['film_sha256']
    assert manifest['projection_film_sha256'] == snapshot['film_sha256'] != value['film_sha256']
    assert manifest['sources'][-1]['package_sha256'] == digest(value['packages'][-1])
    assert manifest['sha256'] == digest({key: item for key, item in manifest.items() if key != 'sha256'})
    assert project['film']['scenes'] == value['film']['scenes'][:2]
    assert snapshot['window_contains_narration']
    assert files['project/recordings/000.wav'] == value['recordings'][0]['data']
    assert files['project/recordings/001.wav'] == value['recordings'][1]['data']
    assert 'project/recordings/002.wav' not in files
    for name, raw in value['host_files'].items():
        assert files['host/' + name] == raw
    changed_modules = {row['module_id']: row for row in project['modules']}
    original_modules = [pkg['result']['module'] for pkg in value['packages']]
    original_modules.append(value['packages'][-1]['result']['incoming_boundary']['transition_module'])
    for original in original_modules:
        changed = changed_modules[original['module_id']]
        assert changed['engine'] == original['engine']
        assert changed['entry'].endswith('/shot-preview-source.mjs')
        source = files['project/' + changed['entry']].decode()
        assert '/project/' + original['entry'] in source
        assert 'film_sha256: originalHash' in source
        assert value['film_sha256'] in source
        for path, original_source in original['files'].items():
            assert files['project/' + path] == original_source.encode()
    boundary = project['boundaries'][0]
    join = boundary['transition']
    assert manifest['incoming_transition'] == value['packages'][-1]['result']['incoming_boundary']['boundary']['transition']
    assert join['module_sha256'] == changed_modules[join['module_id']]['module_sha256']
    assert boundary['from_module_sha256'] == changed_modules[original_modules[0]['module_id']]['module_sha256']
    assert boundary['to_module_sha256'] == changed_modules[original_modules[1]['module_id']]['module_sha256']
    project_files = {name.removeprefix('project/'): data for name, data in files.items() if name.startswith('project/')}
    at_overlap = frame_context(project_files, 21, expected_manifest_sha256=snapshot['project_manifest_sha256'])
    assert at_overlap['time'] == {'numerator': 7, 'denominator': 8}
    assert [(row['scene_id'], row['local_frame'], row['phase']) for row in at_overlap['scenes']] == [
        ('scene-0', 21, 'active'), ('scene-1', -3, 'entering')]
    assert at_overlap['transitions'] == [{'boundary_index': 0, 'module_id': join['module_id']}]
    assert at_overlap['narration_windows'][0]['source_start_sample'] == 21000
    assert assemble_film_shot_preview(**dict(value, recordings=value['recordings'][:2]),
        preview_release=release) == result


def test_final_shot_preview_keeps_original_module_entry_when_hash_is_unchanged(tmp_path):
    value = assembly_fixtures.assembly_input(tmp_path)
    release = release_for(value)
    result = assemble_film_shot_preview(**value, preview_release=release)
    assert result['snapshot']['frame_window'] == {'start_frame': 24, 'end_frame': 48}
    assert result['snapshot']['film_sha256'] == value['film_sha256']
    files = decoded(result, release)
    assert not any(name.endswith('/shot-preview-source.mjs') for name in files)


def test_preview_rejects_an_unrelated_renderer_or_a_mismatched_predecessor(tmp_path):
    value = assembly_fixtures.assembly_input(tmp_path, wrong_predecessor=True)
    release = release_for(value)
    with pytest.raises(ServiceError, match='exact_predecessor_mismatch'):
        assemble_film_shot_preview(**value, preview_release=release)
    release['trusted_host_sha256']['hyperframes_film.mjs'] = 'a' * 64
    with pytest.raises(ServiceError, match='film_shot_preview_release_unavailable'):
        assemble_film_shot_preview(**value, preview_release=release)


def test_preview_snapshot_binds_the_same_production_timeline(tmp_path, monkeypatch):
    value = prefix_fixture(tmp_path, monkeypatch)
    release = release_for(value)
    timeline = 'd' * 64
    result = assemble_film_shot_preview(**dict(value, production_timeline_sha256=timeline), preview_release=release)
    assert result['snapshot']['production_timeline_sha256'] == result['manifest']['production_timeline_sha256'] == timeline
    assert decoded(result, release)
