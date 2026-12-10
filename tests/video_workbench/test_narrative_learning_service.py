from concurrent.futures import ThreadPoolExecutor
import sqlite3
from threading import Event

from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.narrative_learning_http import register_narrative_learning_routes
from video_workbench.narrative_learning_service import NarrativeLearningService, TASK_SECONDS


URLS = [f'https://www.bilibili.com/video/BV1abc12345{suffix}/?p=1' for suffix in 'ABCDEF']


class Engine:
    def __init__(self):
        self.analyzed = []
        self.whole_scripts = []
        self.selections = []
        self.comparisons = []

    def analyze(self, owner, domain, url, *, deadline_at, progress):
        self.analyzed.append((owner, domain, url))
        progress('analysis')
        topic_index = URLS.index(url)
        topic = ('山脉', '山脉', '候鸟', '珊瑚', '月亮', '气象')[topic_index]
        transcript = [{'id': 'speech-1', 'text': topic, 'start_seconds': 0, 'end_seconds': 2},
                      {'id': 'speech-2', 'text': '未被引用的第二段', 'start_seconds': 2, 'end_seconds': 3}]
        return dict(source=dict(url=url, source_id=url, duration_seconds=10, title=topic), topic=topic,
                    transcript=transcript,
                    sections=[dict(title='开场', summary='让观众先预测', start_seconds=0, end_seconds=8)],
                    shots=[dict(id='shot-1', start_seconds=0, end_seconds=3, description='全景')]
                    if domain == 'storyboard' else [],
                    candidates=[dict(title='先预测再揭晓', technique='让观众先作判断', applicability='科普开场',
                                     evidence=[dict(start_seconds=2, end_seconds=6, label='先出现问题', evidence_id='speech-1')])])

    def analyze_whole_script(self, study, transcript, *, deadline_at, stopping):
        self.whole_scripts.append((study['topic'], transcript['revision'], transcript['segments'][0]['text']))
        assert not stopping()
        return dict(schema_version='video.whole-script-study.v1', throughline='从预测到解释',
                    chapters=[], setup_payoffs=[], reuse=[])

    def select_target(self, owner, domain, source, candidate, targets, *, deadline_at, progress):
        self.selections.append([row['study']['topic'] for row in targets])
        match = next((row for row in targets if row['study']['topic'] != '候鸟'), None)
        return dict(target_id=match['id'], reason='原稿适合在开头设置问题') if match else None

    def validate_case(self, owner, domain, source, candidate, target, *, deadline_at, progress):
        self.comparisons.append((domain, target['topic']))
        if domain == 'script':
            original = dict(title='原稿', text=target['transcript'][0]['text'])
            revised = dict(title='改稿', text='先猜猜。' + original['text'])
        else:
            original = dict(title='草稿 A', shots=[dict(start_seconds=0, end_seconds=3, description='细节')])
            revised = dict(title='草稿 B', shots=[dict(start_seconds=0, end_seconds=3, description='全景')])
        return dict(goal='科普开场的观众判断', original=original, revised=revised,
                    changes=[dict(location='1', summary='先提出问题')], review=dict(summary='增加参与机会'))


@pytest.fixture
def service(tmp_path):
    return NarrativeLearningService(tmp_path / 'learning.sqlite3', Engine())


def learn(service, domain, index, *, owner='alice'):
    row = service.submit_source(owner, domain, f'learn-{index}', URLS[index])
    assert service.advance()
    return service.get_source(owner, domain, row['id'])


def test_whole_script_queue_uses_current_transcript_and_reuses_completed_analysis(service):
    source = learn(service, 'script', 0)
    source_id = source['id']
    assert source['whole_script'] is None
    service.correct_transcript('alice', 'script', 'revise', source_id, 1, 'speech-1', '校正后的证据')

    first = service.submit_whole_script('alice', 'script', 'whole-start', source_id)
    assert first['status'] == 'queued' and first['transcript_revision'] == 2
    assert first['result'] is None and service.engine.whole_scripts == []
    assert service.submit_whole_script('alice', 'script', 'whole-repeat', source_id) == first
    assert service.submit_whole_script('alice', 'script', 'whole-start', source_id) == first
    assert service.get_source('alice', 'script', source_id)['whole_script'] == first
    with pytest.raises(ServiceError, match='narrative_learning_record_not_found'):
        service.submit_whole_script('bob', 'script', 'whole-other-owner', source_id)

    assert service.advance()
    assert service.engine.whole_scripts == [('山脉', 2, '校正后的证据')]
    completed = service.get_source('alice', 'script', source_id)['whole_script']
    assert completed['status'] == 'completed' and completed['result']['throughline'] == '从预测到解释'
    reopened = NarrativeLearningService(service.path)
    assert reopened.submit_whole_script('alice', 'script', 'whole-reopened', source_id) == completed
    assert reopened.get_source('alice', 'script', source_id)['whole_script'] == completed
    assert not service.advance()


def test_completed_whole_script_reruns_once_and_retains_previous_result(service):
    source_id = learn(service, 'script', 0)['id']
    first = service.submit_whole_script('alice', 'script', 'whole-start', source_id)
    assert service.advance()
    previous = service.get_source('alice', 'script', source_id)['whole_script']
    assert previous['id'] == first['id'] and previous['status'] == 'completed'

    assert service.submit_whole_script('alice', 'script', 'whole-start', source_id, rerun=False) == previous
    with pytest.raises(ServiceError, match='narrative_learning_request_conflict'):
        service.submit_whole_script('alice', 'script', 'whole-start', source_id, rerun=True)

    def rerun(number):
        return service.submit_whole_script('alice', 'script', f'whole-rerun-{number}', source_id, rerun=True)

    with ThreadPoolExecutor(max_workers=4) as executor:
        attempts = list(executor.map(rerun, range(4)))
    second, = {item['id'] for item in attempts}
    assert second != first['id']
    pending = service.get_source('alice', 'script', source_id)
    assert pending['whole_script']['id'] == second and pending['whole_script']['status'] == 'queued'
    assert pending['previous_whole_script'] == previous
    assert service.advance()
    assert not service.advance()
    detail = service.get_source('alice', 'script', source_id)
    assert detail['whole_script']['id'] == second and detail['whole_script']['status'] == 'completed'
    assert detail['previous_whole_script'] == previous
    assert service.submit_whole_script('alice', 'script', 'whole-start', source_id) == previous
    assert service.submit_whole_script('alice', 'script', 'whole-latest', source_id) == detail['whole_script']
    assert len(service.engine.analyzed) == 1 and len(service.engine.whole_scripts) == 2
    with service._db(write=True) as db:
        assert db.execute('SELECT state FROM narrative_whole_scripts WHERE id=?',
                          (first['id'],)).fetchone()['state'] == 'superseded'
        db.execute('DROP INDEX narrative_live_whole_script')
        db.execute("CREATE UNIQUE INDEX narrative_live_whole_script "
                   "ON narrative_whole_scripts(source_id, transcript_revision) "
                   "WHERE state IN ('queued', 'running', 'completed')")


