"""Keep real image parts tied to a single formal shot revision."""
import base64
import hashlib
from io import BytesIO
import json
import shutil
import subprocess

import httpx
import pytest
from PIL import Image

from agent_service.client import AgentClient
from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.film_revision_evidence import MANIFEST_NAME, freeze_revision_evidence
from agent_service.profiles.video_animation_film_module_mixed import INPUT_NAME, VideoAnimationFilmModuleMixedProfile
from agent_service.skill_tools import FILM_REVISION_ENVIRONMENT_NAME, verified_skill_tools_extensions
from video_workbench.film_module_gateway import FilmModuleAgentGateway
from video_workbench.production_run_store import ProductionRunStore
from test_film_creation_revision_input import original, revision_request, reconfigure
from test_film_creation_workflow import OWNER, env
from test_skill_production_gateway import Peer, TOKEN


def frame(media):
    output = BytesIO()
    Image.new('RGB', (5, 5), (82, 31, 14)).save(output, format=media)
    return output.getvalue()


def evidence(request, run_id='run-evidence-fixture'):
    source = dict(run_id=run_id, scene_id=request['film']['scenes'][0]['scene_id'],
        module_version_id=request['base_module_version_id'], film_sha256=request['film_sha256'],
        preview_id='preview-fixture', preview_sha256='a' * 64, preview_snapshot_sha256='b' * 64,
        sampling_manifest_sha256='c' * 64, frame_window=dict(start_frame=0, end_frame=24))
    frames = []
    for index, media in enumerate(('PNG', 'JPEG')):
        raw = frame(media)
        frames.append(dict(frame_id=f'frame-{index}', time_seconds=index / 2, raw=raw,
            sha256=hashlib.sha256(raw).hexdigest()))
    return freeze_revision_evidence(source=source, frames=frames)


