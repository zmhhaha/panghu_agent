from copy import deepcopy
import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.canvas_continuity import bind_calls, impact, wait_for_review, _checks, CHECKS
from video_workbench.production_run_store import ProductionRunStore


def fixture():
    lock = dict(series_id='actor-old', modules={'character':dict(entry='character.mjs',
        files={'character.mjs':'a'*64})})
    path = 'assets/art/actor-old/character/character.mjs'
    run = dict(art_lock_sha256=digest(lock), items=[])
    for index in range(5):
        item = dict(scene_id=str(index), module_version_id='version-'+str(index),
            module_input_sha256='input-'+str(index), audio_sha256='audio-'+str(index))
        package = dict(input_sha256=item['module_input_sha256'], result={'module':{'index':index}},
            input_document={'constraints':{'online_characters':{'sources':{path:'code'}}}})
        evidence = dict(schema='canvas-character-calls.v1', input_sha256=package['input_sha256'],
            module_sha256=digest(package['result']['module']),
            calls=[dict(path=path, source_sha256='a'*64, frames=[1] if index in (0,4) else [])])
        bind_calls(run,item,package,evidence)
        run['items'].append(item)
    return run, lock


def test_nonadjacent_calls_invalidate_only_actual_references_and_adjacent_seams():
    run, lock = fixture()
    original = deepcopy(run)
    assert impact(run,lock) == dict(affected_indices=[0,4], unknown_indices=[],
        seams=[[0,1],[3,4]], checks=list(CHECKS))
    assert run == original


def test_missing_receipt_is_unknown_not_unrelated_and_wrong_version_rejected():
    run, lock = fixture()
    run['items'][2].pop('character_calls')
    run['items'][3]['module_version_id']='replacement'
    assert impact(run,lock)['unknown_indices']==[2,3]
    run['items'][0]['character_calls']['receipt']['calls'][0]['frames']=[]
    with pytest.raises(ServiceError,match='character_calls_changed'):
        impact(run,lock)


def test_authenticated_input_without_online_resource_is_unrelated():
    run, lock = fixture()
    item=run['items'][2]
    bind_calls(run,item,dict(input_sha256=item['module_input_sha256'], input_document={'constraints':{}}),None)
    assert impact(run,lock)['unknown_indices']==[]


def test_upgrade_pauses_before_render_and_requires_six_positive_checks():
    run={'character_upgrade':{'status':'rebuilding'}}
    assert wait_for_review(run)
    assert run['status']=='needs_input'
    with pytest.raises(ServiceError,match='character_continuity_review_required'):
        ProductionRunStore._film_render_request(run,1)
    _checks({key:dict(passed=True,observation='Observed same character') for key in CHECKS})
    for invalid in ({key:'Looks wrong' for key in CHECKS},
                    {key:dict(passed=False,observation='Discontinuity') for key in CHECKS}):
        with pytest.raises(ServiceError,match='six_checks_required'):
            _checks(invalid)
