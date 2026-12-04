"""Versioned, project-owned records of concrete narrative WikiSkill decisions."""
import json
import time
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from agent_service.contracts import ServiceError, digest


Note = Annotated[str, Field(min_length=1, max_length=1200)]
Identifier = Annotated[str, Field(min_length=1, max_length=100)]
SCRIPT_POSITIONS = {'narration_sentence', 'information_unit', 'paragraph', 'setup', 'reveal', 'analogy'}
STORYBOARD_POSITIONS = {'shot', 'cut', 'narration_cue', 'hold', 'comparison_layout'}


class UsagePosition(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    segment_id: Identifier
    kind: Literal['narration_sentence', 'information_unit', 'paragraph', 'setup', 'reveal', 'analogy',
                  'shot', 'cut', 'narration_cue', 'hold', 'comparison_layout']
    occurrence: int | None = Field(None, ge=1, le=100, strict=True)
    seconds: float | None = Field(None, ge=0, allow_inf_nan=False)
    detail: Note | None = None


class UsageEvidence(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    kind: Literal['source_observation', 'original_reproduction', 'transfer', 'production_comparison']
    scope: Note
    reference: Note
    finding: Note
    verdict: Literal['supported', 'partial', 'unsupported', 'insufficient']


class UsageEvidenceUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    evidence: UsageEvidence
    condition_revision: Note | None = None


class UsageRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    stage: Literal['script', 'storyboard']
    technique_id: Identifier
    replaced_technique_id: Identifier | None = None
    mode: Literal['as_is', 'parameter_adaptation', 'technique_switch']
    target: Note
    position: UsagePosition
    before: Note | None = None
    before_occurrence: int | None = Field(None, ge=1, le=100, strict=True)
    before_seconds: float | None = Field(None, ge=0, allow_inf_nan=False)
    after: Note
    decision: Note
    core_relationship: Note
    adjustable_parameters: Note | None = None
    baseline_plan_version_id: Identifier | None = None
    baseline_segment_id: Identifier | None = None
    evidence: UsageEvidence | None = None
    condition_revision: Note | None = None


def _require(condition, error):
    if not condition:
        raise ServiceError(error, 422)


def _narration_range(text, excerpt, occurrence):
    start = -1
    for _ in range(occurrence or 1):
        start = text.find(excerpt, start + 1)
        _require(start >= 0, 'wikiskill_usage_excerpt_not_in_version')
    if occurrence is None:
        _require(text.find(excerpt, start + 1) < 0, 'wikiskill_usage_excerpt_ambiguous')
    return dict(start=start, end=start + len(excerpt))


def _offered(version):
    return {(row['library'], row['id']): row for row in version.get('offered_narrative_wikiskills', [])}


def _technique_reference(row):
    return {key: row[key] for key in ('id', 'library', 'title', 'sha256', 'skill_md_sha256')}


class WikiSkillUsageStore:
    def __init__(self, plans):
        self.plans = plans
        with plans.store.transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS wikiskill_production_usage (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL, version_id TEXT NOT NULL,
                idem TEXT NOT NULL, request_sha256 TEXT NOT NULL, document TEXT NOT NULL,
                UNIQUE(owner, project_id, version_id, idem))''')

    def _version(self, db, owner, project_id, version_id):
        self.plans.store._project(db, owner, project_id)
        version = self.plans._version(db, owner, version_id)
        if version['project_id'] != project_id:
            raise ServiceError('not_found', 404)
        return version

    def read(self, owner, project_id, version_id):
        with self.plans.store.transaction() as db:
            version = self._version(db, owner, project_id, version_id)
            rows = db.execute('SELECT document FROM wikiskill_production_usage '
                              'WHERE owner=? AND project_id=? AND version_id=? ORDER BY rowid DESC',
                              (owner, project_id, version_id))
            records = [json.loads(row[0]) for row in rows]
        return dict(records=records, offered=[_technique_reference(row) for row in _offered(version).values()])

    def add_evidence(self, owner, project_id, version_id, record_id, request, idem):
        payload = request.model_dump(exclude_none=True)
        signature = digest(payload)
        with self.plans.store.transaction() as db:
            self._version(db, owner, project_id, version_id)
            stored = db.execute('SELECT document FROM wikiskill_production_usage '
                                'WHERE id=? AND owner=? AND project_id=? AND version_id=?',
                                (record_id, owner, project_id, version_id)).fetchone()
            if stored is None:
                raise ServiceError('not_found', 404)
            row = json.loads(stored[0])
            updates = row.setdefault('evidence_updates', [])
            for update in updates:
                if update['request_id'] == idem:
                    if update['request_sha256'] != signature:
                        raise ServiceError('idempotency_conflict', 409)
                    return row
            updates.append(dict(payload, recorded_at=time.time(), request_id=idem, request_sha256=signature))
            db.execute('UPDATE wikiskill_production_usage SET document=? WHERE id=?', (json.dumps(row), record_id))
            return row

    def record(self, owner, project_id, version_id, request, idem):
        payload = request.model_dump(exclude_none=True)
        signature = digest(payload)
        with self.plans.store.transaction() as db:
            version = self._version(db, owner, project_id, version_id)
            prior = db.execute('SELECT request_sha256,document FROM wikiskill_production_usage '
                               'WHERE owner=? AND project_id=? AND version_id=? AND idem=?',
                               (owner, project_id, version_id, idem)).fetchone()
            if prior:
                if prior['request_sha256'] != signature:
                    raise ServiceError('idempotency_conflict', 409)
                return json.loads(prior['document'])

            techniques = _offered(version)
            technique = techniques.get((request.stage, request.technique_id))
            _require(technique is not None, 'wikiskill_usage_technique_not_offered')
            previous = techniques.get((request.stage, request.replaced_technique_id))
            if request.mode == 'technique_switch':
                _require(previous is not None and request.replaced_technique_id != request.technique_id,
                         'wikiskill_usage_replaced_technique_required')
            else:
                _require(request.replaced_technique_id is None, 'wikiskill_usage_replaced_technique_unexpected')

            segment = next((item for item in version['result']['scenes']
                            if item['segment_id'] == request.position.segment_id), None)
            _require(segment is not None, 'wikiskill_usage_position_not_in_version')
            position = self._position(db, owner, version, segment, request)
            row = dict(payload, id=str(uuid4()), project_id=project_id, plan_version_id=version_id,
                       technique=_technique_reference(technique), position=position, recorded_at=time.time(),
                       source='creator_record')
            if previous is not None:
                row['replaced_technique'] = _technique_reference(previous)
            db.execute('INSERT INTO wikiskill_production_usage VALUES (?, ?, ?, ?, ?, ?, ?)',
                       (row['id'], owner, project_id, version_id, idem, signature, json.dumps(row)))
            return row

    def _position(self, db, owner, version, segment, request):
        position = request.position.model_dump(exclude_none=True)
        baseline = None
        if request.baseline_plan_version_id:
            _require(request.baseline_plan_version_id != version['id'] and request.baseline_segment_id,
                     'wikiskill_usage_baseline_invalid')
            baseline = self._version(db, owner, version['project_id'], request.baseline_plan_version_id)
            original = next((item for item in baseline['result']['scenes']
                             if item['segment_id'] == request.baseline_segment_id), None)
            _require(original is not None, 'wikiskill_usage_baseline_invalid')
        else:
            _require(request.baseline_segment_id is None, 'wikiskill_usage_baseline_invalid')
        if request.stage == 'script':
            _require(request.position.kind in SCRIPT_POSITIONS and request.position.seconds is None
                     and request.before_seconds is None,
                     'wikiskill_usage_position_invalid')
            position['after_range'] = _narration_range(segment['narration'], request.after, request.position.occurrence)
            if request.before is None:
                _require(baseline is None and request.before_occurrence is None, 'wikiskill_usage_baseline_invalid')
                position['before_source'] = 'new_narration'
            elif baseline:
                position['before_range'] = _narration_range(original['narration'], request.before,
                                                           request.before_occurrence)
                position['before_source'] = 'baseline_plan'
            else:
                operation = self.plans._op(db, version['operation_id'], owner)
                text = operation['document']['project']['script']
                if request.before in text:
                    position['before_range'] = _narration_range(text, request.before, request.before_occurrence)
                    position['before_source'] = 'frozen_input_script'
                else:
                    source_ids = segment.get('source_scene_ids', [])
                    sources = [source for source in operation['document']['scenes']
                               if source['scene_id'] in source_ids and request.before in source['narration']]
                    _require(bool(sources), 'wikiskill_usage_excerpt_not_in_version')
                    _require(len(sources) == 1, 'wikiskill_usage_excerpt_ambiguous')
                    source = sources[0]
                    position['before_range'] = _narration_range(source['narration'], request.before,
                                                               request.before_occurrence)
                    position.update(before_source='frozen_input_scene', before_scene_id=source['scene_id'])
            return position

        _require(request.position.kind in STORYBOARD_POSITIONS and request.position.occurrence is None
                 and request.before_occurrence is None, 'wikiskill_usage_position_invalid')
        _require(request.before is not None, 'wikiskill_usage_storyboard_baseline_required')
        if request.position.kind in {'cut', 'narration_cue', 'hold'}:
            _require(request.position.seconds is not None, 'wikiskill_usage_time_required')
        if request.position.seconds is not None:
            _require(request.position.seconds <= segment['duration_seconds'], 'wikiskill_usage_time_outside_shot')
            position['timeline'] = 'planned'
            if request.position.kind in {'cut', 'narration_cue'}:
                scenes = version['result']['scenes']
                index = scenes.index(segment)
                position['project_seconds'] = round(sum(scene['duration_seconds'] for scene in scenes[:index])
                                                    + request.position.seconds, 4)
                cut_after = request.position.seconds == segment['duration_seconds']
                if request.position.kind == 'cut' and cut_after and index + 1 < len(scenes):
                    position['next_segment_id'] = scenes[index + 1]['segment_id']
        if request.before_seconds is not None and baseline:
            _require(request.before_seconds <= original['duration_seconds'], 'wikiskill_usage_time_outside_shot')
        if request.position.kind == 'comparison_layout':
            _require(bool(request.position.detail), 'wikiskill_usage_position_detail_required')
        return position
