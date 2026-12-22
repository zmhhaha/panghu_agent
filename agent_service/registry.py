"""Reviewed task implementations and content-addressed deployment bindings.

This registry parses data only. It never imports configuration-selected modules,
downloads skills or opens execution resources. Adding a domain contract requires
an explicit reviewed implementation, not a new name for the text collector.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Literal, Mapping

from pydantic import Field, field_validator, model_validator

from .contracts import (MAX_INPUT_TOTAL_BYTES, MAX_INPUT_FILES, ExecutionBindingPins, ModelPolicy, ProfilePolicy,
                        ProfileRegistry, WireModel, digest, safe_relative_path)
from .profiles import implementation
from .animation_method_output_tools import (
    AUTHOR_OUTPUT_SCHEMA, CHECKED_AUTHOR_ENVIRONMENTS, CHECKED_AUTHOR_PROFILE,
    checked_author_environment_revision,
)
from .learning_source_tools import SOURCE_ENVIRONMENTS, checked_environment_revision
from .catalog_limits import (CATALOG_READER_MAX_BYTES, CONTRACT_RECORD_LIMIT, HISTORY_RECORD_LIMIT,
                             validate_catalog_budget)

Tool = Literal['read', 'write', 'bash', 'image', 'academic_search', 'academic_verify', 'read_inputs',
               'skill_search', 'skill_read', 'read_compilation_input', 'check_compilation_output']
ExecutionTool = Tool | Literal['render_preview', 'inspect_frames', 'inspect_motion', 'compare_versions',
                               'save_checkpoint', 'restore_checkpoint']
OutputSchema = Literal['text-output.v1', 'ppt-plan_initial-output.v1', 'ppt-plan_options-output.v1',
    'ppt-generate-output.v1', 'ppt-revise-output.v1', 'ppt-prepare-output.v1',
    'research-output.v1', 'research-revision-output.v1', 'research-plan-output.v1',
    'research-retrieve-output.v1', 'research-outline-output.v1', 'research-draft-output.v1',
    'video-storyboard-output.v1', 'video-scene-output.v1', 'video-motion-plan-output.v1',
    'video-explanation-plan-output.v1', 'video-process-plan-output.v1',
    'video-animation-experiment-output.v1', 'video-animation-observe-output.v1',
    'video-animation-review-output.v1', 'video-animation-create-output.v2',
    'video-animation-review-output.v2', 'video-animation-review-output.v3', 'video-animation-review-output.v4',
    'video-animation-method-author-output.v1', 'video-animation-method-review-output.v1',
    'video-animation-method-author-output.v2', 'video-animation-method-review-output.v2',
    'video-animation-production-output.v1', 'video-animation-film-production-output.v1',
    'video-animation-skill-production-output.v1',
    'video-animation-wikiskill-compile-output.v1',
    'video-animation-film-module-output.v1', 'video-animation-film-module-output.v2',
    'video-animation-manim-recipe-output.v1',
    'video-joint-plan-output.v1', 'video-resource-plan-output.v1',
    'video-joint-plan-output.v2', 'video-resource-plan-output.v2',
    'video-joint-plan-creative-output.v1', 'video-joint-plan-editorial-review-output.v1',
    'video-animation-collaboration-output.v1', 'video-art-studio-output.v1',
    'video-picture-learning-author-output.v1', 'video-picture-learning-review-output.v1',
    'video-picture-learning-review-output.v2',
    'video-reference-learning-author-output.v1', 'video-reference-learning-review-output.v1']

NAME = r'^[a-z][a-z0-9_.-]{0,79}$'
REVISION = r'^[A-Za-z0-9_.-]{1,100}$'
SHA256 = r'^[0-9a-f]{64}$'


class _Record(WireModel):
    @model_validator(mode='before')
    @classmethod
    def immutable_sequences(cls, value):
        if isinstance(value, dict):
            value = dict(value)
            for key in ('required_tools', 'required_model_capabilities', 'resources',
                        'tools', 'capabilities'):
                if key in value and isinstance(value[key], list):
                    value[key] = tuple(value[key])
        return value


def _unique(values):
    if len(set(values)) != len(values):
        raise ValueError('Duplicate capability')
    return tuple(sorted(values))


def required_model_capabilities(handler):
    """Model input requirements are independent of the native tool names.

    Pi's read tool produces images without a tool named ``image``. Existing
    contracts keep their original requirements; new reviewed handlers can
    require vision explicitly without widening their read/write tool scope.
    """
    required = set(getattr(handler, 'required_model_capabilities', ('text', 'tool_calls')))
    if 'image' in handler.required_tools:
        required.add('vision')
    if not {'text', 'tool_calls'} <= required <= {'text', 'tool_calls', 'vision'}:
        raise ValueError('Invalid reviewed model capability requirements')
    return tuple(sorted(required))


from .execution_budget import MAX_LIFECYCLE_SECONDS, max_timeout_seconds


class TaskContract(_Record):
    name: str = Field(pattern=NAME)
    revision: str = Field(pattern=REVISION)
    task_schema: str = Field(pattern=NAME)
    output_schema: OutputSchema
    required_tools: tuple[ExecutionTool, ...] = Field(min_length=2, max_length=10)
    required_model_capabilities: tuple[Literal['text', 'tool_calls', 'vision'], ...] = Field(min_length=2, max_length=3)
    max_timeout_seconds: int = Field(default=600, ge=1, le=MAX_LIFECYCLE_SECONDS)
    max_input_bytes: int | None = Field(default=None, ge=1, le=64 * 1024 * 1024)
    max_input_total_bytes: int | None = Field(default=None, ge=1, le=MAX_INPUT_TOTAL_BYTES)
    max_input_files: int | None = Field(default=None, ge=1, le=MAX_INPUT_FILES)
    max_artifact_bytes: int | None = Field(default=None, ge=1, le=256 * 1024 * 1024)
    max_artifact_file_bytes: int | None = Field(default=None, ge=1, le=64 * 1024 * 1024)
    max_artifact_files: int | None = Field(default=None, ge=1, le=2048)

    @field_validator('required_tools', 'required_model_capabilities')
    @classmethod
    def unique_requirements(cls, values):
        return _unique(values)

    @model_validator(mode='after')
    def reviewed_handler(self):
        if self.max_timeout_seconds > max_timeout_seconds(self.name, self.revision):
            raise ValueError('Task contract exceeds this profile revision budget')
        handler = implementation(self.name, self.revision)
        if (self.name == 'video.animation-wikiskill-compile.v4' and self.revision in {'3', '5'}
                and self.max_timeout_seconds != handler.max_timeout_seconds):
            raise ValueError('The extended WikiSkill revision requires its exact native budget')
        if (self.task_schema != handler.task_schema or self.output_schema != handler.output_schema
                or set(self.required_tools) != set(handler.required_tools)
                or not {'text', 'tool_calls'} <= set(self.required_model_capabilities)):
            raise ValueError('Task contract has no reviewed implementation')
        if not set(required_model_capabilities(handler)) <= set(self.required_model_capabilities):
            raise ValueError('The reviewed handler requires a vision-capable model policy')
        for key, maximum in handler.limits.as_dict().items():
            value = getattr(self, key)
            if value is not None and value > maximum:
                raise ValueError('Contract cannot widen implementation quotas')
        return self

    @property
    def task_validator(self):
        return implementation(self.name, self.revision).validate_task

    def limits(self):
        return {key: getattr(self, key) if getattr(self, key) is not None else maximum
                for key, maximum in implementation(self.name, self.revision).limits.as_dict().items()}


class Resource(_Record):
    name: str
    sha256: str = Field(pattern=SHA256)

    @field_validator('name')
    @classmethod
    def ordinary_resource(cls, value):
        return safe_relative_path(value)


class CapabilityBundle(_Record):
    name: str = Field(pattern=NAME)
    revision: str = Field(pattern=REVISION)
    resources: tuple[Resource, ...] = Field(min_length=1, max_length=2048)
    source: str = Field(min_length=1, max_length=300)
    license: str = Field(pattern=r'^[A-Za-z0-9().+ -]{1,120}$')
    required_tools: tuple[Tool, ...] = Field(max_length=6)

    @field_validator('source')
    @classmethod
    def ordinary_source(cls, value):
        if any(ord(c) < 33 or ord(c) > 126 for c in value):
            raise ValueError('Invalid bundle provenance')
        return value

    @field_validator('required_tools')
    @classmethod
    def unique_tools(cls, value):
        return _unique(value)

    @field_validator('resources')
    @classmethod
    def unique_resources(cls, values):
        if len({r.name.casefold() for r in values}) != len(values):
            raise ValueError('Duplicate resource identity')
        return tuple(sorted(values, key=lambda r: r.name))


class ToolEnvironment(_Record):
    name: str = Field(pattern=NAME)
    revision: str = Field(pattern=REVISION)
    tools: tuple[ExecutionTool, ...] = Field(min_length=2, max_length=10)
    capabilities: tuple[OutputSchema, ...] = Field(min_length=1, max_length=12)
    image_digest: str = Field(pattern=r'^sha256:[0-9a-f]{64}$')
    runtime_revision: str = Field(pattern=REVISION)

    @field_validator('tools', 'capabilities')
    @classmethod
    def unique_capabilities(cls, values):
        return _unique(values)

    @model_validator(mode='after')
    def fixed_input_reader(self):
        from .skill_tools import (FILM_PREVIEW_ENVIRONMENT_NAME, FILM_PREVIEW_TOOLS, TOOL_SCOPE,
                                  skill_tools_environment_revision)
        if self.name == FILM_PREVIEW_ENVIRONMENT_NAME:
            # Preserve existing bindings during upgrade. A worker still verifies
            # the exact extension revision bundled in its own image before launch.
            data = self.model_dump(mode='json')
            if (set(self.tools) != TOOL_SCOPE.union(FILM_PREVIEW_TOOLS)
                    or self.capabilities != ('video-animation-film-module-output.v2',)
                    or self.revision not in {skill_tools_environment_revision(data),
                                             skill_tools_environment_revision(data, original_preview=True),
                                             skill_tools_environment_revision(data, previous_preview=True)}):
                raise ValueError('Film preview requires the measured extension and exact author tool scope')
        elif len(self.tools) > 6 or set(self.tools).intersection(FILM_PREVIEW_TOOLS):
            raise ValueError('Invalid tools outside the film preview environment')
        elif self.name in CHECKED_AUTHOR_ENVIRONMENTS:
            if (set(self.tools) != {'read_inputs', 'write'} or self.capabilities != (AUTHOR_OUTPUT_SCHEMA,)
                    or self.revision != checked_author_environment_revision(self.model_dump(mode='json'))):
                raise ValueError('Animation method output checker requires its fixed author tool environment')
        elif self.name in SOURCE_ENVIRONMENTS:
            if (set(self.tools) != {'read_inputs', 'skill_search', 'skill_read', 'write'}
                    or self.capabilities != (SOURCE_ENVIRONMENTS[self.name],)
                    or self.revision != checked_environment_revision(self.model_dump(mode='json'))):
                raise ValueError('Checked source requires its fixed author tool environment')
        elif self.name == 'tools-pi-reference-learning':
            from .reference_learning_tools import environment_revision
            if (set(self.tools) != {'read_inputs', 'skill_search', 'skill_read', 'write'}
                    or not set(self.capabilities) <= {'video-reference-learning-author-output.v1',
                                                     'video-reference-learning-review-output.v1'}
                    or self.revision != environment_revision(self.model_dump(mode='json'))):
                raise ValueError('Reference learning requires its fixed extension identity and exact tool scope')
        elif self.name == 'tools-pi-picture-review-v2':
            from .picture_learning_tools import environment_revision
            if (set(self.tools) != {'read_inputs', 'skill_search', 'skill_read', 'write'}
                    or self.capabilities != ('video-picture-learning-review-output.v2',)
                    or self.revision != environment_revision(self.model_dump(mode='json'))):
                raise ValueError('Classified picture review requires its exact original image tools and identity')
        elif self.name == 'tools-pi-picture-learning':
            from .picture_learning_tools import environment_revision
            if (set(self.tools) != {'read_inputs', 'skill_search', 'skill_read', 'write'}
                    or not set(self.capabilities) <= {'video-picture-learning-author-output.v1',
                                                     'video-picture-learning-review-output.v1'}
                    or self.revision != environment_revision(self.model_dump(mode='json'))):
                raise ValueError('Picture learning requires its fixed extension identity and exact tool scope')
        elif 'read_compilation_input' in self.tools:
            from .compilation_input_tools import (COMPILATION_INPUT_ENVIRONMENT_NAME,
                COMPILATION_EVIDENCE_ENVIRONMENT_NAME, COMPILATION_CHECKED_ENVIRONMENT_NAME,
                COMPILATION_CAPACITY_ENVIRONMENT_NAME, COMPILATION_LARGE_ENVIRONMENT_NAME,
                compilation_input_environment_revision, compilation_tools)
            if (self.name not in {COMPILATION_INPUT_ENVIRONMENT_NAME, COMPILATION_EVIDENCE_ENVIRONMENT_NAME,
                                 COMPILATION_CHECKED_ENVIRONMENT_NAME, COMPILATION_CAPACITY_ENVIRONMENT_NAME,
                                 COMPILATION_LARGE_ENVIRONMENT_NAME}
                    or set(self.tools) != compilation_tools(self.name)
                    or self.revision != compilation_input_environment_revision(self.model_dump(mode='json'))):
                raise ValueError('Compilation reader requires its fixed extension identity and tool scope')
        elif {'skill_search', 'skill_read'} & set(self.tools):
            from .skill_tools import (FILM_REVISION_ENVIRONMENT_NAME, JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME,
                                      SKILL_TOOLS_ENVIRONMENT_NAME)
            if (self.name not in {SKILL_TOOLS_ENVIRONMENT_NAME, FILM_REVISION_ENVIRONMENT_NAME,
                                  JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME}
                    or set(self.tools) != TOOL_SCOPE
                    or self.revision != skill_tools_environment_revision(self.model_dump(mode='json'))
                    or self.name == FILM_REVISION_ENVIRONMENT_NAME
                    and self.capabilities != ('video-animation-film-module-output.v2',)
                    or self.name == JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME and len(self.capabilities) != 1):
                raise ValueError('Skill tools require their fixed extensions and exact tool scope')
        elif 'read_inputs' in self.tools:
            from .input_tools import READ_INPUTS_ENVIRONMENT_NAME, read_inputs_environment_revision
            if (self.name != READ_INPUTS_ENVIRONMENT_NAME
                    or self.revision != read_inputs_environment_revision(self.model_dump(mode='json'))
                    or set(self.tools) != {'read_inputs', 'write'}):
                raise ValueError('Input reader requires its fixed extension identity and tool scope')
        return self


class ResourceRef(_Record):
    name: str = Field(pattern=NAME)
    revision: str = Field(pattern=REVISION)


class AcceptanceRecord(_Record):
    combination_sha256: str = Field(pattern=SHA256)
    suite: str = Field(pattern=NAME)
    report_sha256: str = Field(pattern=SHA256)

    @field_validator('report_sha256')
    @classmethod
    def nonplaceholder_report(cls, value):
        if value == '0' * 64:
            raise ValueError('An acceptance report reference is required')
        return value


class ExecutionBinding(_Record):
    id: str = Field(pattern=NAME)
    revision: str = Field(pattern=REVISION)
    profile: str = Field(pattern=NAME)
    profile_revision: str = Field(pattern=REVISION)
    bundle: ResourceRef
    tool_environment: ResourceRef
    engine: Literal['pi', 'hermes']
    adapter_revision: str = Field(pattern=REVISION)
    model_policy: ModelPolicy
    acceptance: AcceptanceRecord | None = None


class Route(_Record):
    profile: str = Field(pattern=NAME)
    profile_revision: str = Field(pattern=REVISION)
    binding_id: str = Field(pattern=NAME)
    binding_revision: str = Field(pattern=REVISION)
    enabled: bool = False


def _parse(cls, value):
    return value if isinstance(value, cls) else cls.model_validate(value)


def _identity(contract, bundle, environment, binding):
    c, b, e, x = (_parse(cls, value) for cls, value in
                  ((TaskContract, contract), (CapabilityBundle, bundle),
                   (ToolEnvironment, environment), (ExecutionBinding, binding)))
    from .skill_tools import (FILM_PREVIEW_ENVIRONMENT_NAME, FILM_REVISION_ENVIRONMENT_NAME,
                              JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME, TOOL_SCOPE)
    if e.name == FILM_PREVIEW_ENVIRONMENT_NAME:
        from .profiles.video_animation_film_module_mixed import BUNDLE_REVISION, FILM_PREVIEW_PROFILES, PROFILE
        if ((c.name, c.revision) not in FILM_PREVIEW_PROFILES
                or x.engine != 'pi' or b.revision != BUNDLE_REVISION or b.name != PROFILE.replace('.', '-')
                or set(b.required_tools) != TOOL_SCOPE or 'vision' not in x.model_policy.capabilities):
            raise ValueError('Film preview requires the fixed Pi author revision, v7 bundle and vision')
    if (e.name == JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME
            and (c.name != 'video.joint-plan-technical.v1' or x.engine != 'pi')):
        raise ValueError('Bounded Skill tools require the Pi technical joint planner')
    if e.name in CHECKED_AUTHOR_ENVIRONMENTS and (c.name != CHECKED_AUTHOR_PROFILE or x.engine != 'pi'):
        raise ValueError('Animation method output checker requires the Pi author profile')
    if (e.name == FILM_REVISION_ENVIRONMENT_NAME
            and (c.name != 'video.animation-film-module.v2' or b.revision != 'animation-film-module-v7'
                 or 'vision' not in x.model_policy.capabilities)):
        raise ValueError('Film revision environment requires the mixed author and an image-capable model')
    if ((x.profile, x.profile_revision) != (c.name, c.revision)
            or (x.bundle.name, x.bundle.revision) != (b.name, b.revision)
            or (x.tool_environment.name, x.tool_environment.revision) != (e.name, e.revision)
            or set(e.tools) != set(c.required_tools)
            or not set(b.required_tools) <= set(e.tools)
            or c.output_schema not in e.capabilities
            or not set(c.required_model_capabilities) <= set(x.model_policy.capabilities)):
        raise ValueError('Incompatible execution combination')
    return dict(profile=c.name, profile_revision=c.revision,
        contract_sha256=digest(c.model_dump(mode='json')),
        bundle_name=b.name, bundle_revision=b.revision, bundle_sha256=digest(b.model_dump(mode='json')),
        tool_environment_name=e.name, tool_environment_revision=e.revision,
        tool_environment_sha256=digest(e.model_dump(mode='json')),
        engine=x.engine, runtime_revision=e.runtime_revision, image_digest=e.image_digest,
        adapter_revision=x.adapter_revision, model_policy_revision=x.model_policy.revision,
        model_policy_sha256=digest(x.model_policy.model_dump(mode='json')))


def _bound_task_validator(contract, pins):
    from .skill_tools import FILM_REVISION_ENVIRONMENT_NAME, JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME
    if (contract.name == 'video.joint-plan-technical.v1'
            and pins.tool_environment_name != JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME):
        from .contracts import ServiceError
        validate = contract.task_validator
        def validate_legacy_technical_task(task):
            validate(task)
            if task.get('instruction_revision') not in (None, 'joint-plan-staged-instructions-2'):
                raise ServiceError('joint_plan_technical_tool_environment_required', 422)
        return validate_legacy_technical_task
    if pins.tool_environment_name == FILM_REVISION_ENVIRONMENT_NAME:
        from .profiles.video_animation_film_module_mixed import VideoAnimationFilmModuleMixedProfile
        return VideoAnimationFilmModuleMixedProfile(pins.bundle_revision, revision_vision=True).validate_task
    return contract.task_validator


def binding_fingerprint(contract, bundle, environment, binding):
    """Offline candidate identity to bind an operator's acceptance report to."""
    return digest(_identity(contract, bundle, environment, binding))


