"""Freeze owner-scoped, evidence-backed sound references for staged planning."""
from collections import Counter
from hashlib import file_digest
import re

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_explanation_contract import _text as _validate_text
from agent_service.profiles.video_references import strip_reference_urls

from .narrative_learning_service import _search_terms
from .sound_pause_audio import MAX_RECIPE_PAUSE_MS, MIN_QUIET_MS


LIBRARIES = {'narration': 'sound_narration', 'music': 'sound_music', 'sound_effects': 'sound_effects'}
MAX_PER_LIBRARY = 2
_HEX_ID = re.compile(r'[0-9a-f]{32}')
_SHA256 = re.compile(r'[0-9a-f]{64}')
_EVIDENCE_PATH = '/api/v1/sound-learning/sources/{source_id}/evidence/'
_INLINE_EVIDENCE_PATH = re.compile(r'/api/(?:v1/)?sound-learning/\S+')


def _text(value, budget):
    if not isinstance(value, str):
        return ''
    value = _INLINE_EVIDENCE_PATH.sub('', strip_reference_urls(value))
    value = ' '.join(value.split())[:budget].strip()
    try:
        _validate_text(value, budget, empty=True, prose=True)
    except ServiceError:
        return ''
    return value


def _source(skill):
    source_id, target, index = (skill[key] for key in ('source_id', 'target', 'candidate_index'))
    title, technique = _text(skill['title'], 160), _text(skill['description'], 1200)
    source = dict(source_id=source_id, candidate_index=index, start_seconds=skill['start_seconds'],
                  end_seconds=skill['end_seconds'])
    source['origin_sha256'] = digest(dict(source, target=target, title=title, technique=technique))
    return title, technique, source


def _clip_receipt(owner, sound_learning, source_id, clip, hashes):
    if not clip:
        return None
    prefix = _EVIDENCE_PATH.format(source_id=source_id)
    url = clip.get('media_url', '')
    if not isinstance(url, str) or not url.startswith(prefix):
        return None
    filename = url[len(prefix):]
    key = (source_id, filename)
    if key not in hashes:
        try:
            path, _ = sound_learning.get_evidence(owner, source_id, filename)
            with path.open('rb') as stream:
                hashes[key] = file_digest(stream, 'sha256').hexdigest()
        except ServiceError as error:
            if error.status != 404:
                raise
            hashes[key] = None
        except FileNotFoundError:
            hashes[key] = None
    if hashes[key] is None:
        return None
    return dict(start_seconds=clip['start_seconds'], end_seconds=clip['end_seconds'], sha256=hashes[key])


def _approved_pause(study):
    decision = study.get('decision') or {}
    confirmation = study.get('confirmation') or {}
    measurements = (study.get('measurements') or {}).get('recipe') or {}
    recipe_sha = measurements.get('wav_sha256', '')
    duration = confirmation.get('recipe_total_ms')
    boundary = _text(confirmation.get('boundary_type'), 80)
    if (study.get('state') != 'ready' or decision.get('decision') != 'approve'
            or not decision.get('primary_trial_ids') or not boundary
            or type(duration) is not int or not MIN_QUIET_MS <= duration <= MAX_RECIPE_PAUSE_MS
            or not isinstance(recipe_sha, str) or not _SHA256.fullmatch(recipe_sha)):
        return None
    return dict(study_id=study['id'], recipe_total_ms=duration, boundary_type=boundary,
                recipe_wav_sha256=recipe_sha)


def _recipe_fields(study, approved):
    synthesis = study.get('synthesis') or {}
    original = {}
    for key in ('model', 'voice'):
        if text := _text(synthesis.get(key), 200):
            original[key] = text
    for key in ('input_sha256', 'wav_sha256'):
        sha = synthesis.get(key, '')
        if isinstance(sha, str) and _SHA256.fullmatch(sha):
            original[key] = sha
    receipt = dict(approved, approved_at=study['decision']['decided_at'],
                   start_seconds=study['source_start_seconds'], end_seconds=study['source_end_seconds'])
    if original:
        receipt['synthesis'] = original
    receipt['study_sha256'] = digest(dict(receipt, source_id=study['source_id'],
                                         candidate_index=study['candidate_index']))
    return receipt


def _relevance(title, technique, goal, context):
    title_terms = _search_terms(title)
    technique_terms = _search_terms(technique)
    return (4 * len(goal & title_terms) + 2 * len(goal & technique_terms)
            + len(context & (title_terms | technique_terms)))


def freeze_staged_sound_references(owner, sound_learning, pause_studies, planning_input):
    """Choose up to two references per sound library and bind their evidence."""
    if sound_learning is None:
        return []
    project, brief = planning_input.get('project', {}), planning_input.get('brief', {})
    goal = _search_terms(' '.join(_text(part, 4000) for part in
        (brief.get('goal'), planning_input.get('instruction'), project.get('title'))))
    context = _search_terms(' '.join(_text(part, 4000) for part in
        (project.get('script'), project.get('style'))))
    candidates = [(skill, None, None) for skill in sound_learning.list_skills(owner) if skill.get('evidence')]
    if pause_studies is not None:
        for study in pause_studies.list_studies(owner):
            approved = _approved_pause(study)
            if approved is None:
                continue
            source_id, index = study['source_id'], study['candidate_index']
            try:
                skill = sound_learning.get_skill(owner, f'{source_id}-narration-{index}')
            except ServiceError as error:
                if error.status != 404:
                    raise
                continue
            candidates.append((skill, study, approved))

    ranked = []
    for skill, study, approved in candidates:
        if not _HEX_ID.fullmatch(skill['source_id']):
            continue
        title, technique, evidence = _source(skill)
        if not title or not technique:
            continue
        if approved is not None:
            evidence.update(state='approved_pause_study', **_recipe_fields(study, approved))
            technique = (f"已通过对照的旁白停顿。边界类型为「{approved['boundary_type']}」，"
                         f"停顿总时长 {approved['recipe_total_ms']} 毫秒。{technique}")[:1200]
            identifier = 'pause-' + approved['study_id']
            clip = (study.get('source_observation') or {}).get('evidence')
        else:
            evidence['state'] = 'source_observation'
            identifier = skill['id']
            clip = skill['evidence']
        score = _relevance(title, technique, goal, context)
        ranked.append((score, approved is not None, skill['id'], identifier, LIBRARIES[skill['target']],
                       title, technique, evidence, clip))

    counts, hashes, seen, rows = Counter(), {}, set(), []
    for _, approved, skill_id, identifier, library, title, technique, evidence, clip in sorted(
            ranked, key=lambda candidate: (-candidate[0], -candidate[1], candidate[3])):
        if counts[library] >= MAX_PER_LIBRARY or skill_id in seen:
            continue
        clip_receipt = _clip_receipt(owner, sound_learning, evidence['source_id'], clip, hashes)
        if clip_receipt is None and not approved:
            continue
        if clip_receipt is not None:
            evidence['clip'] = clip_receipt
        row = dict(id=identifier, library=library, title=title, technique=technique, evidence=evidence)
        rows.append(dict(row, sha256=digest(row)))
        counts[library] += 1
        seen.add(skill_id)
    return rows
