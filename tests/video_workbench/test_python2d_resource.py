import copy
import sqlite3
from time import time

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.production_resource_stage import ProductionResourceStage, production_plan
from video_workbench.python2d_pilot import LocalRenderer, exercise
from video_workbench.python2d_resource import Python2DProducer, plan_node, placement_for
from video_workbench.python2d_renderer import example_recipe
from video_workbench.resource_plan_store import ResourcePlanStore
from video_workbench.resource_plan_workflow import ResourcePlanWorkflow


def recipe():
    return example_recipe(80, 48, 55)


def test_real_ledger_cache_uses_owner_and_project_not_global_start(tmp_path):
    original = exercise(tmp_path, recipe())
    replay = exercise(tmp_path, recipe(), start=0)
    other = exercise(tmp_path, recipe(), owner='other')
    project = exercise(tmp_path, recipe(), project='other')
    assert original['descriptor'] == replay['descriptor']
    assert replay['reused'] == 55 and not replay['rendered']
    assert original['placement']['global_start_frame'] == 240
    assert replay['placement']['global_start_frame'] == 0
    assert original['rendered'] == other['rendered'] == project['rendered'] == 55
    assert len({v['descriptor']['binding'] for v in (original, other, project)}) == 3
    with sqlite3.connect(tmp_path/'frames.sqlite3') as db:
        db.execute('UPDATE frames SET png=? WHERE binding=? AND frame=50',
                   (b'broken', original['descriptor']['binding']))
    repaired = exercise(tmp_path, recipe())
    assert repaired['descriptor'] == original['descriptor']
    assert (repaired['rendered'], repaired['reused']) == (7, 48)


def make(tmp_path, renderer=LocalRenderer()):
    node = plan_node('p', 's', recipe(), 'layer')
    plan = production_plan({'nodes': [node], 'budget': dict(max_attempts=2, max_attempts_per_node=2)},
        dict(scenes=[dict(id='s')]), deadline_at=time()+200, audio_mode='silent')
    ledger = ResourcePlanStore(tmp_path/'ledger.db')
    ledger.create('owner', 'project', 'run', plan)
    adapter = Python2DProducer(tmp_path/'cache.db', renderer)
    workflow = ResourcePlanWorkflow(ledger, producers={'python2d': adapter})
    task = workflow.advance('owner', 'run')['nodes']['p']['task']
    return ledger, workflow, adapter, task


def test_admission_clock_and_receipts(tmp_path):
    ledger, flow, producer, task = make(tmp_path)
    request = dict(nodes=[plan_node('p', 's', recipe(), 'layer')])
    with pytest.raises(ServiceError, match='consumer_unavailable'):
        ProductionResourceStage(None, None, ledger=ledger, producers={'python2d': producer}).preflight('owner', request)
    with pytest.raises(ServiceError, match='producer_unavailable'):
        ProductionResourceStage(None, None, ledger=ledger).preflight('owner', request)
    with pytest.raises(ServiceError, match='task_mismatch'):
        producer.lookup(dict(task, owner='forged'))
    assert flow.advance('owner', 'run')['status'] == 'running'
    assert flow.advance('owner', 'run')['status'] == 'completed'
    receipt = producer.lookup(task)
    assert producer.submit(task) == producer.cancel(task) == receipt
    output = receipt['output']
    assert producer.validate_output(task, output)
    changed = copy.deepcopy(output)
    changed['content']['descriptor']['hashes'].reverse()
    with pytest.raises(ServiceError, match='output_changed'):
        producer.validate_output(task, changed)
    with pytest.raises(ServiceError, match='outside'):
        producer.frame(task, output, 55)
    with pytest.raises(ServiceError, match='outside'):
        placement_for(output['content']['descriptor'], 1, dict(start_seconds=0, end_seconds=55/24), 5)


def test_stop_during_render_never_publishes_partial_block(tmp_path):
    class Cancel(LocalRenderer):
        def frames(self, *args):
            for i, png in enumerate(super().frames(*args)):
                if i == 1:
                    assert producer.cancel(task)['stop_proven'] is False
                yield png
    ledger, workflow, producer, task = make(tmp_path, Cancel())
    assert producer.lookup(task)['status'] == 'cancelled'
    with sqlite3.connect(tmp_path/'cache.db') as db:
        assert db.execute('SELECT count(*) FROM frames').fetchone()[0] == 0


def test_failed_tail_keeps_only_previous_complete_blocks(tmp_path):
    class Tail(LocalRenderer):
        bad = True
        def frames(self, recipe, start, end, deadline):
            yield from super().frames(recipe, start, end, deadline)
            if start and self.bad:
                yield b'extra'
    renderer = Tail()
    ledger, workflow, producer, task = make(tmp_path, renderer)
    workflow.advance('owner', 'run')
    result = workflow.advance('owner', 'run')['nodes']['p']
    assert result['status'] == 'failed' and not result['output']
    assert result['error'] == 'python2d_extra_frame'
    ledger.retry('owner', 'run', 'p', 'retry')
    renderer.bad = False
    for _ in range(3):
        view = workflow.advance('owner', 'run')
    assert view['status'] == 'completed'
    assert view['nodes']['p']['attempts'][-1]['receipt']['reused'] == 48


def test_producer_rejects_stale_identity_and_never_guesses_stop(tmp_path):
    class Unknown(LocalRenderer):
        def frames(self, *args):
            raise ServiceError('python2d_stop_unknown', 503)
            yield
    ledger, flow, producer, task = make(tmp_path, Unknown())
    for _ in range(2):
        assert producer.lookup(task)['status'] == 'submission_unknown'
    assert producer.cancel(task)['stop_proven'] is False
    changed = dict(task, project_id='changed')
    changed.pop('request_sha256')
    changed['request_sha256'] = digest(changed)
    with pytest.raises(ServiceError, match='task_mismatch'):
        producer.submit(changed)
