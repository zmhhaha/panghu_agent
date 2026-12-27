"""Real clip decoding and durable learning orchestration, without model calls."""
import base64
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles import video_reference_learning as protocol
from video_workbench.video_learning_service import VideoLearningService
from video_workbench.video_learning_media import VideoLearningMedia
from test_picture_learning_service import Gateway as PictureGateway, source, request_transfer


def test_background_poll_bounds_history_and_preserves_priority(tmp_path, monkeypatch):
    service = VideoLearningService(tmp_path, author_gateway=None, review_gateway=None, renderer=None)
    store = service.store
    with store.db() as db:
        for table in ('experiments', 'analyses'):
            relation_id = 'project_id' if table == 'experiments' else 'reference_id'
            insert = f'INSERT INTO video_{table} (owner,id,document,{relation_id}) VALUES (?,?,?,?)'
            db.executemany(insert, [('developer', str(i), json.dumps(dict(state='completed')), 'parent')
                                    for i in range(500)])
            for identity, state in [('old', 'stopping'), ('new', 'queued'), ('ignored', 'failed')]:
                row_id = table + '-' + identity
                db.execute(insert, ('developer', row_id, json.dumps(dict(state=state)), 'parent'))

    open_db = store.db

    @contextmanager
    def bounded_read():
        with open_db() as db:
            # A full scan would exceed this SQLite instruction budget before the first match.
            db.set_progress_handler(lambda: 1, 500)
            yield db

    monkeypatch.setattr(store, 'db', bounded_read)
    for limit, expected in [(1, ['experiments-old']),
                            (3, ['experiments-old', 'experiments-new', 'analyses-new']),
                            (5, ['experiments-old', 'experiments-new', 'analyses-new', 'analyses-old'])]:
        assert service.pending(limit) == [dict(owner='developer', id=identity) for identity in expected]


def test_video_catalogue_groups_aliases_and_pages_existing_history(tmp_path):
    def open_service():
        return VideoLearningService(tmp_path, author_gateway=None, review_gateway=None, renderer=None)

    service = open_service()
    with service.store.db() as db:
        # Simulate the ledger written before browsing summaries were introduced.
        for name in ('video_catalog_runs', 'video_catalog_analyses'):
            for event in ('insert', 'update', 'delete'):
                db.execute(f'DROP TRIGGER {name}_{event}')
            db.execute(f'DROP TABLE {name}')
        for owner in ('developer', 'someone-else'):
            for number, file_name in enumerate(('Ｄｕｐ', 'alias', 'unrelated')):
                ref = dict(id=f'r{number}', file_name=file_name, mime_type='video/mp4',
                           sha256=('a' if number < 2 else 'b') * 64, width=10, height=20,
                           duration_seconds=1, has_audio=False, source_url='', created_at=number)
                db.execute('INSERT INTO video_references VALUES (?,?,?)', (owner, ref['id'], json.dumps(ref)))
            for i in range(4):
                analysis = dict(id=f'a{i}', reference_id=f'r{i % 2}', created_at=i, state='queued',
                                frozen={'goal': 'target' + str(i)}, request_id='receipt' + str(i))
                db.execute('INSERT INTO video_analyses VALUES (?,?,?,?)',
                           (owner, analysis['id'], analysis['reference_id'], json.dumps(analysis)))
            db.execute('INSERT INTO video_requests VALUES (?,?,?,?,?)',
                       (owner, 'reference-analysis:r1', 'receipt1', 'hash', 'a1'))
    service = open_service()
    page = service.catalogue('developer', q='dup', limit=1)
    assert page['pagination']['total'] == 1
    assert page['counts']['references'] == 2 and page['counts']['saved_references'] == 3
    assert page['references'][0]['analysis_count'] == 4 and page['analyses'] == []
    assert service.catalogue('developer', view='saved_references', limit=1)['pagination']['total'] == 3
    entries = service.catalogue('developer', view='reference_entries', mode='analyses', reference_id='r0',
                                offset=1, limit=2, request_id='receipt1')
    assert [r['id'] for r in entries['analyses']] == ['a2', 'a1']
    assert entries['lookup']['analysis']['id'] == 'a1'
    assert entries['counts']['analyses'] == entries['active_count'] == 4
    with service.store.db() as db:
        db.execute("""UPDATE video_analyses SET document=json_set(document,'$.state','completed')
                      WHERE owner='developer' AND id='a1'""")
        db.execute("DELETE FROM video_analyses WHERE owner='developer' AND id='a3'")
    changed = service.catalogue('developer', analysis_id='a1')
    assert changed['lookup']['analysis']['state'] == 'completed'
    assert changed['counts']['analyses'] == 3 and changed['active_count'] == 2
    assert service.catalogue('someone-else')['active_count'] == 4
    assert service.catalogue('unknown', request_id='receipt1')['lookup'] == {}


