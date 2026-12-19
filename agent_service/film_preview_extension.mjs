// Pi author-only, attempt-local visual feedback. The host owns all rendering.
import { createHash, randomUUID } from 'node:crypto';
import { constants } from 'node:fs';
import fs from 'node:fs/promises';
import net from 'node:net';
import path from 'node:path';

const MiB = 1024 * 1024;
const sha = bytes => createHash('sha256').update(bytes).digest('hex');
const need = (ok, code = 'film_preview_invalid_arguments') => { if (!ok) throw Error(code); };
const active = signal => need(!signal?.aborted, 'film_preview_cancelled');
const same = (a, b) => a.dev === b.dev && a.ino === b.ino && a.size === b.size
  && a.mtimeMs === b.mtimeMs && a.ctimeMs === b.ctimeMs && b.nlink === 1;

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
  const context = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)).film_context;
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
  return { start, length };
}

function span(first, last, max) {
  const count = Math.min(last - first + 1, max);
  return Array.from({ length: count }, (_, i) =>
    first + Math.round((last - first) * i / Math.max(count - 1, 1)));
}

async function render(root, output_sha256, frames, signal) {
  const address = path.join(root, '.film-preview.sock');
  need((await fs.lstat(address)).isSocket(), 'film_preview_unavailable');
  active(signal);
  const raw = await new Promise((resolve, reject) => {
    const socket = net.createConnection(address);
    const abort = () => finish('film_preview_cancelled');
    const timer = setTimeout(() => finish('film_preview_timeout'), 33000);
    function finish(error, result) {
      clearTimeout(timer);
      signal?.removeEventListener('abort', abort);
      socket.destroy();
      if (error) reject(Error(error));
      else resolve(result);
    }
    let received = '';
    socket.once('connect', () => socket.write(JSON.stringify({ output_sha256, frames }) + '\n'));
    socket.once('error', () => finish('film_preview_unavailable'));
    socket.once('end', () => finish('film_preview_incomplete_response'));
    socket.setEncoding('utf8');
    socket.on('data', chunk => {
      received += chunk;
      if (received.length > MiB + 4096) return finish('film_preview_response_too_large');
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
  const checkpoints = new Map();
  let current, timing, busy = false, left = 24, bytesLeft = 3 * MiB;
  const integer = { type: 'integer', minimum: 0, maximum: 1439 };
  const slot = { type: 'integer', minimum: 1, maximum: 3 };
  const list = maxItems => ({ type: 'array', items: integer, minItems: 1, maxItems, uniqueItems: true });
  function register(name, description, properties, perform) {
    const required = Object.keys(properties);
    pi.registerTool({ name, label: name, description,
      parameters: { type: 'object', properties, required, additionalProperties: false },
      async execute(_id, args, signal) {
        active(signal);
        need(!busy, 'film_preview_busy');
        busy = true;
        try {
          need(args && typeof args === 'object' && !Array.isArray(args)
            && Object.keys(args).length === required.length && required.every(key => Object.hasOwn(args, key)));
          if (required.includes('slot')) need([1, 2, 3].includes(args.slot));
          timing ??= await clock(root, signal);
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
    const content = [{ type: 'text', text: JSON.stringify(summary) }];
    for (const { frame, label, data } of pairs) {
      content.push({ type: 'text', text: label + ', local frame ' + frame + ' (' + (frame / 24).toFixed(3)
        + 's), global frame ' + (timing.start + frame) }, { type: 'image', data, mimeType: 'image/jpeg' });
    }
    return { content, details: summary };
  }

  async function inspect(frames, signal) {
    need(frames.length <= left && bytesLeft > 0, 'film_preview_image_budget_exhausted');
    const bytes = await fixedFile(output, 6 * MiB, signal), digest = sha(bytes);
    const result = await render(root, digest, frames, signal);
    need(sha(await fixedFile(output, 6 * MiB, signal)) === digest, 'film_preview_file_changed');
    active(signal);
    const samples = frames.map((frame, i) => ({ frame, label: 'current', data: result.images[i] }));
    const view = images(digest, frames, samples, { remaining: result.remaining });
    if (current?.digest !== digest) current = { digest, bytes, seen: new Map() };
    for (const { frame, data } of samples) current.seen.set(frame, data);
    return view;
  }

  function receipt(action, slot) {
    const details = { action, slot, output_sha256: current.digest, cached_frames: [...current.seen.keys()] };
    return { content: [{ type: 'text', text: JSON.stringify(details) }], details };
  }

  register('render_preview', 'Preview four evenly spaced frames of the current output.json. Use before finalizing, and inspect action windows separately. No acceptance or publication.', {},
    (_, signal) => inspect(span(0, timing.length - 1, 4), signal));
  register('inspect_frames', 'Preview 1–6 strictly increasing local frame numbers at 24 fps, zero-based, including scene silence.', { frames: list(6) },
    ({ frames }, signal) => inspect(frames, signal));
  register('inspect_motion', 'Preview up to six evenly spaced local frames from start_frame through end_frame inclusive at 24 fps. Use a six-frame window for consecutive poses.',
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
      const pairs = frames.flatMap(frame => {
        need(saved.seen.has(frame) && draft.seen.has(frame), 'film_preview_matching_frames_required');
        return [{ frame, label: 'checkpoint ' + slot, data: saved.seen.get(frame) },
          { frame, label: 'current', data: draft.seen.get(frame) }];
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
