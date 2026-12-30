const SHA256 = /^[a-f0-9]{64}$/;
const signature = [137, 80, 78, 71, 13, 10, 26, 10];
const integer = (value, low, high) => Number.isSafeInteger(value) && value >= low && value <= high;

async function verifiedPng(raw, expected, width, height) {
  if (!(raw instanceof Uint8Array) || raw.byteLength < 45 || raw.byteLength > 4 * 1024 * 1024) {
    throw new Error('python2d_frame_budget');
  }
  // Snapshot the caller's bytes before the first async boundary.
  const bytes = new Uint8Array(raw);
  const header = new DataView(bytes.buffer);
  if (!signature.every((byte, i) => bytes[i] === byte)
      || header.getUint32(8) !== 13 || header.getUint32(12) !== 0x49484452
      || header.getUint32(16) !== width || header.getUint32(20) !== height
      || bytes[24] !== 8 || bytes[25] !== 6) throw new Error('python2d_frame_invalid');
  for (let offset = 33; offset < bytes.length;) {
    if (offset + 12 > bytes.length || header.getUint32(offset + 4) === 0x6163544c) {
      throw new Error('python2d_frame_invalid');
    }
    offset += header.getUint32(offset) + 12;
    if (offset > bytes.length) throw new Error('python2d_frame_invalid');
  }
  const hash = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes));
  const hex = Array.from(hash, byte => byte.toString(16).padStart(2, '0')).join('');
  if (hex !== expected) throw new Error('python2d_frame_changed');
  return new Blob([bytes], {type: 'image/png'});
}

/** Own a transparent canvas for one placement. The host provides bytes, never a URL. */
export function createPython2DFrameLayer({canvas, descriptor, placement, readFrame}) {
  const {width, height, frame_count: count, binding, hashes} = descriptor ?? {};
  const start = placement?.global_start_frame;
  if (descriptor?.schema !== 'video.python2d-frames.v1' || typeof binding !== 'string' || !SHA256.test(binding)
      || descriptor.fps !== 24 || !integer(width, 1, 1280) || !integer(height, 1, 720)
      || !integer(count, 1, 192) || !Array.isArray(hashes) || hashes.length !== count
      || !Array.from(hashes).every(hash => typeof hash === 'string' && SHA256.test(hash))
      || typeof readFrame !== 'function') throw new Error('python2d_descriptor_invalid');
  if (placement?.schema !== 'video.python2d-placement.v1' || placement.binding !== binding
      || placement.frame_count !== count || !Number.isSafeInteger(placement.project_frame_count)
      || !integer(start, 0, placement.project_frame_count - count)) throw new Error('python2d_placement_invalid');
  const frozenHashes = hashes.slice();
  if (!canvas || typeof canvas.getContext !== 'function') throw new Error('python2d_canvas_invalid');
  const context = canvas.getContext('2d', {alpha: true});
  if (!context || context.getContextAttributes?.().alpha === false) throw new Error('python2d_alpha_required');
  canvas.width = width;
  canvas.height = height;
  const clear = () => context.clearRect(0, 0, width, height);
  let generation = 0, active = 0, waiting = null, disposed = false;

  async function draw(local, ticket) {
    active++;
    try {
      const bytes = await readFrame(local);
      if (ticket !== generation) return null;
      const png = await verifiedPng(bytes, frozenHashes[local], width, height);
      if (ticket !== generation) return null;
      const bitmap = await createImageBitmap(png, {imageOrientation: 'none'});
      try {
        if (ticket !== generation) return null;
        if (bitmap.width !== width || bitmap.height !== height) throw new Error('python2d_frame_invalid');
        clear();
        context.drawImage(bitmap, 0, 0);
        return local;
      } finally {
        bitmap.close();
      }
    } catch (error) {
      if (ticket !== generation) return null;
      clear();
      throw error;
    } finally {
      active--;
      if (waiting) {
        const next = waiting;
        waiting = null;
        next.resolve(draw(next.local, next.ticket));
      }
    }
  }

  function invalidate() {
    generation++;
    waiting?.resolve(null);
    waiting = null;
  }

  return {
    async seek(globalFrame) {
      if (disposed) throw new Error('python2d_disposed');
      if (!Number.isSafeInteger(globalFrame) || globalFrame < 0) throw new Error('python2d_clock_invalid');
      invalidate();
      const local = globalFrame - start;
      if (local < 0 || local >= count) {
        clear();
        return null;
      }
      // Two in-flight frames and one replaceable target bound a burst of scrubbing.
      if (active < 2) return draw(local, generation);
      return new Promise(resolve => { waiting = {resolve, local, ticket: generation}; });
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      invalidate();
      clear();
    },
  };
}

/** Offline film adapter. Only read batches under the version's own project directory. */
export async function mountPython2DFrameLayer(canvas, resourceVersionId, placement) {
  if (typeof resourceVersionId !== 'string' || !SHA256.test(resourceVersionId)) {
    throw new Error('python2d_resource_invalid');
  }
  const base = '/project/assets/python2d/' + resourceVersionId + '/';
  async function json(name) {
    const response = await fetch(base + name + '.json');
    if (!response.ok) throw new Error('python2d_film_asset_missing');
    return response.json();
  }
  const descriptor = await json('manifest');
  let loaded = -1, batch = null;
  async function readFrame(local) {
    const index = Math.floor(local / 8);
    if (loaded !== index) {
      loaded = index;
      batch = json(index);
    }
    const rows = await batch;
    const encoded = rows?.[local % 8];
    if (!Array.isArray(rows) || typeof encoded !== 'string' || encoded.length > 5592408) {
      throw new Error('python2d_film_asset_invalid');
    }
    return Uint8Array.from(atob(encoded), c => c.charCodeAt(0));
  }
  const layer = createPython2DFrameLayer({canvas, descriptor, placement, readFrame});
  return {
    renderAt(context) { return layer.seek(context.global_frame); },
    dispose() { layer.dispose(); batch = null; },
  };
}
