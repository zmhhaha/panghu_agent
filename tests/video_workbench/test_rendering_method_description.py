"""Knowledge descriptions cannot promote declarations into verified behavior."""
from copy import deepcopy

from agent_service.contracts import digest
from video_workbench.rendering_method_description import describe_rendering_method, rendering_method_guidance


def test_description_binds_source_but_does_not_infer_components_or_original_backend():
    candidate = dict(id='sample', status='rendered',
        source=dict(engine='three', source_sha256='a' * 64,
            strategy=dict(description='Project a shared mountain mesh.', tradeoffs='Fixed-view illustration.'),
            files={'scene.html': '<canvas></canvas>'}),
        method=dict(technique='Separate the mountain coverage from ink opacity.',
            runtime_requirements={'drawing_libraries': {'ink': {'engines': ['canvas']}}}),
        review=dict(score=90))
    before = deepcopy(candidate)
    result = describe_rendering_method(candidate, goal='Readable depth.',
        criteria=['A pale mountain covers the farther mountain.'], evidence_scope='sampled_frames_only')
    assert result['implementation']['primary_engine'] == 'three'
    assert result['implementation']['source_object_sha256'] == digest(candidate['source'])
    assert result['implementation']['component_techniques'] is None
    assert result['mechanism']['declaration'] == candidate['method']['technique']
    assert result['runtime_requirements'] == candidate['method']['runtime_requirements']
    assert result['evidence']['original_backend'] == 'unknown'
    assert result['evidence']['artistic_acceptance'] == 'not_established_by_this_description'
    assert result['evidence']['review_sha256'] == digest(candidate['review'])
    assert candidate == before
    result['runtime_requirements'].clear()
    assert candidate == before


def test_missing_source_and_method_remain_unknown_without_rewriting_history():
    assert describe_rendering_method({}, goal=None, criteria=[], evidence_scope='unknown') is None
    candidate = dict(id='historical', source=dict(engine='canvas', files={}), method_versions=['method-1'])
    result = describe_rendering_method(candidate, goal='Preserve the target.', criteria=[], evidence_scope='static_only')
    assert result['mechanism']['declaration'] is None
    assert result['mechanism']['method_sha256'] is None
    assert result['mechanism']['method_version_ids'] == ['method-1']
    assert result['implementation']['declared_source_sha256'] is None
    assert result['evidence']['review_sha256'] is None


def test_guidance_keeps_visual_method_separate_from_library_eligibility_and_budgets():
    first = rendering_method_guidance()
    text = ' '.join(first['instructions'])
    assert 'source code and libraries require separate compatibility checks' in text
    assert 'Neither multiple engines nor WikiSkill use is mandatory or rewarded' in text
    assert 'Do not generate extra content' in text
    first['instructions'].clear()
    assert rendering_method_guidance()['instructions']
