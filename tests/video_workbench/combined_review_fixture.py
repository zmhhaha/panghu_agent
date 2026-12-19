"""Minimal versioned review content for integration tests, never a live release."""
from hashlib import sha256
from agent_service import evaluation_skills as skills
from agent_service.contracts import canonical_bytes, digest


def repository(tmp_path, *, version='test-v1', names=skills.CURRENT_SKILLS):
    root = tmp_path / 'combined-release'
    catalog = dict(schema=skills.CATALOG_SCHEMA, source_commit='b' * 40, content_version=version,
        source_repository=skills.SOURCE_REPOSITORY, skills=[])
    for name in sorted(names):
        entries = []
        paths = skills.NARRATION_FILES if name == skills.NARRATION_SKILL_ID else skills.VISUAL_FILES
        for path in sorted(paths):
            file = root / name / path
            file.parent.mkdir(parents=True, exist_ok=True)
            raw = (name + ' ' + path + ' ' + version).encode()
            if path == 'SKILL.md':
                raw = b'---\nname: ' + name.encode() + b'\nmetadata:\n  version: "0.1.2"\n---\n' + raw
            if path.endswith('.json'):
                raw = canonical_bytes({'properties': {'schema': {'const': 'panghu.narration-blind-review.result.v1'},
                    'mode': {'enum': ['objective_only']}}})
            file.write_bytes(raw)
            entries.append(dict(path=path, bytes=len(raw), sha256=sha256(raw).hexdigest()))
        catalog['skills'].append(dict(id=name, files=entries, provenance_sha256='a'*64,
            package_sha256=digest(dict(skill_id=name, files=entries))))
    raw = canonical_bytes(catalog)
    (root / 'catalog.json').write_bytes(raw)
    return skills.EvaluationSkillRepository(root, sha256(raw).hexdigest())
