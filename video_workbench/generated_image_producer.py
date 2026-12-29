"""One bounded txt2img-proxy operation per pass, using the resource ledger for recovery."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re

import httpx

from agent_service.contracts import ServiceError, digest
from .generated_image_store import inspect_png
from . import generated_image_processing as processing
from .resource_plan import identifier, require, text, verify_producer
from .speech import _origin_prefix

_INTERNAL = 'http://txt2img-proxy.txt2img.svc.cluster.local:8000'
_CAPABILITIES = ('generated-image', 'static-png', 'reference-edit')
_JOB = re.compile(r'[0-9a-f]{32}')
_SHA = re.compile(r'[0-9a-f]{64}')
_FIELDS = {'prompt', 'width', 'height', 'steps', 'seed', 'reference_sha256', 'reference_node_id', 'postprocess'}


def options_from_env():
    """Enable only the private proxy, with a separately mounted API credential."""
    if os.environ.get('VIDEO_GENERATED_IMAGES') != '1':
        return None
    return dict(base_url=_INTERNAL, token_file=os.environ.get('VIDEO_IMAGE_API_TOKEN_FILE', ''),
                postprocess=os.getenv('VIDEO_IMAGE_POSTPROCESS') == '1',
                revision=os.environ.get('VIDEO_IMAGE_WORKFLOW_REVISION', ''))


def validate_inputs(inputs):
    """Return the canonical generation fields. Raw uploads, URLs and paths are never accepted."""
    require(type(inputs) is dict and not set(inputs) - _FIELDS, 'image_inputs_invalid')
    text(inputs.get('prompt'), 1000)
    values = dict({'width': 512, 'height': 512, 'seed': 42, 'steps': 25}, **inputs)
    require(all(type(values[k]) is int and 256 <= values[k] <= 1344 and values[k] % 32 == 0
                for k in ('width', 'height')) and values['width'] * values['height'] <= 1048576,
            'image_dimensions_invalid')
    require(type(values['seed']) is int and 0 <= values['seed'] < 2**31
        and type(values['steps']) is int and 1 <= values['steps'] <= 40, 'image_inputs_invalid')
    if 'reference_node_id' in values:
        identifier(values['reference_node_id'])
        require('reference_sha256' not in values, 'image_reference_invalid')
    if 'reference_sha256' in values:
        require(type(values['reference_sha256']) is str and _SHA.fullmatch(values['reference_sha256']),
                'image_reference_invalid')
    if 'postprocess' in values:
        processing.validate_actions(values)
    return values


def _reference(task, values):
    ref_id = values.get('reference_node_id')
    if not ref_id:
        return values.get('reference_sha256')
    source = task['dependency_outputs'].get(ref_id)
    require(source and source.get('owner') == task['owner'] and source.get('project_id') == task['project_id']
        and source.get('kind') == 'image' and source.get('producer') == 'generated-image'
        and source.get('content_sha256') == digest(source.get('content')), 'image_reference_invalid')
    sha = source['content'].get('sha256')
    require(type(sha) is str and _SHA.fullmatch(sha), 'image_reference_invalid')
    return sha


def _generation(task, values):
    extra = (dict(postprocess=values['postprocess'], processing_revision=processing.REVISION)
             if values.get('postprocess') else {})
    return digest(dict(owner=task['owner'], project_id=task['project_id'], revision=task['producer_revision'],
        reference_sha256=_reference(task, values), **extra,
        **{k: values[k] for k in ('prompt', 'width', 'height', 'seed', 'steps')}))


def _output(task, info, **source):
    return dict(content=dict(**info, generation_sha256=_generation(task, validate_inputs(task['inputs'])),
            expression_acceptance='not_assessed', **source),
        local_timing={}, capabilities=[*_CAPABILITIES, *source.get('postprocess', ())],
        key_effects=list(task['key_effects']))


def _request_id(task):
    # The ledger's immutable digest includes owner, project, attempt UUID, inputs and dependencies.
    return 'video-image-' + task['request_sha256']


class GeneratedImageProducer:
    def __init__(self, *, images, ledger, base_url='', token_file='', revision='', transport=None,
                 postprocess=False):
        self.images, self.ledger = images, ledger
        self.postprocess = postprocess
        self.base_url, self.token_file, self.revision = base_url, token_file, revision
        self.transport = transport

    def _settings(self):
        try:
            base = _origin_prefix(self.base_url)
            identifier(self.revision)
            if base != _INTERNAL and not base.startswith('https://'):
                raise ValueError()
            with Path(self.token_file).open('rb') as source:
                token = source.read(512).decode('ascii').strip()
            if not re.fullmatch(r'[!-~]{32,256}', token):
                raise ValueError()
            return base + '/v1/images/jobs', token
        except (ServiceError, OSError, TypeError, ValueError):
            raise ServiceError('image_producer_unconfigured', 503) from None

    def capabilities(self):
        try:
            self._settings()
        except ServiceError:
            return dict(admitted=False, kind='image', revision='disabled', capabilities=[], key_effects=[])
        ops = processing.OPERATIONS if self.postprocess else ()
        return dict(admitted=True, kind='image', revision=self.revision,
                    capabilities=[*_CAPABILITIES, *ops], key_effects=[])

    def _context(self, task):
        plan = self.ledger.get(task['owner'], task['operation_id'])
        node = plan['nodes'][task['node_id']]
        require(node['task'] == task and plan['project_id'] == task['project_id']
            and task['kind'] == 'image' and task['producer'] == 'generated-image' and task['local_timing'] == {}
            and task['request_sha256'] == digest({k: v for k, v in task.items() if k != 'request_sha256'}),
            'image_task_binding_mismatch', 409)
        stopping = plan['cancel_requested'] or self.ledger.clock() >= plan['deadline_at']
        receipt = node['attempts'][-1].get('receipt', {})
        return receipt, stopping

    def _reference_bytes(self, task, values):
        sha = _reference(task, values)
        if sha:
            if 'reference_sha256' in values:
                require(self.images.is_adopted(task['owner'], task['project_id'], sha),
                        'image_reference_not_adopted', 409)
            data = self.images.read(task['owner'], task['project_id'], sha)
            require(len(data) <= 4 * 1024 * 1024 and hashlib.sha256(data).hexdigest() == sha,
                    'image_reference_invalid')
            info = inspect_png(data)
            require(max(info['width'], info['height']) <= 1536, 'image_reference_invalid')
            return data

    def _payload(self, task, values):
        require(task['producer_revision'] == self.revision, 'image_producer_revision_changed', 409)
        payload = {k: values[k] for k in ('prompt', 'width', 'height', 'seed', 'steps')}
        data = self._reference_bytes(task, values)
        if data:
            payload['image_base64'] = base64.b64encode(data).decode('ascii')
        return dict(payload, request_id=_request_id(task))

    def _adopted(self, owner, project_id, generation):
        # The manifest, candidate review and original PNG are all rechecked. Never
        # treat an arbitrary project file or a successful GPU job as approval.
        with self.images.business.transaction() as db:
            self.images.business._project(db, owner, project_id)
            row = db.execute("""SELECT sha256, manifest FROM generated_image_adoptions
                WHERE owner=? AND project_id=? AND EXISTS (
                    SELECT 1 FROM json_each(manifest, '$.images') AS item
                    WHERE json_extract(item.value, '$.candidate.generation_sha256')=?)
                ORDER BY adopted_at DESC, sha256 LIMIT 1""", (owner, project_id, generation)).fetchone()
        if row is None:
            return None
        checksum, raw = row
        manifest = json.loads(raw)
        require(digest(manifest) == checksum and manifest['project_id'] == project_id,
                'image_cached_manifest_changed', 409)
        item = next(i for i in manifest['images'] if i['candidate'].get('generation_sha256') == generation)
        candidate = item['candidate']
        require(item['review']['passed'] is True and item['review']['candidate_sha256'] == digest(candidate),
                'image_cached_review_changed', 409)
        info = inspect_png(self.images.read(owner, project_id, candidate['png']['sha256']))
        require(info == candidate['png'], 'image_cached_png_changed', 409)
        extra = {k: candidate[k] for k in ('postprocess', 'depth_png') if k in candidate}
        if 'depth_png' in extra:
            depth = extra['depth_png']
            require(item['review'].get('depth_sha256') == depth['sha256']
                    and inspect_png(self.images.read(owner, project_id, depth['sha256'])) == depth,
                    'image_cached_png_changed', 409)
        return info, identifier(candidate['operation_id']), checksum, extra

    def reuse(self, owner, operation_id, node_id):
        """Before a claim, adopt a verified project PNG without reserving a paid attempt."""
        plan = self.ledger.get(owner, operation_id)
        node = plan['nodes'][node_id]
        definition = node['definition']
        if (plan['cancel_requested'] or self.ledger.clock() >= plan['deadline_at']
                or node['status'] != 'queued' or node['attempts'] or definition['local_timing']
                or definition['producer'] != 'generated-image' or not self.capabilities()['admitted']):
            return False
        verify_producer(self.capabilities(), definition)
        dependencies = {key: plan['nodes'][key]['output'] for key in definition['dependencies']}
        if any(output is None for output in dependencies.values()):
            return False
        task = dict(definition, owner=owner, project_id=plan['project_id'],
                    producer_revision=self.revision, dependency_outputs=dependencies)
        values = validate_inputs(task['inputs'])
        self._reference_bytes(task, values)
        hit = self._adopted(owner, plan['project_id'], _generation(task, values))
        if not hit:
            return False
        info, source, manifest, extra = hit
        require(processing.dimensions(info, values) and values.get('postprocess') == extra.get('postprocess')
                and ('depth' in values.get('postprocess', ())) == ('depth_png' in extra),
                'image_cached_png_changed', 409)
        output = _output(task, info, operation_id=source, reused_manifest_sha256=manifest, **extra)
        self.ledger.adopt(owner, operation_id, node_id, output, 'image-reuse-' + digest([node_id, output]))
        return True

    def _fetch(self, path='', *, body=None, png=False):
        base, token = self._settings()
        with httpx.Client(transport=self.transport, timeout=15, follow_redirects=False, trust_env=False,
                headers={'Authorization': 'Bearer ' + token, 'Accept-Encoding': 'identity'}) as client:
            with client.stream('POST' if body else 'GET', base + path, json=body) as response:
                if body and response.status_code == 409:
                    raise ServiceError('image_request_conflict', 409)
                mime = 'image/png' if png else 'application/json'
                require(response.status_code == (202 if body else 200)
                    and response.headers.get('content-type', '').split(';')[0] == mime
                    and response.headers.get('content-encoding', 'identity') == 'identity',
                    'image_proxy_unavailable', 502)
                data = bytearray()
                for block in response.iter_bytes():
                    require(len(data) + len(block) <= (6 * 1024 * 1024 if png else 16384),
                            'image_response_too_large', 502)
                    data.extend(block)
                return bytes(data) if png else json.loads(data)

    def _advance(self, task, *, cancel=False):
        previous, stopping = self._context(task)
        cancel = cancel or stopping
        key = previous.get('job_id')
        if 'processing' in previous:
            def finish(primary, extra):
                return _output(task, primary, operation_id=task['task_id'], request_id=_request_id(task),
                               job_id=key, **extra)
            return processing.advance(self, task, previous, cancel, finish)
        receipt = dict(task_id=task['task_id'], request_sha256=task['request_sha256'],
            request_id=_request_id(task), job_id=key, status='cancelling' if cancel else 'submission_unknown',
            stop_proven=False)
        if cancel and not key:
            # There is no cancellation or lookup-by-request endpoint. Never start work to cancel it.
            return dict(receipt, error='image_stop_unproven')
        if previous.get('image_sha256'):
            receipt['image_sha256'] = previous['image_sha256']
        try:
            values = validate_inputs(task['inputs'])
            if values.get('postprocess') and not self.postprocess and not key:
                return dict(receipt, status='failed', stop_proven=True, error='image_postprocess_disabled')
            if key:
                require(_JOB.fullmatch(key) and previous.get('request_id') == _request_id(task),
                        'image_job_binding_mismatch')
                job = self._fetch('/' + key)
            else:
                # POST is an idempotent replay of exactly the original reservation after a lost ack.
                payload = self._payload(task, values)
                if self._context(task)[1]:
                    return dict(receipt, status='cancelling', error='image_stop_unproven')
                job = self._fetch(body=payload)
            require(type(job) is dict and job.get('request_id') == _request_id(task)
                and type(job.get('job_id')) is str and _JOB.fullmatch(job['job_id'])
                and (not key or job['job_id'] == key), 'image_job_binding_mismatch', 502)
            receipt['job_id'] = job['job_id']
            attempts, state = job.get('attempts'), job.get('state')
            require(type(attempts) is int and attempts >= 0, 'image_receipt_invalid', 502)
            receipt['worker_attempts'] = attempts
            if state in ('queued', 'running'):
                return dict(receipt, status='cancelling' if cancel else state)
            # A second lease may leave an earlier GPU process running. The current API only
            # reports the last lease, so such receipts cannot prove every worker stopped.
            if attempts != 1 or job.get('error') == 'lease_expired':
                return dict(receipt, error='image_stop_unproven')
            if state == 'failed' and job.get('error') in ('image_invalid', 'gpu_not_ready'):
                return dict(receipt, status='cancelled' if cancel else 'failed', stop_proven=True,
                            error='image_worker_failed')
            if state != 'completed':
                return dict(receipt, error='image_stop_unproven')
            sha = job.get('image_sha256')
            require(type(sha) is str and _SHA.fullmatch(sha) and receipt.get('image_sha256', sha) == sha,
                    'image_digest_invalid', 502)
            receipt['image_sha256'] = sha
            if cancel or self._context(task)[1]:
                return dict(receipt, status='cancelled', stop_proven=True)
            if not key:
                # Persist the returned job ID before attempting file transfer, even on a replay.
                return dict(receipt, status='running')
            data = self._fetch('/' + key + '/image', png=True)
            if hashlib.sha256(data).hexdigest() != sha:
                return dict(receipt, error='image_download_digest_mismatch')
            try:
                info = inspect_png(data)
                require(all(info[k] == values[k] for k in ('width', 'height')), 'image_dimensions_invalid')
            except (ServiceError, ValueError):
                return dict(receipt, status='failed', stop_proven=True, error='image_output_invalid')
            if self._context(task)[1]:
                return dict(receipt, status='cancelled', stop_proven=True)
            saved = self.images.put(task['owner'], task['project_id'], data)
            require(all(saved[k] == info[k] for k in ('sha256', 'width', 'height', 'bytes')),
                    'image_store_mismatch')
            if values.get('postprocess'):
                return dict(receipt, status='running', processing=dict(original=info, steps=[]))
            output = _output(task, info, operation_id=task['task_id'], request_id=_request_id(task), job_id=key)
            return dict(receipt, status='completed', stop_proven=True, output=output)
        except (ServiceError, httpx.HTTPError, ValueError, OSError, RecursionError) as error:
            # Preserve the binding across transient failures. Never persist arbitrary exception text.
            code = error.code if isinstance(error, ServiceError) and error.code.startswith('image_') else 'image_proxy_unavailable'
            return dict(receipt, error=code)

    def submit(self, task):
        return self._advance(task)

    def lookup(self, task):
        return self._advance(task)

    def cancel(self, task):
        return self._advance(task, cancel=True)

    def validate_output(self, task, output):
        # Cached versions stay usable with the proxy offline. Verify both custody and the pixels.
        previous, _ = self._context(task)
        content = output['content']
        require(previous.get('job_id') and previous.get('job_id') == content.get('job_id')
            and previous.get('request_id') == _request_id(task),
            'image_output_binding_mismatch', 409)
        values = validate_inputs(task['inputs'])
        extra = {}
        if values.get('postprocess'):
            info, extra = processing.resolved(self, task, previous)
        else:
            require(previous.get('image_sha256', content['sha256']) == content['sha256'],
                    'image_output_binding_mismatch', 409)
            info = inspect_png(self.images.read(task['owner'], task['project_id'], content['sha256']))
        expected = _output(task, info, operation_id=task['task_id'], request_id=_request_id(task),
                           job_id=previous['job_id'], **extra)
        require(processing.dimensions(info, values)
            and all(output.get(k) == v for k, v in expected.items()), 'image_output_mismatch', 409)
        return True
