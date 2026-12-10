from fastapi.testclient import TestClient
import pytest

from agent_service.contracts import ServiceError, digest
from test_narrative_learning_service import Engine, learn
from video_workbench.app import create_app
from video_workbench.narrative_learning_service import NarrativeLearningService
from video_workbench.narrative_production import attach_narrative_skills
from video_workbench import narrative_release_content


def test_full_releases_frozen_by_library_and_consumed_by_planning(tmp_path):
    owner = 'local-developer'
    service = NarrativeLearningService(tmp_path / 'narrative.db', Engine(), publication_mode='automatic')
    learn(service, 'script', 0, owner=owner)
    learn(service, 'storyboard', 0, owner=owner)
    app = create_app(db_path=tmp_path / 'workbench.db', narrative_learning=service, background=False,
                     local_mode=True, trusted_hosts={'testserver'})
    prefix = '/api/v1/learning-libraries/'
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        csrf = client.get('/api/session').json()['csrf_token']
        client.headers['X-CSRF-Token'] = csrf
        project = client.post('/api/projects', json={'title': '山脉', 'script': '先看现象。'}).json()
        planning = f"/api/v1/projects/{project['id']}/joint-plan"
        assert client.get(planning).json()['planning_narrative_releases'] == dict(script=None, storyboard=None)
        paths = {domain: prefix + domain + '/wikiskill/releases' for domain in ('script', 'storyboard')}
        releases = {}
        for domain, path in paths.items():
            assert client.get(path + '/active').json() == {'release': None}
            payload = {'request_id': 'first-full'}
            response = client.post(path, json=payload)
            assert response.status_code == 201, response.text
            header = response.json()
            assert header['domain'] == domain and header['sequence'] == 1
            assert client.post(path, json=payload).json() == header
            release = client.get(path + '/active').json()['release']
            assert digest({key: value for key, value in release.items() if key != 'sha256'}) == release['sha256']
            card, = release['content']['techniques']
            assert client.get(path + f"/{release['id']}/techniques/{card['id']}/SKILL.md").text == card['files']['SKILL.md']
            case, = release['content']['cases']
            assert card['production_scope'] == dict(
                applicability=card['applicability'], limitations=card['limitation'],
                evidence_kind=case['evidence_kind'], verified_scope='original_observation',
            )
            assert '## 证据范围与限制' in card['files']['SKILL.md']
            targets = client.get(prefix + domain + '/skills/targets').json()
            assert targets['release']['id'] == release['id']
            assert targets['matches'][0]['id'] == card['id']
            releases[domain] = release

        script = releases['script']
        assert client.get(paths['storyboard'] + '/' + script['id']).status_code == 404
        learn(service, 'script', 1, owner=owner)
        count_before = script['technique_count']
        assert client.get(paths['script'] + '/active').json()['release']['technique_count'] == count_before
        newer = client.post(paths['script'], json={'request_id': 'second-full'}).json()
        assert newer['sequence'] == 2 and newer['previous_id'] == script['id']
        expected_planning = {
            domain: dict(id=release['id'], sequence=release['sequence'],
                         technique_count=release['technique_count'], whole_script_count=0)
            for domain, release in {'script': newer, 'storyboard': releases['storyboard']}.items()
        }
        assert client.get(planning).json()['planning_narrative_releases'] == expected_planning
        app.state.store.narrative_publisher = 'other-publisher'
        assert client.get(planning).json()['planning_narrative_releases'] == dict(script=None, storyboard=None)
        app.state.store.narrative_publisher = owner
        assert client.get(planning).json()['planning_narrative_releases'] == expected_planning
        assert client.get(paths['script'] + '/' + script['id']).json() == script
        assert client.get(prefix + 'script/skills/targets', params={'release_id':script['id']}).json()['release']['id'] == script['id']
        doc = {'project': {'title': '山脉', 'script': '先看现象。', 'style': '科普'},
               'brief': {'goal': '讲解'}, 'scenes': []}
        suggestions = attach_narrative_skills(doc, service, owner, ('script', 'storyboard'))
        assert suggestions
        for row in suggestions:
            expected = newer['id'] if row['library'] == 'script' else releases['storyboard']['id']
            assert expected in row['skill_md']
            assert '目前依据原片观察' in row['skill_md']



class ProductionGuidanceEngine(Engine):
    def analyze(self, owner, domain, url, **kwargs):
        study = super().analyze(owner, domain, url, **kwargs)
        candidate = study['candidates'][0]
        if domain == 'script':
            candidate.update(title='拿一个最小例子解释公式里的对应关系',
                             technique='演示一个对象，再给出一般关系。')
        else:
            study['candidates'] = [
                dict(candidate, title='用开场意象重申数字的适用范围',
                     technique='结尾回用开场的代表性场景，再说明测量口径。'),
                dict(candidate, title='先简化观察方位，再把角度放回全景',
                     technique='再回到带有熟悉地标的全景，把核心角度叠到现象。'),
                dict(candidate, title='让首尾呼应', technique='用末尾的结论呼应开头的问题。'),
            ]
        return study


