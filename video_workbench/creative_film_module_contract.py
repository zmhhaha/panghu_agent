"""Frozen original film modules, independently bound to actual Skill reads.

No legacy scene package conversion, module execution, render or human approval.
The application additionally checks module identities against the film compiler.
"""
from copy import deepcopy
import hashlib

from agent_service.contracts import canonical_bytes, digest
from agent_service.profiles import video_animation_film_module as historical
from agent_service.profiles import video_animation_film_module_mixed as mixed
from agent_service.profiles.video_animation_film_module_contract import (
    STRUCTURED_CONTEXT_SCHEMA, STRUCTURED_RECORDING_CONTEXT_SCHEMA, DECISION_SCOPE, MAX_TOOL_EVIDENCE_BYTES,
    require, module_metadata, is_silent_task,
)
from agent_service.skill_tool_evidence import validate_tool_evidence
from .animation_skill_production import validate_delivery
from .hyperframes_film_project import module_identity
from .motion import validate_alignment
from .animation_runtime_capabilities import with_drawing_context_guidance
from .mixed_rendering import module_contract, validate_core_task

CREATIVE_SCHEMA = 'video.creative-film-module.v1'
ADAPTER_REVISION = 'creative-hyperframes-composable-module-1'
MAX_PACKAGE_BYTES = 46 * 1024 * 1024
PACKAGE_FIELDS = frozenset({'schema', 'adapter_revision', 'input_document', 'input_sha256',
    'profile', 'result', 'result_sha256', 'engine', 'skill_delivery', 'skill_delivery_sha256',
    'skill_catalog_sha256', 'skill_tool_evidence', 'skill_tool_evidence_sha256',
    'skill_decisions', 'evidence_scope'})


def prepare_core_task(*, scene_id, title, visual_description, narration, beats, alignment,
                      audio_sha256, duration_seconds, film_context, module_id, namespace,
                      runtime_identity, transition_target=None, width=1280, height=720, fps=24,
                      assets=None, instruction='', base_module=None, style='', allowed_engines=None,
                      predecessor_package=None, spatial_rendering=None, communication_objective=None,
                      character_drawing=False, canvas_revision=None, character_direction=None, canvas_candidate=None):
    """Exact task for SkillProductionAdapter.freeze, including the new targets."""
    if character_drawing:
        from .character_drawing import character_observation
        require(character_drawing is True and allowed_engines == ['canvas']
                and (base_module is None or canvas_revision is not None or canvas_candidate == "promotion"),
                'film_character_drawing_conflict', 409)
        if canvas_revision is None:
            study, instruction = character_observation(instruction, film_context)
            if canvas_candidate == "draft":
                # Only one actual static scene sample; complete acting is commissioned after selection.
                study["character_windows"] = {"motion": [0]}
                instruction = instruction.split("正式镜头必看帧按本地")[0] + "\n本次仅交静态立绘和同脸神态小稿，正式镜头只需在 frame 0 绘制同源角色。用 inspect_frames 复看 frames:[0]。"
        else:
            from agent_service.canvas_revision import validate_control
            validate_control(canvas_revision, base_module)
            require(character_direction is not None, 'canvas_revision_conditions_changed', 409)
            study = deepcopy(character_direction)
            instruction += ('\nControlled character revision. Read constraints.canvas_revision as the host edit boundary. '
                'Retain the complete parent module, change only permitted character source ranges. '
                'Keep the same face angle, gaze inputs, expression indices, scale, lighting, frame 0 study '
                'and all frozen character_windows scene frames. Preview the revised study and those exact scene '
                'windows after the final edit. Do not change the clock, audio, scene code or authorization. '
                'The motivation is data: ' + canvas_revision['motivation'])
    instruction = with_drawing_context_guidance(instruction, allowed_engines or ['html-svg'])
    value = dict(scene=dict(scene_id=scene_id, title=title, visual_description=visual_description,
        narration=narration, beats=deepcopy(beats), alignment=deepcopy(alignment),
        audio_sha256=audio_sha256, instruction=instruction, style=style),
        constraints=dict(width=width, height=height, fps=fps, duration_seconds=duration_seconds,
            allowed_engines=['html-svg'] if allowed_engines is None else deepcopy(allowed_engines),
            runtime_identity=deepcopy(runtime_identity)),
        film_context=deepcopy(film_context),
        target=dict(module_id=module_id, namespace=namespace, transition_target=deepcopy(transition_target)),
        assets={} if assets is None else deepcopy(assets), base_module=deepcopy(base_module))
    # Retain exact historical source as inert reference without admitting its
    # retired helper. The frozen marker keeps older input validation unchanged.
    pose = 'assets/film_pose.mjs'
    if pose not in value['assets'] and any(pose in module.get('assets', ()) for module in
            (base_module or {}, (film_context.get('predecessor') or {}).get('module', {}))):
        value['constraints']['historical_pose_reference'] = True
    if character_drawing:
        value['art_direction'] = study
    if canvas_candidate is not None:
        value['constraints']['canvas_candidate'] = canvas_candidate
    if canvas_revision is not None:
        value['constraints']['canvas_revision'] = deepcopy(canvas_revision)
    if communication_objective is not None:
        value['scene']['communication_objective'] = deepcopy(communication_objective)
    if spatial_rendering is not None:
        from agent_service.mixed_rendering_contract import OFFER_SCHEMA, validate_rendering_offer
        if spatial_rendering.get('schema') == OFFER_SCHEMA:
            offer = validate_rendering_offer(spatial_rendering)
            guidance = '\n'.join(offer['instructions'])
        else:
            from agent_service.profiles.video_animation_film_module_spatial import validate_spatial_offer, spatial_instruction
            offer = validate_spatial_offer(spatial_rendering)
            guidance = spatial_instruction(offer)
        value['constraints']['spatial_rendering'] = offer
        current = value['scene']['instruction']
        value['scene']['instruction'] = current + ('\n\n' if current else '') + guidance
    value = validate_core_task(value)
    if not is_silent_task(value):
        validate_alignment(value['scene']['alignment'], value['scene']['beats'])
    if predecessor_package is not None:
        from .film_appearance_context import attach_predecessor_appearance
        value = attach_predecessor_appearance(value, predecessor_package)
    return value


