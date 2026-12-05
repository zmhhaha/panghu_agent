"""Organizer and authenticated listener routes for pause studies."""

from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat


class _Request(BaseModel):
    model_config = ConfigDict(extra='forbid')


class _IdempotentRequest(_Request):
    request_id: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$')


class StudyRequest(_IdempotentRequest):
    source_id: str = Field(pattern=r'^[0-9a-f]{32}$')
    candidate_index: int = Field(ge=0, strict=True)
    text: str = Field(min_length=1, max_length=1200)
    source_start_seconds: FiniteFloat = Field(ge=0)
    source_end_seconds: FiniteFloat = Field(gt=0)
    question: str = Field(min_length=1, max_length=400)
    expected_answer: str = Field(min_length=1, max_length=400)


class ConfirmationRequest(_IdempotentRequest):
    span_id: str = Field(min_length=1, max_length=128)
    before_anchor: str = Field(min_length=1, max_length=240)
    after_anchor: str = Field(min_length=1, max_length=240)
    boundary_type: str = Field(min_length=1, max_length=80)
    recipe_total_ms: int = Field(gt=0, strict=True)


class TrialRequest(_IdempotentRequest):
    group: Literal['baseline_recipe', 'generic_recipe']


class AnswerRequest(_Request):
    understanding_answer: str = Field(max_length=1000)


class VoteRequest(AnswerRequest):
    naturalness_a: int = Field(ge=1, le=5, strict=True)
    naturalness_b: int = Field(ge=1, le=5, strict=True)
    preference: Literal['a', 'b', 'tie']
    artifact_a: bool = Field(strict=True)
    artifact_b: bool = Field(strict=True)
    comment: str = Field(default='', max_length=2000)


class DecisionRequest(_Request):
    decision: Literal['approve', 'reject']
    reason: str = Field(min_length=1, max_length=2000)


def _play_wav(raw, request):
    from .app import media_response

    response = media_response(raw, request, 'audio/wav', 'sample.wav')
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def register_sound_pause_routes(app, *, studies, identity, mutation, listener_identity, listener_mutation):
    router = APIRouter(prefix='/sound-learning')

    @router.get('/pause-studies')
    def list_studies(source_id: str | None = None, owner=Depends(identity)):
        return {'studies': studies.list_studies(owner, source_id), 'synthesis_available': studies.synthesis_available}

    @router.post('/pause-studies', status_code=202)
    def submit_study(body: StudyRequest, owner=Depends(mutation)):
        return studies.submit_study(owner, **body.model_dump())

    @router.get('/pause-studies/{study_id}')
    def get_study(study_id: str, owner=Depends(identity)):
        return studies.get_study(owner, study_id)

    @router.get('/pause-studies/{study_id}/baseline')
    def baseline(study_id: str, request: Request, owner=Depends(identity)):
        return _play_wav(studies.get_baseline(owner, study_id), request)

    @router.post('/pause-studies/{study_id}/confirm')
    def confirm(study_id: str, body: ConfirmationRequest, owner=Depends(mutation)):
        return studies.confirm(owner, study_id, **body.model_dump())

    @router.post('/pause-studies/{study_id}/trials', status_code=201)
    def create_trial(study_id: str, body: TrialRequest, owner=Depends(mutation)):
        return studies.create_trial(owner, study_id, **body.model_dump())

    @router.post('/pause-studies/{study_id}/decision')
    def decide(study_id: str, body: DecisionRequest, owner=Depends(mutation)):
        return studies.decide(owner, study_id, **body.model_dump())

    @router.get('/pause-trials/{trial_id}')
    def get_trial(trial_id: str, listener=Depends(listener_identity)):
        return studies.get_trial(listener, trial_id)

    @router.get('/pause-trials/{trial_id}/media/{label}')
    def get_trial_media(trial_id: str, label: Literal['a', 'b'], request: Request, listener=Depends(listener_identity)):
        return _play_wav(studies.get_trial_media(listener, trial_id, label), request)

    @router.post('/pause-trials/{trial_id}/answer')
    def answer(trial_id: str, body: AnswerRequest, listener=Depends(listener_mutation)):
        return studies.answer(listener, trial_id, **body.model_dump())

    @router.post('/pause-trials/{trial_id}/vote')
    def vote(trial_id: str, body: VoteRequest, listener=Depends(listener_mutation)):
        return studies.vote(listener, trial_id, **body.model_dump())

    app.include_router(router, prefix='/api')
    app.include_router(router, prefix='/api/v1')