@pytest.fixture(scope='module')
def real_mp4(tmp_path_factory):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('actual FFmpeg/FFprobe required')
    path = tmp_path_factory.mktemp('real-media') / 'reference.mp4'
    result = subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
        'testsrc2=size=320x180:rate=24:duration=2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
        '-an', '-threads', '1', str(path)], capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    return path.read_bytes()


class Gateway(PictureGateway):
    review_score = 85

    def upload(self, document, files):
        protocol.validate_input(document)
        assert files[protocol.INPUT_NAME] == canonical_bytes(document)
        assert all(hashlib.sha256(files[row['file_name']]).hexdigest() == row['sha256']
            for row in document['observation']['frames'])
        self.uploads.append((deepcopy(document), deepcopy(files)))
        return []

    def collect(self, job_id, input_sha256, document):
        result = dict(schema=protocol.RESULT_SCHEMA, input_sha256=input_sha256,
            mode=document['mode'], source=None, review=None, transfer_task=None, method=None,
            evidence_scope='sampled_frames_only', sound_events=[])
        if document['mode'] == 'analyze':
            result['analysis'] = dict(summary='A sampled candidate for the visible sequence.',
                candidate_segments=[dict(start_seconds=0, end_seconds=2, title='Trajectory changes',
                    learning_goal='Learn how identities remain visible during motion.', difficulty='moderate',
                    evidence_frame_ids=[document['observation']['frames'][0]['frame_id']])],
                observed_scope='Only the supplied 24 measured samples.',
                limitations=['No continuous playback or audio listening.'])
        elif document['mode'] == 'create':
            result.update(source=source(), method=dict(technique='Individually timed trajectories',
                evidence_scope='sampled_frames_only', limitations=['Continuity not directly observed']))
        else:
            result['review'] = dict(score=self.review_score, summary='Compared measured reference and output frames.',
                issues=[], stop_recommended=True, motion='unverified', audio='unverified')
            if document['work_kind'] == 'reproduction' or document['mode'] == 'transfer_plan':
                result['transfer_task'] = dict(goal='Change object count and spatial organization.',
                    criteria=['Keep identities traceable through the new trajectories.'])
        protocol.validate_result(result, input_sha256, document)
        return result


class Renderer:
    def __init__(self, root, raw):
        self.root, self.raw, self.results, self.calls = root, raw, {}, []
        self.fail, self.lose_result = False, False
        root.mkdir()

    def capabilities(self):
        return dict(allowed_engines=['html-svg', 'canvas', 'three'], assets={})

    def render(self, operation_id, source_document, document, *, deadline_at=None):
        assert operation_id not in self.calls
        self.calls.append(operation_id)
        protocol.validate_input(document)
        if self.fail:
            result = dict(status='failed', technical_passed=False, stop_proven=True)
        else:
            directory = self.root / operation_id
            directory.mkdir()
            (directory / 'output.mp4').write_bytes(self.raw)
            (directory / 'receipt.json').write_text('{"fixture":true}', encoding='utf-8')
            result = dict(status='rendered', technical_passed=True, stop_proven=True,
                media_path=str(directory / 'output.mp4'), receipt_path=str(directory / 'receipt.json'),
                sha256=hashlib.sha256(self.raw).hexdigest(), width=320, height=180,
                duration_seconds=2, fps=24)
        self.results[operation_id] = result
        if self.lose_result:
            raise ServiceError('result_lost', 503)
        return deepcopy(result)

    def recover(self, operation_id):
        return deepcopy(self.results.get(operation_id))

    lookup = recover


@pytest.fixture
def system(tmp_path, real_mp4):
    author, reviewer = Gateway(), Gateway()
    renderer = Renderer(tmp_path / 'renders', real_mp4)
    service = VideoLearningService(tmp_path / 'videos', author_gateway=author,
        review_gateway=reviewer, renderer=renderer)
    return service, author, reviewer, renderer


def upload(service, raw, owner='developer', **overrides):
    body = dict(request_id=uuid4().hex, file_name='reference.mp4', mime_type='video/mp4',
        content_base64=base64.b64encode(raw).decode(), source_url='https://example.com/reference')
    body.update(overrides)
    return service.upload_reference(owner, body), body


def start(service, raw, **overrides):
    ref, _ = upload(service, raw)
    body = dict(request_id=uuid4().hex, title='Trajectory study', goal='Learn the visible motion sequence.',
        reference_ids=[ref['id']], width=320, height=180, start_seconds=0, end_seconds=2,
        learn_audio=True, use_wikiskill=False, max_rounds=1, max_seconds=900)
    body.update(overrides)
    return service.start('developer', body), body


