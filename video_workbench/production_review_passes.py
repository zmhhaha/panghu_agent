"""Two-pass review custody: blind recall first, professional materials second.

The first pass has no script, storyboard intent, teaching objective or prior
review. Its free recall is stored before the professional pass can receive
those materials. A separate row keeps the professional pass from rewriting the
first-pass answer.
"""
from copy import deepcopy
import json
import time
from hashlib import sha256
import re
from uuid import uuid4

from agent_service.contracts import ServiceError, digest


SCHEMA = 'video.production-review-pass.v1'
FIRST_PROMPT = (
    'Watch the complete clip once at normal speed. No script, storyboard, teaching '
    'objective, reference answer or previous review is available. First record what '
    'happened and what you noticed, including what you are unsure about. Do not '
    'decide preference, correctness or what the author intended yet.')
REVIEWER_KINDS = frozenset({'model', 'human', 'child'})
SOURCE_KINDS = frozenset({'shot-preview', 'animatic'})
_SHA = re.compile(r'[0-9a-f]{64}')
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}')
PROFESSIONAL_KEYS = frozenset({'goal', 'beat_sheet', 'teaching_objective',
    'adjacent_shots', 'word_points', 'frame_evidence'})
SEVERITIES = frozenset({'blocker', 'major', 'minor'})
VERDICTS = frozenset({'pass', 'needs_revision', 'reject', 'insufficient_evidence'})
CAUSE_ROUTES = {
    'attention': 'creative_replan',
    'arrangement': 'creative_replan',
    'timing': 'creative_replan',
    'clarity': 'creative_replan',
    'style': 'creative_replan',
    'composition': 'stage5_local',
    'occlusion': 'stage5_local',
    'text': 'stage5_local',
    'lighting': 'stage5_local',
    'local_motion': 'stage5_local',
    'performance': 'stage5_performance',
    'technical': 'technical_replan',
    'evidence': 'needs_evidence',
}
ROUTE_STAGES = {
    'creative_replan': '4.1',
    'technical_replan': '4.2',
    'stage5_local': '5',
    'stage5_performance': '5',
    'needs_evidence': 'pending',
}


def require(value, code='production_review_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _text(value, maximum, *, empty=False):
    require(type(value) is str and len(value) <= maximum and (empty or value.strip()),
        'production_review_text_invalid')
    return value


def _identity(value, maximum=200):
    require(type(value) is str and 0 < len(value) <= maximum,
        'production_review_identity_invalid')
    return value


def _checksum(value):
    require(type(value) is str and _SHA.fullmatch(value), 'production_review_digest_invalid')
    return value


def _media(value):
    require(type(value) is dict and set(value) == {'clip_sha256', 'duration_seconds',
        'source_kind', 'source_id', 'source_sha256'}, 'production_review_media_invalid')
    require(value['source_kind'] in SOURCE_KINDS, 'production_review_media_invalid')
    require(type(value['duration_seconds']) in (int, float)
        and 0 < value['duration_seconds'] <= 600, 'production_review_media_invalid')
    _identity(value['source_id'])
    _checksum(value['clip_sha256']); _checksum(value['source_sha256'])
    return deepcopy(value)


def _materials(value):
    require(type(value) is dict and set(value) == PROFESSIONAL_KEYS,
        'production_review_materials_invalid')
    _text(value['goal'], 4000)
    _text(value['teaching_objective'], 4000)
    for key in ('beat_sheet', 'adjacent_shots', 'word_points', 'frame_evidence'):
        require(type(value[key]) in (list, dict), 'production_review_materials_invalid')
    try:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
            separators=(',', ':')).encode('utf-8')
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise ServiceError('production_review_materials_invalid', 422) from None
    require(len(raw) <= 128 * 1024, 'production_review_materials_too_large', 413)
    return deepcopy(value)


def validate_first_request(value):
    require(type(value) is dict and set(value) == {'media', 'reviewer_kind', 'subject_id'},
        'production_review_first_request_invalid')
    require(value['reviewer_kind'] in REVIEWER_KINDS, 'production_review_reviewer_kind_invalid')
    _identity(value['subject_id'])
    return dict(media=_media(value['media']), reviewer_kind=value['reviewer_kind'],
        subject_id=value['subject_id'])


