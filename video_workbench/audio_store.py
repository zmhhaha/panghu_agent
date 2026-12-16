"""Owner-scoped, immutable narration candidates and durable one-attempt work.

Audio has its own tables and approval pointer: visual operations and adoptions
do not implicitly modify speech. Byte payloads live in the existing SQLite
volume, so candidates cannot select or traverse filesystem paths.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import re
import time
from uuid import uuid4
import wave

from agent_service.contracts import ServiceError, digest
from .speech import inspect_wav
from . import gpu_speech

AUDIO_ACTIVE = {'queued', 'running', 'cancelling'}
MAX_PROJECT_AUDIO_BYTES = 512 * 1024 * 1024
MAX_SCENE_AUDIO_VERSIONS = 64


def _id():
    return str(uuid4())


def _text(value, maximum):
    return (type(value) is str and 1 <= len(value) <= maximum and value.strip()
            and not any((ord(c) < 32 and c not in '\t\n\r') or ord(c) == 127
                        or 0xD800 <= ord(c) <= 0xDFFF for c in value))


def speech_options(speed=1.0, pronunciation=None):
    if type(speed) not in {int, float} or not math.isfinite(speed) or not 0.5 <= speed <= 2.0:
        raise ServiceError('speech_invalid_input', 422)
    pronunciation = {} if pronunciation is None else pronunciation
    if (type(pronunciation) is not dict or len(pronunciation) > 32
            or any(not _text(k, 80) or not _text(v, 200) for k, v in pronunciation.items())):
        raise ServiceError('speech_invalid_input', 422)
    return dict(speed=float(speed), pronunciation=dict(pronunciation))


def narration_document(scene, provider):
    # An adopted GPU take owns its voice and delivery at scene granularity.
    # Reading or freezing it must never rebind it to the default TTS model.
    scene_settings = scene.get('speech_settings', {})
    if scene_settings.get('model') == gpu_speech.MODEL:
        provider = dict(model=gpu_speech.MODEL, voice=scene_settings['voice'],
                        instruction=scene_settings.get('instruction',''))
    settings = dict(provider, **speech_options(**{
        k: scene.get('speech_settings', {}).get(k, default)
        for k, default in [('speed', 1.0), ('pronunciation', {})]
    }))
    narration = scene['narration']
    if not _text(narration, 10000):
        raise ServiceError('speech_invalid_input', 422)
    # A single longest-match substitution avoids replacements cascading into
    # each other. Both the original narration and explicit rules are bound.
    rules = settings['pronunciation']
    spoken = re.sub('|'.join(re.escape(k) for k in sorted(rules, key=len, reverse=True)),
                    lambda match: rules[match.group()], narration) if rules else narration
    return dict(narration=narration, spoken_text=spoken, settings=settings)


def narration_binding(document):
    return digest(dict(narration=document['narration'], settings=document['settings']))


def narration_alignment_beats(project, scene_id, audio_input):
    adaptation = (project.get('joint_plan') or {}).get('scene_adaptation') or {}
    if ('storyboard_shots' in adaptation
            and any(row['project_scene_id'] == scene_id for row in adaptation['scenes'])):
        from .staged_narration_cues import staged_recording_alignment_beats

        return staged_recording_alignment_beats(audio_input)
    from .motion import make_beats

    return make_beats(audio_input['narration'], audio_input['spoken_text'])


def _wav(data):
    info = inspect_wav(data)
    with wave.open(io.BytesIO(data), 'rb') as stream:
        frames = stream.readframes(stream.getnframes())
    # Unsigned 8-bit PCM silence is 128; wider PCM silence is all zero.
    silent = not any(value != 128 for value in frames) if info.sample_width == 1 else not any(frames)
    if silent:
        raise ServiceError('speech_invalid_audio', 502)
    return info


class AudioStoreMixin:
    def _init_audio_schema(self, db):
        self.speech_provider = dict(model='kokoro-rk3588', voice='zm_yunjian')
        self.speech_voices = frozenset({'zm_yunjian'})
        db.executescript('''
            CREATE TABLE IF NOT EXISTS audio_versions (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                scene_id TEXT NOT NULL, operation_id TEXT NOT NULL UNIQUE,
                document TEXT NOT NULL, data BLOB NOT NULL);
            CREATE INDEX IF NOT EXISTS audio_versions_scene ON audio_versions(project_id, scene_id);
            CREATE TABLE IF NOT EXISTS audio_operations (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                scene_id TEXT NOT NULL, idem TEXT NOT NULL, request_hash TEXT NOT NULL,
                document TEXT NOT NULL, UNIQUE(owner, idem));
            CREATE TABLE IF NOT EXISTS audio_word_alignments (
                audio_version_id TEXT PRIMARY KEY REFERENCES audio_versions(id),
                project_id TEXT NOT NULL, scene_id TEXT NOT NULL,
                document TEXT NOT NULL, document_sha256 TEXT NOT NULL);
        ''')

        from .narration_review import init_review_schema
        init_review_schema(db)

    def configure_speech_provider(self, model, voice, voices=None):
        if (not _text(model, 200) or not _text(voice, 200)
                or any(ord(c) < 32 for c in model + voice)):
            raise ValueError('An explicit speech model and voice are required')
        self.speech_provider = dict(model=model, voice=voice)
        self.speech_voices = frozenset([voice] if voices is None else voices)

    def _project_speech_provider(self, project):
        # Keep the binding shape of already generated legacy narration.
        voice = project.get('speech_settings', {}).get('voice', self.speech_provider['voice'])
        return dict(self.speech_provider, voice=voice)

    def save_project_speech_settings(self, owner, project_id, request):
        with self.transaction() as db:
            project = self._project(db, owner, project_id)
            self._revision(project, request['expected_revision'])
            voice = request.get('voice')
            if not _text(voice, 200) or voice not in self.speech_voices:
                raise ServiceError('speech_voice_unavailable', 422)
            if self._project_speech_provider(project)['voice'] != voice:
                project['speech_settings'] = dict(voice=voice)
                self._save(db, project)
        return self.project(owner, project_id)

    @staticmethod
    def _audio_public(op):
        return {key: op.get(key) for key in
                ('id', 'kind', 'status', 'error', 'candidate_id', 'created_at', 'upstream_stop_confirmed')}

    @staticmethod
    def _audio_scene_project(db, owner, scene_id):
        for row in db.execute('SELECT p.document FROM projects p LEFT JOIN project_lifecycle l '
                'ON l.project_id=p.id WHERE p.owner=? AND l.deleted_at IS NULL', (owner,)):
            project = json.loads(row[0])
            if any(scene['id'] == scene_id for scene in project['scenes']):
                return project['id']
        raise ServiceError('not_found', 404)

    def _attach_audio(self, db, project):
        provider = self._project_speech_provider(project)
        project['speech_settings'] = dict(voice=provider['voice'])
        operations = [json.loads(row[0]) for row in db.execute(
            'SELECT document FROM audio_operations WHERE project_id=? ORDER BY rowid', (project['id'],))]
        silent = (project.get('joint_plan') or {}).get('silent_handoff') is not None
        for scene in project['scenes']:
            if silent and scene['narration'] == '':
                binding = None
            else:
                document = narration_document(scene, provider)
                binding = narration_binding(document)
                scene['speech_settings'] = document['settings']
            scene['audio_input_sha256'] = binding
            scene.setdefault('head_audio_version_id', None)
            scene['audio_versions'] = [dict(json.loads(row[0])) for row in db.execute(
                'SELECT document FROM audio_versions WHERE project_id=? AND scene_id=? ORDER BY rowid',
                (project['id'], scene['id']))]
            for candidate in scene['audio_versions']:
                candidate['stale'] = candidate['input_sha256'] != binding
            adopted = next((v for v in scene['audio_versions'] if v['id'] == scene['head_audio_version_id']), None)
            scene['audio_stale'] = bool(scene['head_audio_version_id'] and (adopted is None or adopted['stale']))
            scene['audio_operation'] = next((self._audio_public(op) for op in reversed(operations)
                                             if op['scene_id'] == scene['id']), None)
            captions = scene.get('captions')
            if isinstance(captions, dict):
                captions['stale'] = (adopted is None or scene['audio_stale']
                    or captions.get('audio_version_id') != adopted['id']
                    or captions.get('audio_sha256') != adopted['sha256'])
        return project

    def save_speech_settings(self, owner, scene_id, request):
        options = speech_options(request.get('speed', 1.0), request.get('pronunciation', {}))
        project_id = self.scene_project(owner, scene_id)
        with self.transaction() as db:
            project = self._project(db, owner, project_id)
            self._revision(project, request['expected_revision'])
            scene = self._scene(project, scene_id)
            prior = scene.get('speech_settings', {})
            if prior.get('model') == gpu_speech.MODEL:
                options.update({key:prior[key] for key in ('model','voice','instruction')})
            scene['speech_settings'] = options
            self._save(db, project)
        return self.project(owner, project_id)

    @staticmethod
    def _audio_replay(db, owner, idem, fingerprint):
        if type(idem) is not str or not re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem):
            raise ServiceError('idempotency_key_required', 422)
        row = db.execute('SELECT request_hash,document FROM audio_operations WHERE owner=? AND idem=?',
                         (owner, idem)).fetchone()
        if row and row[0] != fingerprint:
            raise ServiceError('idempotency_conflict', 409)
        return json.loads(row[1]) if row else None

    def start_audio(self, owner, scene_id, request, idem, *, timeout=1800, provider_speed=None, repair=None):
        binding = dict(kind='speech', scene_id=scene_id, request=request)
        if provider_speed is not None:
            provider_speed = speech_options(speed=provider_speed)['speed']
            binding['provider_speed'] = provider_speed
        if repair is not None:
            binding['repair'] = repair
        fingerprint = digest(binding)
        with self.transaction() as db:
            previous = self._audio_replay(db, owner, idem, fingerprint)
            if previous:
                return self._audio_public(previous)
            project_id = self._audio_scene_project(db, owner, scene_id)
            project = self._project(db, owner, project_id)
            self._revision(project, request['expected_revision'])
            for row in db.execute('SELECT document FROM audio_operations WHERE project_id=? AND scene_id=?',
                                  (project_id, scene_id)):
                if json.loads(row[0])['status'] in AUDIO_ACTIVE:
                    raise ServiceError('audio_operation_in_progress', 409)
            document = narration_document(self._scene(project, scene_id), self._project_speech_provider(project))
            if (document['settings']['model'] != self.speech_provider['model']
                    or document['settings']['voice'] not in self.speech_voices):
                raise ServiceError('speech_voice_unavailable', 422)
            if len(document['spoken_text']) > 2000 or len(document['spoken_text'].encode()) > 16 * 1024:
                raise ServiceError('audio_narration_too_long', 422)
            now = time.time()
            settings = document['settings']
            effective_speed = settings['speed'] if provider_speed is None else provider_speed
            repair_input = None
            synthesis_text = document['spoken_text']
            if repair is not None:
                from .narration_review import repair_input as prepare_repair

                repair_input = prepare_repair(db, project, scene_id, document, repair)
                synthesis_text = repair_input['text']
            provider_hash = digest(dict(model=settings['model'], input=synthesis_text,
                voice=settings['voice'], speed=effective_speed, response_format='wav'))
            op = dict(id=_id(), owner=owner, project_id=project_id, scene_id=scene_id, kind='speech',
                status='queued', error=None, created_at=now, deadline_at=now + timeout,
                submit_attempted=False, cancel_requested=False, candidate_id=None,
                upstream_stop_confirmed=None, input_sha256=narration_binding(document),
                provider_input_sha256=provider_hash, input=document)
            if provider_speed is not None:
                op['provider_speed'] = provider_speed
            if repair_input is not None:
                op['repair'] = repair_input
            db.execute('INSERT INTO audio_operations VALUES (?, ?, ?, ?, ?, ?, ?)',
                       (op['id'], owner, project_id, scene_id, idem, fingerprint, json.dumps(op)))
            self._save(db, project)
        return self._audio_public(op)

    def _insert_audio(self, db, project, scene_id, op, data, info, *, origin, source_name):
        count = db.execute('SELECT count(*) FROM audio_versions WHERE project_id=? AND scene_id=?',
                           (project['id'], scene_id)).fetchone()[0]
        total = db.execute('SELECT coalesce(sum(length(data)),0) FROM audio_versions WHERE project_id=?',
                           (project['id'],)).fetchone()[0]
        if count >= MAX_SCENE_AUDIO_VERSIONS or total + len(data) > MAX_PROJECT_AUDIO_BYTES:
            raise ServiceError('audio_storage_limit', 409)
        version_id = _id()
        metadata = dict(id=version_id, number=count + 1, origin=origin, source=origin,
            type='audio/wav', model=op['input']['settings']['model'], voice=op['input']['settings']['voice'],
            speed=op['input']['settings']['speed'],
            source_name=source_name, operation_id=op['id'], created_at=time.time(),
            input_sha256=op['input_sha256'], narration_sha256=hashlib.sha256(op['input']['narration'].encode()).hexdigest(),
            narration=op['input']['narration'], settings=op['input']['settings'],
            sha256=hashlib.sha256(data).hexdigest(), audio_bytes=len(data), **vars(info))
        if 'provider_speed' in op:
            metadata['provider_speed'] = op['provider_speed']
        if 'repair' in op:
            metadata['revoiced_sentence'] = op['repair']['text']
            metadata['revoice_source_id'] = op['repair']['audio_version_id']
        db.execute('INSERT INTO audio_versions VALUES (?, ?, ?, ?, ?, ?)',
                   (version_id, project['id'], scene_id, op['id'], json.dumps(metadata), data))
        return version_id

    def upload_audio(self, owner, scene_id, request, idem, data, source_name='upload.wav'):
        if (not _text(source_name, 200) or any(c in source_name for c in '/\\')
                or any(ord(c) < 32 for c in source_name)):
            raise ServiceError('audio_invalid_filename', 422)
        # Validate before beginning a write transaction or allocating a BLOB.
        try:
            info = _wav(data)
        except ServiceError as exc:
            # This input came from the user, not an upstream TTS provider.
            raise ServiceError(exc.code, 422) from None
        fingerprint = digest(dict(kind='audio_upload', scene_id=scene_id, request=request,
                                  data_sha256=hashlib.sha256(data).hexdigest(), source_name=source_name))
        with self.transaction() as db:
            previous = self._audio_replay(db, owner, idem, fingerprint)
            if previous:
                project_id = previous['project_id']
            else:
                project_id = self._audio_scene_project(db, owner, scene_id)
                project = self._project(db, owner, project_id)
                self._revision(project, request['expected_revision'])
                document = narration_document(self._scene(project, scene_id), self._project_speech_provider(project))
                # A replacement recording binds to original text and settings;
                # it does not need a potentially expanded synthesis string.
                document.pop('spoken_text', None)
                op = dict(id=_id(), owner=owner, project_id=project_id, scene_id=scene_id, kind='audio_upload',
                    status='completed', error=None, created_at=time.time(), candidate_id=None,
                    submit_attempted=False, cancel_requested=False, upstream_stop_confirmed=True,
                    input_sha256=narration_binding(document), input=document)
                op['candidate_id'] = self._insert_audio(db, project, scene_id, op, data, info,
                                                      origin='upload', source_name=source_name)
                db.execute('INSERT INTO audio_operations VALUES (?, ?, ?, ?, ?, ?, ?)',
                           (op['id'], owner, project_id, scene_id, idem, fingerprint, json.dumps(op)))
                self._save(db, project)
        return self.project(owner, project_id)

    def _owned_audio_version(self, db, owner, version_id):
        row = db.execute('SELECT a.document,a.data,a.project_id,a.scene_id FROM audio_versions a '
                         'JOIN projects p ON a.project_id=p.id WHERE a.id=? AND p.owner=?',
                         (version_id, owner)).fetchone()
        if row is None:
            raise ServiceError('not_found', 404)
        project = self._project(db, owner, row['project_id'])
        metadata = json.loads(row['document'])
        return project, dict(metadata, data=bytes(row['data']), project_id=row['project_id'], scene_id=row['scene_id'])

    def audio_version(self, owner, version_id):
        with self.transaction() as db:
            _, audio = self._owned_audio_version(db, owner, version_id)
            return audio

    def _alignment_beats(self, db, project, scene, audio, *, checked=None):
        from .motion_snapshot import _audio

        if scene is None:
            raise ServiceError('word_alignment_stale', 409)
        current = narration_document(scene, self._project_speech_provider(project))
        if (audio['input_sha256'] != narration_binding(current)
                or audio['narration'] != current['narration']):
            raise ServiceError('word_alignment_stale', 409)
        if audio.get('origin') == 'tts':
            row = db.execute('SELECT document FROM audio_operations WHERE id=? AND project_id=? AND scene_id=?',
                             (audio['operation_id'], project['id'], scene['id'])).fetchone()
            operation = json.loads(row['document']) if row is not None else {}
            if (operation.get('candidate_id') != audio['id'] or operation.get('status') != 'completed'
                    or operation.get('input') != current):
                raise ServiceError('word_alignment_stale', 409)
        checked = _audio(audio, include_data=False) if checked is None else checked
        if checked['spoken_text'] != current['spoken_text']:
            raise ServiceError('word_alignment_stale', 409)
        return narration_alignment_beats(project, scene['id'], current), checked

    @staticmethod
    def _validated_alignment(document, beats, checked):
        from .word_alignment import validate_word_alignment

        validated = validate_word_alignment(document, beats)
        if (validated['audio_sha256'] != checked['sha256']
                or validated['audio_seconds'] != checked['duration_seconds']):
            raise ServiceError('word_alignment_audio_mismatch', 409)
        return validated

    @staticmethod
    def _alignment_record(db, project, scene_id, audio, *, include_document=True):
        columns = 'document,document_sha256' if include_document else 'document_sha256'
        return db.execute(f'SELECT {columns} FROM audio_word_alignments '
                          'WHERE audio_version_id=? AND project_id=? AND scene_id=?',
                          (audio['id'], project['id'], scene_id)).fetchone()

    def _stored_alignment(self, record, beats, checked):
        try:
            document = json.loads(record['document'])
            if digest(document) == record['document_sha256']:
                return self._validated_alignment(document, beats, checked)
        except (ServiceError, ValueError, TypeError, KeyError, RecursionError):
            return None

    def _recording_word_alignment(self, db, project, scene, audio, *, checked=None, record=None):
        record = self._alignment_record(db, project, scene['id'], audio) if record is None else record
        if record is None:
            return None
        try:
            beats, checked = self._alignment_beats(db, project, scene, audio, checked=checked)
        except (ServiceError, ValueError, TypeError, KeyError, RecursionError):
            return None
        alignment = self._stored_alignment(record, beats, checked)
        if alignment is not None:
            return dict(audio_version_id=audio['id'], audio_sha256=checked['sha256'],
                        beats=beats, alignment=alignment)

    @staticmethod
    def _alignment_view(audio, status, beats=None, alignment=None):
        return dict(status=status, audio_version_id=audio['id'], audio_sha256=audio['sha256'],
                    project_id=audio['project_id'], scene_id=audio['scene_id'], beats=beats, alignment=alignment)

    def audio_word_alignment(self, owner, version_id):
        with self.transaction() as db:
            project, audio = self._owned_audio_version(db, owner, version_id)
            scene_id = audio['scene_id']
            scene = next((item for item in project['scenes'] if item['id'] == scene_id), None)
            try:
                beats, checked = self._alignment_beats(db, project, scene, audio)
            except (ServiceError, ValueError, TypeError, KeyError, RecursionError):
                return self._alignment_view(audio, 'stale')
            record = self._alignment_record(db, project, scene_id, audio)
            if record is None:
                return self._alignment_view(audio, 'unavailable', beats=beats)
            alignment = self._stored_alignment(record, beats, checked)
            if alignment is None:
                return self._alignment_view(audio, 'stale')
            return self._alignment_view(audio, 'available', beats, alignment)

    def import_audio_word_alignment(self, owner, version_id, document):
        with self.transaction() as db:
            project, audio = self._owned_audio_version(db, owner, version_id)
            scene_id = audio['scene_id']
            scene = next((item for item in project['scenes'] if item['id'] == scene_id), None)
            beats, checked = self._alignment_beats(db, project, scene, audio)
            alignment = self._validated_alignment(document, beats, checked)
            checksum = digest(alignment)
            existing = self._alignment_record(db, project, scene_id, audio)
            if existing is None:
                db.execute('INSERT INTO audio_word_alignments VALUES (?,?,?,?,?)',
                           (version_id, project['id'], scene_id, json.dumps(alignment, ensure_ascii=False), checksum))
            elif existing['document_sha256'] != checksum:
                raise ServiceError('word_alignment_import_conflict', 409)
            return self._alignment_view(audio, 'available', beats, alignment)

    def adopt_audio(self, owner, scene_id, version_id, expected_head):
        project_id = self.scene_project(owner, scene_id)
        with self.transaction() as db:
            project = self._project(db, owner, project_id)
            scene = self._scene(project, scene_id)
            if scene.get('head_audio_version_id') != expected_head:
                raise ServiceError('audio_head_conflict', 409)
            row = db.execute('SELECT document FROM audio_versions WHERE id=? AND project_id=? AND scene_id=?',
                             (version_id, project_id, scene_id)).fetchone()
            if row is None:
                raise ServiceError('not_found', 404)
            metadata = json.loads(row[0])
            if metadata['input_sha256'] != narration_binding(narration_document(scene, self._project_speech_provider(project))):
                raise ServiceError('audio_stale', 409)
            scene['head_audio_version_id'] = version_id
            self._save(db, project)
        return self.project(owner, project_id)

    def audio_operation(self, operation_id, owner=None):
        with self.transaction() as db:
            row = db.execute('SELECT owner,document FROM audio_operations WHERE id=?', (operation_id,)).fetchone()
            if row is None or owner is not None and row['owner'] != owner:
                raise ServiceError('not_found', 404)
            op = json.loads(row['document'])
            if owner is not None:
                self._project(db, owner, op['project_id'])
            return op

    def active_audio_operations(self):
        with self.transaction() as db:
            return [op for row in db.execute('SELECT document FROM audio_operations ORDER BY rowid')
                    if (op := json.loads(row[0]))['status'] in AUDIO_ACTIVE]

    def recover_audio_operations(self):
        """A synchronous provider has no lookup API: never repeat an ambiguous POST."""
        with self.transaction() as db:
            for row in db.execute('SELECT id,document FROM audio_operations'):
                op = json.loads(row['document'])
                if op['status'] in AUDIO_ACTIVE and op['submit_attempted']:
                    op.update(status='cancelled' if op['cancel_requested'] else 'failed',
                        error='speech_upstream_stop_unconfirmed' if op['cancel_requested'] else 'speech_submission_uncertain',
                        upstream_stop_confirmed=False)
                    db.execute('UPDATE audio_operations SET document=? WHERE id=?', (json.dumps(op), op['id']))

    def claim_audio(self, operation_id):
        with self.transaction() as db:
            row = db.execute('SELECT document FROM audio_operations WHERE id=?', (operation_id,)).fetchone()
            if row is None:
                return None
            op = json.loads(row[0])
            if op['status'] not in AUDIO_ACTIVE or op['submit_attempted']:
                return None
            if op['cancel_requested'] or time.time() >= op['deadline_at']:
                op.update(status='cancelled' if op['cancel_requested'] else 'timed_out', error=None)
                claimed = None
            else:
                op.update(status='running', submit_attempted=True, upstream_stop_confirmed=False)
                claimed = op
            db.execute('UPDATE audio_operations SET document=? WHERE id=?', (json.dumps(op), operation_id))
            return claimed

    def finish_audio(self, operation_id, *, audio=None, error=None, interrupted=False,
                     submission_not_started=False, provider_rejection_sha256=None):
        # This is explicit control-flow evidence from before synthesize(), not
        # an inference from an exception code or an HTTP/transport failure.
        if type(submission_not_started) is not bool or submission_not_started and audio is not None:
            raise ValueError('No-submission evidence cannot accompany an audio result')
        info = _wav(audio.data) if audio is not None else None
        with self.transaction() as db:
            op = json.loads(db.execute('SELECT document FROM audio_operations WHERE id=?', (operation_id,)).fetchone()[0])
            if op['status'] not in AUDIO_ACTIVE:
                return
            project = self._project(db, op['owner'], op['project_id'])
            if provider_rejection_sha256 is not None:
                if (audio is not None or error != 'speech_duration_profile_unsupported'
                        or provider_rejection_sha256 != op['provider_input_sha256']):
                    raise ValueError('Provider rejection does not match this operation')
                op['provider_rejection'] = dict(code=error, input_sha256=provider_rejection_sha256,
                                                  inference_started=False)
            if submission_not_started:
                op['submission_not_started'] = True
            stop_confirmed = submission_not_started or provider_rejection_sha256 is not None
            if op['cancel_requested']:
                op.update(status='cancelled', error=None if stop_confirmed else 'speech_upstream_stop_unconfirmed',
                          upstream_stop_confirmed=stop_confirmed)
            elif interrupted and not stop_confirmed:
                op.update(status='failed', error='speech_submission_uncertain', upstream_stop_confirmed=False)
            elif interrupted and submission_not_started:
                op.update(status='failed', error='speech_interrupted_before_submission', upstream_stop_confirmed=True)
            elif error:
                op.update(status='failed', error=error, upstream_stop_confirmed=stop_confirmed)
            elif time.time() >= op['deadline_at']:
                op.update(status='timed_out', error='speech_timeout', upstream_stop_confirmed=stop_confirmed)
            elif audio is not None:
                if audio.input_sha256 != op['provider_input_sha256'] or hashlib.sha256(audio.data).hexdigest() != audio.sha256:
                    raise ServiceError('speech_input_mismatch', 502)
                op['candidate_id'] = self._insert_audio(db, project, op['scene_id'], op, audio.data, info,
                                                       origin='tts', source_name='generated.wav')
                op.update(status='completed', error=None, upstream_stop_confirmed=True)
            else:
                raise ValueError('A result or explicit error is required')
            db.execute('UPDATE audio_operations SET document=? WHERE id=?', (json.dumps(op), operation_id))
            self._save(db, project)

    def cancel_audio(self, owner, operation_id):
        with self.transaction() as db:
            row = db.execute('SELECT document FROM audio_operations WHERE id=? AND owner=?', (operation_id, owner)).fetchone()
            if row is None:
                raise ServiceError('not_found', 404)
            op = json.loads(row[0])
            self._project(db, owner, op['project_id'])
            if op['status'] in AUDIO_ACTIVE:
                op.update(cancel_requested=True,
                    status='cancelling' if op['submit_attempted'] else 'cancelled',
                    upstream_stop_confirmed=not op['submit_attempted'])
                db.execute('UPDATE audio_operations SET document=? WHERE id=?', (json.dumps(op), operation_id))
            return self._audio_public(op)