def finish(service, project, limit=60):
    for _ in range(limit):
        project = service.get('developer', project['id'])
        if project['state'] in {'completed', 'cancelled', 'failed'}:
            return project
        service.advance('developer', project['latest_experiment_id'])
    raise AssertionError(project)


def test_real_decode_records_presentation_timestamps_aliases_and_original_bytes(system, real_mp4):
    service, author, reviewer, renderer = system
    project, body = start(service, real_mp4)
    frozen = service.inspect('developer', project['id'], project['latest_experiment_id'])['frozen']
    observed = frozen['reference_observation']
    motion = frozen['reference_motion']
    assert motion['status'] == 'measured' and motion['sample_count'] == 48
    assert motion['start_seconds'] == 0 and motion['duration_seconds'] == 2
    assert len(observed['frames']) == 8
    assert observed['coverage']['requested_samples'] == 8
    assert observed['coverage']['unique_presentation_frames'] == 8
    assert observed['coverage']['continuous_motion_verified'] is False
    assert all(row['actual_pts'] >= row['requested_time'] for row in observed['frames'])
    assert all(row['media_sha256'] == hashlib.sha256(real_mp4).hexdigest() for row in observed['frames'])
    assert frozen['audio_observation']['status'] == 'unverified'
    path, mime = service.reference_artifact('developer', project['reference_ids'][0])
    assert path.read_bytes() == real_mp4 and mime == 'video/mp4'
    assert author.submissions == reviewer.submissions == renderer.calls == []
    assert service.start('developer', body)['id'] == project['id']


def test_reproduction_and_transfer_preserve_mp4_source_and_actual_visual_inputs(system, real_mp4):
    service, author, reviewer, renderer = system
    project, _ = start(service, real_mp4)
    result = finish(service, project)
    assert result['state'] == 'completed', result
    assert len(result['candidates']) == 1
    assert result['experiments'][0]['transfer_status'] == 'awaiting_approval'
    result = finish(service, request_transfer(service, result))
    assert result['verification_scope'] == 'sampled_frames_only'
    assert len(result['candidates']) == 2
    assert [row['work_kind'] for row in result['candidates']] == ['reproduction', 'transfer']
    assert result['experiments'][-1]['transfer_status'] == 'reviewed'
    assert result['audio_verified'] is result['continuous_motion_verified'] is False
    assert result['adopted_candidate_id'] is None
    assert all(row['media_url'].startswith('/api/video-lab/') for row in result['candidates'])
    for candidate in result['candidates']:
        path, mime = service.artifact('developer', result['id'], candidate['artifacts']['media']['id'])
        assert mime == 'video/mp4' and path.read_bytes() == real_mp4
        assert candidate['source_sha256']
    author_docs = [row[0] for row in author.uploads]
    assert any(frame['purpose'] == 'reference' for frame in author_docs[0]['observation']['frames'])
    transfer = next(doc for doc in author_docs if doc['work_kind'] == 'transfer')
    assert transfer['base_source'] is None and transfer['observation']['frames'] == []
    assert transfer['knowledge_snapshot'] is None and transfer['learned_method'] is not None
    assert 'motion_guidance' not in transfer['constraints']
    review = reviewer.uploads[0][0]
    guidance = review['constraints']['motion_guidance']
    assert guidance['reference']['sample_count'] == guidance['output']['sample_count'] == 48
    assert guidance['output'] == result['candidates'][0]['motion_evidence']
    assert {row['purpose'] for row in review['observation']['frames']} == {'reference', 'output'}
    submissions = (len(author.submissions), len(reviewer.submissions), len(renderer.calls))
    row = service.catalogue('developer', view='projects')['projects'][0]
    assert row['preview_url'] and (row['start_seconds'], row['end_seconds']) == (0, 2)
    service.get('developer', project['id'])
    assert submissions == (len(author.submissions), len(reviewer.submissions), len(renderer.calls))


@pytest.mark.parametrize('engines', [['three'], ['canvas', 'three']])
def test_video_ink_assets_and_knowledge_follow_creation_engines(system, real_mp4, tmp_path, monkeypatch, engines):
    from video_workbench.ink_landscape_library import descriptor
    from test_ink_landscape_knowledge import _adapter, _delivered_files, _published

    service, author, _, renderer = system
    library, release = descriptor(), _published()
    caps = dict(renderer.capabilities(), assets=library['assets'], drawing_libraries={'ink-landscape': library})
    monkeypatch.setattr(renderer, 'capabilities', lambda: deepcopy(caps))
    service.library_adapter = _adapter(tmp_path, release, [])
    project, _ = start(service, real_mp4, use_wikiskill=True, capability_selection=dict(creation=engines))
    service.advance('developer', project['latest_experiment_id'])
    document = author.uploads[0][0]
    available = 'canvas' in engines
    assert ('drawing_libraries' in document['constraints']) is available
    assert ('drawing_library_api' in document['constraints']) is available
    assert bool(set(library['assets']).intersection(document['assets'])) is available
    assert bool(_delivered_files(document['knowledge_snapshot'], release['packages'][-1]['sha256'])) is available


