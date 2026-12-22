// Pi author-only, attempt-local visual feedback. The host owns all rendering.
import { createHash, randomUUID } from 'node:crypto';
import { constants, lstatSync, readFileSync } from 'node:fs';
import fs from 'node:fs/promises';
import net from 'node:net';
import path from 'node:path';

const MiB = 1024 * 1024;
const sha = bytes => createHash('sha256').update(bytes).digest('hex');
const need = (ok, code = 'film_preview_invalid_arguments') => { if (!ok) throw Error(code); };
const active = signal => need(!signal?.aborted, 'film_preview_cancelled');
const same = (a, b) => a.dev === b.dev && a.ino === b.ino && a.size === b.size
  && a.mtimeMs === b.mtimeMs && a.ctimeMs === b.ctimeMs && b.nlink === 1;
const usesPose = task => task.constraints?.online_characters?.required === true
  && Object.hasOwn(task.assets ?? {}, 'assets/film_pose.mjs')
  && !(task.art_direction?.assets ?? []).some(asset => asset.kind === 'character');

const POSE_INSTRUCTIONS = `
This required Canvas character scene admits assets/film_pose.mjs. Declare it in module.assets.
The host checks every local frame at 24 fps; only requested frames produce screenshots.
Import and use the trusted helper, including frame.local_frame for random-access final rendering:
import {createCharacter,drawPoseLayers} from '/project/assets/film_pose.mjs';
const rig=createCharacter({id:'actor',limbs:{arm:{lengths:[40,38],anchor:[0,0],side:1,joint:[.04,2.8]}}});
// One required actor source binds automatically. For multiple locked sources, each rig must
// set source:'assets/.../character.mjs' to its own exact constraints.online_characters path.
const segment=(ctx,s)=>{ctx.beginPath();ctx.moveTo(...s.a);ctx.lineTo(...s.b);ctx.stroke();};
const hand=(ctx,s)=>{ctx.beginPath();ctx.arc(...s.point,3,0,Math.PI*2);ctx.fill();};
// Inside renderAt(frame), after clearing your attached Canvas:
const p=rig.solve('arm',{frame:frame.local_frame,root:[80,80],target:[135,110],
  layers:{upper:-1,lower:1,end:2},contact:{id:'shared_pen',point:[135,110],
    phase:frame.local_frame===0?'attach':'hold'}});
rig.draw(p,{upper:segment,lower:segment,end:hand},ctx);
// Instead of rig.draw, insert body/props between solved arm segments:
drawPoseLayers(ctx,[{pose:p,part:'upper',draw:segment},{layer:0,draw:ctx=>drawBody(ctx)},
  {pose:p,part:'lower',draw:segment},{pose:p,part:'end',draw:hand}]);
Use exactly one of those draw paths. The example lines/circles demonstrate the interface only:
preserve the locked character's original artwork and body; never replace it with this stick figure.
Adapt callbacks to that artwork and call its locked draw function in the same frame as rig drawing.
Use the real Canvas 2D context on a canvas under mount(root). A native low-resolution work canvas
is allowed when you actually drawImage it onto that mounted canvas during the same frame.
Plain objects with drawing method names and unrelated offscreen canvases are not drawing evidence.
Each character must draw all three callbacks of every solved limb in each frame, or explicitly
rig.hold({kind:'offscreen',reason:'actor leaves this camera',frame:frame.local_frame});
Do not solve/draw and hold the same character in one frame. Other hold kinds are closeup and still;
still requires an earlier complete drawing. Offscreen/closeup require visual inspection; an entire
scene of holds is geometry_unobserved, never a verified joint-motion result.
Share the same root/rotation and projection across all limbs of one actor in each frame.
Actors sharing a contact id must agree on both model-space and projected visible contact positions.
Use a shared hand/prop contact point with phases attach, hold, release; draw the prop once there.
Move the shoulder or prop when unreachable; keep upper/lower/end segment geometry from the solver.
Fix blocking pose errors and missing frames in output.json, then preview the revision. Reports use
zero-based local frame and code to locate issues. pose_report.risks request visual inspection and
improvement but do not automatically reject delivery; events preserve observed contact changes.`;

