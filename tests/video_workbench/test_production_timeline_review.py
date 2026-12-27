"""Formal timeline batches retain their exact review evidence and stop custody."""
from copy import deepcopy
import hashlib
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles import video_animation_review as visual
from test_animation_observation import transport_receipt
from video_workbench.production_refinement_driver import ProductionRefinementDriver
from video_workbench.production_timeline_review import TimelineReview
from video_workbench import staged_draft_evidence
from video_workbench.staged_preview_evidence import _sealed


class ReviewFacade:
    def __init__(self):
        self.jobs = {}
        self.posted = []
        self.deadlines = []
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
            self.deadlines.append(deadline)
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
        result = dict(summary='Observed batch ' + str(self.posted.index(identity) + 1),
                      limitations=['Still frames.'], issues=[issue] if 'timeline-000023' in ids else [])
        if document.get('required_visual_checks'):
            result['visual_checks'] = [dict(id=check['id'], status='passed',
                frame_ids=['timeline-000023'], reason='The independent shot frame supports this beat.')
                for check in document['required_visual_checks']]
        return result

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


@pytest.mark.parametrize('verdict', ['passed', 'needs_revision'])
def test_timeline_review_supplements_pending_beats_from_current_draft_samples(setup_review, verdict, monkeypatch):
    review, facade, _ = setup_review
    original_collect = facade.collect
    def collect(identity, checksum, document):
        output = original_collect(identity, checksum, document)
        for check in output.get('visual_checks', ()):
            check.update(status=verdict, reason='Check the visible marker.')
        return output
    monkeypatch.setattr(facade, 'collect', collect)
    binding = _sealed(dict(candidate_version_id='plan-version', run_id='run', scene_id='shot-2',
        selected_engine='svg', selected_option_sha256='d' * 64, module_version_id='module-two',
        start_frame=22 * 24, end_frame=45 * 24, beats=[
            dict(beat_id='observed', shot_id='second-a', start_fraction=0, end_fraction=3 / 23,
                 cue_excerpt='The marker points right.'),
            dict(beat_id='unsampled', shot_id='second-b', start_fraction=22 / 23, end_fraction=1,
                 cue_excerpt='Stay with the marker.'),
        ]))
    review.context.update(snapshot_sha256='e' * 64, staged_draft_beats=dict(candidate_version_id='plan-version',
        scopes=[dict(binding=binding, pending=['observed', 'unsampled'], first_frame=23 * 24, end_frame=44 * 24)]))
    _, authorize = review.prepare()
    authorize()
    assert review.lookup()['state'] == 'running'
    for identity in facade.posted:
        facade.stop(identity)
    result = restart(review).lookup()
    assert result['state'] == 'completed' and result['stop_proven']
    evidence = result['output']['staged_draft_review']
    assert evidence['candidate_version_id'] == 'plan-version' and evidence['source']['version_id'] == 'render'
    if verdict == 'needs_revision':
        issue, = [row for row in result['output']['issues'] if row['issue_id'].startswith('beat-')]
        assert issue['kind'] == 'clarity' and issue['severity'] == 'major'
        assert issue['evidence']['source'] == review.context['source']
        assert issue['frame_ids'] == ['timeline-000023']
        assert dict(scene_id='shot-2', beat_id='observed') in evidence['outstanding']
        posted = list(facade.posted)
        assert restart(review).lookup() == result and facade.posted == posted
        return
    assert evidence['outstanding'] == [dict(scene_id='shot-2', beat_id='unsampled')]
    observed, = evidence['evidence']
    assert observed['module_version_id'] == 'module-two' and observed['selected_option_sha256'] == 'd' * 64
    assert observed['beat']['beat_status'] == 'passed'
    assert observed['beat']['evidence_frame_ids'] == ['timeline-000023']
    assert observed['receipt']['snapshot_sha256'] == 'e' * 64
    assert observed['receipt']['frames'][0]['absolute_seconds'] == 23
    scope, = review.context['staged_draft_beats']['scopes']
    checked = staged_draft_evidence.checked_draft_beats(evidence, scope, review.context['source'], 'e' * 64)
    assert list(checked) == ['observed']
    assert not staged_draft_evidence.checked_draft_beats(
        evidence, scope, dict(review.context['source'], version_id='revised-render'), 'e' * 64)
    assert not staged_draft_evidence.checked_draft_beats(
        evidence, dict(scope, first_frame=24 * 24), review.context['source'], 'e' * 64)
    source = review.context['source']
    targets = [dict(module_id='module-target')]
    module_ids = ['module-two']
    run = dict(id=source['run_id'], owner='owner', project_id='project', draft_render_id='original',
        film_sha256=review.context['film_sha256'], module_targets=targets, joint_plan_version_id='plan-version',
        staged_review=dict(beats={'shot-2': [
            dict(beat_id='observed', shot_id='second-a'),
        ]}))
    render = dict(status='completed', stop_proven=True, snapshot_sha256='e' * 64, result=dict(sha256=source['sha256']),
        request=dict(production_run_id=run['id'], film_sha256=run['film_sha256'], module_targets=targets,
            module_version_ids=module_ids))

    class Refinements:
        def delivery_observations(self, owner, project, requested):
            assert (owner, project, requested) == ('owner', 'project', source)
            return [(dict(review.context, module_version_ids=module_ids), evidence)]

    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE film_render_operations(id, owner, project_id, document)')
        db.execute('INSERT INTO film_render_operations VALUES(?,?,?,?)',
                   (source['version_id'], 'owner', 'project', json.dumps(render)))
        assert staged_draft_evidence.delivery_beat_status(db, run, source, Refinements())['eligible']
        render['request']['module_version_ids'] = ['other-version']
        db.execute('UPDATE film_render_operations SET document=?', (json.dumps(render),))
        assert not staged_draft_evidence.delivery_beat_status(db, run, source, Refinements())['eligible']


