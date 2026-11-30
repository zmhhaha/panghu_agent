// Platform-owned fixed Python validation; no model-selected command or source execution.
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import registerReader from './read_compilation_large_extension.mjs';

const run = promisify(execFile);
const trustedRoot = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const python = process.platform === 'win32' ? 'python' : '/opt/agent-service/.venv/bin/python';

export async function checkCompilationOutput(params, signal) {
  if (!params || Object.keys(params).length !== 1 || typeof params.input_sha256 !== 'string'
      || !/^[0-9a-f]{64}$/.test(params.input_sha256)) throw new Error('compilation_check_parameters_invalid');
  if (signal?.aborted) throw new Error('compilation_check_cancelled');
  const env = { ...process.env, PYTHONPATH: trustedRoot, PYTHONSAFEPATH: '1', PYTHONDONTWRITEBYTECODE: '1' };
  delete env.PYTHONHOME; delete env.PYTHONSTARTUP;
  const { stdout } = await run(python, ['-B', '-P', '-m', 'agent_service.compilation_large_preflight', params.input_sha256], {
    cwd: path.resolve(process.cwd()), env, shell: false, signal, timeout: 120000,
    maxBuffer: 32768, windowsHide: true,
  });
  const report = JSON.parse(stdout);
  if (report.input_sha256 !== params.input_sha256 || typeof report.valid !== 'boolean'
      || report.read_only !== true || !Array.isArray(report.errors)) throw new Error('compilation_check_report_invalid');
  return { content: [{ type: 'text', text: JSON.stringify(report) }],
    details: { source: 'fixed-read-only-compilation-output-check', readOnly: true } };
}

export default function (pi) {
  registerReader(pi);
  pi.registerTool({ name: 'check_compilation_output', label: 'Check authored WikiSkill output',
    description: 'After writing fixed output.json, check the full first compilation or incremental patch using the platform Python validators. The command, module and paths are fixed; source records are never executed. Read-only structural feedback, no prose repair, factual/visual approval or publication. Correct errors yourself and check again.',
    parameters: { type: 'object', properties: { input_sha256: { type: 'string', pattern: '^[0-9a-f]{64}$' } },
      required: ['input_sha256'], additionalProperties: false },
    execute: async (_id, params, signal) => checkCompilationOutput(params, signal),
  });
}