async function fixedFile(file, limit, signal) {
  active(signal);
  const dir = path.dirname(file);
  need((await fs.lstat(dir)).isDirectory() && await fs.realpath(dir) === dir, 'film_preview_unsafe_file');
  const info = await fs.lstat(file);
  need(info.isFile() && info.nlink === 1 && info.size > 0 && info.size <= limit, 'film_preview_unsafe_file');
  const handle = await fs.open(file, constants.O_RDONLY | (constants.O_NOFOLLOW || 0));
  try {
    need(same(info, await handle.stat()), 'film_preview_file_changed');
    const bytes = Buffer.alloc(info.size + 1);
    let used = 0;
    while (used < bytes.length) {
      active(signal);
      const { bytesRead } = await handle.read(bytes, used, bytes.length - used, used);
      if (!bytesRead) break;
      used += bytesRead;
    }
    need(used === info.size && same(info, await handle.stat()) && same(info, await fs.lstat(file)),
      'film_preview_file_changed');
    return bytes.subarray(0, used);
  } finally {
    await handle.close();
  }
}

async function restore(file, bytes, signal) {
  const previous = await fs.lstat(file);
  need(previous.isFile() && previous.nlink === 1, 'film_preview_unsafe_file');
  const tmp = file + '.' + randomUUID() + '.tmp';
  const handle = await fs.open(tmp, 'wx', 0o600);
  try {
    try { await handle.writeFile(bytes); } finally { await handle.close(); }
    need(same(previous, await fs.lstat(file)), 'film_preview_file_changed');
    active(signal);
    await fs.rename(tmp, file);
  } catch (error) {
    await fs.unlink(tmp).catch(() => {});
    throw error;
  }
}

async function clock(root, signal) {
  const bytes = await fixedFile(path.join(root, 'inputs', 'animation-film-module-input.json'), 4 * MiB, signal);
  const task = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes));
  const context = task.film_context;
  const scene = context.film.scenes[context.current_scene_index];
  const frame = seconds => {
    const result = Math.round(seconds * 24);
    need(Number.isFinite(seconds) && seconds >= 0 && seconds <= 600
      && Math.abs(seconds * 24 - result) <= 1e-5, 'film_preview_clock_invalid');
    return result;
  };
  // Match the production clock. Both leading and trailing silence belong to this scene.
  const start = frame(scene.start_seconds), length = frame(scene.end_seconds) - start;
  need(length >= 1 && length <= 1440, 'film_preview_clock_invalid');
  const planned = (task.art_direction?.scene_plan?.shots ?? [])
    .map(shot => Math.min(length - 1, Math.round(shot.at * length)));
  const pose = usesPose(task);
  return { start, length, planned, pose, ids: new Set((task.art_direction?.assets ?? []).map(asset => asset.id)) };
}

function span(first, last, max) {
  const count = Math.min(last - first + 1, max);
  return Array.from({ length: count }, (_, i) =>
    first + Math.round((last - first) * i / Math.max(count - 1, 1)));
}

function overview({length, planned}) {
  if (planned.length < 2) return span(0, length - 1, 4);
  const points = [...new Set([0, ...planned.slice(1).flatMap(f => [Math.max(f - 1, 0), f]), length - 1])];
  return span(0, points.length - 1, 6).map(i => points[i]);
}

