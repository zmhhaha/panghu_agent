"""Use the formal workbench identity and write authorization for Git previews."""
from fastapi import Depends, Header, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_service.contracts import ServiceError


class GitPreviewRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    base_version_id: str = Field(min_length=1, max_length=100)
    scene_id: str = Field(min_length=1, max_length=100)
    commit_sha: str = Field(pattern=r'^[0-9a-f]{40}$')
    expected_revision: int = Field(strict=True, ge=1)


class GitRegisterRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: int = Field(strict=True, ge=1)


def register_git_preview_routes(app, *, store, workspace, identity, mutation, idempotency, media_response):
    def service():
        if workspace is None:
            raise ServiceError('production_workspace_preview_unavailable', 503)
        return workspace.git_previews

    @app.get('/api/projects/{project_id}/production-workspace/git-previews')
    @app.get('/api/v1/projects/{project_id}/production-workspace/git-previews')
    def catalogue(project_id: str, owner=Depends(identity)):
        if workspace is None:
            store.project(owner, project_id)
            return dict(available=False, bases=[], previews=[])
        return service().catalogue(owner, project_id)

    @app.post('/api/projects/{project_id}/production-workspace/git-previews', status_code=202)
    @app.post('/api/v1/projects/{project_id}/production-workspace/git-previews', status_code=202)
    def start(project_id: str, body: GitPreviewRequest, owner=Depends(mutation),
              key: str | None = Header(default=None, alias='Idempotency-Key')):
        return service().start(owner, project_id, body.model_dump(), idempotency(key))

    @app.post('/api/projects/{project_id}/production-workspace/git-previews/{preview_id}/register')
    @app.post('/api/v1/projects/{project_id}/production-workspace/git-previews/{preview_id}/register')
    def register(project_id: str, preview_id: str, body: GitRegisterRequest, owner=Depends(mutation),
                 key: str | None = Header(default=None, alias='Idempotency-Key')):
        return service().register(owner, project_id, preview_id, body.expected_revision, idempotency(key))

    @app.get('/api/projects/{project_id}/production-workspace/git-previews/{preview_id}/video')
    @app.get('/api/v1/projects/{project_id}/production-workspace/git-previews/{preview_id}/video')
    def video(request: Request, project_id: str, preview_id: str, owner=Depends(identity)):
        raw = service().video(owner, project_id, preview_id)
        return media_response(raw, request, 'video/mp4', f'git-preview-{preview_id}.mp4')
