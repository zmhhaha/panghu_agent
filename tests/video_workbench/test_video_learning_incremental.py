from copy import deepcopy
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError
from agent_service.profiles import video_reference_learning as protocol
from video_workbench.video_learning_incremental import candidate_rows, merge_candidates, freeze_history, plan_incremental
from video_workbench.video_learning_service import VideoLearningService
from video_workbench.visual_sampling import VisualSamplingService
from test_native_sampling import receipt
from test_remote_reference_services import AnalysisRequestGateway, Remote, register
from test_video_learning_service import Gateway, finish, real_mp4, start, system, upload


OWNER = 'developer'


class IncrementalReviewer(AnalysisRequestGateway):
    requested = True

    def collect(self, job_id, input_sha256, document):
        policy = document['constraints'].get('reference_analysis_sampling', {})
        if policy.get('strategy') != protocol.INCREMENTAL_STRATEGY:
            return super().collect(job_id, input_sha256, document)
        frame = document['observation']['frames'][0]
        begin = min(int(frame['clip_time']), document['constraints']['duration_seconds'] - 2)
        return dict(schema=protocol.RESULT_SCHEMA, input_sha256=input_sha256, mode='analyze',
            source=None, review=None, transfer_task=None, method=None, evidence_scope='sampled_frames_only',
            analysis=dict(summary='A new technique', limitations=['Sampled only'], observed_scope='Still frames',
                candidate_segments=[dict(start_seconds=begin, end_seconds=begin + 2, title='Shape contrast',
                    learning_goal='Reveal a layer with a mask', difficulty='Edge quality',
                    learning_value=dict(aesthetic='Negative space', technical='Mask edges',
                        transfer='Map reveals', novelty='Different from tracking identities'),
                    evidence_frame_ids=[frame['frame_id']])]))

    def model_frame_receipt(self, job_id):
        document, files = self.uploads[-1]
        return receipt(document['observation']['frames'], files)


def run_analysis(service, value):
    for _ in range(10):
        value = service.advance(OWNER, value['id'])
        if value['state'] == 'completed':
            return value
        assert value['state'] not in {'failed', 'submission_unknown'}, value.get('error')
    pytest.fail('analysis did not finish')


def enqueue(service, ref, **options):
    return service.analyze_reference(OWNER, ref['id'], dict(request_id=uuid4().hex, **options))


def remote_service(tmp_path):
    remote, reviewer = Remote(), IncrementalReviewer()
    service = VideoLearningService(tmp_path / 'v', author_gateway=Gateway(), review_gateway=reviewer,
        renderer=object(), remote_media_adapter=remote)
    service.sampling_service = VisualSamplingService(tmp_path / 'sampling')
    ref, _ = register(service, picture=False)
    return service, remote, reviewer, ref


def test_remote_increment_uses_delivered_supplements_frozen_history_and_original_selection(tmp_path):
    service, remote, reviewer, ref = remote_service(tmp_path)
    reviewer.requested = False
    old = run_analysis(service, enqueue(service, ref))
    assert len(remote.reads) == 2 and len(old['observation_request_history']) == 1
    original = service.store.analysis(OWNER, old['id'])
    pending = enqueue(service, ref, mode='incremental')
    assert pending['incremental']['observed_points'] == 10
    assert pending['incremental']['previous_analyses'] == pending['incremental']['previous_candidates'] == 1
    assert not pending['incremental']['new_points'] and len(remote.reads) == 2
    # Another completed analysis cannot change an existing request's frozen history.
    run_analysis(service, enqueue(service, ref))
    repeated = service.analyze_reference(OWNER, ref['id'], dict(request_id=pending['request_id'], mode='incremental'))
    assert repeated == pending
    result = run_analysis(service, pending)
    catalogue = service.catalogue(OWNER, view='reference_entries', mode='analyses',
        reference_id=ref['id'], analysis_id=result['id'])
    assert catalogue['lookup']['analysis']['mode'] == 'incremental'
    assert next(a for a in catalogue['analyses'] if a['id'] == result['id'])['mode'] == 'incremental'
    assert result['incremental']['new_points'] == 8 and result['incremental']['focus_windows']
    assert not set(remote.reads[-1]['times']).intersection(remote.reads[0]['times'] + [21, 22])
    assert len(remote.reads) == 4 and remote.reads[-1]['deadline_at'] == pending['deadline_at']
    policy = reviewer.uploads[-1][0]['constraints']['reference_analysis_sampling']
    assert len(policy['new_frame_ids']) == policy['supplied_frame_count'] == 8
    assert policy['prior_candidates'][0]['title'] == old['candidate_segments'][0]['title']
    assert policy['previous_analysis_count'] == 1
    assert result['candidate_segments'][0]['learning_value']['technical'] == 'Mask edges'
    assert [r['analysis_id'] for r in result['merged_candidates']] == [result['id'], old['id']]
    assert service.store.analysis(OWNER, old['id']) == original
    assert not service.author.submissions and result['creation_started'] is False
    other, _ = register(service, picture=False)
    assert enqueue(service, other, mode='incremental')['incremental']['observed_points'] == 0
    with pytest.raises(ServiceError):
        service.get_analysis('other', ref['id'], result['id'])
    changed = deepcopy(original['frozen']['reference'])
    changed['source']['source_snapshot_sha256'] = '0' * 64
    assert freeze_history(service.store, OWNER, changed)['analysis_ids'] == []
    assert len(remote.reads) == 4


