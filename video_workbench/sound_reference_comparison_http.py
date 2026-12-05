"""Authenticated routes for comparing source and synthesized speech."""

from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat

from .sound_pause_http import _play_wav
from .sound_reference_comparison_service import MAX_REFERENCE_TEXT


class TranscriptRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    source_id: str = Field(pattern=r'^[0-9a-f]{32}$')
    candidate_index: int = Field(ge=0, strict=True)
    source_start_seconds: FiniteFloat = Field(ge=0, strict=True)
    source_end_seconds: FiniteFloat = Field(gt=0, strict=True)


class ComparisonRequest(TranscriptRequest):
    request_id: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$')
    text: str = Field(min_length=1, max_length=MAX_REFERENCE_TEXT)
    transcript_source: Literal['platform_subtitles', 'video_subtitles', 'audio_asr'] | None = None


def register_sound_reference_comparison_routes(app, *, comparisons, identity, mutation):
    router = APIRouter(prefix='/sound-learning/reference-comparisons')

    @router.get('')
    def list_comparisons(owner=Depends(identity)):
        return {'comparisons': comparisons.list_comparisons(owner),
                'synthesis_available': comparisons.synthesis_available,
                'transcript_available': comparisons.transcript_available}

    @router.post('/transcript')
    def transcript(body: TranscriptRequest, owner=Depends(mutation)):
        return comparisons.transcript(owner, **body.model_dump())

    @router.post('', status_code=202)
    def submit_comparison(body: ComparisonRequest, owner=Depends(mutation)):
        return comparisons.submit_comparison(owner, **body.model_dump())

    @router.get('/{comparison_id}')
    def get_comparison(comparison_id: str, owner=Depends(identity)):
        return comparisons.get_comparison(owner, comparison_id)

    @router.get('/{comparison_id}/speech')
    def get_speech(comparison_id: str, request: Request, owner=Depends(identity)):
        return _play_wav(comparisons.get_speech(owner, comparison_id), request)

    app.include_router(router, prefix='/api')
    app.include_router(router, prefix='/api/v1')
