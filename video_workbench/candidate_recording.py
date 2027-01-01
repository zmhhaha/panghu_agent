"""Candidate-scoped speech evidence. No writes to production scenes before adoption."""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json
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
from . import gpu_speech
from . import narration_continuity as continuity
from . import production_timeline
from .hyperframes_film_limits import FPS, MAX_SECONDS
from .staged_narration_cues import (build_narration_text_map, compare_recording_duration,
                                    staged_recording_alignment_beats)
from .word_alignment import validate_word_alignment


GPU_TEXT_WARNING = 160
GPU_TEXT_LIMIT = 240
NARRATION_GUIDANCE = '不要在旁白中提及本片的预计时长、剩余分钟或能循环播放几遍。事件本身的时长不受此限。'
GPU_INPUT_LIMITS = (f'本地 Qwen3-TTS 每段应用 pronunciation 后最多 {GPU_TEXT_LIMIT} 个字符，'
                    f'超过 {GPU_TEXT_WARNING} 个字符仅提醒。标点、空格和展开的数字计入字符数。'
                    '每段须为单行可打印文本，录音不超过 60 秒。')
_SELF_TIMING = re.compile(
    r'(?:本片|本视频|本期|这(?:部|条|个)视频|这期(?:节目)?|这部片子|这段视频)'
    r'(?:的?(?:片长|时长|长度|节目|视频))?(?:只有|仅有|有|为|约|大概|总共|一共|就|才|大约|用时|是|共|仅|长|，|：)*'
    r'(?:[零〇一二三四五六七八九十百两半几\d.]+(?:小时|分(?:钟)?|秒)|[^\n。！？]{0,10}(?:放|播)[^。！？]{0,8}遍)')


def duration_mentions(narration):
    return [i for i, row in enumerate(narration.get('segments', []), 1)
            if _SELF_TIMING.search(re.sub(r'\s+', '', row.get('narration', '')))]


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


def planning_models(speech):
    """Choices before writing. Do not synthesize, pin a voice or spend a sample."""
    base = dict(model=speech.settings.model, voice=speech.settings.voice, voices=[])
    return [dict(model=p['model'], voice=p['voice'], **_text_limits(p['model']))
            for p in _providers(base)]


def _text_limits(model):
    if model == gpu_speech.MODEL:
        return dict(limit=GPU_TEXT_LIMIT, warning_threshold=GPU_TEXT_WARNING)
    return dict(limit=None)


def initial(speech, policy, *, previous=None, model=None):
    voices = [v['id'] for v in speech.voice_catalog]
    require(speech.settings.voice in voices, 'candidate_voice_unavailable')
    state = dict(status='writing', units=[], samples=[], voices=voices, voice=speech.settings.voice,
                model=speech.settings.model, speed=1.0, duration_policy=policy, calls=0, sample_calls=0,
                alignment_calls=0, alignment_seconds=0, revision=1)
    if model is not None:
        selected = next((p for p in _providers(state) if p['model'] == model), None)
        require(selected is not None, 'candidate_speech_unavailable', 409)
        if not previous or previous['model'] != model:
            previous = dict(selected, speed=1.0)
    if previous:
        # Keep the project's selection, even during a GPU outage. Resolve available
        # providers anew and validate the selection at start, before queueing speech.
        if previous['model'] != state['model']:
            state['base_provider'] = {key: state[key] for key in ('model', 'voices', 'voice')}
            state['voices'] = list(gpu_speech.VOICES) if previous['model'] == gpu_speech.MODEL else []
        state.update({key: previous[key] for key in ('model', 'voice', 'speed')})
        if previous.get('narration_style') in continuity.STYLES:
            state['narration_style'] = previous['narration_style']
    narration_review.freeze(state)
    return state


def _preview_clock(state):
    clock = production_timeline.build(continuity.clock_rows(state['units'], state.get('holds', [])))
    require(clock['total_seconds'] == state['total_seconds'], 'candidate_timeline_changed')
    return clock


