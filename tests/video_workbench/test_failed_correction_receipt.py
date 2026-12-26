from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from agent_service.contracts import digest, ServiceError
from video_workbench import production_correction_retry as retry


class Rows:
    def __init__(self, value=None):
        self.value = value

    def fetchone(self):
        return self.value

    def __iter__(self):
        return iter(())


@pytest.fixture
def stopped(monkeypatch):
    config = dict(profile='4')
    config['sha256'] = digest(config)
    service = SimpleNamespace(configuration=config)
    saved = []
    runs = SimpleNamespace(_matches=lambda *a:True, _require_idle_project_children=lambda *a:None,
        store=SimpleNamespace(_project=lambda *a:dict(revision=5)), _film_service=lambda:service,
        _write=lambda db,run:saved.append(deepcopy(run)), public=lambda r,current:r)
    frozen = dict(joint_plan={'recording_adoption':{'id':'clock'}})
    state = dict(creative_revision_policy=retry.POLICY_REVISION, status='needs_input', selected_version_id=None, error=retry.ERROR,
        revision_issues=[{'severity':'required'}], revision_evidence={'frame_ids':['f']},
        correction_operation_id='op', preview_id='p', original_version_id='base',
        correction_revision=5, revision_attempt_id='attempt')
    item = dict(module_status='completed', module_version_id='base', scene_id='scene',
                module_package_sha256='pinned', shot_preview=state)
    run = dict(id='r', project_id='pid', owner='o', status='failed', finished_at=100, phase='shot_preview',
        error=retry.ERROR, frozen=frozen, binding_sha256=digest(frozen), film={}, film_sha256=digest({}),
        production_scope=dict(authorized_indices=[0]), items=[item], shot_preview_indices=[0],
        module_targets=[{}], film_creation_configuration={'configuration_sha256':config['sha256']})
    request = dict(film={}, film_sha256=digest({}), current_scene_index=0, target={}, expected_revision=5,
                   configuration_sha256=config['sha256'], base_module_version_id='base')
    child = dict(id='op', owner='o', scene_id='scene', project_id='pid', kind='module', job_id='j',
        request_key=retry.correction_key(state,'p'), status='failed', error='agent_failed',
        submit_attempted=True, stop_proven=True, finished_at=99, document={}, input_sha256=digest({}),
        request=request, request_sha256=digest(request), configuration=config, configuration_sha256=config['sha256'],
        base_module_reference=dict(version_id='base',package_sha256='pinned'), film_sha256=digest({}),
        revision_evidence=dict(schema='frames'))
    def execute(sql, args):
        return Rows((json.dumps(child),) if sql.startswith('SELECT document FROM film_module_operations') else None)
    db = SimpleNamespace(execute=execute)
    monkeypatch.setattr(retry, '_recordings', lambda *a: [{'digest':'original'}])
    monkeypatch.setattr(retry, '_evidence', lambda *a: None)
    return runs,db,run,child,saved


def test_only_reopens_failed_correction_and_replays_receipt(stopped):
    runs,db,run,child,saved=stopped
    before = deepcopy(run)
    retry.resume(runs,db,run,dict(revision=5),5,'retry-001')
    assert run['status']=='queued' and run['items'][0]['module_version_id']=='base'
    state=run['items'][0]['shot_preview']
    assert state['status']=='correction_queued' and state['correction_retry_requires_budget']
    assert state['revision_evidence']==before['items'][0]['shot_preview']['revision_evidence']
    assert not state['selected_version_id'] and 'correction_operation_id' not in state
    assert retry.correction_key(state,'p')!=child['request_key']
    assert retry.replay(runs,db,run,5,'retry-001')==saved[0] and len(saved)==1
    with pytest.raises(ServiceError,match='idempotency_conflict'):
        retry.replay(runs,db,run,6,'retry-001')


@pytest.mark.parametrize('change',('unstopped','selected','delivered','different_request','drift','revised','pending','cut'))
def test_reject_mismatched_or_live_correction(stopped,change):
    runs,db,run,child,saved=stopped
    item=run['items'][0]
    if change=='unstopped':child['stop_proven']=False
    if change=='selected':item['shot_preview']['selected_version_id']='selected'
    if change=='delivered':child['version_id']='delivered'
    if change=='different_request':child['request']['expected_revision']=7
    if change=='drift':run['film']={'clock':'changed'}
    if change=='revised':item['shot_preview']['revised_preview_id']='revision'
    if change=='pending':child['status']='running'
    if change=='cut':item['cut_placement']={'index':0}
    with pytest.raises(ServiceError):
        retry.resume(runs,db,run,dict(revision=5),5,'retry-001')
    assert not saved
