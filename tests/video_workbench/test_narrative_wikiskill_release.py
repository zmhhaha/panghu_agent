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
