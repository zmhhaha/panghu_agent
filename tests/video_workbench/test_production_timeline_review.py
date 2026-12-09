"""Formal timeline batches retain their exact review evidence and stop custody."""
from copy import deepcopy
import hashlib
import time
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles import video_animation_review as visual
from test_animation_observation import transport_receipt
from video_workbench.production_refinement_driver import ProductionRefinementDriver
from video_workbench.production_timeline_review import TimelineReview


class ReviewFacade:
    def __init__(self):
        self.jobs = {}
        self.posted = []
        self.cancelled = []
        self.observed = []
        self.mutating_reads = []
        self.payloads = {}
        self.interrupt = None

    def _get(self, identity):
        if identity not in self.jobs:
            raise ServiceError('film_review_not_found', 404)
        return deepcopy(self.jobs[identity])

    def lookup(self, identity):
        self.mutating_reads.append(identity)
        return self._get(identity)

    def status(self, identity):
        self.observed.append(identity)
        return self._get(identity)

    def upload(self, document, files):
        assert files[visual.REVIEW_INPUT_NAME] == canonical_bytes(document)
        return files

    def prepare_submission(self, identity, document, deadline, references, **options):
        def submit():
            self.posted.append(identity)
            self.payloads[identity] = (document, references, options)
            if self.interrupt == 'before_registration':
                self.interrupt = None
                raise ServiceError('upstream_interrupted', 503)
            self.jobs.setdefault(identity, dict(job_id=identity, state='running', stop_proven=False))
            if self.interrupt == 'after_registration':
                self.interrupt = None
                raise ServiceError('upstream_interrupted', 503)
            return self.jobs[identity]
        return submit

    def cancel_operation(self, identity):
        self.cancelled.append(identity)

    def stop(self, identity, status='completed'):
        self.jobs[identity] = dict(job_id=identity, state=status, stop_proven=True,
                                   stop_proof=dict(job_id=identity, stopped=True))

    def collect(self, identity, checksum, document):
        assert checksum == digest(document) and document == self.payloads[identity][0]
        issue = dict(issue_id='readable-marker', kind='clarity', severity='minor', start_seconds=23., end_seconds=23.,
            problem='Marker is hard to read.', change_target='Raise marker contrast.',
            frame_ids=['timeline-000023'])
        ids = {frame['frame_id'] for frame in document['observation']['frames']}
        return dict(summary='Observed batch ' + str(self.posted.index(identity) + 1),
                    limitations=['Still frames.'], issues=[issue] if 'timeline-000023' in ids else [])

    def model_frame_receipt(self, identity):
        document, files, _ = self.payloads[identity]
        receipt = transport_receipt(document)
        for image, frame in zip(receipt['images'], document['observation']['frames'], strict=True):
            image['byte_length'] = len(files[frame['file_name']])
        return receipt


@pytest.fixture
def setup_review(tmp_path):
    facade = ReviewFacade()
    row_count, duration = 50, 51
    rows = [
        dict(frame_id=f'timeline-{index:06d}', timestamp_seconds=float(index), mime='image/jpeg',
             raw=b'\xff\xd8\xff' + bytes([index]))
        for index in range(row_count)
    ]
    objectives = [
        dict(scene_id=f'shot-{index}', start_seconds=start, end_seconds=end,
             communication_objective=dict(understanding='Understand the marked direction.',
                 narration_excerpt='Follow the mark.', visual_relation='The marker points right.'))
        for index, (start, end) in enumerate([(0, 22), (22, 45), (45, duration)], 1)
    ]
    context = dict(owner='owner', project_id='project',
        source=dict(run_id='run', version_id='render', sha256='a' * 64), film_sha256='b' * 64,
        film=dict(total_seconds=duration, joint_plan_version_id='plan-version', scenes=[]),
        shot_objectives=objectives, review_viewport=dict(width=1280, height=720, fps=24),
        evaluation_skill_binding=dict(skill_id='production-review'),
        review_deadline_at=time.time() + 120)
    state = dict(id='test-parent', children=[dict(stage='review', key='timeline-parent', status='reserved')])
    driver = SimpleNamespace(_reviewer=lambda _: facade, _clip_id=lambda _: state['id'],
        _review_directory=lambda _: tmp_path / state['id'] / 'review',
        _timeline_samples=lambda *args: (dict(manifest_sha256='c' * 64), rows),
        _timeline_goal=lambda _: 'Frozen film goal.',
        _associate_findings=ProductionRefinementDriver._associate_findings)
    return TimelineReview(driver, 'timeline-parent', context, state), facade, rows


def restart(review):
    return TimelineReview(review.driver, review.key, review.context, review.state)


