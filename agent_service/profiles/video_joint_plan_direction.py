"""Director decisions made by the existing storyboard and technical planning jobs."""
from copy import deepcopy
from decimal import Decimal, ROUND_CEILING
import re

from ..contracts import digest
from .video_explanation_contract import _fields, _require, _text


ACTOR_STAGING_GUIDANCE = """For requested performers, direct the intention, event, confirmed word cues,
timing, physical cause and effect, and readable result. In action, blocking, guide.continuity,
entry/exit state and handoff, identify required details and their source (explicit user request,
story fact, physical necessity or continuity already established on screen). Carry those forward.
Otherwise let the shot Agent choose the acting hand, stance, facing, movable prop positions and
composition. Distinguish anatomical left/right, screen left/right and camera-near/far. If a hand
is fixed, leave room to adjust the camera and reachable props. Keep optional choices out of
continuity and later shot requirements. Preserve this freedom in technical planning and editorial
review. Leaving such choices open is intentional. Never add performers to no-cast shots."""

ACTOR_STAGING_PROMPT = (
    '\nApply binding.actor_staging_guidance when interpreting generic spatial detail and handoff '
    'requirements. Keep all other frozen requirements.'
)


VISUAL_CAST_GUIDANCE = """Treat narration and dialogue as audio tracks, separate from visible performing roles.
A narrator, lecturer or storyteller voice does not authorize a visible host or presenter.
Choose visible performers only from the requested visual story, including explicitly requested hosts,
story characters and silent performances; narration never rules out requested characters.
When planning_input.visual_cast is "none", use lead="" and actor=false on every shot; do not invent
performers, character design, rehearsal, candidate selection or upgrades. Sets and props remain allowed.
When visual_cast is absent or "auto", respect the actual visual requirements without inferring a host
from speech. Action and blocking may describe diagrams, objects, camera and visible state changes."""


LEGACY_STORYBOARD_DIRECTION = """Direct the film in this same storyboard. Add the required top-level field
direction = {guide:{style,continuity,assets},lead,shots}. Respect the project style and script visual
direction. In guide.style define the palette, silhouette, proportions and light. In guide.continuity
specify screen direction, identity, scale and contact rules (each field <=1600 characters).
Budget independent assets only when needed. Each is {id,kind,brief} with id matching [a-z][a-z0-9_-]{0,47},
kind "scene" or "prop", brief <=800 characters, at most 32 assets. lead is the single independent
performing character brief (<=600 characters). For simple shots use lead="" and assets=[].
Only use independent assets or the performing lead if Canvas is available. All other subjects may
be staged directly in the shot. Never import existing character designs by default.
For each storyboard shot in exact order, provide one direction.shots row
{shot_id,action,blocking,camera,actor,uses,handoff}. action describes motive, expression, gesture and
reaction. blocking sets gaze, distance, approach, occlusion and physical contact. camera gives shot
size, angle and reason for cutting or holding. handoff states the visible exit pose and prop positions.
actor is true only when the lead appears. uses lists visible asset ids. Use every declared asset.
Keep prose concise. Per scene allow up to 12 shots, 8 assets and 700 characters total each for
action and blocking. camera and handoff each <=400 characters. Follow the frozen clock, cues and
external holds. Do not supply new timing values or change spoken text."""

STORYBOARD_DIRECTION = LEGACY_STORYBOARD_DIRECTION + """
Choose framing from narrative attention, the action's center and the space needed for a readable
performance or object transformation. Check reach, depth, contact, foreground occlusion and the
visible result before committing to a camera. Motivate each cut by an attention shift, action beat,
reaction or newly revealed information; hold when one view communicates these clearly. Do not pack
incompatible close detail and broad physical action into one overloaded shot. There is no required
shot count. Respect explicit user locks on camera and continuous takes; solve staging within those
locks or expose the conflict for a decision. Do not prescribe a hand without a source requirement.
Apply the same attention and action-space decisions to films without performers."""