def public(state, *, operation_id=None, direction=False):
    result = dict(deepcopy(state), sha256=digest(state))
    result.pop('narration_skill_binding', None)
    result.pop('base_provider', None)
    result['providers'] = _providers(state)
    if (operation_id and state['status'] in ('awaiting_confirmation', 'confirmed')
            and state.get('total_seconds', MAX_SECONDS+1) <= MAX_SECONDS):
        result['preview_url'] = f"/api/v1/joint-plan-operations/{operation_id}/recording-preview/{result['sha256']}"
        if direction:
            # Display only. Use the WAV preview's exact clock, including holds and per-segment rounding.
            try:
                clock = _preview_clock(state)
            except ServiceError:
                # A stale preview must not prevent the user from revising the recording.
                del result['preview_url']
            else:
                result['preview_clock'] = dict(fps=clock['fps'], segments=[
                    {key: row[key] for key in ('segment_id', 'start_frame', 'end_frame')}
                    for row in clock['segments']])
    for provider in result['providers']:
        if provider['model'] == gpu_speech.MODEL:
            provider.update(_text_limits(provider['model']))
    for unit in result['units']:
        unit.pop('acoustics', None)
        unit.pop('prior_measurement', None)
        unit['spoken_length'] = len(_input(state, unit)['spoken_text'])
        for option in unit.get('reuse_options', []):
            option.pop('prior_measurement', None)
            option.pop('acoustics', None)
    return result


def _providers(state):
    base = state.get('base_provider') or {key:state[key] for key in ('model','voices','voice')}
    options = [deepcopy(base)]
    if gpu_speech.configured():
        options.append(dict(model=gpu_speech.MODEL, voices=list(gpu_speech.VOICES), voice='Serena'))
    return options


def _input(state, unit):
    model = unit.get('model', state['model'])
    provider = dict(model=model, voice=unit.get('voice', state['voice']))
    if model == gpu_speech.MODEL:
        provider['instruction'] = unit.get('instruction', '')
    return narration_document(dict(narration=unit['narration'], speech_settings=dict(
        speed=unit.get('speed',state['speed']), pronunciation=unit.get('pronunciation', {}))), provider)


def _check_gpu_input(document):
    if document['settings']['model'] != gpu_speech.MODEL:
        return
    text, instruction = document['spoken_text'], document['settings']['instruction']
    require(len(text) <= GPU_TEXT_LIMIT, 'candidate_gpu_text_too_long', 422)
    require(text.strip() and text.isprintable() and '<|' not in text, 'candidate_gpu_text_invalid', 422)
    require(not instruction or (instruction.strip() and len(instruction) <= 300
            and instruction.isprintable() and '<|' not in instruction), 'candidate_gpu_instruction_invalid', 422)


def narration_preflight(state, narration):
    """Check all prospective takes without preparing units or contacting a worker."""
    if not state or state.get('model') != gpu_speech.MODEL or not narration:
        return None
    previous = {u['segment_id']: u for u in state.get('units', ())}
    segments = []
    for row in narration['segments']:
        key = row['segment_id']
        # As in prepare(), carry over only the existing role and delivery.
        old = previous.get(key, {})
        unit = dict(narration=row.get('narration'), pronunciation=row.get('pronunciation', {}),
                    voice=old.get('voice', state['voice']), instruction=old.get('instruction', ''))
        length = error = None
        try:
            document = _input(state, unit)
            length = len(document['spoken_text'])
            _check_gpu_input(document)
        except ServiceError as exc:
            error = exc.code
        warning = 'candidate_gpu_text_long' if not error and length > GPU_TEXT_WARNING else None
        segments.append(dict(segment_id=key, spoken_length=length, error=error, warning=warning))
    return dict(model=state['model'], **_text_limits(state['model']), segments=segments,
                status='blocked' if any(s['error'] for s in segments) else 'ready')


def writing_guidance(state):
    if not state:
        return ''
    if state.get('model') != gpu_speech.MODEL:
        return NARRATION_GUIDANCE
    return NARRATION_GUIDANCE + '\n' + GPU_INPUT_LIMITS