def test_failed_whole_script_attempt_can_be_retried_without_relearning_source(service, monkeypatch):
    source = learn(service, 'script', 0)
    source_id = source['id']
    analyze = service.engine.analyze_whole_script

    def unavailable(*args, **kwargs):
        raise ServiceError('narrative_model_call_failed', 502)

    monkeypatch.setattr(service.engine, 'analyze_whole_script', unavailable)
    first = service.submit_whole_script('alice', 'script', 'whole-failed', source_id)
    assert service.advance()
    failed = service.get_source('alice', 'script', source_id)
    assert failed['state'] == 'completed' and failed['candidates'] == source['candidates']
    assert failed['whole_script']['status'] == 'failed'
    assert failed['whole_script']['error'] == 'narrative_model_call_failed'
    assert service.submit_whole_script('alice', 'script', 'whole-failed', source_id) == failed['whole_script']

    retry = service.submit_whole_script('alice', 'script', 'whole-retry', source_id)
    assert retry['id'] != first['id'] and retry['transcript_revision'] == first['transcript_revision']
    monkeypatch.setattr(service.engine, 'analyze_whole_script', analyze)
    assert service.advance()
    assert service.get_source('alice', 'script', source_id)['whole_script']['status'] == 'completed'
    assert len(service.engine.analyzed) == 1


