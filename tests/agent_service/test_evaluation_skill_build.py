"""The bounded clean-image builder includes and verifies actual evaluation files."""
from pathlib import Path

import pytest

from agent_service.build_image import BuildError, evaluation_runtime_resources


def test_clean_image_resource_allowlist_contains_exact_release_and_recipe(tmp_path):
    service = Path(__file__).parents[2] / 'agent_service'
    files = evaluation_runtime_resources(service)
    assert len(files) == 17
    assert len([name for name in files if name.endswith('/references/guidance.md')]) == 5
    for name, raw in files.items():
        assert (service.parent / name).read_bytes() == raw
    copy = tmp_path / 'agent_service'
    for name, raw in files.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    guide = copy / 'resources/evaluation-skills-v1/production-review/references/guidance.md'
    guide.write_bytes(guide.read_bytes() + b'\nchanged')
    with pytest.raises(BuildError, match='invalid_evaluation_resource_content'):
        evaluation_runtime_resources(copy)
