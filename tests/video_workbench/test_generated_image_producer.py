"""The real resource ledger, synthetic HTTP responses, no GPU or external services."""
import base64
import hashlib
import io
import json

import httpx
from PIL import Image
import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.generated_image_producer import GeneratedImageProducer, validate_inputs
from video_workbench.generated_image_store import GeneratedImageStore, inspect_png
from video_workbench.store import Store
from video_workbench.resource_plan_store import ResourcePlanStore
from video_workbench.resource_plan_workflow import ResourcePlanWorkflow


def png(width=512, height=512):
    raw = io.BytesIO()
    Image.new('RGB', (width, height), 'navy').save(raw, 'PNG')
    return raw.getvalue()


class Images:
    def __init__(self):
        self.files = {}

    def put(self, owner, project, data):
        info = inspect_png(data)
        self.files[owner, project, info['sha256']] = data
        return info

    def is_adopted(self, owner, project, sha):
        return (owner, project, sha) in self.files

    def read(self, owner, project, sha):
        try:
            return self.files[owner, project, sha]
        except KeyError:
            raise ValueError('not available')


def node(name='poster', **inputs):
    return dict(id=name, producer='generated-image', kind='image', objective='poster',
        inputs=dict(prompt='woodland', **inputs), dependencies=[], required_capabilities=['static-png'],
        key_effects=['recognizable'], local_timing={}, placement=dict(scene_id='s01', start_frame=0))


class Peer:
    def __init__(self, path):
        self.images, self.path, self.calls = Images(), path, []
        self.token = path / 'key'
        self.token.write_text('test-only-' * 5)
        self.ledger = ResourcePlanStore(path / 'ledger.db', clock=lambda: 10)
        self.job = dict(state='queued', attempts=0, error=None, job_id='a' * 32, image_sha256=None)
        self.fail_next = None
        self.data = png()

    def __call__(self, request):
        self.calls.append(request)
        assert request.headers['authorization'] == 'Bearer ' + self.token.read_text()
        if request.method == 'POST':
            assert request.url.path == '/v1/images/jobs'
            self.job['request_id'] = json.loads(request.content)['request_id']
        if self.fail_next:
            item, self.fail_next = self.fail_next, None
            if isinstance(item, Exception):
                raise item
            return item
        if request.url.path.endswith('/image'):
            return httpx.Response(200, content=self.data, headers={'content-type': 'image/png'})
        return httpx.Response(202 if request.method == 'POST' else 200, json=self.job)

    def create(self, *nodes):
        self.ledger.create('owner', 'project', 'operation', dict(nodes=list(nodes or [node()]),
            budget=dict(max_attempts=3, max_attempts_per_node=1), deadline_at=20))

    def producer(self):
        return GeneratedImageProducer(images=self.images, ledger=self.ledger, base_url='https://proxy.test',
            token_file=self.token, revision='model-1', transport=httpx.MockTransport(self))

    def advance(self):
        # Recreate both ledger and producer. No hidden state may be needed to poll a job.
        self.ledger = ResourcePlanStore(self.path / 'ledger.db', clock=lambda: 10)
        flow = ResourcePlanWorkflow(self.ledger, {'generated-image': self.producer()})
        plan = flow.advance('owner', 'operation')
        assert self.token.read_text() not in json.dumps(plan)
        assert 'image_base64' not in json.dumps(plan)
        return plan['nodes']['poster']

    def complete(self):
        self.job.update(state='completed', attempts=1, image_sha256=hashlib.sha256(self.data).hexdigest())


def test_default_closed(tmp_path):
    peer = Peer(tmp_path)
    assert not GeneratedImageProducer(images=peer.images, ledger=peer.ledger).capabilities()['admitted']
    producer = peer.producer()
    producer.base_url = 'http://remote.invalid'
    assert not producer.capabilities()['admitted']
    producer.base_url = 'http://txt2img-proxy.txt2img.svc.cluster.local:8000'
    assert producer.capabilities()['admitted']
    peer.token.unlink()
    assert not producer.capabilities()['admitted']