LEGACY_TECHNICAL_DIRECTION = """In this same technical plan include the required top-level field
direction_work = {depth,reason}. Choose "direct" for shots without independent work, "assets" when
independent sets or props are needed and "performance" when the lead appears anywhere in the film.
Explain the decision against the film's goals, rendering capability, budget and authorized scope in
reason (<=600 characters). Direct shots may use any admitted engine. Each scene group with actor=true
or any uses must offer Canvas for both isolated previews and final drawing. Do not attach Manim or
Python2D frame sequences to such a scene. Use at most 8 independent assets and 12 shots per group.
Only schedule character rehearsal for an actual lead. A plan never authorizes publication, recording,
paid work or expansion of scope. Do not change the storyboard, shot order, vocal timeline or holds."""

TECHNICAL_DIRECTION = LEGACY_TECHNICAL_DIRECTION + """
Check whether the frozen camera can actually show the action space, contact and required result
without hiding the narrative focus. If no faithful technical implementation is possible, request
an explicit return to storyboard planning instead of silently rewriting it or claiming success.
Return only {schema_version:"video-joint-plan-storyboard-return.v1",input_sha256,
creative_result_sha256,affected_shot_ids,reason}. Copy input_sha256 from the technical task digest
and creative_result_sha256 from SHA-256 of canonical creative_result. List only affected existing
shot IDs, and explain concrete visibility/space conflicts, their frozen source and proposed decision.
Respect camera/continuous-take locks and ask for a decision when these prevent the desired action.
The host requires user confirmation and allows at most one such return; a return is not a plan."""

LEGACY_DIRECTION_PROMPT_SHA256S = dict(storyboard=digest(LEGACY_STORYBOARD_DIRECTION),
                                      technical=digest(LEGACY_TECHNICAL_DIRECTION))
LEGACY_DIRECTION_REVISION = digest(LEGACY_DIRECTION_PROMPT_SHA256S)


DIRECTION_PROMPT_SHA256S = dict(storyboard=digest(STORYBOARD_DIRECTION), technical=digest(TECHNICAL_DIRECTION))
DIRECTION_REVISION = digest(DIRECTION_PROMPT_SHA256S)
DIRECTION_BINDINGS = {DIRECTION_REVISION: DIRECTION_PROMPT_SHA256S,
                      LEGACY_DIRECTION_REVISION: LEGACY_DIRECTION_PROMPT_SHA256S}


def validate_direction(board, planning):
    """The actionable track is indexed by existing shot ids and cannot introduce its own clock."""
    direction = board['direction']
    _fields(direction, {'guide', 'lead', 'shots'})
    guide = direction['guide']
    _fields(guide, {'style', 'continuity', 'assets'})
    for key in ('style', 'continuity'):
        _text(guide[key], 1600, prose=True)
    _text(direction['lead'], 600, empty=True, prose=True)
    assets, rows = guide['assets'], direction['shots']
    code = 'joint_plan_direction_invalid'
    _require(type(assets) is list and len(assets) <= 32
             and type(rows) is list and len(rows) == len(board['shots']), code)
    names, used = set(), set()
    for asset in assets:
        _fields(asset, {'id', 'kind', 'brief'})
        key = asset['id']
        _require(type(key) is str and re.fullmatch('[a-z][a-z0-9_-]{0,47}', key) and key not in names
                 and asset['kind'] in ('scene', 'prop'), code)
        _text(asset['brief'], 800, prose=True)
        names.add(key)
    for shot, row in zip(board['shots'], rows, strict=True):
        _fields(row, {'shot_id', 'action', 'blocking', 'camera', 'actor', 'uses', 'handoff'})
        uses = row['uses']
        _require(row['shot_id'] == shot['shot_id'] and type(row['actor']) is bool
                 and type(uses) is list and len(uses) <= 8
                 and all(type(key) is str and key in names for key in uses)
                 and len(uses) == len(set(uses)), code)
        used.update(uses)
        for field in ('action','blocking','camera','handoff'):
            _text(row[field], 700 if field in ('action','blocking') else 400, prose=True)
    actor = any(r['actor'] for r in rows)
    _require(names == used and actor == bool(direction['lead'].strip()), code)
    _require(planning.get('visual_cast') != 'none' or not actor,
             'joint_plan_visual_cast_forbidden')
    _require(not (actor or used) or 'canvas' in planning['allowed_engines'],
             'joint_plan_direction_canvas_required')


