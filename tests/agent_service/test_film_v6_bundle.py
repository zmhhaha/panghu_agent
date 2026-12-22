"""Film author guidance preserves history and obeys the unchanged module contract.

These are inert source/schema checks, not rendering or technical admission.
"""
from copy import deepcopy
import hashlib
import json
import re

import pytest

from agent_service.animation_skills_contract import freeze_skill_catalog
from agent_service.build_image import ANIMATION_RUNTIME_BUNDLES
from agent_service.contracts import ServiceError, digest
from agent_service.deploy.acceptance_probe import _bounded_review_candidate
from agent_service.profiles import video_animation_film_module_mixed as P
from agent_service.profiles import video_animation_film_module_mixed_contract as C
from test_mixed_rendering_contracts import module_document, raw_result
from test_candidate_scenario import synthetic_source_root_owner, write_scenario


V5_FILES = {
    'manifest.json': '56580badaf61384c0cefa8e974064c791c1197b28f2c53eea6d70b6e3bcf3a9d',
    'CONTRACT.md': 'b86f85a4102acfaf03ae0889e65f8111c770b9403eea6e048f964d6e2c4aff96',
    'LICENSE': '3c008d7b96c96dffe712c6c06b5fa410c6e34a705400078730007ceafdab10a5',
    'author-procedure/SKILL.md': 'ab3fc92f6984dd9c7e2c67e7fb5152552f7598db7da6cb8db336cdc97846b03f',
    'foundation/SKILL.md': '903894396a8531c97f7fc923e439af9cc1c207fb0d450930c2341c8e25c6fee2',
}
V5_PROMPT_SHA256 = 'e3fa9d1cf25e3db7fb9765513ddca38240aea838a4c0c07dfd505d5dc35a5e83'
TASK = {'input_sha256': 'a' * 64}
TOOL_EVIDENCE_SHA256 = 'f' * 64  # Explicit schema fixture, never an admission receipt.
DOM_SOURCE = '''let layer = null;
export async function mount(root, context) {
  layer = document.createElement("div");
  layer.dataset.layer = "relationship";
  layer.textContent = "A visible relationship";
  layer.style.position = "absolute";
  root.append(layer);
}
export async function renderAt(context) {
  const absoluteFrame = context.global_frame;
  const progress = Math.min(1, Math.max(0, absoluteFrame / 24));
  if (layer) layer.style.transform = `translateX(${progress * 120}px)`;
}
export async function dispose() {
  if (layer) layer.remove();
  layer = null;
}
'''


def scene_context(namespace='relationship_scene_17'):
    context = module_document('html-svg')
    context['target']['namespace'] = namespace
    core = {key: context[key] for key in C.CORE_FIELDS}
    context['skill_catalog'] = freeze_skill_catalog([], recipient_owner='author', consumer_id='module',
        task_sha256=digest(core), allowed_engines=core['constraints']['allowed_engines'])
    return C.validate_input(context)


def authored_result(context, path_fields=None):
    result = raw_result(context, 'html-svg', ['html-svg'])
    path = 'modules/' + context['target']['namespace'] + '/main.mjs'
    result['module'].update(path_fields or dict(entry=path, files={path: DOM_SOURCE}))
    result['rendering_selection']['reason'] = 'The owned DOM layer expresses the planar relationship.'
    return result


def checked_result(result, context):
    normalized = C.normalize_agent_result(result, context, tool_evidence_sha256=TOOL_EVIDENCE_SHA256)
    return C.validate_result(normalized, digest(context), context,
        read_package_sha256s=set(), tool_evidence_sha256=TOOL_EVIDENCE_SHA256)


@pytest.mark.parametrize('namespace', ['relationship_scene_17', 'detail_layer_29'])
def test_namespace_derived_full_module_passes_unchanged_native_contract(namespace):
    context = scene_context(namespace)
    raw = authored_result(context)
    checked = checked_result(raw, context)
    path = 'modules/' + namespace + '/main.mjs'
    assert checked['module']['entry'] == path
    assert checked['module']['files'] == {path: DOM_SOURCE}
    assert checked['module']['files_sha256'] == {path: hashlib.sha256(DOM_SOURCE.encode()).hexdigest()}
    assert checked['module']['lifecycle'] == C.LIFECYCLE


