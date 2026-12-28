"""Review a server-rendered clip with ordinary production review and shared sampling."""
from copy import deepcopy
import hashlib
import math
import time
from pathlib import Path

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.evaluation_skills import configured_repository, validate_binding
from agent_service.profiles import video_animation_review as visual

from .animation_observation import validate_model_frame_receipt
from .animation_review_gateway import FILM_REVIEW_MAX_SECONDS
from .production_creative_revision import REVIEW_PRIORITIES
from .production_sequence_store import prose, require, sha, source_ref, text
from .visual_sampling_http import FORMAL_SHOT, MAX_MEDIA_BYTES, shot_sampling_layers


SCHEMA = 'video.production-clip-review.v1'
PENDING = {'uploading', 'queued', 'running', 'cancelling'}


def _clip(value):
    keys = {'run_id', 'version_id', 'sha256', 'source_sha256', 'duration_seconds', 'offset_seconds'}
    require(type(value) is dict and set(value) == keys, 'production_clip_review_source_invalid')
    source_ref({key: value[key] for key in ('run_id', 'version_id', 'sha256')})
    sha(value['source_sha256'])
    duration, offset = value['duration_seconds'], value['offset_seconds']
    require(type(duration) in (int, float) and math.isfinite(duration) and 0 < duration <= 92
        and type(offset) in (int, float) and math.isfinite(offset) and 0 <= offset <= 86400,
        'production_clip_review_clock_invalid')
    return deepcopy(value)


def _media_bytes(value, source):
    if isinstance(value, (str, Path)):
        path = Path(value)
        try:
            with path.open('rb') as stream:
                value = stream.read(MAX_MEDIA_BYTES + 1)
        except OSError as error:
            raise ServiceError('production_clip_review_media_unavailable', 409) from error
    require(type(value) is bytes and 0 < len(value) <= MAX_MEDIA_BYTES,
        'production_clip_review_media_size_invalid', 413)
    require(hashlib.sha256(value).hexdigest() == source['sha256'], 'production_clip_review_media_changed', 409)
    return value


def _review_document(document, intent):
    if 'frame_indices' in intent:
        # Decode layers are narrow PTS selectors. The review covers a single
        # clip so a motion finding may cite two different sampled poses.
        observation = document['observation']
        windows = [dict(start_seconds=0, end_seconds=document['media']['duration_seconds'])]
        document = visual.validate_review_input(dict(document, observation=dict(observation, windows=windows)))
    if 'required_visual_checks' not in intent:
        return document
    return visual.validate_review_input(dict(document, required_visual_checks=intent['required_visual_checks']))


