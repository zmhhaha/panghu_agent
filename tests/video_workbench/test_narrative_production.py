import hashlib
import re

from fastapi.testclient import TestClient
import pytest

from test_joint_plan_api import Gateway, start
from test_narrative_learning_service import Engine, URLS, learn
from agent_service.profiles.video_references import reference_urls
from video_workbench.app import create_app
from video_workbench.learning_library_pages import GALLERY_CSS
from video_workbench.narrative_learning_service import NarrativeLearningService
from video_workbench.narrative_production import attach_narrative_skills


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


@pytest.mark.parametrize('input_mode', ['structured', 'style'])
def test_production_limits_target_recommendations_and_reads_explicit_scene_decisions(tmp_path, monkeypatch, input_mode):
    class DecisionEngine(Engine):
        def analyze(self, owner, domain, url, **kwargs):
            study = super().analyze(owner, domain, url, **kwargs)
            template = study['candidates'][0]
            study['candidates'] = [
                dict(template, title='固定比较版式方案 ' + str(index), applicability='用共同参照')
                for index in range(6)
            ] + [
                dict(template, title='无字观察画面方案 ' + str(index), applicability='看清再切')
                for index in range(6)
            ] + [
                dict(template, title='用具体例子方案 ' + str(index), applicability='从局部推到整体')
                for index in range(6)
            ] + [
                dict(template, title='先埋关键词方案', applicability='铺垫与揭晓')
                for index in range(6)
            ]
            return study

    library = NarrativeLearningService(tmp_path / 'decisions.db', DecisionEngine(), publication_mode='automatic')
    owner = 'local-developer'
    for domain in ('script', 'storyboard'):
        learn(library, domain, 0, owner=owner)
    document = dict(
        project=dict(title='山脉', style='保留原风格', script='以山谷为话题。'),
        brief=dict(goal='用同屏对照'),
        scenes=[dict(visual_description='保持无字观察画面，然后用一个例子解释，再铺垫与揭晓')],
    )
    rows = attach_narrative_skills(document, library, owner, ('script', 'storyboard'), input_mode=input_mode)
    titles = [row['title'] for row in rows]
    assert len(rows) == len(set(row['id'] for row in rows)) == 6
    assert {row['library'] for row in rows} == {'script', 'storyboard'}
    assert sum('固定比较版式' in title for title in titles) == 2
    assert all(sum(prefix in title for title in titles) <= 2 for prefix in (
        '无字观察画面', '用具体例子', '先埋关键词',
    ))
    assert '固定比较版式' in titles[0]
    assert any('无字观察画面' in title for title in titles)
    assert any('用具体例子' in title for title in titles)
    assert any('先埋关键词' in title for title in titles)
    assert all('现有第 1 镜的视觉说明' in row['skill_md']
               for row in rows if '固定比较版式' not in row['title'])
    if input_mode == 'structured':
        assert document['narrative_wikiskills'] == rows
        assert document['project']['style'] == '保留原风格'
    else:
        assert 'narrative_wikiskills' not in document
        assert len(document['project']['style']) <= 4000
        assert not reference_urls(document['project']['style'])
        assert all(row['skill_md'] in document['project']['style'] for row in rows)

    monkeypatch.setenv('VIDEO_NARRATIVE_AGENT_INPUT_MODE', input_mode)
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
                     narrative_learning=library, joint_plan_gateway=Gateway(), joint_plan_enabled=True,
                     trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='铁路延误', script='列车先进入队列。',
                                                         style='清晰图解')).json()
        response = start(client, project, instruction='用同屏对照比较两个调度方案')
        assert response.status_code == 202, response.text
        operation = app.state.joint_plan_store.operation(response.json()['id'], owner)
        offered = (operation['document'].get('narrative_wikiskills')
                   or operation['offered_narrative_wikiskills'])
        assert len(offered) == 2 and {row['library'] for row in offered} == {'script', 'storyboard'}
        assert all('固定比较版式' in row['title'] and '制作指令第 1 句' in row['skill_md'] for row in offered)


@pytest.mark.parametrize('input_mode', ['structured', 'style'])
def test_same_target_tracks_each_brief_clause_and_shot_without_repeating_skill_body(tmp_path, input_mode):
    class DecisionEngine(Engine):
        def analyze(self, owner, domain, url, **kwargs):
            study = super().analyze(owner, domain, url, **kwargs)
            template = study['candidates'][0]
            study['candidates'] = [dict(template, title='用同屏对照')] + [
                dict(template, title=f'固定比较版式呈现{topic}', applicability=topic)
                for topic in ('火山喷发', '港口风浪', '河谷水量', '地铁故障')
            ]
            return study

    library = NarrativeLearningService(tmp_path / 'repeated-goal.db', DecisionEngine(), publication_mode='automatic')
    learn(library, 'storyboard', 0)
    document = dict(
        project=dict(title='四种场景', style='保持统一画风', script='从自然场景讲到城市。'),
        brief=dict(goal='火山喷发用同屏对照；港口风浪用同屏对照。'),
        scenes=[dict(visual_description='河谷水量用同屏对照'), dict(visual_description='地铁故障用同屏对照')],
    )
    rows = attach_narrative_skills(document, library, 'alice', ('storyboard',), input_mode=input_mode)
    assert len(rows) == len({row['id'] for row in rows}) == 5
    by_title = {row['title']: row['skill_md'] for row in rows}
    common = by_title['用同屏对照']
    assert common.count('# 用同屏对照') == common.count('## 本次建议用途') == 1
    for topic, location in (
        ('火山喷发', '简报第 1 句'), ('港口风浪', '简报第 2 句'),
        ('河谷水量', '现有第 1 镜的视觉说明'), ('地铁故障', '现有第 2 镜的视觉说明'),
    ):
        assert location in common
        assert location in by_title[f'固定比较版式呈现{topic}']
        assert sum(location in markdown for markdown in by_title.values()) == 2
    assert all(hashlib.sha256(row['skill_md'].encode()).hexdigest() == row['skill_md_sha256'] for row in rows)
    if input_mode == 'style':
        assert document['project']['style'].count('# 用同屏对照') == 1
        assert common in document['project']['style'] and len(document['project']['style']) <= 4000

        first_use = common.split('- 简报第 2 句', 1)[0]
        first_use_end = document['project']['style'].index(first_use) + len(first_use)
        original_style_length = len('保持统一画风')
        tight_style = '字' * (4000 - first_use_end + original_style_length)
        document['project']['style'] = tight_style
        fitted, = attach_narrative_skills(document, library, 'alice', ('storyboard',), input_mode='style')
        assert fitted['skill_md'] == first_use
        assert len(document['project']['style']) == 4000
    else:
        assert document['narrative_wikiskills'] == rows