@pytest.mark.parametrize('use_wikiskill', [False, True])
def test_video_transfer_keeps_runtime_api_without_original_goal_or_knowledge(
        system, real_mp4, tmp_path, monkeypatch, use_wikiskill):
    from video_workbench.ink_landscape_library import descriptor, runtime_guidance
    from test_ink_landscape_knowledge import _adapter, _published

    service, author, reviewer, renderer = system
    library = descriptor()
    capabilities = dict(renderer.capabilities(), assets=library['assets'],
        drawing_libraries={'ink-landscape': library})
    monkeypatch.setattr(renderer, 'capabilities', lambda: deepcopy(capabilities))
    knowledge_reads = []
    service.library_adapter = _adapter(tmp_path, _published(), knowledge_reads)
    original_goal = 'Learn the visible motion; this goal contains no library API documentation.'
    project, _ = start(service, real_mp4, goal=original_goal, use_wikiskill=use_wikiskill)
    completed = finish(service, project)
    completed = finish(service, request_transfer(service, completed))
    assert completed['state'] == 'completed'
    documents = [document for document, _ in author.uploads + reviewer.uploads]
    transfer = next(document for document, _ in author.uploads if document['work_kind'] == 'transfer')
    assert transfer['goal'] != original_goal and original_goal not in transfer['goal']
    assert transfer['base_source'] is None and transfer['observation']['frames'] == []
    for document in documents:
        assert document['constraints']['drawing_library_api'] == runtime_guidance()
        assert document['constraints']['drawing_libraries'] == {'ink-landscape': library}
        expected_knowledge = use_wikiskill and document['work_kind'] != 'transfer'
        assert document['knowledge_binding']['use_wikiskill'] is expected_knowledge
        assert (document['knowledge_snapshot'] is not None) is expected_knowledge
    assert bool(knowledge_reads) is use_wikiskill


@pytest.mark.parametrize('overrides', [dict(start_seconds=-1), dict(end_seconds=3),
    dict(end_seconds=.5), dict(end_seconds=1.1), dict(width=1920), dict(learn_audio='yes')])
def test_clip_and_runtime_bounds_fail_before_paid_tasks(system, real_mp4, overrides):
    service, author, reviewer, renderer = system
    with pytest.raises(ServiceError):
        start(service, real_mp4, **overrides)
    assert author.submissions == reviewer.submissions == renderer.calls == []


def test_explicit_range_required_and_url_alone_is_not_a_reference(system, real_mp4):
    service, author, reviewer, renderer = system
    ref, _ = upload(service, real_mp4)
    with pytest.raises(ServiceError, match='video_learning_explicit_clip_required'):
        service.start('developer', dict(request_id=uuid4().hex, title='No silent trimming', goal='Learn',
            reference_ids=[ref['id']], use_wikiskill=False))
    with pytest.raises(ServiceError):
        service.upload_reference('developer', dict(request_id=uuid4().hex,
            source_url='https://example.com/video.mp4'))
    assert not author.submissions


def test_owner_idempotency_and_failed_render_technical_retry(system, real_mp4):
    service, author, reviewer, renderer = system
    reference, body = upload(service, real_mp4)
    assert service.upload_reference('developer', body)['id'] == reference['id']
    with pytest.raises(ServiceError, match='idempotency_conflict'):
        service.upload_reference('developer', dict(body, source_url='https://example.com/different'))
    with pytest.raises(ServiceError) as err:
        service.reference_artifact('another-owner', reference['id'])
    assert err.value.status == 404
    project, _ = start(service, real_mp4)
    renderer.fail = True
    failed = finish(service, project)
    assert failed['state'] == 'failed'
    original_run = service.store.read('experiments', 'developer', failed['latest_experiment_id'])
    original_run = deepcopy(original_run)
    with pytest.raises(ServiceError):
        service.experiment('developer', project['id'], dict(request_id=uuid4().hex,
            mode='retry', feedback='cannot edit a technical retry'))
    renderer.fail = False
    retry = service.experiment('developer', project['id'], dict(request_id=uuid4().hex, mode='retry'))
    restored = next(row for row in retry['experiments'] if row['id'] == retry['latest_experiment_id'])
    assert restored['budget'] == original_run['budget'] == dict(max_rounds=1, max_seconds=900)
    assert restored['frozen_sha256'] == original_run['frozen_sha256']
    assert restored['candidates'][0]['source_sha256'] == original_run['candidates'][0]['source_sha256']
    assert service.store.read('experiments', 'developer', original_run['id']) == original_run
    finished = finish(service, retry)
    assert finished['state'] == 'completed'
    assert len([doc for doc, _ in author.uploads if doc['work_kind'] == 'reproduction']) == 1


