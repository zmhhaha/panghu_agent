"""Match recordings across adopted candidates by frozen narration ranges."""
import hashlib
import json
import time
from uuid import uuid4

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_joint_plan_staged_scenes import ADAPTATION_SCHEMA

from .audio_store import narration_alignment_beats, narration_binding
from .speech import inspect_wav


SCHEMA = 'video.production-run-staged-recording-reuse.v1'
ERROR = 'production_run_staged_recording_reuse_invalid'


def _require(value, code=ERROR):
    if not value:
        raise ServiceError(code, 409)


def _mapping(run):
    frozen = run.get('frozen')
    _require(type(frozen) is dict and digest(frozen) == run.get('binding_sha256'))
    joint = frozen.get('joint_plan')
    _require(type(joint) is dict and joint.get('version_id') == run.get('joint_plan_version_id'))
    adaptation = joint.get('scene_adaptation')
    _require(type(adaptation) is dict and adaptation.get('schema_version') == ADAPTATION_SCHEMA
             and adaptation.get('status') == 'ready')
    rows = adaptation.get('scenes')
    scenes, items = frozen.get('scenes'), run.get('items')
    _require(type(rows) is list and type(scenes) is list and type(items) is list
             and 1 <= len(rows) == len(scenes) == len(items) <= 24)
    mapping = {}
    scene_ids, shot_ids = set(), set()
    for index, (row, scene, item) in enumerate(zip(rows, scenes, items, strict=True)):
        _require(all(type(value) is dict for value in (row, scene, item)))
        scene_id, segment_id = row.get('project_scene_id'), row.get('segment_id')
        start, end, shots = row.get('narration_start'), row.get('narration_end'), row.get('shot_ids')
        _require(type(scene_id) is str and scene_id not in scene_ids and scene_id == scene.get('id') == item.get('scene_id')
                 and isinstance(scene.get('joint_plan'), dict)
                 and row.get('scene_segment_id') == scene['joint_plan'].get('segment_id')
                 and scene['joint_plan'].get('version_id') == run['joint_plan_version_id']
                 and type(row.get('order')) is int and row['order'] == index
                 and type(segment_id) is str and bool(segment_id)
                 and type(start) is int and type(end) is int and 0 <= start < end
                 and type(shots) is list and bool(shots)
                 and all(type(shot_id) is str and bool(shot_id) for shot_id in shots)
                 and len(set(shots)) == len(shots) and not shot_ids.intersection(shots))
        identity = (segment_id, start, end)
        _require(identity not in mapping)
        audio = scene.get('audio_input')
        _require(type(audio) is dict and type(audio.get('narration')) is str and len(audio['narration']) == end - start)
        mapping[identity] = (index, row, scene, item)
        scene_ids.add(scene_id)
        shot_ids.update(shots)
    return mapping


def plan_recording_reuse(source, target):
    """Describe byte verification candidates in target order, without changing either run."""
    _require(all('recording_adoption' not in ((run.get('frozen') or {}).get('joint_plan') or {})
                 for run in (source, target)), 'production_run_recording_adoption_conflict')
    _require(source.get('id') != target.get('id')
             and source.get('owner') == target.get('owner')
             and source.get('project_id') == target.get('project_id')
             and source.get('joint_plan_version_id') != target.get('joint_plan_version_id')
             and source.get('audio_mode', 'narration') == target.get('audio_mode', 'narration') == 'narration')
    _require(source.get('status') == 'completed'
             and not any(source.get(key) for key in ('draining', 'blocked_reason', 'cancel_requested'))
             and (source.get('workflow_mode') != 'manual' or 'audio' in source.get('workflow_approved', ()))
             and all(not intent.get('active') for intent in source.get('intents', {}).values()),
             'production_run_staged_recording_source_not_completed')
    old, new = _mapping(source), _mapping(target)
    film = source.get('film')
    _require(type(film) is dict and digest(film) == source.get('film_sha256')
             and film.get('joint_plan_version_id') == source['joint_plan_version_id']
             and film.get('content_binding_sha256') == source['binding_sha256']
             and type(film.get('scenes')) is list and len(film['scenes']) == len(old))
    result = []
    for identity, (target_index, target_row, scene, target_item) in new.items():
        previous = old.get(identity)
        if previous is None:
            continue
        source_index, source_row, old_scene, item = previous
        if old_scene['audio_input'] != scene['audio_input']:
            continue
        clock = film['scenes'][source_index]
        keys = ('scene_id', 'audio_version_id', 'audio_sha256', 'audio_seconds')
        _require(type(clock) is dict and all(item.get(key) == clock.get(key) for key in keys))
        result.append(dict(source_index=source_index, target_index=target_index,
            source_scene_id=item['scene_id'], target_scene_id=target_item['scene_id'],
            source_audio_version_id=item.get('audio_version_id'), audio_sha256=item.get('audio_sha256'),
            audio_seconds=item.get('audio_seconds'), audio_input_sha256=digest(scene['audio_input']),
            source_mapping_sha256=digest(source_row), target_mapping_sha256=digest(target_row)))
    return result