@pytest.mark.parametrize('revision', ['1', '2'])
def test_revision_frames_are_atomic_replayable_and_delivered_with_the_original_task(env, tmp_path, monkeypatch, revision):
    base = original(env)
    env.creation = reconfigure(env, profile_revision=revision)
    request = revision_request(env, base)
    attach = evidence(request)
    source = attach['manifest']['source']
    ProductionRunStore(env.store, None, None, None)
    with env.store.transaction() as db:
        run = dict(film_sha256=request['film_sha256'], items=[dict(module_version_id=base['version_id'])])
        db.execute('INSERT INTO production_runs VALUES(?,?,?,?,?,?)', (source['run_id'], OWNER,
            env.project['id'], 'fixture', 'a' * 64, canonical_bytes(run).decode()))
    args = (OWNER, env.project['id'], source['scene_id'], request, 'vision-revision')
    created = env.creation.start_module(*args, revision_evidence=attach)
    assert env.creation.start_module(*args, revision_evidence=attach)['id'] == created['id']
    assert env.creation.module_revision_evidence(OWNER, created['id']) == attach
    with pytest.raises(ServiceError, match='idempotency_conflict'):
        env.creation.start_module(*args)
    with pytest.raises(ServiceError, match='not_found'):
        env.creation.module_revision_evidence('other-user', created['id'])
    prepared = env.creation.prepare_module(created['id'], env.adapter)
    assert 'revision_evidence' not in prepared['document']

    peer = Peer()
    peer.profile.update(profile='video.animation-film-module.v2', profile_revision=revision)
    with AgentClient('http://agent.invalid', TOKEN, transport=httpx.MockTransport(peer)) as client:
        gateway = FilmModuleAgentGateway(client, env.adapter, revision).for_revision_evidence(attach)
        uploaded = gateway.upload(prepared['document'])
        assert peer.uploads[INPUT_NAME] == canonical_bytes(prepared['document'])
        assert peer.uploads[MANIFEST_NAME] == canonical_bytes(attach['manifest'])
        assert {name: peer.uploads[name] for name in attach['files']} == attach['files']
        with pytest.raises(ServiceError, match='vision_not_admitted'):
            gateway.prepare_submission(created['id'], prepared['document'], prepared['deadline_at'], uploaded)
        peer.profile['required_model_capabilities'].append('vision')
        gateway.submit(created['id'], prepared['document'], prepared['deadline_at'], uploaded)
        assert peer.request['profile_revision'] == revision
        task = peer.request['task']
        assert task == dict(input_sha256=digest(prepared['document']),
                           revision_evidence_sha256=digest(attach['manifest']))
        gateway.validate_input_receipt(prepared['document'], uploaded)
        job = dict(job_id='job', attempt=dict(attempt_id='attempt'), stop_proof=dict(request_sha256='d' * 64))
        rows = [dict(sha256=row['sha256'], media_type=row['media_type'], byte_length=row['bytes'],
            input_item_index=1, part_index=index, model_request_sha256='e' * 64, model_request_completed=True)
            for index, row in enumerate(attach['manifest']['frames'])]
        receipt = dict(schema='agent-model-image-evidence.v1', job_id='job', attempt_id='attempt',
            request_sha256='d' * 64, evidence_scope='completed_upstream_transport', images=rows)
        monkeypatch.setattr(client, 'model_image_evidence', lambda _job: receipt)
        assert gateway.verify_revision_delivery(job)['image_parts'] == 2
        if revision == '2':
            # Author previews may add image parts, but cannot replace missing revision evidence.
            rows.insert(0, dict(rows[0], part_index=2, sha256='1' * 64))
            assert gateway.verify_revision_delivery(job)['image_parts'] == 2
        rows.pop()
        with pytest.raises(ServiceError, match='delivery_incomplete'):
            gateway.verify_revision_delivery(job)

    root = tmp_path / 'vision-workspace'
    for name, raw in peer.uploads.items():
        path = root / 'inputs' / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(raw)
    ordinary = VideoAnimationFilmModuleMixedProfile()
    vision = VideoAnimationFilmModuleMixedProfile(revision_vision=True)
    text_task = {'input_sha256': task['input_sha256']}
    assert ordinary.build_prompt(text_task) == vision.build_prompt(text_task)
    with pytest.raises(ServiceError):
        ordinary.validate_inputs(root, task)
    vision.validate_inputs(root, task)
    assert task['revision_evidence_sha256'] in vision.build_prompt(task)
    if revision == '2':
        from copy import deepcopy
        from video_workbench.creative_film_module_contract import validate_module_package
        delivered = env.gateway.collect('preview-test', prepared['input_sha256'], prepared['document'])
        package = env.creation.module_result_package(prepared, delivered)
        prompt = VideoAnimationFilmModuleMixedProfile(preview=True).build_prompt(task)
        assert package['profile']['revision_evidence_sha256'] == task['revision_evidence_sha256']
        assert package['profile']['prompt_sha256'] == hashlib.sha256(prompt.encode()).hexdigest()
        assert validate_module_package(package) == package
        changed = deepcopy(package)
        changed['profile']['revision_evidence_sha256'] = 'a' * 64
        with pytest.raises(ServiceError, match='profile_changed'):
            validate_module_package(changed)
    tool = next(path for path in verified_skill_tools_extensions(FILM_REVISION_ENVIRONMENT_NAME)
                if path.name == 'read_film_revision_extension.mjs')
    node = shutil.which('node')
    if node is not None:
        program = ('const {readFilmRevisionInputs} = await import(process.argv[1]); '
                   'console.log(JSON.stringify(await readFilmRevisionInputs({})));')
        result = subprocess.run([node, '--input-type=module', '-e', program, tool.as_uri()],
            cwd=root, capture_output=True, encoding='utf-8', check=True)
        parsed = json.loads(result.stdout)
        images = [row for row in parsed['content'] if row['type'] == 'image']
        assert [(row['mimeType'], base64.b64decode(row['data'])) for row in images] == [
            ('image/png', attach['files']['frame-01.png']), ('image/jpeg', attach['files']['frame-02.jpg'])]
    tampered = root / 'inputs' / 'frame-01.png'
    tampered.write_bytes(attach['files']['frame-02.jpg'])
    with pytest.raises(ServiceError, match='image_changed'):
        vision.validate_inputs(root, task)
