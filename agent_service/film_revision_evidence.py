"""Immutable sampled images supplied to a formal shot author revision."""

from copy import deepcopy
import hashlib
import math
import re

from .contracts import ServiceError, digest


SCHEMA = 'video.film-shot-revision-evidence.v1'
MANIFEST_NAME = 'film-shot-revision-evidence.json'
MAX_MANIFEST_BYTES = 16 * 1024
MAX_FRAMES = 4
MAX_FILM_FRAMES = 600 * 24
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 4 * 1024 * 1024
SOURCE_FIELDS = frozenset({'run_id', 'scene_id', 'module_version_id', 'film_sha256',
    'preview_id', 'preview_sha256', 'preview_snapshot_sha256', 'sampling_manifest_sha256', 'frame_window'})
_SHA = re.compile(r'[a-f0-9]{64}')
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}')
_MEDIA = {'image/png': 'png', 'image/jpeg': 'jpg'}


def require(condition, code='film_revision_evidence_invalid', status=422):
    if not condition:
        raise ServiceError(code, status)


def _checksum(value):
    return type(value) is str and _SHA.fullmatch(value)


def _mime(raw):
    if raw.startswith(bytes((137, 80, 78, 71, 13, 10, 26, 10))):
        return 'image/png'
    if raw.startswith(bytes((255, 216, 255))):
        return 'image/jpeg'
    raise ServiceError('film_revision_evidence_image_invalid', 422)


def _source(source):
    require(type(source) is dict and set(source) == SOURCE_FIELDS)
    require(all(type(source[key]) is str and _ID.fullmatch(source[key])
        for key in ('run_id', 'scene_id', 'module_version_id', 'preview_id')))
    require(all(_checksum(source[key])
        for key in ('film_sha256', 'preview_sha256', 'preview_snapshot_sha256', 'sampling_manifest_sha256')))
    window = source['frame_window']
    require(type(window) is dict and set(window) == {'start_frame', 'end_frame'}
        and all(type(value) is int for value in window.values())
        and 0 <= window['start_frame'] < window['end_frame'] <= MAX_FILM_FRAMES)
    return (window['end_frame'] - window['start_frame']) / 24


def validate_revision_manifest(value):
    require(type(value) is dict and set(value) == {'schema', 'source', 'frames', 'sha256'}
        and value['schema'] == SCHEMA and _checksum(value['sha256']))
    duration = _source(value['source'])
    frames = value['frames']
    require(type(frames) is list and 1 <= len(frames) <= MAX_FRAMES)
    previous = -1
    ids = set()
    for index, row in enumerate(frames, 1):
        require(type(row) is dict and set(row) == {'frame_id', 'time_seconds', 'sha256', 'bytes',
            'media_type', 'file_name'} and type(row['frame_id']) is str and _ID.fullmatch(row['frame_id'])
            and row['frame_id'] not in ids)
        time = row['time_seconds']
        require(type(time) in {int, float} and 0 <= time <= duration + 1e-6
            and previous < time and math.isfinite(time) and _checksum(row['sha256']))
        mime = row['media_type']
        require(type(mime) is str and mime in _MEDIA and row['file_name'] == f'frame-{index:02d}.{_MEDIA[mime]}'
            and type(row['bytes']) is int and 0 < row['bytes'] <= MAX_IMAGE_BYTES)
        ids.add(row['frame_id'])
        previous = time
    require(sum(row['bytes'] for row in frames) <= MAX_TOTAL_IMAGE_BYTES,
        'film_revision_evidence_input_too_large', 413)
    require(value['sha256'] == digest({key: item for key, item in value.items() if key != 'sha256'}),
        'film_revision_evidence_manifest_changed', 409)
    return deepcopy(value)


def validate_revision_evidence(value):
    require(type(value) is dict and set(value) == {'manifest', 'files'} and type(value['files']) is dict)
    manifest = validate_revision_manifest(value['manifest'])
    files = value['files']
    require(set(files) == {row['file_name'] for row in manifest['frames']})
    for row in manifest['frames']:
        raw = files[row['file_name']]
        require(type(raw) is bytes and len(raw) == row['bytes']
            and hashlib.sha256(raw).hexdigest() == row['sha256'] and _mime(raw) == row['media_type'],
            'film_revision_evidence_image_changed', 409)
    return dict(manifest=manifest, files=dict(files))


def freeze_revision_evidence(*, source, frames):
    """Bind original ordered sampler bytes to their exact rendered shot."""
    duration = _source(source)
    require(type(frames) is list and 1 <= len(frames) <= MAX_FRAMES)
    rows, files = [], {}
    for index, frame in enumerate(frames, 1):
        require(type(frame) is dict and set(frame) == {'frame_id', 'time_seconds', 'sha256', 'raw'})
        time = frame['time_seconds']
        require(type(time) in {int, float} and 0 <= time <= duration + 1e-6 and math.isfinite(time))
        raw = frame['raw']
        require(type(raw) is bytes and 0 < len(raw) <= MAX_IMAGE_BYTES,
            'film_revision_evidence_image_invalid', 422)
        mime = _mime(raw)
        name = f'frame-{index:02d}.{_MEDIA[mime]}'
        rows.append(dict(frame_id=frame['frame_id'], time_seconds=frame['time_seconds'], sha256=frame['sha256'],
            bytes=len(raw), media_type=mime, file_name=name))
        files[name] = raw
    manifest = dict(schema=SCHEMA, source=deepcopy(source), frames=rows)
    manifest['sha256'] = digest(manifest)
    return validate_revision_evidence(dict(manifest=manifest, files=files))
