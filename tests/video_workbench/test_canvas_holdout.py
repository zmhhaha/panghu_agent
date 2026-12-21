import pytest
from scripts.evaluate_canvas_holdout import evaluate


def fixture():
    return {'groups': [dict(id='synthetic',character='unseen',style='fixture',source='synthetic-test',
        user_feedback='synthetic A over B; not a real user',authorization='offline-review',revoked=False,
        split='holdout',candidates=['A','B'],user_pairs=[['A','B']],
        blind={'pairs':[['B','A']], 'decisions':{'A':'keep'}},
        context={'pairs':[['A','B']], 'decisions':{'A':'keep'}})],
        'runs':[dict(group_id='synthetic',requests=2,renders=1,images=2,cost_usd=None,
        rollback={'outcome':'restored','source_sha256':'a'*64,'evidence_id':'fixture-only'},
        replay={'new_creation_enabled':False,'frozen_input_before_sha256':'a'*64,
                'frozen_input_after_sha256':'a'*64,'output_before_sha256':'b'*64,'output_after_sha256':'b'*64})]}


def test_heldout_comparison_unknown_cost_and_replay():
    result=evaluate(fixture())
    assert result['groups']['synthetic']['blind']['agreement']['rate']==0
    assert result['groups']['synthetic']['context']['agreement']['rate']==1
    assert result['groups']['synthetic']['context']['retention']['rate']==1
    assert result['runs']['synthetic']['cost_usd'] is None
    assert result['runs']['synthetic']['replay_verified'] is True


def test_revoked_and_unauthorized_runs_are_excluded():
    data=fixture(); data['groups'][0]['revoked']=True
    assert evaluate(data)['runs']=={}
    data['groups'][0]['revoked']=False;data['groups'][0]['authorization']='publish'
    assert evaluate(data)['groups']=={}


def test_unknown_replay_is_not_success():
    data=fixture();data['runs'][0]['replay']={}
    assert not evaluate(data)['runs']['synthetic']['replay_verified']
    data['runs']=[]
    assert evaluate(data)['missing_runs']==['synthetic']


def test_cost_and_rollback_evidence_validation():
    data=fixture();data['runs'][0]['cost_usd']=float('nan')
    with pytest.raises(ValueError): evaluate(data)
    data['runs'][0]['cost_usd']=0;data['runs'][0]['rollback'].pop('evidence_id')
    with pytest.raises(ValueError): evaluate(data)


def test_boolean_claims_and_digest_mismatch_cannot_verify_replay():
    data=fixture(); replay=data['runs'][0]['replay']
    replay['output_after_sha256']='c'*64
    assert not evaluate(data)['runs']['synthetic']['replay_verified']
    replay.update(frozen_input_equal=True,output_equal=True)
    assert not evaluate(data)['runs']['synthetic']['replay_verified']
