"""Owner-scoped routes for the script and storyboard learning libraries."""
from typing import Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field

from agent_service.contracts import ServiceError


class LibraryRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')


class SubmitSource(LibraryRequest):
    request_id: str = Field(min_length=1, max_length=96)
    url: str = Field(min_length=1, max_length=4096)
    reanalyze: bool = Field(default=False, strict=True)


class SubmitWholeScript(LibraryRequest):
    request_id: str = Field(min_length=1, max_length=96)
    rerun: bool = Field(default=False, strict=True)


class ResumeInterrupted(LibraryRequest):
    request_id: str = Field(min_length=1, max_length=96)
    kind: Literal['sources', 'whole_scripts', 'validations']
    job: str = Field(pattern=r'^[0-9a-f]{32}$')


class BeginValidation(LibraryRequest):
    request_id: str = Field(min_length=1, max_length=96)
    source_id: str = Field(pattern=r'^[0-9a-f]{32}$')
    candidate_id: str = Field(pattern=r'^[0-9a-f]{32}$')
    target_source_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    replace_pinned_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    group_skill_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    new_use_goal: str | None = Field(default=None, min_length=1, max_length=1200)
    visual_experiment: Literal['metaphor', 'camera'] | None = None


class LinkSkillCase(LibraryRequest):
    request_id: str = Field(min_length=1, max_length=96)
    source_id: str = Field(pattern=r'^[0-9a-f]{32}$')
    candidate_id: str = Field(pattern=r'^[0-9a-f]{32}$')


class ReviewValidation(LibraryRequest):
    request_id: str = Field(min_length=1, max_length=96)
    decision: Literal['approve', 'reject']
    reason: str = Field(default='', max_length=2000)


class SearchSkills(LibraryRequest):
    goal: str = Field(min_length=1, max_length=4000)
    limit: int = Field(default=5, ge=1, le=20, strict=True)


class PublishWikiSkill(LibraryRequest):
    request_id: str = Field(min_length=1, max_length=96)
    mode: Literal['full'] = 'full'


class CorrectTranscript(LibraryRequest):
    request_id: str = Field(min_length=1, max_length=96)
    expected_revision: int = Field(ge=1, strict=True)
    segment_id: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1, max_length=4000)
    impact: Literal['wording', 'meaning'] = 'meaning'


class ReviewSkillEvidence(LibraryRequest):
    request_id: str = Field(min_length=1, max_length=96)
    decision: Literal['restore', 'keep_paused']
    expected_transcript_revision: int = Field(ge=1, strict=True)
    reason: str = Field(default='', max_length=2000)


class RecordFeedback(LibraryRequest):
    request_id: str = Field(min_length=1, max_length=96)
    item_id: str = Field(pattern=r'^[0-9a-f]{32}$')
    reason: str = Field(default='', max_length=2000)


