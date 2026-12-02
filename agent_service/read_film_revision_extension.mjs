// Fixed task and revision-evidence reader for the vision-enabled film author.
import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { lstat, open, readdir, realpath } from 'node:fs/promises';
import path from 'node:path';
import { readInputs as readOrdinaryInputs } from './read_skill_task_extension.mjs';

const TASK = 'animation-film-module-input.json';
const EVIDENCE = 'film-shot-revision-evidence.json';
const DIRECTORY = 'animation-skills';
const MAX_IMAGE_BYTES = 2 * 1024 * 1024;
const decoder = new TextDecoder('utf-8', { fatal: true });
const need = value => { if (!value) throw new Error('film_revision_input_invalid'); };
const abort = signal => { if (signal?.aborted) throw new Error('film_revision_input_cancelled'); };

async function readFile(root, name, maximum, signal) {
  abort(signal);
  const file = path.join(root, name), before = await lstat(file);
  need(before.isFile() && !before.isSymbolicLink() && before.nlink === 1
    && before.size > 0 && before.size <= maximum);
  const handle = await open(file, constants.O_RDONLY | (constants.O_NOFOLLOW || 0));
  try {
    const opened = await handle.stat();
    need(opened.isFile() && opened.dev === before.dev && opened.ino === before.ino
      && opened.nlink === 1 && opened.size === before.size);
    const buffer = Buffer.alloc(before.size + 1);
    let used = 0;
    while (used < buffer.length) {
      abort(signal);
      const { bytesRead } = await handle.read(buffer, used, buffer.length - used, used);
      if (!bytesRead) break;
      used += bytesRead;
    }
    const after = await handle.stat();
    need(used === before.size && after.size === before.size
      && after.mtimeMs === before.mtimeMs && after.ctimeMs === before.ctimeMs);
    return buffer.subarray(0, used);
  } finally {
    await handle.close();
  }
}

export async function readFilmRevisionInputs(params, signal) {
  need(params && typeof params === 'object' && !Array.isArray(params) && Object.keys(params).length === 0);
  abort(signal);
  const root = path.resolve(process.cwd(), 'inputs');
  const rootInfo = await lstat(root);
  need(rootInfo.isDirectory() && !rootInfo.isSymbolicLink() && await realpath(root) === root);
  const names = await readdir(root);
  if (names.length === 2) return readOrdinaryInputs(params, signal);

  const directory = path.join(root, DIRECTORY), directoryInfo = await lstat(directory);
  need(directoryInfo.isDirectory() && !directoryInfo.isSymbolicLink() && await realpath(directory) === directory);
  need(names.includes(TASK) && names.includes(EVIDENCE) && names.length >= 4 && names.length <= 7);
  const files = [], content = [];
  let totalBytes = 0;
  async function jsonInput(name, maximum) {
    const raw = await readFile(root, name, maximum, signal);
    const text = decoder.decode(raw), value = JSON.parse(text);
    content.push({ type: 'text', text: 'Input file: ' + name + '\n' + text });
    totalBytes += raw.length;
    files.push({ name, bytes: raw.length, mediaType: 'application/json' });
    return value;
  }
  await jsonInput(TASK, 2 * 1024 * 1024);
  const evidence = await jsonInput(EVIDENCE, 16 * 1024);
  need(evidence.schema === 'video.film-shot-revision-evidence.v1'
    && Array.isArray(evidence.frames) && evidence.frames.length === names.length - 3);
  for (const [index, row] of evidence.frames.entries()) {
    const png = row.media_type === 'image/png';
    const name = 'frame-' + String(index + 1).padStart(2, '0') + (png ? '.png' : '.jpg');
    need((png || row.media_type === 'image/jpeg') && row.file_name === name && names.includes(name));
    const raw = await readFile(root, name, MAX_IMAGE_BYTES, signal);
    const signature = png ? Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]) : Buffer.from([255, 216, 255]);
    need(raw.length === row.bytes && raw.subarray(0, signature.length).equals(signature)
      && createHash('sha256').update(raw).digest('hex') === row.sha256);
    content.push({ type: 'text', text: 'Input file: ' + name });
    content.push({ type: 'image', data: raw.toString('base64'), mimeType: row.media_type });
    files.push({ name, bytes: raw.length, mediaType: row.media_type });
    totalBytes += raw.length;
  }
  abort(signal);
  return { content, details: { source: 'fixed-film-revision-inputs', files, totalBytes,
    skill_bodies: 'use_skill_search_and_skill_read' } };
}

export default function (pi) {
  pi.registerTool({ name: 'read_inputs', label: 'Read the film module task',
    description: 'Read the frozen task and the exact original revision images when attached. Skill bodies remain available through skill_search and skill_read. No paths are accepted.',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
    execute: async (_id, params, signal) => readFilmRevisionInputs(params, signal) });
}
