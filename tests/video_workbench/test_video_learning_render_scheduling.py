"""Video learning queues original renders while the coordinator advances other jobs."""
from copy import deepcopy
import json
from threading import Event
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.animation_creation_http import CreationHTTPServer
from video_workbench.video_learning_service import VideoLearningService

from test_video_learning_service import real_mp4, start, system


OWNER = 'developer'


def queue_render(service, project):
    identity = project['latest_experiment_id']
    for _ in range(5):
        service.advance(OWNER, identity)
        pending = service.pending_renders()
        if pending:
            return pending[0]['id']
    raise AssertionError('render did not queue')


def bound_renderer(renderer, monkeypatch):
    render = renderer.render

    def invoke(operation_id, source, document, **kwargs):
        result = render(operation_id, source, document, **kwargs)
        result.update(operation_id=operation_id, input_sha256=digest(document))
        renderer.results[operation_id] = deepcopy(result)
        return result

    monkeypatch.setattr(renderer, 'render', invoke)


def wait_for(predicate, timeout=8):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        value = predicate()
        if value:
            return value
        time.sleep(.02)
    raise AssertionError('timed out waiting for progress')


def test_background_render_does_not_block_analysis_or_stop(system, real_mp4, monkeypatch):
    service, _, reviewer, renderer = system
    project, _ = start(service, real_mp4)
    entered, released = Event(), Event()
    timeline = {}
    bound_renderer(renderer, monkeypatch)
    render = renderer.render

    def slow(operation_id, source, document, **kwargs):
        timeline['render_started'] = time.monotonic()
        entered.set()
        assert released.wait(15)
        result = render(operation_id, source, document, **kwargs)
        timeline['render_finished'] = time.monotonic()
        return result

    monkeypatch.setattr(renderer, 'render', slow)
    idle = SimpleNamespace(pending=lambda **_: [], advance=lambda *_: None)
    server = CreationHTTPServer(idle, 'fixture-token-'+'x'*32, video_learning_service=service)
    try:
        assert entered.wait(8)
        ref = project['reference_ids'][0]
        analysis = service.analyze_reference(OWNER, ref, dict(request_id=uuid4().hex))
        wait_for(lambda: service.get_analysis(OWNER, ref, analysis['id'])['state'] == 'completed')
        timeline['analysis_finished'] = time.monotonic()
        assert len(reviewer.submissions) == 1
        stopping = service.stop(OWNER, project['id'])
        assert stopping['state'] == 'stopping'
        assert not stopping['experiments'][0]['stop_proven']
        released.set()

        def cancelled():
            result = service.get(OWNER, project['id'])
            return result if result['state'] == 'cancelled' else None

        final = wait_for(cancelled)
        assert final['experiments'][0]['stop_proven']
        assert final['candidates'][0]['render_operation_id'] == renderer.calls[0]
        assert final['candidates'][0]['media_sha256']
        assert len(reviewer.submissions) == 1
        assert timeline['render_started'] < timeline['analysis_finished'] < timeline['render_finished']
        offset = timeline['render_started']
        print('Timeline seconds since render began', {key: round(value - offset, 3)
                                                        for key, value in timeline.items()})
    finally:
        released.set()
        server.server_close()
    assert not server.video_render_pump.thread.is_alive()


