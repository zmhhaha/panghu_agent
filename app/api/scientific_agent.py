"""Internal API for owner-scoped Scientific research projects."""

from contextlib import asynccontextmanager
import logging
import threading

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.scientific_workspace import create_router
from scientific_agent.agent_config import AgentServiceSettings, execution_backend
from scientific_agent.agent_transport import WorkspaceAgentClient
from scientific_agent.pi_client import WorkerError
from scientific_agent.workspace import WorkspaceStore
from scientific_agent.workspace_execution import WorkspaceService
from tools import sqlite_client as db


log = logging.getLogger(__name__)
REQUIRED_PROFILES = {
    'research.plan.v1',
    'research.retrieve.v1',
    'research.outline.v1',
    'research.draft.v1',
    'research.revise.v1',
}


def create_app(database=None, worker=None, start_reconciler=True, workspace=None):
    if worker is None:
        if workspace is not None:
            worker = workspace.worker
        else:
            execution_backend()
            settings = AgentServiceSettings.from_env()
            worker = WorkspaceAgentClient(settings.base_url, settings.token)
    if workspace is None:
        workspace = WorkspaceService(WorkspaceStore(database if database is not None else db), worker)

    def reconcile_loop(stop):
        while not stop.is_set():
            try:
                workspace.reconcile_all()
            except Exception:
                log.exception('Research workspace reconciliation deferred')
            stop.wait(10)

    @asynccontextmanager
    async def lifespan(app):
        workspace.store.initialize()
        stop = threading.Event()
        thread = None
        if start_reconciler:
            thread = threading.Thread(target=reconcile_loop, args=(stop,), daemon=True)
            thread.start()
        try:
            yield
        finally:
            stop.set()
            if thread is not None:
                thread.join(timeout=1)

    app = FastAPI(title='🔬 科学综述助手 API (internal)', version='1.2', lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=['*'], allow_methods=['*'], allow_headers=['*'])
    app.state.worker = worker
    app.state.workspace = workspace
    app.include_router(create_router(workspace))

    @app.get('/scientific-health')
    def health():
        profiles = []
        try:
            value = worker._request('GET', '/v1/capabilities')
            if isinstance(value.get('profiles'), list):
                profiles = value['profiles']
        except WorkerError:
            pass
        ready_profiles = {
            profile['profile'] for profile in profiles
            if isinstance(profile, dict)
            and isinstance(profile.get('profile'), str)
            and profile.get('profile_revision') == 'v1'
            and profile.get('ready') is True
            and profile.get('supports_inputs') is True
            and type(profile.get('max_timeout_seconds')) is int
            and profile['max_timeout_seconds'] >= 1800
        }
        ready = REQUIRED_PROFILES <= ready_profiles
        return {
            'status': 'ok' if ready else 'degraded',
            'llm_configured': None,
            'llm_configuration_source': 'worker',
            'model_probe_performed': False,
            'backend': worker.backend,
            'worker_ready': ready,
            'capabilities': {'profiles': profiles},
        }

    return app


app = create_app()