def test_freeze_draft_beats_checks_the_stopped_author_package_and_rendered_module(monkeypatch):
    film = dict(scenes=[dict(scene_id='scene', start_seconds=0, end_seconds=2)])
    targets = [dict(module_id='target')]
    choices = dict(options=[dict(engine='svg')])
    item = dict(scene_id='scene', module_sha256='a' * 64, module_package_sha256='b' * 64,
                module_version_id='module', module_engine='svg')
    beat = dict(beat_id='beat', shot_id='shot', start_fraction=0, end_fraction=1)
    run = dict(id='run', status='completed', draft_render_id='draft', film_sha256=digest(film),
        film=film, render_snapshot_sha256='c' * 64, module_targets=targets, items=[item],
        joint_plan_version_id='candidate', rendering_route=dict(scenes=[dict(scene_id='scene',
            choices=choices, choices_sha256=digest(choices))]),
        staged_review=dict(candidate_version_id='candidate', beats=dict(scene=[beat]),
            outstanding=[dict(scene_id='scene', beat_id='beat')]))
    context = dict(source=dict(run_id='run', version_id='draft'), owner='owner', project_id='project',
        snapshot_sha256='c' * 64, film_sha256=digest(film), film=film, module_version_ids=['module'],
        module_targets=targets, modules=[dict(package_sha256='b' * 64)])
    snapshot = dict(clock=dict(fps=24), sha256='c' * 64, module_sha256=dict(target='a' * 64),
                    runtime_fingerprint='runtime', trusted_host_sha256={}, image='image')
    monkeypatch.setattr(staged_draft_evidence, 'decode_film_execution_snapshot',
        lambda *args, **kwargs: {'project/manifest.json': json.dumps({'boundaries': []})})
    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE production_runs(id, owner, project_id, document)')
        db.execute('INSERT INTO production_runs VALUES(?,?,?,?)', ('run', 'owner', 'project', json.dumps(run)))
        frozen = staged_draft_evidence.freeze_draft_beats(db, context, snapshot)
        scope, = frozen['scopes']
        assert scope['binding']['module_sha256'] == item['module_sha256']
        assert scope['binding']['selected_option_sha256'] == digest(choices['options'][0])
        assert scope['pending'] == ['beat'] and scope['end_frame'] == 48
        revised = dict(context, source=dict(run_id='run', version_id='revised'),
            snapshot_sha256='d' * 64, module_version_ids=['revised-module'],
            modules=[dict(version_id='revised-module', module_engine='svg', module_sha256='e' * 64,
                          package_sha256='f' * 64)])
        revised_snapshot = dict(snapshot, sha256='d' * 64, module_sha256=dict(target='e' * 64))
        replacement, = staged_draft_evidence.freeze_draft_beats(db, revised, revised_snapshot)['scopes']
        assert replacement['binding']['module_version_id'] == 'revised-module'
        assert replacement['pending'] == ['beat'] and replacement['preview_beats'] == []
        snapshot['module_sha256']['target'] = 'd' * 64
        with pytest.raises(ServiceError, match='staged_draft_binding_invalid'):
            staged_draft_evidence.freeze_draft_beats(db, context, snapshot)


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


