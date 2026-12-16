"""The editorial worker must verify a reviewed resource before it starts."""
from hashlib import sha256
from types import SimpleNamespace

from agent_service.profiles import video_joint_plan_editorial as editorial
from agent_service.resources import _runtime_documents


def test_editorial_runtime_uses_only_the_packaged_contract():
    files = editorial.verified_bundle()
    resources = [SimpleNamespace(name=name, sha256=sha256(raw.encode()).hexdigest())
                 for name, raw in files.items()]
    manifest = SimpleNamespace(name='manifest.json')
    contract, = _runtime_documents(editorial.PROFILE, [manifest, *resources])
    assert contract.name == 'CONTRACT.md'
    assert sha256((editorial.BUNDLE_ROOT / contract.name).read_bytes()).hexdigest() == contract.sha256
    skill = SimpleNamespace(name='other/SKILL.md')
    assert _runtime_documents(editorial.PROFILE, [manifest, skill]) == ()
    assert _runtime_documents('video.animation-review.v4', [manifest, contract, skill]) == (skill,)