def unchanged_direction_outside(previous, revised, editable_shots):
    """Local revisions may update only the matching shot rows, never the global art plan."""
    def frozen(board):
        direction = board.get('direction')
        if direction is None:
            return None
        return (direction['guide'], direction['lead'],
                [r for r in direction['shots'] if r['shot_id'] not in editable_shots])

    return frozen(previous) == frozen(revised)


def _cuts(rows, shots, clocks):
    first, last = shots[0], shots[-1]
    if clocks:
        clock = clocks[first['segment_id']]
        lead = Decimal(str(clock.get('leading_seconds', 0)))
        tail = Decimal(str(clock.get('trailing_seconds', 0)))
        _require(first['start_seconds'] == 0 and last['end_seconds'] == clock['duration_seconds'],
                 'joint_plan_direction_clock_mismatch')
        def frame(seconds):
            return int(((lead + Decimal(str(seconds))) * 24).to_integral_value(rounding=ROUND_CEILING))
        length = clock.get('frame_count') or frame(Decimal(str(clock['duration_seconds'])) + tail)
        starts = [0] + [frame(s['start_seconds']) for s in shots[1:]]
    else:
        length = last['end_frame'] - first['start_frame']
        starts = [s['start_frame'] - first['start_frame'] for s in shots]
    _require(length > 0 and starts == sorted(set(starts)) and starts[-1] < length,
             'joint_plan_direction_clock_mismatch')
    return [dict(at=start / length, camera=row['camera']) for start,row in zip(starts,rows,strict=True)]


def compile_direction(board, technical, *, recording_timeline=None):
    """Run after validating the existing technical group partition and its rendering choices."""
    source = board['direction']
    work = technical['direction_work']
    _fields(work, {'depth','reason'})
    _text(work['reason'], 600, prose=True)
    lead = source['lead'].strip()
    expected = 'performance' if lead else ('assets' if source['guide']['assets'] else 'direct')
    _require(work['depth'] == expected, 'joint_plan_direction_depth_mismatch')
    by_id = {s['shot_id']:s for s in board['shots']}
    tracks = {r['shot_id']:r for r in source['shots']}
    clocks = {s['segment_id']:s for s in (recording_timeline or {}).get('segments', ())}
    resources = {r['shot_id'] for r in technical.get('resource_placements', ())}
    scenes = []
    for group in technical['scene_groups']:
        ids = group['shot_ids']
        shots = [by_id[key] for key in ids]
        rows = [tracks[key] for key in ids]
        uses = list(dict.fromkeys(key for r in rows for key in r['uses']))
        actor = any(r['actor'] for r in rows)
        if uses or actor:
            _require(any(o['engine']=='canvas' for o in group['rendering_choices']['options']),
                     'joint_plan_direction_canvas_required')
            _require(not resources.intersection(ids), 'joint_plan_direction_prefab_conflict')
        prose = {key:'\n'.join(dict.fromkeys(r[key] for r in rows)) for key in ('action','blocking')}
        _require(len(rows) <= 12 and len(uses) <= 8 and all(len(text) <= 700 for text in prose.values()),
                 'joint_plan_direction_scene_limit')
        scenes.append(dict(**prose,actor=actor,uses=uses,handoff=rows[-1]['handoff'],shots=_cuts(rows,shots,clocks)))
    direction = dict(plan=dict(guide=deepcopy(source['guide']), scenes=scenes),lead=lead,
                     depth=expected,reason=work['reason'])
    return dict(direction,sha256=digest(direction))
