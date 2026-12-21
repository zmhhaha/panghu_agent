"""Exercise real film assembly with a reviewed retained successor seam."""
from copy import deepcopy
from hashlib import sha256

import pytest
from agent_service.contracts import ServiceError, digest
from video_workbench.canvas_continuity import assembly_admission, CHECKS
from video_workbench.film_production_assembly import assemble_film_production
from test_creative_film_module_contract import stage, collected, raw_result
from test_film_production_assembly import assembly_input
import test_creative_film_module_contract as module_fixtures


def test_retained_successor_assembles_only_with_bound_review(tmp_path):
    value = assembly_input(tmp_path)
    old_first, retained = deepcopy(value['packages'])
    staged = stage(tmp_path)
    raw = raw_result(staged[1])
    entry = raw['module']['entry']
    raw['module']['files'][entry] += '\n// synthetic updated character\n'
    changed = collected(staged, raw)[2]
    value['packages'][0] = changed
    with pytest.raises(ServiceError, match='exact_predecessor_mismatch'):
        assemble_film_production(**value)
    new_lock = {'new': 'synthetic-lock'}
    receipt = {'module_sha256': digest(changed['result']['module'])}
    ids = ['new-first', 'retained-second']
    timeline = 'a'*64
    checks = {key: dict(passed=True, observation='Synthetic reviewed observation') for key in CHECKS}
    run = dict(id=value['production_run_id'], owner='owner', film_sha256=value['film_sha256'],
        production_timeline_sha256=timeline, art_lock=new_lock, art_lock_sha256=digest(new_lock),
        items=[dict(scene_id='scene-0', module_version_id=ids[0], module_package_sha256=digest(changed),
                    character_calls=dict(receipt=receipt, sha256=digest(receipt), lock_sha256=digest(new_lock), module_version_id=ids[0])),
               dict(module_version_id=ids[1], module_package_sha256=digest(retained))],
        character_upgrade=dict(status='reviewed', reviewed_by='owner', timeline_sha256=timeline,
            film_sha256=value['film_sha256'], affected_indices=[0], new_lock=new_lock, seams=[[0,1]],
            previous_items=[dict(module_version_id='old-first', module_package_sha256=digest(old_first)),
                            dict(module_version_id=ids[1], module_package_sha256=digest(retained))],
            review=dict(scenes=[dict(scene_id='scene-0', receipt_sha256=digest(receipt), checks=checks)],
                        seams=[dict(indices=[0,1], module_version_ids=ids, checks=checks)])))
    permit = assembly_admission(run, value['packages'], ids, timeline)
    assert permit['retained_seams'] == [1]
    invalid = deepcopy(run)
    invalid['character_upgrade']['review']['seams'][0]['checks']['gaze']['passed'] = False
    with pytest.raises(ServiceError, match='six_checks_required'):
        assembly_admission(invalid, value['packages'], ids, timeline)
    result = assemble_film_production(**value, production_timeline_sha256=timeline, character_upgrade=permit)
    assert result['snapshot']['clock']['frame_count'] == 48
    assert result['manifest']['sources'][1]['package_sha256'] == digest(retained)
    bad = deepcopy(permit); bad['package_sha256s'][1] = 'b'*64
    with pytest.raises(ServiceError):
        assemble_film_production(**value, production_timeline_sha256=timeline, character_upgrade=bad)


def test_retained_package_keeps_required_old_assets(tmp_path, monkeypatch):
    value = assembly_input(tmp_path)
    previous = module_fixtures.predecessor_from_package(value['packages'][0])
    old_bytes = b'old character asset still required by retained package'
    old_path = 'assets/art/actor-old/character/character.mjs'
    original_core = module_fixtures.core
    def core_with_old_asset(*args, **kwargs):
        task = original_core(*args, **kwargs)
        task['assets'][old_path] = sha256(old_bytes).hexdigest()
        return task
    monkeypatch.setattr(module_fixtures, 'core', core_with_old_asset)
    isolated = tmp_path / 'asset-fixture'
    isolated.mkdir()
    retained = collected(stage(isolated, index=1, predecessor=previous))[2]
    value['packages'][1] = retained
    with pytest.raises(ServiceError, match='asset_binding_mismatch'):
        assemble_film_production(**value)
    value['assets'][old_path] = old_bytes
    result = assemble_film_production(**value)
    assert result['manifest']['sources'][1]['package_sha256'] == digest(retained)
