"""Learning views and writes traverse the normal trusted lab proxy."""
from types import SimpleNamespace

from test_animation_method_http import (durable, serving, public_request, LabHTTPServer,
    TOKEN, USER, SECOND, HOST, CSRF, PREFIX, BASE)


def test_learning_trials_and_preview_cannot_bypass_gallery_or_trigger_work(durable):
    service, author, review, backend, client = durable
    lab = SimpleNamespace(iteration_store=SimpleNamespace(), csrf_token=CSRF, method_client=client, methods_only=True)
    with serving(LabHTTPServer(lab, 0, proxy_mode=True, public_origin='https://' + HOST,
                 base_path=BASE, developer_users=[USER])) as web:
        url = PREFIX + '/learning/'
        status, val, headers = public_request(web, 'GET', url+'trials')
        assert status == 200 and val['blind'] == [] and headers['Cache-Control'] == 'no-store'
        assert public_request(web, 'GET', url+'trials', headers={'X-Forwarded-User': SECOND})[0] == 403
        assert public_request(web, 'GET', url+'trials?owner=someone')[0] == 422
        for op in ('vote','candidate','verify-models'):
            assert public_request(web, 'POST', url+op, {}, headers={'X-Animation-Lab-Token':None})[0] == 403
            code, data, _ = public_request(web, 'POST', url+op, {'owner':'other'})
            assert code == 422 and data['error'].startswith('learning_')
        for name in ('visual-craft','picture-series','learning-trials'):
            code, raw, _ = public_request(web, 'GET', '/'+name+'.mjs')
            assert code == 200 and b'export' in raw
    assert service.pending() == [] and not author.preflights and not review.preflights