def validate_recall_request(value):
    require(type(value) is dict and set(value) == {'what_happened', 'noticed_first',
        'remembered_sentence', 'uncertainties'}, 'production_review_recall_invalid')
    _text(value['what_happened'], 8000)
    _text(value['noticed_first'], 2000)
    _text(value['remembered_sentence'], 2000, empty=True)
    require(type(value['uncertainties']) is list and len(value['uncertainties']) <= 16
        and all(type(row) is str and 0 < len(row) <= 1000 for row in value['uncertainties']),
        'production_review_recall_invalid')
    return deepcopy(value)


def validate_professional_request(value):
    require(type(value) is dict and set(value) == {'reviewer_kind', 'subject_id',
        'materials'}, 'production_review_professional_request_invalid')
    require(value['reviewer_kind'] in REVIEWER_KINDS,
        'production_review_reviewer_kind_invalid')
    _identity(value['subject_id'])
    return dict(reviewer_kind=value['reviewer_kind'], subject_id=value['subject_id'],
        materials=_materials(value['materials']))


def _frame_range(value):
    require(type(value) is dict and set(value) == {'start_frame', 'end_frame'}
        and type(value['start_frame']) is int and type(value['end_frame']) is int
        and 0 <= value['start_frame'] < value['end_frame'] <= 24 * 600,
        'production_review_frame_range_invalid')
    return deepcopy(value)


def _finding(value):
    require(type(value) is dict and set(value) == {'finding_id', 'cause', 'severity',
        'reason', 'frame_range', 'objects', 'layers', 'evidence', 'expected'},
        'production_review_finding_invalid')
    _identity(value['finding_id'])
    require(type(value['cause']) is str and value['cause'] in CAUSE_ROUTES,
        'production_review_finding_cause_invalid')
    require(value['severity'] in SEVERITIES, 'production_review_finding_severity_invalid')
    _text(value['reason'], 4000)
    _text(value['expected'], 4000)
    window = _frame_range(value['frame_range'])
    for key in ('objects', 'layers'):
        require(type(value[key]) is list and len(value[key]) <= 32
            and all(type(row) is str and 0 < len(row) <= 200 for row in value[key]),
            'production_review_finding_invalid')
    evidence = value['evidence']
    require(type(evidence) is list and 1 <= len(evidence) <= 16
        and all(type(row) is str and 0 < len(row) <= 400 for row in evidence),
        'production_review_finding_evidence_invalid')
    normalized = dict(cause=value['cause'], severity=value['severity'],
        reason=value['reason'].strip().casefold(), frame_range=window,
        objects=sorted(value['objects']), layers=sorted(value['layers']))
    return dict(finding_id=value['finding_id'], cause=value['cause'],
        severity=value['severity'], reason=value['reason'], frame_range=window,
        objects=deepcopy(value['objects']), layers=deepcopy(value['layers']),
        evidence=deepcopy(evidence), expected=value['expected'],
        route=CAUSE_ROUTES[value['cause']],
        stage=ROUTE_STAGES[CAUSE_ROUTES[value['cause']]],
        finding_key=digest(normalized),
        status='open')


def validate_findings_request(value):
    require(type(value) is dict and set(value) == {'verdict', 'findings'},
        'production_review_findings_request_invalid')
    require(value['verdict'] in VERDICTS, 'production_review_verdict_invalid')
    require(type(value['findings']) is list and len(value['findings']) <= 64,
        'production_review_findings_invalid')
    findings = [_finding(row) for row in value['findings']]
    keys = [row['finding_key'] for row in findings]
    require(len(set(keys)) == len(keys), 'production_review_finding_duplicate')
    if value['verdict'] in {'needs_revision', 'reject'}:
        require(findings, 'production_review_findings_required')
    else:
        require(not any(row['severity'] in {'blocker', 'major'} for row in findings),
            'production_review_findings_contradict_verdict')
    return dict(verdict=value['verdict'], findings=findings)