def _verified_original(db, run, row, audio_input):
    audio_id = row['source_audio_version_id']
    record = db.execute('SELECT document,data,operation_id FROM audio_versions '
        'WHERE id=? AND project_id=? AND scene_id=?', (audio_id, run['project_id'], row['source_scene_id'])).fetchone()
    _require(record is not None)
    metadata, data = json.loads(record['document']), bytes(record['data'])
    _require(type(metadata) is dict)
    checksum = hashlib.sha256(data).hexdigest()
    info = inspect_wav(data)
    _require(metadata.get('id') == audio_id and metadata.get('operation_id') == record['operation_id']
             and metadata.get('audio_bytes') == len(data)
             and metadata.get('input_sha256') == narration_binding(audio_input)
             and metadata.get('narration') == audio_input['narration']
             and metadata.get('settings') == audio_input['settings']
             and metadata.get('provider_speed', audio_input['settings']['speed']) == audio_input['settings']['speed']
             and metadata.get('duration_seconds') == row['audio_seconds'] == info.duration_seconds
             and metadata.get('sha256') == row['audio_sha256'] == checksum)
    operation = db.execute('SELECT document FROM audio_operations WHERE id=? AND owner=? AND project_id=? AND scene_id=?',
        (record['operation_id'], run['owner'], run['project_id'], row['source_scene_id'])).fetchone()
    _require(operation is not None)
    child = json.loads(operation['document'])
    expected_input = (audio_input if child.get('kind') != 'audio_upload'
                      else {key: value for key, value in audio_input.items() if key != 'spoken_text'})
    _require(type(child) is dict and child.get('status') == 'completed'
             and child.get('candidate_id') == audio_id and child.get('upstream_stop_confirmed') is True
             and not child.get('cancel_requested') and child.get('input') == expected_input)
    return metadata, data, info


def _copy_alignment(store, db, project, row, audio_input, version_id):
    original = db.execute('SELECT document,document_sha256 FROM audio_word_alignments '
        'WHERE audio_version_id=? AND project_id=? AND scene_id=?',
        (row['source_audio_version_id'], project['id'], row['source_scene_id'])).fetchone()
    if original is None:
        return None
    beats = narration_alignment_beats(project, row['target_scene_id'], audio_input)
    checked = dict(sha256=row['audio_sha256'], duration_seconds=row['audio_seconds'])
    if store._stored_alignment(original, beats, checked) is None:
        return None
    db.execute('INSERT INTO audio_word_alignments VALUES (?, ?, ?, ?, ?)',
        (version_id, project['id'], row['target_scene_id'], original['document'], original['document_sha256']))
    return original['document_sha256']


def attach_recordings(store, db, project, target, source):
    """Create target-scene versions of verified WAVs in the run start transaction."""
    candidates = plan_recording_reuse(source, target)
    copies = []
    for row in candidates:
        index = row['target_index']
        scene = target['frozen']['scenes'][index]
        audio_input = scene['audio_input']
        try:
            metadata, data, info = _verified_original(db, source, row, audio_input)
        except (ServiceError, ValueError, TypeError, AttributeError):
            continue
        if info.duration_seconds + scene['leading_seconds'] + scene['trailing_seconds'] > 60:
            continue
        operation = dict(id=str(uuid4()), owner=target['owner'], project_id=target['project_id'],
            scene_id=row['target_scene_id'], kind='audio_reuse', status='completed', error=None,
            created_at=time.time(), submit_attempted=False, cancel_requested=False, upstream_stop_confirmed=True,
            input=audio_input, input_sha256=narration_binding(audio_input), source_run_id=source['id'],
            source_audio_version_id=row['source_audio_version_id'])
        try:
            version_id = store._insert_audio(db, project, row['target_scene_id'], operation, data, info,
                                             origin='reused', source_name=metadata.get('source_name'))
        except ServiceError as error:
            if error.code != 'audio_storage_limit':
                raise
            continue
        operation['candidate_id'] = version_id
        db.execute('INSERT INTO audio_operations VALUES (?, ?, ?, ?, ?, ?, ?)',
            (operation['id'], target['owner'], target['project_id'], row['target_scene_id'],
             'production-run:' + target['id'] + ':audio-reuse:' + str(index), digest(operation), json.dumps(operation)))
        alignment_sha256 = _copy_alignment(store, db, project, row, audio_input, version_id)
        target['items'][index].update(audio_version_id=version_id, audio_sha256=row['audio_sha256'],
                                      audio_seconds=row['audio_seconds'])
        copies.append(dict(row, target_audio_version_id=version_id, source_metadata_sha256=digest(metadata),
                           alignment_sha256=alignment_sha256))
    receipt = dict(schema=SCHEMA, source_run_id=source['id'], source_version_id=source['joint_plan_version_id'],
        source_binding_sha256=source['binding_sha256'], source_film_sha256=source['film_sha256'],
        target_run_id=target['id'], target_version_id=target['joint_plan_version_id'],
        target_binding_sha256=target['binding_sha256'], recordings=copies,
        module_reauthor_reason='production_run_scene_package_context_changed')
    receipt['sha256'] = digest(receipt)
    target['staged_recording_reuse'] = receipt


def verify_receipt(run):
    receipt = run.get('staged_recording_reuse')
    if receipt is None:
        return
    _require(type(receipt) is dict and receipt.get('schema') == SCHEMA
             and receipt['target_run_id'] == run['id']
             and receipt['target_version_id'] == run['joint_plan_version_id']
             and receipt['target_binding_sha256'] == run['binding_sha256']
             and receipt['sha256'] == digest({key: value for key, value in receipt.items() if key != 'sha256'}))
    mapping = {row['project_scene_id']: row for _, row, _, _ in _mapping(run).values()}
    seen = set()
    for row in receipt['recordings']:
        index = row['target_index']
        _require(type(index) is int and index not in seen and 0 <= index < len(run['items']))
        scene, item = run['frozen']['scenes'][index], run['items'][index]
        _require(item['scene_id'] == row['target_scene_id']
                 and item['audio_version_id'] == row['target_audio_version_id']
                 and item['audio_sha256'] == row['audio_sha256'] and item['audio_seconds'] == row['audio_seconds']
                 and item['audio_operation_id'] is None and row['audio_input_sha256'] == digest(scene['audio_input'])
                 and row['target_mapping_sha256'] == digest(mapping[item['scene_id']]))
        seen.add(index)