def select_gpu_for_revision(state, request, narration):
    """Move a never-recorded draft to GPU only on an explicit length repair."""
    require(state['status'] == 'ready' and not state['calls'] and state['units']
            and all(u['status'] == 'pending' and not u.get('grant_id') for u in state['units'])
            and state['model'] != gpu_speech.MODEL and request.get('model') == gpu_speech.MODEL,
            'candidate_revision_unavailable')
    provider = next((p for p in _providers(state) if p['model'] == gpu_speech.MODEL), None)
    require(provider, 'candidate_speech_unavailable', 409)
    require(request.get('voice') in provider['voices'], 'candidate_voice_unavailable', 422)
    selected = dict(provider, voice=request['voice'], speed=1.0, units=[])
    check = narration_preflight(selected, narration)
    require(check and check['status'] == 'blocked', 'candidate_revision_unavailable')
    state.setdefault('base_provider', {k: state[k] for k in ('model', 'voice', 'voices')})
    state.update(selected)
    return check


def revision_notes(notes, check, segment_id=None):
    """Only enrich a newly requested edit. Frozen retries must keep their original bytes."""
    if not check:
        return notes
    problems = []
    for i, row in enumerate(check['segments'], 1):
        if row['error'] and (segment_id is None or row['segment_id'] == segment_id):
            label = (str(row['spoken_length']) + '字' if row['error'] == 'candidate_gpu_text_too_long'
                     else '非法输入')
            problems.append(f'第{i}段{label}')
    if not problems:
        return notes
    guidance = GPU_INPUT_LIMITS + '原稿预检未通过（按原稿顺序）：' + '、'.join(problems) + '。请按本次修改范围修正，保持其余段落。'
    if len(notes) < 12:
        return [*notes, guidance]
    # Keep every user note, even if all twelve note slots have been used.
    for index, note in enumerate(notes):
        if len(note) + len(guidance) + 1 <= 600:
            return [*notes[:index], note + '\n' + guidance, *notes[index + 1:]]
    require(False, 'joint_plan_creative_step_feedback_invalid', 422)


def _fresh(unit):
    result = dict({key:unit[key] for key in ('segment_id','narration','pronunciation','estimated_seconds',
                                           'recording_hint','voice','instruction') if key in unit},
                recording_unit_id=str(uuid4()), status='pending', attempts=0)
    prior = narration_review.previous_take(unit)
    if prior:
        result['prior_measurement'] = prior
    return result


def _take_metrics(source):
    return {k: deepcopy(source[k]) for k in ('acoustics', 'mix_gain_db', 'measurement_warning',
            'source_audio_sha256') if k in source}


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
                    **_take_metrics(old),
                    recording_version=old['recording_version'], duration_seconds=old['duration_seconds'],
                    audio_url=old['audio_url'], audio_sha256=old['audio_sha256'],
                    alignment_sha256=old['alignment_sha256'])]
                if 'narration_skill' in state and 'narration_review' in old:
                    target['reuse_options'][0]['prior_measurement'] = narration_review.previous_take(old)
                del pending[old['segment_id']]


def reuse_visual_timeline(db, op, source, *, confirmed_holds=None):
    """Bind the exact verified takes to a new visual candidate, never the newest matching voice."""
    state = op['staged']['recording_first']
    state.pop('timeline_sha256')
    state.update(calls=0, sample_calls=0, alignment_calls=0, alignment_seconds=0, samples=[])
    prepare(op)
    for target, old in zip(state['units'], source['recording_first']['units'], strict=True):
        require(target['segment_id'] == old['segment_id'], 'candidate_timeline_changed')
        # The parent proof and grant were verified before entry. Issue a direct
        # grant to its original WAV even if the parent itself was a replan.
        uid = old.get('source_unit_id', old['recording_unit_id'])
        option = {k: old[k] for k in ('recording_version', 'duration_seconds', 'audio_url',
                                     'audio_sha256', 'alignment_sha256')}
        option.update(_take_metrics(old))
        if 'narration_review' in old:
            option['prior_measurement'] = narration_review.previous_take(old)
        target['reuse_options'] = [dict(option, source_unit_id=uid)]
        grant_reuse(db, op, target, uid)
    confirm(db, op, holds=confirmed_holds)
    if confirmed_holds is None:
        require(op['staged']['recording_timeline'] == source['recording_timeline'], 'candidate_timeline_changed')
    op['staged']['independent'].pop('awaiting_step', None)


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
        if old:
            entry.update({key:old[key] for key in ('voice','instruction') if key in old})
        elif state['model'] == gpu_speech.MODEL and state.get('narration_style'):
            entry['instruction'] = continuity.STYLES[state['narration_style']]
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
    if any(u['status'] in ('pending', 'recording', 'waiting_gpu', 'aligning', 'waiting_alignment') for u in units):
        return
    if any(u['status']=='failed' for u in units):
        state['status']='failed'
    elif any(u['status']=='manual_required' for u in units):
        state['status']='alignment_required'
    else:
        continuity.review_voices(state)
        state['holds'] = continuity.pauses(units)
        clock = production_timeline.build(continuity.clock_rows(units, state['holds']))
        _duration(staged, clock)


