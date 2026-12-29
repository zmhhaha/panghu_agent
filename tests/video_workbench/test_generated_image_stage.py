"""Image batches with a real ledger, project storage and producer. Only the HTTP peer is synthetic."""
import base64
from copy import deepcopy
import hashlib
from io import BytesIO
import json
from types import SimpleNamespace

import httpx
from PIL import Image
import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.generated_image_store import GeneratedImageStore
from video_workbench.production_resource_stage import ProductionResourceStage, production_plan
from video_workbench.resource_plan_store import ResourcePlanStore
from video_workbench.store import Store


def _png(color):
    output = BytesIO()
    Image.new('RGB', (512, 512), color).save(output, 'PNG')
    return output.getvalue()


def _node(key):
    placement = dict(placement_id='use-' + key, scene_id='scene-' + key, shot_id='shot-' + key,
        segment_id='segment-' + key, start_frame=0, frame_count=24, fit='cover')
    return dict(id=key, producer='generated-image', kind='image', objective='Show ' + key,
        inputs=dict(prompt='draw ' + key, **({'reference_node_id': 'B'} if key == 'C' else {})),
        required_capabilities=['static-png'], key_effects=[], local_timing={},
        placement=dict(placements=[placement]))


class Batch:
    def __init__(self, path):
        self.business = Store(path / 'project.db')
        self.project = self.business.create_project('owner', {})['id']
        self.images = GeneratedImageStore(self.business)
        self.calls, self.reviews, self.jobs = [], [], {}
        self.pixels = dict(zip('ABC', map(_png, ('red', 'green', 'blue'))))
        self.fail_b, self.verdict = False, 'pass'
        self.token = path / 'api.token'
        self.token.write_text('test-only-' * 5)
        self.stage = ProductionResourceStage(self.business,
            SimpleNamespace(images=self.images, configuration={'runtime_capabilities': {'assets': []}}),
            ledger=ResourcePlanStore(path / 'ledger.db', clock=lambda: 100),
            image_reviewer=self.review, image_producer_options=dict(base_url='https://proxy.test',
                token_file=self.token, revision='model-workflow-1', transport=httpx.MockTransport(self.http)))

    def http(self, request):
        assert request.headers['authorization'] == 'Bearer ' + self.token.read_text()
        if request.method == 'POST':
            body = json.loads(request.content)
            key = body['prompt'][-1]
            assert request.url.path == '/v1/images/jobs'
            if key == 'C':
                assert self.reviews[-1] == 'B'
                assert base64.b64decode(body['image_base64']) == self.pixels['B']
            else:
                assert 'image_base64' not in body
            self.calls.append(key)
            job_id = '%032x' % len(self.calls)
            self.jobs[job_id] = (key, body['request_id'])
            return httpx.Response(202, json=dict(job_id=job_id, request_id=body['request_id'],
                state='queued', attempts=0, error=None, image_sha256=None))
        job_id = request.url.path.split('/')[4]
        key, request_id = self.jobs[job_id]
        if request.url.path.endswith('/image'):
            return httpx.Response(200, content=self.pixels[key], headers={'content-type': 'image/png'})
        failed = key == 'B' and self.fail_b
        return httpx.Response(200, json=dict(job_id=job_id, request_id=request_id,
            state='failed' if failed else 'completed', attempts=1,
            error='image_invalid' if failed else None,
            image_sha256=None if failed else hashlib.sha256(self.pixels[key]).hexdigest()))

    def review(self, *, candidate, png, reference_png):
        key = candidate['node_id']
        assert png == self.pixels[key]
        assert reference_png == (self.pixels['B'] if key == 'C' else None)
        self.reviews.append(key)
        result = dict(candidate_sha256=digest(candidate), reviewer='test-reviewer',
            seen_sha256=hashlib.sha256(png).hexdigest(), summary='Checked the actual image',
            reference_sha256=hashlib.sha256(reference_png).hexdigest() if reference_png else None,
            passed=not (key == 'B' and self.verdict == 'reject'))
        if key == 'B' and self.verdict == 'wrong-image':
            result['seen_sha256'] = hashlib.sha256(self.pixels['A']).hexdigest()
        return result

    def start(self, operation):
        scenes, items, beats, clock = [], [], {}, {}
        for index, key in enumerate('ABC'):
            scene, shot = 'scene-' + key, 'shot-' + key
            items.append(dict(scene_id=scene, audio_status='not_requested', audio_seconds=0))
            scenes.append(dict(scene_id=scene, start_seconds=index, end_seconds=index + 1, clock_source='silent'))
            beats[scene] = [dict(shot_id=shot, segment_id='segment-' + key, cue_kind='visual',
                                 start_fraction=0, end_fraction=1)]
            clock[shot] = dict(scene_start_frame=0, frame_count=24)
        film = dict(scenes=scenes, total_seconds=3, fps=24, joint_plan_version_id='plan')
        frozen = dict(scenes=[dict(id=x['scene_id']) for x in scenes],
                      joint_plan=dict(silent_handoff=dict(shot_clock=clock)))
        plan = production_plan(dict(nodes=[_node(k) for k in 'ABC'],
            budget=dict(max_attempts=4, max_attempts_per_node=2)), frozen, deadline_at=200, audio_mode='silent')
        run = dict(id=operation, owner='owner', project_id=self.project, items=items, audio_mode='silent',
            frozen=frozen, joint_plan_version_id='plan', film=film, film_sha256=digest(film),
            staged_review=dict(candidate_version_id='plan', beats=beats),
            image_budget=dict(max_jobs=4, max_repairs=1), resource_plan=plan,
            resource_plan_registration=dict(status='pending', operation_id=operation, request_sha256=digest(plan)))
        self.stage.preflight('owner', plan)
        self.stage.validate_timing(run)
        self.stage.ensure(run)
        return run

    def finish(self, run):
        for _ in range(15):
            view = self.stage.advance(run)
            if view['status'] in ('paused', 'completed'):
                return view
        pytest.fail('image batch failed to finish')

    def adopt(self, run):
        with self.business.transaction() as db:
            self.images.adopt(db, run, run['image_manifest_sha256'], 'owner')

    def resolve(self, run, reference, *, owner='owner', project=None, scene='scene-C'):
        with self.business.transaction() as db:
            return self.images.resolve(db, owner, project or self.project, run['film_sha256'], scene, reference)


