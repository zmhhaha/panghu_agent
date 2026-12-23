"""Project-private character rehearsals. Only explicit human selection publishes an asset."""
from hashlib import sha256
import json
import logging
import threading
import time
from uuid import uuid4

from agent_service.contracts import ServiceError, canonical_bytes, digest
from . import character_author, character_quality, character_rig
from .art_library import SCHEMA, authored_lock, validate_lock
from .production_layers import require
from .film_direction import require_character_work


_KINDS = {'classic': 'classic', 'artwork': 'artwork', 'perform': 'performance'}
STUDIO_ROUND_SECONDS = 7200


def _artwork_digest(design):
    # Performance may change the acting track, never the approved artwork.
    return digest({k: v for k, v in design.items() if k != 'acting'})


def _effective_review(candidate):
    human = candidate.get('human_rejection')
    if not human:
        return candidate['review']
    return dict(passed=False, summary='人工复核未通过', issues=[human['reason']],
                previous_review=candidate['review'], reviewed_at=human['at'])


def matches_published_character(db, owner, project, lock):
    if authored_lock(lock):
        from .canvas_publication import published_lock
        return published_lock(db, owner, project, lock['series_id'].removeprefix('canvas-author-')) == lock
    if not lock['series_id'].startswith('cast-') or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='character_studies'").fetchone():
        return False
    row = db.execute('SELECT art FROM character_studies WHERE owner=? AND project=? AND selected=?',
                     (owner, project, lock['series_id'][5:])).fetchone()
    return bool(row and row[0] and json.loads(row[0]) == lock)


def package(pid, candidate):
    # A new series path per version keeps publish() from replacing any pre-existing
    # hand-authored library or sibling module in the workspace.
    require(candidate.get('kind', 'classic') in ('classic', 'performance'),
            'character_approval_required', 409)
    source = candidate['source']
    design = candidate['design']
    require(sha256(source).hexdigest() == candidate['source_sha256'] ==
            candidate['geometry']['module_sha256'] and digest(design) == candidate['design_sha256']
            and source == character_rig.compile_module(design).encode(),
            'character_snapshot_changed', 409)
    files = {'character.mjs': source, 'design.json': canonical_bytes(design)}
    guide = character_rig.RUNTIME_GUIDE
    if 'motion' in design.get('acting', {}):
        from .character_story import GUIDE
        guide += GUIDE
    elif 'acting' in design:
        guide += (' Pixel artist version. Use pose.actingFrame=0..95 to play the approved facial track '
                  'in sync with the rehearsed actions (run 3-29, press 31-44, reach 54-69, lift 73-87). '
                  'For original beats override expression, look, down, blink, brow (-2..2), mouth (0..1), '
                  'headX and headY (-3..3). Additional expression: pant.')
    interface = dict(online_character='canvas-rig.v1', guide=guide,
                     rig=character_rig.rig_interface(design))
    module = dict(id='character', kind='character', entry='character.mjs', interface=interface,
                  files={k: sha256(v).hexdigest() for k,v in files.items()}, runtime={'engine':'canvas'},
                  allowed_projects=[pid], license='Project use only',
                  source=dict(candidate_id=candidate['id'], rehearsal_sha256=candidate['video_sha256']))
    if candidate.get('kind') == 'performance':
        require(candidate['artwork_sha256'] == _artwork_digest(design), 'character_snapshot_changed', 409)
        module['source'].update(artwork_candidate_id=candidate['artwork_candidate_id'],
                                artwork_sha256=candidate['artwork_sha256'])
    return dict(schema=SCHEMA, series_id='cast-' + candidate['id'], modules=[module]), files