def test_new_video_budget_defaults_are_one_hour_one_round_and_keep_explicit_short_budgets(system, real_mp4):
    from video_workbench.picture_learning_service import PictureLearningService

    service, author, reviewer, renderer = system
    reference, _ = upload(service, real_mp4)
    body = dict(request_id=uuid4().hex, title='Current video defaults', goal='Learn a visible technique.',
        reference_ids=[reference['id']], width=320, height=180, start_seconds=0, end_seconds=2,
        use_wikiskill=False)
    created = service.start('developer', body)
    run = created['experiments'][0]
    assert run['budget'] == dict(max_rounds=1, max_seconds=3600)
    assert run['deadline_at'] - run['created_at'] == 3600
    explicit = service.start('developer', dict(body, request_id=uuid4().hex, max_rounds=2, max_seconds=120))
    assert explicit['experiments'][0]['budget'] == dict(max_rounds=2, max_seconds=120)
    assert PictureLearningService._budget({}) == dict(max_rounds=3, max_seconds=900)
    assert not author.submissions and not reviewer.submissions and not renderer.calls


def test_video_continue_and_fresh_use_current_defaults_instead_of_legacy_budget(system, real_mp4):
    service, author, reviewer, renderer = system
    project, _ = start(service, real_mp4, max_rounds=3, max_seconds=900)
    completed = finish(service, project)
    assert completed['experiments'][0]['budget'] == dict(max_rounds=3, max_seconds=900)
    continued = service.experiment('developer', project['id'], dict(request_id=uuid4().hex,
        mode='continue', base_candidate_id=completed['best_candidate_id'], use_wikiskill=False))
    current = next(row for row in continued['experiments'] if row['id'] == continued['latest_experiment_id'])
    assert current['budget'] == dict(max_rounds=1, max_seconds=3600)
    assert current['deadline_at'] - current['created_at'] == 3600
    finish(service, continued)
    fresh = service.experiment('developer', project['id'], dict(request_id=uuid4().hex,
        mode='fresh', use_wikiskill=False))
    current = next(row for row in fresh['experiments'] if row['id'] == fresh['latest_experiment_id'])
    assert current['budget'] == dict(max_rounds=1, max_seconds=3600)
    assert fresh['experiments'][0]['budget'] == dict(max_rounds=3, max_seconds=900)


def test_unknown_submission_is_reconciled_without_second_author_call(system, real_mp4):
    service, author, reviewer, renderer = system
    project, _ = start(service, real_mp4)
    author.lose_submit = True
    service.advance('developer', project['latest_experiment_id'])
    assert service.get('developer', project['id'])['state'] == 'submission_unknown'
    assert len(author.submissions) == 1
    author.lose_submit = False
    finished = finish(service, project)
    assert finished['state'] == 'completed'
    assert len([doc for doc, _ in author.uploads if doc['work_kind'] == 'reproduction']) == 1


def test_stop_preserves_intent_and_source_only_cannot_be_adopted(system, real_mp4):
    service, author, reviewer, renderer = system
    project, _ = start(service, real_mp4)
    service.advance('developer', project['latest_experiment_id'])
    service.advance('developer', project['latest_experiment_id'])
    candidate = service.get('developer', project['id'])['candidates'][0]
    service.stop('developer', project['id'])
    stopped = finish(service, project)
    assert stopped['state'] == 'cancelled' and stopped['experiments'][0]['stop_proven']
    assert renderer.calls == []
    with pytest.raises(ServiceError):
        service.adopt('developer', project['id'], dict(candidate_id=candidate['id']))


