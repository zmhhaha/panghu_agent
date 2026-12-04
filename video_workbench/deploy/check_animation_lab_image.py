"""Check the packaged Lab entry point and its deferred review inputs in an isolated image."""
import json
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener


def check_review():
    from agent_service.evaluation_skills import CAPABILITY_SYSTEM_SURFACE, apply_text, freeze
    from video_workbench.ability_sampling import prepare_ability_sampling, read_ability_sampling
    from video_workbench.animation_lab_evaluate import collect
    from video_workbench.animation_lab_review import SYSTEM_PROMPT
    from video_workbench.config import ProductionMethodSettings
    from video_workbench.visual_sampling import verify_delivery
    from video_workbench.visual_sampling_http import VisualSamplingClient
    from video_workbench.wikiskill_animation_targets import animation_target_index

    # These entry points are lazy in the real CLI, including the Skill's files.
    if not all(callable(f) for f in (prepare_ability_sampling, read_ability_sampling, collect,
                                     ProductionMethodSettings.from_env, verify_delivery, VisualSamplingClient)):
        raise RuntimeError('animation_lab_sampling_entrypoint_missing')
    if not apply_text(SYSTEM_PROMPT, freeze('capability-review'), surface=CAPABILITY_SYSTEM_SURFACE):
        raise RuntimeError('animation_lab_review_prompt_empty')
    if not animation_target_index(None)['targets']:
        raise RuntimeError('animation_lab_wikiskill_target_catalogue_empty')


def main():
    check_review()
    with TemporaryDirectory(prefix='animation-lab-startup-') as temporary:
        root = Path(temporary)
        token_file = root / 'executor-token'
        token_file.write_text(secrets.token_urlsafe(32), encoding='ascii')
        command = [sys.executable, '-m', 'video_workbench.animation_lab',
                   '--mode', 'methods', '--data-dir', temporary, '--port', '8766',
                   '--proxy-mode', '--public-origin', 'https://lab.example.test',
                   '--base-path', '/lab', '--developer-user', 'image-check',
                   '--creation-url', 'http://127.0.0.1:1', '--creation-token-file', str(token_file)]
        with subprocess.Popen(command) as service:
            try:
                opener = build_opener(ProxyHandler({}))
                deadline = monotonic() + 20
                while service.poll() is None and monotonic() < deadline:
                    try:
                        with opener.open('http://127.0.0.1:8766/healthz', timeout=1) as response:
                            if json.load(response) != {'status': 'ok'}:
                                raise RuntimeError('animation_lab_health_invalid')
                            return
                    except URLError:
                        sleep(.1)
                raise RuntimeError('animation_lab_startup_failed')
            finally:
                if service.poll() is None:
                    service.terminate()
                    try:
                        service.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        service.kill()


if __name__ == '__main__':
    main()