@pytest.mark.parametrize('bare_file_key,code', [
    (True, 'film_module_path_invalid'),
    (False, 'film_module_entry_invalid'),
])
def test_bare_entry_or_file_is_rejected_by_original_validator(bare_file_key, code):
    context = scene_context()
    raw = authored_result(context)
    raw['module']['entry'] = 'main.mjs'
    if bare_file_key:
        raw['module']['files'] = {'main.mjs': DOM_SOURCE}
    with pytest.raises(ServiceError) as caught:
        checked_result(raw, context)
    assert caught.value.code == code


def test_contract_python_example_constructs_paths_from_actual_input_namespace():
    context = scene_context('contract_example_scene_41')
    contract = P.verified_bundle('animation-film-module-v6')['CONTRACT.md']
    examples = re.findall(r'```python\s*\n(.*?)```', contract, re.DOTALL)
    assert len(examples) == 1
    def only_json(name, *args, **kwargs):
        assert name == 'json'
        return json
    namespace = dict(inputs=context, authored_source=DOM_SOURCE,
        __builtins__={'__import__': only_json})
    exec(compile(examples[0], '<reviewed-film-v6-path-example>', 'exec'), namespace)
    fields = json.loads(namespace['path_json'])
    path = 'modules/' + context['target']['namespace'] + '/main.mjs'
    assert fields == dict(entry=path, files={path: DOM_SOURCE})
    checked = checked_result(authored_result(context, fields), context)
    assert checked['module']['entry'] == path and checked['module']['files'][path] == DOM_SOURCE


def test_v5_five_files_and_prompt_remain_exact_historical_bytes():
    root = P.BUNDLE_ROOT.parent / 'animation-film-module-v5'
    assert {path.relative_to(root).as_posix() for path in root.rglob('*') if path.is_file()} == set(V5_FILES)
    for name, expected in V5_FILES.items():
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == expected
    assert P.HISTORICAL_BUNDLES['animation-film-module-v5'] == (
        'animation-film-module-instructions-5', V5_FILES['manifest.json'])
    prompt = P.build_prompt_for_bundle(deepcopy(TASK), 'animation-film-module-v5')
    assert hashlib.sha256(prompt.encode()).hexdigest() == V5_PROMPT_SHA256


def test_default_v7_and_clean_builder_keep_previous_pins():
    assert P.BUNDLE_REVISION == 'animation-film-module-v7'
    assert P.INSTRUCTION_REVISION == 'animation-film-module-instructions-7'
    assert P.BUNDLE_ROOT.name == P.BUNDLE_REVISION
    entries = {revision: (pin, files) for revision, pin, files in ANIMATION_RUNTIME_BUNDLES}
    for revision in P.HISTORICAL_BUNDLES:
        root = P.BUNDLE_ROOT.parent / revision
        content = P.verified_bundle(revision)
        pin = hashlib.sha256((root / 'manifest.json').read_bytes()).hexdigest()
        assert entries[revision] == (pin, P.BUNDLE_FILES)
        assert set(content) == P.BUNDLE_FILES
    assert entries['animation-film-module-v5'][0] == V5_FILES['manifest.json']
    assert entries[P.BUNDLE_REVISION][0] == P.BUNDLE_MANIFEST_SHA256
    prompt = P.build_prompt_for_bundle({'input_sha256': 'a' * 64}, 'animation-film-module-v6')
    assert hashlib.sha256(prompt.encode()).hexdigest() == '8a878b63e24114a170ee43eaf5cc3d7392f28578f87c7d0e03f158a638b40d0a'


@pytest.mark.parametrize('bundle', P.HISTORICAL_BUNDLES)
def test_only_exact_film_v2_revision_one_known_bundle_uses_bounded_gate(bundle):
    assert _bounded_review_candidate(P.PROFILE, deepcopy(TASK), profile_revision='1', bundle_revision=bundle) is True


