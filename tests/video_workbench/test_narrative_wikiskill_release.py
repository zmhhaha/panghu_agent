from fastapi.testclient import TestClient
from agent_service.contracts import digest
from test_narrative_learning_service import Engine, learn
from video_workbench.app import create_app
from video_workbench.narrative_learning_service import NarrativeLearningService
from video_workbench.narrative_production import attach_narrative_skills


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
        assert client.get(paths['script'] + '/' + script['id']).json() == script
        assert client.get(prefix + 'script/skills/targets', params={'release_id':script['id']}).json()['release']['id'] == script['id']
        doc = {'project': {'title': '山脉', 'script': '先看现象。', 'style': '科普'},
               'brief': {'goal': '讲解'}, 'scenes': []}
        suggestions = attach_narrative_skills(doc, service, owner, ('script', 'storyboard'))
        assert suggestions
        for row in suggestions:
            expected = newer['id'] if row['library'] == 'script' else releases['storyboard']['id']
            assert expected in row['skill_md']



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