def _duration(staged, clock):
    state = staged['recording_first']
    for unit, segment in zip(state['units'], clock['segments'], strict=True):
        unit['pause_after_seconds'] = segment['trailing_seconds']
        unit['pause_before_seconds'] = segment['leading_seconds']
    state['total_seconds'] = clock['total_seconds']
    low,high=staged['binding'].get('duration_range_seconds', (0, MAX_SECONDS))
    policy=state['duration_policy']
    maximum = min(policy['seconds'], MAX_SECONDS) if policy and policy['mode'] == 'maximum' else MAX_SECONDS
    reference = staged['binding'].get('duration_range_mode', 'hard') == 'reference'
    upper = min(high, MAX_SECONDS)
    actual = clock['total_seconds']
    limit = min(maximum, MAX_SECONDS if reference else upper)
    hard = not reference or actual > limit
    if not reference:
        upper = limit
    elif actual > limit:
        low, upper = 0, limit
    within = low <= actual <= upper
    state['duration_check']=dict(mode='hard' if hard else 'reference',
        range_seconds=[low, upper], actual_seconds=actual, within=within,
        deviation_seconds=max(low-actual, actual-upper, 0.0))
    if policy and policy['mode'] == 'target':
        state['duration_check'].update(target_seconds=policy['seconds'],
            target_warning=actual > policy['seconds'] + continuity.TARGET_GRACE_SECONDS)
    state['status']='awaiting_confirmation' if actual <= limit and (reference or within) else 'duration_exceeded'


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


def _normalize_production_holds(state, holds):
    holds = [] if holds is None else holds
    require(type(holds) is list and len(holds) <= 96,
        'candidate_recording_holds_invalid', 422)
    unit_ids = {unit['segment_id'] for unit in state['units']}
    by_segment = {}
    for hold in holds:
        require(type(hold) is dict and set(hold) == {'segment_id', 'event_id', 'position', 'seconds'}
            and type(hold['segment_id']) is str and hold['segment_id'] in unit_ids
            and type(hold['event_id']) is str and 0 < len(hold['event_id']) <= 100
            and hold['position'] in {'before', 'after'}
            and type(hold['seconds']) in (int, float) and 0 <= hold['seconds'] <= 60,
            'candidate_recording_holds_invalid', 422)
        by_segment.setdefault(hold['segment_id'], []).append(dict(event_id=hold['event_id'],
            position=hold['position'], seconds=hold['seconds']))
    normalized = []
    for unit in state['units']:
        rows = production_timeline.normalize_holds(dict(holds=by_segment.get(unit['segment_id'], [])))
        normalized.extend(dict(segment_id=unit['segment_id'], **row) for row in rows)
    return normalized