async function render(root, output_sha256, frames, signal, components, pose = false) {
  const address = path.join(root, '.film-preview.sock');
  need((await fs.lstat(address)).isSocket(), 'film_preview_unavailable');
  active(signal);
  const raw = await new Promise((resolve, reject) => {
    const socket = net.createConnection(address);
    const abort = () => finish('film_preview_cancelled');
    const timer = setTimeout(() => finish('film_preview_timeout'), pose ? 123000 : 33000);
    function finish(error, result) {
      clearTimeout(timer);
      signal?.removeEventListener('abort', abort);
      socket.destroy();
      if (error) reject(Error(error));
      else resolve(result);
    }
    let received = '';
    socket.once('connect', () => socket.write(JSON.stringify({ output_sha256, frames, components }) + '\n'));
    socket.once('error', () => finish('film_preview_unavailable'));
    socket.once('end', () => finish('film_preview_incomplete_response'));
    socket.setEncoding('utf8');
    socket.on('data', chunk => {
      received += chunk;
      if (received.length > MiB + 16384) return finish('film_preview_response_too_large');
      if (received.includes('\n')) finish(null, received);
    });
    signal?.addEventListener('abort', abort, { once: true });
  });
  const reply = JSON.parse(raw);
  if (typeof reply?.error === 'string' && /^(?:film_)?preview_[a-z0-9_]{1,70}$/.test(reply.error)) {
    throw Error(reply.error.replace(/^preview_/, 'film_preview_'));
  }
  need(Array.isArray(reply?.images) && reply.images.length === frames.length
    && Number.isInteger(reply.remaining) && reply.remaining >= 0 && reply.remaining < 4,
    'film_preview_bad_response');
  for (const image of reply.images) {
    need(typeof image === 'string' && image.length <= 174764, 'film_preview_bad_image');
    const jpeg = Buffer.from(image, 'base64');
    need(jpeg.length <= 128 * 1024 && jpeg.toString('base64') === image && jpeg.length > 4
      && jpeg.readUInt16BE() === 0xffd8 && jpeg.readUInt16BE(jpeg.length - 2) === 0xffd9, 'film_preview_bad_image');
  }
  return reply;
}

