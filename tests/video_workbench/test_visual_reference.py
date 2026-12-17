"""Visual references keep source, range, authorization and adopted method."""
import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from video_workbench.app import create_app
from video_workbench.store import Store
from video_workbench.visual_reference import ProductionReferenceUseStore, VisualReferenceSearch


OWNER = 'local-developer'


def use_request(decision='used', reference=None):
    if reference is None and decision != 'original':
        reference = dict(kind='video', source_id='clip-1', version='v1',
            range={'start_seconds': 2, 'end_seconds': 4}, authorization='owner approved learning',
            use_scope='learning', adopted_experience='Use the pause before the reveal.')
    return dict(problem='make the drop visible before the sentence', target=dict(shot_id='shot-1'),
        decision=decision, reference=reference, reason='the drop is noticed first')


class MethodClient:
    def picture_catalogue(self, owner, **page):
        if page.get('view') != 'references' or not page.get('q'):
            raise AssertionError('picture search must use references and the query')
        return dict(references=[dict(id='picture-1', file_name='layout.png',
            sha256='1' * 64, url='/api/picture-lab/references/picture-1/media')])

    def video_catalogue(self, owner, **page):
        return dict(references=[dict(id='video-1', file_name='reveal.mp4',
            sha256='2' * 64, url='/api/video-lab/references/video-1/media')])

    def published_catalog(self, owner):
        return dict(methods=[dict(id='method-1', title='Pause before the reveal',
            problem='attention is split', applicability='short explanatory shots',
            sha256='3' * 64)])


class Narrative:
    def search_skills(self, owner, domain, query, limit=5):
        assert domain == 'storyboard'
        return [dict(id='skill-1', title='Lead the eye', goal='show the answer after the cue',
            applicability='action before text', sha256='4' * 64)]


def test_reference_use_requires_a_source_range_and_learning_scope(tmp_path):
    store = Store(tmp_path / 'db')
    uses = ProductionReferenceUseStore(store)
    project = store.create_project(OWNER, dict(title='reference', script='write'))
    saved = uses.create(OWNER, project['id'], use_request(), 'reference-use-1')
    assert saved['decision'] == 'used'
    assert saved['reference']['authorization'] == 'owner approved learning'
    assert saved['reference']['adopted_experience']
    assert saved['direct_code_use_authorized'] is False
    assert uses.create(OWNER, project['id'], use_request(), 'reference-use-1') == saved
    assert uses.get(OWNER, saved['id']) == saved
    assert uses.list(OWNER, project['id']) == [saved]


def test_original_and_invalid_reference_records_are_separated(tmp_path):
    store = Store(tmp_path / 'db')
    uses = ProductionReferenceUseStore(store)
    project = store.create_project(OWNER, dict(title='reference', script='write'))
    original = uses.create(OWNER, project['id'], use_request('original', None), 'reference-original')
    assert original['reference'] is None and original['decision'] == 'original'
    with pytest.raises(ServiceError, match='visual_reference_original_has_source'):
        uses.create(OWNER, project['id'],
            use_request('original', use_request('used')['reference']), 'reference-original-bad')
    no_experience = use_request()
    no_experience['reference']['adopted_experience'] = ''
    with pytest.raises(ServiceError, match='visual_reference_adopted_experience_required'):
        uses.create(OWNER, project['id'], no_experience, 'reference-no-experience')
    no_version = use_request()
    no_version['reference']['version'] = None
    no_version['reference']['range'] = None
    with pytest.raises(ServiceError, match='visual_reference_version_or_range_required'):
        uses.create(OWNER, project['id'], no_version, 'reference-no-version')
    direct = use_request()
    direct['reference']['use_scope'] = 'direct_code'
    with pytest.raises(ServiceError, match='visual_reference_use_scope_not_admitted'):
        uses.create(OWNER, project['id'], direct, 'reference-direct')


def test_cross_library_search_normalizes_all_four_sources():
    search = VisualReferenceSearch(method_client=MethodClient(), narrative_learning=Narrative())
    result = search.search(OWNER, 'reveal')
    assert result['schema'] == 'video.visual-reference-search.v1'
    assert {row['kind'] for row in result['candidates']} == {
        'picture', 'video', 'effect', 'wikiskill'}
    assert result['sources']['picture']['count'] == 1
    assert all(row['version'] for row in result['candidates'])
    assert all(row['authorization'] is None for row in result['candidates'])


def test_search_keeps_other_sources_when_one_is_unavailable():
    class Broken(MethodClient):
        def picture_catalogue(self, owner, **page):
            raise ServiceError('picture_lab_unavailable', 503)
    result = VisualReferenceSearch(method_client=Broken(), narrative_learning=None).search(
        OWNER, 'reveal')
    assert result['sources']['picture']['error'] == 'picture_lab_unavailable'
    assert result['sources']['wikiskill']['available'] is False
    assert {row['kind'] for row in result['candidates']} == {'video', 'effect'}


def test_animation_wikiskill_release_is_used_before_narrative_fallback():
    class Skills(MethodClient):
        def wikiskill_active(self, owner):
            return dict(packages=[dict(skill_id='skill-anim', version='1',
                kind='drawing', name='Reveal cue', description='lead the eye to the drop',
                sha256='5' * 64)])
    result = VisualReferenceSearch(method_client=Skills(), narrative_learning=Narrative()).search(
        OWNER, 'reveal')
    skill, = [row for row in result['candidates'] if row['kind'] == 'wikiskill']
    assert skill['source_id'] == 'skill-anim'
    assert skill['version'] == '5' * 64


def test_reference_routes_record_a_use_and_search_without_method_lab(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='reference', script='write')).json()
        search = client.get(f"/api/v1/projects/{project['id']}/visual-reference-search",
            params={'q': 'show the reveal'})
        assert search.status_code == 200, search.text
        assert search.json()['sources']['picture']['available'] is False
        created = client.post(f"/api/v1/projects/{project['id']}/visual-reference-uses",
            json=use_request('original', None), headers={'Idempotency-Key': 'reference-http-use'})
        assert created.status_code == 201, created.text
        assert created.json()['decision'] == 'original'
