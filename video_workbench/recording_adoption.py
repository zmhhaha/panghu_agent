"""Transaction-local handoff of a confirmed recording-first candidate."""
from copy import deepcopy
import hashlib
import json
import re
import time
from uuid import uuid4

from agent_service.contracts import ServiceError, digest
from .audio_store import _wav, narration_binding, narration_document, speech_options
from .recording_evidence import verify_recording_evidence
from . import gpu_speech
from . import production_timeline


def _require(ok):
    if not ok:
        raise ServiceError('joint_plan_recording_handoff_invalid', 409)


def _mapping(project, recordings):
    joint = project['joint_plan']
    adaptation = joint.get('scene_adaptation') or {}
    rows = adaptation.get('scenes')
    shots = adaptation.get('storyboard_shots')
    _require(not joint.get('silent_handoff') and adaptation.get('status') == 'ready'
             and type(shots) is list and shots and type(rows) is list and type(recordings) is list
             and 1 <= len(rows) == len(project['scenes']) == len(recordings) <= 24)
    seen, units, cursor = set(), set(), 0
    for index, (row, scene, recording) in enumerate(zip(rows, project['scenes'], recordings, strict=True)):
        segment = row['segment_id']
        unit = recording.get('unit_id')
        _require(type(unit) is str and unit and unit not in units and segment not in seen
                 and row['order'] == index and row['recording_mode'] == 'independent'
                 and row['project_scene_id'] == scene['id'] and row['narration_start'] == 0
                 and row['narration_end'] == len(scene['narration'])
                 and segment == recording.get('segment_id') == row['scene_segment_id']
                 == scene['joint_plan']['segment_id']
                 and scene['joint_plan']['version_id'] == joint['version_id'])
        group = shots[cursor:cursor + len(row['shot_ids'])]
        _require(group and all(s['segment_id'] == segment for s in group)
                 and row['shot_ids'] == [s['shot_id'] for s in group])
        cursor += len(group)
        seen.add(segment)
        units.add(unit)
        yield scene, recording, group
    _require(cursor == len(shots))


def adopt_recordings(store, db, owner, project, version, timeline_sha256, recordings):
    """Called inside joint-plan adoption after scene IDs exist, before saving the head."""
    joint = project['joint_plan']
    _require(db.in_transaction and joint['version_id'] == version['id'] and version['project_id'] == project['id']
             and type(timeline_sha256) is str and re.fullmatch('[a-f0-9]{64}', timeline_sha256)
             and 'recording_adoption' not in joint)
    bound = []
    for scene, recording, shots in _mapping(project, recordings):
        audio_input = recording['audio_input']
        settings = audio_input['settings']
        gpu = settings['model'] == gpu_speech.MODEL
        if not gpu and not bound:
            _require(settings['voice'] in store.speech_voices)
            project['speech_settings'] = dict(voice=settings['voice'])
        _require(scene.get('head_audio_version_id') is None
                 and scene['speech_settings']['pronunciation'] == settings['pronunciation'])
        scene['speech_settings'] = speech_options(settings['speed'], settings['pronunciation'])
        if gpu:
            _require(settings['voice'] in gpu_speech.VOICES and settings['speed'] == 1.0)
            scene['speech_settings'].update(model=gpu_speech.MODEL, voice=settings['voice'],
                                            instruction=settings.get('instruction', ''))
        _require(narration_document(scene, store._project_speech_provider(project)) == audio_input)
        data, alignment = recording['wav'], recording['alignment']
        info = _wav(data)
        lead, tail = recording['leading_seconds'], recording['trailing_seconds']
        holds = recording.get('holds')
        if holds:
            holds = production_timeline.normalize_holds(dict(holds=holds))
        else:
            holds = production_timeline.normalize_holds(dict(
                leading_seconds=lead, trailing_seconds=tail))
        estimate = recording['estimated_seconds']
        _require(all(type(x) in (int, float) and 0 <= x <= 60 for x in (lead, tail, estimate))
                 and estimate > 0 and info.duration_seconds + lead + tail <= 60)
        _require(sum(hold['seconds'] for hold in holds if hold['position'] == 'before') == lead
                 and sum(hold['seconds'] for hold in holds if hold['position'] == 'after') == tail)
        starts = verify_recording_evidence(data, audio_input, alignment, [s['cue'] for s in shots])
        cursor = 0
        for shot, onset in zip(shots, starts, strict=True):
            _require(shot['start_seconds'] == cursor <= onset < shot['end_seconds']
                     and shot['cue']['at_seconds'] == onset)
            cursor = shot['end_seconds']
        _require(cursor == info.duration_seconds)
        scene.update(leading_seconds=lead, trailing_seconds=tail)
        operation = dict(id=str(uuid4()), owner=owner, project_id=project['id'], scene_id=scene['id'],
            kind='recording_adoption', status='completed', error=None, created_at=time.time(),
            submit_attempted=False, cancel_requested=False, upstream_stop_confirmed=True,
            input=audio_input, input_sha256=narration_binding(audio_input), unit_id=recording['unit_id'],
            timeline_sha256=timeline_sha256, version_id=version['id'])
        audio_id = store._insert_audio(db, project, scene['id'], operation, data, info,
                                       origin='tts', source_name=None)
        operation['candidate_id'] = audio_id
        db.execute('INSERT INTO audio_operations VALUES (?, ?, ?, ?, ?, ?, ?)',
            (operation['id'], owner, project['id'], scene['id'], 'recording-adoption:' + audio_id,
             digest(operation), json.dumps(operation)))
        db.execute('INSERT INTO audio_word_alignments VALUES (?, ?, ?, ?, ?)',
            (audio_id, project['id'], scene['id'], json.dumps(alignment), digest(alignment)))
        scene['head_audio_version_id'] = audio_id
        bound.append(dict(scene_id=scene['id'], segment_id=recording['segment_id'], unit_id=recording['unit_id'],
            audio_version_id=audio_id, audio_sha256=alignment['audio_sha256'], audio_seconds=info.duration_seconds,
            audio_input_sha256=digest(audio_input), alignment_sha256=digest(alignment), estimated_seconds=estimate,
            leading_seconds=lead, trailing_seconds=tail, holds=deepcopy(holds),
            operation_sha256=digest(operation)))
    receipt = dict(version_id=version['id'], timeline_sha256=timeline_sha256, recordings=bound,
                   mapping_sha256=digest(joint['scene_adaptation']))
    joint['recording_adoption'] = dict(receipt, sha256=digest(receipt))


