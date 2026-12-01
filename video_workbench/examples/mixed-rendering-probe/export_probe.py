"""Run the ordinary full-project export entry on the synthetic mixed fixture."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from agent_service.contracts import canonical_bytes
from video_workbench.hyperframes_film_export import export_film_browser_bundle

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--bundle', type=Path, required=True)
parser.add_argument('--expected-sha', required=True)
parser.add_argument('--out', type=Path, required=True)
parser.add_argument('--playwright-module', default='C:/Users/4770_2070super/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright-core/index.mjs')
parser.add_argument('--browser', default='C:/Users/4770_2070super/AppData/Local/ms-playwright/chromium_headless_shell-1228/chrome-headless-shell-win64/chrome-headless-shell.exe')
parser.add_argument('--hyperframes-dist', default='D:/codex-work/operations/scene-space-adaptation-20261122/render-npm/node_modules/hyperframes/dist')
args = parser.parse_args()
args.out.mkdir(parents=True, exist_ok=False)
scratch = args.out / 'scratch'
scratch.mkdir()
files = {path.relative_to(args.bundle).as_posix():path.read_bytes()
    for path in args.bundle.rglob('*') if path.is_file()}
playwright = Path(args.playwright_module)
playwright_module = playwright.resolve().as_uri() if playwright.is_file() else args.playwright_module
try:
    result = export_film_browser_bundle(files, expected_bundle_sha256=args.expected_sha,
        scratch_dir=scratch.resolve(), playwright_module=playwright_module,
        chromium_path=args.browser, hyperframes_dist=args.hyperframes_dist, timeout_seconds=180)
except Exception as error:
    (args.out / 'failure.json').write_text(json.dumps(dict(error=str(error),
        diagnostic=getattr(error, 'process_diagnostic', None), media_probe=getattr(error, 'media_probe', None))), encoding='utf-8')
    raise
media = args.out / 'technical-fixture.mp4'
media.write_bytes(result.data)
for name, value in [('export-receipt.json', result.receipt), ('capture.json', result.capture), ('audio-mix.json', result.audio_mix)]:
    (args.out / name).write_bytes(canonical_bytes(value))
probe = json.loads(subprocess.check_output([shutil.which('ffprobe'), '-v', 'error', '-count_frames',
    '-show_streams', '-show_format', '-of', 'json', str(media)], timeout=20))
(args.out / 'ffprobe.json').write_bytes(canonical_bytes(probe))
subprocess.run([shutil.which('ffmpeg'), '-v', 'error', '-xerror', '-nostdin', '-i', str(media),
    '-map', '0:v:0', '-map', '0:a:0', '-f', 'null', '-'], check=True, timeout=20)
contexts = {}
for row in result.capture['probe']['observations']:
    for realm in row['realms']:
        observed = realm['observation']
        assert observed['pending_animation_frames'] == 0
        engine = observed['engine']
        contexts[engine] = max(contexts.get(engine, 0), len(observed['contexts']))
summary = dict(schema='video.mixed-composition-local-export-check.v1',
    scope='local_synthetic_full_export_not_ARM_image_admission_user_film_or_artistic_acceptance',
    model_requests=0, production_posts=0, user_films=0, bundle_sha256=args.expected_sha,
    media=result.receipt['media'], clock=result.receipt['clock'], max_contexts_per_observed_realm=contexts,
    cleanup=result.capture['probe']['cleanup'], separate_ffprobe_and_full_decode_passed=True,
    actual_ffmpeg=subprocess.check_output([shutil.which('ffmpeg'), '-version'], text=True).splitlines()[0])
(args.out / 'evidence.json').write_bytes(canonical_bytes(summary))
print(json.dumps(summary))