@pytest.fixture
def serial_review(setup_review, monkeypatch):
    review, facade, rows = setup_review
    clock = SimpleNamespace(now=1234567.)
    clock.time = lambda: clock.now
    monkeypatch.setattr('video_workbench.production_timeline_review.time', clock)
    review.context.update(timeline_batch_seconds=1200, review_deadline_at=clock.now + 600)
    checksum, authorize = review.prepare()
    review.state['children'][0].update(status='submitting', input_sha256=checksum)
    authorize()
    return review, facade, clock


def test_serial_admission_opens_one_window_at_a_time_and_preserves_evidence(serial_review):
    review, facade, clock = serial_review
    clock.now += 500
    plan, batches = review.inputs()
    assert review.batch_count() == len(batches) == 3
    for number, (identity, _, _) in enumerate(batches, 1):
        assert restart(review).lookup()['state'] == 'running'
        assert len(facade.posted) == number and facade.posted[-1] == identity
        assert facade.deadlines[-1] == clock.now + 1200
        assert len(list(review.root.glob('*.window'))) == number
        assert set(facade.observed + facade.mutating_reads) <= set(facade.posted[:-1])
        clock.now += 1100
        assert restart(review).lookup()['state'] == 'running'
        assert len(facade.posted) == number
        facade.stop(identity)
    result = restart(review).lookup()
    assert result['state'] == 'completed' and result['stop_proven']
    assert result['stop_proof_sha256'] == digest(dict(plan=plan,
        child_proofs=[digest(facade.jobs[identity]['stop_proof']) for identity in facade.posted]))
    assert len(result['output']['observation']['batch_observations']) == 3
    assert len(result['output']['observation']['observed_frame_ids']) == 50


@pytest.mark.parametrize('interrupt', ['before_registration', 'after_registration'])
def test_serial_restart_uses_the_same_window_and_identity(serial_review, interrupt):
    review, facade, clock = serial_review
    facade.interrupt = interrupt
    with pytest.raises(ServiceError, match='upstream_interrupted'):
        review.lookup()
    identity, = facade.posted
    deadline, = facade.deadlines
    clock.now += 700
    assert restart(review).lookup()['state'] == 'running'
    assert set(facade.deadlines) == {deadline} and set(facade.posted) == {identity}
    assert len(facade.posted) == (2 if interrupt == 'before_registration' else 1)


@pytest.mark.parametrize('outcome', ['cancelled', 'expired', 'failed'])
def test_serial_stop_halts_future_batches(serial_review, outcome):
    review, facade, clock = serial_review
    assert review.lookup()['state'] == 'running'
    identity, = facade.posted
    if outcome == 'cancelled':
        review.cancel()
    elif outcome == 'expired':
        clock.now += 1200
    if outcome != 'failed':
        assert not restart(review).lookup()['stop_proven']
        assert facade.cancelled == facade.observed == [identity] and not facade.mutating_reads
    facade.stop(identity, 'failed')
    result = restart(review).lookup()
    assert result['state'] == ('cancelled' if outcome == 'cancelled' else 'failed')
    assert result['stop_proven'] and facade.posted == [identity]
    assert len(list(review.root.glob('*.window'))) == 1


