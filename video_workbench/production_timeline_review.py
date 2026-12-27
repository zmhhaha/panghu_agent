"""Submit frozen timeline evidence through the existing bounded review facade."""

from copy import deepcopy
import hashlib
import json
import time

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles import video_animation_review as visual
from .animation_review_gateway import FILM_REVIEW_MAX_SECONDS
from .animation_observation import validate_model_frame_receipt
from .production_film_context import frozen_shot_objectives
from .production_review_findings import bind_findings
from .production_sequence_store import require
from .staged_draft_evidence import adjudicate_draft_batch, draft_beat_result, draft_checks


ACTIVE = {'queued', 'starting', 'running', 'cancelling'}
IMAGE_BYTE_BUDGET = visual.INPUT_TOTAL_MAX_BYTES - 128 * 1024
DEFAULT_REVIEW_TASK_ALLOWANCE = 20
SERIAL_WINDOW_SECONDS = FILM_REVIEW_MAX_SECONDS
LIMITATIONS = ['本批为原片有序静帧。声音、未抽到的运动及连续播放未评审。']


def _batches(rows):
    batch = []
    size = 0
    for row in rows:
        length = len(row['raw'])
        require(0 < length <= visual.MAX_IMAGE_BYTES, 'production_timeline_image_too_large', 422)
        if batch and (len(batch) == visual.MAX_FRAMES or size + length > IMAGE_BYTE_BUDGET):
            yield batch
            # Include the immediately preceding evidence on each side of a batch boundary.
            batch = batch[-2:]
            size = sum(len(previous['raw']) for previous in batch)
        batch.append(row)
        size += length
    if batch:
        yield batch