def test_derived_budget_and_one_review_repair(tmp_path):
    batch = Batch(tmp_path)
    run = batch.start('bounded')
    derived = production_plan(dict(nodes=[_node(k) for k in 'ABC']), run['frozen'], deadline_at=200,
                              audio_mode='silent', image_budget=run['image_budget'])
    assert derived == run['resource_plan']
    def repair(**kwargs):
        review = batch.review(**kwargs)
        if batch.reviews == ['A', 'B']:
            return dict(review, passed=False, corrected_prompt='more contrast for B')
        return review
    batch.stage.image_reviewer = repair
    done = batch.finish(run)
    assert done['status'] == 'completed'
    assert batch.calls == ['A', 'B', 'B', 'C']
    assert done['nodes']['B']['task']['inputs']['prompt'] == 'more contrast for B'
    assert done['nodes']['C']['task']['dependency_outputs']['B'] == done['nodes']['B']['output']


def test_retry_only_b_review_before_edit_freeze_and_reuse(tmp_path):
    batch = Batch(tmp_path)
    batch.fail_b = True
    run = batch.start('first')
    paused = batch.finish(run)
    assert paused['status'] == 'paused' and paused['image_pause']['node_id'] == 'B'
    assert paused['image_pause']['retry'] == 'generation'
    assert paused['nodes']['B']['stop_proven'] and paused['nodes']['C']['status'] == 'queued'
    assert batch.calls == ['A', 'B'] and batch.reviews == ['A']
    original = paused['nodes']['A']['output']
    assert run['image_jobs_used'] == 2
    with pytest.raises(ServiceError):
        batch.stage.module_references(run, paused)

    batch.stage.ledger.retry('owner', 'first', 'B', 'only-B')
    batch.fail_b = False
    done = batch.finish(run)
    assert done['status'] == 'completed' and done['nodes']['A']['output'] == original
    assert batch.calls == ['A', 'B', 'B', 'C'] and batch.reviews == ['A', 'B', 'C']
    assert len({request_id for _, request_id in batch.jobs.values()}) == 4
    assert run['image_jobs_used'] == 4 and done['usage']['attempts'] == 4
    assert [len(done['nodes'][k]['attempts']) for k in 'ABC'] == [1, 2, 1]
    refs = batch.stage.module_references(run, done)
    manifest = run['image_manifest']
    assert run['image_manifest_sha256'] == digest(manifest)
    a, b, c = [i['candidate'] for i in manifest['images']]
    assert a['asset_version_id'] == original['resource_version_id']
    assert c['reference_version_id'] == b['asset_version_id']
    assert c['reference_sha256'] == b['png']['sha256']
    ref = refs['scene-C'][0]
    assert all(value == [ref] for value in refs.values())
    with pytest.raises(ServiceError, match='generated_image_not_adopted'):
        batch.resolve(run, ref)
    tampered = deepcopy(run)
    tampered['image_manifest']['images'][0]['candidate']['png']['sha256'] = c['png']['sha256']
    with pytest.raises(ServiceError):
        batch.adopt(tampered)
    batch.adopt(run)
    assets, instructions = batch.resolve(run, ref)
    assert list(assets.values()) == [batch.pixels['C']]
    assert instructions[0]['placements'][0]['shot_id'] == 'shot-C'
    for kwargs in ({'owner': 'other'}, {'project': 'another'}, {'scene': 'not-in-batch'}):
        with pytest.raises(ServiceError):
            batch.resolve(run, ref, **kwargs)

    second = batch.start('second')
    cached = batch.finish(second)
    assert cached['status'] == 'completed'
    assert cached['usage']['attempts'] == second['image_jobs_used'] == 0
    assert batch.calls == ['A', 'B', 'B', 'C']
    assert batch.reviews == ['A', 'B', 'C'] * 2
    for key in 'ABC':
        content = cached['nodes'][key]['output']['content']
        assert content['reused_manifest_sha256'] == run['image_manifest_sha256']
        assert content['sha256'] == done['nodes'][key]['output']['content']['sha256']
    batch.stage.module_references(second, cached)
    assert second['image_manifest_sha256'] != run['image_manifest_sha256']


@pytest.mark.parametrize('verdict,retry', [('reject', 'revision'), ('wrong-image', 'review')])
def test_reject_review_or_wrong_pixel_receipt_before_reference_edit(tmp_path, verdict, retry):
    batch = Batch(tmp_path)
    run = batch.start('review')
    batch.verdict = verdict
    paused = batch.finish(run)
    assert paused['status'] == 'paused' and paused['image_pause']['node_id'] == 'B'
    assert paused['image_pause']['retry'] == retry
    assert batch.calls == ['A', 'B'] and batch.reviews == ['A', 'B']
    assert run['image_jobs_used'] == 2 and 'image_manifest' not in run
    with pytest.raises(ServiceError):
        batch.stage.module_references(run, paused)
    if retry == 'review':
        batch.verdict = 'pass'
        assert batch.finish(run)['status'] == 'completed'
        assert batch.calls == ['A', 'B', 'C'] and batch.reviews == ['A', 'B', 'B', 'C']