def attach_adopted_recordings(db, project, run):
    """Recheck the adopted artifacts, never falling back to another TTS request."""
    from .candidate_recording import require_active_timeline

    joint = run['frozen']['joint_plan']
    receipt = joint['recording_adoption']
    _require(type(receipt) is dict and receipt.get('version_id') == run['joint_plan_version_id']
             and receipt.get('mapping_sha256') == digest(joint.get('scene_adaptation'))
             and receipt.get('sha256') == digest({k: v for k, v in receipt.items() if k != 'sha256'}))
    confirmation = require_active_timeline(db, run['owner'], project['id'], receipt['timeline_sha256'])
    confirmed = (confirmation.get('timeline') or {}).get('production_timeline') if isinstance(confirmation, dict) else None
    if confirmed is not None:
        run['confirmed_clock'] = production_timeline.validate(confirmed)
    for index, (scene, row, _) in enumerate(_mapping(project, receipt['recordings'])):
        item, frozen = run['items'][index], run['frozen']['scenes'][index]
        audio_id = row['audio_version_id']
        _require(row['scene_id'] == item['scene_id'] and audio_id == scene.get('head_audio_version_id')
                 and row['audio_input_sha256'] == digest(frozen['audio_input'])
                 and row['leading_seconds'] == frozen['leading_seconds']
                 and row['trailing_seconds'] == frozen['trailing_seconds'])
        record = db.execute('SELECT a.document, a.data, op.document AS operation, w.document AS alignment, '
            'w.document_sha256 FROM audio_versions a JOIN audio_operations op ON op.id=a.operation_id '
            'AND op.scene_id=a.scene_id AND op.project_id=a.project_id '
            'JOIN audio_word_alignments w ON w.audio_version_id=a.id AND w.scene_id=a.scene_id '
            'AND w.project_id=a.project_id WHERE a.id=? AND a.project_id=? AND a.scene_id=? AND op.owner=?',
            (audio_id, project['id'], scene['id'], run['owner'])).fetchone()
        _require(record is not None)
        metadata, operation = json.loads(record['document']), json.loads(record['operation'])
        data = bytes(record['data'])
        info = _wav(data)
        _require(digest(operation) == row['operation_sha256'] and operation['candidate_id'] == audio_id
                 and metadata['id'] == audio_id and metadata['settings'] == frozen['audio_input']['settings']
                 and metadata['sha256'] == row['audio_sha256'] == hashlib.sha256(data).hexdigest()
                 and metadata['duration_seconds'] == row['audio_seconds'] == info.duration_seconds
                 and digest(json.loads(record['alignment'])) == record['document_sha256'] == row['alignment_sha256'])
        item.update(audio_version_id=audio_id, audio_seconds=info.duration_seconds, audio_sha256=row['audio_sha256'])
    run['staged_narration']['timeline_sha256'] = receipt['timeline_sha256']


def verify_adopted_items(run):
    """A damaged journal must never turn an adopted recording back into a synthesis intent."""
    receipt = run['frozen']['joint_plan']['recording_adoption']
    evidence = run.get('staged_narration') or {}
    _require(receipt['timeline_sha256'] == evidence.get('timeline_sha256')
             and 'audio' in run['workflow_approved'] and evidence.get('status') == 'ready'
             and evidence.get('approved_sha256') == digest(evidence['scenes'])
             and len(run['items']) == len(receipt['recordings']))
    for item, recording in zip(run['items'], receipt['recordings'], strict=True):
        _require(item.get('audio_operation_id') is None and all(item.get(k) == recording[k]
                 for k in ('scene_id', 'audio_version_id', 'audio_sha256', 'audio_seconds')))
