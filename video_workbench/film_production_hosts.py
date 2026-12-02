"""Select exact image-owned hosts without changing an admitted film release."""
import hashlib
import json
from pathlib import Path

from agent_service.contracts import digest
from .hyperframes_film_browser import HOST_NAMES
from .hyperframes_film_execution import _directory, _ordinary

ROOT = Path(__file__).parent / 'motion_renderer'
LEGACY_REALM = 'legacy/hyperframes_film_realm_v1.mjs'
# The complete previously admitted v3 host set, before Three appearance support.
LEGACY_V3_HOSTS = {
    'hyperframes_film.mjs': 'd16ac2dfda228249240b07300694b804a93aeb087633dd6c3f66d6af1689eebb',
    'hyperframes_film_browser.mjs': '354a1577e20c8a1c64ee755d167d132290b369d58ce5e86e445161f14d0f845a',
    'hyperframes_film_channel.mjs': '629c6fc7a5bcdcd70a06207cda60ac35d51e264ac0cc048cefbce1d1c787ea33',
    'hyperframes_film_realm.mjs': '0b58f10bac9b21301e788422e19f445e547cef5e6fe1d8de024838b84f1bb3ba',
    'hyperframes_film_realm_guard.mjs': 'fcc860ee4e375c716024b67c8b388dc376f32b0d8518c5e2eeddb12a7bd2a08e',
    'hyperframes_film_root.mjs': '3bc525b91ca884beab5f6fde94bfd6a556f79677f85ea0403dc7ddfb805be837',
}
ARCHIVE_DIRECTORY = 'legacy/film-host-archives'
ARCHIVE_MANIFEST_SHA256 = '566aa484b918ef854f8c81f05f0491db4a3c9e2a0e69805ca2fbb5631c87c204'
# Exact previous ordinary/independent-preview release. An archive is only a
# byte source for a separately admitted release; it grants no author or engine.
ARCHIVED_V4_HOSTS = {
    'hyperframes_film.mjs': '436d8f8a8360f81c95517fac5d84acff6203f233e8bbb9898bfbc33a566bb313',
    'hyperframes_film_browser.mjs': 'daf6b4b22151e60848e4089e5da2762d583f8640a85205551a44040b413d6f39',
    'hyperframes_film_channel.mjs': '02d716ccd9c0fbfd88e3e096b45aa950d2d4f661f28a0a978301dc70a453c393',
    'hyperframes_film_realm.mjs': '0fa99b63055ace95e2a725f25acac76178839e9f3d602a61c9486aae9265c61d',
    'hyperframes_film_realm_guard.mjs': 'ccf7dfea98a56cb0d22b58d0745d3e5f08917e31edc491862ed021ae68d8155e',
    'hyperframes_film_root.mjs': 'e0f497dc2a74d021925c21caf02eb2f5b8464689a7791eb249f83d7df318e7a0',
}
ARCHIVED_MIXED_V5_HOSTS = {
    **ARCHIVED_V4_HOSTS,
    'hyperframes_film.mjs': '3dec6089910612dd68e1ca4e2d36ae76c121b99000391647176d45cff0d0e4d6',
    'hyperframes_film_root.mjs': '7e2c11e4980c8b994099010439734e1580ee8e2a527219ac9fb1bb7224fd580a',
}


def _hashes(files):
    return {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()}


def _archive_files(set_name, hosts):
    """Read only a fixed, image-owned, hash-addressed inventory, never a URL."""
    directory = _directory(ROOT / ARCHIVE_DIRECTORY)
    raw = _ordinary(directory / 'manifest.json', 64 * 1024)
    if hashlib.sha256(raw).hexdigest() != ARCHIVE_MANIFEST_SHA256:
        raise ValueError('Film host archive manifest changed')
    manifest = json.loads(raw)
    expected_sets = {'canonical-v3': LEGACY_V3_HOSTS, 'deployed-v4': ARCHIVED_V4_HOSTS,
                     'deployed-mixed-v5': ARCHIVED_MIXED_V5_HOSTS}
    if (manifest.get('schema') != 'video.film-image-host-archive.v1'
            or set(manifest['sets']) != set(expected_sets)):
        raise ValueError('Film host archive inventory changed')
    inventory = {'manifest.json', '.gitattributes'}
    for key, pins in expected_sets.items():
        archived = manifest['sets'][key]
        if (archived['host_files_sha256'] != pins or archived['host_identity_sha256'] != digest(pins)
                or set(archived['files']) != HOST_NAMES):
            raise ValueError('Film host archive identity changed')
        for spec in archived['files'].values():
            if spec['source'] == 'archive':
                inventory.add(spec['path'])
    expected_directories = {str(parent).replace('\\', '/') for name in inventory
        for parent in Path(name).parents if str(parent) != '.'}
    actual = set()
    for path in directory.rglob('*'):
        if path.is_symlink() or bool(getattr(path, 'is_junction', lambda: False)()):
            raise ValueError('Film host archive links are not allowed')
        if path.is_file():
            actual.add(path.relative_to(directory).as_posix())
        elif not path.is_dir() or path.relative_to(directory).as_posix() not in expected_directories:
            raise ValueError('Film host archive inventory changed')
    if actual != inventory:
        raise ValueError('Film host archive inventory changed')
    attributes = _ordinary(directory / '.gitattributes', 1024)
    if hashlib.sha256(attributes).hexdigest() != manifest['packaging']['.gitattributes']:
        raise ValueError('Film host archive packaging changed')
    selected = {}
    for name, spec in manifest['sets'][set_name]['files'].items():
        # These paths are authenticated by the fixed manifest hash. They cannot
        # originate in a request, release JSON, module, or artifact package.
        if spec['source'] != 'archive':
            raise ValueError('Film host archive must be self-contained')
        selected[name] = _ordinary(directory / spec['path'], 2 * 1024 * 1024)
    if _hashes(selected) != hosts:
        raise ValueError('Film production archived hosts do not match the image')
    return selected


def read_image_host_files(hosts, capabilities):
    """The operator's release selects hashes, never executable paths or code."""
    current = {name: _ordinary(ROOT / name, 2 * 1024 * 1024) for name in HOST_NAMES}
    if _hashes(current) == hosts:
        return current
    if (hosts == ARCHIVED_V4_HOSTS
            and capabilities.get('schema') == 'video.animation-runtime-capabilities.v4'
            and 'composition_libraries' not in capabilities
            and type(capabilities.get('runtime_identity')) is dict
            and capabilities['runtime_identity'].get('host_sha256') == digest(hosts)):
        return _archive_files('deployed-v4', hosts)
    if (hosts == LEGACY_V3_HOSTS and capabilities.get('schema') == 'video.animation-runtime-capabilities.v3'
            and not capabilities.get('spatial_libraries')):
        return _archive_files('canonical-v3', hosts)
    if (hosts == ARCHIVED_MIXED_V5_HOSTS
            and capabilities.get('schema') == 'video.animation-runtime-capabilities.v5'
            and type(capabilities.get('runtime_identity')) is dict
            and capabilities['runtime_identity'].get('host_sha256') == digest(hosts)):
        return _archive_files('deployed-mixed-v5', hosts)
    raise ValueError('Film production hosts do not match the image')