def test_whole_script_correction_fences_running_attempt_and_hides_historical_analysis(service, monkeypatch):
    source_id = learn(service, 'script', 0)['id']
    analyze = service.engine.analyze_whole_script
    started = Event()
    release = Event()

    def paused(study, transcript, *, deadline_at, stopping):
        result = analyze(study, transcript, deadline_at=deadline_at, stopping=stopping)
        started.set()
        assert release.wait(5)
        assert stopping()
        return result

    first = service.submit_whole_script('alice', 'script', 'whole-active', source_id)
    monkeypatch.setattr(service.engine, 'analyze_whole_script', paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(service.advance)
        assert started.wait(5)
        try:
            running = service.get_source('alice', 'script', source_id)['whole_script']
            assert running['status'] == 'running' and running['deadline_at'] is not None
            corrected = service.correct_transcript('alice', 'script', 'correct-active', source_id, 1,
                                                   'speech-1', '更正后的材料')
            assert corrected['whole_script'] is None
            with pytest.raises(ServiceError, match='narrative_whole_script_transcript_changed'):
                service.submit_whole_script('alice', 'script', 'whole-active', source_id)
        finally:
            release.set()
        assert worker.result(5)

    with service._db() as db:
        stale = db.execute('SELECT state,error,result FROM narrative_whole_scripts WHERE id=?',
                           (first['id'],)).fetchone()
        assert tuple(stale) == ('failed', 'narrative_whole_script_transcript_changed', None)
    assert service.get_source('alice', 'script', source_id)['whole_script'] is None
    monkeypatch.setattr(service.engine, 'analyze_whole_script', analyze)
    second = service.submit_whole_script('alice', 'script', 'whole-current', source_id)
    assert second['id'] != first['id'] and second['transcript_revision'] == 2
    assert service.advance()
    assert service.engine.whole_scripts == [('山脉', 1, '山脉'), ('山脉', 2, '更正后的材料')]
    assert service.get_source('alice', 'script', source_id)['whole_script']['status'] == 'completed'

    service.correct_transcript('alice', 'script', 'correct-completed', source_id, 2, 'speech-1', '另一版材料')
    replay = service.correct_transcript('alice', 'script', 'correct-active', source_id, 1, 'speech-1', '更正后的材料')
    assert replay['transcript']['revision'] == 2 and replay['whole_script'] is None
    assert service.get_source('alice', 'script', source_id)['whole_script'] is None


def test_whole_script_requires_a_completed_source_with_transcript(service, monkeypatch):
    analyze = service.engine.analyze

    def without_transcript(*args, **kwargs):
        return dict(analyze(*args, **kwargs), transcript=[])

    monkeypatch.setattr(service.engine, 'analyze', without_transcript)
    source = service.submit_source('alice', 'script', 'empty-transcript', URLS[0])
    with pytest.raises(ServiceError, match='narrative_learning_source_not_completed'):
        service.submit_whole_script('alice', 'script', 'whole-pending', source['id'])
    assert service.advance()
    with pytest.raises(ServiceError, match='narrative_whole_script_requires_transcript'):
        service.submit_whole_script('alice', 'script', 'whole-empty', source['id'])
    assert not service.advance()


@pytest.mark.parametrize('domain', ['script', 'storyboard'])
@pytest.mark.parametrize(('code', 'acquisition_failed'), [
    ('remote_reference_source_unavailable', True),
    ('narrative_video_incomplete', True),
    ('narrative_model_call_failed', False),
    ('narrative_source_no_audio', False),
    ('remote_reference_deadline_exhausted', False),
])
def test_source_history_distinguishes_acquisition_from_other_failures(service, monkeypatch, domain, code,
                                                                   acquisition_failed):
    def fail(*args, **kwargs):
        raise ServiceError(code, 502)

    monkeypatch.setattr(service.engine, 'analyze', fail)
    source = learn(service, domain, 0)
    listed, = service.list_sources('alice', domain)
    for row in (source, listed):
        assert row['state'] == 'failed' and row['error'] == code
        assert row.get('source_acquisition_failed', False) is acquisition_failed


@pytest.mark.parametrize('domain', ['script', 'storyboard'])
def test_automatic_completion_publishes_timed_evidence_without_comparison(tmp_path, domain):
    path = tmp_path / 'automatic.db'
    engine = Engine()
    service = NarrativeLearningService(path, engine, publication_mode='automatic')
    source = learn(service, domain, 0)
    candidate, = source['candidates']
    skill, = service.search_skills('alice', domain, '适合科普开场')
    assert skill['id'] == candidate['published_skill_id']
    assert skill['publication_mode'] == 'automatic'
    assert skill['evidence'] == candidate['evidence']
    assert len(skill['source_study_sha256']) == 64
    assert not {'validation_id', 'comparison_sha256', 'approval', 'target_source_id'} & skill.keys()
    assert service.list_validations('alice', domain) == []
    assert service.list_skills('bob', domain) == []
    assert engine.selections == engine.comparisons == []
    reopened = NarrativeLearningService(path, publication_mode='automatic')
    assert reopened.search_skills('alice', domain, '适合科普开场') == [skill]


def test_automatic_wikiskill_backfill_preserves_reviewed_links_and_skips_rejected_and_old_evidence(tmp_path):
    path = tmp_path / 'legacy.db'
    legacy = NarrativeLearningService(path, Engine())
    approved_source = learn(legacy, 'script', 0)
    rejected_source = learn(legacy, 'script', 2)
    target = learn(legacy, 'script', 3)
    stale_source = learn(legacy, 'script', 4)
    for key, source, decision in [('approved', approved_source, 'approve'), ('rejected', rejected_source, 'reject')]:
        comparison = legacy.begin_validation('alice', 'script', key, source['id'],
                                             source['candidates'][0]['id'], target_source_id=target['id'])
        assert legacy.advance()
        result = legacy.review_validation('alice', 'script', key, comparison['id'], decision)
        if decision == 'approve':
            reviewed_id = result['skill_id']
    legacy.link_skill_case('alice', 'script', 'existing-case', reviewed_id,
                           target['id'], target['candidates'][0]['id'])
    legacy.correct_transcript('alice', 'script', 'existing-correction', stale_source['id'], 1,
                              'speech-1', '变更过的证据', impact='meaning')
    legacy.correct_transcript('alice', 'script', 'review-pause', approved_source['id'], 1,
                              'speech-1', '待审阅的更改', impact='meaning')
    # Simulate the deployed schema before validation_id was made nullable.
    db = sqlite3.connect(path)
    try:
        db.executescript('''
            PRAGMA foreign_keys=OFF;
            CREATE TABLE old_skills (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, domain TEXT NOT NULL,
                validation_id TEXT NOT NULL UNIQUE REFERENCES narrative_validations(id),
                created_at REAL NOT NULL, document TEXT NOT NULL
            );
            INSERT INTO old_skills SELECT * FROM narrative_skills;
            DROP TABLE narrative_skills;
            ALTER TABLE old_skills RENAME TO narrative_skills;
        ''')
    finally:
        db.close()

    service = NarrativeLearningService(path, publication_mode='automatic')
    skills = {skill['source_id']: skill for skill in service.list_skills('alice', 'script')}
    assert set(skills) == {approved_source['id'], target['id']}
    assert skills[target['id']]['publication_mode'] == 'automatic'
    reviewed = skills[approved_source['id']]
    assert reviewed['id'] == reviewed_id and reviewed['publication_mode'] == 'reviewed'
    assert reviewed['status'] == 'paused'
    assert reviewed['cases'][0]['source_id'] == target['id']
    with service._db() as db:
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []


def test_storyboard_reanalysis_supersedes_automatic_production_results_but_keeps_markdown(tmp_path):
    engine = Engine()
    service = NarrativeLearningService(tmp_path / 'storyboard.db', engine, publication_mode='automatic')
    previous = learn(service, 'storyboard', 0)
    previous_id = previous['candidates'][0]['published_skill_id']
    queued = service.submit_source('alice', 'storyboard', 'redo-storyboard', URLS[0], reanalyze=True)
    assert [skill['id'] for skill in service.search_skills('alice', 'storyboard', '科普开场')] == [previous_id]
    assert service.advance()
    current = service.get_source('alice', 'storyboard', queued['id'])
    current_id = current['candidates'][0]['published_skill_id']
    assert current_id != previous_id
    assert [skill['id'] for skill in service.search_skills('alice', 'storyboard', '科普开场')] == [current_id]
    assert '先预测再揭晓' in service.published_markdown('alice', 'storyboard', previous_id)


def test_automatic_wikiskill_optional_review_can_pause_and_later_approve_same_skill(tmp_path):
    service = NarrativeLearningService(tmp_path / 'review.db', Engine(), publication_mode='automatic')
    source = learn(service, 'script', 0)
    target = learn(service, 'script', 3)
    candidate, = source['candidates']
    skill_id = candidate['published_skill_id']
    args = source['id'], candidate['id']
    validation = service.begin_validation('alice', 'script', 'first', *args, target_source_id=target['id'])
    assert service.advance()
    assert service.get_validation('alice', 'script', validation['id'])['published_skill_id'] == skill_id
    service.review_validation('alice', 'script', 'reject', validation['id'], 'reject', reason='原文遗漏条件')
    skill = next(item for item in service.list_skills('alice', 'script') if item['id'] == skill_id)
    assert skill['status'] == 'paused' and skill['pause']['validation_id'] == validation['id']
    assert all(item['id'] != skill_id for item in service.search_skills('alice', 'script', '科普开场'))

    validation = service.begin_validation('alice', 'script', 'second', *args, target_source_id=target['id'])
    assert service.advance()
    result = service.review_validation('alice', 'script', 'approve', validation['id'], 'approve')
    assert result['skill_id'] == skill_id
    skill = next(item for item in service.list_skills('alice', 'script') if item['id'] == skill_id)
    assert skill['status'] == 'active' and skill['publication_mode'] == 'reviewed'


def test_storyboard_reanalysis_keeps_original_links_and_promotes_only_success(tmp_path, monkeypatch):
    path = tmp_path / 'legacy.sqlite3'
    engine = Engine()
    legacy = NarrativeLearningService(path, engine)
    previous = learn(legacy, 'storyboard', 0)
    with legacy._db(write=True) as db:
        db.execute('DROP INDEX narrative_live_source')
        db.execute("""CREATE UNIQUE INDEX narrative_live_source
            ON narrative_sources(owner, domain, url) WHERE state != 'failed'""")
    service = NarrativeLearningService(path, engine)
    assert service.get_source('alice', 'storyboard', previous['id'])['can_reanalyze']
    attempt = service.submit_source('alice', 'storyboard', 'redo-1', URLS[0], reanalyze=True)
    assert attempt['id'] != previous['id']
    assert service.submit_source('alice', 'storyboard', 'redo-parallel', URLS[0], reanalyze=True)['id'] == attempt['id']
    assert service.list_sources('alice', 'storyboard')[0]['id'] == attempt['id']

    analyze = engine.analyze
    def interrupted(*args, **kwargs):
        raise ServiceError('narrative_model_call_failed', 502)

    monkeypatch.setattr(engine, 'analyze', interrupted)
    assert service.advance()
    assert service.get_source('alice', 'storyboard', attempt['id'])['state'] == 'failed'
    assert service.list_sources('alice', 'storyboard')[0]['id'] == previous['id']

    def improved(*args, **kwargs):
        study = analyze(*args, **kwargs)
        study.update(transcript=[], coverage=dict(frame_scope='cut_start_frames_and_visual_samples',
                                                  storyboard_analysis_version=2))
        study['visual_evidence'] = [
            dict(id='sample-1', start_seconds=0, end_seconds=10, evidence_time=3.05,
                 description='从座位平面图引入问题', frame_sha256='a' * 64,
                 preview_image='data:image/jpeg;base64,/9j/'),
        ]
        study['candidates'][0]['evidence'] = [
            dict(evidence_id='sample-1', start_seconds=0, end_seconds=10, label='平面图用于设置问题'),
        ]
        return study

    monkeypatch.setattr(engine, 'analyze', improved)
    queued = service.submit_source('alice', 'storyboard', 'redo-2', URLS[0], reanalyze=True)
    assert service.advance()
    current = service.get_source('alice', 'storyboard', queued['id'])
    assert current['state'] == 'completed' and not current['can_reanalyze']
    assert 'preview_image' not in current['visual_evidence'][0]
    assert current['candidates'][0]['evidence_kind'] == 'storyboard_visual_sample'
    assert current['candidates'][0]['evidence'][0]['evidence_time'] == 3.05
    assert service.get_source('alice', 'storyboard', previous['id'])['candidates'] == previous['candidates']
    assert [item['id'] for item in service.list_sources('alice', 'storyboard')] == [current['id']]
    assert service.submit_source('alice', 'storyboard', 'redo-3', URLS[0], reanalyze=True)['id'] == current['id']
    assert service.submit_source('alice', 'storyboard', 'redo-1', URLS[0], reanalyze=True)['id'] == attempt['id']
    with pytest.raises(ServiceError, match='narrative_learning_request_conflict'):
        service.submit_source('alice', 'storyboard', 'redo-1', URLS[0])
    with pytest.raises(ServiceError, match='narrative_learning_reanalysis_not_supported'):
        service.submit_source('alice', 'script', 'redo-script', URLS[0], reanalyze=True)

    monkeypatch.setattr(engine, 'analyze', interrupted)
    script = service.submit_source('alice', 'script', 'original-script', URLS[0])
    assert service.advance()
    assert [item['id'] for item in service.list_sources('alice', 'script')] == [script['id']]
    assert service.get_source('alice', 'script', script['id'])['storyboard_source_id'] == current['id']


def test_relearning_without_speech_preserves_visual_evidence_and_manual_approval(service, monkeypatch):
    analyze = service.engine.analyze

    def analyze_silent(owner, domain, url, **kwargs):
        if url != URLS[0]:
            return analyze(owner, domain, url, **kwargs)
        study = analyze(owner, domain, url, **kwargs)
        study.update(transcript=[], coverage={'frame_scope': 'script_visual_samples'}, visual_evidence=[
            dict(id='visual-1', start_seconds=0, end_seconds=10, evidence_time=4.25,
                 frame_sha256='a' * 64, description='角色举起号码牌', onscreen_text='第七号'),
        ])
        study['candidates'][0]['evidence'] = [
            dict(evidence_id='visual-1', start_seconds=0, end_seconds=10, label='角色举起号码牌'),
        ]
        return study

    def no_speech(*args, **kwargs):
        raise ServiceError('narrative_source_no_speech', 422)

    monkeypatch.setattr(service.engine, 'analyze', no_speech)
    old = service.submit_source('alice', 'script', 'first-attempt', URLS[0])
    assert service.advance()
    monkeypatch.setattr(service.engine, 'analyze', analyze_silent)
    source = learn(service, 'script', 0)
    assert source['state'] == 'completed' and 'transcript' not in source
    assert [row['id'] for row in service.list_sources('alice', 'script')] == [source['id']]
    assert service.get_source('alice', 'script', old['id'])['error'] == 'narrative_source_no_speech'
    assert source['coverage']['frame_scope'] == 'script_visual_samples'
    assert source['visual_evidence'][0]['onscreen_text'] == '第七号'
    with pytest.raises(ServiceError, match='narrative_learning_transcript_not_available'):
        service.get_transcript('alice', 'script', source['id'])
    candidate, = source['candidates']
    assert candidate['evidence_kind'] == 'visual_sample'
    assert candidate['evidence'][0]['evidence_time'] == 4.25
    assert candidate['evidence'][0]['frame_sha256'] == 'a' * 64

    target = learn(service, 'script', 3)
    with pytest.raises(ServiceError, match='narrative_learning_target_not_found'):
        service.begin_validation('alice', 'script', 'visual-target', target['id'], target['candidates'][0]['id'],
                                 target_source_id=source['id'])
    comparison = service.begin_validation('alice', 'script', 'test-method', source['id'], candidate['id'],
                                          target_source_id=target['id'])
    assert service.advance()
    assert service.get_validation('alice', 'script', comparison['id'])['state'] == 'ready'
    assert not service.list_skills('alice', 'script')
    approved = service.review_validation('alice', 'script', 'approve-method', comparison['id'], 'approve')
    assert approved['state'] == 'published'
    assert '4.25 秒的画面' in service.published_markdown('alice', 'script', approved['skill_id'])


@pytest.mark.parametrize('edited, segment, impact, stale', [
    ('source', 'speech-1', 'meaning', True),
    ('target', 'speech-1', 'meaning', True),
    ('target', 'speech-2', 'meaning', False),
    ('source', 'speech-1', 'wording', False),
    ('target', 'speech-1', 'wording', False),
])
def test_only_material_changes_to_cited_transcript_invalidate_ready_comparisons(service, edited, segment, impact, stale):
    source = learn(service, 'script', 0)
    target = learn(service, 'script', 3)
    start = dict(source_id=source['id'], candidate_id=source['candidates'][0]['id'],
                 target_source_id=target['id'])
    validation = service.begin_validation('alice', 'script', 'generate', **start)
    assert service.advance()
    assert service.get_validation('alice', 'script', validation['id'])['state'] == 'ready'
    edited_source = source if edited == 'source' else target
    service.correct_transcript('alice', 'script', 'correction', edited_source['id'], 1,
                               segment, '校正后的句段', impact=impact)
    if stale:
        failed = service.get_validation('alice', 'script', validation['id'])
        assert failed['error'] == 'narrative_learning_transcript_changed' and failed['state'] == 'failed'
        with pytest.raises(ServiceError, match='narrative_learning_validation_not_ready'):
            service.review_validation('alice', 'script', 'publish-old', validation['id'], 'approve')
        assert not service.list_skills('alice', 'script')
        retried = service.begin_validation('alice', 'script', 'regenerate', **start)
        assert retried['id'] != validation['id']
        assert service.advance()
        validation = service.get_validation('alice', 'script', retried['id'])
        if edited == 'target':
            assert validation['original']['text'] == '校正后的句段'
    published = service.review_validation('alice', 'script', 'publish', validation['id'], 'approve')
    assert published['state'] == 'published'


@pytest.mark.parametrize('segment, impact, stale', [
    ('speech-1', 'meaning', True),
    ('speech-2', 'meaning', False),
    ('speech-1', 'wording', False),
])
def test_target_correction_while_comparison_runs_uses_draft_citations(service, monkeypatch, segment, impact, stale):
    source = learn(service, 'script', 0)
    target = learn(service, 'script', 3)
    validation = service.begin_validation('alice', 'script', 'generate', source['id'],
                                          source['candidates'][0]['id'], target_source_id=target['id'])
    base_validate = service.engine.validate_case

    def validate(*args, **kwargs):
        draft = base_validate(*args, **kwargs)
        draft['original']['paragraph_ids'] = ['speech-1']
        assert service.get_validation('alice', 'script', validation['id'])['state'] == 'running'
        service.correct_transcript('alice', 'script', 'overlapping-correction', target['id'], 1,
                                   segment, '校正后的句段', impact=impact)
        return draft

    monkeypatch.setattr(service.engine, 'validate_case', validate)
    assert service.advance()
    result = service.get_validation('alice', 'script', validation['id'])
    assert (result['state'], result['error']) == (
        ('failed', 'narrative_learning_transcript_changed') if stale else ('ready', None))


def test_script_cases_share_an_approved_use_and_new_goals_require_separate_review(service, monkeypatch):
    source = learn(service, 'script', 0)
    target = learn(service, 'script', 3)
    root_validation = service.begin_validation('alice', 'script', 'first-use', source['id'],
                                               source['candidates'][0]['id'])
    assert service.advance()
    assert service.get_validation('alice', 'script', root_validation['id'])['target_source_url'] == target['source_url']
    root = service.review_validation('alice', 'script', 'first-review', root_validation['id'], 'approve')['skill_id']
    other = learn(service, 'script', 4)
    candidate = other['candidates'][0]
    link = service.link_skill_case('alice', 'script', 'same-case', root, other['id'], candidate['id'])
    assert service.link_skill_case('alice', 'script', 'same-case', root, other['id'], candidate['id']) == link
    assert service.link_skill_case('alice', 'script', 'again-case', root, other['id'], candidate['id']) == link
    assert service.list_skills('alice', 'script')[0]['cases'] == [link]
    assert (link['source_url'], link['evidence'], link['applicability']) == (
        other['source_url'], candidate['evidence'], candidate['applicability'])
    with pytest.raises(ServiceError):
        service.link_skill_case('bob', 'script', 'foreign', root, other['id'], candidate['id'])

    base_validate = service.engine.validate_case
    def validate(*args, **kwargs):
        output = base_validate(*args, **kwargs)
        output['goal'] = args[3]['goal']
        return output

    monkeypatch.setattr(service.engine, 'validate_case', validate)
    expansion = service.begin_validation('alice', 'script', 'new-use', other['id'], candidate['id'],
                                         group_skill_id=root, new_use_goal='制造悬念')
    assert service.advance()
    ready = service.get_validation('alice', 'script', expansion['id'])
    assert ready['state'] == 'ready' and ready['goal'] == '制造悬念'
    assert ready['group_skill_id'] == root and not service.search_skills('alice', 'script', '制造悬念')
    result = service.review_validation('alice', 'script', 'new-review', expansion['id'], 'approve')
    new_skill, = service.search_skills('alice', 'script', '制造悬念')
    assert new_skill['id'] == result['skill_id'] and new_skill['group_skill_id'] == root
    entries = {row['id']: row for row in service.list_skills('alice', 'script')}
    assert entries[root]['related_uses'] == [dict(id=new_skill['id'], goal='制造悬念', status='active')]
    assert entries[root]['goal'] == '科普开场的观众判断'


def test_script_waits_for_matching_topic_and_approval_survives_restart(service):
    first = learn(service, 'script', 0)
    candidate, = first['candidates']
    assert first['chapters'][0]['candidate_ids'] == [candidate['id']]
    assert first['source_url'] == URLS[0]
    assert 'candidates' not in service.list_sources('alice', 'script')[0]
    start = dict(source_id=first['id'], candidate_id=candidate['id'])
    check = service.begin_validation('alice', 'script', 'validate', **start)
    assert check['state'] == 'waiting'
    assert service.advance()
    assert not service.advance()
    assert service.engine.selections == []
    learn(service, 'script', 1)
    assert service.advance()
    assert service.engine.selections == []
    learn(service, 'script', 2)
    assert service.advance()
    assert service.engine.selections == [['候鸟']]
    assert not service.advance()

    matched = learn(service, 'script', 3)
    assert service.advance()
    result = service.get_validation('alice', 'script', check['id'])
    assert result['target_source_id'] == matched['id'] and result['state'] == 'ready'
    assert result['original']['text'] == '珊瑚' and result['revision']['text'] == '先猜猜。珊瑚'
    assert result['evaluation'] is None and result['feedback'] == []
    assert service.search_skills('alice', 'script', '科普开场') == []
    assert service.begin_validation('alice', 'script', 'validate-again', **start)['id'] == check['id']
    passed = service.review_validation('alice', 'script', 'review', check['id'], 'approve', reason='适合科普开场')
    assert passed['state'] == 'published'

    reopened = NarrativeLearningService(service.path)
    assert reopened.review_validation('alice', 'script', 'review', check['id'], 'approve',
                                      reason='适合科普开场')['skill_id'] == passed['skill_id']
    skill, = reopened.search_skills('alice', 'script', '想要改进科普开场')
    assert skill['skill_scope'] == 'video-script-writing'
    assert skill['source_url'] == URLS[0]
    assert skill['sha256'] == digest({key: value for key, value in skill.items() if key != 'sha256'})
    assert reopened.search_skills('alice', 'script', '不相关戏剧人物') == []
    assert reopened.list_skills('alice', 'storyboard') == []
    assert reopened.list_skills('bob', 'script') == []


def test_storyboard_uses_another_learned_script_and_keeps_approval_separate(service):
    first = learn(service, 'storyboard', 0)
    target = learn(service, 'script', 3)
    assert first['shots'][0]['description'] == '全景'
    proof = dict(source_id=first['id'], candidate_id=first['candidates'][0]['id'])
    check = service.begin_validation('alice', 'storyboard', 'first', **proof)
    assert service.advance()
    check = service.get_validation('alice', 'storyboard', check['id'])
    assert check['target_source_id'] == target['id']
    assert check['original']['shots'][0]['description'] == '细节'
    assert check['revision']['shots'][0]['description'] == '全景'
    service.review_validation('alice', 'storyboard', 'reject', check['id'], 'reject')
    assert service.list_skills('alice', 'storyboard') == []
    check2 = service.begin_validation('alice', 'storyboard', 'second', **proof)
    assert check2['id'] != check['id']
    assert service.advance()
    service.review_validation('alice', 'storyboard', 'approve', check2['id'], 'approve')
    skill, = service.list_skills('alice', 'storyboard')
    assert skill['skill_scope'] == 'video-storyboard-editing'
    assert service.list_skills('alice', 'script') == []


def test_duplicate_submission_active_claim_and_approval_are_atomic(service):
    with ThreadPoolExecutor(4) as pool:
        ids = set(pool.map(lambda i: service.submit_source('alice', 'script', f'retry-{i}', URLS[0])['id'], range(12)))
    assert len(ids) == 1
    assert service.advance()
    first = service.get_source('alice', 'script', ids.pop())
    learn(service, 'script', 3)
    start = dict(source_id=first['id'], candidate_id=first['candidates'][0]['id'])
    with ThreadPoolExecutor(4) as pool:
        ids = set(pool.map(lambda i: service.begin_validation('alice', 'script', f'val-{i}', **start)['id'], range(12)))
    assert len(ids) == 1
    validation_id = ids.pop()
    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(lambda _: service.advance(), range(4))).count(True) == 1
    assert service.engine.comparisons == [('script', '珊瑚')]
    with ThreadPoolExecutor(4) as pool:
        published = list(pool.map(lambda _: service.review_validation('alice', 'script', 'decision', validation_id,
                                                                      'approve')['skill_id'], range(12)))
    assert len(set(published)) == len(service.list_skills('alice', 'script')) == 1
    with pytest.raises(ServiceError, match='request_conflict'):
        service.review_validation('alice', 'script', 'decision', validation_id, 'reject')


