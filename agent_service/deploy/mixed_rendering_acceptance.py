"""Attest exact stopped mixed-rendering planner, author and resource candidates.

Only original operator captures are accepted. This performs no Agent/model,
renderer, route activation or deployment, and grants no subjective approval.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import hashlib
import os
from pathlib import Path
import re
import time

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.deploy.acceptance_probe import candidate_config
from agent_service.profiles.video_animation_film_module_mixed import (
    FILM_PREVIEW_PROFILES, FILM_CHARACTER_PROFILE_REVISION, FILM_CHARACTER_TIMEOUT_SECONDS, PROFILE as FILM_PROFILE,
    FILM_SHOT_PROFILE_REVISION, FILM_SHOT_TIMEOUT_SECONDS,
)
from agent_service.deploy.animation_creation_acceptance import (
    CHECKS, ISOLATION, _capture, _directory, _pod_stop, _save, _source_package)
from agent_service.deploy.candidate_scenario import PARENT_FILES, verify_parent
from agent_service.pi_cage import PI_CAGE_REPOSITORY, PI_CAGE_REVISION, PI_VERSION
from agent_service.model_proxy import profile_model_call_limit
from agent_service.deploy.mixed_rendering_catalog import PROFILES, SUITES, role as profile_module
from agent_service.profiles import implementation
from agent_service.profiles.video_joint_plan_mixed import (
    PROFILE as JOINT_PLAN_PROFILE, JOINT_PLAN_TIMEOUT_PROFILE_REVISION, JOINT_PLAN_TIMEOUT_SECONDS,
)
from agent_service.animation_skills_contract import bundle_files
from agent_service.skill_tool_evidence import load_skill_bundle, validate_tool_evidence
from agent_service.skill_tools import (FILM_PREVIEW_ENVIRONMENT_NAME, FILM_PREVIEW_EXTENSION_SHA256, TOOL_SCOPE,
    FILM_REVISION_ENVIRONMENT_NAME, FILM_REVISION_EXTENSION_SHA256,
    SKILL_TOOLS_ENVIRONMENT_NAME, SKILL_TOOLS_EXTENSION_SHA256, SKILL_TASK_EXTENSION_SHA256,
    skill_tools_environment_revision)
from agent_service.film_revision_evidence import MANIFEST_NAME as REVISION_MANIFEST_NAME, validate_revision_evidence
from agent_service.profiles.video import decode_video_json
from agent_service.registry import binding_fingerprint, required_model_capabilities
from agent_service.worker_entry import HostConfig, _host_registry, accepted_host, host_policy
from video_workbench.animation_candidate_import import EXPORT_NAMES, _pod
from video_workbench.visual_sampling import verify_delivery


EVIDENCE_NAME = 'animation-skill-tool-evidence.json'
NOT_CLAIMED = ['offline_hmac_reverification', 'production_api_dispatcher_end_to_end',
    'business_user_approval', 'subjective_animation_quality', 'model_understanding', 'producer_admission', 'resource_creation',
    'whole_video_watched', 'audio_quality', 'narration_quality', 'method_application', 'other_profiles_or_images']
SHA = re.compile(r'[0-9a-f]{64}\Z')


def require(value, code='mixed_rendering_admission_invalid'):
    if not value:
        raise ServiceError(code, 422)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _profile_revision_allowed(profile, revision):
    return profile in PROFILES and (revision == '1' or
        (profile, revision) in FILM_PREVIEW_PROFILES or
        (profile, revision) == (JOINT_PLAN_PROFILE, JOINT_PLAN_TIMEOUT_PROFILE_REVISION))


def _bundle(package, registry, binding, policy):
    require(binding.profile_revision == policy.revision
        and _profile_revision_allowed(binding.profile, binding.profile_revision),
        'mixed_rendering_admission_profile_not_allowed')
    module = profile_module(binding.profile)
    handler = implementation(binding.profile, binding.profile_revision)
    contract = registry.contract(binding.profile, binding.profile_revision)
    bundle = registry.bundle(binding.bundle.name, binding.bundle.revision)
    environment = registry.environment(binding.tool_environment.name, binding.tool_environment.revision)
    tools = set(handler.required_tools)
    preview = (binding.profile, binding.profile_revision) in FILM_PREVIEW_PROFILES
    require(bundle.name == binding.profile.replace('.', '-') and bundle.revision == module.BUNDLE_REVISION
        and contract.task_schema == handler.task_schema and contract.output_schema == handler.output_schema
        and all(getattr(contract, key) == value for key, value in handler.limits.as_dict().items())
        and set(environment.capabilities) == {handler.output_schema}
        and set(bundle.required_tools) == (TOOL_SCOPE if preview else tools)
        and set(contract.required_tools) == set(environment.tools) == tools,
        'mixed_rendering_admission_contract_mismatch')
    if (binding.profile, binding.profile_revision) == (FILM_PROFILE, FILM_CHARACTER_PROFILE_REVISION):
        require(contract.max_timeout_seconds == FILM_CHARACTER_TIMEOUT_SECONDS,
            'mixed_rendering_admission_contract_mismatch')
    if (binding.profile, binding.profile_revision) == (FILM_PROFILE, FILM_SHOT_PROFILE_REVISION):
        require(contract.max_timeout_seconds == FILM_SHOT_TIMEOUT_SECONDS,
            'mixed_rendering_admission_contract_mismatch')
    if (binding.profile, binding.profile_revision) == (JOINT_PLAN_PROFILE, JOINT_PLAN_TIMEOUT_PROFILE_REVISION):
        require(contract.max_timeout_seconds == JOINT_PLAN_TIMEOUT_SECONDS,
            'mixed_rendering_admission_contract_mismatch')
    if 'skill_search' in tools:
        require(environment.name in {SKILL_TOOLS_ENVIRONMENT_NAME, FILM_REVISION_ENVIRONMENT_NAME,
                                      FILM_PREVIEW_ENVIRONMENT_NAME}
            and preview == (environment.name == FILM_PREVIEW_ENVIRONMENT_NAME)
            and environment.revision == skill_tools_environment_revision(environment.model_dump(mode='json'))
            and sha(_capture(package, 'read_skill_task_extension.mjs', 128 * 1024)) == SKILL_TASK_EXTENSION_SHA256
            and sha(_capture(package, 'skill_tools_extension.mjs', 128 * 1024)) == SKILL_TOOLS_EXTENSION_SHA256,
            'mixed_rendering_admission_tools_mismatch')
        if preview:
            require(sha(_capture(package, 'film_preview_extension.mjs', 128 * 1024)) == FILM_PREVIEW_EXTENSION_SHA256,
                'mixed_rendering_admission_tools_mismatch')
        if preview or environment.name == FILM_REVISION_ENVIRONMENT_NAME:
            require('vision' in binding.model_policy.capabilities
                and sha(_capture(package, 'read_film_revision_extension.mjs', 128 * 1024)) == FILM_REVISION_EXTENSION_SHA256,
                'mixed_rendering_admission_tools_mismatch')
    else:
        from agent_service.input_tools import (READ_INPUTS_ENVIRONMENT_NAME,
            READ_INPUTS_EXTENSION_SHA256, read_inputs_environment_revision)
        require(environment.name == READ_INPUTS_ENVIRONMENT_NAME
            and environment.revision == read_inputs_environment_revision(environment.model_dump(mode='json'))
            and sha(_capture(package, 'read_inputs_extension.mjs', 128 * 1024)) == READ_INPUTS_EXTENSION_SHA256,
            'mixed_rendering_admission_tools_mismatch')
    require(set(required_model_capabilities(handler)) <= set(binding.model_policy.capabilities),
        'mixed_rendering_admission_model_policy_mismatch')
    root = package / 'resources' / module.BUNDLE_REVISION
    raw = _capture(root, 'manifest.json', 65536)
    require(sha(raw) == module.BUNDLE_MANIFEST_SHA256, 'mixed_rendering_admission_resource_mismatch')
    manifest = decode_video_json(raw)
    require(type(manifest) is dict and set(manifest) == {'bundle_revision', 'automatic_updates',
        'upstream_content_vendored', 'license', 'local_files'}
        and manifest['bundle_revision'] == module.BUNDLE_REVISION
        and manifest['automatic_updates'] is False and manifest['upstream_content_vendored'] is False
        and manifest['license'] == 'MIT', 'mixed_rendering_admission_resource_mismatch')
    rows = manifest['local_files']
    require(type(rows) is list and len(rows) == len(module.BUNDLE_FILES)
        and all(type(row) is dict and set(row) == {'path', 'sha256'} for row in rows)
        and {row['path'] for row in rows} == module.BUNDLE_FILES, 'mixed_rendering_admission_resource_mismatch')
    measured = {'manifest.json': sha(raw)}
    for row in rows:
        measured[row['path']] = sha(_capture(root, row['path'], 128 * 1024))
        require(measured[row['path']] == row['sha256'], 'mixed_rendering_admission_resource_mismatch')
    require({row.name: row.sha256 for row in bundle.resources} == measured,
        'mixed_rendering_admission_resource_mismatch')
    return measured


def _role_capture(root, envelope, result, raw):
    """Check original immutable inputs, stopped artifacts and host tool receipts."""
    require(_profile_revision_allowed(envelope.profile, envelope.profile_revision),
        'mixed_rendering_admission_profile_not_allowed')
    module = profile_module(envelope.profile)
    handler = implementation(envelope.profile, envelope.profile_revision)
    inputs = {item.name: item.content() for item in envelope.inputs}
    require(len(inputs) == len(envelope.inputs) and module.INPUT_NAME in inputs
        and len(inputs) <= handler.limits.max_input_files
        and sum(map(len, inputs.values())) <= handler.limits.max_input_total_bytes,
        'mixed_rendering_admission_input_mismatch')
    for name, value in inputs.items():
        raw[name] = _capture(root, name, handler.limits.max_input_bytes)
        require(raw[name] == value, 'mixed_rendering_admission_input_mismatch')
    document = (module.validate_joint_plan_input(decode_video_json(raw[module.INPUT_NAME]))
        if envelope.profile == 'video.joint-plan.v3' else module.validate_input(decode_video_json(raw[module.INPUT_NAME])))
    expected_task = (module.planner_task(document, digest(document))
        if envelope.profile == JOINT_PLAN_PROFILE else {'input_sha256': digest(document)})
    revision_manifest = None
    if 'revision_evidence_sha256' in envelope.task:
        require(envelope.profile == 'video.animation-film-module.v2' and REVISION_MANIFEST_NAME in inputs)
        revision_manifest = decode_video_json(inputs[REVISION_MANIFEST_NAME])
        require(type(revision_manifest) is dict and type(revision_manifest.get('frames')) is list
            and all(type(row) is dict and type(row.get('file_name')) is str for row in revision_manifest['frames']))
        revision_files = {row['file_name']: inputs.get(row['file_name']) for row in revision_manifest['frames']}
        validate_revision_evidence(dict(manifest=revision_manifest, files=revision_files))
        source = revision_manifest['source']
        require(inputs[REVISION_MANIFEST_NAME] == canonical_bytes(revision_manifest)
            and document['base_module'] is not None and source['scene_id'] == document['scene']['scene_id']
            and source['film_sha256'] == document['film_context']['film_sha256'],
            'mixed_rendering_admission_revision_evidence_mismatch')
        expected_task['revision_evidence_sha256'] = digest(revision_manifest)
    require(raw[module.INPUT_NAME] == canonical_bytes(document)
        and envelope.task == expected_task, 'mixed_rendering_admission_input_mismatch')
    skills = 'skill_search' in handler.required_tools
    if skills:
        snapshot, packages = load_skill_bundle(root)
        expected = {item.name: item.content() for item in bundle_files(snapshot, packages)}
        expected[module.INPUT_NAME] = canonical_bytes(document)
        if revision_manifest is not None:
            expected[REVISION_MANIFEST_NAME] = inputs[REVISION_MANIFEST_NAME]
            expected.update(revision_files)
        require(document['skill_catalog'] == snapshot and inputs == expected,
            'mixed_rendering_admission_input_mismatch')
    else:
        require(set(inputs) == {module.INPUT_NAME}, 'mixed_rendering_admission_input_mismatch')
    artifact_names = {module.RESULT_NAME, EVIDENCE_NAME} if skills else {module.RESULT_NAME}
    require(len(result.artifacts) == len(artifact_names)
        and {item.name for item in result.artifacts} == artifact_names,
        'mixed_rendering_admission_artifact_mismatch')
    for item in result.artifacts:
        raw[item.name] = _capture(root, item.name, handler.limits.max_artifact_file_bytes)
        require(item.content() == raw[item.name], 'mixed_rendering_admission_artifact_mismatch')
    value = decode_video_json(raw[module.RESULT_NAME])
    facts = {}
    if revision_manifest is not None:
        facts['_revision_manifest'] = revision_manifest
    if skills:
        evidence = validate_tool_evidence(decode_video_json(raw[EVIDENCE_NAME]), snapshot, packages,
            attempt_id=envelope.attempt_id, input_sha256=digest(document))
        reads = {event['receipt']['package_sha256'] for event in evidence['events']
            if event['tool_name'] == 'skill_read' and event['receipt']['path'] == 'SKILL.md'}
        validator = module.validate_joint_plan_result if envelope.profile == 'video.joint-plan.v3' else module.validate_result
        artifact = validator(value, digest(document), document, read_package_sha256s=reads,
            tool_evidence_sha256=evidence['sha256'])
        facts.update(skill_catalog_sha256=snapshot['sha256'], skill_tool_evidence_sha256=evidence['sha256'],
            skill_decisions=artifact['skill_decisions'], actual_root_read_count=len(reads),
            skill_use_required=False)
    else:
        artifact = module.validate_result(value, digest(document), document)
        facts['resource_node_count'] = len(artifact['resource_plan']['nodes'])
    if envelope.profile == 'video.joint-plan.v3':
        facts['planned_segment_count'] = len(artifact['scenes'])
        facts['scene_rendering_choices_sha256'] = {scene['segment_id']: digest(scene['rendering_choices'])
            for scene in artifact['scenes']}
    elif envelope.profile == 'video.animation-film-module.v2':
        from agent_service.profiles.video_animation_film_module_mixed_contract import module_metadata
        facts['rendering_selection'] = artifact['rendering_selection']
        facts['module_sha256'] = digest(module_metadata(artifact['module']))
    require(raw[module.RESULT_NAME] == canonical_bytes(artifact), 'mixed_rendering_admission_output_not_canonical')
    return document, artifact, inputs, facts


def _preview_delivery(observation, receipt, calls):
    """Require real tool-returned images in a completed upstream request."""
    previews = observation.get('film_previews')
    require(type(previews) is list and 1 <= len(previews) <= 4, 'mixed_rendering_admission_preview_required')
    require(any(type(row) is dict and 'components' not in row for row in previews),
            'mixed_rendering_admission_scene_required')
    deliveries = []
    for preview in previews:
        require(type(preview) is dict and set(preview) - {'components'} == {'output_sha256', 'frames', 'image_sha256s'}
            and type(preview['output_sha256']) is str and SHA.fullmatch(preview['output_sha256'])
            and type(preview['frames']) is list and type(preview['image_sha256s']) is list
            and 1 <= len(preview['frames']) == len(preview['image_sha256s']) <= 6
            and all(type(frame) is int and 0 <= frame < 1440 for frame in preview['frames'])
            and preview['frames'] == sorted(set(preview['frames'])), 'mixed_rendering_admission_preview_invalid')
        if 'components' in preview:
            from agent_service.profiles.video_animation_film_module_mixed_contract import ART_ID
            ids = preview['components']
            require(type(ids) is list and 1 <= len(ids) <= 8
                and all(type(key) is str and ART_ID.fullmatch(key) for key in ids)
                and len(set(ids)) == len(ids), 'mixed_rendering_admission_preview_invalid')
        frames = [dict(file_name=f'frame-{frame}.jpg', sha256=checksum)
                  for frame, checksum in zip(preview['frames'], preview['image_sha256s'], strict=True)]
        delivery = verify_delivery(frames, None, receipt)
        require(any(call.get('body_sha256') == delivery['model_request_sha256'] for call in calls),
            'mixed_rendering_admission_preview_delivery_mismatch')
        deliveries.append(dict(preview, delivery=delivery))
    return deliveries


def assess_candidate(candidate_dir, *, source_root=None):
    """Read one exact new-role capture; write nothing and invoke no processes."""
    directory = _directory(candidate_dir)
    root = _directory(directory / 'candidate-output')
    raw = {name:_capture(root, name) for name in (*EXPORT_NAMES, 'uid-reservation.json', 'worker.log')}
    docs = {name:decode_video_json(value) for name,value in raw.items() if name.endswith('.json')}
    require(all(type(value) is dict for value in docs.values()))
    envelope, result = verify_parent({name:docs[name] for name in PARENT_FILES.values()})
    require(_profile_revision_allowed(envelope.profile, envelope.profile_revision) and envelope.engine == 'pi'
        and not envelope.checkpoint_inputs and envelope.checkpoint_ref is None,
        'mixed_rendering_admission_profile_not_allowed')
    profile, proof = envelope.profile, result.stop_receipt
    module = profile_module(profile)
    document, artifact, inputs, facts = _role_capture(root, envelope, result, raw)
    record, observation = docs['candidate-evidence.json'], docs['candidate-result.json']['observations']
    host, policy, binding = candidate_config(docs['host-config.json'])
    registry = _host_registry(host)
    revision_manifest = facts.pop('_revision_manifest', None)
    preview = binding.tool_environment.name == FILM_PREVIEW_ENVIRONMENT_NAME
    require(preview or (revision_manifest is not None) == (binding.tool_environment.name == FILM_REVISION_ENVIRONMENT_NAME),
        'mixed_rendering_admission_revision_evidence_required')
    if revision_manifest is not None or preview:
        receipt = record.get('model_image_evidence')
        require(type(receipt) is dict and receipt.get('schema') == 'agent-model-image-evidence.v1'
            and receipt.get('job_id') == envelope.job_id and receipt.get('attempt_id') == envelope.attempt_id
            and receipt.get('request_sha256') == envelope.request_sha256,
            'mixed_rendering_admission_revision_delivery_mismatch')
        if revision_manifest is not None:
            facts['revision_model_delivery'] = verify_delivery(revision_manifest['frames'], inputs, receipt)
    combination = binding_fingerprint(registry.contract(profile, envelope.profile_revision),
        registry.bundle(binding.bundle.name, binding.bundle.revision),
        registry.environment(binding.tool_environment.name, binding.tool_environment.revision), binding)
    require(policy.matches(envelope) and policy.execution_binding == envelope.execution_binding
        and record.get('schema_version') == 'agent-candidate-probe.v1'
        and record.get('candidate_only') is True and record.get('candidate_scope_only') is True
        and record.get('production_acceptance_created') is False and record.get('production_routes_changed') is False
        and record.get('profile_revision') == envelope.profile_revision
        and record.get('binding_id') == binding.id and record.get('binding_revision') == binding.revision
        and record.get('combination_sha256') == combination
        and record.get('execution_binding_sha256') == envelope.execution_binding.sha256
        and record.get('observations') == observation
        and type(record.get('artifact_count')) is int and record['artifact_count'] == len(result.artifacts)
        and record.get('artifacts') == [dict(name=item.name, sha256=sha(raw[item.name]),
            bytes=len(raw[item.name])) for item in result.artifacts]
        and proof is not None and proof.fence == envelope.fence and proof.engine == envelope.engine
        and 0 < proof.observed_at <= time.time() + 5 and len(set(proof.resource_ids)) == len(proof.resource_ids),
        'mixed_rendering_admission_controller_mismatch')
    scenario = docs['scenario.json']
    require(set(scenario) == {'schema_version','candidate_scope_only','scenario_id','profile',
        'timeout_seconds','task','inputs','business_export','parent'}
        and scenario.get('schema_version') == 'agent-candidate-scenario.v1'
        and scenario.get('candidate_scope_only') is True and scenario.get('profile') == profile
        and scenario.get('task') == envelope.task and scenario.get('business_export') is None
        and scenario.get('parent') is None and type(scenario.get('inputs')) is list
        and len(scenario['inputs']) == len(inputs)
        and {row.get('name'):(row.get('sha256'),row.get('bytes')) for row in scenario['inputs']}
        == {name:(sha(value),len(value)) for name,value in inputs.items()},
        'mixed_rendering_admission_scenario_mismatch')
    package = _source_package(source_root)
    measured_bundle = _bundle(package, registry, binding, policy)
    harness = sha(_capture(package, 'deploy/acceptance_probe.py').decode().replace('\r\n','\n').encode())
    scenario_harness = sha(_capture(package, 'deploy/candidate_scenario.py').decode().replace('\r\n','\n').encode())
    require(observation.get('harness_sha256') == record.get('harness_sha256') == harness
        and observation.get('scenario') == record.get('scenario')
        and record.get('scenario',{}).get('scenario_harness_sha256') == scenario_harness,
        'mixed_rendering_admission_harness_mismatch')
    maps = [row for row in docs['manifest.json'].get('items',[]) if row.get('kind') == 'ConfigMap'
            and row.get('metadata',{}).get('name') == directory.name]
    require(len(maps) == 2 and {row['metadata'].get('namespace') for row in maps}
        == {'agent-service','agent-workers'} and all(row.get('immutable') is True for row in maps)
        and maps[0].get('data') == maps[1].get('data') and type(maps[0].get('data')) is dict,
        'mixed_rendering_admission_harness_mismatch')
    projected = maps[0]['data']
    expected_host = deepcopy(docs['host-config.json'])
    expected_host['model']['proxy_base_url'] = 'http://' + directory.name + '.agent-service.svc.cluster.local:8080/v1'
    require(set(projected) == {'config.json','acceptance_probe.py','candidate_scenario.py','scenario.json'}
        and decode_video_json(projected.get('config.json')) == expected_host
        and sha(projected.get('acceptance_probe.py','').encode()) == harness
        and sha(projected.get('candidate_scenario.py','').encode()) == scenario_harness
        and decode_video_json(projected.get('scenario.json')) == scenario,
        'mixed_rendering_admission_harness_mismatch')
    capability = observation.get('capability',{})
    require(capability.get('engine') == 'pi' and capability.get('package_measured') is True
        and type(capability.get('allowed_tools')) is list
        and all(type(tool) is str for tool in capability['allowed_tools'])
        and len(capability['allowed_tools']) == len(set(capability['allowed_tools']))
        and set(capability['allowed_tools']) == set(implementation(profile, envelope.profile_revision).required_tools)
        and capability.get('pi_cage_repository') == PI_CAGE_REPOSITORY
        and capability.get('pi_cage_revision') == PI_CAGE_REVISION and capability.get('pi_version') == PI_VERSION
        and type(capability.get('node_version')) is str and re.fullmatch(r'24\.\d+\.\d+',capability['node_version']),
        'mixed_rendering_admission_capability_missing')
    reservation = docs['uid-reservation.json']
    uid, node = reservation.get('uid_start'), reservation.get('node')
    require(type(uid) is int and 65536 <= uid <= 2**31-4 and reservation.get('uid_count') == 3
        and reservation.get('reusable') is False and reservation.get('name') == directory.name
        and type(node) is str and bool(node), 'mixed_rendering_admission_uid_missing')
    isolation = observation.get('isolation',{})
    confinement = isolation.get('controller_confinement',{})
    require(all(isolation.get(key) is True for key in ISOLATION)
        and isolation.get('groups') == [] and isolation.get('uid') == [uid+2]*3
        and {'uid:'+str(uid),'uid:'+str(uid+1)} <= set(proof.resource_ids)
        and confinement.get('no_new_privileges') is True and confinement.get('seccomp_filtering') is True
        and confinement.get('apparmor_label') == 'agent-capsule-inputs (enforce)',
        'mixed_rendering_admission_isolation_missing')
    planned = {(row['metadata']['namespace'],row['metadata']['name']):row
        for row in docs['manifest.json'].get('items',[]) if row.get('kind') == 'Pod'}
    require(len(planned) == sum(row.get('kind') == 'Pod' for row in docs['manifest.json']['items']) == 2,
            'mixed_rendering_admission_pod_mismatch')
    stopped = {}
    for namespace, role in (('agent-workers','worker'),('agent-service','proxy')):
        pod = docs[role+'-pod.json']
        require((namespace,directory.name+'-'+role) in planned,'mixed_rendering_admission_pod_mismatch')
        _pod(pod, planned[namespace,directory.name+'-'+role], envelope.image_digest, completed_worker=role=='worker')
        stopped[role] = _pod_stop(pod,worker=role=='worker',proof=proof,uid=uid,node=node)
    require(stopped['worker']['pod_uid'] == record.get('pod_uid') != stopped['proxy']['pod_uid'],
            'mixed_rendering_admission_pod_mismatch')
    calls = record.get('model_calls')
    require(type(calls) is list and 1 <= len(calls) <= profile_model_call_limit(profile, 64)
        and all(type(row) is dict
        and row.get('state') == 'complete' and type(row.get('status')) is int and row['status'] == 200
        and all(type(row.get(key)) is str and SHA.fullmatch(row[key]) for key in
                ('body_sha256','response_sha256')) for row in calls)
        and len({row['body_sha256'] for row in calls}) == len(calls),
        'mixed_rendering_admission_model_calls_missing')
    if preview:
        facts['preview_model_deliveries'] = _preview_delivery(observation, receipt, calls)
    trip = observation.get('model_round_trip',{})
    require(trip.get('api_mode') == 'responses' and type(trip.get('status')) is int and trip['status'] == 200
        and trip.get('response_sha256') in {row['response_sha256'] for row in calls},
        'mixed_rendering_admission_round_trip_missing')
    finished = []
    for line in raw['worker.log'].splitlines():
        try:
            row = decode_video_json(line)
        except ServiceError:
            continue
        if type(row) is dict and row.get('status') == 'candidate_probe_finished':
            finished.append(row)
    require(len(finished) == 1 and finished[0].get('engine') == 'pi'
        and finished[0].get('profile') == profile and finished[0].get('result_state') == 'completed'
        and type(finished[0].get('lease_expired_http_status')) is int
        and finished[0]['lease_expired_http_status'] == 401
        and finished[0].get('pod_uid') == stopped['worker']['pod_uid']
        and finished[0].get('production_acceptance_created') is False,
        'mixed_rendering_admission_real_lease_401_missing')
    summary = docs['operator-summary.json']
    require(summary.get('name') == directory.name and summary.get('status') == 'completed'
        and summary.get('profile') == profile and summary.get('engine') == 'pi'
        and summary.get('image_identity_valid') is True and summary.get('production_acceptance_created') is False
        and summary.get('production_routes_changed') is False and type(summary.get('model_calls')) is int
        and summary['model_calls'] == len(calls) and summary.get('result_state') == 'completed'
        and summary.get('lease_expiry_rejected') is True,'mixed_rendering_admission_operator_mismatch')
    require(all(_capture(root,name) == value for name,value in raw.items()),
            'mixed_rendering_admission_capture_changed')
    input_hashes = {name: sha(value) for name, value in inputs.items()}
    report = dict(schema='video-mixed-rendering-independent-review.v1', suite=SUITES[profile],
        evidence_origin='captured_real_candidate',profile=profile,profile_revision=envelope.profile_revision,engine='pi',
        candidate_name=directory.name,image_digest=envelope.image_digest,runtime_revision=envelope.runtime_revision,
        candidate_job_id=envelope.job_id,candidate_attempt_id=envelope.attempt_id,
        binding_id=binding.id,binding_revision=binding.revision,combination_sha256=combination,
        source_files_sha256={**{name:sha(value) for name,value in raw.items()}, **input_hashes},
        measured_bundle_files_sha256=measured_bundle,measured_harness_sha256=harness,
        measured_scenario_harness_sha256=scenario_harness,
        checks=dict(capability=capability,isolation=isolation,model_round_trip=trip,
            model_calls_complete=len(calls),model_proxy_lease=dict(worker_log_http_status=401),
            stopped_worker=stopped['worker'],stopped_proxy=stopped['proxy'],
            input_sha256=digest(document),output_sha256=sha(raw[module.RESULT_NAME]),
            normalized_output_sha256=digest(artifact), **facts),
        rendering_verified=False, subjective_plan_quality_approved=False,
        original_candidate_flags_preserved=True,technical_host_admission_only=True,
        production_routes_enabled=False,deployment_performed=False,model_requests=0,uid_allocations=0,
        live_http_verified=False,acceptance_created=False,not_claimed=NOT_CLAIMED)
    return host.model_dump(mode='json'), report


def review_candidate(candidate_dir, output, *, source_root=None):
    """Create a new disabled technically admitted host after all checks pass."""
    directory, output = _directory(candidate_dir), Path(output).absolute()
    require(not output.exists() and not output.is_symlink() and not output.is_relative_to(directory),
            'mixed_rendering_admission_new_output_required')
    _directory(output.parent)
    host,report = assess_candidate(directory,source_root=source_root)
    combination,profile = report['combination_sha256'],report['profile']
    name = report['binding_id']+'-'+combination[:20]
    require(len(name)<=63,'mixed_rendering_admission_host_name_invalid')
    output.mkdir(mode=0o700)
    target = output/'worker-configs'/name
    target.mkdir(mode=0o700,parents=True)
    checksum = _save(target/'acceptance-evidence.json',report)
    approval = dict(combination_sha256=combination,suite=SUITES[profile],report_sha256=checksum)
    binding = next(row for row in host['execution_catalog']['execution_bindings']
        if (row['id'],row['revision']) == (report['binding_id'],report['binding_revision']))
    require(binding.get('acceptance') is None,'mixed_rendering_admission_already_accepted')
    binding['acceptance']=approval
    config = HostConfig.model_validate(host)
    policy = host_policy(config)
    require(not policy.enabled and all(row.get('enabled') is False for row in host['execution_catalog']['routes'])
        and policy.execution_binding.combination_sha256==combination)
    _save(target/'config.json',host)
    _save(target/'acceptance.json',dict(schema_version=1,engine='pi',profile=profile,profile_revision=report['profile_revision'],
        runtime_revision=report['runtime_revision'],image_digest=report['image_digest'],model_api='openai-responses',
        checks={key:True for key in CHECKS},evidence_sha256=checksum,
        execution_binding_sha256=policy.execution_binding.sha256))
    require(accepted_host(config,target/'acceptance.json'),'mixed_rendering_admission_host_rejected')
    _save(output/'binding-approvals.json',[dict(binding_id=report['binding_id'],
        binding_revision=report['binding_revision'],acceptance=approval,host_config_map=name,
        path='worker-configs/'+name)])
    summary = dict(schema='mixed-rendering-technical-admission.v1',profile=profile,profile_revision=report['profile_revision'],suite=SUITES[profile],
        combination_sha256=combination,report_sha256=checksum,
        accepted_execution_binding_sha256=policy.execution_binding.sha256,host_config_map=name,
        accepted_host=True,enabled=False,technical_host_admission_only=True,deployment_performed=False,
        model_requests=0,uid_allocations=0,source_evidence_modified=False,live_http_verified=False,not_claimed=NOT_CLAIMED)
    _save(output/'summary.json',summary)
    return summary


def report_candidate(candidate_dir, output, *, source_root=None):
    """Write only a report; an explicit review_candidate/--accept grants admission."""
    output = Path(output).absolute()
    directory = _directory(candidate_dir)
    require(not output.exists() and not output.is_symlink() and not output.is_relative_to(directory),
            'mixed_rendering_admission_new_output_required')
    _directory(output.parent)
    _, report = assess_candidate(candidate_dir, source_root=source_root)
    _save(output, report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate-dir', required=True, type=Path)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--accept', action='store_true',
        help='Explicitly create a new disabled technically admitted host; default is report only.')
    args = parser.parse_args(argv)
    import json
    try:
        require(os.name == 'posix' and os.geteuid() == 0, 'mixed_rendering_admission_server_root_required')
        operation = review_candidate if args.accept else report_candidate
        summary = operation(args.candidate_dir, args.output, source_root=args.source)
    except (OSError, ValueError, KeyError, TypeError, ServiceError, AttributeError) as error:
        reason = error.code if isinstance(error, ServiceError) else 'malformed_capture'
        print(json.dumps(dict(status='technical_admission_rejected', enabled=False, reason=reason,
            deployment_performed=False, model_requests=0, automatic_retry=False)))
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