@pytest.mark.parametrize('fields', [
    dict(prompt=''), dict(width=257), dict(height=2048), dict(width=1344, height=800),
    dict(seed=True), dict(steps=0), dict(steps=41), dict(seed=2**31), dict(image_base64='AA=='),
    dict(url='https://example.org'), dict(reference_sha256='../x'), dict(token_file='key'),
    dict(reference_node_id='poster', reference_sha256='a' * 64),
])
def test_untrusted_params(fields):
    with pytest.raises(ServiceError):
        validate_inputs(dict({'prompt': 'x'}, **fields))


def test_recover_submit_and_download_without_new_job(tmp_path):
    p = Peer(tmp_path)
    p.create()
    p.fail_next = httpx.ReadTimeout(p.token.read_text())
    assert p.advance()['status'] == 'submission_unknown'
    assert p.advance()['status'] == 'running'
    assert p.calls[0].content == p.calls[1].content
    p.fail_next = httpx.Response(302, headers={'Location': 'https://outside.test'}, text=p.token.read_text())
    assert p.advance()['status'] == 'submission_unknown'
    assert len(p.calls) == 3 and p.calls[-1].method == 'GET'
    p.complete()
    original = p.data
    p.data = b'bad download'
    assert p.advance()['status'] == 'submission_unknown'
    assert not p.images.files
    p.data = original
    done = p.advance()
    assert [r.method for r in p.calls[2:]] == ['GET'] * 5
    assert done['status'] == 'completed' and done['stop_proven']
    assert len(done['attempts']) == 1 and len(p.images.files) == 1
    output = done['output']
    assert output['content']['sha256'] == p.job['image_sha256']
    assert output['content']['operation_id'] == done['task']['task_id']
    assert output['local_timing'] == {} and 'placement' not in output
    p.token.unlink()
    assert p.producer().validate_output(done['task'], output)
    output['content']['width'] = 222
    with pytest.raises(ServiceError):
        p.producer().validate_output(done['task'], output)


def test_no_cancellation_resubmit_or_late_adoption(tmp_path):
    p = Peer(tmp_path)
    p.create()
    p.advance()
    p.ledger.cancel('owner', 'operation')
    assert p.advance()['status'] == 'cancelling'
    p.complete()
    late = p.advance()
    assert late['status'] == 'cancelled' and late['stop_proven'] and not late['output']
    assert not p.images.files and [r.method for r in p.calls] == ['POST', 'GET', 'GET']


def test_unconfirmed_post_during_cancel(tmp_path):
    p = Peer(tmp_path)
    p.create()
    p.fail_next = httpx.ReadTimeout('ack lost')
    p.advance()
    p.ledger.cancel('owner', 'operation')
    assert p.advance()['status'] == 'cancelling'
    assert not p.advance()['stop_proven'] and len(p.calls) == 1


@pytest.mark.parametrize('change', [
    dict(job_id='b' * 32), dict(request_id='foreign'), dict(state='failed', error='lease_expired'),
    dict(attempts=2), dict(state='failed', error='generation_failed'),
])
def test_no_stop_proof_or_foreign_receipt(tmp_path, change):
    p = Peer(tmp_path)
    p.create()
    p.advance()
    p.complete()
    p.job.update(**change)
    assert not p.advance()['stop_proven']
    assert not p.images.files


@pytest.mark.parametrize('data', [b'spoofed', png(256), png()[:-40]])
def test_reject_bad_png_or_wrong_dimensions(tmp_path, data):
    p = Peer(tmp_path)
    p.create()
    p.advance()
    p.data = data
    p.complete()
    assert p.advance()['status'] == 'failed'
    assert not p.images.files


def test_single_project_reference(tmp_path):
    p = Peer(tmp_path)
    reference = png(320)
    info = p.images.put('owner', 'project', reference)
    p.create(node(reference_sha256=info['sha256']))
    p.advance()
    data = json.loads(p.calls[0].content)
    assert 'reference_sha256' not in data and base64.b64decode(data['image_base64']) == reference
    assert {'seed', 'width', 'height', 'prompt', 'steps', 'request_id', 'image_base64'} == set(data)


