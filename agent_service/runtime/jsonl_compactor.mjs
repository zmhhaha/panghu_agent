// Bounded pi-cage print-mode transport. This file never changes model/tool data
// inside Pi: it only removes repeated snapshots from the diagnostic stdout wire.
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';

export const LIMITS = Object.freeze({
  rawBytes: 512 * 1024 * 1024,
  lineBytes: 4 * 1024 * 1024,
  rawLineBytes: 64 * 1024 * 1024,
  outputBytes: 32 * 1024 * 1024,
  events: 100000,
});

// Only the fixed original-input tool has an image-heavy diagnostic copy.
// Never mutate Pi's objects: parsing this stdout line creates a private copy.
// Hash the exact base64 string, without decoding or changing model image bytes.
function originalInputImage(part) {
  if (!part || part.type !== 'image' || typeof part.data !== 'string'
      || Object.keys(part).length !== 3 || !Object.hasOwn(part, 'mimeType')
      || !['image/png', 'image/jpeg'].includes(part.mimeType)) return false;
  const data = part.data;
  if (!data.length || data.length % 4 || data.length > 4 * Math.ceil(2 * 1024 * 1024 / 3)) return false;
  const padding = data.endsWith('==') ? 2 : data.endsWith('=') ? 1 : 0;
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
  let last = 0;
  // A linear scan avoids regexp recursion and a full decoded-image allocation.
  for (let i = 0; i < data.length - padding; i++) {
    last = alphabet.indexOf(data[i]);
    if (last < 0) return false;
  }
  if ((padding === 2 && (last & 15)) || (padding === 1 && (last & 3))) return false;
  const bytes = data.length / 4 * 3 - padding;
  if (bytes > 2 * 1024 * 1024) return false;
  const prefix = Buffer.from(data.slice(0, 12), 'base64');
  return part.mimeType === 'image/png'
    ? prefix.length >= 8 && prefix.subarray(0, 8).equals(Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]))
    : prefix.length >= 3 && prefix[0] === 255 && prefix[1] === 216 && prefix[2] === 255;
}

function compactInputResult(result) {
  if (!result || !Array.isArray(result.content)
      || result.content.filter(part => part?.type === 'image').length > 64) return 0;
  let saved = 0;
  result.content = result.content.map(part => {
    if (!originalInputImage(part)) return part;
    const { data, ...metadata } = part;
    const receipt = { ...metadata, data_omitted: true, data_bytes: Buffer.byteLength(data),
      data_sha256: createHash('sha256').update(data, 'utf8').digest('hex') };
    const reduction = Buffer.byteLength(JSON.stringify(part)) - Buffer.byteLength(JSON.stringify(receipt));
    if (reduction <= 0) return part;
    saved += reduction;
    return receipt;
  });
  return saved;
}

function compactInputMessage(message) {
  return message?.role === 'toolResult' && message.toolName === 'read_inputs' ? compactInputResult(message) : 0;
}

function compactInputCopies(event) {
  let saved = 0;
  if (event.toolName === 'read_inputs') {
    if (event.type === 'tool_execution_end') saved += compactInputResult(event.result);
    if (event.type === 'tool_execution_update') saved += compactInputResult(event.partialResult);
  }
  if (event.type === 'message_start' || event.type === 'message_end') saved += compactInputMessage(event.message);
  if (event.type === 'turn_end' && Array.isArray(event.toolResults)) {
    for (const message of event.toolResults) saved += compactInputMessage(message);
  }
  if (event.type === 'agent_end' && Array.isArray(event.messages)) {
    for (const message of event.messages) saved += compactInputMessage(message);
  }
  return saved;
}

export class CompactStream {
  constructor(write, limits = LIMITS) {
    this.write = write;
    this.limits = { ...limits, rawLineBytes: limits.rawLineBytes ?? limits.lineBytes };
    this.pending = '';
    this.pendingBytes = 0;
    this.decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
    this.failed = false;
    this.stats = { raw_bytes: 0, raw_lines: 0, raw_max_line_bytes: 0,
      output_bytes: 0, output_lines: 0, output_max_line_bytes: 0,
      message_updates: 0, tool_updates: 0 };
  }

  output(value) {
    const text = JSON.stringify(value) + '\n';
    const bytes = Buffer.byteLength(text);
    if (bytes > this.limits.lineBytes || this.stats.output_bytes + bytes > this.limits.outputBytes) {
      this.fail('runtime_output_limit');
      return;
    }
    this.stats.output_bytes += bytes;
    this.stats.output_lines++;
    this.stats.output_max_line_bytes = Math.max(this.stats.output_max_line_bytes, bytes);
    this.write(text);
  }

  metrics() {
    return { type: 'runtime_output_stats', ...this.stats };
  }

  fail(code) {
    if (this.failed) return;
    this.failed = true;
    this.pending = '';
    this.pendingBytes = 0;
    // A small fixed diagnostic is outside the compactor's output budget. The
    // Python controller still bounds every physical stdout/stderr byte.
    this.write(JSON.stringify(this.metrics()) + '\n');
    this.write(JSON.stringify({ type: 'runtime_stream_error', code }) + '\n');
  }