@pytest.mark.parametrize('domain', ['script', 'storyboard'])
def test_source_catalogue_keeps_only_the_current_attempt_per_url(tmp_path, monkeypatch, domain):
    engine = Engine()
    service = NarrativeLearningService(tmp_path / 'learning.sqlite3', engine, clock=lambda: 100)
    url = URLS[0]
    equivalent_url = url.replace('www.bilibili.com', 'm.bilibili.com') + '&spm_id_from=sample'

    def fail(*args, **kwargs):
        raise ServiceError('narrative_source_transient_failure', 503)

    with monkeypatch.context() as failing_engine:
        failing_engine.setattr(engine, 'analyze', fail)
        first = service.submit_source('alice', domain, 'first', url)
        assert service.advance()
        second = service.submit_source('alice', domain, 'second', equivalent_url)
        assert service.advance()
    assert [(row['id'], row['state']) for row in service.list_sources('alice', domain)] == [
        (second['id'], 'failed'),
    ]

    retry = service.submit_source('alice', domain, 'retry', equivalent_url)
    assert [(row['id'], row['state']) for row in service.list_sources('alice', domain)] == [
        (retry['id'], 'queued'),
    ]

    analyze = engine.analyze

    def check_running(*args, **kwargs):
        current, = service.list_sources('alice', domain)
        assert (current['id'], current['state']) == (retry['id'], 'running')
        return analyze(*args, **kwargs)

    monkeypatch.setattr(engine, 'analyze', check_running)
    assert service.advance()
    assert service.submit_source('alice', domain, 'reuse', url)['id'] == retry['id']

    for request_id, previous in [('first', first), ('second', second)]:
        assert service.get_source('alice', domain, previous['id'])['state'] == 'failed'
        assert service.submit_source('alice', domain, request_id, url)['id'] == previous['id']

    other_domain = 'storyboard' if domain == 'script' else 'script'
    other_owner = service.submit_source('bob', domain, 'other-owner', url)
    other_library = service.submit_source('alice', other_domain, 'other-library', url)
    second_part = service.submit_source('alice', domain, 'other-part', url.replace('p=1', 'p=2'))
    assert [(row['id'], row['state']) for row in service.list_sources('alice', domain)] == [
        (second_part['id'], 'queued'),
        (retry['id'], 'completed'),
    ]
    assert [row['id'] for row in service.list_sources('bob', domain)] == [other_owner['id']]
    assert [row['id'] for row in service.list_sources('alice', other_domain)] == [other_library['id']]


