from copy import deepcopy
from shutil import copytree
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.animation_skills_contract import bundle_files, freeze_skill_catalog
from agent_service.contracts import InlineFile, ServiceError, canonical_bytes, digest
from agent_service.domain_runtime import DomainExecutionProfile
from agent_service.engines import StopEvidence
from agent_service.profiles import video_joint_plan_staged as profile
from agent_service.profiles.video_joint_plan_mixed_contract import planning_method_task
from agent_service.profiles.video_joint_plan_silent_contract import SKIPPED_NARRATION
from agent_service.profiles.video_joint_plan_staged_contract import make_creative_input, make_creative_result, make_technical_input
from agent_service.profiles.video_joint_plan_staged_scenes import visual_setting_sha256
from agent_service.staging import ExecutionContext, stage_inputs
from video_workbench.joint_plan_gateway import StagedJointPlanTechnicalGateway
from test_joint_plan_profile import document


def test_silent_technical_return_through_host_and_gateway(tmp_path, monkeypatch):
    planning = dict(document(), schema_version='video-joint-plan-input.v2')
    catalog = freeze_skill_catalog([], recipient_owner='owner', consumer_id='return',
        task_sha256=digest(planning_method_task(planning)), allowed_engines=planning['allowed_engines'])
    planning['skill_catalog'] = catalog
    creative = make_creative_input(planning, dict(direction_prompt_sha256s=profile.DIRECTION_PROMPT_SHA256S,
        actor_staging_guidance=profile.ACTOR_STAGING_GUIDANCE,
        instruction_revision=profile.VISUAL_CONTINUITY_INSTRUCTION_REVISION,
        prompt_sha256s=profile._PROMPT_SHA256S_BY_REVISION[profile.VISUAL_CONTINUITY_INSTRUCTION_REVISION],
        silent_prompt_sha256s=profile.SILENT_PROMPT_SHA256S,
        silent_brief=dict(audio_mode='silent', duration_range_frames=[48, 48]), silent_manim_available=True))
    script = dict(summary='水滴带起水波。', understanding_goal='看到水波如何扩散。', visual_style='蓝白图解。',
        continuity='保持同一个落点。', segments=[dict(segment_id='drop', title='落点', source_scene_ids=[],
        source_quotes=['先看水滴。'], understanding='看到落点与波纹中心重合。', key_points=['波纹向外扩散。'], duration_seconds=2)])
    state = dict(objects='水滴与水面', lighting='漫射光', palette='蓝白', typography='无衬线')
    board = dict(visual_setting_sha256=visual_setting_sha256(planning, script), shots=[dict(
        segment_id='drop', shot_id='ring', start_frame=0, end_frame=48, visual_description='落点产生波纹。',
        visual_steps=['画出圆环。'], visual_relation='波纹与落点同心。', expression='蓝白线描。', delivery_note='',
        spatial_review=None, technique_priority='ordinary', technique_reason='', entry_state=state, exit_state=state,
        change_reason='', visual_beats=[dict(id='expand', start_frame=6, end_frame=40, description='波纹扩散。')],
        cues=[dict(id='ring-cue', beat_id='expand', frame=6)])],
        direction=dict(guide=dict(style='Blue', continuity='Fixed center', assets=[]), lead='',
            shots=[dict(shot_id='ring', action='Spread', blocking='Outward', camera='Wide', actor=False, uses=[], handoff='Still')]))
    full = make_creative_result(creative, dict(script=script, narration=SKIPPED_NARRATION, storyboard=board))
    technical = make_technical_input(creative, full)
    main = InlineFile.from_bytes(profile.TECHNICAL_INPUT_NAME, canonical_bytes(technical))
    files = [main, *bundle_files(catalog, {})]
    task = profile.technical_task(technical, main.sha256)
    attempt = str(uuid4())
    envelope = SimpleNamespace(attempt_id=attempt, profile=profile.TECHNICAL_PROFILE, profile_revision='1',
        task=task, inputs=files, checkpoint_inputs=[], checkpoint_ref=None)
    proof = StopEvidence(attempt, True, ('fixture-writer',))
    original = stage_inputs(tmp_path / 'source', attempt, files, max_bytes=profile.TECHNICAL_INPUT_MAX_BYTES,
        max_files=len(files), require_root=False, subtree='inputs')
    class Mount:
        def __init__(self, target, context): self.target, self.context = target, context
        def prepare(self): copytree(self.context.inputs.root / 'inputs', self.target / 'inputs')
        def close(self): pass
    monkeypatch.setattr(profile, 'ReadOnlyInputs', Mount)
    monkeypatch.setattr('agent_service.domain_runtime.ReadOnlyInputs', Mount)
    monkeypatch.setattr(profile, 'stage_inputs', lambda *a, **kw: stage_inputs(*a, require_root=False, **kw))
    domain = DomainExecutionProfile(SimpleNamespace(name=profile.TECHNICAL_PROFILE, revision='1',
        runtime_revision='fixture', max_timeout_seconds=60, execution_binding=None), profile.BUNDLE_REVISION)
    domain.control_root = tmp_path / 'control'
    workspace = tmp_path / attempt
    wire = dict(schema_version='1', task_id=attempt, runtime_revision='fixture', skill_bundle_revision=profile.BUNDLE_REVISION,
        timeout_seconds=60, execution_deadline_at='2030-01-02T00:00:00Z', task=task)
    request = dict(schema_version='video-joint-plan-storyboard-return.v1', input_sha256=main.sha256,
        creative_result_sha256=digest(full), affected_shot_ids=['ring'], reason='镜头过近，无法看清扩散。')
    def execute(native_wire, directory):
        directory.mkdir()
        domain.prepare_workspace(native_wire, directory)
        (directory / 'output.json').write_bytes(canonical_bytes(request))
    with domain.execution_context(ExecutionContext(inputs=original)):
        domain.execute_native_stages(execute, wire, workspace)
        evidence = domain.collect_tool_evidence(attempt)
        artifacts = domain.impl.collect_output_with_host_evidence(workspace, envelope, proof, evidence)
        output_path = workspace / 'technical' / 'run' / 'output.json'
        for changed in (dict(request, creative_result_sha256='a' * 64),
                        dict(request, skill_tool_evidence_sha256='a' * 64)):
            output_path.write_bytes(canonical_bytes(changed))
            with pytest.raises(ServiceError):
                domain.impl.collect_output_with_host_evidence(workspace, envelope, proof, evidence)

    blobs = {str(uuid4()): item.content() for item in artifacts}
    entries = [dict(artifact_id=ident, name=item.name, sha256=item.sha256, size=len(blobs[ident]))
               for ident, item in zip(blobs, artifacts)]
    job_id = str(uuid4())
    manifest = dict(schema_version='agent-artifacts.v1', job_id=job_id, attempt_id=attempt,
        files=entries, total_bytes=sum(e['size'] for e in entries), publication_authorized=False)
    manifest['sha256'] = digest(manifest)
    job = dict(state='completed', artifact_manifest_sha256=manifest['sha256'], attempt=dict(attempt_id=attempt, fence=1),
        pins=dict(profile=profile.TECHNICAL_PROFILE, profile_revision='1'), stop_proven=True,
        stop_proof=dict(stop_proven=True, attempt_id=attempt, fence=1, request_sha256='a'*64,
                        result_sha256='b'*64, resource_ids=['worker'], observed_at=1.0))
    client = SimpleNamespace(artifact_manifest=lambda _: manifest, download_artifact=lambda ident: blobs[ident])
    gateway = StagedJointPlanTechnicalGateway(client, SimpleNamespace(get_bundle=lambda *args: None))
    monkeypatch.setattr(gateway, 'poll', lambda _: job)
    monkeypatch.setattr(gateway, '_delivery', lambda _: dict(catalog=catalog, packages={}))
    collected = gateway.collect(job_id, main.sha256, technical)
    assert collected['result']['storyboard_return'] == dict(request, skill_tool_evidence_sha256=evidence['sha256'])
    with pytest.raises(ServiceError):
        gateway.collect(job_id, 'a' * 64, technical)
    bad = deepcopy(technical)
    bad['creative_result']['stages'][2]['result']['shots'][0]['shot_id'] = 'old'
    with pytest.raises(ServiceError):
        gateway.collect(job_id, digest(bad), bad)
    # A transport with a self-consistent manifest still cannot substitute host evidence.
    evidence_entry = next(row for row in entries if row['name'] == profile.TECHNICAL_EVIDENCE_NAME)
    forged = profile.decode_video_json(blobs[evidence_entry['artifact_id']])
    forged['input_sha256'] = 'f' * 64
    forged['sha256'] = digest({k: v for k, v in forged.items() if k != 'sha256'})
    forged_bytes = canonical_bytes(forged)
    blobs[evidence_entry['artifact_id']] = forged_bytes
    evidence_entry.update(sha256=__import__('hashlib').sha256(forged_bytes).hexdigest(), size=len(forged_bytes))
    manifest['total_bytes'] = sum(row['size'] for row in entries)
    manifest['sha256'] = digest({k: v for k, v in manifest.items() if k != 'sha256'})
    job['artifact_manifest_sha256'] = manifest['sha256']
    with pytest.raises(ServiceError):
        gateway.collect(job_id, main.sha256, technical)