@pytest.mark.parametrize('profile,revision,bundle', [
    ('video.animation-film-module.v2', '2', 'animation-film-module-v6'),
    ('video.animation-film-module.v2', None, 'animation-film-module-v6'),
    ('video.animation-film-module.v2', 1, 'animation-film-module-v6'),
    ('video.animation-film-module.v2', '1', 'animation-film-module-v4'),
    ('video.animation-film-module.v2', '1', 'animation-film-module-v8'),
    ('video.animation-film-module.v2', '1', 'animation-film-module-v6-private'),
    ('video.animation-film-module.v2', '1', None),
    ('video.animation-film-module.v1', '1', 'animation-film-module-v6'),
])
def test_other_binding_identities_do_not_enter_film_v6_bounded_gate(profile, revision, bundle):
    assert _bounded_review_candidate(profile, deepcopy(TASK), profile_revision=revision, bundle_revision=bundle) is False


@pytest.mark.parametrize('bundle', P.HISTORICAL_BUNDLES)
@pytest.mark.parametrize('task', [None, {}, {'input_sha256': 'invalid'}, {'input_sha256': 'A' * 64},
    {'input_sha256': 'a' * 64, 'approved': True}])
def test_known_film_bundle_still_validates_exact_task_before_bounded_gate(bundle, task):
    with pytest.raises(ServiceError):
        _bounded_review_candidate(P.PROFILE, deepcopy(task), profile_revision='1', bundle_revision=bundle)


@pytest.mark.parametrize(('revision', 'max_calls'), [
    ('1', 8), (P.FILM_PREVIEW_PROFILE_REVISION, 16), (P.FILM_SHOT_PROFILE_REVISION, 16)])
def test_authority_persists_one_bounded_job_before_any_provider_or_native_execution(
        tmp_path, monkeypatch, revision, max_calls, synthetic_source_root_owner):
    import httpx
    from sqlalchemy import select
    from agent_service.animation_skills_contract import bundle_files
    from agent_service.contracts import canonical_bytes
    from agent_service.deploy import acceptance_probe as probe
    from agent_service.deploy.candidate_scenario import load_scenario
    from agent_service.deploy.mixed_rendering_catalog import measure_mixed_rendering_bundle, prepare_mixed_rendering_catalog
    from agent_service.model_proxy import ModelProxy
    from agent_service.store import jobs
    from agent_service.worker_entry import HostConfig, host_policy
    from test_animation_review_catalog import IMAGE, public_config

    manifests, _ = measure_mixed_rendering_bundle(P.PROFILE)
    _, hosts, _ = prepare_mixed_rendering_catalog(public_config(), profile=P.PROFILE, profile_revision=revision,
        worker_image=IMAGE, resource_manifests=manifests, source_pool_id='existing-pool')
    config = HostConfig.model_validate(hosts[P.PROFILE])
    assert host_policy(config).execution_binding.bundle_revision == P.BUNDLE_REVISION
    context = scene_context()
    task = {'input_sha256': digest(context)}
    files = {P.INPUT_NAME: canonical_bytes(context)}
    files.update({item.name: item.content() for item in bundle_files(context['skill_catalog'], [])})
    path, sources, _ = write_scenario(tmp_path/'scenario', P.PROFILE, task, files)
    scenario = load_scenario(path, sources, None, host_policy(config))
    attempted_requests = []
    def no_provider(request):
        attempted_requests.append(True)
        pytest.fail('This authority initialization must not contact a provider')
    original_init = ModelProxy.__init__
    def initialize_with_no_network(self, store, settings, *, client=None):
        assert client is None
        original_init(self, store, settings, client=httpx.Client(transport=httpx.MockTransport(no_provider)))
    monkeypatch.setattr(ModelProxy, '__init__', initialize_with_no_network)
    # This UID exists only as synthetic allocation metadata in the temporary
    # SQLite ledger. No OS process, central reservation, Pod or grant consumer runs.
    authority = probe.ProbeAuthority(config, tmp_path/'private-ledger', 'synthetic-upstream', 'synthetic-bootstrap',
        'synthetic-worker', 'agent-workers', 2100000000, scenario=scenario)
    try:
        with authority.store.engine.connect() as db:
            requests = db.execute(select(jobs.c.request)).scalars().all()
        assert len(requests) == 1
        assert requests[0]['model_limits'] == {'max_requests': max_calls, 'max_output_tokens': 8192}
        assert requests[0]['timeout_seconds'] == 600
        assert authority.proxy.settings.max_calls_per_attempt == max_calls
        assert authority.proxy.settings.max_output_tokens == 8192
        assert authority.calls() == [] and attempted_requests == []
    finally:
        authority.proxy.client.close()
        authority.store.close()