def test_a_failed_script_references_only_its_owners_completed_storyboard(service, monkeypatch):
    analyze = service.engine.analyze

    def fail_script(owner, domain, url, **kwargs):
        if domain == 'script':
            raise ServiceError('bilibili_transcript_unavailable', 422)
        return analyze(owner, domain, url, **kwargs)

    monkeypatch.setattr(service.engine, 'analyze', fail_script)
    failed_script = learn(service, 'script', 0)
    learn(service, 'storyboard', 0, owner='bob')
    unlinked = service.list_sources('alice', 'script')[0]
    assert unlinked['title'] == URLS[0] and 'storyboard_source_id' not in unlinked

    pending = service.submit_source('alice', 'storyboard', 'partner', URLS[0])
    assert 'storyboard_source_id' not in service.get_source('alice', 'script', failed_script['id'])
    assert service.advance()

    for source in (service.list_sources('alice', 'script')[0],
                   service.get_source('alice', 'script', failed_script['id'])):
        assert source['state'] == 'failed'
        assert source['title'] == '山脉'
        assert source['storyboard_source_id'] == pending['id']

    completed = service.get_source('alice', 'storyboard', pending['id'])
    assert 'storyboard_source_id' not in completed


def test_expired_claim_cannot_promote_stale_worker_result(tmp_path):
    class SlowEngine(Engine):
        started = Event()
        release = Event()

        def analyze(self, *args, **kwargs):
            self.started.set()
            assert self.release.wait(10)
            return super().analyze(*args, **kwargs)

    now = [100]
    engine = SlowEngine()
    service = NarrativeLearningService(tmp_path / 'timed.sqlite3', engine, clock=lambda: now[0])
    row = service.submit_source('alice', 'script', 'request', URLS[0])
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(service.advance)
        assert engine.started.wait(5)
        now[0] += TASK_SECONDS + 1
        assert not service.advance()
        engine.release.set()
        assert task.result(timeout=5)
    expired = service.get_source('alice', 'script', row['id'])
    assert expired['state'] == 'failed' and expired['error'] == 'narrative_learning_timed_out'
    assert 'candidates' not in expired
    assert service.submit_source('alice', 'script', 'request', URLS[0])['id'] == row['id']
    assert service.submit_source('alice', 'script', 'retry-expired', URLS[0])['id'] != row['id']