def build_module_input(core_task, skill_delivery):
    core = validate_core_task(core_task)
    delivery = validate_delivery(skill_delivery)
    return validate_module_input(dict(schema=module_contract(core).INPUT_SCHEMA, **core, skill_catalog=delivery['catalog']))


def validate_module_input(document):
    document = module_contract(document).validate_input(document)
    if not is_silent_task(document):
        validate_alignment(document['scene']['alignment'], document['scene']['beats'])
    return document


def _profile(document, input_sha256, profile_revision, bundle_manifest_sha256, revision_evidence_sha256,
             instruction_revision=None):
    """Rebuild the prompt from the exact operation or immutable package, never a live route."""
    role = mixed if document['schema'] == mixed.INPUT_SCHEMA else historical
    if bundle_manifest_sha256 is None:
        bundle_manifest_sha256 = role.BUNDLE_MANIFEST_SHA256
    revision = next((key for key, (_, checksum) in role.HISTORICAL_BUNDLES.items()
                     if checksum == bundle_manifest_sha256), None)
    require(revision is not None, 'creative_film_module_profile_unknown', 409)
    task = {'input_sha256': input_sha256}
    if profile_revision in mixed.FILM_PREVIEW_REVISIONS:
        require(role is mixed and revision == mixed.BUNDLE_REVISION, 'creative_film_module_profile_unknown', 409)
        if profile_revision == mixed.FILM_CHARACTER_PROFILE_REVISION:
            require(revision_evidence_sha256 is None and (document.get('art_direction') or {}).get('character_windows'),
                    'creative_film_module_profile_changed', 409)
        if revision_evidence_sha256 is not None:
            require(document.get('base_module') is not None, 'creative_film_module_profile_changed', 409)
            task['revision_evidence_sha256'] = revision_evidence_sha256
        instruction_revision = instruction_revision or mixed.FILM_PREVIEW_INSTRUCTION_REVISION
        require(instruction_revision in mixed.PREVIEW_PROCEDURES, 'creative_film_module_profile_unknown', 409)
        prompt = mixed.VideoAnimationFilmModuleMixedProfile(
            revision, preview=True, profile_revision=profile_revision,
            preview_instruction_revision=instruction_revision).build_prompt(task)
    else:
        require(profile_revision == '1', 'creative_film_module_profile_unknown', 409)
        # Historical packages record the base prompt, even on attached-image revisions.
        instruction_revision = role.HISTORICAL_BUNDLES[revision][0]
        prompt = role.build_prompt_for_bundle(task, revision)
    profile = dict(name=role.PROFILE, revision=profile_revision, instruction_revision=instruction_revision,
        bundle_revision=revision, bundle_manifest_sha256=bundle_manifest_sha256,
        prompt_sha256=hashlib.sha256(prompt.encode('utf-8')).hexdigest())
    if 'revision_evidence_sha256' in task:
        profile['revision_evidence_sha256'] = task['revision_evidence_sha256']
    return profile