def test_manual_capture_keeps_unverified_motion_audio_and_never_publishes(system, real_mp4):
    from agent_service.animation_wikiskill_contract import ADMITTED_VIDEO_METHOD_KIND, ADMITTED_VIDEO_WORK_KIND

    service, author, reviewer, renderer = system
    project, _ = start(service, real_mp4)
    finished = finish(service, project)
    calls = len(author.submissions) + len(reviewer.submissions)
    records = service.capture_wikiskill_records('developer')
    works = [row['content'] for row in records if row['kind'] == ADMITTED_VIDEO_WORK_KIND]
    assert len(works) == 1 and all(row['audio_verified'] is False for row in works)
    descriptions = [row['content'] for row in records if row['kind'] == ADMITTED_VIDEO_METHOD_KIND]
    assert len(descriptions) == len(works)
    admission = works[0]['wikiskill_admission']
    operation = service.store.read('operations', 'developer', finished['candidates'][0]['review_operation_id'])
    assert admission['score'] == admission['minimum_score'] == 85
    assert admission['review_operation_id'] == operation['id']
    assert admission['review_input_sha256'] == operation['input_sha256']
    assert admission['review_result_sha256'] == digest(operation['result'])
    assert descriptions[0]['wikiskill_admission'] == admission
    status = dict(status='eligible', score=85, minimum_score=85)
    assert finished['candidates'][0]['wikiskill_admission'] == status
    assert finished['experiments'][0]['candidates'][0]['wikiskill_admission'] == status
    from video_workbench.wikiskill_capture import iter_learning_records
    streamed = {row['record_id']: row for row in iter_learning_records(service.store, 'developer', 'video')}
    assert all(streamed[row['record_id']] == row for row in records if row['kind'] == ADMITTED_VIDEO_METHOD_KIND)
    assert all(row['continuous_motion_verified'] is False for row in works)
    assert calls == len(author.submissions) + len(reviewer.submissions)
    assert service.get('developer', project['id'])['published'] is False


def test_wikiskill_capture_excludes_subthreshold_works_without_changing_learning(system, real_mp4, tmp_path):
    service, _, reviewer, _ = system
    reviewer.review_score = 84.99
    project, _ = start(service, real_mp4)
    lower = finish(service, project)
    lower_work = lower['candidates'][0]
    reviewer.review_score = 95
    qualifying_project, _ = start(service, real_mp4, title='太阳照亮地球球面', goal='用球面阴阳区展示日光位置。')
    higher = finish(service, qualifying_project)
    higher_work = higher['candidates'][0]

    records = service.capture_wikiskill_records('developer')
    assert {row['record_id'] for row in records} == {
        'video-work:' + higher_work['id'], 'video-rendering-method:' + higher_work['id'],
    }
    assert lower_work['review']['score'] == 84.99
    assert lower_work['wikiskill_admission'] == dict(status='below_threshold', score=84.99, minimum_score=85)
    assert service.get('developer', lower['id']) == lower

    from test_animation_wikiskill import finish as finish_publication
    from test_wikiskill_incremental_publication import setup as setup_publication, start as start_publication

    low_record_id = 'video-work:' + lower_work['id']
    other = dict(record_id='picture-work:reference', kind='picture_work', content={'score': 65})
    historical = dict(record_id=low_record_id, kind='video_learning_work', content=lower_work)
    work, sources = setup_publication(tmp_path, [other, historical])
    store, gateway, _, _ = work
    assert finish_publication(work, start_publication(work))['state'] == 'published'
    old = store.active('publisher')

    sources[:] = [other, *records]
    pending = start_publication(work)
    assert pending['compilation_mode'] == 'incremental'
    plan = store.operation('publisher', pending['id'])['incremental_plan']
    assert {row['record_id'] for row in plan['removed']} == {low_record_id}
    assert plan['affected_package_ids'] == [row['skill_id'] for row in old['index']]

    original_collect = gateway.collect
    admitted_ids = {row['record_id'] for row in records}
    all_ids = admitted_ids | {other['record_id']}

    def collect(job_id, checksum, document):
        patch = original_collect(job_id, checksum, document)
        for item in patch['index']:
            item['source_record_ids'] = [other['record_id']]
        patch['exclusions'] = [dict(record_id=identity, reason='Generic fixture exclusion')
            for identity in sorted(admitted_ids)]
        return patch

    gateway.collect = collect
    assert finish_publication(work, pending)['state'] == 'published'
    active = store.active('publisher')
    assert active['sequence'] == old['sequence'] + 1
    assert {identity for row in active['index'] for identity in row['source_record_ids']} == all_ids
    catalogue, = (item for item in active['packages'] if item['skill_id'].startswith('video-learning-cases-'))
    assert '太阳照亮地球球面' in catalogue['files']['SKILL.md']
    assert higher_work['id'] in catalogue['files']['references/cases-01.md']
    assert lower_work['id'] not in catalogue['files']['references/cases-01.md']
    assert active['exclusions'] == []
    assert store.get_release('publisher', old['id']) == old

    from agent_service.animation_skills_contract import SkillCatalogTools, freeze_library_skill_catalog
    catalog = freeze_library_skill_catalog(active, recipient_owner='creator', consumer_id='fixture',
        task_sha256='0' * 64, allowed_engines=['canvas', 'three'])
    tools = SkillCatalogTools(catalog, {package['sha256']: package for package in active['packages']})
    found, = tools.search('太阳 球面 地球 天体')['skills']
    assert found['package_sha256'] == catalogue['sha256']
    root = tools.read(found['package_sha256'])['text']
    assert '[太阳照亮地球球面](references/cases-01.md)' in root
    assert higher_work['id'] in tools.read(found['package_sha256'], 'references/cases-01.md')['text']

    original = service.store.read('operations', 'developer', higher_work['review_operation_id'])
    changed = deepcopy(original)
    changed['result']['review']['score'] = 94
    service.store.put('operations', changed)
    assert service.capture_wikiskill_records('developer') == []
    assert service.get('developer', higher['id'])['candidates'][0]['wikiskill_admission']['status'] == 'invalid_review'

    changed = deepcopy(original)
    changed['input_sha256'] = '0' * 64
    service.store.put('operations', changed)
    assert service.capture_wikiskill_records('developer') == []