  feed(chunk) {
    if (this.failed) return;
    let text;
    if (typeof chunk !== 'string' && !Buffer.isBuffer(chunk)) return this.fail('runtime_protocol_error');
    this.stats.raw_bytes += Buffer.isBuffer(chunk) ? chunk.length : Buffer.byteLength(chunk);
    if (this.stats.raw_bytes > this.limits.rawBytes) return this.fail('runtime_raw_output_limit');
    try {
      // Pi writes strings: keep that path free of a full-size Buffer copy.
      // Buffers may split UTF-8 characters; changing to strings with an
      // incomplete byte sequence is a protocol error, not replacement text.
      if (typeof chunk === 'string') {
        this.decoder.decode();
        text = chunk;
      } else {
        text = this.decoder.decode(chunk, { stream: true });
      }
    } catch { return this.fail('runtime_protocol_error'); }
    // print-mode writes one complete JSON line. Bound partial writes too, so
    // an unterminated or unexpectedly large line cannot grow retained memory.
    let start = 0;
    for (;;) {
      const end = text.indexOf('\n', start);
      const part = end < 0 ? text.slice(start) : text.slice(start, end);
      const partBytes = Buffer.byteLength(part);
      if (this.pendingBytes + partBytes + 1 > this.limits.rawLineBytes) {
        return this.fail('runtime_raw_line_limit');
      }
      this.pending += part;
      this.pendingBytes += partBytes;
      if (end < 0) return;
      const line = this.pending;
      this.pending = '';
      this.pendingBytes = 0;
      this.stats.raw_lines++;
      this.stats.raw_max_line_bytes = Math.max(this.stats.raw_max_line_bytes, Buffer.byteLength(line) + 1);
      if (this.stats.raw_lines > this.limits.events) return this.fail('runtime_event_limit');
      let event;
      try { event = JSON.parse(line); } catch { return this.fail('runtime_protocol_error'); }
      if (!event || Array.isArray(event) || typeof event.type !== 'string') return this.fail('runtime_protocol_error');
      const savedImageBytes = compactInputCopies(event);
      // A larger raw ceiling is exclusively for image copies in read_inputs.
      // Check before dropping snapshots, so unrelated channels cannot borrow it.
      if (Buffer.byteLength(line) + 1 - Math.max(0, savedImageBytes) > this.limits.lineBytes) {
        return this.fail('runtime_output_line_limit');
      }
      if (event.type === 'message_update') {
        this.stats.message_updates++;
        const update = event.assistantMessageEvent;
        if (!update || Array.isArray(update) || typeof update.type !== 'string') return this.fail('runtime_protocol_error');
        // Pi repeats the same growing assistant in both fields. Preserve
        // each delta and its metadata exactly, never the two cumulative copies.
        const { partial: _partial, ...delta } = update;
        event = { type: event.type, assistantMessageEvent: delta };
      } else if (event.type === 'tool_execution_update') {
        this.stats.tool_updates++;
        // The terminal tool_execution_end retains the complete bounded result.
        event = { type: event.type };
      } else if (event.type === 'turn_end') {
        // message_end already carried the complete assistant. Keep precisely
        // the identity/error fields that the Python adapter verifies again.
        const message = event.message;
        event = { type: event.type };
        if (message && typeof message === 'object' && !Array.isArray(message)) {
          event.message = {};
          for (const key of ['role', 'provider', 'model', 'stopReason', 'errorMessage']) {
            if (Object.hasOwn(message, key)) event.message[key] = message[key];
          }
        }
      } else if (event.type === 'agent_end') {
        event = { type: event.type };
      }
      this.output(event);
      if (this.failed) return;
      if (this.stats.raw_lines % 256 === 0 || event.type === 'agent_end') this.output(this.metrics());
      if (this.failed) return;
      start = end + 1;
      if (start === text.length) return;
    }
  }

  finish() {
    if (this.failed) return;
    try { this.decoder.decode(); } catch { return this.fail('runtime_protocol_error'); }
    if (this.pending) this.fail('runtime_protocol_error');
  }
}

// Only the trusted controller's explicit --import activates the writer. Ordinary
// test imports use the pure bounded parser above. No environment or job-selected
// loader path is accepted by the controller.
if (process.execArgv.includes(fileURLToPath(import.meta.url)) || process.execArgv.includes(import.meta.url)) {
  const nativeWrite = process.stdout.write.bind(process.stdout);
  let output = [];
  const compact = new CompactStream(text => output.push(text));
  process.stdout.write = function (chunk, encoding, callback) {
    if (typeof encoding === 'function') { callback = encoding; encoding = undefined; }
    // The pinned print mode writes UTF-8 strings. Reject an unreviewed encoding
    // rather than reinterpret arbitrary bytes or emit undecodable JSON.
    if (encoding && encoding !== 'utf8' && encoding !== 'utf-8') compact.fail('runtime_protocol_error');
    else compact.feed(chunk);
    const text = output.join('');
    output = [];
    if (compact.failed) {
      nativeWrite(text, 'utf8', () => process.exit(70));
      return false;
    }
    if (text) return nativeWrite(text, 'utf8', callback);
    if (callback) queueMicrotask(callback);
    return true;
  };
  process.on('beforeExit', () => {
    compact.finish();
    if (output.length) {
      const text = output.join(''); output = [];
      nativeWrite(text);
      process.exitCode = 70;
    }
  });
}
