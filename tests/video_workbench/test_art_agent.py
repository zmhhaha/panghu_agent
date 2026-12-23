"""Exercise the actual workbench adapter, with the network boundary replaced."""
from base64 import b64decode
from hashlib import sha256
import json
import threading
import time
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.evaluation_skills import AESTHETIC_DIMENSIONS, NINE_SKILLS
from agent_service.profiles import video_art_studio as studio
from combined_review_fixture import repository
from video_workbench.art_agent import ArtAgent, StudioGateway
from video_workbench.store import Store


SHEET = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')


class Client:
    engine = 'pi'
    uncertain = False
    lost = False
    wrong_image = False
    max_timeout = 600
    profile_revision = studio.PROFILE_REVISION

    def __init__(self):
        self.keys, self.lookups, self.files = [], [], {}

    def capabilities(self):
        return dict(profiles=[dict(profile=studio.PROFILE, profile_revision=self.profile_revision, engine=self.engine,
            configured=True, ready=True, supports_inputs=True, max_timeout_seconds=self.max_timeout,
            required_model_capabilities=['vision','text','tool_calls'])])

    def upload_input(self, name, raw):
        self.files[name] = raw
        return dict(input_id=str(uuid4()), name=name, size=len(raw), sha256=sha256(raw).hexdigest())

    def submit(self, request, idempotency_key):
        self.keys.append(idempotency_key)
        self.request = request
        doc = json.loads(self.files[studio.INPUT_NAME])
        assert request['task']['input_sha256'] == digest(doc)
        result = dict(proportions={},art={})
        if doc['mode'] in studio.REVIEWS:
            result = dict(passed=True,summary='clear silhouette',issues=[],aesthetics={
                k:dict(status='positive',evidence='visible',suggestion='',frame_ids=['sheet'])
                for k in AESTHETIC_DIMENSIONS})
        self.raw = canonical_bytes(dict(schema=studio.RESULT_SCHEMA, mode=doc['mode'],
                                        input_sha256=digest(doc),result=result))
        job, attempt = str(uuid4()), str(uuid4())
        file = dict(artifact_id=str(uuid4()),name=studio.RESULT_NAME,size=len(self.raw),
                    sha256=sha256(self.raw).hexdigest())
        manifest = dict(schema_version='agent-artifacts.v1', job_id=job, attempt_id=attempt, files=[file],
                        publication_authorized=False, total_bytes=len(self.raw))
        self.manifest = dict(manifest,sha256=digest(manifest))
        proof = dict(stop_proven=True,attempt_id=attempt,fence=1,request_sha256=digest(request),
                     result_sha256=digest(result),resource_ids=['worker'],observed_at=1)
        self.job = dict(job_id=job,state='completed',stop_proven=True,stop_proof=proof,
            publication_authorized=False,business_ref=request['business_ref'],attempt=dict(attempt_id=attempt,fence=1),
            pins=dict(profile=studio.PROFILE,profile_revision=studio.PROFILE_REVISION,engine=self.engine),artifact_manifest_sha256=digest(manifest))
        if self.uncertain:
            raise ServiceError('unavailable',503)
        return self.job

    def lookup_job(self, key):
        self.lookups.append(key)
        if self.lost:
            raise ServiceError('not_found',404)
        return self.job

    def get_job(self, job_id):
        assert self.job['job_id'] == job_id
        return self.job

    def artifact_manifest(self, job_id):
        return self.manifest

    def download_artifact(self, key):
        return self.raw

    def model_image_evidence(self, job_id):
        proof = self.job['stop_proof']
        image = dict(model_request_completed=True,media_type='image/png',byte_length=len(SHEET),
                     sha256='0'*64 if self.wrong_image else sha256(SHEET).hexdigest())
        return dict(schema='agent-model-image-evidence.v1',evidence_scope='completed_upstream_transport',
                    job_id=job_id,attempt_id=proof['attempt_id'],request_sha256=proof['request_sha256'],images=[image])


def setup_agent(tmp_path, **kwargs):
    client = Client()
    agent = ArtAgent(Store(tmp_path/'studio.db'),StudioGateway(client),repository(tmp_path,**kwargs))
    return agent, client


def bind(agent, mode='artwork'):
    return agent.bind('study',0,mode,time.time()+700,threading.Event())


def test_studio_budget_applies_to_preflight_and_submission(tmp_path, monkeypatch):
    from video_workbench.animation_review_gateway import _AnimationGateway
    from video_workbench.art_agent import from_env
    token = tmp_path/'token'
    token.write_text('offline-test-token-' + 'x' * 32)
    gateway = from_env({'VIDEO_ART_STUDIO_AGENT_URL': 'https://agent.test',
                        'VIDEO_ART_STUDIO_AGENT_TOKEN_FILE': str(token)})
    assert gateway.profile_revision == '2'
    assert gateway.task_timeout_seconds == 1800
    assert StudioGateway(Client(), '1').task_timeout_seconds == 600
    assert _AnimationGateway.task_timeout_seconds == 600
    agent, client = setup_agent(tmp_path)
    client.max_timeout = 1800
    monkeypatch.setattr('video_workbench.art_agent.time.time', lambda: 1000.)
    commission = agent.bind('budget', 0, 'artwork', 8200., threading.Event())
    commission.execute('artwork', 'draw', {}, None)
    assert client.request['timeout_seconds'] == 1800
    assert client.request['profile_revision'] == '2'