def test_release_pairs_cutbacks_with_source_evidence_and_freezes_applicability(tmp_path):
    owner = 'alice'
    service = NarrativeLearningService(tmp_path / 'narrative.db', ProductionGuidanceEngine(),
                                       publication_mode='automatic')
    for domain in ('script', 'storyboard'):
        learn(service, domain, 0, owner=owner)
        original = {skill['id']: skill for skill in service.list_skills(owner, domain)}
        receipt = service.publish_wikiskill(owner, domain, 'continuity')
        release = service.get_wikiskill_release(owner, domain, receipt['id'])
        assert digest({key: value for key, value in release.items() if key != 'sha256'}) == release['sha256']
        cases = {case['id']: case for case in release['content']['cases']}
        cards = release['content']['techniques']
        for card in cards:
            learned = original[card['id']]
            case = cases[card['primary_case_id']]
            assert (case['evidence'], case['source_study_sha256']) == (
                learned['evidence'], learned['source_study_sha256'],
            )
            assert card['applicability'] == learned['applicability']
        assert {skill['id']: skill for skill in service.list_skills(owner, domain)} == original

        if domain == 'script':
            goal, target = '用一个最小例子', 'example-to-principle'
            expected = {'拿一个最小例子解释公式里的对应关系'}
        else:
            goal, target = '切回同一个场景', 'carry-attention-across-cuts'
            expected = {'用开场意象重申数字的适用范围', '先简化观察方位，再把角度放回全景'}
            cutbacks = next(item for item in release['content']['objectives'] if item['id'] == target)
            assert '首尾呼应' in cutbacks['aliases']
            linked = {link['technique_id'] for link in cutbacks['links']}
            assert {card['title'] for card in cards if card['id'] in linked} == expected
        for query in (goal, '首尾呼应', '回切') if domain == 'storyboard' else (goal,):
            matches = service.skill_targets(owner, domain, q=query, target=target,
                                            release_id=receipt['id'])['matches']
            assert {card['title'] for card in matches} == expected
            document = {'project': {'title': '讲解', 'script': '我们来看答案。', 'style': ''},
                        'brief': {'goal': query}, 'scenes': []}
            offered = attach_narrative_skills(document, service, owner, (domain,))
            assert {row['id'] for row in offered} == {card['id'] for card in matches}
        for row in offered:
            card = next(item for item in matches if item['id'] == row['id'])
            guidance = '直接沿主例计算' if domain == 'script' else '引用已选源镜或素材版本'
            assert guidance in row['skill_md'] and '## 制作选用提示' in row['skill_md']
            assert guidance in card['production_guidance']
            assert row['sha256'] == card['version'] != card['source_skill_sha256']
            assert card['source_skill_sha256'] == original[row['id']]['sha256']
            assert all(item['production_guidance'] == card['production_guidance'] for item in
                       release['content']['comparison'] if item['technique_id'] == row['id'])


def test_release_keeps_previous_snapshot_when_scope_or_evidence_is_lost(tmp_path, monkeypatch):
    owner, domain = 'alice', 'script'
    service = NarrativeLearningService(tmp_path / 'narrative.db', Engine(), publication_mode='automatic')
    learn(service, domain, 0, owner=owner)
    service.publish_wikiskill(owner, domain, 'first-full')
    previous = service.get_wikiskill_release(owner, domain)
    build = narrative_release_content.build_narrative_content

    def missing_comparison_boundary(*args):
        compiled = build(*args)
        compiled['comparison'][0]['limitation'] = ''
        return compiled

    monkeypatch.setattr(narrative_release_content, 'build_narrative_content', missing_comparison_boundary)
    with pytest.raises(ServiceError, match='narrative_wikiskill_release_content_invalid'):
        service.publish_wikiskill(owner, domain, 'next-full')
    assert service.get_wikiskill_release(owner, domain) == previous

    def invalid_case_interval(*args):
        compiled = build(*args)
        compiled['cases'][0]['evidence'][0]['end_seconds'] = -1
        return compiled

    monkeypatch.setattr(narrative_release_content, 'build_narrative_content', invalid_case_interval)
    with pytest.raises(ServiceError, match='narrative_wikiskill_release_content_invalid'):
        service.publish_wikiskill(owner, domain, 'next-full')
    assert service.get_wikiskill_release(owner, domain) == previous

    monkeypatch.setattr(narrative_release_content, 'build_narrative_content', build)
    assert service.publish_wikiskill(owner, domain, 'next-full')['sequence'] == 2


def test_release_marks_approved_transfer_only_after_an_approved_comparison(tmp_path):
    owner, domain = 'alice', 'script'
    service = NarrativeLearningService(tmp_path / 'narrative.db', Engine(), publication_mode='automatic')
    source = learn(service, domain, 0, owner=owner)
    target = learn(service, domain, 3, owner=owner)
    validation = service.begin_validation(owner, domain, 'compare', source['id'],
                                          source['candidates'][0]['id'], target_source_id=target['id'])
    assert service.advance()
    service.publish_wikiskill(owner, domain, 'first-full')
    previous = service.get_wikiskill_release(owner, domain)
    assert all(card['production_scope']['verified_scope'] == 'original_observation'
               for card in previous['content']['techniques'])

    approval = service.review_validation(owner, domain, 'review', validation['id'], 'approve')
    service.publish_wikiskill(owner, domain, 'approved-full')
    active = service.get_wikiskill_release(owner, domain)
    reviewed, = [card for card in active['content']['techniques'] if card['id'] == approval['skill_id']]
    assert reviewed['production_scope']['verified_scope'] == 'approved_transfer'
    assert '已有通过人工审核的换题对照' in reviewed['files']['SKILL.md']
    assert service.get_wikiskill_release(owner, domain, previous['id']) == previous