class ProductionClipReview:
    def __init__(self, sampling_client, review_gateway, *, evaluation_skills=None):
        require(getattr(review_gateway, 'profile', None) == visual.REVIEW_PACKED_PROFILE,
            'production_clip_review_profile_required', 503)
        self.sampler = sampling_client
        self.reviewer = review_gateway
        self.evaluation_skills = evaluation_skills

    def freeze(self, owner, project_id, operation_id, clip, *, narration, visual_relation, deadline_at,
               baseline=None, required_visual_checks=None, visual_check_scope=None, frame_indices=None,
               independent=False):
        require(type(deadline_at) in (int, float) and math.isfinite(deadline_at)
            and 0 < deadline_at - time.time() <= FILM_REVIEW_MAX_SECONDS, 'production_clip_review_deadline_invalid')
        repository = self.evaluation_skills or configured_repository()
        value = dict(schema=SCHEMA, owner=text(owner), project_id=text(project_id), operation_id=text(operation_id),
            clip=_clip(clip), baseline=_clip(baseline) if baseline is not None else None,
            narration='' if narration == '' else prose(narration, 3500),
            visual_relation=prose(visual_relation, 3500), deadline_at=deadline_at,
            evaluation_skill_binding=validate_binding(repository.freeze('production-review'), expected_skill_id='production-review'))
        # Keep the blind recall free of directing notes. Existing frozen intents
        # replay their original goals, including the original sampling digest.
        if not independent:
            value['review_priorities'] = REVIEW_PRIORITIES
        if frame_indices is not None:
            shot_sampling_layers(frame_indices)
            require(frame_indices[-1] < round(clip['duration_seconds'] * 24)
                    and (baseline is None or all(clip[k] == baseline[k] for k in
                         ('run_id', 'offset_seconds', 'duration_seconds'))), 'production_clip_review_clock_invalid')
            value['frame_indices'] = list(frame_indices)
        if required_visual_checks is not None:
            value['required_visual_checks'] = visual.validate_required_visual_checks(required_visual_checks)
        if visual_check_scope is not None:
            require(required_visual_checks is not None, 'production_clip_review_check_scope_invalid')
            value['visual_check_scope'] = prose(visual_check_scope, 1500)
        value['sha256'] = digest(value)
        return value

    @staticmethod
    def _check_intent(intent):
        require(type(intent) is dict and intent.get('schema') == SCHEMA
            and intent.get('sha256') == digest({key: value for key, value in intent.items() if key != 'sha256'}),
            'production_clip_review_intent_changed', 409)

    @staticmethod
    def _identity(intent, label):
        return digest([intent['owner'], intent['operation_id'], label])[:48]

    def _bound_review(self, intent, clip):
        source = {key: clip[key] for key in ('run_id', 'version_id', 'sha256')}
        return self.reviewer.for_context(intent['owner'], intent['project_id'], source, source_sha256=clip['source_sha256'])

    def advance(self, intent, clip_media, *, baseline_media=None, submit=False):
        """Resume under the original IDs. A coordinator owns the persisted submission grant."""
        self._check_intent(intent)
        require((intent['baseline'] is None) == (baseline_media is None), 'production_clip_review_baseline_required')
        candidates = [('clip', intent['clip'], _media_bytes(clip_media, intent['clip']))]
        if intent['baseline'] is not None:
            candidates.append(('baseline', intent['baseline'], _media_bytes(baseline_media, intent['baseline'])))

        completed = {}
        for label, clip, raw in candidates:
            result = self._advance_clip(intent, label, clip, raw, submit=submit)
            if result['state'] != 'completed':
                return dict(result, target=label)
            completed[label] = result
        return dict(state='completed', clip=completed['clip'], comparison=(
            self._comparison(completed['clip'], completed['baseline']) if 'baseline' in completed else None))

    def _advance_clip(self, intent, label, clip, raw, *, submit):
        owner = intent['owner']
        key = self._identity(intent, label)
        sampling_id = 'clip-sample-' + key
        review_id = 'clip-review-' + key
        source = dict(run_id=clip['run_id'], version_id=clip['version_id'], sha256=clip['sha256'])
        reference = dict(owner=owner, project_id=intent['project_id'], render_id=clip['version_id'],
            production_run_id=clip['run_id'], media_sha256=clip['sha256'], film_sha256=clip['source_sha256'],
            clip_offset_seconds=clip['offset_seconds'])
        goal = ('检查此正式片段的可见构图、因果表达和所供抽帧中可核对的动作。'
            '片段时间从零计，原片起点为 ' + str(clip['offset_seconds']) + ' 秒。'
            '旁白文本供画面语义对照。旁白文本：' + intent['narration'] + '\n画面关系：' + intent['visual_relation'])
        if 'visual_check_scope' in intent:
            goal += ('\n必查画面项的证据范围，片段时间从零计：' + intent['visual_check_scope']
                     + '\n只有范围内的帧可以支持必查画面项的通过或需修正结论。')
        if priorities := intent.get('review_priorities'):
            goal = priorities + '\n' + goal
        policy = dict(clip_id=review_id, goal=goal, source_sha256=clip['source_sha256'],
                      review_profile=self.reviewer.profile)
        if 'frame_indices' in intent:
            policy.update(strategy=FORMAL_SHOT, frame_indices=intent['frame_indices'])
        else:
            policy.update(strategy='formal_legacy', sample_fps=min(3, 23 / clip['duration_seconds']), frame_limit=24)
        # The timeline sampler exports observations only. Both review rounds
        # require the bundle-producing policy, including its media receipt.
        sampled = self.sampler.prepare_media(owner, sampling_id, reference, policy, raw, deadline_at=intent['deadline_at'])
        if sampled['state'] in PENDING:
            return dict(state='sampling', sampling_id=sampling_id, review_id=review_id)
        if sampled['state'] != 'completed':
            return dict(state=sampled['state'], sampling_id=sampling_id, review_id=review_id,
                stop_proven=sampled.get('stop_proven') is True, error=sampled.get('error'))
        require(sampled.get('stop_proven') is True, 'production_clip_review_sampling_stop_unproven', 409)
        profile, document, exported, manifest = self.sampler.export_bundle(owner, sampling_id)
        require(profile == self.reviewer.profile and document['media']['sha256'] == clip['sha256']
            and document['source_sha256'] == clip['source_sha256'] and document['goal'] == goal
            and abs(document['media']['duration_seconds'] - clip['duration_seconds']) <= 1 / 24
            and manifest.get('manifest_sha256') == sampled.get('sampling_manifest_sha256'),
            'production_clip_review_sample_changed', 409)
        if 'frame_indices' in intent:
            actual = [frame['time_seconds'] for frame in document['observation']['frames']]
            require(document['prompt_revision'] == 'visual-temporal-r1'
                and len(actual) == len(intent['frame_indices'])
                and all(abs(t * 24 - n) < 1e-6 for t, n in zip(actual, intent['frame_indices'])),
                'production_clip_review_frame_mismatch', 409)
        files = {name.removeprefix('inputs/'): content for name, content in exported.items() if name.startswith('inputs/')}
        require(files.get(visual.REVIEW_INPUT_NAME) == canonical_bytes(document),
            'production_clip_review_sample_changed', 409)
        if 'required_visual_checks' in intent or 'frame_indices' in intent:
            document = _review_document(document, intent)
            # Keep the original sampling manifest and image bytes. The review has its own frozen input hash.
            files[visual.REVIEW_INPUT_NAME] = canonical_bytes(document)
        reviewer = self._bound_review(intent, clip)
        try:
            job = reviewer.lookup(review_id)
        except ServiceError as error:
            if error.status != 404:
                raise
            if not submit:
                return dict(state='review_ready', sampling_id=sampling_id, review_id=review_id)
            admission = reviewer.prepare_submission(review_id, document, intent['deadline_at'], files,
                evaluation_skill_binding=intent['evaluation_skill_binding'])
            job = admission()
        if job['state'] != 'completed' or job.get('stop_proven') is not True:
            state = 'stopping' if job['state'] == 'completed' else job['state']
            return dict(state=state, sampling_id=sampling_id, review_id=review_id,
                stop_proven=job.get('stop_proven') is True, error=job.get('error'))

        checksum = digest(document)
        result = reviewer.collect(review_id, checksum, document)
        from agent_service.evaluation_skills import check_review_contract
        check_review_contract(result, intent['evaluation_skill_binding'])
        control = reviewer.model_frame_receipt(review_id)
        observation = validate_model_frame_receipt(document, control, files=files)
        offset = clip['offset_seconds']
        frames = {row['frame_id']: dict(row, absolute_seconds=round(offset + row['time_seconds'], 9))
            for row in document['observation']['frames']}
        findings = [dict(issue, absolute_start_seconds=round(offset + issue['start_seconds'], 9),
            absolute_end_seconds=round(offset + issue['end_seconds'], 9),
            frames=[frames[identity] for identity in issue['frame_ids']]) for issue in result['issues']]
        outcome = dict(state='completed', stop_proven=True, offset_seconds=offset, sampling_id=sampling_id,
            review_id=review_id, source=source, input_sha256=checksum, sampling_manifest_sha256=manifest['manifest_sha256'],
            model_frame_receipt_sha256=observation['model_evidence_sha256'],
            evaluation_skill_sha256=intent['evaluation_skill_binding']['sha256'], summary=result['summary'],
            issues=findings, frames=list(frames.values()), limitations=result['limitations'],
            evidence_scope=result['evidence_scope'], audio_reviewed=False, continuous_playback_reviewed=False)
        if 'aesthetics' in result:
            outcome['aesthetics'] = result['aesthetics']
            outcome['aesthetics_skill_sha256'] = intent['evaluation_skill_binding']['aesthetics']['sha256']
        if 'required_visual_checks' in intent:
            outcome['visual_checks'] = visual.validate_visual_checks(
                result.get('visual_checks'), frames, intent['required_visual_checks'])
        return outcome

    def cancel(self, intent):
        """Reconcile cancellation after the coordinator closes its submission gate."""
        self._check_intent(intent)
        owner = intent['owner']
        children = []
        for label in ('clip', 'baseline'):
            clip = intent[label]
            if clip is None:
                continue
            key = self._identity(intent, label)
            sampling_id, review_id = 'clip-sample-' + key, 'clip-review-' + key
            review = self._bound_review(intent, clip)
            children.extend((
                self._cancel_existing(label, 'sampling', sampling_id,
                    lambda: self.sampler.get(owner, sampling_id), lambda: self.sampler.cancel(owner, sampling_id)),
                self._cancel_existing(label, 'review', review_id,
                    lambda: review.status(review_id), lambda: review.cancel_operation(review_id)),
            ))
        stopped = all(child['stop_proven'] for child in children)
        return dict(state='cancelled' if stopped else 'cancelling', stop_proven=stopped, children=children)

    @staticmethod
    def _cancel_existing(target, stage, operation_id, status, cancel):
        child = dict(target=target, stage=stage, operation_id=operation_id)
        try:
            current = status()
        except ServiceError as error:
            if error.status == 404:
                return dict(child, state='absent', stop_proven=True)
            return dict(child, state='unknown', stop_proven=False, error=error.code)
        if current.get('stop_proven') is not True:
            try:
                current = cancel()
            except ServiceError as error:
                return dict(child, state='unknown', stop_proven=False, error=error.code)
        return dict(child, state=current['state'], stop_proven=current.get('stop_proven') is True,
            error=current.get('error'))

    def author_frames(self, intent, outcome, *, count=4, frame_ids=None):
        """Reopen exact approved clip evidence for the author input, with bytes separately."""
        self._check_intent(intent)
        require(type(count) is int and 1 <= count <= 4, 'production_clip_review_author_frames_invalid')
        require(type(outcome) is dict and outcome.get('state') == 'completed',
            'production_clip_review_author_frames_unavailable', 409)
        clip = outcome['clip']
        source = intent['clip']
        key = self._identity(intent, 'clip')
        require(clip['sampling_id'] == 'clip-sample-' + key and clip['review_id'] == 'clip-review-' + key
            and clip['source']['sha256'] == source['sha256'], 'production_clip_review_author_frames_changed', 409)
        profile, document, files, manifest = self.sampler.export_bundle(intent['owner'], clip['sampling_id'])
        document = _review_document(document, intent)
        require(profile == self.reviewer.profile and digest(document) == clip['input_sha256']
            and manifest['manifest_sha256'] == clip['sampling_manifest_sha256'],
            'production_clip_review_author_frames_changed', 409)
        frames = document['observation']['frames']
        if frame_ids is None:
            selected = min(count, len(frames))
            indexes = [len(frames) // 2] if selected == 1 else [
                round(index * (len(frames) - 1) / (selected - 1)) for index in range(selected)]
            chosen = [frames[index] for index in indexes]
        else:
            require(type(frame_ids) is list and 1 <= len(frame_ids) <= count
                and all(type(identity) is str for identity in frame_ids), 'production_clip_review_author_frames_invalid')
            chosen = [frame for frame in frames if frame['frame_id'] in frame_ids]
            require(len(chosen) == len(frame_ids), 'production_clip_review_author_frames_invalid')
        result = []
        for frame in chosen:
            raw = files.get('inputs/' + frame['file_name'])
            require(type(raw) is bytes and raw.startswith(b'\xff\xd8') and raw.endswith(b'\xff\xd9')
                and hashlib.sha256(raw).hexdigest() == frame['sha256'],
                'production_clip_review_author_frames_changed', 409)
            result.append(dict(frame, role='clip', mime_type='image/jpeg', bytes=len(raw), raw=raw,
                absolute_seconds=round(source['offset_seconds'] + frame['time_seconds'], 9)))
        return result

    @staticmethod
    def _comparison(clip, baseline):
        baseline_frames = {round(frame['absolute_seconds'], 6): frame for frame in baseline['frames']}
        aligned = []
        for frame in clip['frames']:
            other = baseline_frames.get(round(frame['absolute_seconds'], 6))
            if other is not None:
                aligned.append(dict(time_seconds=frame['time_seconds'], clip=frame, baseline=other))
        return dict(scope='aligned_sampled_frames_and_independent_findings', baseline=baseline, aligned_frames=aligned)