def test_http_filters_identity_and_refuses_client_created_publication(service):
    app = FastAPI()

    def identity(owner: str = Header(alias='Test-Owner')):
        return owner

    @app.exception_handler(ServiceError)
    def error_handler(_request, exc):
        return JSONResponse({'error': exc.code}, status_code=exc.status)

    register_narrative_learning_routes(app, learning=service, identity=identity, mutation=identity)
    client = TestClient(app, headers={'Test-Owner': 'alice'})
    prefix = '/api/v1/learning-libraries/script'
    bad_url = client.post(prefix + '/sources', json={'request_id': 'src', 'url': 'https://example.com/movie.mp4'})
    assert bad_url.status_code == 422
    created = client.post(prefix + '/sources', json={'request_id': 'src', 'url': URLS[0]})
    assert created.status_code == 202
    assert service.advance()
    first = created.json()['id']
    read = client.get(prefix + '/sources/' + first)
    assert read.status_code == 200
    assert client.get(prefix.replace('/api/v1/', '/api/') + '/sources/' + first).json() == read.json()
    assert client.get(prefix + '/sources/' + first, headers={'Test-Owner': 'bob'}).status_code == 404
    candidate, = read.json()['candidates']
    validation = client.post(prefix + '/validations', json={'request_id': 'val', 'source_id': first,
                                                            'candidate_id': candidate['id']})
    route = f"{prefix}/validations/{validation.json()['id']}/review"
    assert client.post(route, json={'request_id': 'r', 'decision': 'approve', 'skill': {'fake': True}}).status_code == 422
    assert client.post(route, json={'request_id': 'r', 'decision': 'approve'}).status_code == 409
    assert client.get(prefix + '/skills').json() == {'skills': []}


