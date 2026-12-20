from hashlib import sha256
from io import BytesIO

import pytest
from PIL import Image

from agent_service.contracts import ServiceError
from video_workbench import character_style as style, character_studio as studio_api
from video_workbench.character_quality import Reference
from test_character_studio import PASS, Model, artwork
from test_character_studies import studio, directors
from test_character_quality import png


def test_review_requires_every_applicable_score():
    result = style.grade(dict(PASS, summary='【风格评分 3/3/1】像素过平'), pixel=True)
    assert not result['passed'] and '像素绘制质量' in result['issues'][0]
    for summary in ('只有笼统好评','【风格评分 3/3/-】'):
        with pytest.raises(ServiceError,match='review_evidence'):
            style.grade(dict(PASS, summary=summary),pixel=True)
    assert style.grade(dict(PASS, summary='【风格评分 2/3/-】'),pixel=False)['passed']


def test_independent_style_and_redraw(monkeypatch):
    sheet = png((1228,476), 'white')
    monkeypatch.setattr(studio_api,'art_sheet',lambda d: sheet)
    plan = dict(proportions=dict(limbs='classic',silhouette='紧凑剪影'),
                art=dict(light='暖逆光',material='哑光棉布',pixel='连片色簇',acting='视线先行'))
    first = dict(PASS,summary='【风格评分 1/2/2】造型不清')
    last = dict(PASS,summary='【风格评分 2/2/3】【轮廓】更清楚【光影】明暗接近【表情】较丰富')
    actor = artwork()
    fixed = artwork()
    fixed['art']['colors']['s']='#f2b779'
    client = Model(plan,actor,first,fixed,last)
    client.style_stage = True
    good, bad = png((1228,240),'blue'), png((1228,240),'red')
    client.reference = Reference('d'*40,sha256(good).hexdigest(),good,bad)
    result = studio_api.design_artwork('child',0,client=client)
    assert client.prompts[0][1]['phase'] == 'style' and not client.prompts[0][2]
    assert not client.prompts[1][2] and client.prompts[1][1]['style_plan']['pixel']=='连片色簇'
    assert not result['history'][0]['review']['passed']
    assert result['review']['passed'] and result['revisions']==1
    assert result['drawing_program']==fixed
    data, meta=client.reference.compare(sheet)
    assert Image.open(BytesIO(data)).size==(1228,980)
    assert meta['rejected_sha256']==sha256(bad).hexdigest()


def test_human_veto_retains_original_and_blocks_acting(studio,directors):
    c,s,m,pid,path=studio
    c.post(path,json=dict(mode='artwork',brief='三年级',count=1))
    assert s.step()
    item,=c.get(path).json()['items']
    candidate,=item['candidates']
    cid=candidate['id']
    body=dict(candidate_id=cid,reason='方块风不明确')
    for _ in range(2):
        view=c.post(path+'/'+item['id']+'/reject-artwork',json=body)
        assert view.status_code==200
        review=view.json()['candidates'][0]['review']
        assert not review['passed'] and review['previous_review']['passed']
    c.headers['Idempotency-Key']='after-rejection'
    assert c.post(path,json=dict(mode='perform',base_candidate_id=cid,brief='三年级',count=1)).status_code==409