def _index(cls, values, *, binding=False):
    maximum = CONTRACT_RECORD_LIMIT if cls is TaskContract else HISTORY_RECORD_LIMIT
    if type(values) not in (tuple, list) or len(values) > maximum:
        raise ValueError('Invalid bounded registry')
    result = {}
    for value in values:
        record = _parse(cls, value)
        key = (record.id if binding else record.name, record.revision)
        if key in result:
            raise ValueError('Duplicate registry identity')
        result[key] = record
    return MappingProxyType(result)


@dataclass(frozen=True)
class DeploymentRegistry:
    _contracts: Mapping
    _bundles: Mapping
    _environments: Mapping
    _bindings: Mapping
    _profiles: ProfileRegistry
    _fingerprints: Mapping

    @classmethod
    def from_config(cls, task_contracts, capability_bundles, tool_environments,
                    execution_bindings, routes):
        validate_catalog_budget(dict(task_contracts=task_contracts,
            capability_bundles=capability_bundles, tool_environments=tool_environments,
            execution_bindings=execution_bindings, routes=routes))
        contracts = _index(TaskContract, task_contracts)
        bundles = _index(CapabilityBundle, capability_bundles)
        environments = _index(ToolEnvironment, tool_environments)
        bindings = _index(ExecutionBinding, execution_bindings, binding=True)
        fingerprints = {}
        for key, binding in bindings.items():
            try:
                c = contracts[(binding.profile, binding.profile_revision)]
                b = bundles[(binding.bundle.name, binding.bundle.revision)]
                e = environments[(binding.tool_environment.name, binding.tool_environment.revision)]
            except KeyError:
                raise ValueError('Missing reviewed execution resource') from None
            fingerprints[key] = binding_fingerprint(c, b, e, binding)
            if (binding.acceptance is not None
                    and binding.acceptance.combination_sha256 != fingerprints[key]):
                raise ValueError('Stale combination acceptance record')
            suite = ('workspace-contract.v1' if c.name == 'workspace-task.v1'
                     else re.sub(r'\.v([0-9]+)$', r'-contract.v\1', c.name))
            if binding.acceptance is not None and binding.acceptance.suite != suite:
                raise ValueError('Acceptance suite does not cover the actual domain contract')
        if type(routes) not in (list, tuple) or len(routes) > CONTRACT_RECORD_LIMIT:
            raise ValueError('Invalid bounded routes')
        policies, seen = [], set()
        for raw in routes:
            route = _parse(Route, raw)
            key = (route.profile, route.profile_revision)
            binding = bindings.get((route.binding_id, route.binding_revision))
            if (key in seen or binding is None or key not in contracts
                    or key != (binding.profile, binding.profile_revision)):
                raise ValueError('Missing or conflicting route')
            if route.enabled and binding.acceptance is None:
                raise ValueError('Enabled combination requires reviewed acceptance')
            seen.add(key)
            contract = contracts[key]
            bundle = bundles[(binding.bundle.name, binding.bundle.revision)]
            environment = environments[(binding.tool_environment.name, binding.tool_environment.revision)]
            pins = ExecutionBindingPins.create(**_identity(contract, bundle, environment, binding),
                binding_id=binding.id, binding_revision=binding.revision,
                acceptance_sha256=digest(binding.acceptance.model_dump(mode='json')
                                         if binding.acceptance else {'status': 'unreviewed'}))
            policies.append(ProfilePolicy(contract.name, contract.revision, binding.engine,
                environment.runtime_revision, environment.image_digest,
                enabled=route.enabled, max_timeout_seconds=contract.max_timeout_seconds,
                task_validator=_bound_task_validator(contract, pins),
                supports_inputs=implementation(contract.name, contract.revision).supports_inputs,
                execution_binding=pins, task_schema=contract.task_schema,
                output_schema=contract.output_schema, **contract.limits()))
        return cls(contracts, bundles, environments, bindings, ProfileRegistry(policies),
                   MappingProxyType(fingerprints))

    def profiles(self):
        return self._profiles

    def binding_policy(self, binding_id, revision):
        """Retain disabled historical pools so recovery uses the original pins."""
        binding = self.binding(binding_id, revision)
        if binding is None:
            raise ValueError('Unknown fixed execution binding')
        c = self.contract(binding.profile, binding.profile_revision)
        b = self.bundle(binding.bundle.name, binding.bundle.revision)
        e = self.environment(binding.tool_environment.name, binding.tool_environment.revision)
        pins = ExecutionBindingPins.create(**_identity(c, b, e, binding),
            binding_id=binding.id, binding_revision=binding.revision,
            acceptance_sha256=digest(binding.acceptance.model_dump(mode='json')
                if binding.acceptance else {'status': 'unreviewed'}))
        active = self._profiles.policy(c.name, c.revision)
        return ProfilePolicy(c.name, c.revision, binding.engine, e.runtime_revision, e.image_digest,
            enabled=bool(active and active.execution_binding == pins and active.enabled),
            max_timeout_seconds=c.max_timeout_seconds, task_validator=_bound_task_validator(c, pins),
            supports_inputs=implementation(c.name, c.revision).supports_inputs, execution_binding=pins,
            task_schema=c.task_schema, output_schema=c.output_schema, **c.limits())

    def contract(self, name, revision):
        return self._contracts.get((name, revision))

    def bundle(self, name, revision):
        return self._bundles.get((name, revision))

    def environment(self, name, revision):
        return self._environments.get((name, revision))

    def binding(self, name, revision):
        return self._bindings.get((name, revision))

    def summary(self):
        return dict(task_contracts=len(self._contracts), capability_bundles=len(self._bundles),
                    tool_environments=len(self._environments), execution_bindings=len(self._bindings),
                    routes=len(self._profiles.policies()),
                    reader_capacity=dict(history_records=HISTORY_RECORD_LIMIT,
                        contracts_and_routes=CONTRACT_RECORD_LIMIT,
                        catalog_bytes=CATALOG_READER_MAX_BYTES),
                    combinations=[dict(binding_id=k[0], binding_revision=k[1], combination_sha256=v,
                                       approval_record_present=self._bindings[k].acceptance is not None)
                                  for k, v in self._fingerprints.items()])