def test_transcript_meaning_change_pauses_only_linked_retrieval_and_can_be_restored(service):
    first = learn(service, 'script', 0)
    learn(service, 'script', 3)
    check = service.begin_validation('alice', 'script', 'validate', first['id'], first['candidates'][0]['id'])
    assert service.advance()
    service.review_validation('alice', 'script', 'review', check['id'], 'approve')
    before, = service.search_skills('alice', 'script', '科普开场')
    source_id, skill_id = first['id'], before['id']
    assert first['transcript']['revision'] == 1
    typo = service.correct_transcript('alice', 'script', 'typo', source_id, 1, 'speech-1', '山脉。', impact='wording')
    assert typo['affected_skill_ids'] == [] and typo['transcript']['revision'] == 2
    unlinked = service.correct_transcript('alice', 'script', 'unlinked', source_id, 2, 'speech-2', '第二段补充事实')
    assert unlinked['affected_skill_ids'] == [] and service.search_skills('alice', 'script', '科普开场') == [before]
    changed = service.correct_transcript('alice', 'script', 'change', source_id, 3, 'speech-1', '开头已公布答案')
    assert changed['affected_skill_ids'] == [skill_id]
    assert changed['transcript']['revision'] == 4
    assert not service.search_skills('alice', 'script', '科普开场')
    paused, = service.list_skills('alice', 'script')
    assert paused['status'] == 'paused' and paused['pause']['previous_text'] == '山脉。'
    assert service.get_transcript('alice', 'script', source_id, revision=1)['segments'][0]['text'] == '山脉'
    assert service.correct_transcript('alice', 'script', 'change', source_id, 3, 'speech-1', '开头已公布答案') == changed
    with pytest.raises(ServiceError, match='revision_changed'):
        service.review_skill_evidence('alice', 'script', 'wrong', skill_id, 'restore', 2)
    still_paused = service.review_skill_evidence('alice', 'script', 'pause', skill_id, 'keep_paused', 4)
    assert still_paused['status'] == 'paused'
    restored = service.review_skill_evidence('alice', 'script', 'restore', skill_id, 'restore', 4, reason='依据已复核')
    assert restored['status'] == 'active'
    after, = service.search_skills('alice', 'script', '科普开场')
    assert after['previous_sha256'] == before['sha256']
    assert after['sha256'] == digest({key: value for key, value in after.items() if key != 'sha256'})


