"""Keep the existing admitted film release usable after an optional host update."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench import film_production_hosts as hosts
from video_workbench.film_production_config import FilmProductionSettings
from video_workbench.ink_landscape_library import descriptor, read_assets
from test_film_production_config import release


@pytest.fixture
def image_hosts(tmp_path, monkeypatch):
    root = tmp_path / 'image-hosts'
    root.mkdir()
    # A Linux image uses Git's canonical LF blobs. Windows checkouts can use
    # CRLF for the five unchanged hosts; fixtures reproduce the image bytes.
    for name in hosts.HOST_NAMES:
        (root / name).write_bytes((hosts.ROOT / name).read_bytes().replace(b'\r\n', b'\n'))
    (root / 'legacy').mkdir()
    (root / hosts.LEGACY_REALM).write_bytes((hosts.ROOT / hosts.LEGACY_REALM).read_bytes())
    shutil.copytree(hosts.ROOT / hosts.ARCHIVE_DIRECTORY, root / hosts.ARCHIVE_DIRECTORY)
    monkeypatch.setattr(hosts, 'ROOT', root)
    return root


def hashes(root):
    return {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in hosts.HOST_NAMES}


def legacy_release(tmp_path):
    value, path = release(tmp_path)
    pinned = deepcopy(hosts.LEGACY_V3_HOSTS)
    value['trusted_host_sha256'] = pinned
    admission = value['execution_admission']
    admission['trusted_host_sha256'] = deepcopy(pinned)
    admission['sha256'] = digest({key: item for key, item in admission.items() if key != 'sha256'})
    capabilities = value['runtime_capabilities']
    capabilities.update(schema='video.animation-runtime-capabilities.v3', authoring_libraries={},
        drawing_libraries={'ink-landscape': descriptor()}, assets=descriptor()['assets'])
    capabilities['runtime_identity']['host_sha256'] = digest(pinned)
    path.write_text(json.dumps(value), encoding='utf-8')
    assets = tmp_path / 'assets'
    assets.mkdir()
    for name, raw in read_assets().items():
        (assets / name).write_bytes(raw)
    return value, path, assets


def test_preserved_realm_is_the_exact_original_admitted_blob():
    assert hashlib.sha256((hosts.ROOT / hosts.LEGACY_REALM).read_bytes()).hexdigest() == hosts.LEGACY_V3_HOSTS['hyperframes_film_realm.mjs']


@pytest.mark.parametrize('schema', ['video.animation-runtime-capabilities.v1', 'video.animation-runtime-capabilities.v4'])
def test_current_hosts_take_priority_without_reading_legacy(image_hosts, schema):
    pinned = hashes(image_hosts)
    (image_hosts / hosts.LEGACY_REALM).unlink()
    selected = hosts.read_image_host_files(pinned, dict(schema=schema, spatial_libraries={'current-only': {}}))
    assert {name: hashlib.sha256(raw).hexdigest() for name, raw in selected.items()} == pinned


def test_existing_v3_full_configuration_keeps_exact_admission_and_feature_gate(image_hosts, tmp_path):
    value, path, assets = legacy_release(tmp_path)
    before = path.read_bytes()
    selected = FilmProductionSettings.from_env(dict(VIDEO_FILM_PRODUCTION_ENABLED='1',
        VIDEO_FILM_PRODUCTION_RELEASE_FILE=str(path), VIDEO_FILM_PRODUCTION_ASSET_DIRECTORY=str(assets)))
    assert selected.enabled is True
    assert selected.trusted_host_sha256 == hosts.LEGACY_V3_HOSTS
    assert selected.runtime_capabilities == value['runtime_capabilities']
    assert selected.admission == value['execution_admission']
    assert {name: hashlib.sha256(raw).hexdigest() for name, raw in selected.host_files.items()} == hosts.LEGACY_V3_HOSTS
    assert selected.host_files['hyperframes_film_realm.mjs'] != (image_hosts / 'hyperframes_film_realm.mjs').read_bytes()
    assert path.read_bytes() == before


@pytest.mark.parametrize('capabilities', [
    {'schema': 'video.animation-runtime-capabilities.v4', 'spatial_libraries': {}},
    {'schema': 'video.animation-runtime-capabilities.v3', 'spatial_libraries': {'three-spatial': {}}},
    {'schema': 'video.animation-runtime-capabilities.v1'},
])
def test_old_hosts_cannot_authorize_a_different_capability_scope(image_hosts, capabilities):
    with pytest.raises(ValueError):
        hosts.read_image_host_files(hosts.LEGACY_V3_HOSTS, capabilities)


@pytest.mark.parametrize('mutation', ['unknown_pin', 'missing_pin', 'missing_legacy', 'changed_legacy', 'changed_other_host'])
def test_compatibility_rejects_unreviewed_or_incomplete_host_sets(image_hosts, mutation):
    pinned = deepcopy(hosts.LEGACY_V3_HOSTS)
    if mutation == 'unknown_pin':
        pinned['hyperframes_film_root.mjs'] = 'a' * 64
    elif mutation == 'missing_pin':
        pinned.pop('hyperframes_film_root.mjs')
    elif mutation == 'missing_legacy':
        (image_hosts / hosts.ARCHIVE_DIRECTORY / '060a-canonical/hyperframes_film_realm.mjs').unlink()
    elif mutation == 'changed_legacy':
        (image_hosts / hosts.ARCHIVE_DIRECTORY / '060a-canonical/hyperframes_film_realm.mjs').write_bytes(b'changed old executable host')
    else:
        (image_hosts / hosts.ARCHIVE_DIRECTORY / '060a-canonical/hyperframes_film_channel.mjs').write_bytes(b'changed archived companion host')
    with pytest.raises((ValueError, ServiceError)):
        hosts.read_image_host_files(pinned, {'schema': 'video.animation-runtime-capabilities.v3'})


def test_legacy_selection_does_not_bypass_actual_asset_validation(image_hosts, tmp_path):
    _, path, assets = legacy_release(tmp_path)
    (assets / 'ink-landscape.mjs').write_bytes(b'unadmitted bytes')
    with pytest.raises(ValueError, match='does not match installed hosts and assets'):
        FilmProductionSettings.from_env(dict(VIDEO_FILM_PRODUCTION_ENABLED='1',
            VIDEO_FILM_PRODUCTION_RELEASE_FILE=str(path), VIDEO_FILM_PRODUCTION_ASSET_DIRECTORY=str(assets)))


@pytest.fixture
def deployed_image_hosts(tmp_path, monkeypatch):
    """Exact original CRLF bytes, independently pinned by the deployed release."""
    root = tmp_path / 'deployed-image-hosts'
    root.mkdir()
    for name in hosts.HOST_NAMES:
        (root / name).write_bytes((hosts.ROOT / name).read_bytes())
    shutil.copytree(hosts.ROOT / 'legacy', root / 'legacy')
    monkeypatch.setattr(hosts, 'ROOT', root)
    return root


def old_v4_capabilities():
    return dict(schema='video.animation-runtime-capabilities.v4',
        runtime_identity=dict(host_sha256=digest(hosts.ARCHIVED_V4_HOSTS)))


def test_v4_archive_restores_only_the_exact_complete_previous_host_set(deployed_image_hosts):
    selected = hosts.read_image_host_files(deepcopy(hosts.ARCHIVED_V4_HOSTS), old_v4_capabilities())
    assert set(selected) == hosts.HOST_NAMES
    assert {name: hashlib.sha256(raw).hexdigest() for name, raw in selected.items()} == hosts.ARCHIVED_V4_HOSTS
    for name in ('hyperframes_film.mjs', 'hyperframes_film_root.mjs'):
        assert b'\r\n' in selected[name]
        assert selected[name] != (deployed_image_hosts / name).read_bytes()
    for name in hosts.HOST_NAMES - {'hyperframes_film.mjs', 'hyperframes_film_root.mjs'}:
        assert selected[name] == (deployed_image_hosts / name).read_bytes()
    # Current release remains the default when its full measured identity is requested.
    assert hosts.read_image_host_files(hashes(deployed_image_hosts), {'schema': 'current'}) == {
        name:(deployed_image_hosts / name).read_bytes() for name in hosts.HOST_NAMES}


def test_v4_archive_is_independent_of_new_linux_current_host_line_endings(deployed_image_hosts):
    for name in hosts.HOST_NAMES:
        path = deployed_image_hosts / name
        path.write_bytes(path.read_bytes().replace(b'\r\n', b'\n'))
    selected = hosts.read_image_host_files(hosts.ARCHIVED_V4_HOSTS, old_v4_capabilities())
    assert {name:hashlib.sha256(raw).hexdigest() for name,raw in selected.items()} == hosts.ARCHIVED_V4_HOSTS
    assert all(b'\r\n' in raw for raw in selected.values())
    assert hashes(deployed_image_hosts) != hosts.ARCHIVED_V4_HOSTS


def test_mixed_v5_archive_selects_the_admitted_hosts_after_a_clean_rebuild(deployed_image_hosts):
    for name in hosts.HOST_NAMES:
        path = deployed_image_hosts / name
        path.write_bytes(path.read_bytes().replace(b'\r\n', b'\n'))
    pinned = deepcopy(hosts.ARCHIVED_MIXED_V5_HOSTS)
    caps = dict(schema='video.animation-runtime-capabilities.v5',
        runtime_identity=dict(host_sha256=digest(pinned)))
    selected = hosts.read_image_host_files(pinned, caps)
    assert {name: hashlib.sha256(raw).hexdigest() for name, raw in selected.items()} == pinned
    assert selected['hyperframes_film_root.mjs'] != (deployed_image_hosts / 'hyperframes_film_root.mjs').read_bytes()
    with pytest.raises(ValueError):
        hosts.read_image_host_files(pinned, dict(caps, schema='video.animation-runtime-capabilities.v4'))
    with pytest.raises(ValueError):
        hosts.read_image_host_files(pinned, dict(caps, runtime_identity=dict(host_sha256='a' * 64)))


@pytest.mark.parametrize('mutation', ['wrong_schema', 'wrong_identity', 'missing_identity', 'new_composition'])
def test_v4_archive_cannot_broaden_the_current_author_capabilities(deployed_image_hosts, mutation):
    caps = old_v4_capabilities()
    if mutation == 'wrong_schema': caps['schema'] = 'video.animation-runtime-capabilities.v5'
    elif mutation == 'wrong_identity': caps['runtime_identity']['host_sha256'] = 'a' * 64
    elif mutation == 'missing_identity': caps.pop('runtime_identity')
    else: caps['composition_libraries'] = {}
    with pytest.raises(ValueError):
        hosts.read_image_host_files(hosts.ARCHIVED_V4_HOSTS, caps)


@pytest.mark.parametrize('mutation', ['manifest', 'archived_blob', 'companion_blob', 'missing_blob',
    'extra_file', 'extra_directory', 'packaging', 'mixed_set'])
def test_v4_archive_rejects_tamper_partial_inventory_and_mixed_host_sets(deployed_image_hosts, mutation):
    archive = deployed_image_hosts / hosts.ARCHIVE_DIRECTORY
    pinned = deepcopy(hosts.ARCHIVED_V4_HOSTS)
    if mutation == 'manifest':
        (archive / 'manifest.json').write_bytes((archive / 'manifest.json').read_bytes() + b'\n')
    elif mutation == 'archived_blob':
        (archive / '060a-deployed/hyperframes_film_root.mjs').write_bytes(b'changed executable')
    elif mutation == 'companion_blob':
        (archive / '060a-deployed/hyperframes_film_realm_guard.mjs').write_bytes(b'changed archived guard')
    elif mutation == 'missing_blob':
        (archive / '060a-deployed/hyperframes_film.mjs').unlink()
    elif mutation == 'extra_file':
        (archive / 'unlisted.mjs').write_bytes(b'unlisted executable')
    elif mutation == 'extra_directory':
        (archive / 'unlisted-directory').mkdir()
    elif mutation == 'packaging':
        (archive / '.gitattributes').write_bytes(b'*.mjs text eol=lf\n')
    else:
        pinned['hyperframes_film.mjs'] = hashes(deployed_image_hosts)['hyperframes_film.mjs']
    with pytest.raises((ValueError, ServiceError)):
        hosts.read_image_host_files(pinned, old_v4_capabilities())


def test_independent_v4_release_keeps_original_admission_assets_and_disabled_gate(deployed_image_hosts, tmp_path):
    from video_workbench.spatial_three_library import enable_in_capabilities, read_assets as spatial_assets
    value, path = release(tmp_path)
    pinned = deepcopy(hosts.ARCHIVED_V4_HOSTS)
    value['trusted_host_sha256'] = pinned
    value['execution_admission']['trusted_host_sha256'] = deepcopy(pinned)
    value['execution_admission']['sha256'] = digest({key:item for key,item in value['execution_admission'].items() if key != 'sha256'})
    vendor = Path(__file__).resolve().parents[2] / 'video_workbench/motion_renderer/vendor'
    assets = {name:(vendor / name).read_bytes() for name in ('three.module.min.js', 'three.LICENSE.txt')}
    caps = value['runtime_capabilities']
    caps['allowed_engines'].append('three')
    caps['assets'] = {name:hashlib.sha256(raw).hexdigest() for name,raw in assets.items()}
    caps['runtime_identity']['host_sha256'] = digest(pinned)
    value['runtime_capabilities'] = enable_in_capabilities(caps)
    assets.update(spatial_assets())
    asset_directory = tmp_path / 'v4-assets'
    asset_directory.mkdir()
    for name, raw in assets.items(): (asset_directory / name).write_bytes(raw)
    path.write_text(json.dumps(value), encoding='utf-8')
    before = path.read_bytes()
    selected = FilmProductionSettings.from_env(dict(VIDEO_FILM_PRODUCTION_RELEASE_FILE=str(path),
        VIDEO_FILM_PRODUCTION_ASSET_DIRECTORY=str(asset_directory)))
    assert selected.enabled is False
    assert selected.trusted_host_sha256 == pinned
    assert selected.admission == value['execution_admission']
    assert selected.runtime_capabilities == value['runtime_capabilities']
    assert selected.assets == {'assets/' + name:raw for name,raw in assets.items()}
    assert path.read_bytes() == before
