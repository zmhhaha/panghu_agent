"""Real formal-film adapters for bounded review and exact-module refinement.

Sampling covers the film's time span, not every frame or its audio. Receipts
retain this limitation; neither playback approval nor speech acceptance is
inferred. Authors keep the original module targets, resources and WikiSkill.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import time
from uuid import uuid4

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles import video_animation_review as visual
from .animation_observation import FORMAL_OVERVIEW_SAMPLE_COUNT, load_bundle, validate_model_frame_receipt
from .gpu_render_client import validate_saved_result
from .hyperframes_film_limits import MAX_SECONDS
from .production_film_context import frozen_shot_objectives
from .production_creative_revision import REVIEW_PRIORITIES, REPAIR_PRIORITIES
from .production_sequence_store import require
from .production_timeline_review import TimelineReview, SERIAL_WINDOW_SECONDS
from .production_refinement_service import time_range_intersects
from .production_review_findings import bind_findings, verification_coverage, verification_results
from .staged_draft_evidence import add_beat_sampling_windows, freeze_draft_beats
from . import production_review_geometry


MAX_USER_CHANGE_PAYLOAD = 12000
CONTINUITY_REVIEW_GOAL_REVISION = 'subtitle-and-continuity-checks-v2'
CONTINUITY_REVIEW_GUIDANCE = (
    '对照切点前后的有序帧，检查主体、路径、方向、进度和时间是否在同一动作中意外重置。'
    '回到前面出现的场景时对照原场景的具体地标和构图。若画面另起例子，检查它是否增加了新的解释，'
    '以及返回主问题时能否沿原参照继续。为可见发现给出具体帧或时间点。切点覆盖不足时记录限制。'
)


class ProductionRefinementDriver:
    """Bind the coordinator to existing FilmCreationWorkflow and review v4.

    The gateway must be the real ``AnimationInputReviewGateway`` (or an admitted
    earlier visual-review gateway). Local film admissions use their durable
    request keys; an uncertain local response can safely be looked up. Missing
    remote review admission is never retried under a different identity.
    """

    def __init__(self, store, film_creation, review_gateway, root, *, review_timeout_seconds=600,
                 sampling_client=None, evaluation_skills=None, timeline_review=False):
        self.store, self.film, self.reviewer = store, film_creation, review_gateway
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        require(getattr(review_gateway, 'profile', None) in {visual.REVIEW_PACKED_PROFILE,
            visual.REVIEW_BATCH_PROFILE, visual.REVIEW_SEQUENCE_PROFILE},
            'production_refinement_review_profile_required', 503)
        require(type(review_timeout_seconds) is int and 30 <= review_timeout_seconds <= 600)
        self.review_timeout = review_timeout_seconds
        self.sampling_client = sampling_client
        self.evaluation_skills = evaluation_skills
        require(type(timeline_review) is bool)
        self.timeline_review = timeline_review

    def authorize(self, owner, project_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)

    def _reviewer(self, context):
        factory = getattr(self.reviewer, 'for_context', None)
        return (factory(context['owner'], context['project_id'], context['source'],
                source_sha256=context['film_sha256'])
            if callable(factory) else self.reviewer)

    def freeze(self, owner, project_id, source, *, selected_findings=False):
        self.authorize(owner, project_id)
        operation = self.film.operation('render', source['version_id'], owner)
        require(not operation.get('git_edit'), 'production_refinement_git_module_provenance_unsupported', 409)
        require(operation['project_id'] == project_id and operation['status'] == 'completed'
            and operation['stop_proven'] is True and not operation['cancel_requested']
            and operation['request']['production_run_id'] == source['run_id'],
            'production_refinement_source_not_completed', 409)
        snapshot = self.film.render_snapshot(operation['id'])
        from .production_corrective_registration import registered_overlays
        overlays = registered_overlays(operation, snapshot)
        checked = validate_saved_result(self.film, owner, operation, snapshot,
            operator_receipt_sha256=operation.get('corrective_receipt_sha256'))
        raw = self.film.video(owner, operation['id'])
        require(hashlib.sha256(raw).hexdigest() == source['sha256'] == checked['sha256']
            and len(raw) == checked['bytes'], 'production_refinement_source_changed', 409)
        request = operation['request']
        require(request['configuration_sha256'] == self.film.readiness().get('configuration_sha256'),
            'production_refinement_configuration_changed', 409)
        from .film_cut_placement import admit_render_cuts, render_cuts
        from .hyperframes_film_project import module_identity
        placements = render_cuts(request)
        with self.store.transaction() as db:
            project = self.store._project(db, owner, project_id)
            # Existing validator verifies semantic inputs, narrations and clock.
            current = dict(request, expected_revision=project['revision'])
            creation = self.film.creation if hasattr(self.film, 'creation') else self.film
            creation._film(db, owner, project_id, current)
            if placements:
                selected = admit_render_cuts(creation, db, owner, project_id, request, placements)
                for index, (_, _, placed) in selected.items():
                    require(operation['assembly_manifest']['sources'][index].get('cut_placement') == placements[index]
                        and snapshot['module_sha256'].get(placed['module_id']) == module_identity(placed),
                        'production_refinement_module_changed', 409)
            revision = project['revision']
            goals = frozen_shot_objectives(request['film'], project)
            # _film checked the render's content digest against this exact adopted project.
            from .whole_film_delivery import freeze
            delivery = freeze(project)
        modules = []
        pose_shots = []
        performance_shots = []
        binding = None
        for version_id in request['module_version_ids']:
            package = self.film.module_package(owner, version_id)
            with self.store.transaction() as db:
                row = db.execute('SELECT operation_id FROM film_module_versions WHERE id=? AND owner=?',
                    (version_id, owner)).fetchone()
                require(row is not None, 'production_refinement_module_missing', 409)
            module_op = self.film.operation('module', row[0], owner)
            require(module_op['status'] == 'completed' and module_op['stop_proven'] is True,
                'production_refinement_module_not_completed', 409)
            original = module_op['request']
            cut_source = placements.get(len(modules))
            if cut_source:
                require(version_id == cut_source['source_version_id'] and digest(package) == cut_source['source_package_sha256']
                    and module_op['id'] == cut_source['source_operation_id']
                    and original['film_sha256'] == cut_source['source_film_sha256'],
                    'production_refinement_module_changed', 409)
            else:
                require(original['film_sha256'] == request['film_sha256']
                    and package['input_document']['target'] == request['module_targets'][len(modules)],
                    'production_refinement_module_changed', 409)
            from .film_pose_library import enabled as pose_enabled
            has_pose = pose_enabled(package['input_document'])
            from .character_motion_review import required_performance
            if required_performance(package['input_document'], original):
                scene = request['film']['scenes'][len(modules)]
                performance_shots.append(dict(index=len(modules), start_seconds=scene['start_seconds'],
                    end_seconds=scene['end_seconds']))
            module_binding = module_op.get('library_binding', original.get('library_binding'))
            if not modules:
                binding = module_binding
            require(binding == module_binding, 'production_refinement_library_mismatch', 409)
            modules.append(dict(version_id=version_id, package_sha256=digest(package),
                module_engine=package['result']['module']['engine'],
                module_sha256=snapshot['module_sha256'][request['module_targets'][len(modules)]['module_id']],
                resource_references=deepcopy(original.get('resource_references', [])),
                resource_authoring=deepcopy(original.get('resource_authoring'))))
            if has_pose:
                index = len(modules) - 1
                scene = request['film']['scenes'][index]
                pose_shots.append(dict(index=index, start_seconds=scene['start_seconds'],
                    end_seconds=scene['end_seconds']))
            for key in ('cross_shot_references', 'layer_manifests', 'production_timeline_sha256', 'art_lock',
                        'art_direction', 'require_online_character'):
                if key in original:
                    modules[-1][key] = deepcopy(original[key])
            if original.get('art_direction', {}).get('components'):
                # An inherited component can change during refinement. Retain
                # the exact offer even when the old request inherited it via
                # base_module_version_id and cannot be used as a base again.
                offer = package['input_document']['constraints']['spatial_rendering']
                modules[-1].update(rendering_choices=deepcopy(offer['choices']),
                                   rendering_qualities=deepcopy(offer['qualities']))
            if cut_source:
                modules[-1].update(cut_placement=deepcopy(cut_source),
                    **{key: deepcopy(original[key]) for key in ('rendering_choices', 'rendering_qualities')
                       if key in original})
        result = dict(source=deepcopy(source), owner=owner, project_id=project_id, expected_revision=revision,
            film=deepcopy(request['film']), film_sha256=request['film_sha256'],
            configuration_sha256=request['configuration_sha256'], module_targets=deepcopy(request['module_targets']),
            module_version_ids=deepcopy(request['module_version_ids']), modules=modules,
            library_binding=deepcopy(binding), snapshot_sha256=snapshot['sha256'],
            review_profile=self.reviewer.profile, review_deadline_at=time.time() + self.review_timeout,
            render_timeout_seconds=request['timeout_seconds'])
        if request.get('production_timeline_sha256'):
            result['production_timeline_sha256'] = deepcopy(
                request['production_timeline_sha256'])
        if pose_shots:
            result['pose_character_shots'] = pose_shots
        if performance_shots:
            from .character_motion_review import VISUAL_MOTION_REVIEW
            result.update(actor_motion_review=VISUAL_MOTION_REVIEW, performance_character_shots=performance_shots)
        if pose_shots or performance_shots or any(module.get('require_online_character') for module in modules):
            # Freeze the wording with this review. Existing sampling intents must replay byte-for-byte.
            from .film_direction import ACTOR_STAGING_REVIEW
            result['actor_staging_review'] = ACTOR_STAGING_REVIEW
        if goals:
            result['shot_objectives'] = goals
        if delivery:
            result['whole_film_delivery'] = delivery
        if len(overlays) == 1:
            result['corrective_overlay'] = deepcopy(overlays[0])
        if len(overlays) > 1:
            result['corrective_overlays'] = deepcopy(overlays)
        result.update(review_goal_revision=CONTINUITY_REVIEW_GOAL_REVISION, subtitles=checked['subtitles'],
                      review_priorities=REVIEW_PRIORITIES, repair_priorities=REPAIR_PRIORITIES,
                      review_viewport={key: checked[key] for key in ('width', 'height', 'fps')})
        with self.store.transaction() as db:
            staged_draft = freeze_draft_beats(db, result, snapshot)
        if self.timeline_review or staged_draft:
            result['review_timeline'] = self._freeze_timeline(result['film'], snapshot)
            result['timeline_batch_seconds'] = SERIAL_WINDOW_SECONDS
            if staged_draft:
                result['staged_draft_beats'] = staged_draft
                result['review_timeline'] = add_beat_sampling_windows(result['review_timeline'], staged_draft)
        require(digest(result['film']) == result['film_sha256'], 'production_refinement_film_changed', 409)
        from agent_service.evaluation_skills import configured_repository, validate_binding
        require(self.reviewer.profile == visual.REVIEW_PACKED_PROFILE,
            'production_refinement_skill_review_profile_required', 503)
        repository = self.evaluation_skills or configured_repository()
        result['evaluation_skill_binding'] = validate_binding(repository.freeze('production-review'),
            expected_skill_id='production-review')
        self._reviewer(result).preflight(result['review_deadline_at'])
        return result

    @staticmethod
    def _freeze_timeline(film, snapshot):
        clock = snapshot['clock']
        fps, frame_count = clock['fps'], clock['frame_count']
        require(type(fps) is int and fps > 0 and type(frame_count) is int and frame_count > 0
            and 'frame_window' not in snapshot, 'production_refinement_timeline_invalid', 409)
        shots = []
        previous = 0
        for scene in film['scenes']:
            start = scene['start_seconds'] * fps
            end = scene['end_seconds'] * fps
            start_frame, end_frame = round(start), round(end)
            require(abs(start - start_frame) <= 1e-5 and abs(end - end_frame) <= 1e-5
                and start_frame == previous < end_frame <= frame_count,
                'production_refinement_timeline_invalid', 409)
            shots.append(dict(shot_id=scene['scene_id'], start_frame=start_frame, end_frame=end_frame))
            previous = end_frame
        require(previous == frame_count and len({shot['shot_id'] for shot in shots}) == len(shots),
            'production_refinement_timeline_invalid', 409)
        from .formal_timeline_windows import frozen_state_windows
        return dict(fps=fps, frame_count=frame_count, shots=shots,
            state_windows=frozen_state_windows(snapshot, shots, fps))

    def _timeline_goal(self, context):
        staging = context.get('actor_staging_review')
        if 'verification_findings' in context:
            return self._verification_goal(context['verification_findings'], context.get('verification_scope'),
                                           actor_staging=bool(staging or context.get('actor_motion_review')))
        goal = ('检查这条完整表达的可见构图、因果清晰度与镜头衔接。只依据提供的有序抽帧指出可核对问题，'
                '不能声称连续播放或听过音频；不因存在限制而编造问题。整片目标：' + context['film']['understanding_goal'])
        if staging and not context.get('actor_motion_review'):
            goal = staging + '\n' + goal
        if motion := context.get('actor_motion_review'):
            spans = '；'.join(f"第{s['index'] + 1}镜 {s['start_seconds']:.3f}–{s['end_seconds']:.3f}秒"
                             for s in context['performance_character_shots'])
            goal = motion + '\n人物表演镜头：' + spans[:1200] + '。\n' + goal
        if context.get('pose_character_shots'):
            spans = '；'.join(f"第{s['index'] + 1}镜 {s['start_seconds']:.3f}–{s['end_seconds']:.3f}秒"
                             for s in context['pose_character_shots'])
            goal += ('\n人物姿态镜头：' + spans[:1200] + '。仅据当前已供样帧检查这些镜头与前后镜的动作朝向、'
                     '持物手和道具归属、接触或放手及动作接续；允许局部入镜。前后状态或接触时刻没有画面证据时'
                     '明确记为证据不足，不推测完整连续运动或因姿态报告存在而判通过。')
        revision = context.get('review_goal_revision')
        if priorities := context.get('review_priorities'):
            goal = priorities + '\n' + goal
        if revision == CONTINUITY_REVIEW_GOAL_REVISION:
            goal = CONTINUITY_REVIEW_GUIDANCE + goal
        if revision in {'subtitle-checks-v1', CONTINUITY_REVIEW_GOAL_REVISION}:
            goal = (production_review_geometry.SUBTITLE_REVIEW_GUIDANCE + goal)[:8000]
        if delivery := context.get('whole_film_delivery'):
            from .whole_film_delivery import review_goal
            goal = review_goal(goal, delivery)
        return goal

    @staticmethod
    def _sampling_source(context):
        return dict(owner=context['owner'], project_id=context['project_id'],
            render_id=context['source']['version_id'], production_run_id=context['source']['run_id'],
            media_sha256=context['source']['sha256'], film_sha256=context['film_sha256'],
            snapshot_sha256=context['snapshot_sha256'])

    @staticmethod
    def _clip_id(state):
        clip_id = state['id']
        return 'formal-' + clip_id if '0' <= clip_id[0] <= '9' else clip_id

    def _timeline_samples(self, key, context, state):
        require('review_timeline' in context, 'production_refinement_timeline_invalid', 409)
        timeline = context['review_timeline']
        owner = context['owner']
        sampling_id = self._sampling_id(key, context, state)
        source = self._sampling_source(context)
        policy = dict(strategy='formal_timeline', clip_id=self._clip_id(state),
            goal=self._timeline_goal(context), source_sha256=context['film_sha256'],
            review_profile=context['review_profile'], timeline=timeline)
        intent = dict(operation_id=sampling_id, source=source, policy=policy,
            deadline_at=context['review_deadline_at'])
        parent = self._review_directory(state, verification='verification_findings' in context,
                                        staged_verification=context.get('staged_verification', False)).parent
        directory = parent / 'timeline-evidence'
        if not directory.exists():
            self._download_timeline_samples(context, parent, directory, intent)
        retained = self._read_timeline_manifest(directory)
        require(retained.get('intent') == intent and retained.get('manifest_sha256') == digest(retained.get('manifest')),
            'production_refinement_sampling_identity_changed', 409)
        return retained['manifest'], self._read_timeline_frames(directory, retained['manifest'], timeline)

    @staticmethod
    def _read_timeline_manifest(directory):
        try:
            value = json.loads((directory / 'manifest.json').read_bytes())
        except (OSError, ValueError) as error:
            raise ServiceError('production_refinement_sampling_identity_changed', 409) from error
        require(type(value) is dict and type(value.get('manifest')) is dict
            and value.get('manifest_sha256') == digest(value['manifest']),
            'production_refinement_sampling_identity_changed', 409)
        return value

    def timeline_review_frame(self, state, frame_id, expected_sha256):
        context = state['context']
        directory = self._review_directory(state).parent / 'timeline-evidence'
        require(directory.is_dir(), 'production_refinement_evidence_frame_not_found', 404)
        retained = self._read_timeline_manifest(directory)
        require(retained['intent']['source'] == self._sampling_source(context)
            and retained['intent']['policy']['timeline'] == context['review_timeline'],
            'production_refinement_sampling_identity_changed', 409)
        for index, frame in enumerate(retained['manifest']['frames']):
            if frame['original']['frame_id'] == frame_id and frame['sha256'] == expected_sha256:
                return self._timeline_frame_bytes(directory, index, frame)
        raise ServiceError('production_refinement_evidence_frame_not_found', 404)

    @staticmethod
    def _timeline_frame_bytes(directory, index, frame):
        try:
            raw = (directory / str(index)).read_bytes()
        except OSError as error:
            raise ServiceError('production_refinement_sampling_identity_changed', 409) from error
        require(len(raw) == frame['bytes'] and hashlib.sha256(raw).hexdigest() == frame['sha256'],
            'production_refinement_sampling_identity_changed', 409)
        return raw

    def _download_timeline_samples(self, context, parent, directory, intent):
        sampler = self.sampling_client
        require(sampler is not None, 'production_refinement_shared_sampling_unavailable', 503)
        parent.mkdir(parents=True, exist_ok=True)
        identity, owner = intent['operation_id'], context['owner']
        source, policy = intent['source'], intent['policy']
        frozen = canonical_bytes(intent)
        path = parent / 'sampling-intent.json'
        try:
            with path.open('xb') as stream:
                stream.write(frozen)
        except FileExistsError:
            require(path.read_bytes() == frozen, 'production_refinement_sampling_identity_changed', 409)
        try:
            sampled = sampler.get(owner, identity)
        except ServiceError as error:
            if error.status != 404:
                raise
            sampled = None
        if sampled is None or sampled['state'] == 'uploading':
            raw = self.film.video(owner, context['source']['version_id'])
            require(hashlib.sha256(raw).hexdigest() == source['media_sha256'],
                'production_refinement_source_changed', 409)
            sampled = sampler.prepare_media(owner, identity, source, policy, raw,
                deadline_at=intent['deadline_at'])
        require(sampled.get('operation_id') == identity and sampled.get('source') == source
            and sampled.get('policy') == policy and sampled.get('deadline_at') == intent['deadline_at'],
            'production_refinement_sampling_identity_changed', 409)
        if sampled['state'] in {'uploading', 'queued', 'running', 'cancelling'}:
            raise ServiceError('production_refinement_sampling_pending', 503)
        require(sampled['state'] == 'completed' and sampled.get('stop_proven') is True,
            sampled.get('error') or 'production_refinement_sampling_failed', 409)
        manifest = sampler.manifest(owner, identity)
        require(manifest.get('manifest_sha256') == sampled.get('sampling_manifest_sha256')
            and manifest.get('policy') == policy
            and manifest.get('source', {}).get('timeline_sha256') == digest(policy['timeline']),
            'production_refinement_sampling_identity_changed', 409)
        rows = sampler.read_frames(owner, identity)
        recorded = manifest.get('frames')
        require(type(recorded) is list and len(recorded) == len(rows) and bool(rows),
            'production_refinement_sampling_identity_changed', 409)
        temporary = parent / ('timeline-preparing-' + str(uuid4()))
        try:
            temporary.mkdir()
            for index, row in enumerate(rows):
                require({key: value for key, value in row.items() if key != 'raw'} == recorded[index]['original'],
                    'production_refinement_sampling_identity_changed', 409)
                (temporary / str(index)).write_bytes(row['raw'])
            self._read_timeline_frames(temporary, manifest, policy['timeline'])
            (temporary / 'manifest.json').write_bytes(canonical_bytes(dict(intent=intent,
                manifest_sha256=digest(manifest), manifest=manifest)))
            try:
                temporary.rename(directory)
            except FileExistsError:
                require(directory.is_dir(), 'production_refinement_sampling_identity_changed', 409)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)

    @staticmethod
    def _read_timeline_frames(directory, manifest, timeline):
        frames = manifest.get('frames')
        require(type(frames) is list and 1 <= len(frames) <= timeline['frame_count'],
            'production_refinement_sampling_identity_changed', 409)
        shots = {shot['shot_id']: shot for shot in timeline['shots']}
        rows, previous = [], -1
        for index, frame in enumerate(frames):
            row = frame['original']
            position = row.get('frame_index')
            shot = shots.get(row.get('shot_id'))
            require(type(position) is int and position > previous and shot is not None
                and shot['start_frame'] <= position < shot['end_frame']
                and row.get('frame_id') == ('timeline-%06d' % position)
                and type(row.get('timestamp_seconds')) in (int, float)
                and abs(row['timestamp_seconds'] - position / timeline['fps']) <= 1e-6,
                'production_refinement_sampling_identity_changed', 409)
            rows.append(dict(row, raw=ProductionRefinementDriver._timeline_frame_bytes(directory, index, frame)))
            previous = position
        return rows

    def _bundle(self, key, context, state):
        # UUID task identity controls the directory; caller text is never a path.
        directory = self._review_directory(state, verification='verification_findings' in context)
        if not directory.exists():
            require(self.sampling_client is not None,
                'production_refinement_shared_sampling_unavailable', 503)
            parent = directory.parent
            parent.mkdir(parents=True, exist_ok=True)
            raw = self.film.video(context['owner'], context['source']['version_id'])
            require(hashlib.sha256(raw).hexdigest() == context['source']['sha256'],
                'production_refinement_source_changed', 409)
            duration = context['film']['total_seconds']
            # Uniform bounded evidence over the entire duration. This is
            # explicitly an overview; it cannot verify unsampled transitions.
            require(0 < duration <= MAX_SECONDS, 'production_refinement_review_duration_budget', 422)
            fps = min(3, FORMAL_OVERVIEW_SAMPLE_COUNT / duration)
            goal = self._timeline_goal(context)
            sampling_id = self._sampling_id(key, context, state)
            source = self._sampling_source(context)
            clip_id = self._clip_id(state)
            policy = dict(strategy='formal_legacy', clip_id=clip_id, goal=goal,
                source_sha256=context['film_sha256'], sample_fps=fps, frame_limit=24,
                review_profile=context['review_profile'])
            intent = dict(operation_id=sampling_id, source=source, policy=policy,
                deadline_at=context['review_deadline_at'])
            intent_path = parent / 'sampling-intent.json'
            if intent_path.exists():
                require(intent_path.read_bytes() == canonical_bytes(intent),
                    'production_refinement_sampling_identity_changed', 409)
            else:
                with intent_path.open('xb') as stream:stream.write(canonical_bytes(intent))
            sampled = self.sampling_client.prepare_media(context['owner'], sampling_id, source, policy, raw,
                deadline_at=context['review_deadline_at'])
            if sampled['state'] in {'uploading', 'queued', 'running', 'cancelling'}:
                raise ServiceError('production_refinement_sampling_pending', 503)
            require(sampled['state'] == 'completed' and sampled.get('stop_proven') is True,
                sampled.get('error') or 'production_refinement_sampling_failed', 409)
            profile, sampled_document, exported, manifest = self.sampling_client.export_bundle(
                context['owner'], sampling_id)
            require(profile == context['review_profile']
                and digest(sampled_document) == hashlib.sha256(exported["inputs/"+visual.REVIEW_INPUT_NAME]).hexdigest()
                and manifest.get('manifest_sha256') == sampled.get('sampling_manifest_sha256'),
                'production_refinement_sampling_identity_changed', 409)
            reference = dict(sampling_operation_id=sampling_id,
                request_sha256=sampled['request_sha256'], manifest_sha256=sampled['sampling_manifest_sha256'],
                source=source, policy=policy)
            ref_path = parent / 'sampling-reference.json'
            if ref_path.exists():
                require(ref_path.read_bytes() == canonical_bytes(reference),
                    'production_refinement_sampling_identity_changed', 409)
            else:
                with ref_path.open('xb') as stream:stream.write(canonical_bytes(reference))
            temporary = parent / ('review-preparing-' + str(uuid4()))
            try:
                temporary.mkdir()
                for name, content in exported.items():
                    target = temporary / name
                    require(target.resolve().is_relative_to(temporary.resolve()),
                        'production_refinement_sampling_identity_changed', 409)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open('xb') as stream:stream.write(content)
                restored_profile, restored_document, _ = load_bundle(temporary)
                require(restored_profile == profile and restored_document == sampled_document,
                    'production_refinement_sampling_identity_changed', 409)
                try:
                    temporary.rename(directory)
                except FileExistsError:
                    require(temporary.resolve().is_relative_to(parent.resolve()),
                        'production_refinement_sampling_identity_changed', 409)
                    shutil.rmtree(temporary)
            except BaseException:
                if temporary.exists():
                    require(temporary.resolve().is_relative_to(parent.resolve()),
                        'production_refinement_sampling_identity_changed', 409)
                    shutil.rmtree(temporary)
                raise
        profile, document, files = load_bundle(directory)
        require(profile == context['review_profile'] == self.reviewer.profile
            and document['media']['sha256'] == context['source']['sha256']
            and document['source_sha256'] == context['film_sha256'],
            'production_refinement_review_input_changed', 409)
        goals = context.get('shot_objectives') or frozen_shot_objectives(context['film'])
        if goals:
            document = visual.validate_review_input(dict(document, shot_objectives=dict(
                joint_plan_version_id=context['film']['joint_plan_version_id'], shots=goals)))
            files[visual.REVIEW_INPUT_NAME] = canonical_bytes(document)
        return document, files

    def _review_directory(self, state, *, verification=False, staged_verification=False):
        base = self.root / state['id']
        if staged_verification:
            return base / 'staged-verification' / 'review'
        return (base / 'verification' if verification else base) / 'review'

    @staticmethod
    def verification_findings(issues, scope=None):
        findings = [
            dict(id=issue['id'], problem=issue['problem'], expected=issue['change_target'],
                 time_seconds=[frame['time_seconds'] for frame in issue['evidence']['frames']])
            for issue in issues
        ]
        ProductionRefinementDriver._verification_goal(findings, scope)
        return findings

    @staticmethod
    def _verification_goal(findings, scope=None, *, actor_staging=False):
        if actor_staging:
            # Stay within the same admission budget as verification_findings.
            prompt = ('仅复核选中问题。尊重明确要求和已建立的连续性，允许等效表演。'
                      '按有序帧核对关节连接、接触碰撞、遮挡层次与自然表演。'
                      '用 resolved-、persists- 或 uncertain- 加原问题 ID 作 issue_id。'
                      '在 problem 记录原时刻附近新帧的观察。缺帧记证据不足，未见不等于解决。选中问题\n')
        else:
            prompt = ('仅复核下列选中问题。对每条问题，若修订版在原证据时间附近抽帧能支持结论，'
                      '用 resolved-、persists- 或 uncertain- 加上原问题 ID 作为 issue_id。'
                      '引用相应的新证据帧，在 problem 写下观察。缺少对应抽帧或无法判断时保留不确定。'
                      '不要将未出现的问题当作已解决。选中问题\n')
        goal = prompt + json.dumps(findings, ensure_ascii=False, separators=(',', ':'))
        if scope:
            goal += ('\n同时查看下列镜头时间范围的实际抽帧。用 summary 简述有两侧抽帧支持的相邻镜头衔接，'
                     '以及在受影响镜头中可见的连续性或共享素材表现，引用帧 ID。将缺少样本的范围写入 limitations。'
                     '优先用 issues 记录本轮选中问题的复核。镜头范围\n'
                     + json.dumps(scope, ensure_ascii=False, separators=(',', ':')))
        require(len(goal) <= 8000, 'production_refinement_verification_input_too_large', 422)
        return goal

    def verification_context(self, context, output, findings, scope=None):
        frozen = dict(context, source=deepcopy(output['source']), snapshot_sha256=output['snapshot_sha256'],
                      review_deadline_at=time.time() + self.review_timeout, verification_findings=findings)
        if scope:
            frozen['verification_scope'] = scope
        frozen.pop('review_timeline', None)
        frozen.pop('timeline_batch_seconds', None)
        frozen.pop('staged_draft_beats', None)
        return frozen

    def staged_verification_context(self, context, output):
        frozen = self.freeze(context['owner'], context['project_id'], output['source'])
        require(frozen.get('staged_draft_beats') and frozen['film_sha256'] == context['film_sha256']
                and frozen['snapshot_sha256'] == output['snapshot_sha256'],
                'staged_draft_binding_invalid', 409)
        if 'timeline_batch_seconds' not in context:
            frozen.pop('timeline_batch_seconds', None)
        if 'whole_film_delivery' not in context:
            frozen.pop('whole_film_delivery', None)
        else:
            require(frozen.get('whole_film_delivery') == context['whole_film_delivery'], 'direction_changed', 409)
        return dict(frozen, staged_verification=True)

    def review_frame(self, state, frame_id, expected_sha256, *, verification=False):
        if not verification and 'review_timeline' in state['context']:
            return self.timeline_review_frame(state, frame_id, expected_sha256)
        directory = self._review_directory(state, verification=verification)
        require(directory.is_dir(), 'production_refinement_evidence_frame_not_found', 404)
        _, document, files = load_bundle(directory)
        source = state['verification_context']['source'] if verification else state['source']
        require(document['media']['sha256'] == source['sha256']
            and document['source_sha256'] == state['context']['film_sha256'],
            'production_refinement_review_input_changed', 409)
        frame = next((row for row in document['observation']['frames'] if row['frame_id'] == frame_id), None)
        require(frame is not None and frame['sha256'] == expected_sha256,
            'production_refinement_evidence_frame_not_found', 404)
        return files[frame['file_name']]

    @staticmethod
    def _associate_findings(issues, document):
        goals = document.get('shot_objectives')
        if not goals:
            return issues
        frames = {row['frame_id']: row['time_seconds'] for row in document['observation']['frames']}
        final_shot_end = goals['shots'][-1]['end_seconds']
        ends_with_objective = final_shot_end >= document['media']['duration_seconds'] - 1 / 48
        for issue in issues:
            evidence = []
            for shot in goals['shots']:
                shot_frames = [frame_id for frame_id in issue['frame_ids']
                    if time_range_intersects(frames[frame_id], frames[frame_id],
                        shot['start_seconds'], shot['end_seconds'],
                        include_end=(ends_with_objective and shot['end_seconds'] == final_shot_end))]
                if shot_frames:
                    evidence.append(dict(scene_id=shot['scene_id'], frame_ids=shot_frames))
            if evidence:
                issue['shot_evidence'] = dict(joint_plan_version_id=goals['joint_plan_version_id'],
                                              shots=evidence)
        return issues

    @staticmethod
    def _sampling_id(key, context, state):
        return 'formal-' + digest(dict(owner=context['owner'], key=key, task=state['id'],
            source=context['source'], snapshot_sha256=context['snapshot_sha256']))[:48]

    @staticmethod
    def validate_request(context, request, *, selected=None):
        """Reject deterministically oversized user input before any allowance.

        The frozen author accepts 16,000 instruction characters. Preserve user
        text exactly and reserve 4,000 characters for later observed issues and
        limitations. This check does not execute a reviewer or create a child.
        """
        require(not any(key in context for key in ('corrective_overlay', 'corrective_overlays')),
            'production_refinement_corrected_source_requires_git_revision', 409)
        state = dict(kind=request['kind'], request=request,
                     review=selected or dict(issues=[], limitations=[]))
        limit = 16000 if selected is not None else MAX_USER_CHANGE_PAYLOAD
        for index in range(len(context['film']['scenes'])):
            try:
                instruction = ProductionRefinementDriver._instruction(context, state, index)
            except ServiceError as error:
                if error.code == 'production_refinement_instruction_too_large':
                    raise ServiceError('production_refinement_user_input_too_large', 422) from None
                raise
            require(len(instruction) <= limit,
                'production_refinement_user_input_too_large', 422)

    @staticmethod
    def _instruction(context, state, index):
        scene = context['film']['scenes'][index]
        final_scene = index == len(context['film']['scenes']) - 1
        film_end = context['film']['scenes'][-1]['end_seconds']
        issues = [row for row in state['review']['issues'] if time_range_intersects(
            row['start_seconds'], row['end_seconds'], scene['start_seconds'], scene['end_seconds'],
            include_end=final_scene)]
        request = state['request']
        from .production_creative_revision import (
            POLICY_REVISION, LOCAL_REPAIR_GUIDANCE, partition_findings, scene_strengths, add_optional_field)
        protect = state.get('creative_revision_policy') == POLICY_REVISION
        if protect and state['kind'] == 'automatic':
            issues, _ = partition_findings(issues)
        items = [row for row in request.get('items') or [] if row['scope']['kind'] == 'whole_film'
            or row['scope']['start_seconds'] < scene['end_seconds']
            and row['scope']['end_seconds'] > scene['start_seconds']]
        if state['kind'] == 'requirements':
            # Extra reviewer findings are retained for the user, never an
            # excuse to widen explicitly scoped paid change requests.
            issues = [issue for issue in issues if any(item['scope']['kind'] == 'whole_film'
                or time_range_intersects(issue['start_seconds'], issue['end_seconds'],
                    item['scope']['start_seconds'], item['scope']['end_seconds'],
                    include_end=item['scope']['end_seconds'] == film_end) for item in items)]
        if 'findings' in request:
            issues = [dict(id=issue['id'], start_seconds=issue['start_seconds'], end_seconds=issue['end_seconds'])
                      for issue in issues]
        task = '本轮只修订一次，保留未受影响的表达，响应确切修改要求；下游保持与当前前任边界一致。'
        task += context.get('repair_priorities', '')
        if 'communication_objective' in scene:
            task += '按 film_context 中本镜的冻结表达目标修改画面，保留对应旁白和画面关系。'
        elif any(row['scene_id'] == scene['scene_id'] for row in context.get('shot_objectives', ())):
            task += '按 scene.communication_objective 中本镜的冻结表达目标修改画面，保留对应旁白和画面关系。'
        payload = dict(task=task,
            user_instruction=request.get('instruction'), requirements=items, observed_issues=issues,
            observation_limitations=state['review']['limitations'])
        instruction = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
        require(len(instruction) <= 16000, 'production_refinement_instruction_too_large', 413)
        if protect:
            add_optional_field(payload, 'local_repair_guidance', LOCAL_REPAIR_GUIDANCE)
            retained = []
            for strength in scene_strengths(state['review'], scene['start_seconds'], scene['end_seconds']):
                if add_optional_field(payload, 'preserve_observed_strengths', retained + [strength]):
                    retained.append(strength)
        if delivery := context.get('whole_film_delivery'):
            from .whole_film_delivery import scene_notes
            for note in scene_notes(delivery, scene['scene_id']):
                if add_optional_field(payload, 'whole_film_direction', note, limit=MAX_USER_CHANGE_PAYLOAD):
                    break
        if protect or delivery:
            instruction = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
        return instruction

    def _refresh_components(self, context, state, index, direction):
        """Follow the exact producing scene across this refinement's completed prefix."""
        upstream = {v: i for i, v in enumerate(context['module_version_ids'][:index])}
        packages, changed = {}, False
        for key, ref in direction['components'].items():
            source_index = upstream.get(ref['version_id'])
            require(source_index is not None, 'direction_component_invalid', 409)
            version_id = state['module_version_ids'][source_index]
            if version_id == ref['version_id']:
                continue
            if version_id not in packages:
                packages[version_id] = self.film.module_package(context['owner'], version_id)
            package = packages[version_id]
            doc = package['input_document']
            require(doc['target'] == context['module_targets'][source_index]
                    and doc['film_context']['film_sha256'] == context['film_sha256']
                    and any(a['id'] == key and a in direction['assets']
                            for a in doc.get('art_direction', {}).get('assets', ())),
                    'direction_component_invalid', 409)
            path = f"modules/{doc['target']['namespace']}/art/{key}.mjs"
            source = package['result']['module']['files'].get(path)
            require(isinstance(source, str) and source.strip(), 'direction_component_missing', 409)
            checksum = hashlib.sha256(source.encode()).hexdigest()
            changed |= checksum != ref['sha256']
            ref.update(version_id=version_id, sha256=checksum)
        return changed

    def _request(self, stage, context, state):
        if stage == 'module':
            child = next(row for row in state['children'] if row['stage'] == stage and row['status'] not in {'completed','failed','cancelled'})
            index = child['index']
            request = dict(expected_revision=context['expected_revision'], film=deepcopy(context['film']),
                film_sha256=context['film_sha256'], current_scene_index=index,
                predecessor_version_id=None if index == 0 else state['module_version_ids'][index - 1],
                target=deepcopy(context['module_targets'][index]), instruction=self._instruction(context, state, index),
                configuration_sha256=context['configuration_sha256'],
                base_module_version_id=context['module_version_ids'][index])
            original = context['modules'][index]
            if index:
                predecessor = context['modules'][index - 1].get('cut_placement')
                if predecessor and state['module_version_ids'][index - 1] == predecessor['source_version_id']:
                    request['predecessor_cut_placement'] = deepcopy(predecessor)
            if 'art_direction' in original:
                request['art_direction'] = deepcopy(original['art_direction'])
            changed = ('art_direction' in request
                       and self._refresh_components(context, state, index, request['art_direction']))
            if original.get('cut_placement') or changed:
                # The old base belongs to a different cut or contains stale
                # immutable art. Re-author with the frozen offer and new sources.
                request.pop('base_module_version_id')
                if changed:
                    require('rendering_choices' in original and 'rendering_qualities' in original,
                            'production_refinement_module_changed', 409)
                request.update({key: deepcopy(original[key]) for key in ('rendering_choices', 'rendering_qualities')
                                if key in original})
            if original['resource_references']:
                request['resource_references'] = deepcopy(original['resource_references'])
            if original.get('art_lock'):
                request['art_lock'] = deepcopy(original['art_lock'])
            if 'require_online_character' in original:
                request['require_online_character'] = original['require_online_character']
            if original.get('cross_shot_references'):
                request['cross_shot_references'] = deepcopy(original['cross_shot_references'])
            if original.get('layer_manifests'):
                request['layer_manifests'] = deepcopy(original['layer_manifests'])
            if original.get('production_timeline_sha256'):
                request['production_timeline_sha256'] = deepcopy(
                    original['production_timeline_sha256'])
            if context['library_binding'] is not None:
                request['library_binding'] = deepcopy(context['library_binding'])
            # Reuse the exact already-generated Manim assets inherited through
            # base_module. Do not silently regenerate a different resource.
            return request
        request = dict(expected_revision=context['expected_revision'], film=deepcopy(context['film']),
            film_sha256=context['film_sha256'], module_version_ids=deepcopy(state['module_version_ids']),
            module_targets=deepcopy(context['module_targets']), production_run_id=context['source']['run_id'],
            timeout_seconds=context.get('render_timeout_seconds', 600),
            configuration_sha256=context['configuration_sha256'])
        if context.get('production_timeline_sha256'):
            request['production_timeline_sha256'] = deepcopy(
                context['production_timeline_sha256'])
        retained = [module['cut_placement'] for index, module in enumerate(context['modules'])
            if 'cut_placement' in module and state['module_version_ids'][index] == module['version_id']]
        if retained:
            from .film_cut_placement import SCHEMA
            if retained[0]['schema'] == SCHEMA:
                request['final_cut_placement'] = deepcopy(retained[0])
            else:
                request['shot_cut_placements'] = deepcopy(retained)
        return request

    def prepare(self, stage, key, context, state):
        if stage == 'staged_verification':
            return TimelineReview(self, key, state['staged_verification_context'], state).prepare()
        if stage == 'review' and 'review_timeline' in context:
            return TimelineReview(self, key, context, state).prepare()
        if stage in {'review', 'verification'}:
            if stage == 'verification':
                context = state['verification_context']
            reviewer = self._reviewer(context)
            document, files = self._bundle(key, context, state)
            deadline = context['review_deadline_at']
            reviewer.preflight(deadline)
            refs = reviewer.upload(document, files)
            options = {}
            if 'evaluation_skill_binding' in context:
                from agent_service.evaluation_skills import validate_binding
                options['evaluation_skill_binding'] = validate_binding(context['evaluation_skill_binding'],
                    expected_skill_id='production-review')
            return digest(document), reviewer.prepare_submission(key, document, deadline, refs, **options)
        request = self._request(stage, context, state)
        if stage == 'module':
            index = request['current_scene_index']
            return digest(request), lambda: self.film.start_module(context['owner'], context['project_id'],
                context['film']['scenes'][index]['scene_id'], request, key)
        return digest(request), lambda: self.film.start_render(context['owner'], context['project_id'], request, key)

    def timeline_review_task_count(self, key, context, state):
        return TimelineReview(self, key, context, state).batch_count()

    def lookup(self, stage, key, context, state):
        if stage == 'staged_verification':
            return TimelineReview(self, key, state['staged_verification_context'], state).lookup()
        if stage == 'review' and 'review_timeline' in context:
            return TimelineReview(self, key, context, state).lookup()
        if stage in {'review', 'verification'}:
            if stage == 'verification':
                context = state['verification_context']
            reviewer = self._reviewer(context)
            try:
                job = reviewer.lookup(key)
            except ServiceError as error:
                if error.code in {'not_found', 'job_not_found'} or error.status == 404:
                    return None
                raise
            job = reviewer.poll(job['job_id'])
            active = job['state'] in {'queued', 'starting', 'running', 'cancelling'}
            status = job['state'] if active else 'completed' if job['state'] == 'completed' else 'cancelled' if job['state'] == 'cancelled' else 'failed'
            receipt = dict(id=job['job_id'], state=status, stop_proven=bool(job.get('stop_proven')), error=None, output=None)
            receipt['stop_proof_sha256'] = digest(job.get('stop_proof')) if receipt['stop_proven'] else None
            if status == 'completed':
                try:
                    document, files = self._bundle(key, context, state)
                    result = reviewer.collect(job['job_id'], digest(document), document)
                    from agent_service.evaluation_skills import check_review_contract
                    check_review_contract(result, context.get('evaluation_skill_binding'))
                    control = reviewer.model_frame_receipt(job['job_id'])
                    observed = validate_model_frame_receipt(document, control, files=files)
                except ServiceError as error:
                    if (stage == 'verification' and receipt['stop_proven']
                            and (error.status < 500 or time.time() >= context['review_deadline_at'])):
                        receipt.update(state='failed', error=error.code)
                        return receipt
                    raise
                aesthetic_result = {}
                if 'aesthetics' in result:
                    aesthetic_result.update(aesthetics=deepcopy(result['aesthetics']),
                        aesthetics_skill_sha256=context['evaluation_skill_binding']['aesthetics']['sha256'])
                    from .production_creative_revision import POLICY_REVISION
                    if state.get('creative_revision_policy') == POLICY_REVISION:
                        aesthetic_result['aesthetic_times'] = {
                            f['frame_id']: f['time_seconds'] for f in document['observation']['frames']}
                if stage == 'verification':
                    receipt['output'] = dict(verification=verification_results(state['review']['issues'],
                        result['issues'], document, context['source'], state['id'],
                        tolerance=1 / context.get('review_viewport', {}).get('fps', 24)),
                        summary=result['summary'], limitations=deepcopy(result['limitations']), observation=observed,
                        model_frame_receipt_sha256=digest(control), **aesthetic_result)
                    if context.get('verification_scope'):
                        receipt['output']['coverage'] = verification_coverage(
                            document, context['verification_scope'], context['source'], state['id'])
                    return receipt
                issues = self._associate_findings(deepcopy(result['issues']), document)
                issues, checks = bind_findings(issues, context, document, state['id'])
                receipt['output'] = dict(issues=issues, summary=result['summary'],
                    evidence_scope=result['evidence_scope'], limitations=deepcopy(result['limitations']),
                    observation=observed, model_frame_receipt_sha256=digest(control),
                    audio_reviewed=False, continuous_playback_reviewed=False, checks=checks, **aesthetic_result)
            elif not active:
                receipt['error'] = 'production_refinement_review_' + job['state']
            return receipt
        try:
            operation = (self.film.module_by_request_key(context['owner'], key) if stage == 'module'
                else self.film.render_by_request_key(context['owner'], key))
        except ServiceError as error:
            if error.status == 404:
                return None
            raise
        active = operation['status'] in {'queued', 'submitting', 'running', 'cancelling'}
        status = operation['status'] if active else 'completed' if operation['status'] == 'completed' else 'cancelled' if operation['status'] == 'cancelled' else 'failed'
        receipt = dict(id=operation['id'], state=status, stop_proven=operation['stop_proven'],
            error=operation.get('error'), output=None)
        if status == 'completed':
            if stage == 'module':
                package = self.film.module_package(context['owner'], operation['version_id'])
                receipt['output'] = dict(version_id=operation['version_id'], package_sha256=digest(package))
            else:
                snapshot = self.film.render_snapshot(operation['id'])
                checked = validate_saved_result(self.film, context['owner'], operation, snapshot)
                raw = self.film.video(context['owner'], operation['id'])
                require(len(raw) == checked['bytes'] and hashlib.sha256(raw).hexdigest() == checked['sha256'],
                    'production_refinement_render_changed', 409)
                receipt['output'] = dict(source=dict(run_id=context['source']['run_id'],
                    version_id=operation['id'], sha256=checked['sha256']), snapshot_sha256=snapshot['sha256'])
        return receipt

    def cancel(self, stage, key, context, state):
        if stage == 'staged_verification' or stage == 'review' and 'review_timeline' in context:
            timeline_context = state['staged_verification_context'] if stage == 'staged_verification' else context
            TimelineReview(self, key, timeline_context, state).cancel()
            return
        if stage in {'review', 'verification'}:
            if stage == 'verification':
                context = state['verification_context']
            sampler = getattr(self, 'sampling_client', None)
            if sampler is not None:
                try:sampler.cancel(context['owner'], self._sampling_id(key, context, state))
                except ServiceError as error:
                    if error.status != 404:raise
            reviewer = self._reviewer(context)
            cancel_operation = getattr(reviewer, 'cancel_operation', None)
            if callable(cancel_operation):
                try:cancel_operation(key)
                except ServiceError as error:
                    if sampler is None or error.status != 404:raise
                return
            job = reviewer.lookup(key)
            reviewer.client.cancel(job['job_id'])
            return
        lookup = self.film.module_by_request_key if stage == 'module' else self.film.render_by_request_key
        try:
            operation = lookup(context['owner'], key)
        except ServiceError as error:
            if error.status == 404:
                return
            raise
        (self.film.cancel_module if stage == 'module' else self.film.cancel_render)(context['owner'], operation['id'])

    def stop_verification_sampling(self, key, context, state):
        sampler = self.sampling_client
        if sampler is None:
            return True
        try:
            receipt = sampler.cancel(context['owner'], self._sampling_id(key, context, state))
        except ServiceError as error:
            if error.status == 404:
                return True
            raise
        return receipt.get('stop_proven') is True