class ProductionReviewStore:
    def __init__(self, store):
        self.store = store
        with store.transaction() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS production_review_passes (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                    document TEXT NOT NULL, UNIQUE(owner, idempotency_key));
                CREATE INDEX IF NOT EXISTS production_review_project
                    ON production_review_passes(project_id);''')

    @staticmethod
    def _public(document, *, identity=None, project_id=None):
        value = deepcopy(document)
        if identity is not None:
            value['id'] = identity
        if project_id is not None:
            value['project_id'] = project_id
        return value

    @staticmethod
    def _read(db, review_id, owner):
        row = db.execute('SELECT id, owner, project_id, document '
            'FROM production_review_passes WHERE id=? AND owner=?',
            (review_id, owner)).fetchone()
        require(row is not None, 'production_review_not_found', 404)
        return row, json.loads(row['document'])

    def start_viewing(self, owner, run_id, preview_id, kind, idem):
        require(kind in ('human', 'child'), 'production_review_reviewer_kind_invalid')
        with self.store.transaction() as db:
            saved = db.execute('SELECT document, video FROM production_shot_previews '
                'WHERE id=? AND owner=? AND run_id=?', (preview_id, owner, run_id)).fetchone()
            require(saved, 'production_shot_preview_not_found', 404)
            row = json.loads(saved[0])
            clip = row.get('clip') or {}
            require(saved[1] and sha256(saved[1]).hexdigest() == clip.get('sha256')
                and clip.get('run_id') == run_id and clip.get('version_id') == preview_id,
                'production_shot_preview_media_unavailable', 409)
        media = dict(clip_sha256=clip['sha256'], duration_seconds=clip['duration_seconds'],
            source_kind='shot-preview', source_id=preview_id, source_sha256=clip['source_sha256'])
        return self.create_first(owner, row['project_id'], dict(media=media, reviewer_kind=kind,
            subject_id=digest(dict(preview=preview_id, attempt=idem))), idem, viewing=True)

    def create_first(self, owner, project_id, request, idem, *, viewing=False):
        checked = validate_first_request(request)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'production_review_idempotency_invalid')
        fingerprint = digest(dict(project_id=project_id, request=checked))
        if viewing:
            fingerprint = digest(dict(viewing=fingerprint))
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            existing = db.execute('SELECT id, request_sha256, document '
                'FROM production_review_passes WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if existing:
                require(existing['request_sha256'] == fingerprint,
                    'production_review_idempotency_conflict', 409)
                return self._public(json.loads(existing['document']),
                    identity=existing['id'], project_id=project_id)
            identity = str(uuid4())
            document = dict(schema=SCHEMA, pass_kind='first', media=checked['media'],
                reviewer_kind=checked['reviewer_kind'], subject_id=checked['subject_id'],
                neutral_prompt=FIRST_PROMPT, context_id=uuid4().hex,
                status='awaiting_recall', recall=None, recall_sha256=None,
                recall_idempotency_key=None, recall_request_sha256=None,
                professional_pass_id=None, formal_review_approved=False)
            if viewing:
                document.update(viewing_started_at=time.time(), evidence_scope='browser_playback')
            self._insert(db, identity, owner, project_id, idem, fingerprint, document)
            return self._public(document, identity=identity, project_id=project_id)

    @staticmethod
    def _insert(db, identity, owner, project_id, idem, fingerprint, document):
        db.execute('INSERT INTO production_review_passes VALUES (?,?,?,?,?,?)',
            (identity, owner, project_id, idem,
             fingerprint, json.dumps(document, ensure_ascii=False, sort_keys=True,
                 separators=(',', ':'))))

    def submit_recall(self, owner, review_id, request, idem):
        checked = validate_recall_request(request)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'production_review_idempotency_invalid')
        fingerprint = digest(dict(review_id=review_id, request=checked))
        with self.store.transaction() as db:
            row, document = self._read(db, review_id, owner)
            require(document.get('pass_kind') == 'first', 'production_review_pass_invalid', 409)
            if document.get('recall') is not None:
                require(document.get('recall_idempotency_key') == idem
                    and document.get('recall_request_sha256') == fingerprint,
                    'production_review_recall_closed', 409)
                return self._public(document, identity=row['id'],
                    project_id=row['project_id'])
            require(document['status'] == 'awaiting_recall', 'production_review_recall_closed', 409)
            if 'viewing_started_at' in document:
                require(time.time() - document['viewing_started_at'] >= document['media']['duration_seconds'],
                    'production_review_playback_incomplete', 409)
            document.update(recall=checked, recall_sha256=digest(checked),
                recall_idempotency_key=idem, recall_request_sha256=fingerprint,
                status='recall_saved')
            db.execute('UPDATE production_review_passes SET document=? WHERE id=? AND owner=?',
                (json.dumps(document, ensure_ascii=False, sort_keys=True,
                    separators=(',', ':')), review_id, owner))
            return self._public(document, identity=row['id'], project_id=row['project_id'])

    def open_professional(self, owner, review_id, request, idem):
        checked = validate_professional_request(request)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'production_review_idempotency_invalid')
        fingerprint = digest(dict(review_id=review_id, request=checked))
        with self.store.transaction() as db:
            row, first = self._read(db, review_id, owner)
            existing = db.execute('SELECT id, request_sha256, document '
                'FROM production_review_passes WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if existing:
                require(existing['request_sha256'] == fingerprint,
                    'production_review_idempotency_conflict', 409)
                return self._public(json.loads(existing['document']),
                    identity=existing['id'], project_id=row['project_id'])
            require(first.get('pass_kind') == 'first', 'production_review_pass_invalid', 409)
            require(first.get('recall') is not None and first['status'] in {
                'recall_saved', 'professional_released'}, 'production_review_recall_required', 409)
            require(first.get('professional_pass_id') is None,
                'production_review_professional_closed', 409)
            identity = str(uuid4())
            document = dict(schema=SCHEMA, pass_kind='professional',
                first_pass_id=review_id, media=deepcopy(first['media']),
                reviewer_kind=checked['reviewer_kind'], subject_id=checked['subject_id'],
                materials=checked['materials'], first_recall=deepcopy(first['recall']),
                first_recall_sha256=first['recall_sha256'], status='opened',
                verdict=None, findings=None, findings_sha256=None,
                findings_idempotency_key=None, findings_request_sha256=None,
                formal_review_approved=False)
            self._insert(db, identity, owner, row['project_id'], idem, fingerprint, document)
            first.update(status='professional_released', professional_pass_id=identity)
            db.execute('UPDATE production_review_passes SET document=? WHERE id=? AND owner=?',
                (json.dumps(first, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
                 review_id, owner))
            return self._public(document, identity=identity, project_id=row['project_id'])

    def submit_findings(self, owner, review_id, request, idem):
        checked = validate_findings_request(request)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'production_review_idempotency_invalid')
        fingerprint = digest(dict(review_id=review_id, request=checked))
        with self.store.transaction() as db:
            row, document = self._read(db, review_id, owner)
            require(document.get('pass_kind') == 'professional',
                'production_review_pass_invalid', 409)
            if document.get('findings') is not None:
                require(document.get('findings_idempotency_key') == idem
                    and document.get('findings_request_sha256') == fingerprint,
                    'production_review_findings_closed', 409)
                return self._public(document, identity=row['id'],
                    project_id=row['project_id'])
            require(document['status'] == 'opened', 'production_review_findings_closed', 409)
            document.update(verdict=checked['verdict'], findings=checked['findings'],
                findings_sha256=digest(checked['findings']),
                findings_idempotency_key=idem, findings_request_sha256=fingerprint,
                status='findings_saved')
            db.execute('UPDATE production_review_passes SET document=? WHERE id=? AND owner=?',
                (json.dumps(document, ensure_ascii=False, sort_keys=True,
                    separators=(',', ':')), review_id, owner))
            return self._public(document, identity=row['id'], project_id=row['project_id'])

    def get(self, owner, review_id):
        with self.store.transaction() as db:
            row, document = self._read(db, review_id, owner)
            return self._public(document, identity=row['id'], project_id=row['project_id'])

    def list(self, owner, project_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            rows = db.execute('SELECT id, project_id, document FROM production_review_passes '
                'WHERE owner=? AND project_id=? ORDER BY rowid', (owner, project_id))
            return [self._public(json.loads(row['document']), identity=row['id'],
                project_id=row['project_id']) for row in rows]
