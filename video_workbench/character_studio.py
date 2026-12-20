"""Separate pixel art and performance commissions with independent visual review."""
import json
from hashlib import sha256
from uuid import uuid4

from agent_service.contracts import ServiceError, digest
from . import character_acting as acting, character_art as art, character_rig as rig, character_style as style
from .character_author import _model, _needs_redraw, _review
from .character_pixel_media import art_sheet, sample_frames
from .character_rehearsal import render_rehearsal
from .production_layers import require


def design_artwork(brief, index, *, base=None, feedback=None, previous=None, client=None):
    return _commission(brief, index, base, feedback, previous, client, False)


def perform_artwork(brief, index, *, base, feedback=None, previous=None, client=None, story_action=None):
    require(base and base.get('kind') in ('artwork', 'performance'), 'character_approval_required', 409)
    require(base['kind'] == 'performance' or base['review']['passed'] and base['geometry']['passed'],
            'character_approval_required', 409)
    if story_action is None:
        story_action = base.get('story_action')
    require(story_action is None or type(story_action) is str and story_action.strip()
            and len(story_action) <= 1600, 'character_brief_invalid', 422)
    return _commission(brief, index, base, feedback, previous, client, True, story_action)


def _commission(brief, index, base, feedback, previous, client, performance, story_action=None):
    kind = 'performance' if performance else 'artwork'
    task = dict(brief=brief, candidate=index+1)
    image = None
    if previous:
        task['other_design'] = previous
    if base:
        image = base['poster']
        require(sha256(image).hexdigest() == base['poster_sha256']
                and digest(base['design']) == base['design_sha256'], 'character_snapshot_changed', 409)
        task.update(previous_design=base['design'], feedback=feedback)
    if performance:
        original = art.validate_artwork({k: v for k,v in base['design'].items() if k != 'acting'})
        # A restart onto a different painter must not silently redraw approved art.
        require(sha256(rig.compile_module(base['design']).encode()).hexdigest()
                == base['geometry']['module_sha256'], 'character_snapshot_changed', 409)
    author_prompt = acting.ACTING_PROMPT if performance else art.PROMPT
    review_prompt = acting.ACTING_REVIEW if performance else acting.ART_REVIEW
    if story_action:
        from . import character_story
        author_prompt, review_prompt = character_story.PROMPT, character_story.REVIEW
        task.update(story_action=story_action, reach=character_story.dimensions(original['proportions']))
    calls, attempts = [], []
    model = client
    plan = base.get('style_plan') if base else None
    if not performance and getattr(model, 'style_stage', False):
        if not plan:
            plan = style.plan(model, task, calls)
        author_prompt += style.DRAW
    if plan:
        task['style_plan'] = plan
    # One syntax correction must not consume the only visual redraw.
    format_fixed = False
    try:
        while len(attempts) < 2:
            revision = len(attempts)
            try:
                value = _model(model, kind, author_prompt, task, image, calls)
                if performance:
                    design = dict(original, acting=acting.validate_acting(value))
                    require(('motion' in design['acting']) == bool(story_action),
                            'character_acting_invalid_motion', 422)
                    if story_action:
                        rig.rehearsal_code(design)
                else:
                    design = art.validate_authored(value)
                    if plan:
                        style.check_art(design, plan)
                    if previous:
                        require(design['art']['head'] != previous['art']['head']
                                and design['art']['body'] != previous['art']['body'],
                                'character_design_duplicate', 422)
            except (json.JSONDecodeError, ServiceError) as exc:
                if format_fixed or getattr(exc,'status',422) != 422:
                    raise
                format_fixed = True
                task['format_feedback'] = getattr(exc,'code','invalid_json')
                if task['format_feedback'] in ('character_art_invalid_count','character_art_invalid_drawing_budget'):
                    task['format_hint'] = 'Reduce tile size and redundant overlaps. Keep the connected light and shadow masses.'
                continue

            if performance:
                geometry = rig.geometry_report(design)
                image, video = render_rehearsal(design)
                source = rig.compile_module(design).encode()
                review_input = dict(brief=brief, feedback=feedback, frames=sample_frames(design))
                if story_action:
                    review_input.update(story_action=story_action, contact_frames=geometry['contact_frames'])
            else:
                image, video, source = art_sheet(design), b'', b''
                geometry = dict(scope='artwork_preflight', passed=True,
                                module_sha256=sha256(rig.compile_module(design).encode()).hexdigest())
                review_input = dict(brief=brief, feedback=feedback)
            if plan:
                review_input['style_plan'] = plan
            review_input['pixel_actor'] = True
            review = _review(_model(model, 'performance-review' if performance else 'art-review', review_prompt, review_input, image, calls))
            candidate = dict(kind=kind, id=uuid4().hex, label=('表演试演' if performance else '原画 '+'AB'[index]),
                             design=design, design_sha256=digest(design), geometry=geometry,
                             poster=image, poster_sha256=sha256(image).hexdigest(),
                             video=video, video_sha256=sha256(video).hexdigest(),
                             source=source, source_sha256=sha256(source).hexdigest(),
                             review=review, revisions=revision)
            if plan:
                candidate.update(style_plan=plan, style_sha256=digest(plan))
            if not performance:
                candidate['drawing_program'] = value
            if story_action:
                candidate.update(story_action=story_action, label='剧情试演')
            attempts.append(candidate)
            if not _needs_redraw(review, geometry):
                break
            task.pop('format_feedback', None)
            task.pop('format_hint', None)
            task.update(previous_design=design if performance else value, review=review, geometry=geometry)
    except (json.JSONDecodeError, ServiceError) as exc:
        if not attempts:
            raise
        attempts[-1]['repair_error'] = getattr(exc, 'code', 'character_revision_failed')
    result = attempts[-1]
    result['calls'] = calls
    result['history'] = [{k: v for k,v in row.items() if k not in ('poster','video','source')}
                         for row in attempts[:-1]]
    return result