@pytest.mark.parametrize('lose_response', [False, True])
def test_original_queue_and_result_survive_service_reopen(system, real_mp4, monkeypatch, lose_response):
    service, author, reviewer, renderer = system
    project, _ = start(service, real_mp4)
    bound_renderer(renderer, monkeypatch)
    render = renderer.render

    def maybe_lost(operation_id, source, document, **kwargs):
        result = render(operation_id, source, document, **kwargs)
        (renderer.root / (operation_id + '.json')).write_text(json.dumps(result), encoding='utf-8')
        if lose_response:
            raise ServiceError('fixture_render_response_lost', 503)
        return result

    def recover(operation_id):
        path = renderer.root / (operation_id + '.json')
        return json.loads(path.read_text(encoding='utf-8')) if path.exists() else None

    monkeypatch.setattr(renderer, 'render', maybe_lost)
    monkeypatch.setattr(renderer, 'recover', recover)
    service.background_render = True
    identity = project['latest_experiment_id']
    operation_id = queue_render(service, project)
    original = service.store.read('operations', OWNER, operation_id)

    def reopen():
        reopened = VideoLearningService(service.root, author_gateway=author, review_gateway=reviewer, renderer=renderer)
        reopened.background_render = True
        return reopened

    restarted = reopen()
    assert restarted.pending_renders() == [dict(owner=OWNER, id=operation_id)]
    restarted.execute_queued_render(OWNER, operation_id)
    renderer.results.clear()
    restarted = reopen()
    assert restarted.pending_renders() == []
    restarted.execute_queued_render(OWNER, operation_id)
    restarted.advance(OWNER, identity)
    state = restarted.get(OWNER, project['id'])
    assert state['stage'] == 'review'
    assert state['candidates'][0]['render_operation_id'] == operation_id
    final = restarted.store.read('operations', OWNER, operation_id)
    assert final['input_sha256'] == original['input_sha256']
    assert final['render_dispatch']['binding'] == original['render_dispatch']['binding']
    assert final['status'] == 'completed'
    assert 'receipt' not in final['render_dispatch']
    if not lose_response:
        timing = final['render_dispatch']
        assert timing['queued_at'] <= timing['started_at'] <= timing['finished_at']
        assert timing['execution_seconds'] > 0
        assert timing['receipt_sha256']
    assert renderer.calls == [operation_id]
    assert len(state['candidates']) == 1


@pytest.mark.parametrize('stop', [True, False])
def test_queued_stop_or_expiry_never_dispatches(system, real_mp4, stop):
    service, _, _, renderer = system
    project, _ = start(service, real_mp4)
    service.background_render = True
    operation_id = queue_render(service, project)
    identity = project['latest_experiment_id']
    run = service.store.read('experiments', OWNER, identity)
    if stop:
        service.stop(OWNER, project['id'])
    else:
        service.clock = lambda: run['deadline_at']
    service.execute_queued_render(OWNER, operation_id)
    service.advance(OWNER, identity)
    result = service.get(OWNER, project['id'])['experiments'][0]
    assert result['state'] == ('cancelled' if stop else 'completed')
    assert result['stop_proven']
    assert service.store.read('operations', OWNER, operation_id)['status'] == 'cancelled'
    assert renderer.calls == []

def test_unresolved_original_stays_fenced_after_restart(system, real_mp4, monkeypatch):
    service, author, reviewer, renderer = system
    project, _ = start(service, real_mp4)
    service.background_render = True
    operation_id = queue_render(service, project)
    calls = []

    def lost_without_outcome(identity, *_args, **_kwargs):
        calls.append(identity)
        raise ServiceError('fixture_render_outcome_unknown', 503)

    monkeypatch.setattr(renderer, 'render', lost_without_outcome)
    service.execute_queued_render(OWNER, operation_id)
    restarted = VideoLearningService(service.root, author_gateway=author, review_gateway=reviewer, renderer=renderer)
    restarted.background_render = True
    identity = project['latest_experiment_id']
    restarted.advance(OWNER, identity)
    restarted.execute_queued_render(OWNER, operation_id)
    original = restarted.get(OWNER, project['id'])['experiments'][0]
    assert original['state'] == 'submission_unknown'
    assert original['operations'][-1]['id'] == operation_id
    assert restarted.pending_renders() == []
    restarted.stop(OWNER, project['id'])
    restarted.advance(OWNER, identity)
    stopped = restarted.get(OWNER, project['id'])['experiments'][0]
    assert stopped['state'] == 'stopping'
    assert not stopped['stop_proven']
    assert calls == [operation_id]
    assert reviewer.submissions == []
