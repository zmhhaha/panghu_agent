from contextlib import closing, contextmanager
from hashlib import sha256
import json
import sqlite3
from types import SimpleNamespace

from agent_service.contracts import canonical_bytes, digest
from video_workbench.picture_learning_service import PictureLearningService
from video_workbench.wikiskill_capture import iter_learning_records


def test_new_picture_capture_references_bulk_payloads_and_keeps_source_facts():
    old_page = '# Prior portable technique\n' + '墨线的浓度与形状\n' * 2000
    wiki_body = dict(content=old_page, sha256=digest(old_page))
    knowledge = dict(pages=[dict(id='prior-page', revision=4, body=wiki_body)], version='previous')
    html = '<canvas>previous work</canvas>' * 400
    source = dict(engine='canvas', strategy=dict(description='Keep strokes behind the wash'),
                  files={'scene.html': html})
    source['source_sha256'] = digest(source)
    image = 'data:image/png;base64,' + 'YWJj' * 5000
    review = dict(score=92, summary='Drawing matches', limitations=['Static evidence only'])
    candidate = dict(id='candidate', source=source, source_sha256=source['source_sha256'], review=review,
                     artifacts={'source': dict(id='source', sha256=digest(source))})
    run = dict(id='experiment', project_id='project', candidates=[candidate],
               operation_ids=['operation'], frozen=dict(goal='Preserve brush layering', criteria=[],
                                                        knowledge_snapshot=knowledge, base_source=source),
               technical_retry_context=dict(input=dict(knowledge_snapshot=knowledge)))
    operation = dict(id='operation', input=dict(knowledge_snapshot=knowledge, base_source=source,
                                               observation=dict(frames=[dict(url=image, sha256='c' * 64)])),
                     result=dict(review=review, source=source))

    with closing(sqlite3.connect(':memory:')) as db:
        db.row_factory = sqlite3.Row
        for table, row in (('projects', dict(id='project', title='Original ink')),
                           ('experiments', run), ('operations', operation)):
            db.execute(f'CREATE TABLE picture_{table}(owner TEXT, id TEXT, document TEXT)')
            db.execute(f'INSERT INTO picture_{table} VALUES (?,?,?)', ('owner', row['id'], json.dumps(row)))
        db.commit()

        @contextmanager
        def connection():
            try:
                yield db
            finally:
                db.rollback()

        store = SimpleNamespace(db=connection)
        legacy = PictureLearningService.capture_wikiskill_records(SimpleNamespace(store=store), 'owner')
        projected = list(iter_learning_records(store, 'owner', 'picture'))
        assert legacy == PictureLearningService.capture_wikiskill_records(SimpleNamespace(store=store), 'owner')
    assert {row['record_id'] for row in projected} == {row['record_id'] for row in legacy}
    assert sum(len(canonical_bytes(row)) for row in projected) * 10 < sum(len(canonical_bytes(row)) for row in legacy)
    assert all(digest(row['content']) == row['sha256'] for row in projected)
    assert all(digest(row['content']) == row['sha256'] for row in legacy)
    content = {row['kind']: row['content'] for row in projected}

    def check_receipt(receipt, original):
        raw = original.encode('utf-8')
        assert receipt['bytes'] == len(raw)
        assert receipt['sha256'] == sha256(raw).hexdigest()

    for binding in (content['picture_experiment']['frozen']['knowledge_snapshot'],
                    content['picture_experiment']['technical_retry_context']['input']['knowledge_snapshot'],
                    content['picture_operation_input']['knowledge_snapshot']):
        page, = binding['pages']
        assert (page['id'], page['revision'], page['body']['sha256']) == ('prior-page', 4, wiki_body['sha256'])
        check_receipt(page['body']['content'], old_page)

    work = content['picture_work']
    artifact = work['source']
    assert work['review'] == review and work['artifacts'] == candidate['artifacts']
    assert artifact['source_sha256'] == source['source_sha256']
    assert artifact['wikiskill_source_object_sha256'] == digest(source)
    assert artifact['strategy'] == source['strategy']
    check_receipt(artifact['files']['scene.html'], html)
    assert content['picture_rendering_method']['implementation']['source_object_sha256'] == digest(source)
    assert content['picture_operation_result']['review'] == review
    decision_frame, = content['picture_operation_input']['observation']['frames']
    assert decision_frame['sha256'] == 'c' * 64
    check_receipt(decision_frame['url'], image)