def test_timeline_batch_inputs_bind_source_objectives_and_shared_cut_evidence(setup_review):
    review, facade, rows = setup_review
    plan, batches = review.inputs()
    assert [len(document['observation']['frames']) for _, document, _ in batches] == [24, 24, 6]
    assert len({identity for identity, _, _ in batches}) == 3
    assert [item['input_sha256'] for item in plan['batches']] == [digest(doc) for _, doc, _ in batches]
    covered = set()
    previous = []
    for _, document, files in batches:
        assert document['media']['sha256'] == review.context['source']['sha256']
        assert document['source_sha256'] == review.context['film_sha256']
        assert document['goal'].endswith('Frozen film goal.')
        assert document['prompt_revision'] == 'formal-timeline-r1'
        assert document['clip_id'] == review.state['id']
        assert document['observation']['audio_available'] is False
        frames = document['observation']['frames']
        window, = document['observation']['windows']
        assert window == dict(start_seconds=frames[0]['time_seconds'], end_seconds=frames[-1]['time_seconds'])
        ids = [frame['frame_id'] for frame in frames]
        if previous:
            assert ids[:2] == previous[-2:]
        covered.update(ids)
        previous = ids
        for frame in frames:
            assert hashlib.sha256(files[frame['file_name']]).hexdigest() == frame['sha256']
        assert files[visual.REVIEW_INPUT_NAME] == canonical_bytes(document)
    assert covered == {row['frame_id'] for row in rows}
    assert [s['scene_id'] for s in batches[0][1]['shot_objectives']['shots']] == ['shot-1', 'shot-2']
    assert [s['scene_id'] for s in batches[-1][1]['shot_objectives']['shots']] == ['shot-2', 'shot-3']
    assert restart(review).inputs() == (plan, batches)
    assert facade.posted == []


def test_timeline_resume_after_lost_acknowledgement_and_merge_terminal_evidence(setup_review):
    review, facade, rows = setup_review
    checksum, authorize = review.prepare()
    review.state['children'][0].update(status='submitting', input_sha256=checksum)
    authorize()
    facade.interrupt = 'after_registration'
    with pytest.raises(ServiceError, match='upstream_interrupted'):
        review.lookup()
    first_identity, = facade.posted
    resumed = restart(review)
    assert resumed.lookup()['state'] == 'running'
    while len(facade.posted) < 3:
        for identity in facade.posted:
            facade.stop(identity)
        assert resumed.lookup()['state'] == 'running'
    assert len(set(facade.posted)) == 3 and facade.posted.count(first_identity) == 1
    for identity in facade.posted:
        facade.stop(identity)
    receipt = resumed.lookup()
    assert receipt['stop_proven'] is True and receipt['state'] == 'completed'
    assert len(receipt['stop_proof_sha256']) == 64
    output = receipt['output']
    assert output['audio_reviewed'] is output['continuous_playback_reviewed'] is False
    assert len(output['observation']['batch_observations']) == 3
    assert set(output['observation']['observed_frame_ids']) == {row['frame_id'] for row in rows}
    issue, = output['issues']
    assert issue['evidence']['source'] == review.context['source']
    assert issue['shot_evidence']['shots'] == [dict(scene_id='shot-2', frame_ids=['timeline-000023'])]
    assert 'Observed batch 1' in output['summary'] and 'Observed batch 3' in output['summary']


def test_timeline_recovers_parent_claim_before_authorization_file_write(setup_review):
    review, facade, _ = setup_review
    checksum, _authorize = review.prepare()
    review.state['children'][0].update(status='submitting', input_sha256=checksum)
    assert not (review.root / 'authorized').exists()
    assert restart(review).lookup()['state'] == 'running'
    assert facade.posted and len(facade.posted) == len(set(facade.posted))
    assert (review.root / 'authorized').exists()


def test_timeline_cancel_before_plan_is_a_read_only_local_intent(setup_review):
    review, facade, _ = setup_review
    review.cancel()
    assert (review.root / 'cancelled').is_file()
    assert facade.posted == facade.cancelled == facade.mutating_reads == []


def test_timeline_cancel_waits_for_unknown_remote_attempt_even_after_404(setup_review):
    review, facade, _ = setup_review
    _, authorize = review.prepare()
    authorize()
    facade.interrupt = 'before_registration'
    with pytest.raises(ServiceError, match='upstream_interrupted'):
        review.lookup()
    identity, = facade.posted
    review.cancel()
    facade.mutating_reads.clear()
    receipt = restart(review).lookup()
    assert receipt['state'] == 'cancelling'
    assert receipt['stop_proven'] is False and receipt['stop_proof_sha256'] is None
    assert facade.posted == [identity] and not facade.mutating_reads and facade.observed
    facade.jobs[identity] = dict(job_id=identity, state='running', stop_proven=False)
    assert restart(review).lookup()['stop_proven'] is False
    assert facade.cancelled == [identity]
    facade.stop(identity, status='cancelled')
    receipt = restart(review).lookup()
    assert receipt['state'] == 'cancelled' and receipt['stop_proven'] is True
    assert facade.posted == [identity]


def test_timeline_terminal_child_requires_stop_proof(setup_review):
    review, facade, _ = setup_review
    checksum, authorize = review.prepare()
    review.state['children'][0].update(status='submitting', input_sha256=checksum)
    authorize()
    review.lookup()
    review.cancel()
    for identity in facade.posted:
        facade.stop(identity, status='cancelled')
    facade.jobs[facade.posted[0]].pop('stop_proof')
    with pytest.raises(ServiceError, match='production_timeline_review_stop_unverified'):
        restart(review).lookup()