def _timeline(db, op, *, holds=None):
    state=op['staged']['recording_first']
    holds = _normalize_production_holds(state,
        state.get('holds', []) if holds is None else holds)
    by_segment = {}
    for hold in holds:
        by_segment.setdefault(hold['segment_id'], []).append(dict(
            event_id=hold['event_id'], position=hold['position'], seconds=hold['seconds']))
    segments, recordings, clock_segments = [], [], []
    for u in state['units']:
        row=_row(db,op,u)
        inp=json.loads(row['input'])
        info = _wav(row['wav'])
        doc=_evidence(row['wav'],inp,json.loads(row['alignment']), info=info)
        require(digest(doc)==u['alignment_sha256'] and u['duration_seconds']==doc['audio_seconds'])
        narration_review.verify(state, u, inp, row['wav'], info)
        canonical = production_timeline.normalize_holds(dict(
            holds=by_segment.get(u['segment_id'], [])))
        lead = sum(hold['seconds'] for hold in canonical if hold['position'] == 'before')
        tail = sum(hold['seconds'] for hold in canonical if hold['position'] == 'after')
        segments.append(dict(segment_id=u['segment_id'], recording_sha256=u['audio_sha256'],
            duration_seconds=u['duration_seconds'], anchors=_anchors(inp,doc),
            holds=deepcopy(canonical), leading_seconds=lead, trailing_seconds=tail))
        clock_segments.append(dict(segment_id=u['segment_id'], clock_source='recording',
            audio_sha256=u['audio_sha256'], audio_seconds=u['duration_seconds'],
            holds=deepcopy(canonical)))
        recordings.append(dict(segment_id=u['segment_id'],unit_id=u['recording_unit_id'],audio_input=inp,
            wav=row['wav'],alignment=doc,estimated_seconds=u['estimated_seconds'],
            leading_seconds=lead,trailing_seconds=tail,holds=deepcopy(canonical)))
    check = state.get('duration_check')
    policy = None
    if check:
        low, high = check['range_seconds']
        policy = (dict(mode=check['mode'], maximum_seconds=high) if low == 0
            else dict(mode=check['mode'], range_seconds=[low, high]))
    limit = state.get('duration_policy')
    if limit and limit['mode'] == 'maximum':
        policy = dict(policy or {'mode': 'hard'}, maximum_seconds=limit['seconds'])
    clock = production_timeline.build(clock_segments, policy=policy)
    for segment, clock_row in zip(segments, clock['segments'], strict=True):
        segment.update(start_frame=clock_row['start_frame'], end_frame=clock_row['end_frame'],
            frame_count=clock_row['frame_count'],
            rounding_remainder_seconds=clock_row['rounding_remainder_seconds'])
    return dict(narration_sha256=state['narration_sha256'], segments=segments,
                production_timeline=clock), recordings


def confirm(db,op, *, holds=None):
    state=op['staged']['recording_first']
    require(state['status']=='awaiting_confirmation' and all(u['status']=='aligned' for u in state['units']))
    holds = _normalize_production_holds(state,
        state.get('holds', []) if holds is None else holds)
    timeline,_=_timeline(db,op,holds=holds)
    _duration(op['staged'], timeline['production_timeline'])
    require(state['status']=='awaiting_confirmation', 'production_timeline_duration_exceeded', 422)
    state['holds'] = holds
    op['staged']['recording_timeline']=timeline
    for unit in state['units']:
        unit['status']='confirmed'
    document=dict(operation_id=op['id'],units=state['units'],timeline=timeline,
                  duration_policy=state['duration_policy'])
    checksum=digest(document)
    db.execute('INSERT INTO candidate_timelines VALUES(?,?,?,?,?)',
               (checksum,op['owner'],op['project_id'],op['id'],json.dumps(document)))
    state.update(status='confirmed',timeline_sha256=checksum)


def preview(db, op, checksum):
    state = op.get('staged', {}).get('recording_first')
    require(state and state['status'] in ('awaiting_confirmation', 'confirmed')
            and digest(state) == checksum, 'candidate_recording_conflict')
    clock = _preview_clock(state)
    return continuity.preview_pcm(clock, (_row(db, op, u)['wav'] for u in state['units']))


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