class CharacterStudies:
    def __init__(self, store, repository, *, author=character_author.author, agent=None):
        self.agent = agent
        self.store, self.repository, self.author = store, repository, author
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.thread = None
        with store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS character_studies (
                id TEXT PRIMARY KEY, owner TEXT, project TEXT, idem TEXT, fingerprint TEXT,
                request TEXT, status TEXT, created REAL, deadline REAL, error TEXT,
                selected TEXT, art TEXT, UNIQUE(owner, idem))""")
            db.execute("""CREATE TABLE IF NOT EXISTS character_drafts (
                id TEXT PRIMARY KEY, study TEXT, document TEXT, poster BLOB, video BLOB, source BLOB)""")
            db.execute('CREATE INDEX IF NOT EXISTS character_drafts_study ON character_drafts(study)')
            db.execute('CREATE INDEX IF NOT EXISTS character_by_project ON character_studies(owner,project,created)')

    @staticmethod
    def _view(db, row):
        pid, sid, body, status, error, selected, art = row
        request = json.loads(body)
        prefix = '/api/v1/projects/' + pid + '/character-studies/' + sid + '/'
        candidates = []
        for (raw,) in db.execute('SELECT document FROM character_drafts WHERE study=? ORDER BY rowid', (sid,)):
            c = json.loads(raw)
            kind = c.get('kind', 'classic')
            item = dict(id=c['id'], kind=kind, label=c['label'], review=_effective_review(c), geometry=c['geometry'],
                        revisions=c['revisions'], repair_failed=bool(c.get('repair_error')),
                        poster_url=prefix+c['id']+'.png')
            if kind != 'artwork':
                item['media_url'] = prefix+c['id']+'.mp4'
            if kind == 'performance':
                item['artwork_candidate_id'] = c['artwork_candidate_id']
            if c.get('style_plan'):
                item['style_plan'] = c['style_plan']
            candidates.append(item)
        return dict(id=sid, mode=request.get('mode', 'classic'), brief=request['brief'],
                    story_action=request.get('story_action'),
                    base_candidate_id=request.get('base_candidate_id'), status=status, error=error,
                    selected_candidate_id=selected, candidates=candidates,
                    pending_candidate_id=json.loads(art).get('publishing') if art and not selected else None)

    def _get(self, db, owner, pid, sid):
        self.store._project(db, owner, pid)
        row = db.execute('SELECT project,id,request,status,error,selected,art FROM character_studies '
                         'WHERE owner=? AND project=? AND id=?', (owner,pid,sid)).fetchone()
        require(row, 'character_study_not_found', 404)
        return self._view(db, row)

    def list(self, owner, pid):
        with self.store.transaction() as db:
            self.store._project(db, owner, pid)
            rows = db.execute('SELECT project,id,request,status,error,selected,art FROM character_studies '
                              'WHERE owner=? AND project=? ORDER BY created DESC', (owner,pid))
            return [self._view(db,row) for row in rows]

    @staticmethod
    def _draft(db, owner, pid, cid, sid=None, *, request=None):
        row = db.execute('SELECT d.study,d.document,d.poster,d.source,s.status,s.request FROM character_drafts d '
                         'JOIN character_studies s ON s.id=d.study WHERE s.owner=? AND s.project=? AND d.id=?',
                         (owner,pid,cid)).fetchone()
        require(row and (not sid or sid==row[0]), 'character_candidate_not_found', 404)
        draft = dict(json.loads(row[1]), poster=row[2], source=row[3])
        draft['review'] = _effective_review(draft)
        if 'style_plan' in draft:
            require(digest(draft['style_plan']) == draft.get('style_sha256'), 'character_snapshot_changed', 409)
        kind = draft.get('kind', 'classic')
        parent = json.loads(row[5])
        require(draft['id'] == cid and _KINDS.get(parent.get('mode', 'classic')) == kind
                and digest(draft['design']) == draft['design_sha256'], 'character_snapshot_changed', 409)
        require(sha256(row[2]).hexdigest() == draft['poster_sha256'], 'character_media_changed', 409)
        if request is not None:
            if 'base_sha256' in request:
                require(request['base_sha256'] == digest([draft['design_sha256'], draft['poster_sha256']]),
                        'character_snapshot_changed', 409)
            mode = request.get('mode', 'classic')
            selection = mode == 'perform' and 'feedback' not in request
            expected = 'artwork' if selection else _KINDS[mode]
            require(kind == expected, 'character_candidate_kind_invalid', 409)
            require(row[4] == 'completed', 'character_approval_required', 409)
            if mode == 'perform':
                if not selection:
                    origin = CharacterStudies._draft(db,owner,pid,draft['artwork_candidate_id'])
                    require(origin['review']['passed'], 'character_approval_required', 409)
                require(parent['brief'] == request['brief'], 'character_brief_changed', 409)
                if selection:
                    require(draft['geometry']['passed'] and draft['review']['passed'],
                            'character_approval_required', 409)
                else:
                    require(_artwork_digest(draft['design']) == draft['artwork_sha256'],
                            'character_snapshot_changed', 409)
        return draft

    def create(self, owner, pid, request, idem):
        mode = request.get('mode', 'classic')
        require(type(mode) is str and mode in _KINDS, 'character_brief_invalid', 422)
        if 'story_action' in request:
            action = request['story_action']
            require(mode == 'perform' and type(action) is str and action.strip()
                    and len(action) <= 1600, 'character_brief_invalid', 422)
        if mode == 'classic' and 'mode' in request:
            # Keep the fingerprint of legacy clients with no explicit mode.
            request = dict(request)
            del request['mode']
        sid, fingerprint = uuid4().hex, digest([pid,request])
        base = request.get('base_candidate_id')
        require(type(request.get('count')) is int and 1 <= request['count'] <= 2
                and type(request.get('brief')) is str and 0 < len(request['brief'].strip()) <= 2400,
                'character_brief_invalid', 422)
        if 'base_candidate_id' in request:
            require(type(base) is str and base and request['count'] == 1, 'character_brief_invalid', 422)
            if mode != 'perform' or 'feedback' in request:
                feedback = request.get('feedback')
                require(type(feedback) is str and feedback.strip() and len(feedback) <= 1200,
                        'character_brief_invalid', 422)
        else:
            require(mode != 'perform' and 'feedback' not in request, 'character_brief_invalid', 422)
        with self.store.transaction() as db:
            self.store._project(db,owner,pid)
            old = db.execute('SELECT id,fingerprint FROM character_studies WHERE owner=? AND idem=?',
                             (owner,idem)).fetchone()
            if old:
                require(old[1]==fingerprint,'idempotency_conflict',409)
                return self._get(db,owner,pid,old[0])
            require_character_work(self.store._project(db,owner,pid))
            if base:
                parent = self._draft(db, owner, pid, base, request=request)
                # Pin both the design and the image the user selected across the queue.
                request = dict(request, base_sha256=digest([parent['design_sha256'], parent['poster_sha256']]))
                if mode == 'perform' and parent.get('story_action'):
                    request.setdefault('story_action', parent['story_action'])
            require(not db.execute("SELECT 1 FROM character_studies WHERE owner=? AND project=? "
                "AND status IN ('queued','running')", (owner,pid)).fetchone(), 'character_study_busy',409)
            db.execute("INSERT INTO character_studies(id,owner,project,idem,fingerprint,request,status,created) "
                       "VALUES(?,?,?,?,?,?,'queued',?)",
                       (sid,owner,pid,idem,fingerprint,json.dumps(request),time.time()))
            out = self._get(db,owner,pid,sid)
        self.wake.set()
        return out

    def media(self, owner, pid, sid, cid, ext):
        require(ext in ('mp4','png'),'character_media_not_found',404)
        column = 'video' if ext == 'mp4' else 'poster'
        with self.store.transaction() as db:
            self.store._project(db,owner,pid)
            row = db.execute(f'SELECT d.document,d.{column} FROM character_drafts d JOIN character_studies s '
                             'ON s.id=d.study WHERE s.owner=? AND s.project=? AND d.study=? AND d.id=?',
                             (owner,pid,sid,cid)).fetchone()
        require(row,'character_media_not_found',404)
        document = json.loads(row[0])
        require(ext != 'mp4' or document.get('kind') != 'artwork', 'character_media_not_found', 404)
        require(sha256(row[1]).hexdigest()==document[column+'_sha256'],'character_media_changed',409)
        return row[1]

    def reject_artwork(self, owner, pid, sid, cid, reason):
        require(type(reason) is str and 0 < len(reason.strip()) <= 400, 'character_brief_invalid', 422)
        with self.store.transaction() as db:
            self.store._project(db, owner, pid)
            draft = self._draft(db, owner, pid, cid, sid)
            require(draft['kind'] == 'artwork', 'character_candidate_kind_invalid', 409)
            if 'human_rejection' in draft:
                require(draft['human_rejection']['reason'] == reason, 'character_already_reviewed', 409)
                return self._get(db, owner, pid, sid)
            require(self._get(db, owner, pid, sid)['status'] == 'completed' and not db.execute(
                "SELECT 1 FROM character_studies WHERE owner=? AND project=? AND "
                "(status IN ('queued','running') OR art IS NOT NULL AND id IN "
                "(SELECT study FROM character_drafts WHERE json_extract(document,'$.artwork_candidate_id')=?))",
                (owner,pid,cid)).fetchone(), 'character_approval_required', 409)
            db.execute("UPDATE character_drafts SET document=json_set(document,'$.human_rejection',"
                       "json_object('reason',?,'at',?)) WHERE study=? AND id=?", (reason,time.time(),sid,cid))
            return self._get(db, owner, pid, sid)

    def publish(self, owner, pid, sid, cid):
        with self.store.transaction() as db:
            study = self._get(db,owner,pid,sid)
            if study['selected_candidate_id']:
                require(study['selected_candidate_id']==cid,'character_already_selected',409)
                return study
            require_character_work(self.store._project(db,owner,pid))
            c = self._draft(db,owner,pid,cid,sid)
            if c.get('artwork_candidate_id'):
                require(self._draft(db,owner,pid,c['artwork_candidate_id'])['review']['passed'],
                        'character_approval_required',409)
            require(study['status']=='completed' and study['mode'] != 'artwork'
                    and c['geometry']['passed'] and c['review']['passed'],
                    'character_approval_required',409)
            require(sha256(db.execute('SELECT video FROM character_drafts WHERE id=?',
                           (cid,)).fetchone()[0]).hexdigest() == c['video_sha256'],
                    'character_media_changed',409)
            require(self.repository is not None, 'series_art_repository_unavailable',503)
            manifest, files = package(pid, c)
            # Reserve before doing external I/O. Only the identical candidate can be retried.
            saved = db.execute('SELECT art FROM character_studies WHERE id=?',(sid,)).fetchone()[0]
            require(not saved or json.loads(saved).get('publishing')==cid,'character_publication_pending',409)
            db.execute('UPDATE character_studies SET art=? WHERE id=?',(json.dumps(dict(publishing=cid)),sid))
        result = self.repository.publish(manifest, files)
        lock = self.repository.lock(manifest['series_id'],result['commit'])
        require(self.repository.locked_files(lock)=={'character':files},'character_snapshot_changed',409)
        with self.store.transaction() as db:
            self.store._project(db,owner,pid)
            db.execute('UPDATE character_studies SET art=?,selected=? WHERE id=? AND selected IS NULL',
                       (json.dumps(lock),cid,sid))
            return self._get(db,owner,pid,sid)

    def lock_for(self, owner, pid, cid):
        with self.store.transaction() as db:
            self.store._project(db,owner,pid)
            row = db.execute('SELECT art FROM character_studies WHERE owner=? AND project=? AND selected=?',
                             (owner,pid,cid)).fetchone()
            if not row:
                from .canvas_publication import published_lock
                canvas = published_lock(db, owner, pid, cid)
                require(canvas, 'character_not_published',409)
                return canvas
            lock = validate_lock(json.loads(row[0]))
            require(matches_published_character(db,owner,pid,lock),'character_snapshot_changed',409)
            return lock

    def _generate(self, body, index, base, previous, *, study_id, deadline, reference=None):
        mode = body.get('mode', 'classic')
        generate = self.author
        if mode == 'artwork':
            from .character_studio import design_artwork
            generate = design_artwork
        elif mode == 'perform':
            from .character_studio import perform_artwork
            generate = perform_artwork
            if base['kind'] == 'artwork':
                artwork_id, artwork_sha = base['id'], base['design_sha256']
            else:
                artwork_id, artwork_sha = base['artwork_candidate_id'], base['artwork_sha256']
        options = {'story_action': body['story_action']} if body.get('story_action') else {}
        if self.agent is not None and (mode != 'classic' or self.author is character_author.author):
            options['client'] = self.agent.bind(study_id,index,mode,deadline,self.stopping)
            if reference:
                options['client'].reference = reference
        candidate = generate(body['brief'], index, base=base, feedback=body.get('feedback'), previous=previous,
                             **options)
        require(candidate.get('kind', 'classic') == _KINDS[mode], 'character_candidate_kind_invalid', 409)
        if mode == 'perform':
            require('acting' in candidate['design'] and _artwork_digest(candidate['design']) == artwork_sha,
                    'character_snapshot_changed', 409)
            require(candidate.get('story_action') == body.get('story_action') and
                    ('motion' in candidate['design']['acting']) == bool(body.get('story_action')),
                    'character_snapshot_changed', 409)
            candidate.update(artwork_candidate_id=artwork_id, artwork_sha256=artwork_sha)
        return candidate

    def step(self):
        with self.store.transaction() as db:
            # Never repeat an interrupted paid call after a crash.
            db.execute("""UPDATE character_studies SET status='failed', error='character_author_interrupted'
                WHERE status='running' AND deadline<?""",(time.time(),))
            row = db.execute("SELECT id,owner,project,request FROM character_studies "
                             "WHERE status='queued' ORDER BY created LIMIT 1").fetchone()
            if not row:
                return False
            sid,owner,pid,raw = row
            body = json.loads(raw)
            deadline = time.time() + (STUDIO_ROUND_SECONDS if body.get('mode') in {'artwork', 'perform'} else 2100)
            db.execute("UPDATE character_studies SET status='running', deadline=? WHERE id=?",
                       (deadline,sid))
        previous = error = reference = None
        interrupted = False
        for index in range(body['count']):
            try:
                with self.store.transaction() as db:
                    require_character_work(self.store._project(db,owner,pid))
                    base = (self._draft(db, owner, pid, body['base_candidate_id'], request=body)
                            if 'base_candidate_id' in body else None)
                if reference is None:
                    reference = character_quality.load_reference(self.repository, pid)
                c = self._generate(body,index,base,previous,study_id=sid,deadline=deadline,reference=reference)
                blobs = [c.pop(key) for key in ('poster','video','source')]
                with self.store.transaction() as db:
                    self.store._project(db,owner,pid)
                    if not db.execute("SELECT 1 FROM character_studies WHERE id=? AND status='running'",(sid,)).fetchone():
                        return True
                    db.execute('INSERT INTO character_drafts VALUES(?,?,?,?,?,?)',
                               (c['id'],sid,json.dumps(c),*blobs))
                previous = c['design']
                if c.get('repair_error'):
                    error = 'character_revision_failed'
                    if c['repair_error'].startswith(('art_studio_', 'service_', 'evaluation_', 'animation_')):
                        error, interrupted = c['repair_error'], True
                        break
            except ServiceError as exc:
                error = exc.code
                if exc.status >= 500 or exc.code.startswith(('art_studio_', 'evaluation_', 'service_',
                                                             'animation_', 'character_review_evidence_')):
                    interrupted = True
                    break
            except Exception as exc:
                logging.warning('Character study %s stopped at %s',sid,type(exc).__name__)
                error, interrupted = 'character_author_failed', True
                break
            if self.stopping.is_set():
                error, interrupted = 'character_author_interrupted', True
                break
        with self.store.transaction() as db:
            db.execute("UPDATE character_studies SET status=?,error=? WHERE id=? AND status='running'",
                       ('completed' if previous and not interrupted else 'failed',error,sid))
        return True

    def _work(self):
        while not self.stopping.is_set():
            self.wake.clear()
            try:
                if self.step():
                    continue
            except Exception as exc:
                logging.error('Character study worker exception %s', type(exc).__name__)
            self.wake.wait(10)

    def start(self):
        self.stopping.clear()
        self.thread = threading.Thread(target=self._work, daemon=True, name='character-studies')
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=3)
