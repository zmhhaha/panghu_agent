// Offline, shared pose geometry and capture evidence. Angles are radians.
export const FILM_POSE_REVISION = 'film-pose-1';
const EPS = 1e-7, TAU = Math.PI * 2;
const characters = new Map(), owners = new WeakMap();
let monitor = null;
const offline = {frame: 0, frameCount: Infinity, contacts: new Map(), solved: new Set(), coverage: new Map(), previous: new Map()};
const finite = Number.isFinite;
const pair = x => Array.isArray(x) && x.length === 2 && x.every(finite);
const clamp = (x, a, b) => Math.max(a, Math.min(b, x));
const distance = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]);
const freeze = x => {
  if (x && typeof x === 'object' && !Object.isFrozen(x)) {
    Object.values(x).forEach(freeze); Object.freeze(x);
  }
  return x;
};
const tag = text => {
  let hash = 2166136261;
  for (const c of text) hash = Math.imul(hash ^ c.charCodeAt(0), 16777619);
  return (hash >>> 0).toString(16).padStart(8, '0');
};
const record = (kind, code, priority = 1, frame = monitor?.frame ?? 0) => {
  if (monitor) monitor.record(kind, code, priority, frame);
};
function requireValue(ok, code) {
  if (!ok) { record('errors', code, 10); throw new Error(code); }
}
function frameNow(explicit) {
  if (!monitor) {
    if (explicit !== undefined) {
      requireValue(Number.isSafeInteger(explicit), 'pose_frame_invalid');
      if (explicit !== offline.frame) { offline.contacts.clear(); offline.solved.clear(); }
      offline.frame = explicit;
    }
    return offline.frame;
  }
  requireValue(monitor.active && !monitor.finished, 'pose_outside_frame');
  requireValue(explicit === undefined || explicit === monitor.frame, 'pose_frame_mismatch');
  return monitor.frame;
}
const angleDelta = (a, b) => ((b - a + Math.PI) % TAU + TAU) % TAU - Math.PI;
function chain(anchor, lengths, angles, side) {
  const a = [...anchor], b = [a[0] + lengths[0] * Math.cos(angles[0]), a[1] + lengths[0] * Math.sin(angles[0])];
  const heading = angles[0] + side * angles[1];
  return [a, b, [b[0] + lengths[1] * Math.cos(heading), b[1] + lengths[1] * Math.sin(heading)]];
}
function inverse(anchor, target, lengths, range, side) {
  const [a, b] = lengths, d = distance(anchor, target);
  const bend = clamp(Math.acos(clamp((d * d - a * a - b * b) / (2 * a * b), -1, 1)), ...range);
  const heading = d < EPS ? 0 : Math.atan2(target[1] - anchor[1], target[0] - anchor[0]);
  return [heading - Math.atan2(side * b * Math.sin(bend), a + b * Math.cos(bend)), bend];
}

