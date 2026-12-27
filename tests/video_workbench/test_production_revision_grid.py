"""A paired grid must carry the entire initial gap and the actual earlier view."""
from copy import deepcopy
from hashlib import sha256
import shutil
import subprocess

import pytest

from agent_service.contracts import ServiceError
from video_workbench import production_revision_grid as rg
from video_workbench.production_review_retry import verified_context
from test_production_reference_review import _example
from test_production_spatial_followup import _report


@pytest.fixture(scope='module')
def source(tmp_path_factory):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('FFmpeg')
    path = tmp_path_factory.mktemp('paired') / 'sample.mp4'
    subprocess.run(['ffmpeg','-v','error','-nostdin','-f','lavfi','-i','testsrc2=size=1280x720:rate=24',
                    '-c:v','libx264','-threads','1','-frames:v','48',str(path)],check=True,timeout=18)
    return path


@pytest.fixture(scope='module')
def fixture(source):
    path = source
    row = _example(1)
    row.update(baseline_id='base',visual_relation='The roof is fixed.')
    row['review_sampling']['action_cuts'] = [16,36]
    ref = dict(shot_id='first_view',clip=_example(0)['clip'],start=30,frames=[dict(n=31)])
    media,grid = rg._render(path.read_bytes(),path.read_bytes(),48,48,30,63)
    return row, ref, media, grid


def test_four_columns_are_explicit_and_keep_each_position(fixture):
    row,ref,media,grid=fixture
    assert grid['columns']==4 and grid['rows']==4 and grid['media_sha256']==sha256(media).hexdigest()
    assert [t['frame'] for p in grid['pages'] for t in p['tiles']]==list(range(30,64))
    with pytest.raises(ServiceError):
        rg.validate(grid,grid['source_sha256'],96,0,grid['coverage'])


def test_oversize_retries_only_transfer_resolution_and_keeps_original_evidence(fixture,monkeypatch,source):
    row,ref,media,grid=deepcopy(fixture)
    assert rg._fits(media,3)
    input_path=source
    original=rg._plan(row,ref,grid)
    extra=rg.freeze(row,original,1250)
    key=rg.ProductionClipReview._identity(extra['intent'],'clip')
    extra['result']=dict(state='failed',target='clip',stop_proven=True,error='animation_observation_image_budget',
                         sampling_id='clip-sample-'+key,review_id='clip-review-'+key)
    row.update(status='failed',error=extra['result']['error'],context_review=extra,
               project_revision=3,deadline_at=1250)
    receipt=dict(index=row['index'],version_id=row['version_id'],expected_revision=3,
                 context_review=True,plan_sha256=rg.digest(original),previous_review_id=row['review_progress']['clip']['review_id'],
                 prefix_sha256=rg.digest([]),recordings_sha256=rg.digest([]),operation_id=extra['intent']['operation_id'],
                 review_seconds=1199,resumed_at=51)
    raw=input_path.read_bytes()
    compact,manifest=rg._render(raw,raw,48,48,30,63,compact=True)
    assert rg._fits(compact,3)
    replacement=rg._plan(row,ref,manifest)
    monkeypatch.setattr(rg,'prepare',lambda *a,**kw: replacement)
    recovered,plan,_=rg.recover(None,{},row,raw,[receipt],[],[])
    assert row['context_review']==recovered['oversize_context_review'] and 'context_review' not in recovered
    assert plan['paired_grid']['tile_width']==192 and plan['paired_grid']['tile_height']==108
    frozen=rg.freeze(recovered,plan,3100)
    assert frozen['intent']['operation_id']!=extra['intent']['operation_id']
    assert frozen['intent']['frame_indices']==extra['intent']['frame_indices']
    for fault in (dict(oversize_context_review=extra),dict(stop_proven=False),dict(error='network')):
        with pytest.raises(ServiceError):
            rg.recover(None,{},dict(row,**fault),raw,[receipt],[],[])
    for fault in (dict(plan_sha256='bad'),dict(recordings_sha256='wrong'),dict(expected_revision=4)):
        with pytest.raises(ServiceError):
            rg.recover(None,{},row,raw,[dict(receipt,**fault)],[],[])
    with pytest.raises(ServiceError):
        rg.recover(None,{},row,raw,[receipt,receipt],[],[])
    changed=deepcopy(extra)
    changed['result']['sampling_id']='other'
    with pytest.raises(ServiceError):
        rg._check_oversize(row,changed)
    changed=deepcopy(plan)
    changed['paired_grid']['pages'][0]['tiles'][0]['source_sha256']='bad'
    with pytest.raises(ServiceError):
        rg._check_same_frames(original,changed)
    monkeypatch.setattr(rg,'MAX_FRAME_TOTAL_BYTES',1)
    assert not rg._fits(media,3)
    rg._render.cache_clear()
    with pytest.raises(ServiceError):
        rg._render(raw,raw,48,48,30,63)
    monkeypatch.setattr(rg,'_fits',lambda media,pages:media==compact)
    assert rg._render(raw,raw,48,48,30,63)==(compact,manifest)
    rg._render.cache_clear()


@pytest.mark.parametrize('fault',[None,'page','check','issue','frame','tile','digest','scope','clock','receipt','missing'])
def test_grid_rejects_gaps_in_either_camera_and_maps_only_evidence(fixture,fault):
    row,ref,_,grid=deepcopy(fixture)
    plan=rg._plan(row,ref,grid)
    extra=rg.freeze(row,plan,500)
    report=_report(extra['intent'],dict(space=[0,1,2]))
    for i,f in enumerate(report['frames']):
        f['sha256']=sha256(str(i).encode()).hexdigest()
    extra['result']=dict(state='completed',clip=report,comparison=None)
    row['context_review']=extra
    if fault=='page':
        report['visual_checks'][0]['frame_ids'].pop(0)
    if fault=='check':
        report['visual_checks'][0]['status']='insufficient_evidence'
    if fault=='issue':
        report['issues'].append(dict(severity='minor'))
    if fault=='frame':
        report['frames'][-1]['time_seconds'] += 1/24
    if fault=='tile':
        grid['pages'][0]['tiles'].pop()
    if fault=='digest':
        grid['media_sha256']='0'*64
    if fault=='scope':
        row['review_sampling']['action_cuts']=[22]
    if fault=='clock':
        extra['intent']['deadline_at']+=1
    if fault=='receipt':
        report['model_frame_receipt_sha256']=None
    if fault=='missing':
        row['review_progress']['clip']['visual_checks'][0]['status']='needs_revision'
    out=verified_context(row)
    if fault:
        assert not out
    else:
        assert out['frames'][0]['absolute_seconds']==pytest.approx(4+45/24)
        assert out['frames'][-1]['absolute_seconds']==pytest.approx(15+15/24)