def test_legacy_gateway_retains_600_second_submission(tmp_path, monkeypatch):
    client = Client()
    client.profile_revision = '1'
    agent = ArtAgent(Store(tmp_path/'legacy.db'), StudioGateway(client, '1'), repository(tmp_path))
    monkeypatch.setattr('video_workbench.art_agent.time.time', lambda: 1000.)
    # The fixture's stopped job must reflect the same admitted revision.
    submit = client.submit
    def legacy_submit(request, idempotency_key):
        job = submit(request, idempotency_key)
        job['pins']['profile_revision'] = '1'
        return job
    monkeypatch.setattr(client, 'submit', legacy_submit)
    agent.bind('legacy', 0, 'artwork', 8200., threading.Event()).execute('artwork', 'draw', {}, None)
    assert client.request['profile_revision'] == '1' and client.request['timeout_seconds'] == 600


@pytest.mark.parametrize('kind,role',[('artwork','art-review'),('perform','performance-review')])
def test_pinned_skill_transport_and_original_image(tmp_path,kind,role):
    agent, client = setup_agent(tmp_path)
    result,receipt = bind(agent,kind).execute(role,'Independently review',dict(brief='hero'),SHEET)
    assert result['passed'] and receipt['mode']==role
    request = client.request
    assert request['profile']==studio.PROFILE and request['profile_revision']==studio.PROFILE_REVISION
    assert [r['role'] for r in request['inputs']] == [studio.INPUT_ROLE,'animation_frame']
    binding = request['task']['evaluation_skill_binding']
    assert binding == agent.skills.freeze(studio.REVIEWS[role])
    assert receipt['skill_sha256']==binding['sha256']
    assert receipt['aesthetics_sha256']==binding['aesthetics']['sha256']
    with agent.store.transaction() as db:
        assert tuple(db.execute('SELECT state, job, receipt_sha FROM art_studio_calls').fetchone()) == (
            'completed', receipt['job_id'], digest(receipt))


def test_missing_skill_or_non_pi_never_submits(tmp_path):
    agent, client = setup_agent(tmp_path,names=NINE_SKILLS)
    with pytest.raises(ServiceError,match='evaluation_skill_release_missing'):
        bind(agent)
    client.engine='other'
    with pytest.raises(ServiceError,match='art_studio_pi_required'):
        bind(agent)
    agent.gateway=None
    with pytest.raises(ServiceError,match='art_studio_unavailable'):
        bind(agent)
    assert not client.keys and not client.files


def test_absent_or_unproven_sheet_cannot_pass(tmp_path):
    agent, client = setup_agent(tmp_path)
    commission = bind(agent)
    with pytest.raises(ServiceError,match='sheet_required'):
        commission.execute('art-review','review',{},None)
    assert not client.keys
    client.wrong_image=True
    with pytest.raises(ServiceError,match='evidence_missing'):
        commission.execute('art-review','review',{},SHEET)
    with agent.store.transaction() as db:
        assert not db.execute("SELECT 1 FROM art_studio_calls WHERE state='completed'").fetchone()


def test_preflight_rechecks_engine_and_followup_skill_before_payment(tmp_path):
    agent,client = setup_agent(tmp_path)
    commission = bind(agent)
    client.engine='different'
    with pytest.raises(ServiceError,match='art_studio_pi_required'):
        commission.execute('artwork','draw',{},None)
    client.engine='pi'
    (agent.skills.root/'character-performance-review'/'SKILL.md').write_bytes(b'changed')
    with pytest.raises(ServiceError,match='evaluation_skill_'):
        bind(agent)
    assert not client.keys


@pytest.mark.parametrize('lost',[False,True])
def test_uncertain_art_submission_only_queries_original_key(tmp_path,lost):
    agent,client = setup_agent(tmp_path)
    client.uncertain,client.lost = True,lost
    def draw():
        return bind(agent).execute('artwork','draw',{},None)
    if lost:
        with pytest.raises(ServiceError,match='submission_pending'):
            draw()
    else:
        assert draw()[0]==dict(art={},proportions={})
    assert 'evaluation_skill_binding' not in client.request['task']
    assert len(client.request['inputs'])==1
    with pytest.raises(ServiceError,match='submission_pending'):
        draw()
    assert client.keys==client.lookups==['art-studio-study-0-0']
