"""Authenticated character studio, independent from starting paid film work."""
from typing import Literal

from fastapi import Depends, Header, Response
from pydantic import BaseModel, ConfigDict, Field

from agent_service.contracts import ServiceError


class StudyRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    mode: Literal['classic', 'artwork', 'perform'] = 'classic'
    brief: str = Field(min_length=1, max_length=2400)
    count: int = Field(default=1, ge=1, le=2)
    base_candidate_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    feedback: str | None = Field(default=None, min_length=1, max_length=1200)
    story_action: str | None = Field(default=None, min_length=1, max_length=1600)


class PublishRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    candidate_id: str = Field(pattern=r'^[0-9a-f]{32}$')


class RejectArtworkRequest(PublishRequest):
    reason: str = Field(min_length=1, max_length=400)


def register_character_routes(app, studies, identity, human_mutation, idempotency):
    path = '/api/v1/projects/{project_id}/character-studies'
    alias = '/api/projects/{project_id}/character-studies'

    @app.get(path)
    @app.get(alias)
    def studies_list(project_id: str, owner=Depends(identity)):
        return dict(items=studies.list(owner,project_id))

    @app.post(path, status_code=202)
    @app.post(alias, status_code=202)
    def create_study(project_id: str, body: StudyRequest, owner=Depends(human_mutation),
                     key: str | None=Header(default=None, alias='Idempotency-Key')):
        return studies.create(owner,project_id,body.model_dump(exclude_none=True),idempotency(key))

    @app.post(path+'/{study_id}/reject-artwork')
    @app.post(alias+'/{study_id}/reject-artwork')
    def reject_artwork(project_id: str, study_id: str, body: RejectArtworkRequest, owner=Depends(human_mutation)):
        return studies.reject_artwork(owner, project_id, study_id, body.candidate_id, body.reason)

    @app.post(path+'/{study_id}/publish')
    @app.post(alias+'/{study_id}/publish')
    def select_design(project_id: str, study_id: str, body: PublishRequest, owner=Depends(human_mutation),
                      key: str | None=Header(default=None, alias='Idempotency-Key')):
        idempotency(key)
        return studies.publish(owner,project_id,study_id,body.candidate_id)

    @app.get(path+'/{study_id}/{candidate_id}.{extension}')
    @app.get(alias+'/{study_id}/{candidate_id}.{extension}')
    def media(project_id: str, study_id: str, candidate_id: str, extension: str, owner=Depends(identity)):
        if extension not in ('mp4','png'):
            raise ServiceError('character_media_not_found',404)
        return Response(studies.media(owner,project_id,study_id,candidate_id,extension),
                        media_type='image/png' if extension=='png' else 'video/mp4',
                        headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})
