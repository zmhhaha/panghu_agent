"""Candidate-scoped speech evidence. No writes to production scenes before adoption."""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json
from math import ceil
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from agent_service.contracts import ServiceError, digest
from .audio_store import MAX_PROJECT_AUDIO_BYTES, narration_document, _wav
from . import candidate_recording_review as narration_review
from .hyperframes_film_limits import FPS, MAX_SECONDS
from .staged_narration_cues import (build_narration_text_map, compare_recording_duration,
                                    staged_recording_alignment_beats)
from .word_alignment import validate_word_alignment


def require(ok, code='candidate_recording_conflict', status=409):
    if not ok:
        raise ServiceError(code, status)


def init_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS candidate_recordings(
        unit_id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
        operation_id TEXT NOT NULL, kind TEXT NOT NULL, input TEXT NOT NULL,
        wav BLOB NOT NULL, alignment TEXT, created_at REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS candidate_timelines(
        sha256 TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
        operation_id TEXT NOT NULL, document TEXT NOT NULL)""")
    db.execute('CREATE INDEX IF NOT EXISTS candidate_recording_project ON candidate_recordings(project_id)')
    db.execute("""CREATE TABLE IF NOT EXISTS candidate_recording_grants(
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
        operation_id TEXT NOT NULL, unit_id TEXT NOT NULL, source_unit_id TEXT NOT NULL,
        version TEXT NOT NULL, audio_sha256 TEXT NOT NULL, issued REAL NOT NULL,
        expires REAL NOT NULL, revoked REAL)""")


def local_aligner(directory, bilingual=None):
    # A timed-out inference must be stopped before the unit can be retried.
    def align(wav, audio_input):
        text = audio_input['spoken_text']
        mixed = bool(re.search('[A-Za-z]', text))
        model = bilingual if mixed else directory
        require(model, 'candidate_bilingual_model_unavailable', 503)
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'candidate.wav'
            path.write_bytes(wav)
            try:
                proc = subprocess.run([sys.executable, '-B', '-m', 'video_workbench.candidate_alignment_worker',
                                       str(path), str(Path(model).resolve()), 'mixed' if mixed else 'mandarin'],
                                      cwd=Path(__file__).resolve().parents[1],
                                      input=text.encode('utf-8'), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                      timeout=60, check=True)
            except subprocess.TimeoutExpired as exc:
                raise ServiceError('candidate_alignment_timeout', 504) from exc
            except subprocess.CalledProcessError as exc:
                raise ServiceError('candidate_alignment_failed', 503) from exc
            result = json.loads(proc.stdout)
            if 'error' in result:
                raise ServiceError(result['error'], 422)
        document = result['alignment']
        # The adapter sees actual speech. Bind the same exact units to the
        # explicit source/pronunciation mapping also used by production.
        require(result['beats']['spoken_text'] == text, 'candidate_text_changed')
        document['beats_sha256'] = digest(staged_recording_alignment_beats(audio_input))
        return document
    return align


def initial(speech, policy):
    voices = [v['id'] for v in speech.voice_catalog]
    require(speech.settings.voice in voices, 'candidate_voice_unavailable')
    state = dict(status='writing', units=[], samples=[], voices=voices, voice=speech.settings.voice,
                model=speech.settings.model, speed=1.0, duration_policy=policy, calls=0, sample_calls=0,
                alignment_calls=0, alignment_seconds=0, revision=1)
    narration_review.freeze(state)
    return state


def public(state):
    result = dict(deepcopy(state), sha256=digest(state))
    result.pop('narration_skill_binding', None)
    for unit in result['units']:
        unit.pop('prior_measurement', None)
        for option in unit.get('reuse_options', []):
            option.pop('prior_measurement', None)
    return result


def _input(state, unit):
    return narration_document(dict(narration=unit['narration'], speech_settings=dict(
        speed=state['speed'], pronunciation=unit.get('pronunciation', {}))),
        dict(model=state['model'], voice=unit.get('voice', state['voice'])))


def _fresh(unit):
    result = dict({key:unit[key] for key in ('segment_id','narration','pronunciation','estimated_seconds',
                                           'recording_hint') if key in unit},
                recording_unit_id=str(uuid4()), status='pending', attempts=0)
    prior = narration_review.previous_take(unit)
    if prior:
        result['prior_measurement'] = prior
    return result


def offer_reuse(db, op):
    """Offer only original, confirmed recordings, never samples or chained grants."""
    state = op['staged']['recording_first']
    if state['status'] != 'ready':
        return
    pending = {u['segment_id']: u for u in state['units'] if u['status'] == 'pending'}
    for row in db.execute('SELECT * FROM candidate_timelines WHERE owner=? AND project_id=? '
                          'AND operation_id<>? ORDER BY rowid DESC LIMIT 12',
                          (op['owner'], op['project_id'], op['id'])):
        proof = json.loads(row['document'])
        if digest(proof) != row['sha256']:
            continue
        for old in proof['units']:
            target = pending.get(old['segment_id'])
            if target is None or old.get('grant_id') or old['status'] != 'confirmed':
                continue
            source = db.execute('SELECT input FROM candidate_recordings WHERE owner=? AND project_id=? '
                                "AND unit_id=? AND operation_id=? AND kind='official'",
                                (op['owner'], op['project_id'], old['recording_unit_id'], row['operation_id'])).fetchone()
            if source and json.loads(source['input']) == _input(state, target):
                target['reuse_options'] = [dict(source_unit_id=old['recording_unit_id'],
                    recording_version=old['recording_version'], duration_seconds=old['duration_seconds'],
                    audio_url=old['audio_url'], audio_sha256=old['audio_sha256'],
                    alignment_sha256=old['alignment_sha256'])]
                if 'narration_skill' in state and 'narration_review' in old:
                    target['reuse_options'][0]['prior_measurement'] = narration_review.previous_take(old)
                del pending[old['segment_id']]


def check_grant(db, owner, project_id, operation_id, unit):
    if 'grant_id' not in unit:
        return
    row = db.execute('SELECT * FROM candidate_recording_grants WHERE id=? AND owner=? AND project_id=? '
                     'AND operation_id=? AND unit_id=? AND source_unit_id=? AND version=? AND audio_sha256=?',
                     (unit['grant_id'], owner, project_id, operation_id, unit['recording_unit_id'],
                      unit['source_unit_id'], unit['recording_version'], unit['audio_sha256'])).fetchone()
    require(row and row['revoked'] is None and row['issued'] <= time.time() < row['expires'],
            'candidate_reuse_unauthorized')


def grant_reuse(db, op, unit, source_id):
    state = op['staged']['recording_first']
    require(state['status'] == 'ready' and unit and unit['status'] == 'pending')
    option = next((r for r in unit.get('reuse_options', []) if r['source_unit_id'] == source_id), None)
    require(option is not None, 'candidate_reuse_unauthorized')
    now = time.time()
    unit.update(grant_id=str(uuid4()), grant_expires_at=now+7*86400, **option)
    unit.pop('reuse_options')
    db.execute('INSERT INTO candidate_recording_grants VALUES(?,?,?,?,?,?,?,?,?,?,NULL)',
        (unit['grant_id'], op['owner'], op['project_id'], op['id'], unit['recording_unit_id'],
         source_id, unit['recording_version'], unit['audio_sha256'], now, unit['grant_expires_at']))
    row = _row(db, op, unit)
    inp = json.loads(row['input'])
    doc = _evidence(row['wav'], inp, json.loads(row['alignment']))
    require(digest(doc) == unit['alignment_sha256'], 'candidate_recording_changed')
    if 'narration_skill' in state:
        unit['narration_review'] = narration_review.screen(state, unit, inp, row['wav'], _wav(row['wav']),
            reuse=unit.pop('prior_measurement', None))
    unit.update(anchors=_anchors(inp,doc), status='aligned', warning=_warning(unit))
    if all(u['status']=='aligned' for u in state['units']):
        _settle(op['staged'])


def revoke(db,op,request):
    state = op['staged']['recording_first']
    unit = next((u for u in state['units'] if u['recording_unit_id']==request.get('recording_unit_id')), None)
    require(unit and unit.get('grant_id') and state['status'] != 'recording')
    changed = db.execute('UPDATE candidate_recording_grants SET revoked=? WHERE id=? AND owner=? '
                         'AND operation_id=? AND revoked IS NULL',
                         (time.time(),unit['grant_id'],op['owner'],op['id']))
    require(changed.rowcount == 1)
    if state['status'] == 'confirmed':
        unit['grant_revoked'] = True
    else:
        state['units'][state['units'].index(unit)] = _fresh(unit)
        state.update(status='ready',revision=state['revision']+1)
        state.pop('total_seconds',None)


def prepare(op):
    staged = op['staged']
    state = staged['recording_first']
    steps = staged['independent']['steps']
    narration = steps['narration']['stage']['result']
    previous = {u['segment_id']:u for u in state['units']}
    units = []
    for row in narration['segments']:
        entry = _fresh(dict(segment_id=row['segment_id'], narration=row['narration'],
            pronunciation=row['pronunciation'], estimated_seconds=row['duration_seconds'],
            recording_hint=row['recording_hint']))
        old = previous.get(entry['segment_id'])
        if old and old['status'] == 'aligned' and _input(state,old) == _input(state,entry):
            entry.update(old, estimated_seconds=row['duration_seconds'], recording_hint=row['recording_hint'])
            entry['warning'] = _warning(entry)
        units.append(entry)
    blocked = any(u['recording_hint']['unit_plan'] != 'single' for u in units)
    state.update(status='needs_segmentation' if blocked else 'ready', units=units,
                 narration_sha256=digest(narration), revision=state['revision']+1)
    state.pop('total_seconds', None)
    staged['independent']['awaiting_step'] = 'recording_first'
    op.update(status='running', job_id=None, input_ref=None, submit_attempted=False)


def _warning(unit):
    return compare_recording_duration(unit['estimated_seconds'], unit['duration_seconds'])['status'] != 'within_tolerance'


def _settle(staged):
    state = staged['recording_first']
    units = state['units']
    if any(u['status'] in ('pending', 'recording', 'aligning', 'waiting_alignment') for u in units):
        return
    if any(u['status']=='failed' for u in units):
        state['status']='failed'
    elif any(u['status']=='manual_required' for u in units):
        state['status']='alignment_required'
    else:
        frames=sum(ceil(u['duration_seconds'] * FPS) for u in units)
        state['total_seconds']=frames / FPS
        low,high=staged['binding'].get('duration_range_seconds', (0, MAX_SECONDS))
        policy=state['duration_policy']
        if policy and policy['mode']=='maximum':
            high=min(high, policy['seconds'])
        state['status']='awaiting_confirmation' if low <= frames/FPS <= min(high, MAX_SECONDS) else 'duration_exceeded'


def _evidence(wav, inp, alignment, *, info=None):
    beats = staged_recording_alignment_beats(inp)
    doc = validate_word_alignment(alignment, beats)
    require(doc['audio_sha256']==sha256(wav).hexdigest() and doc['audio_seconds']==(info or _wav(wav)).duration_seconds,
            'word_alignment_audio_mismatch')
    return doc


def _anchors(inp, doc):
    # A pronunciation replacement can span many spoken units. Only the
    # replacement's outer boundaries correspond to source code points.
    mapping=build_narration_text_map(inp['narration'],inp['settings']['pronunciation'],
                                     spoken_text=inp['spoken_text'])
    anchors=[]
    spans=iter(mapping['spans'])
    span=next(spans)
    for row in doc['units']:
        def locate(offset, right):
            nonlocal span
            while offset >= span['spoken_end']:
                span=next(spans)
            if span['kind']=='verbatim':
                return span['source_start']+offset-span['spoken_start']+int(right)
            return span['source_end' if right else 'source_start']
        start=locate(row['spoken_start'],False)
        end=locate(row['spoken_end']-1,True)
        if anchors and start<anchors[-1]['end']:
            anchors[-1]['end']=end
        else:
            anchors.append(dict(start=start,end=end,start_seconds=row['start']))
    return anchors


def _row(db, op, unit):
    check_grant(db, op['owner'], op['project_id'], op['id'], unit)
    uid = unit['source_unit_id'] if 'grant_id' in unit else unit['recording_unit_id']
    row=db.execute("SELECT * FROM candidate_recordings WHERE owner=? AND project_id=? AND unit_id=? AND kind='official'",
                   (op['owner'],op['project_id'],uid)).fetchone()
    require(row and (row['operation_id']==op['id'] or 'grant_id' in unit), 'candidate_reuse_unauthorized')
    require(row is not None and json.loads(row['input'])==_input(op['staged']['recording_first'],unit)
            and sha256(row['wav']).hexdigest()==unit['audio_sha256'], 'candidate_recording_changed')
    return row


def _timeline(db, op):
    state=op['staged']['recording_first']
    segments, recordings=[],[]
    for u in state['units']:
        row=_row(db,op,u)
        inp=json.loads(row['input'])
        info = _wav(row['wav'])
        doc=_evidence(row['wav'],inp,json.loads(row['alignment']), info=info)
        require(digest(doc)==u['alignment_sha256'] and u['duration_seconds']==doc['audio_seconds'])
        narration_review.verify(state, u, inp, row['wav'], info)
        segments.append(dict(segment_id=u['segment_id'], recording_sha256=u['audio_sha256'],
                        duration_seconds=u['duration_seconds'],anchors=_anchors(inp,doc)))
        recordings.append(dict(segment_id=u['segment_id'],unit_id=u['recording_unit_id'],audio_input=inp,
            wav=row['wav'],alignment=doc,estimated_seconds=u['estimated_seconds'],leading_seconds=0,trailing_seconds=0))
    return dict(narration_sha256=state['narration_sha256'],segments=segments),recordings


def confirm(db,op):
    state=op['staged']['recording_first']
    require(state['status']=='awaiting_confirmation' and all(u['status']=='aligned' for u in state['units']))
    timeline,_=_timeline(db,op)
    op['staged']['recording_timeline']=timeline
    for unit in state['units']:
        unit['status']='confirmed'
    document=dict(operation_id=op['id'],units=state['units'],timeline=timeline,
                  duration_policy=state['duration_policy'])
    checksum=digest(document)
    db.execute('INSERT INTO candidate_timelines VALUES(?,?,?,?,?)',
               (checksum,op['owner'],op['project_id'],op['id'],json.dumps(document)))
    state.update(status='confirmed',timeline_sha256=checksum)


def require_active_timeline(db,owner,project_id,timeline_sha256):
    row=db.execute('SELECT * FROM candidate_timelines WHERE owner=? AND project_id=? AND sha256=?',
                   (owner,project_id,timeline_sha256)).fetchone()
    require(row is not None,'candidate_timeline_missing')
    document=json.loads(row['document'])
    require(digest(document)==timeline_sha256,'candidate_timeline_changed')
    for unit in document['units']:
        check_grant(db, owner, project_id, document['operation_id'], unit)
    return document


def for_adoption(db,op,owner,project_id):
    state=op['staged']['recording_first']
    key=state['timeline_sha256']
    proof=require_active_timeline(db,owner,project_id,key)
    timeline,records=_timeline(db,op)
    require(state['status']=='confirmed' and proof['operation_id']==op['id'] and proof['units']==state['units']
            and proof['timeline']==timeline==op['staged']['recording_timeline'],'candidate_timeline_changed')
    return key,records


def request_action(db, op, request):
    staged = op['staged']
    state = staged['recording_first']
    action = request['action']
    fields = {'reuse': {'recording_unit_id','source_unit_id'}, 'sample': {'voices'}, 'start': {'voice', 'speed'}, 'retry_alignment': {'recording_unit_id'},
              'import_alignment': {'recording_unit_id', 'alignment'}, 'rerecord': {'recording_unit_id'},
              'confirm_timeline': set()}
    require(action in fields and set(request) - {'action','expected_sha256'} <= fields[action],
            'candidate_recording_action_invalid',422)
    require(state['status'] not in ('recording', 'writing', 'confirmed'))
    # A retained take must not let a unit action start a pending or blocked batch.
    if action in ('retry_alignment', 'import_alignment', 'rerecord'):
        require(state['status'] in ('failed', 'alignment_required', 'duration_exceeded', 'awaiting_confirmation'))
    units = state['units']
    selected = next((u for u in units if u['recording_unit_id']==request.get('recording_unit_id')), None)
    if action == 'reuse':
        grant_reuse(db,op,selected,request.get('source_unit_id'))
        return
    if action == 'confirm_timeline':
        confirm(db,op)
        return
    if action == 'sample':
        voices = request.get('voices', [])
        require(2 <= len(voices) <= 3 and len(set(voices))==len(voices)
                and all(v in state['voices'] for v in voices), 'candidate_sample_voices_invalid',422)
        require(state['sample_calls'] + len(voices) <= 6 and state['calls'] + len(voices) <= 54,
                'candidate_speech_budget_exhausted')
        text = re.split(r'(?<=[。！？!?])', units[0]['narration'])[0][:80]
        db.execute("DELETE FROM candidate_recordings WHERE operation_id=? AND kind='sample'",(op['id'],))
        state['samples'] = [dict(voice=v,narration=text,status='pending',recording_unit_id=str(uuid4()))
                            for v in voices]
        state['after_sample'] = state['status']
    elif action == 'start':
        require(state['status'] in ('ready','duration_exceeded','awaiting_confirmation','failed','alignment_required'))
        require(all(u['recording_hint']['unit_plan']=='single' for u in units), 'candidate_needs_segmentation')
        voice, speed = request.get('voice',state['voice']),request.get('speed',state['speed'])
        require(voice in state['voices'], 'candidate_voice_unavailable')
        if (voice,speed)!=(state['voice'],state['speed']):
            state.update(voice=voice,speed=speed,units=[_fresh(u) for u in units])
        elif state['status']!='ready':
            raise ServiceError('candidate_recording_unchanged',409)
        for u in state['units']:
            _input(state,u)
    elif action == 'rerecord':
        require(selected is not None and selected['status']!='pending')
        units[units.index(selected)] = _fresh(selected)
    elif action in ('retry_alignment','import_alignment'):
        require(selected is not None and 'grant_id' not in selected and selected['status'] in ('manual_required','aligned'))
        row=_row(db,op,selected)
        if action=='import_alignment':
            doc=_evidence(row['wav'], json.loads(row['input']), request.get('alignment'))
            selected['anchors'] = _anchors(json.loads(row['input']), doc)
            _save_alignment(db, selected, doc, manual=True)
            _settle(staged)
            return
        require(selected['attempts'] < 3, 'candidate_alignment_budget_exhausted')
        selected.update(status='waiting_alignment', error=None)
    else:
        raise ServiceError('candidate_recording_action_invalid',422)
    pending = sum(u['status']=='pending' for u in state['units'])
    require(state['calls'] + pending <= 54, 'candidate_speech_budget_exhausted')
    state['status']='recording'
    if 'after_sample' not in state:
        state.pop('total_seconds',None)
        _settle(staged)


def _save_alignment(db,unit,doc,*,manual=False):
    db.execute('UPDATE candidate_recordings SET alignment=? WHERE unit_id=?',
               (json.dumps(doc),unit['recording_unit_id']))
    unit.update(status='aligned',alignment_sha256=digest(doc),manual=manual,error=None)


def advance(plans, operation_id):
    """Claim one external call durably. Never replay an unknown synthesis outcome."""
    with plans.store.transaction() as db:
        op=plans._op(db,operation_id)
        stage=op['staged']
        state=stage['recording_first']
        if state['status']!='recording' or op['status']!='running' or op['cancel_requested']:
            return
        project=plans.store._project(db,op['owner'],op['project_id'])
        if plans._binding(project)!=op['input_binding_sha256']:
            op.update(status='failed',error='joint_plan_stale')
            plans._write_op(db,op)
            return
        sample='after_sample' in state
        batch=state['samples'] if sample else state['units']
        unit=next((u for u in batch if u['status'] in ('recording','aligning','pending','waiting_alignment')),None)
        if unit is None:
            if sample:
                state['status']=state.pop('after_sample')
            else:
                _settle(stage)
            plans._write_op(db,op)
            return
        if unit['status'] in ('recording','aligning'):
            if time.time() - unit['started_at'] > 300:
                unit.update(status='failed' if unit['status']=='recording' else 'manual_required',
                            error='candidate_call_outcome_unknown')
                plans._write_op(db,op)
            return
        align=unit['status']=='waiting_alignment'
        inp=_input(state,unit)
        if align:
            wav=_row(db,op,unit)['wav']
            unit['attempts']+=1
            state['alignment_calls']+=1
            state['alignment_seconds']+=unit['duration_seconds']
        else:
            usage=db.execute('SELECT coalesce(sum(length(wav)),0) FROM candidate_recordings WHERE project_id=?',
                             (op['project_id'],)).fetchone()[0]
            if usage>=MAX_PROJECT_AUDIO_BYTES:
                unit.update(status='failed',error='candidate_storage_budget_exhausted')
                plans._write_op(db,op)
                return
            state['calls']+=1
            state['sample_calls']+=int(sample)
        claim=str(uuid4())
        unit.update(status='aligning' if align else 'recording', claim=claim,started_at=time.time())
        plans._write_op(db,op)
    error=None
    try:
        if align:
            require(plans.recording_aligner is not None,'candidate_aligner_unavailable',503)
            document=_evidence(wav,inp,plans.recording_aligner(wav,deepcopy(inp)))
        else:
            speech=plans.recording_speech
            require(speech and speech.settings.model==inp['settings']['model'],'candidate_speech_unavailable',503)
            result=speech.synthesize(inp['spoken_text'],voice=inp['settings']['voice'],speed=inp['settings']['speed'])
            wav=result.data
            info=_wav(wav)
            require(sample or 1 <= info.duration_seconds <= 60,'candidate_duration_unsupported')
            version = str(uuid4())
            review = None
            if not sample and 'narration_skill' in state:
                review = narration_review.screen(state, dict(unit, recording_version=version),
                    inp, wav, info, timeout=op['deadline_at'] - time.time() - 1)
    except ServiceError as exc:
        error=exc.code
    except Exception:
        error='candidate_alignment_failed' if align else 'candidate_speech_failed'
    with plans.store.transaction() as db:
        op=plans._op(db,operation_id)
        stage=op['staged']
        state=stage['recording_first']
        batch=state['samples'] if sample else state['units']
        unit=next((u for u in batch if u.get('claim')==claim),None)
        if (op['cancel_requested'] or op['status']!='running' or unit is None
                or unit['status'] not in ('recording','aligning')):
            return
        project=plans.store._project(db,op['owner'],op['project_id'])
        if (plans._binding(project)!=op['input_binding_sha256'] or time.time()>=op['deadline_at']):
            op.update(status='failed',error='joint_plan_stale')
            plans._write_op(db,op)
            return
        if not align and not error and usage+len(wav)>MAX_PROJECT_AUDIO_BYTES:
            error='candidate_storage_budget_exhausted'
        unit.pop('claim')
        unit['elapsed_ms']=round((time.time()-unit['started_at'])*1000)
        if error:
            unit.update(status='manual_required' if align else 'failed',error=error)
        elif align:
            unit['anchors'] = _anchors(inp,document)
            _save_alignment(db,unit,document)
        else:
            uid=unit['recording_unit_id']
            db.execute('INSERT INTO candidate_recordings VALUES(?,?,?,?,?,?,?,?,?)',
                (uid,op['owner'],op['project_id'],op['id'],'sample' if sample else 'official',
                 json.dumps(inp),wav,None,time.time()))
            unit.update(status='sampled' if sample else 'waiting_alignment',duration_seconds=info.duration_seconds,
                        audio_sha256=sha256(wav).hexdigest(),recording_version=version,
                        audio_url=f'/api/v1/joint-plan-operations/{operation_id}/recordings/{uid}')
            if not sample:
                if review:
                    unit['narration_review'] = review
                    unit.pop('prior_measurement', None)
                unit['warning']=_warning(unit)
        if sample:
            if all(u['status'] in ('sampled','failed') for u in batch):
                state['status']=state.pop('after_sample')
        else:
            _settle(stage)
        plans._write_op(db,op)