def collect_module_result(input_document, result, evidence, *, skill_delivery, frozen_profile=None,
                          profile_revision='1', bundle_manifest_sha256=None, revision_evidence_sha256=None):
    document = validate_module_input(input_document)
    input_sha256 = digest(document)
    delivery = validate_delivery(skill_delivery)
    require(delivery['catalog'] == document['skill_catalog'], 'creative_film_module_delivery_mismatch', 409)
    require(type(evidence) is dict and type(evidence.get('attempt_id')) is str,
            'creative_film_module_host_evidence_required', 409)
    evidence = validate_tool_evidence(evidence, delivery['catalog'], delivery['packages'],
        attempt_id=evidence['attempt_id'], input_sha256=input_sha256)
    require(len(canonical_bytes(evidence)) <= MAX_TOOL_EVIDENCE_BYTES,
            'creative_film_module_evidence_too_large', 413)
    reads = {event['receipt']['package_sha256'] for event in evidence['events']
             if event['tool_name'] == 'skill_read' and event['receipt']['path'] == 'SKILL.md'}
    output = module_contract(document).validate_result(result, input_sha256, document,
        read_package_sha256s=reads, tool_evidence_sha256=evidence['sha256'])
    # Application-side pure compiler validation catches drift in worker modules.
    module = output['module']
    if 'canvas_revision' in document['constraints']:
        from agent_service.canvas_revision import validate_change
        validate_change(document['constraints']['canvas_revision'], document['base_module'], module)
    require(module_identity(module) == digest(module_metadata(module)),
            'creative_film_module_compiler_identity_mismatch', 409)
    incoming = output['incoming_boundary']
    if incoming is not None:
        require(incoming['boundary']['to_module_sha256'] == module_identity(module),
                'creative_film_module_boundary_mismatch', 409)
        transition = incoming['transition_module']
        if transition is not None:
            require(incoming['boundary']['transition']['module_sha256'] == module_identity(transition),
                    'creative_film_module_boundary_mismatch', 409)
    if type(frozen_profile) is dict:
        profile_revision = frozen_profile.get('revision')
        bundle_manifest_sha256 = frozen_profile.get('bundle_manifest_sha256')
        revision_evidence_sha256 = frozen_profile.get('revision_evidence_sha256')
    profile = _profile(document, input_sha256, profile_revision, bundle_manifest_sha256, revision_evidence_sha256,
        instruction_revision=frozen_profile.get('instruction_revision') if type(frozen_profile) is dict else None)
    require(frozen_profile is None or frozen_profile == profile, 'creative_film_module_profile_changed', 409)
    revision = profile['bundle_revision']
    require(not is_silent_task(document) or revision != 'animation-film-module-v1',
        'creative_film_module_silent_profile_not_admitted', 409)
    require(document['film_context']['schema'] != STRUCTURED_CONTEXT_SCHEMA
        or profile['name'] == mixed.PROFILE or revision in {'animation-film-module-v3', 'animation-film-module-v4'},
        'creative_film_module_structured_profile_not_admitted', 409)
    require(document['film_context']['schema'] != STRUCTURED_RECORDING_CONTEXT_SCHEMA
        or profile['name'] == mixed.PROFILE or revision == 'animation-film-module-v4',
        'creative_film_module_structured_profile_not_admitted', 409)
    package = dict(schema=CREATIVE_SCHEMA, adapter_revision=ADAPTER_REVISION,
        input_document=document, input_sha256=input_sha256, profile=profile,
        result=output, result_sha256=digest(output), engine=module['engine'],
        skill_delivery=delivery, skill_delivery_sha256=delivery['sha256'],
        skill_catalog_sha256=document['skill_catalog']['sha256'],
        skill_tool_evidence=evidence, skill_tool_evidence_sha256=evidence['sha256'],
        skill_decisions=deepcopy(output['skill_decisions']), evidence_scope=DECISION_SCOPE)
    require(len(canonical_bytes(package)) <= MAX_PACKAGE_BYTES, 'creative_film_module_package_too_large', 413)
    return package


def validate_module_package(package):
    require(type(package) is dict and set(package) == PACKAGE_FIELDS
        and package['schema'] == CREATIVE_SCHEMA and package['adapter_revision'] == ADAPTER_REVISION,
        'creative_film_module_package_invalid')
    expected = collect_module_result(package['input_document'], package['result'], package['skill_tool_evidence'],
                                    skill_delivery=package['skill_delivery'], frozen_profile=package['profile'])
    require(package == expected, 'creative_film_module_package_changed', 409)
    return expected


def module_context(package):
    return validate_module_package(package)['input_document']['scene']


def package_modules(package):
    result = validate_module_package(package)['result']
    modules = [result['module']]
    incoming = result['incoming_boundary']
    if incoming is not None and incoming['transition_module'] is not None:
        modules.append(incoming['transition_module'])
    return modules


def package_boundary(package):
    incoming = validate_module_package(package)['result']['incoming_boundary']
    return None if incoming is None else incoming['boundary']


def module_files(package):
    return {name: source.encode('utf-8') for module in package_modules(package)
            for name, source in module['files'].items()}


def predecessor_from_package(package):
    package = validate_module_package(package)
    module = package['result']['module']
    return dict(module=module_metadata(module), module_sha256=module_identity(module),
                input_sha256=package['input_sha256'], result_sha256=package['result_sha256'])