export default function (pi) {
  const root = process.cwd(), output = path.join(root, 'output.json');
  let poseInstructions = '';
  try {
    const input = path.join(root, 'inputs', 'animation-film-module-input.json');
    const info = lstatSync(input);
    if (info.isFile() && info.size > 0 && info.size <= 4 * MiB
        && usesPose(JSON.parse(readFileSync(input, 'utf8')))) poseInstructions = POSE_INSTRUCTIONS;
  } catch { /* The authoritative read_inputs/clock validation reports missing or invalid inputs. */ }
  const checkpoints = new Map();
  let current, timing, busy = false, left = 24, bytesLeft = 3 * MiB;
  const integer = { type: 'integer', minimum: 0, maximum: 1439 };
  const slot = { type: 'integer', minimum: 1, maximum: 3 };
  const list = maxItems => ({ type: 'array', items: integer, minItems: 1, maxItems, uniqueItems: true });
  function register(name, description, properties, perform) {
    const required = Object.keys(properties).filter(key => key !== 'components');
    pi.registerTool({ name, label: name, description,
      parameters: { type: 'object', properties, required, additionalProperties: false },
      async execute(_id, args, signal) {
        active(signal);
        need(!busy, 'film_preview_busy');
        busy = true;
        try {
          need(args && typeof args === 'object' && !Array.isArray(args)
            && Object.keys(args).every(key => Object.hasOwn(properties, key))
            && required.every(key => Object.hasOwn(args, key)));
          if (required.includes('slot')) need([1, 2, 3].includes(args.slot));
          timing ??= await clock(root, signal);
          if (Object.hasOwn(args, 'components')) {
            const ids = args.components;
            need(Array.isArray(ids) && ids.length >= 1 && ids.length <= 8
              && ids.every(id => timing.ids.has(id)) && new Set(ids).size === ids.length,
              'film_preview_invalid_components');
          }
          const isFrame = n => Number.isInteger(n) && n >= 0 && n < timing.length;
          if (required.includes('frames')) {
            const f = args.frames;
            need(Array.isArray(f) && f.length >= 1 && f.length <= properties.frames.maxItems
              && f.every((n, i) => isFrame(n) && (!i || f[i - 1] < n)), 'film_preview_invalid_frames');
          }
          if (required.includes('start_frame')) {
            need(isFrame(args.start_frame) && isFrame(args.end_frame)
              && args.start_frame < args.end_frame, 'film_preview_invalid_frames');
          }
          active(signal);
          return await perform(args, signal);
        } catch (error) {
          active(signal);
          if (/^film_preview_[a-z0-9_]{1,70}$/.test(error?.message)) throw error;
          throw Error('film_preview_unavailable');
        } finally {
          busy = false;
        }
      },
    });
  }

  async function checkedCurrent(signal) {
    need(current && current.digest === sha(await fixedFile(output, 6 * MiB, signal)), 'film_preview_render_current_first');
    active(signal);
    return current;
  }

  function images(digest, frames, pairs, details) {
    const count = pairs.length;
    const bytes = pairs.reduce((sum, item) => sum + item.data.length, 0);
    need(count <= left && bytes <= bytesLeft, 'film_preview_image_budget_exhausted');
    left -= count;
    bytesLeft -= bytes;
    const summary = { output_sha256: digest, frames, scene_frames: timing.length,
      images_remaining: left, base64_bytes_remaining: bytesLeft, ...details };
    if (timing.planned.length) summary.planned_shot_starts = timing.planned;
    const content = [{ type: 'text', text: JSON.stringify(summary) }];
    for (const { frame, label, data } of pairs) {
      content.push({ type: 'text', text: label + ', local frame ' + frame + ' (' + (frame / 24).toFixed(3)
        + 's), global frame ' + (timing.start + frame) }, { type: 'image', data, mimeType: 'image/jpeg' });
    }
    return { content, details: summary };
  }

  async function inspect(frames, signal, components) {
    need(frames.length <= left && bytesLeft > 0, 'film_preview_image_budget_exhausted');
    const bytes = await fixedFile(output, 6 * MiB, signal), digest = sha(bytes);
    const result = await render(root, digest, frames, signal, components, timing.pose && !components);
    need(sha(await fixedFile(output, 6 * MiB, signal)) === digest, 'film_preview_file_changed');
    active(signal);
    const label = components ? 'study (row order) ' + components.join(', ') : 'current';
    const samples = frames.map((frame, i) => ({ frame, label, data: result.images[i] }));
    const details = { remaining: result.remaining };
    if (timing.pose && !components) {
      const report = result.pose_report;
      need(report && typeof report === 'object' && !Array.isArray(report)
        && Object.keys(report).sort().join(',') === 'errors,events,frames,risks'
        && report.frames === timing.length
        && ['errors', 'risks', 'events'].every(key => Array.isArray(report[key]) && report[key].length <= 24
          && report[key].every(row => row && typeof row === 'object' && !Array.isArray(row)
            && Object.keys(row).sort().join(',') === 'code,frame' && isFinite(row.frame)
            && Number.isInteger(row.frame) && row.frame >= 0 && row.frame < timing.length
            && typeof row.code === 'string' && /^[a-z0-9_]{1,40}$/.test(row.code)))
        && report.errors.length === 0, 'film_preview_bad_pose_report');
      details.pose_report = report;
    }
    if (components) details.components = components;
    if (timing.ids.size) {
      need(Array.isArray(result.painted) && result.painted.every(id => timing.ids.has(id)),
        'film_preview_bad_response');
      details.painted = result.painted;
      details.not_painted = [...(components || timing.ids)].filter(id => !result.painted.includes(id));
      if (!components) {
        need(Array.isArray(result.needs_study) && result.needs_study.every(id => timing.ids.has(id)),
          'film_preview_bad_response');
        details.needs_study = result.needs_study;
      }
    }
    const view = images(digest, frames, samples, details);
    if (current?.digest !== digest || current.label !== label)
      current = { digest, bytes, label, seen: new Map() };
    for (const { frame, data } of samples) current.seen.set(frame, data);
    return view;
  }

  function receipt(action, slot) {
    const details = { action, slot, output_sha256: current.digest, cached_frames: [...current.seen.keys()] };
    return { content: [{ type: 'text', text: JSON.stringify(details) }], details };
  }

  register('render_preview', `Preview up to six local frames around planned cuts or four evenly spaced
frames without cuts. Inspect action windows separately. No acceptance or publication.
When art_direction is supplied, stage scene_plan.action and blocking according to style and continuity.
shots[].at is normalized scene progress. Inspect hard poses and both sides of cuts. If an action reads
poorly, reblock the camera, cut or change shot size within this scene, respecting explicit user limits.
Keep approved speech, timing, action and boundary continuity. Compare matching frames before/after and
explain the final shot plan, cut frames and any changes in strategy.` + poseInstructions, {},
    (_, signal) => inspect(overview(timing), signal));
  register('inspect_frames', `Preview 1–6 increasing zero-based local frames at 24 fps including silence.
For art_direction.assets use Canvas. Put each new scene or prop in a self-contained
modules/<target.namespace>/art/<id>.mjs exporting only function draw(ctx,frame,options={}).
Draw synchronously on an attached 2D canvas, no imports. Supply defaults for 1280×720.
Pinned art_direction.components are inserted at these paths. Never rewrite them.
Pass components:[id,...] for a study grid in row order. You can start with just module.files
in output.json. Save, edit, recheck and compare the same ordered components.
Import the same draw functions in the final scene and call them in renderAt. Omit components
for a scene preview. Every assigned asset must paint in the final scene previews. Recheck
needs_study IDs after edits. Batch studies in one call. They share the four renders and cannot
replace a scene preview.`,
    { frames: list(6), components: { type: 'array', minItems: 1, maxItems: 8, uniqueItems: true,
      items: { type: 'string', pattern: '^[a-z][a-z0-9_-]{0,47}$' } } },
    ({ frames, components }, signal) => inspect(frames, signal, components));
  register('inspect_motion', `Preview up to six evenly spaced local frames from start_frame through
end_frame inclusive at 24 fps. Use a six-frame window for consecutive poses.
For a locked actor, read scene.instruction and constraints.online_characters. Where storyPose is
available, use its coordinated hands, grip, face and prop path for the rehearsed beat. Keep the same
camera transform for all of them. Draw a prop only once. If a reusable prop replaces the rehearsal
stand-in, position it at pose.prop instead of calling drawStoryProp as well. Inspect contact windows.`,
    { start_frame: integer, end_frame: integer }, ({ start_frame, end_frame }, signal) => inspect(span(start_frame, end_frame, 6), signal));
  register('save_checkpoint', 'Keep the current previewed output.json and its inspected frames in memory. Replaces this slot for the current attempt only.', { slot },
    async ({ slot }, signal) => {
      const draft = await checkedCurrent(signal);
      checkpoints.set(slot, { ...draft, seen: new Map(draft.seen) });
      return receipt('saved', slot);
    });
  register('compare_versions', 'Pair 1–3 increasing frame numbers already inspected in both the saved slot and current draft. Uses the image budget without rendering again.',
    { slot, frames: list(3) }, async ({ slot, frames }, signal) => {
      const saved = checkpoints.get(slot);
      need(saved, 'film_preview_empty_slot');
      const draft = await checkedCurrent(signal);
      need(saved.label === draft.label, 'film_preview_matching_scope_required');
      const pairs = frames.flatMap(frame => {
        need(saved.seen.has(frame) && draft.seen.has(frame), 'film_preview_matching_frames_required');
        return [{ frame, label: 'checkpoint ' + slot + ' ' + saved.label, data: saved.seen.get(frame) },
          { frame, label: draft.label, data: draft.seen.get(frame) }];
      });
      return images(draft.digest, frames, pairs, { slot, checkpoint_sha256: saved.digest });
    });
  register('restore_checkpoint', 'Atomically replace output.json with the previewed bytes saved in this slot. Unsaved edits are discarded.', { slot },
    async ({ slot }, signal) => {
      const saved = checkpoints.get(slot);
      need(saved, 'film_preview_empty_slot');
      await restore(output, saved.bytes, signal);
      current = { ...saved, seen: new Map(saved.seen) };
      return receipt('restored', slot);
    });
}