def test_cached_video_pairs_use_actual_timestamps_and_do_not_assume_audio(system, real_mp4):
    from video_workbench.video_learning_analysis import sampled_motion
    service, _, _, _ = system
    project, _ = start(service, real_mp4, learn_audio=False)
    frozen = service.inspect('developer', project['id'], project['latest_experiment_id'])['frozen']
    assert frozen['reference_motion']['audio_sync']['status'] == 'not_requested'
    frames = frozen['reference_observation']['frames']
    evidence = sampled_motion(service.store, list(reversed(frames)))
    assert evidence['status'] == 'sampled' and len(evidence['pairs']) == len(frames)-1
    assert evidence['pairs'][0]['start_seconds'] == frames[0]['actual_pts']
    assert evidence['audio_sync'] == {'status': 'unverified'}
    assert 'events' not in evidence


def test_analysis_is_durable_budgeted_idempotent_and_never_starts_creation(system, real_mp4):
    service, author, reviewer, renderer = system
    ref, _ = upload(service, real_mp4)
    body = dict(request_id=uuid4().hex, goal='Find a short visible effect worth learning.', max_seconds=600)
    analysis = service.analyze_reference('developer', ref['id'], body)
    assert analysis['state'] == 'queued' and analysis['creation_started'] is False
    assert analysis['max_seconds'] == 600
    assert service.store.analysis('developer', analysis['id'])['frozen']['sample_count'] == 24
    assert service.analyze_reference('developer', ref['id'], body)['id'] == analysis['id']
    assert not author.submissions and not reviewer.submissions and not renderer.calls
    before = service.catalogue('developer')
    assert not before['projects']
    assert not {'original_frame_url', 'description', 'description_source'}.intersection(before['references'][0])
    assert service.pending() == [dict(owner='developer', id=analysis['id'])]
    service.advance('developer', analysis['id'])
    result = service.advance('developer', analysis['id'])
    assert result['state'] == 'completed', result
    assert result['candidates'][0]['title'] == 'Trajectory changes'
    assert result['motion_evidence']['status'] == 'measured'
    assert result['motion_evidence']['audio_sync']['status'] == 'not_requested'
    assert reviewer.uploads[0][0]['constraints']['motion_guidance']['reference'] == result['motion_evidence']
    assert result['observation']['coverage']['unique_presentation_frames'] <= 24
    assert 'reference_analysis_sampling' not in reviewer.uploads[0][0]['constraints']
    assert result['continuous_motion_verified'] is result['audio_verified'] is False
    assert len(reviewer.submissions) == 1 and not author.submissions and not renderer.calls
    catalogue = service.catalogue('developer')
    assert not catalogue['projects'] and not catalogue['analyses']
    entries = service.catalogue('developer', view='reference_entries', reference_id=ref['id'], mode='analyses')
    assert entries['analyses'][0]['id'] == analysis['id']
    card = catalogue['references'][0]
    frame_sha = result['observation']['frames'][0]['sha256']
    assert card['id'] == ref['id']
    assert card['original_frame_url'] == f"{service.prefix}/references/{ref['id']}/analyses/{analysis['id']}/frames/{frame_sha}"
    assert card['description'] == result['result']['analysis']['summary']
    assert card['description_source'] == 'analysis'
    frame_path, mime = service.analysis_reference_artifact('developer', ref['id'], analysis['id'], frame_sha)
    assert mime == 'image/jpeg' and hashlib.sha256(frame_path.read_bytes()).hexdigest() == frame_sha
    assert not service.catalogue('other-owner')['references']
    with pytest.raises(ServiceError) as error:
        service.analysis_reference_artifact('other-owner', ref['id'], analysis['id'], frame_sha)
    assert error.value.status == 404
    service.get_analysis('developer', ref['id'], analysis['id'])
    assert len(reviewer.submissions) == 1
    with pytest.raises(ServiceError) as error:
        service.get_analysis('other-owner', ref['id'], analysis['id'])
    assert error.value.status == 404