// One rotated planar skeleton, uniform depth scale: projected lengths are never
// treated as model bone lengths. Each character may use its own camera plane.
export function weakProject(point, options = {}) {
  requireValue(pair(point), 'projection_point_invalid');
  const {origin = [0, 0], scale = 1, yaw = 0, pitch = 0, depth = 0, focal = 1000} = options;
  requireValue(pair(origin) && [scale, yaw, pitch, depth, focal].every(finite)
    && scale > 0 && focal > 0 && focal + depth > EPS, 'projection_invalid');
  const x = point[0] * Math.cos(yaw), z = -point[0] * Math.sin(yaw);
  const y = point[1] * Math.cos(pitch) - z * Math.sin(pitch);
  const k = scale * focal / (focal + depth);
  return freeze([origin[0] + x * k, origin[1] + y * k]);
}
function pointSegment(p, a, b) {
  const dx = b[0] - a[0], dy = b[1] - a[1], denominator = dx * dx + dy * dy;
  const t = denominator < EPS ? 0 : clamp(((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / denominator, 0, 1);
  return distance(p, [a[0] + t * dx, a[1] + t * dy]);
}
function segmentDistance(a, b, c, d) {
  const cross = (p, q, r) => (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0]);
  if (cross(a, b, c) * cross(a, b, d) < 0 && cross(c, d, a) * cross(c, d, b) < 0) return 0;
  return Math.min(pointSegment(a, c, d), pointSegment(b, c, d), pointSegment(c, a, b), pointSegment(d, a, b));
}

// Installed by the trusted host before importing any authored modules. Native
// brand getters reject lookalike objects; serials establish a same-frame blit
// path from a low-resolution work canvas to the actual mounted surface.
function installCanvasEvidence(root, state) {
  const apply = Reflect.apply, descriptor = Object.getOwnPropertyDescriptor;
  const contains = globalThis.Node?.prototype.contains;
  requireValue(contains && apply(contains, root, [root]), 'monitor_root_invalid');
  const bounds = Element.prototype.getBoundingClientRect, css = globalThis.getComputedStyle;
  const connected = descriptor(Node.prototype, 'isConnected').get;
  const width = descriptor(HTMLCanvasElement.prototype, 'width').get;
  const height = descriptor(HTMLCanvasElement.prototype, 'height').get;
  const types = [globalThis.CanvasRenderingContext2D, globalThis.OffscreenCanvasRenderingContext2D].filter(Boolean);
  const getters = types.map(type => descriptor(type.prototype, 'canvas').get);
  const canvasOf = ctx => {
    for (const getter of getters) try { return apply(getter, ctx, []); } catch {}
    return null;
  };
  const mounted = canvas => {
    try {
      const rect = apply(bounds, canvas, []), style = css(canvas);
      return apply(contains, root, [canvas]) && apply(connected, canvas, [])
        && apply(width, canvas, []) > 0 && apply(height, canvas, []) > 0
        && rect.width > 0 && rect.height > 0 && style.display !== 'none'
        && style.visibility === 'visible' && Number(style.opacity) > 0;
    } catch { return false; }
  };
  for (const type of types) for (const name of ['stroke', 'fill', 'drawImage', 'fillRect', 'strokeRect', 'fillText', 'strokeText']) {
    const original = type.prototype[name];
    Object.defineProperty(type.prototype, name, {configurable: false, writable: false,
      value: function (...args) {
        const result = apply(original, this, args);
        if (!state.active) return result;
        const canvas = canvasOf(this), serial = ++state.paintSerial;
        if (state.currentDraw?.ctx === this) {
          state.currentDraw.painted++;
          state.currentDraw.evidence = {canvas, serial};
        }
        if (name === 'drawImage' && canvas && args[0]) {
          const dimensions = args.length === 5 ? args.slice(3, 5) : args.length === 9 ? args.slice(7, 9) : [1, 1];
          if (dimensions.every(x => finite(x) && x !== 0)) state.blits.push({from: args[0], to: canvas, serial});
        }
        return result;
      }
    });
  }
  return {canvasOf, visible(evidence) {
    if (!evidence?.canvas) return false;
    const pending = [{canvas: evidence.canvas, serial: evidence.serial}], visited = new Set();
    while (pending.length) {
      const item = pending.shift();
      if (mounted(item.canvas)) return true;
      const key = `${state.canvasId(item.canvas)}/${item.serial}`;
      if (visited.has(key)) continue;
      visited.add(key);
      for (const blit of state.blits) if (blit.from === item.canvas && blit.serial > item.serial)
        pending.push({canvas: blit.to, serial: blit.serial});
    }
    return false;
  }};
}

export function createCharacter({id, source, limbs, bodies = []} = {}) {
  requireValue(typeof id === 'string' && id.length > 0 && id.length <= 128 && limbs
    && typeof limbs === 'object' && !Array.isArray(limbs) && Object.keys(limbs).length > 0, 'character_invalid');
  requireValue(source === undefined || typeof source === 'string' && source.length > 0, 'character_source_invalid');
  const definitions = Object.create(null);
  for (const [name, spec] of Object.entries(limbs)) {
    requireValue(name.length > 0 && spec && pair(spec.lengths) && spec.lengths.every(x => x > EPS), 'bone_lengths_invalid');
    const joint = spec.joint ?? [0.04, 2.8], side = spec.side ?? 1;
    const widths = spec.widths ?? [0.12, 0.1, 0.12].map(x => x * Math.min(...spec.lengths));
    requireValue(pair(joint) && joint[0] >= 0 && joint[0] <= joint[1] && joint[1] < Math.PI
      && [1, -1].includes(side) && Array.isArray(widths) && widths.length === 3
      && widths.every(x => finite(x) && x > 0) && (spec.anchor === undefined || pair(spec.anchor)), 'limb_definition_invalid');
    definitions[name] = freeze({lengths: [...spec.lengths], joint: [...joint], side, widths: [...widths],
      anchor: spec.anchor ? [...spec.anchor] : null});
  }
  requireValue(Array.isArray(bodies), 'body_bounds_invalid');
  const bodyDefinitions = bodies.map(body => {
    requireValue(body && typeof body.id === 'string' && pair(body.a) && pair(body.b)
      && finite(body.radius) && body.radius > 0 && (body.allowParts === undefined || (Array.isArray(body.allowParts)
        && body.allowParts.every(x => ['upper', 'lower', 'end'].includes(x)))), 'body_bounds_invalid');
    return {id: body.id, a: [...body.a], b: [...body.b], radius: body.radius, allowParts: [...(body.allowParts ?? [])]};
  });
  // Identity is a baseline, not a way to install a new skeleton mid-shot.
  const existing = characters.get(id);
  if (existing) {
    requireValue(existing.source === source && JSON.stringify(existing.definitions) === JSON.stringify(definitions)
      && JSON.stringify(existing.bodies) === JSON.stringify(bodyDefinitions), 'bone_baseline_changed');
    return existing.api;
  }
  const state = {id, source, key: tag(id), definitions: freeze(definitions), bodies: freeze(bodyDefinitions), seen: false, history: new Map(), obligations: new Map()};
  const api = freeze({id, limbs: state.definitions,
    evidenceId(name) { requireValue(name in definitions, 'limb_unknown'); return tag(`${id}/${name}`); },
    solve(name, options) { return solve(state, name, options); },
    draw(pose, callbacks, ctx) {
      requireValue(owners.get(pose)?.character === state, 'pose_owner_invalid');
      return drawPoseLayers(ctx, ['upper', 'lower', 'end'].map(part => ({pose, part, draw: callbacks?.[part]})));
    },
    hold({kind, reason, frame} = {}) {
      frameNow(frame);
      requireValue(['still', 'offscreen', 'closeup'].includes(kind)
        && typeof reason === 'string' && reason.trim().length >= 4, 'hold_reason_invalid');
      if (!monitor) return;
      requireValue(!monitor.coverage.has(state) && ![...monitor.solved].some(p => owners.get(p).character === state), 'hold_draw_conflict');
      const previous = monitor.previous.get(state);
      if (kind === 'still') {
        requireValue(previous?.complete, 'still_without_pose');
        requireValue(![...state.obligations.values()].some(x => !x.restored), 'still_during_recovery');
        for (const history of state.history.values()) {
          if (history.contact) record('risks', `contact_unchecked_${state.key}`, 6);
        }
      } else record('risks', `${kind}_visual_check_${state.key}`, 6);
      monitor.coverage.set(state, {complete: kind === 'still', hold: kind});
      state.seen = true;
    }
  });
  state.api = api; characters.set(id, state);
  if (monitor?.active) record('events', `character_enter_${state.key}`, 3);
  return api;
}

function solve(character, name, options = {}) {
  const frame = frameNow(options.frame), session = monitor ?? offline, definition = character.definitions[name];
  requireValue(definition, 'limb_unknown');
  requireValue(!session.coverage.get(character)?.hold, 'hold_draw_conflict');
  const key = tag(`${character.id}/${name}`), {target, angles, mode = 'ik', mix = 0.5,
    contact, layers = {upper: -1, lower: 1, end: 2}, obstacles = [], exaggeration} = options;
  const inputProjection = options.projection ?? {};
  const projection = {origin: inputProjection.origin ?? [0, 0], scale: inputProjection.scale ?? 1,
    yaw: inputProjection.yaw ?? 0, pitch: inputProjection.pitch ?? 0,
    depth: inputProjection.depth ?? 0, focal: inputProjection.focal ?? 1000};
  weakProject([0, 0], projection);
  if (monitor) {
    const existingProjection = monitor.projections.get(character);
    requireValue(!existingProjection || existingProjection === JSON.stringify(projection), 'character_projection_conflict');
    monitor.projections.set(character, JSON.stringify(projection));
  }
  const root = options.root ?? [0, 0], rotation = options.rotation ?? 0;
  requireValue(pair(root) && finite(rotation), 'body_transform_invalid');
  const transform = p => [root[0] + p[0] * Math.cos(rotation) - p[1] * Math.sin(rotation),
    root[1] + p[0] * Math.sin(rotation) + p[1] * Math.cos(rotation)];
  const anchor = definition.anchor ? transform(definition.anchor) : options.anchor;
  if (definition.anchor && monitor) {
    const bodyTransform = monitor.transforms.get(character);
    requireValue(!bodyTransform || (distance(root, bodyTransform.root) < EPS
      && Math.abs(angleDelta(rotation, bodyTransform.rotation)) < EPS), 'body_transform_conflict');
    monitor.transforms.set(character, {root: [...root], rotation});
  }
  if (definition.anchor && options.anchor) requireValue(pair(options.anchor)
    && distance(anchor, options.anchor) < EPS, 'body_anchor_changed');
  if (!definition.anchor) record('risks', `anchor_unbound_${key}`, 6);
  if (!character.bodies.length && !obstacles.length) record('risks', `body_bounds_missing_${character.key}`, 6);
  requireValue(pair(anchor) && ['fk', 'ik', 'mix'].includes(mode)
    && finite(mix) && mix >= 0 && mix <= 1, 'solve_input_invalid');
  requireValue(['upper', 'lower', 'end'].every(part => finite(layers[part])), 'pose_layers_invalid');
  const lengths = [...definition.lengths];
  if (exaggeration) {
    const {id, purpose, start, end, recoverBy, scale} = exaggeration;
    requireValue(typeof id === 'string' && id.length > 0 && typeof purpose === 'string' && purpose.trim().length >= 8
      && [start, end, recoverBy].every(Number.isSafeInteger) && start >= 0 && start <= end
      && end - start < 48 && recoverBy > end && recoverBy <= end + 24 && recoverBy < session.frameCount
      && frame >= start && frame <= end && pair(scale) && scale.every(x => x >= 0.8 && x <= 1.2), 'exaggeration_invalid');
    const previous = monitor ? character.obligations.get(name) : null;
    requireValue(!previous || previous.restored || (previous.id === id && previous.start === start
      && previous.end === end && previous.recoverBy === recoverBy && previous.purpose === purpose
      && JSON.stringify(previous.scale) === JSON.stringify(scale)), 'exaggeration_window_changed');
    if (monitor && (!previous || previous.restored)) {
      character.obligations.set(name, {id, purpose, start, end, recoverBy, scale: [...scale], restored: false});
      record('events', `exaggeration_start_${key}`, 6);
    }
    lengths[0] *= scale[0]; lengths[1] *= scale[1];
    record('risks', `exaggeration_visual_${key}`, 5);
  }
  let goal = target;
  if (contact) {
    requireValue(typeof contact.id === 'string' && contact.id.length > 0 && pair(contact.point)
      && ['attach', 'hold', 'release'].includes(contact.phase), 'contact_invalid');
    const shared = monitor?.contacts.get(contact.id);
    requireValue(!shared || distance(shared.model, contact.point) < EPS, 'contact_target_conflict');
    const projectedContact = weakProject(contact.point, projection);
    requireValue(!shared || distance(shared.screen, projectedContact) < EPS, 'contact_projection_conflict');
    if (monitor) monitor.contacts.set(contact.id, {model: [...contact.point], screen: projectedContact});
    goal = contact.point;
  }
  if (mode !== 'fk') requireValue(pair(goal), 'ik_target_invalid');
  if (mode !== 'ik') requireValue(pair(angles) && angles[1] >= definition.joint[0]
    && angles[1] <= definition.joint[1], 'joint_range_invalid');
  const ik = mode !== 'fk' ? inverse(anchor, goal, lengths, definition.joint, definition.side) : null;
  const resolved = mode === 'fk' ? [...angles] : mode === 'ik' ? ik
    : [angles[0] + angleDelta(angles[0], ik[0]) * mix, angles[1] + (ik[1] - angles[1]) * mix];
  const model = chain(anchor, lengths, resolved, definition.side), screen = model.map(p => weakProject(p, projection));
  const k = (projection.scale ?? 1) * (projection.focal ?? 1000) / ((projection.focal ?? 1000) + (projection.depth ?? 0));
  if (goal && distance(model[2], goal) > (contact?.tolerance ?? Math.max(...lengths) * 0.01)) {
    record(contact ? 'errors' : 'risks', `${contact ? 'contact_unreachable' : 'target_unreachable'}_${key}`, contact ? 10 : 4);
  }
  if (contact?.tolerance !== undefined) requireValue(finite(contact.tolerance) && contact.tolerance >= 0
    && contact.tolerance <= Math.min(...definition.lengths) * 0.05, 'contact_tolerance_invalid');
  const parts = {
    upper: {a: screen[0], b: screen[1], radius: definition.widths[0] * k, layer: layers.upper, model: {a: model[0], b: model[1]}},
    lower: {a: screen[1], b: screen[2], radius: definition.widths[1] * k, layer: layers.lower, model: {a: model[1], b: model[2]}},
    end: {point: screen[2], radius: definition.widths[2] * k, layer: layers.end, model: model[2]}
  };
  const occluded = [];
  for (let i = 0; i < 2; i++) {
    if (distance(screen[i], screen[i + 1]) < lengths[i] * k * 0.25) record('risks', `foreshortening_${key}`, 5);
  }
  requireValue(Array.isArray(obstacles), 'obstacles_invalid');
  for (const obstacle of [...character.bodies.map(body => ({...body, a: transform(body.a), b: transform(body.b), space: 'model'})), ...obstacles]) {
    requireValue(obstacle && typeof obstacle.id === 'string' && pair(obstacle.a) && pair(obstacle.b)
      && finite(obstacle.radius) && obstacle.radius >= 0 && ['model', 'screen'].includes(obstacle.space)
      && (obstacle.space !== 'screen' || finite(obstacle.layer))
      && (obstacle.allowParts === undefined || (Array.isArray(obstacle.allowParts)
        && obstacle.allowParts.every(x => ['upper', 'lower', 'end'].includes(x)))), 'obstacle_invalid');
    for (const [part, geometry] of Object.entries(parts)) {
      if (obstacle.allowParts?.includes(part)) continue;
      const index = ['upper', 'lower', 'end'].indexOf(part);
      const a = obstacle.space === 'model' ? model[index] : screen[index];
      const b = part === 'end' ? a : obstacle.space === 'model' ? model[index + 1] : screen[index + 1];
      const radius = definition.widths[index] * (obstacle.space === 'model' ? 1 : k);
      if (segmentDistance(a, b, obstacle.a, obstacle.b) + EPS < radius + obstacle.radius) {
        if (obstacle.space === 'model') record('errors', `body_collision_${key}`, 9);
        else {
          record('risks', `projected_overlap_${key}`, 4);
          if (obstacle.layer > geometry.layer) occluded.push(`${obstacle.id}/${part}`);
        }
      }
    }
  }
  const pose = freeze({character: character.id, limb: name, frame, model, screen, angles: resolved,
    lengths, parts, evidenceId: key});
  owners.set(pose, {character, name, key, frame, parts: new Set(), contact: contact ? {...contact, point: [...contact.point]} : null,
    occlusion: JSON.stringify([layers, occluded.sort()]), exaggeration: !!exaggeration});
  session.solved.add(pose); character.seen = true;
  return pose;
}

// Draw callbacks receive these exact frozen solver points. A shared list lets
// torso, props, and several characters interleave in one ordered paint pass.
export function drawPoseLayers(ctx, entries) {
  const frame = frameNow(), session = monitor ?? offline;
  requireValue(ctx && typeof ctx === 'object' && Array.isArray(entries) && entries.length > 0, 'draw_input_invalid');
  if (monitor?.canvasEvidence) requireValue(monitor.canvasEvidence.canvasOf(ctx), 'draw_context_not_native');
  const ordered = entries.map((entry, index) => {
    requireValue(entry && typeof entry.draw === 'function', 'draw_callback_missing');
    const owner = entry.pose && owners.get(entry.pose);
    if (entry.pose) requireValue(owner && owner.frame === frame && session.solved.has(entry.pose)
      && ['upper', 'lower', 'end'].includes(entry.part), 'draw_pose_invalid');
    const layer = owner ? entry.pose.parts[entry.part].layer : entry.layer;
    requireValue(finite(layer), 'draw_layer_invalid');
    return {...entry, owner, layer, index};
  }).sort((a, b) => a.layer - b.layer || a.index - b.index);
  for (const entry of ordered) {
    let painted = 0;
    const draw = {ctx, painted: 0, evidence: null};
    if (monitor?.canvasEvidence && entry.owner) monitor.currentDraw = draw;
    const context = !entry.owner || monitor?.canvasEvidence ? ctx : new Proxy(ctx, {
      get(target, property) {
        const value = Reflect.get(target, property, target);
        if (typeof value !== 'function') return value;
        return (...args) => {
          if (['stroke', 'fill', 'drawImage', 'fillRect', 'strokeRect', 'fillText', 'strokeText'].includes(property)) painted++;
          return Reflect.apply(value, target, args);
        };
      },
      set(target, property, value) { return Reflect.set(target, property, value, target); }
    });
    let result;
    try { result = entry.draw(context, entry.owner ? entry.pose.parts[entry.part] : undefined); }
    catch (error) { record('errors', 'draw_callback_failed', 10); throw error; }
    finally { if (monitor?.canvasEvidence) monitor.currentDraw = null; }
    requireValue(!result || typeof result.then !== 'function', 'draw_callback_async');
    if (entry.owner) {
      requireValue((monitor?.canvasEvidence ? draw.painted : painted) > 0, 'draw_callback_empty');
      requireValue(!entry.owner.parts.has(entry.part), 'pose_part_drawn_twice');
      entry.owner.parts.add(entry.part);
      if (monitor?.canvasEvidence) {
        entry.owner.paints ??= new Map(); entry.owner.paints.set(entry.part, draw.evidence);
      }
    }
  }
}

function acceptPose(pose, owner) {
  const {character, name, key, contact} = owner, previous = character.history.get(name), bend = pose.angles[1];
  const activeContact = contact && contact.phase !== 'release' ? contact.id : null;
  if (contact?.phase === 'hold' && previous?.contact !== contact.id) record('errors', `contact_without_attach_${key}`, 8);
  if (contact?.phase === 'release' && previous?.contact !== contact.id) record('errors', `release_without_contact_${key}`, 8);
  if (previous?.contact && previous.contact !== activeContact && contact?.phase !== 'release') record('errors', `contact_release_missing_${key}`, 8);
  if (contact?.phase === 'attach' || contact?.phase === 'release') {
    const phase = contact.phase;
    if (monitor.frame > 0) record('events', `contact_before_${key}`, 7, monitor.frame - 1);
    record('events', `contact_${phase}_${key}`, 8);
    if (monitor.frame + 1 < monitor.frameCount) monitor.future.push({frame: monitor.frame + 1, code: `contact_after_${key}`});
  }
  if (previous?.occlusion !== undefined && previous.occlusion !== owner.occlusion) record('events', `occlusion_change_${key}`, 6);
  if (previous && (Math.abs(angleDelta(previous.shoulder, pose.angles[0])) > 0.8
    || Math.abs(previous.bend - bend) > 0.8)) record('risks', `joint_jump_${key}`, 5);
  if (previous && distance(previous.anchor, pose.model[0]) > Math.max(...pose.lengths) * 0.5)
    record('risks', `anchor_jump_${key}`, 5);
  if (previous && previous.bend >= (previous.beforeBend ?? Infinity) && previous.bend > bend + EPS)
    record('events', `bend_peak_${key}`, 5, previous.frame);
  const obligation = character.obligations.get(name);
  if (obligation && !obligation.restored && !owner.exaggeration && monitor.frame > obligation.end) {
    obligation.restored = true; record('events', `exaggeration_restored_${key}`, 8);
  }
  character.history.set(name, {frame: monitor.frame, bend, shoulder: pose.angles[0], anchor: pose.model[0], beforeBend: previous?.bend,
    contact: activeContact, occlusion: owner.occlusion, maximum: Math.max(bend, previous?.maximum ?? -1),
    peakFrame: bend > (previous?.maximum ?? -1) ? monitor.frame : previous.peakFrame});
}

export function createPoseMonitor(frameCount, {root, sources = [], readSource} = {}) {
  requireValue(Number.isSafeInteger(frameCount) && frameCount > 0, 'monitor_frame_count_invalid');
  if (monitor) {
    record('errors', 'monitor_reinstalled', 10);
    throw new Error('monitor_reinstalled');
  }
  const buckets = {errors: [], risks: [], events: []}, unique = new Set();
  requireValue(Array.isArray(sources) && sources.every(path => typeof path === 'string' && path.length > 0)
    && new Set(sources).size === sources.length && (!sources.length || typeof readSource === 'function'), 'monitor_sources_invalid');
  const state = {frameCount, frame: 0, next: 0, frames: 0, active: false, finished: false,
    contacts: new Map(), transforms: new Map(), projections: new Map(), solved: new Set(), coverage: new Map(), previous: new Map(), future: [],
    paintSerial: 0, blits: [], currentDraw: null, sourceBefore: new Map(), sourceObserved: new Set(),
    record(kind, code, priority, frame) {
      requireCode(code);
      const normalized = clamp(Number.isSafeInteger(frame) ? frame : 0, 0, frameCount - 1);
      const identity = kind === 'events' ? `${kind}/${normalized}/${code}` : `${kind}/${code}`;
      if (unique.has(identity)) return;
      unique.add(identity); buckets[kind].push({frame: normalized, code, priority});
      // Bound retained evidence, keeping important failures and transitions.
      if (buckets[kind].length > 96) {
        buckets[kind].sort((a, b) => b.priority - a.priority || a.frame - b.frame); buckets[kind].length = 96;
      }
    }
  };
  const canvasIds = new WeakMap(); let nextCanvas = 0;
  state.canvasId = canvas => { if (!canvasIds.has(canvas)) canvasIds.set(canvas, ++nextCanvas); return canvasIds.get(canvas); };
  if (root !== undefined) state.canvasEvidence = installCanvasEvidence(root, state);
  const api = Object.freeze({
    begin(localFrame) {
      requireValue(!state.finished, 'monitor_finished');
      requireValue(!state.active, 'monitor_frame_nested');
      requireValue(Number.isSafeInteger(localFrame) && localFrame === state.next && localFrame < frameCount, 'monitor_frame_order');
      state.frame = localFrame; state.active = true; state.contacts.clear(); state.transforms.clear(); state.projections.clear(); state.solved.clear(); state.coverage.clear();
      state.blits = []; state.currentDraw = null;
      state.sourceBefore = new Map(sources.map(path => [path, readSource(path)]));
      for (const item of state.future.filter(x => x.frame === localFrame)) record('events', item.code, 7);
      state.future = state.future.filter(x => x.frame > localFrame);
    },
    end() {
      requireValue(state.active && !state.finished, 'monitor_end_without_begin');
      for (const pose of state.solved) {
        const owner = owners.get(pose);
        if (state.canvasEvidence && owner.parts.size === 3
          && ![...owner.paints.values()].every(evidence => state.canvasEvidence.visible(evidence))) {
          record('errors', `pose_canvas_unmounted_${owner.key}`, 10); continue;
        }
        if (owner.parts.size !== 3) record('errors', `pose_not_drawn_${owner.key}`, 10);
        else {
          const used = state.coverage.get(owner.character) ?? {complete: true, limbs: new Set()};
          used.limbs ??= new Set();
          if (used.limbs.has(owner.name)) record('errors', `limb_solved_twice_${owner.key}`, 8);
          used.limbs.add(owner.name); state.coverage.set(owner.character, used); acceptPose(pose, owner);
        }
      }
      if (!state.coverage.size) record('errors', 'frame_pose_missing', 10);
      for (const character of characters.values()) {
        const used = state.coverage.get(character);
        if (!used) record('errors', `character_missing_${character.key}`, 10);
        else if (!used.hold) for (const name of Object.keys(character.definitions)) {
          if (!used.limbs?.has(name)) { used.complete = false; record('errors', `limb_missing_${tag(`${character.id}/${name}`)}`, 9); }
        }
        for (const [name, obligation] of character.obligations) {
          if (!obligation.restored && state.frame >= obligation.recoverBy) record('errors', `recovery_missing_${tag(`${character.id}/${name}`)}`, 10);
        }
      }
      for (const path of sources) {
        const bound = [...characters.values()].filter(character => character.source === path
          || character.source === undefined && sources.length === 1);
        if (!bound.length || !bound.some(character => state.coverage.has(character)))
          record('errors', `source_pose_missing_${tag(path)}`, 10);
        const complete = bound.some(character => state.coverage.get(character)?.complete && !state.coverage.get(character)?.hold);
        if (complete) {
          if (!(readSource(path) > state.sourceBefore.get(path))) record('errors', `source_not_drawn_${tag(path)}`, 10);
          else state.sourceObserved.add(path);
        }
      }
      for (const character of characters.values()) if (sources.length && character.source !== undefined && !sources.includes(character.source))
        record('errors', `source_not_locked_${character.key}`, 10);
      else if (sources.length > 1 && character.source === undefined) record('errors', `source_binding_missing_${character.key}`, 10);
      state.previous = new Map(state.coverage); state.active = false; state.next++; state.frames++;
    },
    finish() {
      if (state.active) { record('errors', 'monitor_frame_unclosed', 10); api.end(); }
      if (state.frames !== frameCount) record('errors', 'monitor_frames_missing', 10);
      for (const character of characters.values()) {
        if (!character.history.size) record('risks', `character_pose_unseen_${character.key}`, 9);
        for (const [name, history] of character.history) record('events', `bend_peak_${tag(`${character.id}/${name}`)}`, 6, history.peakFrame);
        for (const [name, obligation] of character.obligations) if (!obligation.restored) record('errors', `recovery_missing_${tag(`${character.id}/${name}`)}`, 10);
      }
      for (const path of sources) if (!state.sourceObserved.has(path)) record('risks', `geometry_unobserved_${tag(path)}`, 10);
      state.finished = true;
      const result = {frames: state.frames};
      for (const kind of ['errors', 'risks', 'events']) result[kind] = buckets[kind].slice()
        .sort((a, b) => b.priority - a.priority || a.frame - b.frame).slice(0, 24)
        .sort((a, b) => a.frame - b.frame).map(({frame, code}) => ({frame, code}));
      return freeze(result);
    }
  });
  state.api = api; monitor = state; return api;
}
function requireCode(code) {
  if (!/^[a-z0-9_]{1,40}$/.test(code)) throw new Error('pose_report_code_invalid');
}
