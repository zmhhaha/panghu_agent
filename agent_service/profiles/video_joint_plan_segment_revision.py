"""Opt-in segment editing and host assembly of a partial technical delivery."""
from copy import deepcopy

from ..contracts import digest
from .video_explanation_contract import _require


PARTIAL_MODE = 'segment-restructure.v1'
STORYBOARD_GUIDANCE = (
    '\nThis request explicitly authorizes adding, deleting, reordering, splitting and merging shots '
    'inside feedback.segment_id, including their windows. Keep all other segments byte-for-byte. '
    'Keep the frozen recording, word anchors, required events, segment length, entry/exit boundary '
    'states and global direction guide/lead. Shot IDs are globally unique; never borrow an ID '
    'from another segment. Required events are in binding.segment_revision.required_events; '
    'each event must remain within a shot containing its original narration range and time. '
    'Events survive even if their former shot is merged. Choose the creative solution yourself.'
)
TECHNICAL_GUIDANCE = (
    '\nSegment-only delivery: return shot_selections and scene_groups ONLY for '
    'technical_revision_source.affected_segment_ids. Do not copy or regenerate other segments. '
    'Keep the usual result envelope and current evidence digest; skill_decisions describe only '
    'new target work. Keep direction_work from the frozen source. The host assembles all frozen '
    'other segments and revalidates the full plan. Required events and all recording anchors stay fixed.'
)
PROMPT_SHA256S = dict(storyboard=digest(STORYBOARD_GUIDANCE), technical=digest(TECHNICAL_GUIDANCE))


def is_restructure(revision):
    return revision.get('restructure_segment') is True


def required_events(board, segment):
    return [dict(source_shot_id=s['shot_id'], cue=deepcopy(s['cue']),
                 visual_relation=s['visual_relation'])
            for s in board['shots'] if s['segment_id'] == segment]


def validate_segment_storyboard(previous, revised, segment, events=None):
    code = 'joint_plan_refinement_outside_target'
    before, after = previous['shots'], revised['shots']
    outside = lambda rows: [s for s in rows if s['segment_id'] != segment]
    _require(outside(before) == outside(after), code)
    old = [s for s in before if s['segment_id'] == segment]
    new = [s for s in after if s['segment_id'] == segment]
    _require(old and new, code)
    other_ids = {s['shot_id'] for s in before if s['segment_id'] != segment}
    _require(not other_ids.intersection(s['shot_id'] for s in new), code)
    for field in set(previous) | set(revised):
        if field not in {'shots', 'direction', 'wikiskill_uses'}:
            _require(previous.get(field) == revised.get(field), code)
    _require(outside(previous.get('wikiskill_uses', [])) == outside(revised.get('wikiskill_uses', [])), code)
    if 'entry_state' in old[0]:
        _require(old[0]['entry_state'] == new[0]['entry_state']
                 and old[0]['change_reason'] == new[0]['change_reason']
                 and old[-1]['exit_state'] == new[-1]['exit_state'], code)
    if 'direction' in previous:
        old_ids, new_ids = {s['shot_id'] for s in old}, {s['shot_id'] for s in new}
        p, r = previous['direction'], revised.get('direction', {})
        _require(p['guide'] == r.get('guide') and p['lead'] == r.get('lead')
                 and [s for s in p['shots'] if s['shot_id'] not in old_ids]
                 == [s for s in r.get('shots', []) if s['shot_id'] not in new_ids], code)
    for event in events if events is not None else required_events(previous, segment):
        cue = event['cue']
        _require(all(s['cue'] == cue for s in new if s['cue']['id'] == cue['id']),
                 'joint_plan_segment_required_event_lost')
        _require(any(s['start_seconds'] <= cue['at_seconds'] < s['end_seconds']
                     and s['narration_start'] <= cue['start'] < cue['end'] <= s['narration_end']
                     for s in new), 'joint_plan_segment_required_event_lost')


