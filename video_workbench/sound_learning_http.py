"""Authenticated source and evidence routes for sound learning."""

from typing import Literal

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from agent_service.contracts import ServiceError
from .sound_learning_media import MAX_WINDOW_SECONDS, WINDOW_SECONDS


class SubmitSoundSource(BaseModel):
    model_config = ConfigDict(extra='forbid')

    request_id: str = Field(min_length=1, max_length=96)
    source_url: str = Field(min_length=1, max_length=4096)
    targets: list[Literal['narration', 'music', 'sound_effects']] = Field(min_length=1, max_length=3)
    sample_seconds: int = Field(default=WINDOW_SECONDS, ge=WINDOW_SECONDS, le=MAX_WINDOW_SECONDS, strict=True)


def register_sound_learning_routes(app, *, learning, identity, mutation):
    router = APIRouter(prefix='/sound-learning')

    def service():
        if learning is None:
            raise ServiceError('sound_learning_unavailable', 503)
        return learning

    @router.get('/sources')
    def list_sources(owner=Depends(identity)):
        current = service()
        return {'sources': current.list_sources(owner), 'learning_available': current.engine is not None}

    @router.post('/sources', status_code=202)
    def submit_source(body: SubmitSoundSource, owner=Depends(mutation)):
        return service().submit_source(owner, body.request_id, body.source_url, body.targets,
                                       sample_seconds=body.sample_seconds)

    @router.get('/sources/{source_id}')
    def get_source(source_id: str, owner=Depends(identity)):
        return service().get_source(owner, source_id)

    @router.get('/sources/{source_id}/evidence/{filename}')
    def get_evidence(source_id: str, filename: str, owner=Depends(identity)):
        path, media_type = service().get_evidence(owner, source_id, filename)
        return FileResponse(path, media_type=media_type, headers={'Cache-Control': 'private, no-store'})

    @router.get('/skills')
    def list_skills(owner=Depends(identity)):
        return {'skills': service().list_skills(owner)}

    @router.get('/skills/{skill_id}')
    def get_skill(skill_id: str, owner=Depends(identity)):
        return service().get_skill(owner, skill_id)

    app.include_router(router, prefix='/api')
    app.include_router(router, prefix='/api/v1')
