import httpx
import pytest

from agent_service.client import AgentClient
from agent_service.contracts import canonical_bytes
from video_workbench.picture_learning_gateway import PictureAuthorGateway
from test_animation_review_gateway import Peer
from test_picture_learning_service import system, start

OWNER='developer'


@pytest.mark.parametrize('route_limit,remaining,expected', [(3600,3500,3500),(1200,3500,1200),(3600,300,300)])
def test_picture_author_honors_learning_deadline_without_hidden_ten_minute_cap(
        system,monkeypatch,route_limit,remaining,expected):
    service,_,_,_=system
    project,_=start(service)
    run=service.store.read('experiments',OWNER,project['latest_experiment_id'])
    operation=service._operation(run)
    document=operation['input']
    peer=Peer(PictureAuthorGateway)
    peer.profiles[0]['max_timeout_seconds']=route_limit
    with AgentClient('http://agent.test','a'*40,transport=httpx.MockTransport(peer)) as client:
        gateway=PictureAuthorGateway(client)
        files={f['file_name']:service.store.read_blob(f['sha256']) for f in document['observation']['frames']}
        files[gateway.input_name]=canonical_bytes(document)
        refs=gateway.upload(document,files)
        monkeypatch.setattr('video_workbench.animation_review_gateway.time.time',lambda:1000.)
        admit=gateway.prepare_submission(operation['id'],document,1000+remaining,refs)
        admit()
    assert peer.request['timeout_seconds']==expected
    assert peer.request['execution_deadline_at']==1000+remaining
