import { execFile } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const run = promisify(execFile);
const packageRoot = process.platform === 'win32'
  ? path.dirname(path.dirname(fileURLToPath(import.meta.url)))
  : '/opt/agent-service';
const python = process.platform === 'win32' ? 'python' : packageRoot + '/.venv/bin/python';
const checker = [
  'import json, sys',
  'from pathlib import Path',
  'from agent_service.profiles.video_animation_skill_method import check_author_draft',
  'print(json.dumps(check_author_draft(Path(sys.argv[1]))))',
].join('\n');

export default function (pi) {
  pi.on('tool_result', async (event, context) => {
    if (event.toolName !== 'write' || event.isError || typeof event.input?.path !== 'string') return;
    const workspace = context.cwd;
    if (path.resolve(workspace, event.input.path) !== path.join(workspace, 'output.json')) return;

    let report;
    try {
      const env = { PYTHONPATH: packageRoot };
      if (process.platform === 'win32') env.SystemRoot = process.env.SystemRoot;
      const { stdout } = await run(python, ['-P', '-B', '-c', checker, workspace], {
        cwd: packageRoot, env, timeout: 10000, maxBuffer: 16384,
      });
      report = JSON.parse(stdout);
      if (typeof report?.valid !== 'boolean' || !Array.isArray(report.errors)) {
        throw new Error('invalid_animation_method_check_report');
      }
    } catch {
      report = { valid: false, errors: [{ path: '$', code: 'animation_method_output_check_unavailable' }] };
    }
    return {
      content: [{ type: 'text', text: JSON.stringify(report) }],
      details: { animation_method_output_check: report },
      isError: !report.valid,
    };
  });
}
