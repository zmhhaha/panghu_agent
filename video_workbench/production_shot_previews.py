"""Durable rendering and review of selected native production shots."""

from hashlib import sha256
import json
import logging
import threading
import time
from uuid import NAMESPACE_URL, uuid5

from agent_service.contracts import ServiceError
from .film_production_assembly import assemble_film_shot_preview


LOG = logging.getLogger(__name__)
TERMINAL = frozenset({'completed', 'failed', 'timed_out', 'cancelled', 'needs_input'})


def _issues(progress, side='candidate'):
    review = (progress.get('clip') if side == 'candidate'
              else (progress.get('comparison') or {}).get('baseline'))
    return (review or {}).get('issues', [])


def _quality(issues):
    return (sum(row.get('severity') == 'major' for row in issues), len(issues))


class ProductionShotPreviews:
    def __init__(self, store, film, review):
        self.store, self.film, self.review = store, film, review
        self.stopping = threading.Event()
        self.worker = None
        self._cancellations = {}
        with store.transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS production_shot_previews (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, run_id TEXT NOT NULL,
                document TEXT NOT NULL, video BLOB)''')

    @property
    def available(self):
        return self.film.git_preview_available and self.review is not None

    @staticmethod
    def select(run):
        """Review the opening visual and the shot with the strongest planned reuse risk."""
        scenes = run['frozen']['scenes']
        candidates = [i for i, scene in enumerate(scenes) if scene.get('communication_objective')]
        if len(candidates) < 2:
            return candidates
        route = run.get('rendering_route', {}).get('scenes', [])
        def options(index):
            return len(route[index].get('choices', {}).get('options', [])) if index < len(route) else 0
        return [candidates[0], max(candidates[1:], key=lambda i: (options(i), -i))]

    @staticmethod
    def _save(db, row):
        db.execute('UPDATE production_shot_previews SET document=? WHERE id=?',
                   (json.dumps(row, ensure_ascii=False), row['id']))

    def reserve(self, run, index, version_id, *, baseline=None):
        identity = str(uuid5(NAMESPACE_URL, f'production-shot-preview:{run["id"]}:{index}:{version_id}'))
        with self.store.transaction() as db:
            existing = db.execute('SELECT document FROM production_shot_previews WHERE id=? AND owner=?',
                                  (identity, run['owner'])).fetchone()
            if existing is not None:
                return json.loads(existing[0])
            item = run['items'][index]
            versions = [r['module_version_id'] for r in run['items'][:index]] + [version_id]
            scene = run['film']['scenes'][index]
            row = dict(id=identity, owner=run['owner'], run_id=run['id'], project_id=run['project_id'],
                       index=index, scene_id=item['scene_id'], version_id=version_id, versions=versions,
                       original_film_sha256=run['film_sha256'], status='queued',
                       baseline_id=baseline, created_at=time.time(), deadline_at=time.time()+1200,
                       narration=scene['narration'], visual_relation=scene.get('communication_objective', {})
                           .get('visual_relation', scene['visual_intent']))
            db.execute('INSERT INTO production_shot_previews VALUES(?,?,?,?,NULL)',
                       (identity, row['owner'], row['run_id'], json.dumps(row, ensure_ascii=False)))
            return row

    def get(self, owner, run_id, preview_id, *, media=False):
        fields = 'document,video' if media else 'document'
        with self.store.transaction() as db:
            row = db.execute(f'SELECT {fields} FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
                             (preview_id, owner, run_id)).fetchone()
        if row is None:
            raise ServiceError('production_shot_preview_not_found', 404)
        value = json.loads(row[0])
        if media:
            raw = row[1]
            if raw is None or sha256(raw).hexdigest() != value.get('clip', {}).get('sha256'):
                raise ServiceError('production_shot_preview_media_unavailable', 409)
            return value, raw
        return value

    def _module(self, owner, key):
        try:
            return self.film.creation.module_by_request_key(owner, key)
        except ServiceError as error:
            if error.status != 404:
                raise
            return None

    def advance(self, runs, run, project):
        for index in run.get('shot_preview_indices', []):
            item = run['items'][index]
            if not item['module_version_id']:
                return False
            if self._advance(runs, run, project, index, item):
                return True
        return False

    def _advance(self, runs, run, project, index, item):
        state = item.get('shot_preview')
        if state is None:
            first = self.reserve(run, index, item['module_version_id'])
            item['shot_preview'] = dict(status='reviewing', original_version_id=item['module_version_id'],
                                       preview_id=first['id'], selected_version_id=None)
            return True
        if state['selected_version_id'] is not None:
            return False
        first = self.get(run['owner'], run['id'], state['preview_id'])
        if first['status'] not in TERMINAL:
            return True
        state['status'] = first['status']
        state['preview_media_ready'] = 'clip' in first
        observations = _issues(first.get('review_progress', {}))
        if first['status'] != 'completed' or not observations:
            state.update(selected_version_id=state['original_version_id'], error=first.get('error'))
            return False
        key = 'shot-preview:' + first['id'] + ':correction'
        child = self._module(run['owner'], key)
        if child is None:
            if 'correction_revision' not in state:
                state.update(correction_revision=project['revision'], status='correction_queued')
                runs._save(run)
            request = runs._film_module_request(run, index, state['correction_revision'])
            request['base_module_version_id'] = state['original_version_id']
            request['instruction'] += (
                '\nReview the supplied server preview evidence and improve the visible issues below. '
                'Use the existing shot clock and communication objective. Keep the strongest visual elements.\n'
                + json.dumps(observations[:5], ensure_ascii=False)[:4000])
            self._start_correction(run, item, first, request, key)
            return True
        state['correction_operation_id'] = child['id']
        if child['status'] not in TERMINAL or child.get('stop_proven') is not True:
            state['status'] = 'correcting'
            return True
        new_version = child.get('version_id')
        if child['status'] != 'completed' or not new_version:
            state.update(status='completed', selected_version_id=state['original_version_id'], error=child.get('error'))
            return False
        second = self.reserve(run, index, new_version, baseline=first['id'])
        state.update(status='comparing', revised_preview_id=second['id'])
        if second['status'] not in TERMINAL:
            return True
        state['revised_media_ready'] = 'clip' in second
        comparable = second['status'] == 'completed' and self._prefer_revision(second)
        if comparable:
            from .creative_film_module_contract import predecessor_from_package, validate_module_package
            package = validate_module_package(self.film.module_package(run['owner'], new_version))
            predecessor = predecessor_from_package(runs._frozen_module_package(run, index - 1)) if index else None
            runs._bind_module_result(run, index, child, package, predecessor)
            item['module_operation_id'] = child['id']
        state.update(status='completed', selected_version_id=item['module_version_id'], error=second.get('error'))
        return False

    @staticmethod
    def _prefer_revision(second):
        progress = second.get('review_progress', {})
        comparison = progress.get('comparison') or {}
        if not comparison.get('aligned_frames'):
            return False
        return _quality(_issues(progress)) < _quality(_issues(progress, 'baseline'))

    def _start_correction(self, run, item, first, request, key):
        from agent_service.film_revision_evidence import freeze_revision_evidence
        output = first['review_progress']
        frame_ids = list(dict.fromkeys(frame for issue in _issues(output) for frame in issue['frame_ids']))[:4]
        frames = self.review.author_frames(first['review_intent'], output, frame_ids=frame_ids or None)
        source = dict(run_id=run['id'], scene_id=item['scene_id'], module_version_id=first['version_id'],
            film_sha256=first['original_film_sha256'], preview_id=first['id'], preview_sha256=first['clip']['sha256'],
            preview_snapshot_sha256=first['snapshot_sha256'],
            sampling_manifest_sha256=output['clip']['sampling_manifest_sha256'],
            frame_window=first['snapshot_manifest']['frame_window'])
        evidence = freeze_revision_evidence(source=source, frames=[
            {key: row[key] for key in ('frame_id', 'time_seconds', 'sha256', 'raw')} for row in frames])
        self.film.start_module(run['owner'], run['project_id'], item['scene_id'], request, key,
                               revision_evidence=evidence)

    def cancel(self, run):
        pending = False
        for item in run['items']:
            state = item.get('shot_preview') or {}
            first = state.get('preview_id')
            if not first or state.get('selected_version_id'):
                continue
            with self.store.transaction() as db:
                for preview_id in filter(None, (first, state.get('revised_preview_id'))):
                    saved = db.execute('SELECT document FROM production_shot_previews WHERE id=? AND owner=?',
                                       (preview_id, run['owner'])).fetchone()
                    if saved is None:
                        continue
                    row = json.loads(saved[0])
                    if row['status'] not in TERMINAL:
                        self._cancellations.setdefault(preview_id, threading.Event()).set()
                        row['cancel_requested'] = True
                        if row['status'] == 'queued':
                            row.update(status='cancelled', stop_proven=True)
                        else:
                            pending = True
                        self._save(db, row)
            child = self._module(run['owner'], 'shot-preview:' + first + ':correction')
            if child is not None and child.get('stop_proven') is not True:
                self.film.cancel_module(run['owner'], child['id'])
                pending = True
        return pending

    def _cancel_event(self, preview_id):
        class Cancellation:
            def __init__(self, workflow, event):
                self.workflow = workflow
                self.event = event
            def is_set(self):
                return self.workflow.stopping.is_set() or self.event.is_set()
        return Cancellation(self, self._cancellations.setdefault(preview_id, threading.Event()))

    def _snapshot(self, row, run, project):
        creation = self.film.creation
        with self.store.transaction() as db:
            rows = [creation._version(db, row['owner'], version_id) for version_id in row['versions']]
            packages = [package for version, package in rows]
            recordings = creation._recordings(db, project, run['film'])
            assets = creation._assets_for_operations(db, row['owner'],
                [version['operation_id'] for version, package in rows])
        return assemble_film_shot_preview(packages=packages, film=run['film'],
            film_sha256=row['original_film_sha256'], recordings=recordings, assets=assets,
            runtime_fingerprint=creation.runtime, runtime_identity=creation.runtime_capabilities['runtime_identity'],
            module_targets=run['module_targets'][:row['index']+1],
            host_files=creation.host_files, trusted_host_sha256=creation.hosts, image=creation.image,
            project_revision=row['project_revision'], production_run_id=row['run_id'],
            preview_release=row['release'], word_keywords=run.get('word_keywords'),
            ordinary_capture_policy=creation.configuration.get('capture_policy'))

    def _render(self, row, run, project):
        cancellation = self._cancel_event(row['id'])
        if row['status'] == 'queued':
            self.film.check_git_preview_readiness()
            with self.store.transaction() as db:
                current = db.execute('SELECT document FROM production_shot_previews WHERE id=?',
                                     (row['id'],)).fetchone()
                if cancellation.is_set() or json.loads(current[0])['status'] != 'queued':
                    return
                row.update(status='rendering', release=self.film.git_preview_release,
                           project_revision=project['revision'])
                self._save(db, row)
        prepared = self._snapshot(row, run, project)
        snapshot, evidence = prepared['snapshot'], prepared['manifest']
        if row.get('snapshot_sha256') not in (None, snapshot['sha256']):
            raise ServiceError('production_shot_preview_snapshot_changed', 409)
        row.update(snapshot_sha256=snapshot['sha256'], snapshot_manifest=evidence)
        with self.store.transaction() as db:
            self._save(db, row)
        result, raw = self.film.render_git_preview(snapshot, owner=row['owner'], operation_id=row['id'],
            deadline_at=row['deadline_at'], stopping=cancellation)
        if cancellation.is_set():
            raise ServiceError('production_shot_preview_cancelled', 409)
        if len(raw) != result.get('bytes') or sha256(raw).hexdigest() != result.get('sha256'):
            raise ServiceError('production_shot_preview_media_changed', 409)
        window = evidence['frame_window']
        clip = dict(run_id=row['run_id'], version_id=row['id'], sha256=result['sha256'],
            source_sha256=snapshot['sha256'], duration_seconds=(window['end_frame']-window['start_frame'])/24,
            offset_seconds=window['start_frame']/24)
        prior = self.get(row['owner'], row['run_id'], row['baseline_id']) if row['baseline_id'] else None
        review_deadline = min(row['deadline_at'], time.time() + 599)
        if review_deadline <= time.time():
            raise ServiceError('production_shot_preview_timed_out', 409)
        intent = self.review.freeze(row['owner'], row['project_id'], row['id'], clip,
            narration=row['narration'], visual_relation=row['visual_relation'],
            deadline_at=review_deadline, baseline=prior['clip'] if prior else None)
        with self.store.transaction() as db:
            db.execute('UPDATE production_shot_previews SET video=? WHERE id=?', (raw, row['id']))
            row.update(status='reviewing', clip=clip, review_intent=intent)
            self._save(db, row)

    def _review(self, row):
        if self._cancel_event(row['id']).is_set():
            cancellation = self.review.cancel(row['review_intent'])
            if cancellation['stop_proven']:
                with self.store.transaction() as db:
                    row.update(status='cancelled', stop_proven=True)
                    self._save(db, row)
            return
        _, raw = self.get(row['owner'], row['run_id'], row['id'], media=True)
        baseline = (self.get(row['owner'], row['run_id'], row['baseline_id'], media=True)[1]
                    if row['baseline_id'] else None)
        progress = self.review.advance(row['review_intent'], raw, baseline_media=baseline, submit=True)
        with self.store.transaction() as db:
            row['review_progress'] = progress
            if progress['state'] == 'completed' or (
                progress['state'] in TERMINAL and progress.get('stop_proven') is True
            ):
                row.update(status=progress['state'], error=progress.get('error'), stop_proven=True)
            self._save(db, row)

    def tick(self):
        with self.store.transaction() as db:
            saved = db.execute("SELECT document FROM production_shot_previews WHERE "
                "json_extract(document, '$.status') IN ('queued','rendering','reviewing') ORDER BY rowid LIMIT 1").fetchone()
            if saved is None:
                return
            row = json.loads(saved[0])
            run = db.execute('SELECT document FROM production_runs WHERE owner=? AND id=?',
                             (row['owner'], row['run_id'])).fetchone()
            run = json.loads(run[0]) if run else None
            project = self.store._project(db, row['owner'], row['project_id'], include_deleted=True)
        try:
            if row.get('cancel_requested') or run is None or run.get('cancel_requested'):
                self._cancellations.setdefault(row['id'], threading.Event()).set()
            if row['status'] == 'queued' and (run is None or run['status'] != 'running' or run.get('cancel_requested')):
                raise ServiceError('production_shot_preview_cancelled', 409)
            if row['status'] == 'queued' and time.time() >= row['deadline_at']:
                raise ServiceError('production_shot_preview_timed_out', 409)
            if row['status'] == 'reviewing':
                self._review(row)
            else:
                self._render(row, run, project)
        except ServiceError as error:
            if not (getattr(error, 'stop_proven', False) or error.status < 500 or row['status'] == 'queued'):
                return
            with self.store.transaction() as db:
                row.update(status='cancelled' if self._cancel_event(row['id']).is_set() else 'failed',
                           error=error.code, stop_proven=True)
                self._save(db, row)

    def start(self):
        if self.available and self.worker is None:
            self.worker = threading.Thread(target=self._run, name='video-shot-preview', daemon=True)
            self.worker.start()

    def _run(self):
        while not self.stopping.is_set():
            try:
                self.tick()
            except Exception:
                LOG.exception('Shot preview reconciliation interrupted')
            self.stopping.wait(2)

    def stop(self):
        self.stopping.set()
        if self.worker is not None:
            self.worker.join(12)