class TimelineReview:
    def __init__(self, driver, key, context, state):
        self.driver, self.key, self.context, self.state = driver, key, context, state
        self.reviewer = driver._reviewer(context)
        directory = (driver._review_directory(state, staged_verification=True)
                     if context.get('staged_verification') else driver._review_directory(state))
        self.root = directory.parent / 'timeline-review'

    def inputs(self):
        manifest, rows = self.driver._timeline_samples(self.key, self.context, self.state)
        context = self.context
        goals = context.get('shot_objectives') or frozen_shot_objectives(context['film'])
        viewport = context['review_viewport']
        duration = context['film']['total_seconds']
        batches, scheduled = [], set()
        for number, batch in enumerate(_batches(rows), 1):
            frames, files = [], {}
            start, end = batch[0]['timestamp_seconds'], batch[-1]['timestamp_seconds']
            instruction = (f'仅评价本批 {start:.3f}–{end:.3f} 秒的已供样帧。逐镜检查可见效果，并核对有证据的镜头交接。'
                           '发现引用本批实际帧号。')
            for row in batch:
                raw = row['raw']
                name = 'frame-' + row['frame_id'] + ('.png' if row['mime'] == 'image/png' else '.jpg')
                files[name] = raw
                frames.append(dict(frame_id=row['frame_id'], file_name=name, time_seconds=row['timestamp_seconds'],
                                   sha256=hashlib.sha256(raw).hexdigest()))
            document = dict(schema=visual.REVIEW_INPUT_SCHEMA, clip_id=self.driver._clip_id(self.state),
                goal=instruction + self.driver._timeline_goal(context), prompt_revision='formal-timeline-r1',
                source_sha256=context['film_sha256'], media=dict(sha256=context['source']['sha256'],
                    duration_seconds=duration, width=viewport['width'], height=viewport['height']),
                observation=dict(coverage='sampled_frames', windows=[dict(start_seconds=start, end_seconds=end)],
                    frames=frames, limitations=LIMITATIONS, audio_available=False))
            relevant = [shot for shot in goals if shot['end_seconds'] > start and shot['start_seconds'] <= end]
            if relevant:
                document['shot_objectives'] = dict(joint_plan_version_id=context['film']['joint_plan_version_id'],
                                                    shots=relevant)
            required, _ = draft_checks(context, frames, scheduled)
            if required:
                document['required_visual_checks'] = required
            document = visual.validate_review_input(document)
            files[visual.REVIEW_INPUT_NAME] = canonical_bytes(document)
            identity = 'formal-review-' + digest(dict(key=self.key, source=context['source'], batch=number))[:48]
            batches.append((identity, document, files))
        require(bool(batches), 'production_timeline_evidence_empty', 409)
        plan = dict(sampling_sha256=digest(manifest), batches=[dict(id=identity, input_sha256=digest(document))
                    for identity, document, _ in batches])
        if 'timeline_batch_seconds' in context:
            require(context['timeline_batch_seconds'] == SERIAL_WINDOW_SECONDS,
                    'production_timeline_review_identity_changed', 409)
            plan['timeline_batch_seconds'] = context['timeline_batch_seconds']
        self.root.mkdir(parents=True, exist_ok=True)
        self._retain('plan.json', canonical_bytes(plan))
        return plan, batches

    def _retain(self, name, content):
        path = self.root / name
        try:
            with path.open('xb') as stream:
                stream.write(content)
        except FileExistsError:
            require(path.read_bytes() == content, 'production_timeline_review_identity_changed', 409)

    def prepare(self):
        plan, _ = self.inputs()
        return digest(plan), lambda: self._retain('authorized', b'1')

    def batch_count(self):
        return len(json.loads((self.root / 'plan.json').read_bytes())['batches'])

    def _status(self, identity, *, observe_only=False):
        try:
            operation = self.reviewer.status if observe_only else self.reviewer.lookup
            return operation(identity)
        except ServiceError as error:
            if error.status != 404 and error.code not in {'not_found', 'job_not_found'}:
                raise
            return None

    def _start(self, identity, document, files, deadline=None):
        references = self.reviewer.upload(document, files)
        options = {}
        if 'evaluation_skill_binding' in self.context:
            options['evaluation_skill_binding'] = self.context['evaluation_skill_binding']
        if deadline is None:
            deadline = self.context['review_deadline_at']
        submit = self.reviewer.prepare_submission(identity, document, deadline,
                                                   references, **options)
        self._retain(identity + '.intent', digest(document).encode())
        submit()

    def lookup(self):
        if not (self.root / 'authorized').is_file():
            # The coordinator can resume a claimed submission after a restart.
            if not (self.root / 'plan.json').is_file():
                return None
            self._retain('authorized', b'1')
        plan, batches = self.inputs()
        if 'timeline_batch_seconds' in plan:
            return self._serial_lookup(plan, batches)
        cancelled = (self.root / 'cancelled').is_file()
        expired = time.time() >= self.context['review_deadline_at']
        jobs = [self._status(identity, observe_only=cancelled or expired) for identity, _, _ in batches]
        failed = any(job and job['state'] not in ACTIVE | {'completed'} for job in jobs)
        failed = failed or any((self.root / (identity + '.rejected')).is_file() for identity, _, _ in batches)
        complete = all(job and job['state'] == 'completed' for job in jobs)
        status = 'cancelled' if cancelled else 'failed' if failed or expired and not complete else None
        for (identity, document, files), job in zip(batches, jobs):
            if job is None and status is None:
                try:
                    self._start(identity, document, files)
                except ServiceError as error:
                    if error.status < 500:
                        self._retain(identity + '.rejected', b'1')
                        status = 'failed'
                    else:
                        raise
            elif job and job['state'] in ACTIVE and status:
                self.reviewer.cancel_operation(identity)
        waiting = any(job and (job['state'] in ACTIVE or job.get('stop_proven') is not True)
                      or job is None and (status is None or
                          (self.root / (identity + '.intent')).is_file() and
                          not (self.root / (identity + '.rejected')).is_file())
                      for (identity, _, _), job in zip(batches, jobs))
        return self._receipt(plan, batches, jobs, status, waiting, expired)

    def _receipt(self, plan, batches, jobs, status, waiting, expired):
        receipt = dict(id=self.key, state='cancelling' if waiting and status == 'cancelled' else 'running',
                       error=None, output=None, stop_proven=False, stop_proof_sha256=None)
        if waiting:
            return receipt
        require(all(job is None or type(job.get('stop_proof')) is dict for job in jobs),
                'production_timeline_review_stop_unverified', 409)
        proofs = [digest(job['stop_proof']) if job else None for job in jobs]
        receipt.update(state=status or 'completed', stop_proven=True,
                       stop_proof_sha256=digest(dict(plan=plan, child_proofs=proofs)))
        if status == 'failed':
            receipt['error'] = 'production_timeline_review_incomplete'
        if status is None:
            try:
                receipt['output'] = self._collect(batches, plan['sampling_sha256'])
            except ServiceError as error:
                if error.status >= 500 and not expired:
                    raise
                receipt.update(state='failed', error=error.code)
        return receipt

    def _batch_deadline(self, plan, index):
        """Bind a single absolute deadline before a batch can be submitted."""
        batch = plan['batches'][index]
        identity = batch['id']
        path = self.root / (identity + '.window')
        if not path.exists():
            require(not (self.root / (identity + '.intent')).exists(),
                    'production_timeline_review_identity_changed', 409)
            opened = time.time()
            window = dict(plan_sha256=digest(plan), batch=batch, opened_at=opened,
                          deadline_at=opened + plan['timeline_batch_seconds'])
            self._retain(path.name, canonical_bytes(dict(window, sha256=digest(window))))
        stored = json.loads(path.read_bytes())
        require(stored.get('plan_sha256') == digest(plan) and stored.get('batch') == batch
                and stored.get('sha256') == digest({k: v for k, v in stored.items() if k != 'sha256'})
                and type(stored.get('opened_at')) in (int, float)
                and stored.get('deadline_at') == stored['opened_at'] + plan['timeline_batch_seconds'],
                'production_timeline_review_identity_changed', 409)
        return stored['deadline_at']

    def _serial_lookup(self, plan, batches):
        # Only the first unresolved batch may advance. Never look up or cancel
        # unclaimed future identities. The coordinator already charged the plan.
        jobs = [None] * len(batches)
        status = None
        expired = waiting = False
        for index, (identity, document, files) in enumerate(batches):
            cancelled = (self.root / 'cancelled').is_file()
            intent = self.root / (identity + '.intent')
            if cancelled:
                status = 'cancelled'
                if not intent.exists():
                    break
            if (self.root / (identity + '.rejected')).exists():
                status = status or 'failed'
                break
            deadline = self._batch_deadline(plan, index)
            expired = time.time() >= deadline
            job = None
            if intent.exists():
                self._retain(intent.name, digest(document).encode())
                job = jobs[index] = self._status(identity, observe_only=cancelled or expired)
            if job and job['state'] == 'completed' and job.get('stop_proven') is True:
                require(type(job.get('stop_proof')) is dict, 'production_timeline_review_stop_unverified', 409)
                continue
            if expired or job and job['state'] not in ACTIVE | {'completed'}:
                status = status or 'failed'
            if job:
                if status and job['state'] in ACTIVE:
                    self.reviewer.cancel_operation(identity)
                waiting = job['state'] in ACTIVE or job.get('stop_proven') is not True
            elif status:
                # A lost acknowledgement is not proof of no work.
                waiting = intent.exists()
            else:
                try:
                    self._start(identity, document, files, deadline)
                    waiting = True
                except ServiceError as error:
                    if error.status >= 500:
                        raise
                    self._retain(identity + '.rejected', b'1')
                    status = 'failed'
            break
        return self._receipt(plan, batches, jobs, status, waiting, expired)

    def _collect(self, batches, sampling_sha256):
        from agent_service.evaluation_skills import check_review_contract
        aesthetic_batches = []
        binding = self.context.get('evaluation_skill_binding')
        summaries, issues, observations, controls = [], {}, [], []
        limitations = list(LIMITATIONS)
        frames, scheduled, staged_evidence = {}, set(), []
        for identity, document, files in batches:
            result = self.reviewer.collect(identity, digest(document), document)
            check_review_contract(result, binding)
            control = self.reviewer.model_frame_receipt(identity)
            observations.append(validate_model_frame_receipt(document, control, files=files))
            model_evidence = digest(control)
            controls.append(model_evidence)
            if 'aesthetics' in result:
                aesthetic_batches.append(dict(review_id=identity, input_sha256=digest(document),
                    model_frame_receipt_sha256=model_evidence, skill_sha256=binding['aesthetics']['sha256'],
                    times={row['frame_id']: row['time_seconds'] for row in document['observation']['frames']},
                    aesthetics=deepcopy(result['aesthetics'])))
            staged_evidence.extend(adjudicate_draft_batch(self.context, document, result,
                sampling_sha256, model_evidence, scheduled))
            summaries.append(result['summary'])
            limitations.extend(result['limitations'])
            frames.update({row['frame_id']: row for row in document['observation']['frames']})
            for issue in result['issues']:
                item = deepcopy(issue)
                item['issue_id'] = identity[-12:] + '-' + item['issue_id']
                key = (item['problem'], item['start_seconds'], item['end_seconds'], tuple(item['frame_ids']))
                issues.setdefault(key, item)
        observation = dict(media=dict(duration_seconds=self.context['film']['total_seconds']),
                           observation=dict(frames=sorted(frames.values(), key=lambda row: row['time_seconds'])))
        goals = self.context.get('shot_objectives') or frozen_shot_objectives(self.context['film'])
        if goals:
            observation['shot_objectives'] = dict(joint_plan_version_id=self.context['film']['joint_plan_version_id'],
                                                  shots=goals)
        observed_issues = list(issues.values())
        for check in staged_evidence:
            beat = check['beat']
            if beat['beat_status'] != 'needs_revision':
                continue
            seconds = [frames[identity]['time_seconds'] for identity in beat['evidence_frame_ids']]
            # A missing visible beat may be evidenced by a single sampled frame.
            observed_issues.append(dict(issue_id='beat-' + digest(check)[:24], kind='clarity',
                start_seconds=min(seconds), end_seconds=max(seconds), severity='major',
                problem=beat['reason'], change_target='按当前选型补齐镜头 ' + beat['shot_id'] + ' 的可见变化。',
                frame_ids=beat['evidence_frame_ids']))
        associated = self.driver._associate_findings(observed_issues, observation)
        findings, checks = bind_findings(associated, self.context, observation, self.state['id'])
        output = dict(issues=findings, checks=checks, summary='\n'.join(summaries),
                    limitations=list(dict.fromkeys(limitations)), evidence_scope='visual_only',
                    observation=dict(coverage='sampled_frames', observed_frame_ids=list(frames),
                                     batch_observations=observations),
                    model_frame_receipt_sha256=digest(controls), audio_reviewed=False,
                    continuous_playback_reviewed=False)
        if aesthetic_batches:
            output['aesthetic_batches'] = aesthetic_batches
        if 'staged_draft_beats' in self.context:
            output['staged_draft_review'] = draft_beat_result(self.context, staged_evidence)
        return output

    def cancel(self):
        self.root.mkdir(parents=True, exist_ok=True)
        self._retain('cancelled', b'1')
