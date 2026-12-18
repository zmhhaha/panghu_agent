"""Durable comparison records for low-cost dynamic storyboards.

An animatic is not a final shot. The store binds key poses, simplified
backgrounds, the exact recording, frame windows, content and budget before an
arrangement can be selected for technical planning.
"""
from copy import deepcopy
import hashlib
import json
import math
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agent_service.contracts import ServiceError, digest
from .production_animatic_render import (audio_with_holds, pose_durations, pose_sequence,
    render_variant)
from .speech import inspect_wav


SCHEMA = 'video.production-animatic-comparison.v1'
SELECTION_SCHEMA = 'video.production-animatic-selection.v1'
RENDER_BATCH_SCHEMA = 'video.production-animatic-render-batch.v1'
RENDER_SCHEMA = 'video.production-animatic-render.v1'
RENDER_VERSION = 3
MIN_POSES, MAX_POSES = 3, 5
MAX_FRAMES = 24 * 600
_SHA = re.compile(r'[0-9a-f]{64}')
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}')


def require(value, code='production_animatic_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _text(value, maximum, *, empty=False):
    require(type(value) is str and len(value) <= maximum and (empty or value.strip()),
        'production_animatic_text_invalid')
    return value


def _identity(value):
    require(type(value) is str and _ID.fullmatch(value), 'production_animatic_identity_invalid')
    return value


def _checksum(value):
    require(type(value) is str and _SHA.fullmatch(value), 'production_animatic_digest_invalid')
    return value


def _frame_window(value):
    require(type(value) is dict and set(value) == {'start_frame', 'end_frame', 'clock'},
        'production_animatic_frame_window_invalid')
    start, end = value['start_frame'], value['end_frame']
    require(value['clock'] == 'film' and type(start) is int and type(end) is int
        and 0 <= start < end <= MAX_FRAMES, 'production_animatic_frame_window_invalid')
    return dict(start_frame=start, end_frame=end, clock='film')


def _audio(value):
    require(type(value) is dict and {'audio_version_id', 'audio_sha256',
        'audio_seconds'} <= set(value) <= {'audio_version_id', 'audio_sha256',
        'audio_seconds', 'offset_seconds'}, 'production_animatic_audio_invalid')
    require(type(value['audio_version_id']) is str and 0 < len(value['audio_version_id']) <= 100
        and type(value['audio_seconds']) in (int, float)
        and 0 < value['audio_seconds'] <= 600, 'production_animatic_audio_invalid')
    _checksum(value['audio_sha256'])
    offset = value.get('offset_seconds', 0)
    require(type(offset) in (int, float) and math.isfinite(offset)
        and 0 <= offset < value['audio_seconds'], 'production_animatic_audio_invalid')
    return dict(deepcopy(value), offset_seconds=offset)


def _poses(value):
    require(type(value) is list and MIN_POSES <= len(value) <= MAX_POSES,
        'production_animatic_key_pose_count_invalid')
    seen, result = set(), []
    for pose in value:
        require(type(pose) is dict and set(pose) == {'pose_id', 'sha256', 'description'},
            'production_animatic_key_pose_invalid')
        pose_id = _identity(pose['pose_id'])
        require(pose_id not in seen, 'production_animatic_key_pose_duplicate')
        seen.add(pose_id)
        _checksum(pose['sha256'])
        _text(pose['description'], 1000, empty=True)
        result.append(deepcopy(pose))
    return result


def _background(value):
    require(type(value) is dict and set(value) <= {'simplified', 'description', 'sha256'}
        and value.get('simplified') is True, 'production_animatic_background_invalid')
    _text(value.get('description', ''), 1000, empty=True)
    if 'sha256' in value:
        _checksum(value['sha256'])
    return deepcopy(value)


def _canvas(value):
    require(type(value) is dict and {'width', 'height'} <= set(value)
        <= {'width', 'height', 'font_size_px'}
        and type(value['width']) is int and type(value['height']) is int
        and 320 <= value['width'] <= 1920 and 180 <= value['height'] <= 1080
        and value['width'] % 2 == 0 and value['height'] % 2 == 0,
        'production_animatic_canvas_invalid')
    if 'font_size_px' in value:
        require(type(value['font_size_px']) is int
            and 8 <= value['font_size_px'] <= 256,
            'production_animatic_canvas_invalid')
    return deepcopy(value)


def _beats(value, window, pose_ids):
    require(type(value) is list and 1 <= len(value) <= 16, 'production_animatic_beats_invalid')
    seen, result = set(), []
    for beat in value:
        require(type(beat) is dict
            and {'beat_id', 'start_frame', 'end_frame', 'description'} <= set(beat)
            <= {'beat_id', 'start_frame', 'end_frame', 'description', 'pose_id'},
            'production_animatic_beat_invalid')
        beat_id = _identity(beat['beat_id'])
        require(beat_id not in seen, 'production_animatic_beat_duplicate')
        seen.add(beat_id)
        _require_frames(beat, window)
        _text(beat['description'], 1000, empty=True)
        if 'pose_id' in beat:
            _identity(beat['pose_id'])
            require(beat['pose_id'] in pose_ids,
                'production_animatic_beat_pose_missing')
        result.append(deepcopy(beat))
    return result


def _holds(value, window):
    require(type(value) is list and len(value) <= 32,
        'production_animatic_holds_invalid')
    seen, previous_end, frames = set(), window['start_frame'], 0
    result = []
    for hold in value:
        require(type(hold) is dict and set(hold) == {
            'event_id', 'start_frame', 'end_frame'},
            'production_animatic_hold_invalid')
        event_id = _identity(hold['event_id'])
        require(event_id not in seen, 'production_animatic_hold_duplicate')
        seen.add(event_id)
        _require_frames(hold, window)
        require(hold['start_frame'] >= previous_end,
            'production_animatic_holds_overlap')
        previous_end = hold['end_frame']
        frames += hold['end_frame'] - hold['start_frame']
        result.append(deepcopy(hold))
    require(frames < window['end_frame'] - window['start_frame'],
        'production_animatic_holds_cover_whole_window')
    return result


def _require_frames(beat, window):
    start, end = beat['start_frame'], beat['end_frame']
    require(type(start) is int and type(end) is int
        and window['start_frame'] <= start < end <= window['end_frame'],
        'production_animatic_beat_window_invalid')


def _variants(value, window):
    require(type(value) is list and 1 <= len(value) <= 2, 'production_animatic_variants_invalid')
    seen, result = set(), []
    for variant in value:
        require(type(variant) is dict and set(variant) == {'id', 'key_poses',
            'background', 'beats'}, 'production_animatic_variant_invalid')
        identifier = variant['id']
        require(identifier in {'A', 'B'} and identifier not in seen,
            'production_animatic_variant_id_invalid')
        seen.add(identifier)
        poses = _poses(variant['key_poses'])
        beats = _beats(variant['beats'], window,
            {pose['pose_id'] for pose in poses})
        associated = ['pose_id' in beat for beat in beats]
        require(not any(associated) or all(associated),
            'production_animatic_pose_association_incomplete')
        result.append(dict(id=identifier, key_poses=poses,
            background=_background(variant['background']), beats=beats))
    if len(result) == 2:
        require(digest(result[0]['beats']) != digest(result[1]['beats']),
            'production_animatic_arrangement_unchanged')
    return result


def validate_request(value):
    fields = {'shot_id', 'segment_id', 'problem', 'risk_reasons', 'audio',
        'frame_window', 'content_sha256', 'budget_sha256', 'variants'}
    require(type(value) is dict and fields <= set(value) <= fields | {'canvas', 'holds'},
        'production_animatic_request_invalid')
    _identity(value['shot_id']); _identity(value['segment_id'])
    _text(value['problem'], 2000)
    reasons = value['risk_reasons']
    require(type(reasons) is list and 1 <= len(reasons) <= 8
        and all(type(reason) is str and 0 < len(reason) <= 500 for reason in reasons),
        'production_animatic_risk_reasons_invalid')
    window = _frame_window(value['frame_window'])
    result = dict(shot_id=value['shot_id'], segment_id=value['segment_id'],
        problem=value['problem'], risk_reasons=deepcopy(reasons),
        audio=_audio(value['audio']), frame_window=window,
        content_sha256=_checksum(value['content_sha256']),
        budget_sha256=_checksum(value['budget_sha256']),
        variants=_variants(value['variants'], window))
    if 'canvas' in value:
        result['canvas'] = _canvas(value['canvas'])
    if 'holds' in value:
        result['holds'] = _holds(value['holds'], window)
    return result


def validate_comparison(value):
    fields = {'schema', 'shot_id', 'segment_id', 'problem', 'risk_reasons', 'audio',
        'frame_window', 'content_sha256', 'budget_sha256', 'variants', 'status',
        'formal_source_eligible', 'sha256'}
    require(type(value) is dict and fields <= set(value) <= fields | {'canvas', 'holds'}
        and value['schema'] == SCHEMA and value['status'] == 'unreviewed'
        and value['formal_source_eligible'] is False,
        'production_animatic_comparison_invalid')
    keys = (
        'shot_id', 'segment_id', 'problem', 'risk_reasons', 'audio', 'frame_window',
        'content_sha256', 'budget_sha256', 'variants')
    request = validate_request({key: value[key] for key in keys + (
        ('canvas',) if 'canvas' in value else ()
    ) + (('holds',) if 'holds' in value else ())})
    require(value['sha256'] == digest({key: item for key, item in value.items()
        if key != 'sha256'}), 'production_animatic_comparison_changed', 409)
    return dict(request, schema=SCHEMA, status='unreviewed',
        formal_source_eligible=False, sha256=value['sha256'])


def validate_selection_request(value, comparison):
    require(type(value) is dict and set(value) == {'variant_id', 'selected_beats',
        'acceptance_conditions', 'review_ref', 'review_kind'},
        'production_animatic_selection_request_invalid')
    variant = next((row for row in comparison['variants'] if row['id'] == value['variant_id']), None)
    require(variant is not None, 'production_animatic_variant_missing', 404)
    _text(value['review_ref'], 200)
    require(value['review_kind'] in {'model', 'human'},
        'production_animatic_review_kind_invalid')
    selected = value['selected_beats']
    require(type(selected) is list and 1 <= len(selected) <= 16
        and len(set(selected)) == len(selected)
        and set(selected) <= {row['beat_id'] for row in variant['beats']},
        'production_animatic_selected_beats_invalid')
    conditions = value['acceptance_conditions']
    require(type(conditions) is list and 1 <= len(conditions) <= 16
        and all(type(row) is str and 0 < len(row) <= 1000 for row in conditions),
        'production_animatic_acceptance_conditions_invalid')
    return deepcopy(value)


class ProductionAnimaticStore:
    def __init__(self, store, *, renderer=None):
        self.store = store
        self.renderer = renderer or render_variant
        with store.transaction() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS production_animatic_comparisons (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                    document TEXT NOT NULL, UNIQUE(owner, idempotency_key));
                CREATE INDEX IF NOT EXISTS production_animatic_project
                    ON production_animatic_comparisons(project_id);
                CREATE TABLE IF NOT EXISTS production_animatic_selections (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    comparison_id TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                    request_sha256 TEXT NOT NULL, document TEXT NOT NULL,
                    UNIQUE(owner, idempotency_key));
                CREATE TABLE IF NOT EXISTS production_animatic_assets (
                    owner TEXT NOT NULL, project_id TEXT NOT NULL, sha256 TEXT NOT NULL,
                    mime_type TEXT NOT NULL, data BLOB NOT NULL,
                    PRIMARY KEY(owner, project_id, sha256));
                CREATE TABLE IF NOT EXISTS production_animatic_render_batches (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    comparison_id TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                    request_sha256 TEXT NOT NULL, document TEXT NOT NULL,
                    UNIQUE(owner, idempotency_key));
                CREATE TABLE IF NOT EXISTS production_animatic_renders (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    comparison_id TEXT NOT NULL, variant_id TEXT NOT NULL,
                    sha256 TEXT NOT NULL, mime_type TEXT NOT NULL,
                    document TEXT NOT NULL, video BLOB NOT NULL);''')

    @staticmethod
    def _public(document, *, identity=None, project_id=None):
        value = deepcopy(document)
        if identity is not None:
            value['id'] = identity
        if project_id is not None:
            value['project_id'] = project_id
        return value

    def create(self, owner, project_id, request, idem):
        checked = validate_request(request)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'production_animatic_idempotency_invalid')
        fingerprint = digest(dict(project_id=project_id, request=checked))
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            existing = db.execute('SELECT id, request_sha256, document '
                'FROM production_animatic_comparisons WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if existing:
                require(existing['request_sha256'] == fingerprint,
                    'production_animatic_idempotency_conflict', 409)
                return self._public(json.loads(existing['document']),
                    identity=existing['id'], project_id=project_id)
            document = dict(checked, schema=SCHEMA, status='unreviewed',
                formal_source_eligible=False)
            document['sha256'] = digest(document)
            document = validate_comparison(document)
            identity = str(uuid4())
            db.execute('INSERT INTO production_animatic_comparisons VALUES (?,?,?,?,?,?)',
                (identity, owner, project_id, idem, fingerprint,
                 json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(',', ':'))))
            return self._public(document, identity=identity, project_id=project_id)

    def get(self, owner, comparison_id):
        with self.store.transaction() as db:
            row = db.execute('SELECT id, project_id, document FROM production_animatic_comparisons '
                'WHERE id=? AND owner=?', (comparison_id, owner)).fetchone()
            require(row is not None, 'production_animatic_not_found', 404)
            return self._public(json.loads(row['document']), identity=row['id'],
                project_id=row['project_id'])

    def list(self, owner, project_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            rows = db.execute('SELECT id, project_id, document FROM production_animatic_comparisons '
                'WHERE owner=? AND project_id=? ORDER BY rowid DESC', (owner, project_id))
            return [self._public(json.loads(row['document']), identity=row['id'],
                project_id=row['project_id']) for row in rows]

    def select(self, owner, comparison_id, request, idem):
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'production_animatic_idempotency_invalid')
        with self.store.transaction() as db:
            row = db.execute('SELECT owner, project_id, document '
                'FROM production_animatic_comparisons WHERE id=? AND owner=?',
                (comparison_id, owner)).fetchone()
            require(row is not None, 'production_animatic_not_found', 404)
            comparison = validate_comparison(json.loads(row['document']))
            checked = validate_selection_request(request, comparison)
            fingerprint = digest(dict(comparison_id=comparison_id, request=checked))
            existing = db.execute('SELECT id, request_sha256, document '
                'FROM production_animatic_selections WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if existing:
                require(existing['request_sha256'] == fingerprint,
                    'production_animatic_idempotency_conflict', 409)
                return self._public(json.loads(existing['document']), identity=existing['id'])
            require(self._reviewed(db, owner, row['project_id'], comparison_id, comparison, checked),
                    'production_animatic_review_required', 409)
            document = dict(schema=SELECTION_SCHEMA, comparison_id=comparison_id,
                comparison_sha256=comparison['sha256'], variant_id=checked['variant_id'],
                selected_beats=checked['selected_beats'],
                selected_beat_details=[deepcopy(row) for row in
                    next(variant for variant in comparison['variants']
                        if variant['id'] == checked['variant_id'])['beats']
                    if row['beat_id'] in set(checked['selected_beats'])],
                acceptance_conditions=checked['acceptance_conditions'],
                review_ref=checked['review_ref'], review_kind=checked['review_kind'],
                formal_source_eligible=False)
            document['sha256'] = digest(document)
            identity = str(uuid4())
            db.execute('INSERT INTO production_animatic_selections VALUES (?,?,?,?,?,?,?)',
                (identity, owner, row['project_id'], comparison_id, idem, fingerprint,
                 json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(',', ':'))))
            return self._public(document, identity=identity)

    @staticmethod
    def _reviewed(db, owner, project, comparison_id, comparison, selection):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='production_review_passes'").fetchone():
            return False
        row = db.execute("SELECT document FROM production_review_passes WHERE owner=? AND project_id=? AND id=?",
            (owner, project, selection['review_ref'])).fetchone()
        if row is None:
            return False
        review = json.loads(row[0])
        media = review['media']
        return (review.get('pass_kind') == 'professional' and review.get('verdict') == 'pass'
            and review.get('reviewer_kind') == selection['review_kind']
            and media.get('source_kind') == 'animatic' and media.get('source_id') == comparison_id
            and media.get('source_sha256') == comparison['sha256']
            and db.execute("""SELECT 1 FROM production_animatic_renders
                WHERE owner=? AND project_id=? AND comparison_id=? AND variant_id=? AND sha256=?""",
                (owner, project, comparison_id, selection['variant_id'], media['clip_sha256'])).fetchone() is not None)

    def selected_for_project(self, owner, project_id):
        """Selected beats and conditions, with their source shot and frame window."""
        with self.store.transaction() as db:
            return self.selected_with_db(db, owner, project_id)

    def selected_with_db(self, db, owner, project_id):
        self.store._project(db, owner, project_id)
        rows = db.execute('SELECT s.id, s.document, c.document '
            'FROM production_animatic_selections s '
            'JOIN production_animatic_comparisons c ON c.id=s.comparison_id '
            'WHERE s.owner=? AND s.project_id=? ORDER BY s.rowid', (owner, project_id))
        result = []
        for selection_id, selection_row, comparison_row in rows:
            selection = json.loads(selection_row)
            comparison = validate_comparison(json.loads(comparison_row))
            if not self._reviewed(db, owner, project_id, selection['comparison_id'], comparison, selection):
                continue
            result.append(dict(selection_id=selection_id, audio=deepcopy(comparison['audio']),
                comparison_id=selection['comparison_id'], shot_id=comparison['shot_id'],
                segment_id=comparison['segment_id'], problem=comparison['problem'],
                frame_window=deepcopy(comparison['frame_window']),
                canvas=deepcopy(comparison.get('canvas')),
                holds=deepcopy(comparison.get('holds') or []),
                content_sha256=comparison['content_sha256'],
                budget_sha256=comparison['budget_sha256'],
                variant_id=selection['variant_id'],
                selected_beats=deepcopy(selection['selected_beats']),
                selected_beat_details=deepcopy(selection.get('selected_beat_details') or
                    [row for row in next(variant for variant in comparison['variants']
                        if variant['id'] == selection['variant_id'])['beats']
                     if row['beat_id'] in set(selection['selected_beats'])]),
                acceptance_conditions=deepcopy(selection['acceptance_conditions']),
                review_ref=selection['review_ref'], review_kind=selection['review_kind'],
                formal_review_approved=False))
        # History stays immutable. The last reviewed selection supersedes earlier takes.
        return list({(row['segment_id'], row['shot_id']): row for row in result}.values())

    def store_asset(self, owner, project_id, mime_type, data):
        require(mime_type in {'image/png', 'image/jpeg'},
            'production_animatic_asset_mime_invalid', 422)
        require(type(data) is bytes and 0 < len(data) <= 2 * 1024 * 1024,
            'production_animatic_asset_invalid', 422)
        magic = b'\x89PNG\r\n\x1a\n' if mime_type == 'image/png' else b'\xff\xd8\xff'
        require(data.startswith(magic), 'production_animatic_asset_invalid', 422)
        checksum = hashlib.sha256(data).hexdigest()
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            row = db.execute('SELECT mime_type, data FROM production_animatic_assets '
                'WHERE owner=? AND project_id=? AND sha256=?',
                (owner, project_id, checksum)).fetchone()
            if row is not None:
                require(row['mime_type'] == mime_type and bytes(row['data']) == data,
                    'production_animatic_asset_changed', 409)
            else:
                db.execute('INSERT INTO production_animatic_assets VALUES (?,?,?,?,?)',
                    (owner, project_id, checksum, mime_type, data))
        return dict(sha256=checksum, mime_type=mime_type, bytes=len(data))

    def render(self, owner, project_id, comparison_id, idem):
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'production_animatic_idempotency_invalid')
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            row = db.execute('SELECT document FROM production_animatic_comparisons '
                'WHERE id=? AND owner=? AND project_id=?',
                (comparison_id, owner, project_id)).fetchone()
            require(row is not None, 'production_animatic_not_found', 404)
            comparison = validate_comparison(json.loads(row['document']))
            fingerprint = digest(dict(project_id=project_id, comparison_id=comparison_id,
                comparison_sha256=comparison['sha256'], renderer=RENDER_VERSION))
            existing = db.execute('SELECT id, request_sha256, document '
                'FROM production_animatic_render_batches WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if existing:
                require(existing['request_sha256'] == fingerprint,
                    'production_animatic_idempotency_conflict', 409)
                return self._public(json.loads(existing['document']),
                    identity=existing['id'], project_id=project_id)
            assets = {}
            for variant in comparison['variants']:
                shas = [pose['sha256'] for pose in variant['key_poses']]
                if 'sha256' in variant['background']:
                    shas.append(variant['background']['sha256'])
                for checksum in shas:
                    if checksum in assets:
                        continue
                    asset = db.execute('SELECT mime_type, data '
                        'FROM production_animatic_assets WHERE owner=? AND project_id=? '
                        'AND sha256=?', (owner, project_id, checksum)).fetchone()
                    require(asset is not None, 'production_animatic_asset_missing', 404)
                    assets[checksum] = (asset['mime_type'], bytes(asset['data']))
        audio = self.store.audio_version(owner, comparison['audio']['audio_version_id'])
        require(audio.get('project_id') == project_id,
            'production_animatic_audio_project_mismatch', 409)
        require(audio.get('sha256') == comparison['audio']['audio_sha256'],
            'production_animatic_audio_changed', 409)
        audio_seconds = inspect_wav(audio['data']).duration_seconds
        require(abs(audio_seconds - comparison['audio']['audio_seconds']) <= 1e-6,
            'production_animatic_audio_changed', 409)
        clip_duration = (comparison['frame_window']['end_frame']
            - comparison['frame_window']['start_frame']) / 24
        offset = comparison['audio']['offset_seconds']
        holds = comparison.get('holds') or []
        hold_seconds = sum((hold['end_frame'] - hold['start_frame']) / 24
            for hold in holds)
        non_hold_duration = clip_duration - hold_seconds
        require(non_hold_duration > 0, 'production_animatic_holds_invalid', 409)
        require(offset < audio_seconds and offset + non_hold_duration - audio_seconds < 1 / 24 - 1e-9,
            'production_animatic_audio_window_invalid', 409)
        canvas = deepcopy(comparison.get('canvas') or dict(width=1280, height=720))
        width, height = canvas['width'], canvas['height']
        rendered = []
        with TemporaryDirectory() as folder:
            folder = Path(folder)
            audio_path = folder / 'audio.wav'
            if holds or offset + non_hold_duration > audio_seconds:
                audio_path.write_bytes(audio_with_holds(audio['data'],
                    frame_window=comparison['frame_window'],
                    offset_seconds=offset, holds=holds))
                render_offset = 0.0
            else:
                audio_path.write_bytes(audio['data'])
                render_offset = offset
            for variant in comparison['variants']:
                pose_paths = {}
                for pose in variant['key_poses']:
                    mime, data = assets[pose['sha256']]
                    path = folder / (pose['sha256'] + (
                        '.png' if mime == 'image/png' else '.jpg'))
                    if not path.exists():
                        path.write_bytes(data)
                    pose_paths[pose['pose_id']] = path
                if variant.get('beats') and all('pose_id' in beat
                        for beat in variant['beats']):
                    segments = pose_sequence(variant, comparison['frame_window'])
                    images = [pose_paths[pose_id] for pose_id, _ in segments]
                    durations = [duration for _, duration in segments]
                else:
                    images = [pose_paths[pose['pose_id']]
                        for pose in variant['key_poses']]
                    durations = pose_durations(variant, comparison['frame_window'])
                background_path = None
                if 'sha256' in variant['background']:
                    mime, data = assets[variant['background']['sha256']]
                    background_path = folder / (variant['background']['sha256'] + (
                        '.png' if mime == 'image/png' else '.jpg'))
                    if not background_path.exists():
                        background_path.write_bytes(data)
                output_path = folder / (variant['id'] + '.mp4')
                self.renderer(images, durations, audio_path, render_offset, clip_duration,
                    output_path, width=width, height=height,
                    background_path=background_path)
                require(output_path.is_file(), 'production_animatic_render_failed', 503)
                video = output_path.read_bytes()
                require(0 < len(video) <= 64 * 1024 * 1024,
                    'production_animatic_render_video_invalid', 413)
                rendered.append(dict(variant=variant, video=video,
                    sha256=hashlib.sha256(video).hexdigest()))
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            existing = db.execute('SELECT id, request_sha256, document '
                'FROM production_animatic_render_batches WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if existing:
                require(existing['request_sha256'] == fingerprint,
                    'production_animatic_idempotency_conflict', 409)
                return self._public(json.loads(existing['document']),
                    identity=existing['id'], project_id=project_id)
            variants = []
            for item in rendered:
                render_id = str(uuid4())
                metadata = dict(schema=RENDER_SCHEMA, comparison_id=comparison_id,
                    comparison_sha256=comparison['sha256'],
                    variant_id=item['variant']['id'], sha256=item['sha256'],
                    mime_type='video/mp4', bytes=len(item['video']),
                    duration_seconds=clip_duration,
                    frame_window=deepcopy(comparison['frame_window']),
                    canvas=deepcopy(canvas),
                    holds=deepcopy(holds),
                    audio_sha256=comparison['audio']['audio_sha256'],
                    audio_offset_seconds=offset,
                    background_sha256=item['variant']['background'].get('sha256'),
                    content_sha256=comparison['content_sha256'],
                    budget_sha256=comparison['budget_sha256'],
                    formal_source_eligible=False,
                    status='rendered',
                    media_url='/api/animatic-renders/' + render_id + '/media')
                db.execute('INSERT INTO production_animatic_renders VALUES (?,?,?,?,?,?,?,?,?)',
                    (render_id, owner, project_id, comparison_id, item['variant']['id'],
                     item['sha256'], 'video/mp4',
                     json.dumps(metadata, ensure_ascii=False, sort_keys=True,
                         separators=(',', ':')), item['video']))
                variants.append(dict(render_id=render_id,
                    variant_id=item['variant']['id'], sha256=item['sha256'],
                    mime_type='video/mp4', bytes=len(item['video']),
                    duration_seconds=clip_duration, media_url=metadata['media_url'],
                    audio_sha256=comparison['audio']['audio_sha256'],
                    canvas=deepcopy(canvas),
                    holds=deepcopy(holds),
                    background_sha256=item['variant']['background'].get('sha256'),
                    formal_source_eligible=False))
            document = dict(schema=RENDER_BATCH_SCHEMA, comparison_id=comparison_id,
                comparison_sha256=comparison['sha256'], variants=variants,
                audio_sha256=comparison['audio']['audio_sha256'],
                canvas=deepcopy(canvas),
                holds=deepcopy(holds),
                content_sha256=comparison['content_sha256'],
                budget_sha256=comparison['budget_sha256'],
                formal_source_eligible=False, status='rendered')
            identity = str(uuid4())
            db.execute('INSERT INTO production_animatic_render_batches VALUES (?,?,?,?,?,?,?)',
                (identity, owner, project_id, comparison_id, idem, fingerprint,
                 json.dumps(document, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':'))))
            return self._public(document, identity=identity, project_id=project_id)

    def render_media(self, owner, render_id):
        with self.store.transaction() as db:
            row = db.execute('SELECT id, project_id, document, video '
                'FROM production_animatic_renders WHERE id=? AND owner=?',
                (render_id, owner)).fetchone()
            require(row is not None, 'production_animatic_render_not_found', 404)
            return dict(document=json.loads(row['document']), video=bytes(row['video']),
                id=row['id'], project_id=row['project_id'])

    def render_batch(self, owner, batch_id):
        with self.store.transaction() as db:
            row = db.execute('SELECT id, project_id, document '
                'FROM production_animatic_render_batches WHERE id=? AND owner=?',
                (batch_id, owner)).fetchone()
            require(row is not None, 'production_animatic_render_not_found', 404)
            return self._public(json.loads(row['document']), identity=row['id'],
                project_id=row['project_id'])