def _configure_batch(state, request, provider):
    # Validate every effective line before the first queue write. A change to one
    # role must not invalidate other takes, their alignment, or their grants.
    model = provider['model']
    same = model == state['model']
    voice = request.get('voice', state['voice'] if same else provider['voice'])
    speed = request.get('speed', state['speed'] if same else 1.0)
    overrides = request.get('segment_voices', {})
    instructions = request.get('segment_instructions', {})
    ids = {u['segment_id'] for u in state['units']}
    gpu = model == gpu_speech.MODEL
    style = request.get('narration_style')
    if gpu and style is None and not instructions and not any(
            u.get('instruction') or u.get('recording_version') for u in state['units']):
        style = state.get('narration_style', 'conversational')
    require(style is None or gpu and style in continuity.STYLES and not instructions,
            'candidate_gpu_settings_invalid', 422)
    require(voice in provider['voices'], 'candidate_voice_unavailable', 422)
    require((not gpu or speed == 1.0) and (gpu or not (overrides or instructions))
            and set(overrides) | set(instructions) <= ids, 'candidate_gpu_settings_invalid', 422)
    target = dict(provider, voice=voice, speed=speed)
    revised = []
    delivery = {}
    changed = False
    for unit in state['units']:
        draft = _fresh(unit)
        draft.pop('voice', None)
        draft.pop('instruction', None)
        if gpu:
            key = unit['segment_id']
            prior = unit.get('voice', voice) if same and 'segment_voices' not in request and 'voice' not in request else voice
            note = unit.get('instruction', '') if same and 'segment_instructions' not in request else ''
            draft.update(voice=overrides.get(key, prior),
                         instruction=continuity.STYLES[style] if style else instructions.get(key, note))
            require(draft['voice'] in provider['voices'], 'candidate_voice_unavailable', 422)
            if 'segment_instructions' in request:
                # Older clients can still describe a role explicitly. Do not allow
                # the same speaker to drift between different delivery prompts.
                require(delivery.setdefault(draft['voice'], draft['instruction']) == draft['instruction'],
                        'candidate_gpu_settings_invalid', 422)
        document = _input(target, draft)
        _check_gpu_input(document)
        if document != _input(state, unit):
            revised.append(draft)
            changed = True
        else:
            revised.append(unit)
    require(changed or state['status']=='ready', 'candidate_recording_unchanged')
    if not same and 'base_provider' not in state:
        state['base_provider'] = {key:state[key] for key in ('model','voices','voice')}
    if style:
        state['narration_style'] = style
    elif not gpu or 'segment_instructions' in request:
        state.pop('narration_style', None)
    state.update(target, units=revised)