def test_video_reference_analysis_defaults_to_an_hour_and_accepts_explicit_shorter_budget(system, real_mp4):
    service, author, reviewer, renderer = system
    reference, _ = upload(service, real_mp4)
    default = service.analyze_reference('developer', reference['id'], dict(request_id=uuid4().hex))
    assert default['max_seconds'] == 3600
    assert default['deadline_at'] - default['created_at'] == 3600
    for seconds in (60, 600, 1800, 3600):
        body = dict(request_id=uuid4().hex, max_seconds=seconds)
        result = service.analyze_reference('developer', reference['id'], body)
        assert result['max_seconds'] == seconds
        assert service.analyze_reference('developer', reference['id'], body)['id'] == result['id']
    for invalid in (59, 3601, True):
        with pytest.raises(ServiceError, match='video_learning_analysis_budget_invalid'):
            service.analyze_reference('developer', reference['id'], dict(request_id=uuid4().hex,
                max_seconds=invalid))
    assert not service.catalogue('developer')['projects']
    assert not author.submissions and not reviewer.submissions and not renderer.calls


def test_analysis_unknown_submit_reconciles_original_and_stop_waits_for_proof(system, real_mp4):
    service, author, reviewer, renderer = system
    ref, _ = upload(service, real_mp4)
    analysis = service.analyze_reference('developer', ref['id'], dict(request_id=uuid4().hex))
    reviewer.lose_submit = True
    service.advance('developer', analysis['id'])
    assert service.get_analysis('developer', ref['id'], analysis['id'])['state'] == 'submission_unknown'
    reviewer.lose_submit = False
    result = service.advance('developer', analysis['id'])
    assert result['state'] == 'completed' and len(reviewer.submissions) == 1
    second = service.analyze_reference('developer', ref['id'], dict(request_id=uuid4().hex))
    reviewer.active = True
    service.advance('developer', second['id'])
    stopping = service.stop_analysis('developer', ref['id'], second['id'])
    assert stopping['stop_proven'] is False
    service.advance('developer', second['id'])
    stopped = service.advance('developer', second['id'])
    assert stopped['state'] == 'cancelled' and stopped['stop_proven'] is True
    assert not author.submissions and not renderer.calls


def test_continue_compares_three_real_frame_sequences_while_fresh_excludes_old_source(system, real_mp4):
    service, author, reviewer, renderer = system
    project, _ = start(service, real_mp4)
    finished = finish(service, project)
    selected = finished['best_candidate_id']
    continued = service.experiment('developer', project['id'], dict(request_id=uuid4().hex,
        mode='continue', base_candidate_id=selected, feedback='Improve the approach phase.',
        use_wikiskill=False))
    finish(service, continued)
    doc = next(document for document, _ in reversed(reviewer.uploads)
        if document['work_kind'] == 'reproduction')
    assert len(doc['observation']['frames']) == 24
    assert {frame['purpose'] for frame in doc['observation']['frames']} == {'reference', 'output', 'baseline'}
    author_doc = next(document for document, _ in reversed(author.uploads)
        if document['work_kind'] == 'reproduction')
    assert author_doc['base_source'] is not None
    assert any(frame['purpose'] == 'baseline' for frame in author_doc['observation']['frames'])
    fresh = service.experiment('developer', project['id'], dict(request_id=uuid4().hex,
        mode='fresh', feedback='Try a new visual mechanism.', use_wikiskill=False))
    service.advance('developer', fresh['latest_experiment_id'])
    fresh_doc = author.uploads[-1][0]
    assert fresh_doc['base_source'] is None and fresh_doc['learned_method'] is None
    assert {frame['purpose'] for frame in fresh_doc['observation']['frames']} == {'reference'}


def test_selected_analysis_identity_and_exact_segment_are_frozen_in_project(system, real_mp4):
    service, author, reviewer, renderer = system
    ref, _ = upload(service, real_mp4)
    analysis = service.analyze_reference('developer', ref['id'], dict(request_id=uuid4().hex))
    service.advance('developer', analysis['id'])
    service.advance('developer', analysis['id'])
    body = dict(request_id=uuid4().hex, title='Selected segment', goal='Learn a selected effect.',
        reference_ids=[ref['id']], width=320, height=180, start_seconds=0, end_seconds=2,
        analysis_id=analysis['id'], segment_index=0, use_wikiskill=False)
    project = service.start('developer', body)
    selection = project['experiments'][0]['frozen']['analysis_selection']
    assert selection['analysis_id'] == analysis['id'] and selection['segment_index'] == 0
    assert selection['candidate']['title'] == 'Trajectory changes'
    with pytest.raises(ServiceError, match='selection_range_changed'):
        service.start('developer', dict(body, request_id=uuid4().hex, start_seconds=.5, end_seconds=1.5))
