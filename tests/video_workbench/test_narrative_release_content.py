from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError

from test_narrative_learning_service import Engine, learn
from video_workbench.narrative_learning_service import NarrativeLearningService
from video_workbench.narrative_production import attach_narrative_skills, skill_markdown
from video_workbench.narrative_release_content import (
    build_narrative_content, narrative_production_scope, validate_narrative_content,
)


class DecisionEngine(Engine):
    def analyze(self, owner, domain, url, **kwargs):
        study = super().analyze(owner, domain, url, **kwargs)
        study['candidates'][0].update(title='用最小例子，再沿共同参照解释差异', applicability='用共同参照')
        return study


def test_release_projects_stable_cards_and_preserves_provenance(tmp_path):
    library = NarrativeLearningService(tmp_path / 'learning.db', DecisionEngine(), publication_mode='automatic')
    source = learn(library, 'script', 0)
    card, = library.skill_targets('alice', 'script')['matches']
    published, = library.list_skills('alice', 'script')
    visual_case = dict(
        source_id='other-source', candidate_id='other-candidate', title='画面对照',
        source_title='另一个原片', source_url='https://www.bilibili.com/video/BV1abc12345C/?p=1',
        evidence=[dict(evidence_id='visual-1', evidence_time=3.25, frame_sha256='f' * 64,
                       start_seconds=0, end_seconds=5, description='并排画面')],
    )
    scope = narrative_production_scope(published, 'automatic_speech_recognition', card['limitation'])
    card = dict(card, production_scope=scope)
    skill = dict(published, production_scope=scope, _release_source=dict(
        coverage=dict(transcript_kind='automatic_speech_recognition', human_verified=False),
        cases=[visual_case],
    ))
    before = deepcopy((skill, card))

    release = build_narrative_content('script', [(skill, None)], [card])
    assert (skill, card) == before
    assert release['entrypoint']['title'] == '剧本 WikiSkill'
    technique, = release['techniques']
    assert technique['id'] == skill['id'] and technique['version'] == skill['sha256']
    assert technique['files']['SKILL.md'] == skill_markdown(skill)
    original, related = release['cases']
    assert original['source_id'] == source['id']
    assert original['source_href'] == f"/dev/scripts/?view=sources&id={source['id']}"
    assert original['evidence_kind'] == 'automatic_speech_recognition'
    assert original['evidence'] == skill['evidence']
    assert original['source_human_verified'] is False
    assert related['evidence_kind'] == 'visual_sample'
    assert related['evidence'] == visual_case['evidence']
    assert related['target_ids'] == []
    assert technique['case_ids'] == [original['id'], related['id']]
    assert all(case['technique_ids'] == [skill['id']] for case in (original, related))
    objective_links = {row['id']: row['links'] for row in release['objectives'] if row['links']}
    assert set(objective_links) == set(original['target_ids']) == {
        'example-to-principle', 'common-reference-comparison',
    }
    for target_id, links in objective_links.items():
        link, = links
        assert link in technique['target_relations']
        assert link['case_ids'] == [original['id']]
        comparison, = (row for row in release['comparison'] if row['target_id'] == target_id)
        assert comparison['technique_locator']['path'] == 'SKILL.md'
        assert comparison['case_locator']['id'] == original['id']
        assert '换题验证待完成' in comparison['limitation']
    assert 'validation_href' not in technique
    validate_narrative_content('script', release, [(skill, None)])
    altered = deepcopy(release)
    altered['cases'][0]['evidence'][0]['description'] = 'Changed evidence'
    with pytest.raises(ServiceError, match='narrative_wikiskill_release_content_invalid'):
        validate_narrative_content('script', altered, [(skill, None)])
    altered = deepcopy(release)
    altered['comparison'].pop()
    with pytest.raises(ServiceError, match='narrative_wikiskill_release_content_invalid'):
        validate_narrative_content('script', altered, [(skill, None)])



def test_unclassified_published_goals_keep_source_supported_objective_links(tmp_path):
    class SpecificGoalEngine(Engine):
        def analyze(self, owner, domain, url, **kwargs):
            study = super().analyze(owner, domain, url, **kwargs)
            candidate = study['candidates'][0]
            study['candidates'] = [
                dict(candidate, title='以相同计量单位说明变化', goal='用毫升讲清降雨量'),
                dict(candidate, title='先讲记录，再讲读数', goal='用毫升，讲清降雨量！'),
            ]
            return study

    library = NarrativeLearningService(tmp_path / 'learning.db', SpecificGoalEngine(), publication_mode='automatic')
    learn(library, 'script', 0)
    original_cards = library.skill_targets('alice', 'script')['matches']
    skills = [(skill, None) for skill in library.list_skills('alice', 'script')]
    assert not any(card['target_relations'] for card in original_cards)

    content = build_narrative_content('script', skills, original_cards)
    objective, = (item for item in content['objectives'] if item['links'])
    assert objective['kind'] == 'original_goal'
    assert set(objective['aliases']) == {'用毫升讲清降雨量', '用毫升，讲清降雨量！'}
    assert len(objective['links']) == len(content['comparison']) == 2
    assert {item['target_id'] for item in content['comparison']} == {objective['id']}
    assert all(item['target_ids'] == [objective['id']] for item in content['techniques'] + content['cases'])
    assert {item['excerpt'] for item in objective['links']} == set(objective['aliases'])

    reordered = build_narrative_content('script', reversed(skills), original_cards)
    reordered_objective, = (item for item in reordered['objectives'] if item['links'])
    assert reordered_objective['id'] == objective['id']



def test_formal_planning_recognizes_one_frozen_goal_across_clauses(tmp_path):
    class SpecificGoalEngine(Engine):
        def analyze(self, owner, domain, url, **kwargs):
            study = super().analyze(owner, domain, url, **kwargs)
            candidate = study['candidates'][0]
            study['candidates'] = [
                dict(candidate, title='先按照路线顺序连接，再按类别重排'),
                dict(candidate, title='按路线顺序由远到近介绍空间'),
            ]
            return study

    owner, domain = 'alice', 'storyboard'
    library = NarrativeLearningService(tmp_path / 'learning.db', SpecificGoalEngine(), publication_mode='automatic')
    learn(library, domain, 0)
    release = library.publish_wikiskill(owner, domain, 'whole-library')
    doc = dict(
        project=dict(title='道路', script='用路标理解道路。', style=''),
        brief=dict(goal='保持原来的配色。先按照路线顺序连接，再按类别重排。'),
        scenes=[],
    )
    selected, = attach_narrative_skills(doc, library, owner, (domain,), input_mode='style')
    assert selected['title'] == '先按照路线顺序连接，再按类别重排'
    assert release['id'] in selected['skill_md']
    assert '简报第 2–3 句 · 先按照路线顺序连接，再按类别重排' in selected['skill_md']
