from types import SimpleNamespace

from fastapi import FastAPI, Header
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from video_workbench.production_recovery_http import register_production_recovery_routes


def test_authenticated_discovery_and_partial_package_reads_do_not_author():
    app=FastAPI()
    calls=[]
    def identity(user: str=Header(alias='X-User')):
        return user
    def package(owner,version):
        assert owner=='service:dsh'
        calls.append((owner,version))
        return dict(schema='original-package',input_sha256='original-input',files={'scene.mjs':'complete source'})
    register_production_recovery_routes(app,identity=identity,
        film_creation=SimpleNamespace(store=SimpleNamespace(module_package=package)))
    with TestClient(app) as client:
        assert client.get('/api/production-api').status_code==422
        client.headers['X-User']='service:dsh'
        for prefix in ('/api','/api/v1'):
            value=client.get(prefix+'/production-api').json()
            assert value['routes']['retry_module']['body']=={'expected_revision':'current project integer revision'}
            assert value['evaluation']['skill']=='production-review'
            assert client.get(prefix+'/production-api/docs').status_code==200
            result=client.get(prefix+'/film-module-versions/old-version/package')
            assert result.status_code==200
            assert result.json()['files']['scene.mjs']=='complete source'
            assert result.headers['cache-control']=='private, no-store'
    assert calls==[('service:dsh','old-version')]*2


def test_package_reads_use_store_ownership_check():
    app=FastAPI()
    def package(owner,version):
        raise ServiceError('not_found',404)
    @app.exception_handler(ServiceError)
    async def error(request,exc):
        from fastapi.responses import JSONResponse
        return JSONResponse({'code':exc.code},status_code=exc.status)
    register_production_recovery_routes(app,identity=lambda:'other-owner',
        film_creation=SimpleNamespace(store=SimpleNamespace(module_package=package)))
    with TestClient(app) as client:
        assert client.get('/api/film-module-versions/private/package').status_code==404
