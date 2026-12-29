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
from video_workbench.generated_image_budget import image_budget
from video_workbench.generated_image_store import GeneratedImageStore
from video_workbench.production_resource_stage import ProductionResourceStage, production_plan
from video_workbench.production_run_store import ProductionRunStore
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

    def start(self, operation, *, limits=None, graph_budget=None):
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
        if limits is None:
            limits = dict(max_jobs=4, max_repairs=1)
            graph_budget = dict(max_attempts=4, max_attempts_per_node=2)
        source = dict(nodes=[_node(k) for k in 'ABC'])
        if graph_budget is not None:
            source['budget'] = graph_budget
        plan = production_plan(source, frozen, deadline_at=200, audio_mode='silent', image_budget=limits)
        run = dict(id=operation, owner='owner', project_id=self.project, items=items, audio_mode='silent',
            frozen=frozen, joint_plan_version_id='plan', film=film, film_sha256=digest(film),
            staged_review=dict(candidate_version_id='plan', beats=beats),
            image_budget=limits, resource_plan=plan,
            resource_plan_registration=dict(status='pending', operation_id=operation, request_sha256=digest(plan)))
        self.stage.preflight('owner', plan)
        self.stage.validate_timing(run)
        self.stage.ensure(run)
        return run

    def finish(self, run):
        for _ in range(32):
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


def test_default_budget_reserves_a_repair_per_image(tmp_path, monkeypatch):
    monkeypatch.delenv('VIDEO_IMAGE_MAX_IMAGES', raising=False)
    limits = image_budget({})
    assert limits == dict(max_images=16, max_repairs=1)
    batch = Batch(tmp_path)
    run = batch.start('independent', limits=limits)
    assert run['resource_plan']['budget'] == dict(max_attempts=6, max_attempts_per_node=2)

    def repair(**kwargs):
        review = batch.review(**kwargs)
        key = kwargs['candidate']['node_id']
        if key in ('A', 'B') and batch.reviews.count(key) == 1:
            return dict(review, passed=False, corrected_prompt='improve ' + key)
        return review

    batch.stage.image_reviewer = repair
    done = batch.finish(run)
    assert done['status'] == 'completed'
    assert batch.calls == ['A', 'A', 'B', 'B', 'C']
    assert (run['image_count'], run['image_jobs_used'], run['image_repairs_used']) == (3, 5, 2)


def test_explicit_graph_reserves_the_last_first_attempt(tmp_path):
    batch = Batch(tmp_path)
    graph = dict(max_attempts=3, max_attempts_per_node=2)
    run = batch.start('restricted', limits=dict(max_images=3, max_repairs=1), graph_budget=graph)
    assert run['resource_plan']['budget'] == graph

    def repair(**kwargs):
        review = batch.review(**kwargs)
        if kwargs['candidate']['node_id'] == 'B':
            return dict(review, passed=False, corrected_prompt='improve B')
        return review

    batch.stage.image_reviewer = repair
    paused = batch.finish(run)
    assert paused['status'] == 'paused' and paused['image_pause']['retry'] == 'revision'
    assert batch.calls == ['A', 'B']
    assert paused['nodes']['C']['status'] == 'queued' and run['image_repairs_used'] == 0


def test_legacy_image_budget_still_caps_total_jobs(tmp_path):
    batch = Batch(tmp_path)
    run = batch.start('legacy', limits=dict(max_jobs=2, max_repairs=1))
    paused = batch.finish(run)
    assert paused['status'] == 'paused' and paused['image_pause']['retry'] == 'budget'
    assert batch.calls == ['A', 'B'] and run['image_jobs_used'] == 2


@pytest.mark.parametrize('repairs', [0, 1])
def test_manual_retry_spends_only_the_failed_images_allowance(tmp_path, repairs):
    batch = Batch(tmp_path)
    batch.fail_b = True
    run = batch.start('manual', limits=dict(max_images=3, max_repairs=repairs))
    paused = batch.finish(run)
    assert paused['image_pause']['retry'] == 'generation'
    run.update(status='running', image_pause=dict(paused['image_pause'], attempts=1, sha256='pause1'))
    ProductionRunStore._resource_progress(run, paused)
    store = SimpleNamespace(store=batch.business, resource_stage=batch.stage,
        _read=lambda *args: run, _matches=lambda *args: True, _write=lambda *args: None,
        public=lambda run, current: run, _resource_progress=ProductionRunStore._resource_progress)
    if not repairs:
        with pytest.raises(ServiceError, match='generated_image_budget_exhausted'):
            ProductionRunStore.retry_image(store, 'owner', 'manual', 'pause1')
        assert batch.calls == ['A', 'B'] and run['image_repairs_used'] == 0
        return
    for _ in range(2):
        ProductionRunStore.retry_image(store, 'owner', 'manual', 'pause1')
    batch.fail_b = False
    assert batch.finish(run)['status'] == 'completed'
    assert batch.calls == ['A', 'B', 'B', 'C'] and run['image_repairs_used'] == 1


def test_image_budget_validates_explicit_limits_and_configured_default(monkeypatch):
    monkeypatch.setenv('VIDEO_IMAGE_MAX_IMAGES', '2')
    assert image_budget({}) == dict(max_images=2, max_repairs=1)
    for invalid in (dict(max_images=True, max_repairs=1), dict(max_images=17, max_repairs=1),
                    dict(max_jobs=3, max_images=2, max_repairs=1), dict(max_images=2, max_repairs=2)):
        with pytest.raises(ServiceError, match='generated_image_budget_invalid'):
            image_budget(dict(image_budget=invalid))
    with pytest.raises(ServiceError, match='generated_image_budget_exceeded'):
        production_plan(dict(nodes=[_node(k) for k in 'ABC'], budget=dict(max_attempts=20, max_attempts_per_node=3)),
                        dict(scenes=[dict(id='scene-' + k) for k in 'ABC']), deadline_at=200, audio_mode='silent')


@pytest.mark.parametrize('limits,seconds', [(dict(max_images=16, max_repairs=1), 900 * 11),
                                          (dict(max_jobs=16, max_repairs=1), 7200)])
def test_manual_resource_clock_counts_selected_images_once(monkeypatch, limits, seconds):
    monkeypatch.setattr('video_workbench.production_run_store.time.time', lambda: 100)
    registration = dict(status='pending')
    plan = dict(nodes=[_node(k) for k in 'ABCDE'] + [dict(producer='verified-recording')])
    run = dict(workflow_mode='manual', resource_plan_registration=registration, resource_plan=plan,
               image_budget=limits)
    saved = []
    store = SimpleNamespace(_save=saved.append)
    ProductionRunStore._start_resource_clock(store, run)
    ProductionRunStore._start_resource_clock(store, run)
    assert plan['deadline_at'] == 100 + seconds and registration['request_sha256'] == digest(plan)
    assert saved == [run]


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