def assemble_technical(result, document, *, partial_only=False):
    """Accept an exact target-only result, then copy the host-frozen outside rows."""
    source = document.get('technical_revision_source', {})
    if source.get('mode') != PARTIAL_MODE:
        return result
    board = document['creative_result']['stages'][2]['result']
    target = set(source['affected_segment_ids'])
    ids = [s['shot_id'] for s in board['shots'] if s['segment_id'] in target]
    frozen_ids = {s['shot_id'] for s in source['shot_selections']}
    _require(type(result) is dict and type(result.get('shot_selections')) is list
             and all(type(r) is dict and type(r.get('shot_id')) is str for r in result['shot_selections'])
             and type(result.get('scene_groups')) is list
             and all(type(g) is dict and type(g.get('shot_ids')) is list and g['shot_ids']
                     and all(type(i) is str for i in g['shot_ids']) for g in result['scene_groups'])
             and type(result.get('skill_decisions')) is list
             and all(type(r) is dict and type(r.get('shot_ids')) is list
                     and all(type(i) is str for i in r['shot_ids'])
                     and type(r.get('package_sha256')) is str and type(r.get('action')) is str
                     for r in result['skill_decisions']), 'joint_plan_segment_technical_scope_invalid')
    if 'direction_work' in source:
        _require(result.get('direction_work') == source['direction_work'], 'joint_plan_refinement_outside_target')
    if not partial_only and type(result) is dict and type(result.get('shot_selections')) is list and frozen_ids.intersection(
            r.get('shot_id') for r in result['shot_selections']):
        _require([r for r in result['shot_selections'] if r.get('shot_id') in frozen_ids]
                 == source['shot_selections']
                 and [g for g in result['scene_groups'] if frozen_ids.intersection(g['shot_ids'])]
                 == source['scene_groups']
                 and [dict(r, shot_ids=[i for i in r['shot_ids'] if i in frozen_ids])
                      for r in result['skill_decisions'] if frozen_ids.intersection(r['shot_ids'])]
                 == source['skill_decisions'], 'joint_plan_refinement_outside_target')
        return result
    _require(type(result) is dict and type(result.get('shot_selections')) is list
             and [s.get('shot_id') for s in result['shot_selections']] == ids
             and type(result.get('scene_groups')) is list
             and all(type(g) is dict and type(g.get('shot_ids')) is list
                     and g['shot_ids'] and set(g['shot_ids']) <= set(ids) for g in result['scene_groups']),
             'joint_plan_segment_technical_scope_invalid')
    merged = deepcopy(result)
    selections = {r['shot_id']: r for r in [*source['shot_selections'], *result['shot_selections']]}
    merged['shot_selections'] = [deepcopy(selections[s['shot_id']]) for s in board['shots']]
    groups = {g['shot_ids'][0]: g for g in [*source['scene_groups'], *result['scene_groups']]}
    merged['scene_groups'] = [deepcopy(groups[s['shot_id']]) for s in board['shots'] if s['shot_id'] in groups]
    _require(not frozen_ids.intersection(ids), 'joint_plan_segment_technical_scope_invalid')
    decisions = deepcopy(source['skill_decisions'])
    packages = {r['package_sha256']: r for r in decisions}
    for row in result['skill_decisions']:
        _require(set(row['shot_ids']) <= set(ids), 'joint_plan_segment_technical_scope_invalid')
        if row['package_sha256'] in packages:
            existing = packages[row['package_sha256']]
            _require(row['action'] == existing['action'], 'joint_plan_segment_skill_conflict')
            existing['shot_ids'] += row['shot_ids']
        else:
            decisions.append(deepcopy(row))
    merged['skill_decisions'] = decisions
    return merged


def frozen_case_packages(document):
    source = document.get('technical_revision_source', {})
    if source.get('mode') != PARTIAL_MODE:
        return set()
    return ({o['case_package_sha256'] for g in source['scene_groups'] for o in g['options']
             if o.get('case_package_sha256')}
            | {r['package_sha256'] for r in source['skill_decisions']})