def request_action(db, op, request):
    staged = op['staged']
    state = staged['recording_first']
    action = request['action']
    fields = {'reuse': {'recording_unit_id','source_unit_id'}, 'sample': {'model', 'voices','narration_style'},
              'start': {'model','voice','speed','segment_voices','segment_instructions','narration_style'},
              'retry_alignment': {'recording_unit_id'},
              'import_alignment': {'recording_unit_id', 'alignment'}, 'rerecord': {'recording_unit_id'},
              'confirm_timeline': {'holds'}}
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
        confirm(db,op, holds=request.get('holds'))
        return
    if action in ('start', 'sample'):
        model = request.get('model',state['model'])
        provider = next((p for p in _providers(state) if p['model'] == model), None)
        require(provider, 'candidate_speech_unavailable', 503)
    if action == 'sample':
        voices = request.get('voices', [])
        require(2 <= len(voices) <= 3 and len(set(voices))==len(voices)
                and all(v in provider['voices'] for v in voices), 'candidate_sample_voices_invalid',422)
        require(state['sample_calls'] + len(voices) <= 6 and state['calls'] + len(voices) <= 54,
                'candidate_speech_budget_exhausted')
        text = re.split(r'(?<=[。！？!?])', units[0]['narration'])[0][:80]
        speed = state['speed'] if state['model']==model else 1.0
        samples = [dict(model=model, voice=v, speed=speed, narration=text, status='pending',
                        recording_unit_id=str(uuid4())) for v in voices]
        if model == gpu_speech.MODEL:
            style = request.get('narration_style', state.get('narration_style', 'conversational'))
            require(style in continuity.STYLES, 'candidate_gpu_settings_invalid', 422)
            for item in samples:
                item['instruction'] = continuity.STYLES[style]
        _check_gpu_input(_input(state, samples[0]))
        db.execute("DELETE FROM candidate_recordings WHERE operation_id=? AND kind='sample'",(op['id'],))
        state['samples'] = samples
        state['after_sample'] = state['status']
    elif action == 'start':
        require(state['status'] in ('ready','duration_exceeded','awaiting_confirmation','failed','alignment_required'))
        require(all(u['recording_hint']['unit_plan']=='single' for u in units), 'candidate_needs_segmentation')
        _configure_batch(state, request, provider)
    elif action == 'rerecord':
        require(selected is not None and selected['status']!='pending')
        replacement = _fresh(selected)
        if state['model'] == gpu_speech.MODEL:
            # Only a new user-requested take changes the sampling seed. Queue
            # retries and polls retain both the request ID and this frozen value.
            replacement['synthesis_seed'] = selected.get('synthesis_seed', 42) + 1
        units[units.index(selected)] = replacement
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
        active=('recording','aligning','pending','waiting_alignment','waiting_gpu')
        unit=next((u for u in batch if u['status'] in active),None)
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
        gpu = not align and inp['settings']['model'] == gpu_speech.MODEL
        polling = unit['status'] == 'waiting_gpu'
        if align:
            wav=_row(db,op,unit)['wav']
            unit['attempts']+=1
            state['alignment_calls']+=1
            state['alignment_seconds']+=unit['duration_seconds']
        else:
            usage=db.execute('SELECT coalesce(sum(length(wav)),0) FROM candidate_recordings WHERE project_id=?',
                             (op['project_id'],)).fetchone()[0]
            if not polling and usage>=MAX_PROJECT_AUDIO_BYTES:
                unit.update(status='failed',error='candidate_storage_budget_exhausted')
                plans._write_op(db,op)
                return
            if not polling:
                state['calls']+=1
                state['sample_calls']+=int(sample)
        if not polling:
            unit.update(status='aligning' if align else 'recording', claim=str(uuid4()),started_at=time.time())
            if gpu:
                # Persist identity and pause only the GPU wait. Queue restarts
                # or a lost POST response must not spend a second speech call.
                op['gpu_wait_seconds'] = max(0, op['deadline_at'] - unit['started_at'])
                unit.update(status='waiting_gpu', gpu_request_id='video:' + unit['recording_unit_id'])
            plans._write_op(db,op)
        claim=unit['claim']
    error=None
    reply=None
    try:
        if align:
            require(plans.recording_aligner is not None,'candidate_aligner_unavailable',503)
            document=_evidence(wav,inp,plans.recording_aligner(wav,deepcopy(inp)))
        else:
            if gpu:
                reply = gpu_speech.exchange(request_id=unit['gpu_request_id'], job_id=unit.get('gpu_job_id'),
                    text=inp['spoken_text'], speaker=inp['settings']['voice'], instruction=inp['settings']['instruction'],
                    seed=unit.get('synthesis_seed', 42))
                require(reply['state'] != 'failed', 'candidate_gpu_failed')
                wav = reply['data'] if reply['state'] == 'completed' else None
            else:
                speech=plans.recording_speech
                require(speech and speech.settings.model==inp['settings']['model'],'candidate_speech_unavailable',503)
                result=speech.synthesize(inp['spoken_text'],voice=inp['settings']['voice'],speed=inp['settings']['speed'])
                wav=result.data
            if wav is not None:
                info=_wav(wav)
                require(sample or 1 <= info.duration_seconds <= 60,'candidate_duration_unsupported')
                version = str(uuid4())
                review = None
                if not sample:
                    seconds = op['gpu_wait_seconds'] if gpu else op['deadline_at'] - time.time()
                    wav, metrics = continuity.master_take(wav, info.duration_seconds, seconds - 1)
                    info = _wav(wav)
                if not sample and 'narration_skill' in state:
                    seconds = op['gpu_wait_seconds'] if gpu else op['deadline_at'] - time.time()
                    review = narration_review.screen(state, dict(unit, recording_version=version),
                        inp, wav, info, timeout=seconds - 1)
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
                or unit['status'] not in ('recording','aligning','waiting_gpu')):
            return
        project=plans.store._project(db,op['owner'],op['project_id'])
        if (plans._binding(project)!=op['input_binding_sha256'] or not gpu and time.time()>=op['deadline_at']):
            op.update(status='failed',error='joint_plan_stale')
            plans._write_op(db,op)
            return
        if gpu:
            prior = unit.get('gpu_state'), unit.get('gpu_job_id')
            if reply:
                unit.update(gpu_state=reply['state'], gpu_job_id=reply['job_id'])
            if error == 'gpu_queue_unavailable':
                unit['gpu_state']='offline'
            if error == 'gpu_queue_unavailable' or (not error and reply['state'] in ('queued','running')):
                if prior != (unit['gpu_state'], unit.get('gpu_job_id')):
                    plans._write_op(db,op)
                return
            op['deadline_at'] = time.time() + op.pop('gpu_wait_seconds')
            if error:
                unit['gpu_state']='failed'
            if reply and reply.get('error'):
                unit['gpu_error']=reply['error']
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
                unit.update(metrics)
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