def test_serial_lost_registration_does_not_authorize_expired_replay(serial_review):
    review, facade, clock = serial_review
    facade.interrupt = 'before_registration'
    with pytest.raises(ServiceError, match='upstream_interrupted'):
        review.lookup()
    clock.now += 1201
    assert not restart(review).lookup()['stop_proven']
    assert facade.observed == facade.posted and not facade.mutating_reads


def test_serial_damaged_deadline_must_not_refresh(serial_review):
    review, facade, clock = serial_review
    review.lookup()
    identity, = facade.posted
    path = review.root / (identity + '.window')
    window = json.loads(path.read_bytes())
    window['deadline_at'] += 5
    path.write_bytes(canonical_bytes(window))
    with pytest.raises(ServiceError, match='identity_changed'):
        restart(review).lookup()
    assert facade.posted == [identity]


def test_serial_cancel_before_first_claim_submits_nothing(serial_review):
    review, facade, _ = serial_review
    review.cancel()
    assert restart(review).lookup()['state'] == 'cancelled'
    assert not facade.observed and not facade.posted and not facade.mutating_reads


def test_legacy_timeline_preserves_parallel_dispatch_and_original_deadline(setup_review):
    review, facade, _ = setup_review
    _, authorize = review.prepare()
    authorize()
    assert review.lookup()['state'] == 'running'
    assert len(facade.posted) == 3 and set(facade.deadlines) == {review.context['review_deadline_at']}
    assert not list(review.root.glob('*.window'))


def test_eleven_serial_batches_collect_all_225_frames_after_sampling_deadline(setup_review, monkeypatch):
    review, facade, rows = setup_review
    clock = SimpleNamespace(now=10000.)
    clock.time = lambda: clock.now
    monkeypatch.setattr('video_workbench.production_timeline_review.time', clock)
    review.context.update(timeline_batch_seconds=1200, review_deadline_at=clock.now + 600)
    review.context['film']['total_seconds'] = 225
    review.context['shot_objectives'][-1]['end_seconds'] = 225
    for index in range(len(rows), 225):
        rows.append(dict(frame_id=f'timeline-{index:06d}', timestamp_seconds=float(index), mime='image/jpeg',
                         raw=rows[0]['raw'] + bytes([index])))
    checksum, authorize = review.prepare()
    review.state['children'][0].update(status='submitting', input_sha256=checksum)
    authorize()
    assert review.batch_count() == 11
    for index in range(11):
        assert restart(review).lookup()['state'] == 'running'
        assert len(facade.posted) == index + 1
        assert facade.deadlines[-1] == clock.now + 1200
        clock.now += 220
        facade.stop(facade.posted[-1])
    assert clock.now > facade.deadlines[0] > review.context['review_deadline_at']
    receipt = restart(review).lookup()
    assert receipt['state'] == 'completed' and receipt['stop_proven']
    assert len(receipt['output']['observation']['observed_frame_ids']) == 225
    assert len(receipt['output']['observation']['batch_observations']) == len(set(facade.posted)) == 11


def test_serial_quarantined_batch_holds_custody_and_blocks_dispatch(serial_review):
    review, facade, clock = serial_review
    review.lookup()
    identity, = facade.posted
    facade.jobs[identity].update(state='quarantined', stop_proven=False)
    clock.now += 1500
    result = restart(review).lookup()
    assert result['state'] == 'running' and not result['stop_proven']
    assert facade.posted == [identity] and facade.observed == [identity]
    facade.stop(identity, 'quarantined')
    assert restart(review).lookup()['state'] == 'failed'
    assert facade.posted == [identity]
