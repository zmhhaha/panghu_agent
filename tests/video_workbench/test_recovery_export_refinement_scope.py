"""Export-only recovery never silently authorizes an automatic rewrite round."""
from copy import deepcopy

import pytest

from agent_service.contracts import digest
from video_workbench.production_refinement_workflow import ProductionRefinementWorkflow
from video_workbench.production_sequence_store import ProductionSequenceStore
from test_narrated_recovery_custody_review import legacy_failed_preparation, restart
from test_production_film_runs import env, children, finish_module, finish_render, OWNER
from test_production_module_preparation_resume import retry, journal
from test_production_refinement_workflow import Service


@pytest.mark.parametrize('change', ['none', 'tampered_hash', 'resealed_budget'])
def test_completed_recovery_keeps_zero_automatic_rounds_and_valid_prefix_after_restart(env, monkeypatch, change):
    env.sequences = ProductionSequenceStore(env.path / 'recovery-scope-sequences.db')
    restart(env)
    source = legacy_failed_preparation(env, monkeypatch)
    retry(env, source)
    for index in range(2, 5):
        env.runs.tick()
        finish_module(env, children(env, 'film_module_operations')[-1]['id'])
    env.runs.tick()
    finish_render(env, children(env, 'film_render_operations')[-1]['id'])
    env.runs.tick()
    completed = journal(env, source['id'])
    assert completed['status'] == 'completed'
    registration = completed['sequence_registration']
    assert registration['status'] == 'registered'
    original_items = deepcopy(completed['items'])
    if change != 'none':
        with env.store.transaction() as db:
            changed = env.runs._read(db, source['id'], OWNER)
            receipt = next(row for row in changed['module_retries'] if row.get('schema'))
            if change == 'tampered_hash':
                receipt['source_run_sha256'] = 'f' * 64
            else:
                receipt['work_budget']['new_scene_modules'] += 1
                receipt['sha256'] = digest({key: value for key, value in receipt.items() if key != 'sha256'})
            env.runs._write(db, changed)
    service = Service(env.sequences)
    activation = env.path / 'scope-activation.json'
    before = {table: len(children(env, table)) for table in
        ('audio_operations', 'film_module_operations', 'film_render_operations')}
    # The real recovery's created_at is after this cutoff. Only its explicit
    # scope, not historical-film exclusion or a global gate, prevents new work.
    for clock in (lambda: 0, lambda: 1):
        workflow = ProductionRefinementWorkflow(env.store, env.sequences, service, enabled=True,
            activation_path=activation, clock=clock)
        workflow.tick()
        assert workflow.activated_at == 0
    assert service.calls == [] and service.ticks == 2
    assert env.sequences.operations(OWNER, source['project_id'], registration['sequence_id']) == []
    assert {table: len(children(env, table)) for table in before} == before
    assert journal(env, source['id'])['items'] == original_items
