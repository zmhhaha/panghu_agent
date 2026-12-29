import base64
import hashlib
import io
import json

import httpx
from PIL import Image
import pytest

from agent_service.contracts import ServiceError
from video_workbench.generated_image_producer import validate_inputs
from test_generated_image_producer import Peer, node, png


def as_png(im):
    output = io.BytesIO()
    im.save(output, 'PNG')
    return output.getvalue()


class Processing(Peer):
    def __init__(self, path, ops=('cutout', 'upscale', 'depth')):
        super().__init__(path)
        self.assets = dict(original=png(), cutout=as_png(Image.new('RGBA', (512,512), (30,80,150,192))),
            upscale=as_png(Image.new('RGBA', (1024,1024), (30,80,150,192))),
            depth=as_png(Image.linear_gradient('L').resize((512,512))))
        self.jobs = {}
        self.lost = False
        self.bad_identity = False
        self.posts = []
        self.create(dict(node(postprocess=list(ops)), required_capabilities=['static-png', *ops]))

    def producer(self):
        adapter = super().producer()
        adapter.postprocess = True
        return adapter

    def __call__(self, req):
        if req.method == 'POST':
            body = json.loads(req.content)
            op = body.get('operation','original')
            key = hashlib.sha256(body['request_id'].encode()).hexdigest()[:32]
            self.posts.append((op, key))
            if op != 'original':
                assert set(body) == {'image_base64','operation','request_id'}
                source = 'cutout' if op == 'upscale' and any(k == 'cutout' for k, _ in self.posts) else 'original'
                assert base64.b64decode(body['image_base64']) == self.assets[source]
            assert self.jobs.setdefault(key, body) == body
            if self.lost and op=='cutout':
                self.lost = False
                raise httpx.ReadTimeout('unknown upstream outcome')
        else:
            key = req.url.path.split('/')[4]
            body = self.jobs[key]
            op = body.get('operation','original')
        if req.url.path.endswith('/image'):
            return httpx.Response(200, content=self.assets[op], headers={'content-type':'image/png'})
        job = dict(request_id=body['request_id'], job_id=key, attempts=1, state='completed', error=None,
                   image_sha256=hashlib.sha256(self.assets[op]).hexdigest())
        if op != 'original':
            job['operation'] = 'wrong' if self.bad_identity else op
        return httpx.Response(202 if req.method=='POST' else 200, json=job)

    def finish(self):
        for _ in range(20):
            row = self.advance()
            if row['stop_proven']:
                return row
        raise AssertionError(row['error'])


@pytest.mark.parametrize('ops', [['depth'], ['upscale'], ['cutout'], ['cutout','upscale','depth']])
def test_durable_steps_keep_one_claim_and_correct_pixels(tmp_path, ops):
    peer = Processing(tmp_path, ops)
    peer.lost = True
    row = peer.finish()
    assert row['status']=='completed' and len(row['attempts']) == 1
    assert len(peer.jobs) == 1 + len(ops)
    assert len(peer.posts)==len(peer.jobs) + ('cutout' in ops)
    output = row['output']['content']
    assert output['postprocess'] == ops
    main = next((op for op in ('upscale','cutout') if op in ops), 'original')
    assert output['sha256'] == hashlib.sha256(peer.assets[main]).hexdigest()
    if 'depth' in ops:
        assert output['depth_png']['sha256'] == hashlib.sha256(peer.assets['depth']).hexdigest()


def test_wrong_identity_does_not_release_a_lease(tmp_path):
    peer = Processing(tmp_path)
    peer.advance()
    peer.advance()
    peer.bad_identity = True
    unverified = peer.advance()
    assert not unverified['stop_proven'] and not unverified['output']
    peer.bad_identity = False
    assert peer.finish()['status'] == 'completed'
    assert len(peer.jobs)==4


def test_cancel_between_steps_never_submits_another_operation(tmp_path):
    peer = Processing(tmp_path)
    for _ in range(3):
        peer.advance()
    peer.ledger.cancel('owner','operation')
    assert peer.finish()['status']=='cancelled'
    assert [s for s,_ in peer.posts]==['original','cutout']


@pytest.mark.parametrize('operation', ['depth','upscale','cutout'])
def test_wrong_pixels_fail_before_review(tmp_path, operation):
    peer = Processing(tmp_path,[operation])
    peer.assets[operation] = png()
    row = peer.finish()
    assert row['status']=='failed' and row['error']=='image_postprocess_invalid'


@pytest.mark.parametrize('ops', ['cutout', ['upscale','cutout'], ['depth','depth'], [], ['other']])
def test_reject_invalid_operations(ops):
    with pytest.raises(ServiceError):
        validate_inputs(dict(prompt='letter',postprocess=ops))


def test_pending_submission_error_cannot_prove_stop(tmp_path, monkeypatch):
    peer = Processing(tmp_path, ['depth'])
    peer.advance()
    peer.advance()
    from video_workbench.generated_image_producer import GeneratedImageProducer

    def conflict(*args, **kwargs):
        raise ServiceError('image_request_conflict', 409)

    with monkeypatch.context() as patch:
        patch.setattr(GeneratedImageProducer, '_fetch', conflict)
        row = peer.advance()
        assert not row['stop_proven'] and not row['output']
    assert peer.finish()['status'] == 'completed'


def test_secondary_depth_counts_against_file_limit(tmp_path):
    from test_generated_image_stage import Batch, _node
    from video_workbench.production_resource_stage import production_plan
    batch = Batch(tmp_path)
    batch.stage.producers['generated-image'].postprocess = True
    node_a = _node('A')
    node_a['inputs']['postprocess'] = ['depth']
    frozen = dict(scenes=[dict(id='scene-A')])
    request = production_plan(dict(nodes=[node_a]), frozen, audio_mode='silent', deadline_at=200,
                              image_budget=dict(max_images=1, max_repairs=1))
    assets = batch.stage.film_creation.configuration['runtime_capabilities']['assets']
    assets.extend(range(126))
    batch.stage.preflight('owner', request)
    assets.append(126)
    with pytest.raises(ServiceError) as err:
        batch.stage.preflight('owner', request)
    assert err.value.code == 'production_run_resource_budget_exceeded'
    node_a['required_capabilities'] = [{}]
    with pytest.raises(ServiceError) as err:
        production_plan(dict(nodes=[node_a]), frozen, audio_mode='silent', deadline_at=200)
    assert err.value.code == 'generated_image_plan_invalid'
