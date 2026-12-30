"""Run-level resource preparation before any complete-film module authoring.

The shared graph owns scheduling and attempt custody. Existing audio work keeps
its original service; measured recordings are adopted as finished resources.
Only the private Manim adapter can request Cairo execution. Python 2D plans
require an explicitly injected producer and a matching frame consumer.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import time

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_python2d_contract import FRAME_CHUNK, MAX_FRAMES as PYTHON2D_FRAMES
from .audio_store import narration_binding
from .film_authoring_resources import expected_scope
from .generated_image_placement import freeze_placements, validate_placements
from .generated_image_budget import graph_budget, image_budget as resolve_image_budget
from .generated_image_batch import IMAGE, advance_images, image_manifest, scene_ids
from .manim_method_coordinator import authoring_request
from .manim_method_resources import method_resource
from .manim_resource import MAX_DECODED_BYTES
from .production_prefabs import CACHE_PLAN_SCHEMA, prefab_cache_key
from .resource_plan import validate_request, verify_producer
from .speech import inspect_wav


def require(value, code='production_resource_plan_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def audio_node_id(scene_id):
    return 'audio_' + scene_id


def production_plan(value, frozen, *, deadline_at, library_binding=None, audio_mode='narration',
                    image_budget=None):
    """Add recording dependencies unless the run explicitly requests silence."""
    require(value is None or type(value) is dict and set(value) <= {'nodes', 'budget'},
        'production_resource_plan_invalid')
    explicit = value is not None
    value = {} if value is None else deepcopy(value)
    require(type(audio_mode) is str and audio_mode in {'narration', 'silent'})
    silent = audio_mode == 'silent'
    nodes = value.get('nodes', [])
    require(type(nodes) is list and len(nodes) <= 32)
    if silent and not nodes:
        if explicit:
            budget = value.get('budget')
            require(set(value) == {'nodes', 'budget'} and type(budget) is dict
                and set(budget) == {'max_attempts', 'max_attempts_per_node'}
                and all(type(count) is int and 1 <= count <= 32 for count in budget.values())
                and budget['max_attempts_per_node'] <= budget['max_attempts'],
                'production_resource_plan_invalid')
        return None
    scenes = {scene['id']: scene for scene in frozen['scenes']}
    reserved = {audio_node_id(scene_id) for scene_id in scenes}
    used_placements = set()
    for node in nodes:
        require(type(node) is dict and type(node.get('id')) is str and node['id'] not in reserved)
        placement = node.get('placement', {})
        if node.get('producer') == IMAGE:
            from .generated_image_producer import validate_inputs
            require(node.get('kind') == 'image' and node.get('local_timing') == {}
                    and type(node.get('objective')) is str and len(node['objective']) <= 500,
                    'generated_image_plan_invalid')
            node['inputs'] = validate_inputs(node.get('inputs'))
            if node['inputs'].get('postprocess'):
                required = node.get('required_capabilities')
                require(type(required) is list and all(type(cap) is str for cap in required),
                        'generated_image_plan_invalid')
                required.extend(op for op in node['inputs']['postprocess'] if op not in required)
            parent = node['inputs'].get('reference_node_id')
            # Static pixels are independent of narration timing. The stage itself
            # still waits for every adopted recording before dispatch.
            node.setdefault('dependencies', [parent] if parent else [])
            require(node['dependencies'] == ([parent] if parent else []) and
                    (not parent or any(type(n) is dict and n.get('id') == parent
                         and n.get('producer') == IMAGE for n in nodes)), 'image_reference_invalid')
            for row in validate_placements(placement):
                require(row['scene_id'] in scenes and row['placement_id'] not in used_placements,
                        'generated_image_placement_invalid')
                used_placements.add(row['placement_id'])
            continue
        require(type(placement) is dict and type(placement.get('scene_id')) is str
            and placement['scene_id'] in scenes and type(placement.get('start_frame', 0)) is int
            and placement.get('start_frame', 0) >= 0, 'production_resource_placement_invalid')
        node.setdefault('dependencies', [])
        require(type(node['dependencies']) is list, 'production_resource_plan_invalid')
        dependency = audio_node_id(placement['scene_id'])
        if silent:
            require(node.get('producer') != 'verified-recording' and node.get('kind') != 'narration'
                and all(type(name) is str and name not in reserved for name in node['dependencies']),
                'production_resource_silent_recording_conflict')
        elif dependency not in node['dependencies']:
            node['dependencies'].append(dependency)
        if node.get('producer') == 'python2d':
            from .python2d_resource import validate_inputs
            require(node.get('kind') == 'animation' and type(node.get('inputs')) is dict,
                    'python2d_recipe_required')
            node['inputs'].pop('library_binding', None)
            if library_binding is not None:
                node['inputs']['library_binding'] = deepcopy(library_binding)
            validate_inputs(node['inputs'], node.get('local_timing'))
        elif node.get('producer') == 'manim':
            require(node.get('kind') == 'animation' and type(node.get('inputs')) is dict,
                'production_resource_manim_options_invalid')
            options = authoring_request(node['inputs'].get('resource_authoring'), 60)
            require(options['global_start_frame'] == 0, 'production_resource_local_clock_required')
            node['inputs']['resource_authoring'] = options
            # Owned batch metadata replaces any model/user supplied binding.
            node['inputs'].pop('library_binding', None)
            if library_binding is not None:
                node['inputs']['library_binding'] = deepcopy(library_binding)
            timing = dict(fps=24, frame_count=options['frame_count'])
            require(not node.get('local_timing') or node['local_timing'] == timing,
                'production_resource_local_clock_required')
            node['local_timing'] = timing
            guidance = node['inputs'].get('guidance', '')
            require(type(guidance) is str and len(guidance) <= 8000
                and not any(ord(c) < 32 and c not in '\t\r\n' or 0xD800 <= ord(c) <= 0xDFFF for c in guidance),
                'production_resource_guidance_invalid')
            text_budget = sum(len(scenes[key[6:]]['audio_input']['narration'])
                + len(scenes[key[6:]]['audio_input']['spoken_text'])
                for key in node['dependencies'] if type(key) is str and key in reserved)
            require(len(guidance) + text_budget + 1500 * len(node['dependencies']) <= 15000,
                'production_resource_guidance_too_large', 413)
    require(all(sum(scene_id in scene_ids(node) for node in nodes) <= 16
        for scene_id in scenes), 'production_resource_reference_limit', 413)
    if used_placements:
        images = {node['id'] for node in nodes if node['producer'] == IMAGE}
        require(all(node['producer'] == IMAGE or not any(dep in images for dep in node['dependencies'])
                    for node in nodes), 'image_reference_invalid')
        require(all(sum(row['scene_id'] == scene_id for n in nodes if n['producer'] == IMAGE
                        for row in n['placement']['placements']) <= 16 for scene_id in scenes),
                'production_resource_reference_limit', 413)
        limits = resolve_image_budget({} if image_budget is None else {'image_budget': image_budget})
        value.setdefault('budget', graph_budget(limits, len(images), len(nodes) - len(images)))
    for scene_id, scene in scenes.items():
        if silent:
            continue
        nodes.append(dict(id=audio_node_id(scene_id), kind='narration', producer='verified-recording',
            inputs=dict(scene_id=scene_id, input_sha256=narration_binding(scene['audio_input'])),
            dependencies=[], objective='Use the complete original measured narration recording.',
            required_capabilities=['measured-recording'], key_effects=[], local_timing={},
            placement=dict(scene_id=scene_id, start_frame=0)))
    budget = value.get('budget', dict(max_attempts=max(1, len(nodes) - (0 if silent else len(scenes))),
        max_attempts_per_node=1))
    result = validate_request(dict(nodes=nodes, budget=budget, deadline_at=deadline_at))
    for node in result['nodes']:
        if node['producer'] == 'manim':
            require(len(json.dumps(node['key_effects'], ensure_ascii=False))
                + len(node['inputs'].get('guidance', ''))
                + sum(len(scenes[key[6:]]['audio_input']['narration'])
                    + len(scenes[key[6:]]['audio_input']['spoken_text']) + 1500
                    for key in node['dependencies'] if key in reserved) <= 15000,
                'production_resource_guidance_too_large', 413)
    return result


class ManimPlanProducer:
    """Adapter from common resource tasks to the private stopped-Cairo service."""
    def __init__(self, film_creation, owner):
        self.film_creation, self.owner = film_creation, owner
        self.client = getattr(film_creation, 'resource_client', None)

    def capabilities(self):
        require(self.client is not None, 'film_resource_not_admitted', 503)
        self.film_creation.preflight_resources(self.owner)
        return dict(admitted=True, kind='animation', revision='manim-cairo-1',
            capabilities=['manim', 'transparent-png-sequence', 'local-frame-clock'], key_effects=[])

    @staticmethod
    def request(task):
        options = authoring_request(task['inputs']['resource_authoring'], 60)
        require(options['global_start_frame'] == 0
            and task['local_timing'] == dict(fps=24, frame_count=options['frame_count']),
            'production_resource_local_clock_required')
        recordings = []
        for node_id, output in task.get('dependency_outputs', {}).items():
            if output.get('kind') == 'narration' and output.get('producer') == 'verified-recording':
                recordings.append(dict(node_id=node_id, content=output['content'],
                    local_timing=output['local_timing']))
        guidance = task['inputs'].get('guidance', '')
        if recordings:
            guidance += '\nAPP-VERIFIED-NARRATION-DEPENDENCIES\n' + json.dumps(dict(
                timing_scope='complete_recording_measurements_not_word_level_alignment',
                recordings=recordings), ensure_ascii=False, separators=(',', ':'))
            guidance += '\nEND-APP-VERIFIED-NARRATION-DEPENDENCIES\n'
        if task['key_effects']:
            guidance += '\nCreative requirements to implement; attainment remains subject to expression review:\n'
            guidance += json.dumps(task['key_effects'], ensure_ascii=False)
        require(len(guidance) <= 16000, 'production_resource_guidance_too_large', 413)
        result = dict(schema='video.prepared-manim-resource-request.v1', operation_id=task['task_id'],
            project_id=task['project_id'], node_id=task['node_id'], goal=task['objective'],
            guidance=guidance, duration_seconds=options['frame_count'] / 24,
            resource_authoring=options, deadline_at=task['deadline_at'])
        if 'library_binding' in task['inputs']:
            result['library_binding'] = deepcopy(task['inputs']['library_binding'])
        return result

    def _receipt(self, task, view):
        request = self.request(task)
        require(view.get('operation_id') == task['task_id'] and view.get('project_id') == task['project_id']
            and view.get('node_id') == task['node_id'] and view.get('request_sha256') == digest(request),
            'production_resource_producer_binding_mismatch', 502)
        state = view['status'] if view['status'] in {'queued', 'completed', 'failed', 'cancelled'} else 'running'
        result = dict(task_id=task['task_id'], request_sha256=task['request_sha256'],
            status=state, stop_proven=view['stop_proven'])
        if view['status'] == 'completed' and view['stop_proven']:
            result['output'] = dict(content=dict(operation_id=task['task_id'], descriptor=view['descriptor'],
                resource_image=view['resource_image'],
                expression_acceptance='not_assessed',
                key_effects_scope='preserved_creative_requirements_not_achievement'),
                local_timing=deepcopy(task['local_timing']),
                capabilities=['manim', 'transparent-png-sequence', 'local-frame-clock'],
                key_effects=deepcopy(task['key_effects']))
        if view.get('error'):
            result['error'] = view['error']
        return result

    def submit(self, task):
        return self._receipt(task, self.client.start(self.owner, self.request(task)))

    def lookup(self, task):
        try:
            view = self.client.get(self.owner, task['task_id'])
        except ServiceError as error:
            if error.status != 404:
                raise
            return dict(task_id=task['task_id'], request_sha256=task['request_sha256'],
                status='submission_unknown', stop_proven=False, error='resource_reservation_unconfirmed')
        return self._receipt(task, view)

    def cancel(self, task):
        return self._receipt(task, self.client.cancel_reservation(self.owner, self.request(task)))

    def validate_output(self, task, output):
        content = output['content']
        require(content['operation_id'] == task['task_id'], 'production_resource_producer_binding_mismatch', 409)
        envelope = self.client.envelope(self.owner, task['task_id'])
        descriptor, _ = method_resource(envelope, expected_sha256=envelope['sha256'],
            expected_scope=expected_scope(self.owner, task['task_id']),
            image_digest=content['resource_image'].rsplit('@', 1)[1])
        require(descriptor == content['descriptor'] and envelope['request']['global_start_frame'] == 0
            and all(envelope['request'][key] == value for key, value in task['inputs']['resource_authoring'].items()
                if key != 'kind'), 'production_resource_output_changed', 409)
        context = self.film_creation.configuration.get('resource_authoring', {})
        require(context.get('resource_image') == content['resource_image'], 'film_resource_image_changed', 409)
        return True


class ProductionResourceStage:
    def __init__(self, business_store, film_creation, *, ledger=None, producers=None,
                 prefab_store=None, image_reviewer=None, image_producer_options=None):
        from .resource_plan_store import ResourcePlanStore
        self.business, self.film_creation = business_store, film_creation
        self.ledger = ledger or ResourcePlanStore(Path(business_store.path).with_suffix('.resources.sqlite3'))
        self.producers = {} if producers is None else dict(producers)
        self.prefab_store = prefab_store
        self.image_reviewer = image_reviewer
        if image_producer_options is not None:
            from .generated_image_producer import GeneratedImageProducer
            self.producers[IMAGE] = GeneratedImageProducer(images=film_creation.images,
                ledger=self.ledger, **image_producer_options)

    def _producers(self, owner):
        return dict({'manim': ManimPlanProducer(self.film_creation, owner)}, **self.producers)

    def preflight(self, owner, request):
        producers = self._producers(owner)
        manim, python2d = [], []
        for node in request['nodes']:
            if node['producer'] == 'verified-recording':
                continue
            require(node['producer'] in producers, 'resource_plan_producer_unavailable', 503)
            if node['producer'] == IMAGE:
                require(callable(self.image_reviewer) and getattr(self.film_creation, 'images', None),
                        'generated_image_review_unavailable', 503)
                verify_producer(producers[IMAGE].capabilities(), node)
                continue
            require(node['producer'] == 'manim' or (node['producer'] == 'python2d'
                    and callable(getattr(self.film_creation, 'register_python2d_resource', None))),
                    'production_resource_consumer_unavailable', 503)
            verify_producer(producers[node['producer']].capabilities(), node)
            if node['producer'] == 'manim':
                manim.append(node['inputs']['resource_authoring'])
            else:
                from .python2d_resource import validate_inputs
                recipe = validate_inputs(node['inputs'], node['local_timing'])
                preflight = getattr(getattr(producers['python2d'], 'renderer', None), 'preflight', None)
                if preflight is not None:
                    preflight(recipe)
                python2d.append(recipe)
        if python2d:
            from .python2d_resource import MAX_PIXELS
            require(sum(r['width'] * r['height'] * r['frame_count'] for r in python2d) <= MAX_PIXELS,
                    'production_run_resource_budget_exceeded', 413)
        caps = self.film_creation.configuration['runtime_capabilities']
        def image_files(node):
            if node['producer'] != IMAGE:
                return 0
            return 1 + ('depth' in node['inputs'].get('postprocess', ()))

        def python2d_files(nodes):
            # Each group of 8 transparent PNG frames shares one bundle.
            counts = [n['local_timing']['frame_count'] for n in nodes if n['producer'] == 'python2d']
            return sum((count + FRAME_CHUNK - 1) // FRAME_CHUNK + 1 for count in counts) + bool(counts)

        for scene_id in {s for node in request['nodes'] for s in scene_ids(node)}:
            selected = [node['inputs']['resource_authoring'] for node in request['nodes']
                if node['producer'] == 'manim' and node['placement']['scene_id'] == scene_id]
            local = [n for n in request['nodes'] if scene_id in scene_ids(n)]
            count = sum(image_files(n) for n in local) + python2d_files(local)
            require(sum(row['frame_count'] + 1 for row in selected) + (1 if selected else 0) + count <= 64,
                'production_run_resource_module_budget_exceeded', 413)
        require(sum(row['width'] * row['height'] * row['frame_count'] * 4 for row in manim) <= MAX_DECODED_BYTES
            and sum(row['frame_count'] + 1 for row in manim) + (2 if manim else 0) + len(caps['assets'])
            + sum(image_files(n) for n in request['nodes']) + python2d_files(request['nodes']) <= 128,
            'production_run_resource_budget_exceeded', 413)

        # The standalone pilot has no business store and keeps its own pixel ceiling.
        if python2d and self.business is not None:
            require(sum(r['frame_count'] for r in manim + python2d) <= PYTHON2D_FRAMES,
                    'production_run_resource_budget_exceeded', 413)

    def ensure(self, run):
        registration = run['resource_plan_registration']
        if registration['status'] == 'registered':
            try:
                view = self.ledger.get(run['owner'], registration['operation_id'])
            except ServiceError as error:
                if error.status != 404:
                    raise
                raise ServiceError('production_resource_ledger_missing', 503) from None
        else:
            view = self.ledger.create(run['owner'], run['project_id'], registration['operation_id'], run['resource_plan'])
        require(view['project_id'] == run['project_id'] and view['operation_id'] == run['id']
            and view['request_sha256'] == registration['request_sha256'],
            'production_resource_plan_binding_changed', 409)
        registration['status'] = 'registered'
        return view

    def validate_timing(self, run):
        rows = {row['scene_id']: row for row in run['film']['scenes']}
        for node in run['resource_plan']['nodes']:
            if node['producer'] == 'verified-recording':
                continue
            placement = node['placement']
            if node['producer'] == IMAGE:
                freeze_placements(run, placement, 'pending')
                continue
            row = rows[placement['scene_id']]
            frames = node['local_timing'].get('frame_count')
            require(type(frames) is int and frames > 0
                and placement.get('start_frame', 0) + frames <= round((row['end_seconds'] - row['start_seconds']) * 24),
                'production_resource_clock_outside_scene', 409)

    def _workflow(self, owner):
        from .resource_plan_workflow import ResourcePlanWorkflow
        return ResourcePlanWorkflow(self.ledger, producers=self._producers(owner))

    @staticmethod
    def _batch_nodes(run, view):
        scope = run.get('production_scope') or {}
        authorized = scope.get('authorized_indices')
        if authorized is None or len(authorized) == len(run['items']):
            return None
        scenes = {run['items'][i]['scene_id'] for i in authorized}
        nodes = view['nodes']
        needed = {key for key, row in nodes.items()
                  if row['definition']['producer'] == 'verified-recording'
                  or scene_ids(row['definition']) & scenes}
        pending = list(needed)
        while pending:
            for dep in nodes[pending.pop()]['definition']['dependencies']:
                if dep not in needed:
                    needed.add(dep)
                    pending.append(dep)
        return needed

    def advance(self, run, *, admit=True):
        require(run['resource_plan_registration']['status'] == 'registered', 'production_resource_plan_not_registered', 409)
        if run.get('resource_batch_deadline'):
            self.ledger.extend_batch(run['owner'], run['id'], run.pop('resource_batch_deadline'))
        permitted = self._batch_nodes(run, self.ledger.get(run['owner'], run['id']))
        silent = run.get('audio_mode') == 'silent'
        for item, frozen in zip(run['items'], run['frozen']['scenes']):
            if silent:
                require(item.get('audio_status') == 'not_requested'
                    and type(item.get('audio_seconds')) in {int, float} and item['audio_seconds'] == 0
                    and all(item.get(key) is None for key in
                        ('audio_operation_id', 'audio_version_id', 'audio_sha256')),
                    'production_resource_silent_recording_conflict', 409)
                continue
            if not item['audio_version_id']:
                continue
            audio = self.business.audio_version(run['owner'], item['audio_version_id'])
            info = inspect_wav(audio['data'])
            require(audio['project_id'] == run['project_id'] and audio['scene_id'] == item['scene_id']
                and audio['input_sha256'] == narration_binding(frozen['audio_input'])
                and audio['narration'] == frozen['audio_input']['narration']
                and audio['settings'] == frozen['audio_input']['settings']
                and audio['sha256'] == item['audio_sha256'] == hashlib.sha256(audio['data']).hexdigest()
                and info.duration_seconds == item['audio_seconds'], 'production_run_audio_binding_mismatch', 409)
            output = dict(content=dict(scene_id=item['scene_id'], audio_version_id=audio['id'],
                audio_sha256=audio['sha256'], input_sha256=audio['input_sha256'],
                narration=frozen['audio_input']['narration'],
                spoken_text=frozen['audio_input']['spoken_text'],
                text_scope='bound_narration_input_not_asr_transcript'),
                local_timing=dict(duration_seconds=info.duration_seconds, sample_rate=info.sample_rate,
                    sample_count=info.frame_count), capabilities=['measured-recording'], key_effects=[])
            self.ledger.adopt(run['owner'], run['id'], audio_node_id(item['scene_id']), output,
                'recording-' + audio['id'])
        if silent or all(item['audio_version_id'] for item in run['items']):
            if admit and self.prefab_store is not None:
                self._reuse_prefabs(run, self.ledger.get(run['owner'], run['id']), permitted)
            workflow = self._workflow(run['owner'])
            if any(n['producer'] == IMAGE for n in run['resource_plan']['nodes']):
                view = advance_images(self, run, workflow, permitted, admit)
                if permitted is None or view.get('image_pause') or view['status'] == 'reviewing':
                    return view
            elif permitted is None:
                return workflow.advance(run['owner'], run['id'], admit=admit)
            else:
                view = workflow.advance(run['owner'], run['id'], admit=admit, permitted=permitted)
            # Only the authorized subgraph can be handed to the module author.
            # Keep the full ledger intact for later batches.
            batch = {key: value for key, value in view['nodes'].items() if key in permitted}
            if (not view.get('cancel_requested') and view['stop_proven']
                    and all(row['status'] == 'completed' for row in batch.values())):
                return dict(view, nodes=batch, status='completed')
            return view
        return self.ledger.get(run['owner'], run['id'])

    def cancel(self, run):
        require(run['resource_plan_registration']['status'] == 'registered', 'production_resource_plan_not_registered', 409)
        self.ledger.cancel(run['owner'], run['id'])
        return self._workflow(run['owner']).advance(run['owner'], run['id'])

    def module_references(self, run, view):
        from .resource_placement import freeze_manim_placement
        require(view['status'] == 'completed' and view['stop_proven'], 'production_resources_not_ready', 409)
        self._register_prefabs(run, view)
        result = {item['scene_id']: [] for item in run['items']}
        manifest = image_manifest(run, view)
        if manifest:
            run.update(image_manifest=manifest, image_manifest_sha256=digest(manifest))
            for scene_id in {p['scene_id'] for item in manifest['images'] for p in item['candidate']['placements']}:
                result[scene_id].append(dict(kind='image', manifest_sha256=run['image_manifest_sha256']))
        rows = {row['scene_id']: row for row in run['film']['scenes']}
        for node in view['nodes'].values():
            definition, output = node['definition'], node['output']
            if definition['producer'] in {'verified-recording', IMAGE}:
                continue
            if definition['producer'] == 'python2d':
                from .python2d_resource import placement_for
                source = self._producers(run['owner']).get('python2d')
                require(source is not None and callable(getattr(self.film_creation, 'register_python2d_resource', None)),
                        'production_resource_consumer_unavailable', 503)
                placement = definition['placement']
                row = rows[placement['scene_id']]
                request = node['task']
                require(request['project_id'] == run['project_id'] and request['owner'] == run['owner']
                        and request['operation_id'] == node.get('reused_from_operation_id', run['id'])
                        and request['node_id'] == definition['id']
                        and request['task_id'] == output['source_task_id'],
                        'production_resource_producer_binding_mismatch', 409)
                verified = {key: output[key] for key in ('content', 'local_timing', 'capabilities', 'key_effects')}
                require(source.validate_output(request, verified) is True, 'resource_plan_output_unverified', 502)
                frozen = placement_for(verified['content']['descriptor'], placement.get('start_frame', 0),
                                       row, run['film']['total_seconds'])
                self.film_creation.register_python2d_resource(source, request, verified, frozen,
                                                              output['resource_version_id'], definition=definition)
                result[placement['scene_id']].append(dict(resource_version_id=output['resource_version_id'],
                                                          placement=frozen))
                continue
            require(definition['producer'] == 'manim', 'production_resource_consumer_unavailable', 503)
            content = output['content']
            source = self._producers(run['owner'])['manim']
            source.validate_output(node['task'], {key: output[key]
                for key in ('content', 'local_timing', 'capabilities', 'key_effects')})
            envelope = source.client.envelope(run['owner'], content['operation_id'])
            self.film_creation.register_prepared_resource(run['owner'], run['project_id'], output, envelope)
            placement = definition['placement']
            row = rows[placement['scene_id']]
            first = round(row['start_seconds'] * 24) + placement.get('start_frame', 0)
            frozen = freeze_manim_placement(content['descriptor'], start_frame=first,
                project_frame_count=round(run['film']['total_seconds'] * 24))
            require(first + frozen['frame_count'] <= round(row['end_seconds'] * 24),
                'production_resource_clock_outside_scene', 409)
            result[placement['scene_id']].append(dict(resource_version_id=output['resource_version_id'], placement=frozen))
        return result

    @staticmethod
    def _prefab_keys(run, view):
        definitions = {row['definition']['id']: row['definition']
            for row in view['nodes'].values()}
        items = {item['scene_id']: item for item in run['items']}

        def identity(definition):
            if definition['producer'] == 'verified-recording':
                item = items.get(definition.get('inputs', {}).get('scene_id'))
                return 'imported', item.get('audio_sha256') if item else None
            return 'generated', None

        identities = {key: identity(definition)
            for key, definition in definitions.items()}
        keys = {}

        def cache_key(node_id):
            if node_id in keys:
                return keys[node_id]
            definition = definitions[node_id]
            dependencies = {dependency: cache_key(dependency)
                for dependency in definition['dependencies']}
            identity_source, source_sha = identities[node_id]
            keys[node_id] = prefab_cache_key(definition, dependencies,
                identity_source, source_sha)
            return keys[node_id]

        return identities, cache_key

    def _reuse_prefabs(self, run, view, permitted):
        _, cache_key = self._prefab_keys(run, view)
        for key, node in view['nodes'].items():
            if (node['status'] != 'queued' or node['definition']['producer'] not in ('manim', 'python2d')
                    or (permitted is not None and key not in permitted)
                    or any(view['nodes'][dep]['status'] != 'completed'
                           for dep in node['definition']['dependencies'])):
                continue
            existing = self.prefab_store.find(run['owner'], run['project_id'], cache_key(key))
            if existing:
                producer = self._producers(run['owner'])[node['definition']['producer']]
                self.ledger.reuse_verified(run['owner'], run['id'], key, existing['output'],
                    producer.capabilities(), producer)

    def _register_prefabs(self, run, view):
        if self.prefab_store is None:
            return
        identities, cache_key = self._prefab_keys(run, view)
        plan = []
        for node in view['nodes'].values():
            definition, output = node['definition'], node.get('output')
            if output is None or definition['producer'] == IMAGE:
                continue
            identity_source, source_sha = identities[definition['id']]
            dependencies = {dependency: cache_key(dependency)
                for dependency in definition['dependencies']}
            attempts = node.get('attempts') or []
            times = [attempt['updated_at'] for attempt in attempts
                if type(attempt.get('updated_at')) in (int, float)]
            built_at = max(times) if times else run.get('created_at', 1.0)
            if type(built_at) not in (int, float) or built_at <= 0:
                built_at = 1.0
            completed = next((attempt for attempt in reversed(attempts)
                if attempt.get('status') == 'completed'), None)
            wall_seconds = 0.0
            if completed is not None:
                started = completed.get('created_at')
                finished = completed.get('updated_at')
                if type(started) in (int, float) and type(finished) in (int, float):
                    wall_seconds = max(0.0, finished - started)
            rebuild = (['source_changed', 'timeline_changed']
                if definition['producer'] == 'verified-recording' else
                ['inputs_changed', 'producer_changed', 'dependencies_changed'])
            fields = {key: output[key] for key in
                ('content', 'local_timing', 'capabilities', 'key_effects')}
            node_cache_key = cache_key(definition['id'])
            existing = self.prefab_store.find(run['owner'], run['project_id'],
                node_cache_key)
            if existing is not None:
                require(existing.get('output') == fields,
                    'production_prefab_changed', 409)
                plan.append(dict(node_id=definition['id'],
                    kind=definition['kind'], producer=definition['producer'],
                    cache_key=node_cache_key, hit=True,
                    prefab_id=existing.get('id')))
                continue
            request = dict(definition=definition,
                output=fields,
                dependencies=dependencies, identity_source=identity_source,
                source_sha256=source_sha, rebuild_conditions=rebuild,
                built_at=built_at,
                composition_quality=dict(status='pending',
                    notes='resource custody and basic checks; expression acceptance not assessed'),
                cost=dict(wall_seconds=wall_seconds, cost_micros=0))
            recorded = self.prefab_store.record(run['owner'], run['project_id'], request,
                'p:' + digest(dict(run_id=run['id'], node_id=definition['id'])))
            plan.append(dict(node_id=definition['id'],
                kind=definition['kind'], producer=definition['producer'],
                cache_key=node_cache_key, hit=False,
                prefab_id=(recorded.get('prefab') or {}).get('id')))
        run['prefab_cache_plan'] = dict(schema=CACHE_PLAN_SCHEMA, nodes=plan,
            hits=sum(1 for row in plan if row['hit']),
            misses=sum(1 for row in plan if not row['hit']))