def register_narrative_learning_routes(app, *, learning, identity, mutation):
    router = APIRouter(prefix='/learning-libraries/{library}')

    def service():
        if learning is None:
            raise ServiceError('narrative_learning_unavailable', 503)
        return learning

    @router.get('/sources')
    def list_sources(library: str, owner=Depends(identity)):
        current = service()
        return {'sources': current.list_sources(owner, library),
                'learning_available': current.engine is not None,
                'publication_mode': current.publication_mode}

    @router.post('/resume', status_code=202)
    def resume(library: str, body: ResumeInterrupted, owner=Depends(mutation)):
        return service().resume_interrupted(owner, library, body.request_id, body.kind, body.job)

    @router.post('/sources', status_code=202)
    def submit_source(library: str, body: SubmitSource, owner=Depends(mutation)):
        return service().submit_source(owner, library, body.request_id, body.url, reanalyze=body.reanalyze)

    @router.get('/sources/{source_id}')
    def get_source(library: str, source_id: str, owner=Depends(identity)):
        return service().get_source(owner, library, source_id)

    @router.post('/sources/{source_id}/whole-script', status_code=202)
    def submit_whole_script(library: str, source_id: str, body: SubmitWholeScript, owner=Depends(mutation)):
        return service().submit_whole_script(owner, library, body.request_id, source_id, rerun=body.rerun)

    @router.get('/sources/{source_id}/transcript')
    def get_transcript(library: str, source_id: str, revision: int | None = Query(default=None, ge=1),
                       owner=Depends(identity)):
        return service().get_transcript(owner, library, source_id, revision=revision)

    @router.post('/sources/{source_id}/transcript')
    def correct_transcript(library: str, source_id: str, body: CorrectTranscript, owner=Depends(mutation)):
        return service().correct_transcript(owner, library, body.request_id, source_id, body.expected_revision,
                                            body.segment_id, body.text, impact=body.impact)

    @router.get('/validations')
    def list_validations(library: str, owner=Depends(identity)):
        return {'validations': service().list_validations(owner, library)}

    @router.post('/validations', status_code=202)
    def begin_validation(library: str, body: BeginValidation, owner=Depends(mutation)):
        return service().begin_validation(owner, library, body.request_id, body.source_id, body.candidate_id,
                                          target_source_id=body.target_source_id, group_skill_id=body.group_skill_id,
                                          new_use_goal=body.new_use_goal, replace_pinned_id=body.replace_pinned_id,
                                          **({'visual_experiment': body.visual_experiment} if body.visual_experiment else {}))

    @router.get('/validations/{validation_id}')
    def get_validation(library: str, validation_id: str, owner=Depends(identity)):
        return service().get_validation(owner, library, validation_id)

    @router.post('/validations/{validation_id}/review')
    def review_validation(library: str, validation_id: str, body: ReviewValidation, owner=Depends(mutation)):
        return service().review_validation(owner, library, body.request_id, validation_id,
                                           body.decision, reason=body.reason)

    @router.post('/validations/{validation_id}/feedback')
    def record_feedback(library: str, validation_id: str, body: RecordFeedback, owner=Depends(mutation)):
        return service().record_feedback(owner, library, body.request_id, validation_id, body.item_id, reason=body.reason)

    @router.get('/skills')
    def list_skills(library: str, owner=Depends(identity)):
        return {'skills': service().list_skills(owner, library)}

    @router.get('/skills/targets')
    def skill_targets(library: str, q: str = Query(default='', max_length=4000),
                      target: str | None = Query(default=None, min_length=1, max_length=96),
                      release_id: str | None = Query(default=None, pattern=r'^[0-9a-f]{32}$'),
                      owner=Depends(identity)):
        return service().skill_targets(owner, library, q=q, target=target, release_id=release_id)

    @router.get('/wikiskill/releases')
    def list_wikiskill_releases(library: str, owner=Depends(identity)):
        return dict(releases=service().list_wikiskill_releases(owner, library))

    @router.post('/wikiskill/releases', status_code=201)
    def publish_wikiskill(library: str, body: PublishWikiSkill, owner=Depends(mutation)):
        return service().publish_wikiskill(owner, library, body.request_id)

    @router.get('/wikiskill/releases/active')
    def active_wikiskill(library: str, owner=Depends(identity)):
        return dict(release=service().get_wikiskill_release(owner, library))

    @router.get('/wikiskill/releases/{release_id}')
    def read_wikiskill(library: str, release_id: str, owner=Depends(identity)):
        return service().get_wikiskill_release(owner, library, release_id)

    @router.get('/wikiskill/releases/{release_id}/techniques/{skill_id}/SKILL.md')
    def read_wikiskill_technique(library: str, release_id: str, skill_id: str, owner=Depends(identity)):
        release = service().get_wikiskill_release(owner, library, release_id)
        technique = next((row for row in release['content']['techniques'] if row['id'] == skill_id), None)
        if technique is None:
            raise ServiceError('narrative_learning_record_not_found', 404)
        return PlainTextResponse(technique['files']['SKILL.md'], media_type='text/markdown')

    @router.post('/skills/{skill_id}/cases')
    def link_skill_case(library: str, skill_id: str, body: LinkSkillCase, owner=Depends(mutation)):
        return service().link_skill_case(owner, library, body.request_id, skill_id,
                                         body.source_id, body.candidate_id)

    @router.post('/skills/search')
    def search_skills(library: str, body: SearchSkills, owner=Depends(identity)):
        return {'skills': service().search_skills(owner, library, body.goal, limit=body.limit)}

    @router.get('/skills/{skill_id}/SKILL.md')
    def download_skill(library: str, skill_id: str, owner=Depends(identity)):
        return PlainTextResponse(service().published_markdown(owner, library, skill_id), media_type='text/markdown',
                                 headers={'Content-Disposition': 'attachment; filename="SKILL.md"'})

    @router.post('/skills/{skill_id}/recheck')
    def review_skill_evidence(library: str, skill_id: str, body: ReviewSkillEvidence, owner=Depends(mutation)):
        return service().review_skill_evidence(owner, library, body.request_id, skill_id, body.decision,
                                               body.expected_transcript_revision, reason=body.reason)

    app.include_router(router, prefix='/api')
    app.include_router(router, prefix='/api/v1')