def test_calibrated_comment_disagreement_is_independent_from_publication(service):
    class CalibratedEngine(Engine):
        review_calibrated = True

        def validate_case(self, *args, **kwargs):
            result = super().validate_case(*args, **kwargs)
            result['review'] = dict(summary='审阅', score=83,
                                    items=[dict(location='speech-1', comment='提前揭晓', kind='tradeoff')])
            return result

    service.engine = CalibratedEngine()
    first = learn(service, 'script', 0)
    learn(service, 'script', 3)
    check = service.begin_validation('alice', 'script', 'validate', first['id'], first['candidates'][0]['id'])
    assert service.advance()
    ready = service.get_validation('alice', 'script', check['id'])
    review = ready['evaluation']
    assert 'score' not in review and len(review['items']) == 1
    item, = review['items']
    response = service.record_feedback('alice', 'script', 'feedback', check['id'], item['id'], reason='此处只是线索')
    assert service.record_feedback('alice', 'script', 'feedback', check['id'], item['id'], reason='此处只是线索') == response
    assert service.get_validation('alice', 'script', check['id'])['state'] == 'ready'
    assert not service.list_skills('alice', 'script')
    service.review_validation('alice', 'script', 'approve', check['id'], 'approve')
    assert service.get_validation('alice', 'script', check['id'])['feedback'] == [response]


def test_target_index_prioritizes_expression_and_links_evidence(tmp_path):
    class IndexEngine(Engine):
        def analyze(self, owner, domain, url, **kwargs):
            study = super().analyze(owner, domain, url, **kwargs)
            candidate = study['candidates'][0]
            if url == URLS[0]:
                candidate.update(title='固定比较版式之后再标差异', applicability='在共同参照下呈现差异',
                                 limitations='颜色编码需能被观众区分。')
            else:
                candidate.update(title='铁路延误的同屏介绍', applicability='铁路延误案例')
            return study

    service = NarrativeLearningService(tmp_path / 'target-index.db', IndexEngine(), publication_mode='automatic')
    first = learn(service, 'script', 0)
    second = learn(service, 'script', 2)
    match_id = first['candidates'][0]['published_skill_id']
    legacy_id = second['candidates'][0]['published_skill_id']
    before = service.list_skills('alice', 'script')
    app = FastAPI()

    def identity(owner: str = Header(alias='Test-Owner')):
        return owner

    @app.exception_handler(ServiceError)
    def error_handler(_request, exc):
        return JSONResponse({'error': exc.code}, status_code=exc.status)

    register_narrative_learning_routes(app, learning=service, identity=identity, mutation=identity)
    client = TestClient(app, headers={'Test-Owner': 'alice'})
    path = '/api/v1/learning-libraries/script/skills/targets'
    query = '铁路延误，用同屏对照呈现结果'
    response = client.get(path, params={'q': query})
    assert response.status_code == 200
    first_match, legacy_match = response.json()['matches']
    assert [first_match['id'], legacy_match['id']] == [match_id, legacy_id]
    assert first_match['version'] == next(row['sha256'] for row in before if row['id'] == match_id)
    assert first_match['href'] == f'/dev/scripts/?view=skills&id={match_id}'
    assert first_match['target_ids'] == ['common-reference-comparison']
    assert first_match['target_relations'] == [dict(target_id='common-reference-comparison', field='goal',
                                                    excerpt='固定比较版式之后再标差异')]
    assert first_match['evidence_summary'] == '原片转写区段共 1 条，包括2–6 秒。'
    assert '颜色编码需能被观众区分。' in first_match['limitation']
    assert '换题验证待完成。' in legacy_match['limitation']
    assert 'validation_href' not in first_match
    assert legacy_match['target_ids'] == []
    target = {'target': 'common-reference-comparison'}
    filtered, = client.get(path, params=target).json()['matches']
    assert filtered == first_match
    assert client.get(path, params={**target, 'q': '海底火山'}).json()['matches'] == []
    assert client.get(path, params={'target': 'surface-material'}).status_code == 422
    assert client.get(path, params={'q': '字' * 4001}).status_code == 422
    assert client.get(path, headers={'Test-Owner': 'bob'}).json()['matches'] == []
    assert service.list_skills('alice', 'script') == before

    service.correct_transcript('alice', 'script', 'alter-evidence', first['id'], 1, 'speech-1',
                               '改变原句含义', impact='meaning')
    assert client.get(path, params=target).json()['matches'] == []


def test_target_index_reports_approved_comparison_with_a_precise_link(tmp_path):
    library = NarrativeLearningService(tmp_path / 'reviewed-index.db', Engine())
    source = learn(library, 'script', 0)
    target = learn(library, 'script', 3)
    operation = library.begin_validation('alice', 'script', 'compare', source['id'], source['candidates'][0]['id'],
                                         target_source_id=target['id'])
    assert library.advance()
    approved = library.review_validation('alice', 'script', 'approve', operation['id'], 'approve')
    match, = library.skill_targets('alice', 'script')['matches']
    assert match['id'] == approved['skill_id']
    assert match['publication_mode'] == 'reviewed'
    assert match['validation_id'] == operation['id']
    assert match['validation_href'] == f"/dev/scripts/?view=validations&id={operation['id']}"
    assert '已获人工审核批准的换题对照记录' in match['evidence_summary']