def test_other_project_reference_is_never_forwarded(tmp_path):
    p = Peer(tmp_path)
    info = p.images.put('owner', 'other_project', png())
    p.create(node(reference_sha256=info['sha256']))
    p.advance()
    assert not p.calls


def test_reference_from_completed_dependency(tmp_path):
    p = Peer(tmp_path)
    edited = node('edit', reference_node_id='poster')
    edited['dependencies'] = ['poster']
    p.create(node(), edited)
    p.advance()
    p.complete()
    p.advance()
    p.advance()  # The sorted ledger visits "edit" before its upstream "poster".
    assert p.calls[-1].method == 'POST'
    assert base64.b64decode(json.loads(p.calls[-1].content)['image_base64']) == p.data


def test_real_project_cache_and_adopted_reference(tmp_path):
    p = Peer(tmp_path)
    business = Store(tmp_path / 'business.db')
    p.images = GeneratedImageStore(business)
    project = business.create_project('owner', {})['id']

    def create(operation, owner='owner', project_id=project, **inputs):
        item = node(operation)
        item['inputs'].update(inputs)
        item['placement']['scene_id'] = operation
        p.ledger.create(owner, project_id, operation, dict(nodes=[item],
            budget=dict(max_attempts=1, max_attempts_per_node=1), deadline_at=20))

    adapter = p.producer()
    workflow = ResourcePlanWorkflow(p.ledger, {'generated-image': adapter})
    create('first')
    workflow.advance('owner', 'first')
    p.complete()
    first = workflow.advance('owner', 'first')['nodes']['first']['output']['content']
    create('next', width=512, seed=42)
    assert not adapter.reuse('owner', 'next', 'next')
    create('edit', reference_sha256=first['sha256'])
    with pytest.raises(ServiceError, match='image_reference_not_adopted'):
        adapter.reuse('owner', 'edit', 'edit')

    candidate = dict(png=inspect_png(p.data), generation_sha256=first['generation_sha256'],
                     operation_id=first['operation_id'])
    item = dict(candidate=candidate, review=dict(passed=True, candidate_sha256=digest(candidate)))
    manifest = dict(run_id='first', project_id=project, film_sha256=digest({}), images=[item])
    run = dict(owner='owner', project_id=project, id='first', film={},
               image_manifest=manifest, image_manifest_sha256=digest(manifest))
    with business.transaction() as db:
        p.images.adopt(db, run, digest(manifest), 'owner')

    adapter.revision = 'model-2'
    assert not adapter.reuse('owner', 'next', 'next')
    adapter.revision = 'model-1'
    for change in (dict(prompt='new'), dict(steps=26), dict(seed=7), dict(width=640)):
        key = next(iter(change))
        create(key, **change)
        assert not adapter.reuse('owner', key, key)
    for who in ('owner', 'guest'):
        another = business.create_project(who, {})['id']
        create('other-' + who, owner=who, project_id=another)
        assert not adapter.reuse(who, 'other-' + who, 'other-' + who)
    assert not adapter.reuse('owner', 'edit', 'edit')
    assert adapter.reuse('owner', 'next', 'next')
    cached = p.ledger.get('owner', 'next')
    assert cached['usage']['attempts'] == 0 and not cached['nodes']['next']['attempts']
    content = cached['nodes']['next']['output']['content']
    assert content['reused_manifest_sha256'] == digest(manifest)
    assert content['operation_id'] == first['operation_id'] and content['sha256'] == first['sha256']
    assert len(p.calls) == 3

    create('corrupt')
    with business.transaction() as db:
        db.execute('UPDATE generated_image_files SET data=?', (b'changed',))
    with pytest.raises(ServiceError, match='generated_image_file_changed'):
        adapter.reuse('owner', 'corrupt', 'corrupt')
    assert p.ledger.get('owner', 'corrupt')['usage']['attempts'] == 0
