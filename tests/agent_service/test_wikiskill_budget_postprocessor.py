"""Portable contract regression; never a real host-admission or permission claim."""
from pathlib import Path
import hashlib
from types import SimpleNamespace

import pytest

from agent_service import animation_wikiskill_contract as C
from agent_service.animation_skills_contract import build_skill_package
from agent_service.contracts import InlineFile, ServiceError, canonical_bytes, digest
from agent_service.execution_budget import compilation_data_revision


@pytest.fixture
def reporter(monkeypatch):
    from agent_service.deploy import wikiskill_acceptance as module
    # Windows unit tests attest structure and bindings, not POSIX file custody.
    monkeypatch.setattr(module, '_capture', lambda root, name, *args, **kwargs: (Path(root) / name).read_bytes())
    return module


def capture(tmp_path, revision):
    data_revision = compilation_data_revision(revision)
    snapshot = C.make_snapshot('synthetic-portable-unit-evidence', [dict(record_id='cause', kind='brief',
        content={'facts': ['The object exists before the cause.']})], compilation_revision=data_revision)
    document = C.build_input(snapshot, compilation_revision=data_revision)
    files = C.input_files(snapshot, document, compilation_revision=data_revision)
    package = build_skill_package(skill_id='causal-staging', version=1, kind='foundation', files={
        'SKILL.md': '---\nname: causal-staging\ndescription: Stage a visible cause and stable identity.\n---\n'
        'Show the object before the cause and preserve a recognizable feature through its consequence.'},
        runtime_requirements={'engines': ['html-svg']})
    artifact = C.validate_result(dict(schema=C.RESULT_SCHEMA, input_sha256=digest(document),
        snapshot_sha256=snapshot['sha256'], evidence_scope=C.EVIDENCE_SCOPE, summary='Synthetic contract test.',
        packages=[package], index=[dict(skill_id=package['skill_id'], parent_skill_id=None,
            source_record_ids=['cause'])], exclusions=[], limitations=[C.COMPILATION_LIMITATION]),
        digest(document), document, compilation_revision=data_revision)
    row = InlineFile.from_bytes(C.RESULT_NAME, canonical_bytes(artifact))
    for name, raw in {**files, C.RESULT_NAME: row.content()}.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    envelope = SimpleNamespace(profile='video.animation-wikiskill-compile.v4', profile_revision=revision,
        task={'input_sha256': digest(document)}, inputs=[InlineFile.from_bytes(k, v) for k, v in files.items()])
    return envelope, SimpleNamespace(artifacts=[row]), artifact


@pytest.mark.parametrize('revision', ['1', '2', '3', '4', '5'])
def test_stopped_normalized_full_result_uses_its_data_revision(tmp_path, reporter, revision):
    envelope, result, artifact = capture(tmp_path, revision)
    document, checked, inputs, facts = reporter._role_capture(tmp_path, envelope, result, {})
    assert checked == artifact and document['snapshot']['sha256'] == artifact['snapshot_sha256']
    assert facts['compiled_package_count'] == 1 and facts['frozen_record_count'] == 1
    assert facts['evidence_scope'] == C.EVIDENCE_SCOPE
    assert facts['new_media_validation_performed'] is False
    assert {name: digest_value.sha256 for name, digest_value in
        ((item.name, item) for item in envelope.inputs)} == {
        name: hashlib.sha256(raw).hexdigest() for name, raw in inputs.items()}


def test_source_bytes_remain_bound_after_budget_mapping(tmp_path, reporter):
    envelope, result, _ = capture(tmp_path, '5')
    path = tmp_path / 'records/000000.json'
    path.write_bytes(path.read_bytes() + b' ')
    with pytest.raises(ServiceError):
        reporter._role_capture(tmp_path, envelope, result, {})


@pytest.mark.parametrize('change', ['scope', 'limitation', 'unexpected-field'])
def test_budget_mapping_does_not_relax_result_contract(tmp_path, reporter, change):
    envelope, _, artifact = capture(tmp_path, '5')
    if change == 'scope':
        artifact['evidence_scope'] = 'invented'
    elif change == 'limitation':
        artifact['limitations'] = ['No new validation (paraphrased).']
    else:
        artifact['observation_scope'] = C.EVIDENCE_SCOPE
    row = InlineFile.from_bytes(C.RESULT_NAME, canonical_bytes(artifact))
    (tmp_path / C.RESULT_NAME).write_bytes(row.content())
    with pytest.raises(ServiceError):
        reporter._role_capture(tmp_path, envelope, SimpleNamespace(artifacts=[row]), {})
