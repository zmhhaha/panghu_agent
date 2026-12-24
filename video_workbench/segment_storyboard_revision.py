"""Freeze recording custody and technical results for one explicit segment edit."""
from copy import deepcopy

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_joint_plan_segment_revision import PARTIAL_MODE, PROMPT_SHA256S, required_events


def prepare(db, plans, op, parent, version):
    from . import candidate_recording
    segment = op['staged_revision']['segment_id']
    original = parent['staged']
    state = original.get('recording_first', {})
    if state.get('status') != 'confirmed' or not original.get('recording_timeline'):
        raise ServiceError('joint_plan_segment_recording_required', 409)
    candidate_recording.for_adoption(db, parent, op['owner'], op['project_id'])
    board = original['creative_result']['stages'][2]['result']
    events = required_events(board, segment)
    previous_lock = original['binding'].get('segment_revision') or {}
    inherited = deepcopy(previous_lock.get('inherited_segments', []))
    if previous_lock:
        inherited.append({k: deepcopy(v) for k, v in previous_lock.items() if k != 'inherited_segments'})
    retained = []
    for lock in inherited:
        if lock['segment_id'] == segment:
            existing = {row['cue']['id']: row for row in events}
            for event in lock['required_events']:
                # An old event's meaning and clock remain authoritative even
                # when its former shot no longer exists in the next board.
                existing[event['cue']['id']] = event
            events = list(existing.values())
        else:
            retained.append(lock)
    op['staged']['binding']['segment_revision'] = dict(segment_id=segment,
        parent_version_id=version['id'], parent_draft_sha256=version['staged_adaptation']['draft_sha256'],
        recording_timeline_sha256=state['timeline_sha256'], required_events=events,
        inherited_segments=retained, prompt_sha256s=deepcopy(PROMPT_SHA256S))
    op['staged']['recording_first'] = deepcopy(state)
    op['staged']['recording_timeline'] = deepcopy(original['recording_timeline'])
    op['staged']['independent']['steps'] = {row['step']: dict(status='confirmed', stage=deepcopy(row))
        for row in original['creative_result']['stages'][:2]}
    candidate_recording.reuse_visual_timeline(db, op, original)
    op['staged']['independent']['steps'] = {}
    # This receipt is independently checked by require_writing, rather than
    # allowing a new visual candidate to claim an old writing approval.
    if 'script_editorial_skill' in parent:
        op['script_review'] = deepcopy(parent['script_review'])
        op['reviewed_writing'] = deepcopy(parent.get('reviewed_writing') or dict(
            operation_id=parent['id'], input_sha256=parent['input_binding_sha256'],
            planning_input_sha256=digest(parent['document']),
            visual_style=original['creative_result']['stages'][0]['result']['visual_style']))


def technical_source(plans, version, segment):
    source = plans._technical_revision_source(version, affected_segments=[segment])
    stable = {r['shot_id'] for r in source['shot_selections']}
    key_shots = {r['shot_id'] for r in version['staged_adaptation']['mapping']['storyboard_shots']
                 if r['technique_priority'] == 'key'}
    groups = version['staged_adaptation']['mapping']['scenes']
    shots_by_scene = {r['scene_segment_id']: r['shot_ids'] for r in groups}
    decisions = []
    for row in version['result'].get('skill_decisions', []):
        ids = [shot for scene in row['segment_ids'] for shot in shots_by_scene[scene]
               if shot in stable and shot in key_shots]
        if ids:
            decisions.append(dict(package_sha256=row['package_sha256'], action=row['action'],
                                  reason=row['reason'], shot_ids=ids))
    source.update(mode=PARTIAL_MODE, skill_decisions=decisions,
        parent_version_id=version['id'], parent_result_sha256=digest(version['result']),
        parent_draft_sha256=version['staged_adaptation']['draft_sha256'])
    if version.get('direction'):
        source['direction_work'] = {k: version['direction'][k] for k in ('depth', 'reason')}
    if version.get('skill_tool_evidence'):
        source['parent_skill_tool_evidence_sha256'] = digest(version['skill_tool_evidence'])
    source['sha256'] = digest(source)
    return source


def event_instruction(run, index):
    root = run.get('frozen', {}).get('joint_plan', {}).get('segment_revision')
    if not root:
        return ''
    adaptation = run['frozen']['joint_plan']['scene_adaptation']
    group = next(r for r in adaptation['scenes'] if r['project_scene_id'] == run['items'][index]['scene_id'])
    revision = next((r for r in [root, *root.get('inherited_segments', [])]
                     if group['segment_id'] == r['segment_id']), None)
    if revision is None:
        return ''
    import json
    return ('Preserve these required events from the frozen parent, including their exact recording '
        'word ranges and seconds. They survive shot merges and splits. The new shot windows '
        'do not authorize removing an event or retiming narration.\n'
        + json.dumps({k: v for k, v in revision.items() if k != 'inherited_segments'},
                     ensure_ascii=False, sort_keys=True))


def add_required_event_beats(run, beats):
    """Keep merged-shot events independently visible to the existing preview review."""
    joint = run['frozen'].get('joint_plan') or {}
    root = joint.get('segment_revision')
    if not root:
        return beats
    for revision in [root, *root.get('inherited_segments', [])]:
        _add_event_beats(joint, revision, beats)
    return beats


def _add_event_beats(joint, revision, beats):
    mapping = joint['scene_adaptation']
    group = next(r for r in mapping['scenes'] if r['segment_id'] == revision['segment_id'])
    shots = [s for s in mapping['storyboard_shots'] if s['segment_id'] == revision['segment_id']]
    duration = group['end_seconds'] - group['start_seconds']
    for event in revision['required_events']:
        cue = event['cue']
        shot = next(s for s in shots if s['start_seconds'] <= cue['at_seconds'] < s['end_seconds'])
        at = cue['at_seconds'] - group['start_seconds']
        beats[group['project_scene_id']].append(dict(beat_id='required-' + cue['id'],
            shot_id=shot['shot_id'], segment_id=revision['segment_id'],
            start_fraction=max(0, at - .25) / duration,
            end_fraction=min(duration, at + .5) / duration, cue_fraction=at / duration,
            cue_excerpt=cue['excerpt'], technique_priority='key', visual_relation=event['visual_relation']))
