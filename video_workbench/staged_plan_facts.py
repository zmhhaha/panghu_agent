"""Resolve staged candidate sources and bind semantic fact confirmations."""
from copy import deepcopy
from itertools import groupby

from agent_service.contracts import ServiceError, digest


FACT_REVIEW_SCHEMA = 'video.staged-plan-fact-review.v1'
FACT_CONTENT_FIELDS = (
    'title', 'key_points', 'narration', 'pronunciation', 'visual_description', 'visual_steps',
    'communication_objective', 'expression', 'spatial_review', 'delivery_note',
)
REVIEW_BASES = {'human', 'editorial'}
LOCKED_FACT_KINDS = {'fact', 'term', 'quote'}


def _frozen_sources(planning_input):
    project = planning_input['project']['script']
    sources = [(dict(kind='project_script', source_sha256=digest(project)), project)]
    for scene in planning_input['scenes']:
        narration = scene['narration']
        sources.append((dict(kind='source_scene_narration', scene_id=scene['scene_id'],
                             source_sha256=digest(narration)), narration))
    return sources


def _locate_quote(quote, sources, preferred_scene_ids):
    # Prefer an explicitly linked original scene. Retain a deterministic locator
    # when a quote occurs more than once in the same source.
    ordered = sorted(sources, key=lambda source: source[0].get('scene_id') not in preferred_scene_ids)
    for source, text in ordered:
        start = text.find(quote)
        if start >= 0:
            return dict(source, start=start, end=start + len(quote))
    raise ServiceError('joint_plan_fact_source_not_found', 422)


def _coverage_hint(scenes, quote):
    narration = any(quote in scene.get('narration', '') for scene in scenes)
    visual = any(quote in text for scene in scenes
                 for text in (scene.get('visual_description', ''), *scene.get('visual_steps', ())))
    if narration and visual:
        return 'narration_and_visual'
    if narration:
        return 'narration'
    if visual:
        return 'visual'
    return 'segment_review'


def _bindings_sha256(facts):
    return digest([dict(id=fact['id'], binding_sha256=fact['binding_sha256']) for fact in facts])


def _fact_binding_sha256(fact):
    return digest({key: value for key, value in fact.items() if key not in {'binding_sha256', 'confirmation'}})


def _current_review(review):
    if not review or review.get('schema') != FACT_REVIEW_SCHEMA or not review.get('facts'):
        return False
    facts = review['facts']
    return (review['review_sha256'] == _bindings_sha256(facts)
            and all(fact['binding_sha256'] == _fact_binding_sha256(fact) for fact in facts))


def _confirmed(fact):
    approval = fact.get('confirmation') or {}
    return (approval.get('basis') in REVIEW_BASES
            and approval.get('binding_sha256') == fact['binding_sha256'])


def staged_facts_confirmed(review):
    """The shared adoption and resource-planning predicate."""
    return _current_review(review) and all(map(_confirmed, review['facts']))


def _locked_facts_by_quote(rows, sources):
    """Bind optional confirmed brief locks to their exact ranges before review."""
    if type(rows) is not list or len(rows) > 192:
        raise ServiceError('joint_plan_locked_facts_invalid', 422)
    by_quote, seen = {}, set()
    source_by_id = {(source['kind'], source.get('scene_id')): (source, text) for source, text in sources}
    for row in rows:
        required = {'id', 'quote', 'source'}
        if type(row) is not dict or not required <= set(row) <= required | {'kind', 'statement'}:
            raise ServiceError('joint_plan_locked_facts_invalid', 422)
        identifier, quote, locator = (row[key] for key in ('id', 'quote', 'source'))
        kind, statement = row.get('kind', 'fact'), row.get('statement')
        if (type(identifier) is not str or not identifier.strip() or len(identifier) > 100 or identifier in seen
                or type(quote) is not str or not quote.strip() or len(quote) > 4000
                or type(kind) is not str or kind not in LOCKED_FACT_KINDS
                or ('statement' in row and (type(statement) is not str or not statement.strip() or len(statement) > 1200))):
            raise ServiceError('joint_plan_locked_facts_invalid', 422)
        seen.add(identifier)
        if type(locator) is not dict or set(locator) not in (
                {'kind', 'start', 'end'}, {'kind', 'scene_id', 'start', 'end'}):
            raise ServiceError('joint_plan_locked_facts_invalid', 422)
        start, end = locator['start'], locator['end']
        source_kind, scene_id = locator['kind'], locator.get('scene_id')
        if (type(start) is not int or type(end) is not int or not 0 <= start < end
                or type(source_kind) is not str or ('scene_id' in locator and type(scene_id) is not str)):
            raise ServiceError('joint_plan_locked_facts_invalid', 422)
        actual, source_text = source_by_id.get((source_kind, scene_id), ({}, ''))
        if end > len(source_text) or source_text[start:end] != quote:
            raise ServiceError('joint_plan_locked_fact_source_mismatch', 422)
        locked = dict(id=identifier, kind=kind, source=dict(actual, start=start, end=end))
        if statement is not None:
            locked['statement'] = statement
        by_quote.setdefault(quote, []).append(locked)
    return by_quote, seen


