"""The new profile reviews only the exact independently submitted draft."""
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace

import pytest

from agent_service.contracts import InlineFile, ServiceError, digest
from agent_service.deploy.acceptance_probe import candidate_config
from agent_service.deploy.joint_plan_catalog import prepare_joint_plan_catalog
from agent_service.engines import StopEvidence
from agent_service.evaluation_skills import EDITORIAL_SKILL_ID, SOURCE_REPOSITORY, receipt
from agent_service.profiles import implementation, video_joint_plan_editorial as editorial
from test_animation_review_catalog import IMAGE, public_config
from video_workbench.joint_plan_editorial_gateway import JointPlanEditorialAgentGateway


@pytest.fixture
def binding():
    files = {'SKILL.md': 'Check whether each planned beat adds a useful audience inference.',
        'references/guidance.md': 'Flag an unexplained change of setting when it confuses the return.'}
    manifest = [dict(path=path, bytes=len(raw.encode()), sha256=hashlib.sha256(raw.encode()).hexdigest())
                 for path, raw in sorted(files.items())]
    result = dict(schema='video.evaluation-skill-binding.v1', skill_id=EDITORIAL_SKILL_ID,
        content_version='test-1.0.0', source_repository=SOURCE_REPOSITORY, source_commit='a' * 40,
        catalog_sha256='b' * 64, provenance_sha256='c' * 64,
        framework_recipe_sha256=editorial.BUNDLE_MANIFEST_SHA256,
        package_sha256=digest(dict(skill_id=EDITORIAL_SKILL_ID, files=manifest)),
        file_manifest=manifest, files=files)
    result['sha256'] = digest(result)
    return result


@pytest.mark.parametrize('spatial_decision', [False, True])
def test_immutable_input_and_stopped_review_artifact(binding, tmp_path, spatial_decision):
    handler = implementation(editorial.PROFILE)
    gateway = JointPlanEditorialAgentGateway(object())
    shot = {'id': 'shot-4', 'narration': '500 seconds is eight minutes and twenty seconds'}
    if spatial_decision:
        shot['spatial_review'] = None
    draft = gateway.document({'audience': 'general'}, {'shots': [shot]}, binding)
    raw = gateway._document_bytes(draft)
    sha256 = hashlib.sha256(raw).hexdigest()
    task = gateway._task(draft, sha256)
    assert task.get('check_spatial_review', False) is spatial_decision
    assert ('omits an observable check' in handler.build_prompt(task)) is spatial_decision
    assert 'evaluation_skill_binding' not in json.loads(raw)
    assert receipt(binding)['source_commit'] == 'a' * 40
    assert [value for value in binding['files'].values() if value in handler.build_prompt(task)] == list(binding['files'].values())
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    (inputs / editorial.INPUT_NAME).write_bytes(raw)
    handler.validate_inputs(tmp_path, task)
    mismatched_task = dict(task)
    if spatial_decision:
        mismatched_task.pop('check_spatial_review')
    else:
        mismatched_task['check_spatial_review'] = True
    with pytest.raises(ServiceError, match='joint_plan_editorial_input_binding_mismatch'):
        handler.validate_inputs(tmp_path, mismatched_task)
    review = dict(verdict='revise', summary='Compress the final conversion beat.', findings=[
        dict(severity='blocking', category='pacing', shot_id='shot-4', evidence='The conversion is already stated.',
            impact='Repeating the calculation dilutes the ending.', recommendation='Use a single spoken result.')
    ])
    (tmp_path / 'output.json').write_text(json.dumps(review), encoding='utf-8')
    envelope = SimpleNamespace(profile=editorial.PROFILE, profile_revision='1', attempt_id='attempt-1',
        task=task, checkpoint_inputs=[], checkpoint_ref=None,
        inputs=[InlineFile.from_bytes(editorial.INPUT_NAME, raw)])
    with pytest.raises(ServiceError, match='writers_not_stopped'):
        handler.collect_output(tmp_path, envelope, StopEvidence('attempt-1', False, ('uid:123',)))
    artifacts = handler.collect_output(tmp_path, envelope, StopEvidence('attempt-1', True, ('uid:123',)))
    result = json.loads(artifacts[0].content())
    assert artifacts[0].name == editorial.RESULT_NAME
    assert gateway.result_validator(result, sha256, draft) == review
    with pytest.raises(ServiceError, match='result_binding_mismatch'):
        gateway.result_validator(result, 'e' * 64, draft)

    for field, replacement in [('shot_id', 'made-up-shot'), ('severity', 'advisory')]:
        tampered = deepcopy(review)
        tampered['findings'][0][field] = replacement
        with pytest.raises(ServiceError, match='result_invalid'):
            editorial.validate_review(tampered, json.loads(raw))
    original_binding = deepcopy(binding)
    original_binding['files']['SKILL.md'] += ' altered'
    with pytest.raises(ServiceError, match='evaluation_skill_binding_changed'):
        gateway.document({'audience': 'general'}, {'shots': [{'id': 'shot-4'}]}, original_binding)


def test_catalog_prepares_separate_disabled_editorial_route():
    manifests = {editorial.BUNDLE_REVISION: json.loads((editorial.BUNDLE_ROOT / 'manifest.json').read_bytes())}
    current = public_config()
    merged, hosts, report = prepare_joint_plan_catalog(current, worker_image=IMAGE,
        resource_manifests=manifests, source_pool_id='existing-pool', editorial=True)
    host, policy, agent_binding = candidate_config(hosts[editorial.PROFILE])
    assert not host.profile.enabled and not policy.enabled and agent_binding.acceptance is None
    assert merged['routes'][:-1] == current['routes']
    assert merged['callers'][-1]['profiles'] == [editorial.PROFILE]
    assert merged['callers'][-1]['token_ref'] == 'video-joint-plan-editorial'
    assert report['combinations'][0]['max_model_calls_per_attempt'] == 6
