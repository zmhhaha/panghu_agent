import hashlib
import re

from fastapi.testclient import TestClient
import pytest

from test_joint_plan_api import Gateway, start
from test_narrative_learning_service import Engine, URLS
from agent_service.profiles.video_references import reference_urls
from video_workbench.app import create_app
from video_workbench.learning_library_pages import GALLERY_CSS
from video_workbench.narrative_learning_service import NarrativeLearningService


@pytest.mark.parametrize('mode', ['structured', 'style'])
@pytest.mark.parametrize('publication_mode', ['automatic', 'reviewed'])
def test_published_sibling_libraries_feed_the_formal_project_by_revision(
        tmp_path, monkeypatch, mode, publication_mode):
    editor, producer = 'example/publisher', 'example/producer'
    monkeypatch.setenv('SERVICE_AUTH_ISSUER', 'https://issuer.test')
    monkeypatch.setenv('VIDEO_NARRATIVE_DEVELOPERS', editor)
    monkeypatch.setenv('VIDEO_NARRATIVE_PUBLISHER_OWNER', editor)
    monkeypatch.setenv('VIDEO_NARRATIVE_AGENT_INPUT_MODE', mode)
    library = NarrativeLearningService(tmp_path / 'learning.db', Engine(), publication_mode=publication_mode)
    app = create_app(db_path=tmp_path / 'workbench.db', narrative_learning=library, background=False,
                     joint_plan_enabled=True, joint_plan_gateway=Gateway(), trusted_hosts={'testserver'})
    routes = {domain: '/api/learning-libraries/' + domain for domain in ('script', 'storyboard')}
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        def login(owner):
            client.headers['X-Forwarded-User'] = owner
            client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']

        for url in ('/dev/scripts/', '/dev/storyboards/'):
            assert client.get(url).status_code == 401
        login(producer)
        for url in ('/dev/scripts/', '/dev/storyboards/', routes['script'] + '/skills'):
            assert client.get(url).status_code == 403
        client.headers['X-Forwarded-User'] = editor
        del client.headers['X-CSRF-Token']
        for domain, url in [('script', '/dev/scripts/'), ('storyboard', '/dev/storyboards/')]:
            page = client.get(url)
            assert page.status_code == 200
            assert f'data-library="{domain}"' in page.text
            assert 'no-store' in page.headers['cache-control']
            assert f'已登录 · {editor}' in page.text
            assert '<meta name="learning-available" content="true">' in page.text
            token = re.search(r'<meta name="learning-csrf-token" content="([\w-]+)">', page.text).group(1)
            listing = client.get(routes[domain] + '/sources').json()
            assert listing['sources'] == []
            assert listing['publication_mode'] == publication_mode
            client.headers['X-CSRF-Token'] = token
        assert client.get('/assets/animation-method-gallery.css').content == GALLERY_CSS.read_bytes()
        body = dict(request_id='source', url=URLS[0])
        del client.headers['X-CSRF-Token']
        assert client.post(routes['script'] + '/sources', json=body).status_code == 403
        client.headers['X-CSRF-Token'] = token
        detail = {}
        sources = [('script', 0), ('storyboard', 0)]
        if publication_mode == 'reviewed':
            sources.insert(0, ('script', 3))
        for domain, index in sources:
            path = routes[domain] + '/sources'
            added = client.post(path, json=dict(request_id=f'source-{index}', url=URLS[index]))
            assert added.status_code == 202 and library.advance()
            detail[domain] = client.get(path + '/' + added.json()['id']).json()
        published, files = {}, {}
        for domain, row in detail.items():
            if publication_mode == 'automatic':
                skills = client.get(routes[domain] + '/skills').json()['skills']
                skill, = skills
                assert skill['source_id'] == row['id']
                assert skill['publication_mode'] == 'automatic'
                assert row['candidates'][0]['published_skill_id'] == skill['id']
                published[domain] = skill['id']
            else:
                path = routes[domain] + '/validations'
                result = client.post(path, json=dict(request_id='validate', source_id=row['id'],
                                                     candidate_id=row['candidates'][0]['id']))
                assert result.status_code == 202 and library.advance()
                validation = f"{path}/{result.json()['id']}"
                assert client.get(validation).json()['state'] == 'ready'
                assert client.get(routes[domain] + '/skills').json()['skills'] == []
                published[domain] = client.post(validation + '/review',
                    json=dict(request_id='human', decision='approve')).json()['skill_id']
            file = client.get(f"{routes[domain]}/skills/{published[domain]}/SKILL.md")
            assert file.status_code == 200 and 'SKILL.md' in file.headers['content-disposition']
            assert URLS[0] in file.text
            if publication_mode == 'automatic':
                assert '学习后自动收录' in file.text and '获批用途' not in file.text
            files[domain] = file.text
        if publication_mode == 'automatic':
            assert library.engine.comparisons == []

        login(producer)
        def plan(key, style='画风清晰', **options):
            project = client.post('/api/projects', json=dict(title='科普开场', script='先判断。再揭晓。', style=style)).json()
            response = start(client, project, key=key, **options)
            assert response.status_code == 202, response.text
            app.state.joint_plan_workflow.tick()
            stored = app.state.joint_plan_store.operation(response.json()['id'], producer)
            assert stored['status'] == 'completed'
            return project, stored

        historical, first = plan('plan-both-libraries')
        def sent(op):
            return op['document'].get('narrative_wikiskills', op.get('offered_narrative_wikiskills', []))

        snapshots = sent(first)
        assert {s['library']: s['id'] for s in snapshots} == published
        if mode == 'style':
            assert 'narrative_wikiskills' not in first['document']
            style = first['document']['project']['style']
            assert style.startswith('画风清晰\n\n')
            assert not reference_urls(style)
            for snapshot in snapshots:
                excerpt = snapshot['skill_md']
                assert excerpt in style
                assert snapshot['skill_md_sha256'] == hashlib.sha256(excerpt.encode()).hexdigest()
                assert excerpt == files[snapshot['library']].replace(URLS[0], '山脉')
            long_style = '字' * 3950
            _, full = plan('existing-long-style', style=long_style)
            assert full['document']['project']['style'] == long_style and not sent(full)
        else:
            assert {s['library']: s['skill_md'] for s in snapshots} == files
        version, = client.get(f"/api/projects/{historical['id']}/joint-plan").json()['versions']
        assert version['offered_narrative_wikiskills'] == snapshots
        _, disabled = plan('plan-no-libraries', use_wikiskill=False)
        assert not sent(disabled) and disabled['document']['project']['style'] == '画风清晰'
        login(editor)
        correction = client.post(routes['script'] + '/sources/' + detail['script']['id'] + '/transcript',
            json=dict(request_id='edit', expected_revision=1, segment_id='speech-1', text='答案已经揭晓'))
        assert correction.json()['affected_skill_ids'] == [published['script']]
        assert client.get(f"{routes['script']}/skills/{published['script']}/SKILL.md").status_code == 409
        login(producer)
        _, after = plan('after-pause')
        assert [s['id'] for s in sent(after)] == [published['storyboard']]
        replay = start(client, historical, key='plan-both-libraries')
        assert replay.json()['id'] == first['id']
        assert sent(app.state.joint_plan_store.operation(first['id'])) == snapshots
