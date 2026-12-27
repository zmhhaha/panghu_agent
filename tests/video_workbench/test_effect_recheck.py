from uuid import uuid4
import pytest
from agent_service.contracts import ServiceError
from test_animation_method_service import work, start, finish


def test_review_only_does_not_recreate_render_or_replace_previous_verdict(work):
    service, creator, reviewer, renderer = work
    reviewer.incomplete = True
    criteria=[dict(id='instant',description='0.25 秒图案到位')]
    first = finish(service, start(service, criteria=criteria)['id'])
    assert first['state'] == 'completed'
    before = len(creator.submissions), len(renderer.calls)
    with pytest.raises(ServiceError,match='effect_review_retry_blocked'):
        start(service,retry_of_commission_id=first['id'],review_only=True)
    # Deployed historical review route consumes the sealed media and old rubric.
    renderer.review_frame_sizes=lambda op,sha: [20]*432
    renderer.frames=lambda op,indices,max_frames: [dict(timestamp_seconds=i/24,raw=f'frame-{i}'.encode()) for i in indices]
    args = dict(request_id=str(uuid4()), review_of_commission_id=first['id'],
        budget=dict(max_rounds=1,max_seconds=300))
    reviewer.incomplete=False
    rerun = service.start('developer', args)
    assert service.start('developer',args)['id'] == rerun['id']
    after = finish(service,rerun['id'])
    assert after['state'] == 'completed', (after['error'], after['stop_reason'])
    assert before == (len(creator.submissions), len(renderer.calls))
    assert after['usage'] == dict(creator=0,render=0,review=1)
    document=reviewer.jobs[reviewer.submissions[-1]]['document']
    assert document['criteria']==criteria
    frames=document['observation']['frames']
    assert any(r['timestamp_seconds']==.25 for r in frames)
    assert all(r['media_sha256']==first['candidates'][0]['media']['sha256'] for r in frames)
    assert after['reviews'][0]['id'] != first['reviews'][0]['id']
    assert service.get('developer',first['id'])['reviews'] == first['reviews']


def test_review_only_refuses_admitted_or_new_work(work):
    service, _, _, _ = work
    with pytest.raises(ServiceError):
        start(service,review_only=True)
    first = finish(service,start(service)['id'])
    with pytest.raises(ServiceError):
        start(service,retry_of_commission_id=first['id'],review_only=True)