def test_unfinished_and_failed_analyses_do_not_count_and_no_new_pts_skips_model(tmp_path, monkeypatch):
    service, remote, reviewer, ref = remote_service(tmp_path)
    with pytest.raises(ServiceError, match='request_invalid'):
        enqueue(service, ref, mode='replace')
    service.stop_analysis(OWNER, ref['id'], enqueue(service, ref)['id'])
    failed = enqueue(service, ref)
    with monkeypatch.context() as patch:
        patch.setattr(reviewer, 'model_frame_receipt', lambda job: dict(images=[]))
        service.advance(OWNER, failed['id'])
        assert service.advance(OWNER, failed['id'])['state'] == 'failed'
    first = enqueue(service, ref, mode='incremental')
    assert first['incremental']['previous_analyses'] == 0
    done = run_analysis(service, first)
    num = len(reviewer.submissions)
    # Different requested times may decode to exactly the old presentation times.
    monkeypatch.setattr(service, '_remote_sample_reference', lambda *a, **k: deepcopy(done['observation']))
    skipped = run_analysis(service, enqueue(service, ref, mode='incremental'))
    assert skipped['stop_reason'] == 'no_new_frames' and skipped['incremental']['new_points'] == 0
    assert skipped['candidate_segments'] == [] and skipped['merged_candidates'] == done['merged_candidates']
    assert len(reviewer.submissions) == num
    assert enqueue(service, ref, mode='incremental')['incremental']['previous_analyses'] == 1


def test_uploaded_real_mp4_increment_has_new_measured_pts_and_retains_both_goals(system, real_mp4):
    service, _, _, renderer = system
    service.reviewer = IncrementalReviewer()
    service.sampling_service = VisualSamplingService(service.root / 'sampling')
    ref, _ = upload(service, real_mp4)
    old = run_analysis(service, enqueue(service, ref))
    new = run_analysis(service, enqueue(service, ref, mode='incremental'))
    assert new['incremental']['observed_points'] == 24 and new['incremental']['new_points'] > 0
    pts = {frame['actual_pts'] for frame in old['observation']['frames']}
    frames = service.reviewer.uploads[-1][0]['observation']['frames']
    assert not pts.intersection(frame['actual_pts'] for frame in frames)
    assert len(frames) == new['incremental']['new_points'] <= 24
    assert len(new['merged_candidates']) == 2 and not renderer.calls
    assert service.store.analysis(OWNER, new['id'])['sampling_delivery']


def test_only_reviewed_eligible_reproduction_lowers_priority(system, real_mp4):
    service, _, _, _ = system
    project, body = start(service, real_mp4)
    ref = dict(id=project['reference_ids'][0])
    before = enqueue(service, ref, mode='incremental')
    assert before['incremental']['learned_ranges'] == 0
    assert finish(service, project)['state'] == 'completed'
    assert service.get_analysis(OWNER, ref['id'], before['id']) == before
    after = enqueue(service, ref, mode='incremental')
    assert after['incremental']['learned_ranges'] == 1
    learned = service.store.analysis(OWNER, after['id'])['frozen']['incremental']['learned']
    assert len(learned) == 1 and learned[0]['goal'] == body['goal']


def test_merge_preserves_indices_for_distinct_methods_at_identical_times():
    one = dict(start_seconds=1, end_seconds=3, learning_goal='Edges')
    two = dict(one, learning_goal='Shading')
    rows = candidate_rows('new', [dict(one, learning_goal=' edges ')]) + candidate_rows('old', [one, two])
    assert [(r['analysis_id'], r['segment_index']) for r in merge_candidates(rows)] == [('new', 0), ('old', 1)]


def test_long_history_uses_bounded_adjacent_pairs_for_change(tmp_path, monkeypatch):
    service, remote, _, _ = remote_service(tmp_path)
    images = remote.observe(remote.source, times=[0, 15])['frames']
    reads = []

    def read(index):
        reads.append(index)
        return images[index % 2]['content']

    monkeypatch.setattr(service.store, 'read_blob', read)
    points = [dict(time=i, sha256=i) for i in range(300)]
    plan = plan_incremental(service, dict(incremental=dict(points=points, learned=[]),
        reference=dict(duration_seconds=300), sample_count=8))
    assert len(set(reads)) == 96 and len(plan['change_times']) == 3
    assert all(w['end_seconds'] - w['start_seconds'] == 1 for w in plan['focus_windows'])
    assert not set(range(300)).intersection(plan['times'])