def _segment_scene_groups(segments, scenes, scene_adaptation):
    code = 'joint_plan_fact_coverage_mismatch'
    segment_ids = [segment['segment_id'] for segment in segments]
    scene_ids = [scene['segment_id'] for scene in scenes]
    if scene_adaptation is None:
        if scene_ids != segment_ids:
            raise ServiceError(code, 422)
        return [[scene] for scene in scenes]
    mapping = scene_adaptation.get('scenes') if type(scene_adaptation) is dict else None
    if type(mapping) is not list or len(mapping) != len(scenes) or len(set(scene_ids)) != len(scene_ids):
        raise ServiceError(code, 422)
    for order, (row, scene_id) in enumerate(zip(mapping, scene_ids, strict=True)):
        if (type(row) is not dict or row.get('scene_segment_id') != scene_id
                or type(row.get('segment_id')) is not str or type(row.get('order')) is not int
                or row['order'] != order):
            raise ServiceError(code, 422)
    groups = [(segment_id, [scene for _, scene in group]) for segment_id, group
              in groupby(zip(mapping, scenes, strict=True), key=lambda pair: pair[0]['segment_id'])]
    if [segment_id for segment_id, _ in groups] != segment_ids:
        raise ServiceError(code, 422)
    return [group for _, group in groups]


def _segment_content_sha256(segment_id, scenes):
    contents = [{key: scene[key] for key in FACT_CONTENT_FIELDS if key in scene} for scene in scenes]
    if len(scenes) == 1 and scenes[0]['segment_id'] == segment_id:
        return digest(contents[0])
    return digest([dict(scene_segment_id=scene['segment_id'], content=content)
                   for scene, content in zip(scenes, contents, strict=True)])


def validate_staged_fact_locks(planning_input, locked_facts):
    _locked_facts_by_quote(locked_facts, _frozen_sources(planning_input))


def build_staged_fact_review(planning_input, creative_result, result, *, previous=None, locked_facts=None,
                             scene_adaptation=None):
    """Derive fact review items from the already validated creative and final draft."""
    script, = [step['result'] for step in creative_result['stages'] if step['step'] == 'script']
    segments = script['segments']
    scene_groups = _segment_scene_groups(segments, result['scenes'], scene_adaptation)
    sources = _frozen_sources(planning_input)
    locks, missing_locks = _locked_facts_by_quote(locked_facts, sources) if locked_facts is not None else ({}, set())
    prior = {fact['id']: fact for fact in previous['facts']} if _current_review(previous) else {}
    facts = []
    for segment, scenes in zip(segments, scene_groups, strict=True):
        if any(segment[key] != scene[key] for scene in scenes for key in ('source_quotes', 'source_scene_ids')):
            raise ServiceError('joint_plan_fact_coverage_mismatch', 422)
        content_sha256 = _segment_content_sha256(segment['segment_id'], scenes)
        preferred = set(segment['source_scene_ids'])
        for quote in dict.fromkeys(segment['source_quotes']):
            carrier = _coverage_hint(scenes, quote)
            assigned_locks = [row for row in locks.get(quote, ()) if row['id'] in missing_locks
                              and (row['kind'] == 'fact' or carrier != 'segment_review')]
            for lock in assigned_locks or [None]:
                fact = dict(segment_id=segment['segment_id'], quote=quote,
                            content_sha256=content_sha256, carrier=carrier)
                identity = dict(segment_id=segment['segment_id'], quote=quote)
                if lock is None:
                    fact['sources'] = [_locate_quote(quote, sources, preferred)]
                else:
                    fact['sources'] = [lock['source']]
                    fact['locked_fact'] = {key: value for key, value in lock.items() if key != 'source'}
                    identity['locked_fact_id'] = lock['id']
                    missing_locks.discard(lock['id'])
                fact['id'] = digest(identity)
                fact['binding_sha256'] = _fact_binding_sha256(fact)
                old = prior.get(fact['id'])
                if old and old['binding_sha256'] == fact['binding_sha256'] and _confirmed(old):
                    fact['confirmation'] = deepcopy(old['confirmation'])
                facts.append(fact)
    if missing_locks:
        raise ServiceError('joint_plan_locked_fact_uncovered', 422)
    review = dict(schema=FACT_REVIEW_SCHEMA, review_sha256=_bindings_sha256(facts), facts=facts)
    review['status'] = 'confirmed' if staged_facts_confirmed(review) else 'pending'
    return review


def confirm_staged_facts(review, expected_review_sha256, fact_ids, *, basis, confirmed_at):
    """Confirm the selected fact bindings and retain any completed prior confirmations."""
    if not _current_review(review) or expected_review_sha256 != review['review_sha256']:
        raise ServiceError('joint_plan_fact_review_conflict', 409)
    if (type(basis) is not str or basis not in REVIEW_BASES or type(confirmed_at) not in (float, int)
            or not 0 < confirmed_at < float('inf')
            or type(fact_ids) is not list or not fact_ids
            or not all(type(identifier) is str for identifier in fact_ids)
            or len(fact_ids) != len(set(fact_ids))):
        raise ServiceError('joint_plan_fact_confirmation_invalid', 422)
    identifiers = set(fact_ids)
    if not identifiers <= {fact['id'] for fact in review['facts']}:
        raise ServiceError('joint_plan_fact_review_conflict', 409)
    checked = deepcopy(review)
    for fact in checked['facts']:
        if fact['id'] in identifiers and not _confirmed(fact):
            fact['confirmation'] = dict(basis=basis, confirmed_at=confirmed_at,
                                        binding_sha256=fact['binding_sha256'])
    checked['status'] = 'confirmed' if staged_facts_confirmed(checked) else 'pending'
    return checked
