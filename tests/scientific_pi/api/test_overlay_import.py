"""Fresh-process import checks for the scientific workspace API image layout."""
import pathlib
import subprocess
import sys
import textwrap
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[3]
PROBE = textwrap.dedent(r'''
    import importlib, pathlib, shlex, shutil, socket, sys, tempfile
    from unittest.mock import patch

    root = pathlib.Path(sys.argv[1])
    mode = sys.argv[2]
    with tempfile.TemporaryDirectory() as temporary:
        temporary = pathlib.Path(temporary)
        image = temporary / 'image'
        package_path = image / 'scientific_agent'
        dockerfile = (root / 'Dockerfile.scientific-pi-api').read_text()
        for line in dockerfile.splitlines():
            args = shlex.split(line)
            if not args or args[0] != 'COPY':
                continue
            for name in args[1:-1]:
                if not name.endswith('.py'):
                    continue
                destination = pathlib.PurePosixPath(args[-1]).relative_to('/app')
                if args[-1].endswith('/'):
                    destination /= pathlib.PurePosixPath(name).name
                target = image.joinpath(*destination.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                if mode != 'missing-dependency' or not name.endswith('pi_contracts.py'):
                    shutil.copyfile(root / name, target)
        sys.path.insert(0, str(image))
        package = importlib.import_module('scientific_agent')
        original_paths = list(package.__path__)
        if mode == 'legacy-overlay':
            # The retired whole-package mount cannot silently pull executable
            # code from a second extension location after Pi-only migration.
            for name in ('pi_contracts.py', 'pi_client.py'):
                (package_path / name).unlink()
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('network on import')):
            if mode in ('legacy-overlay', 'missing-dependency'):
                try:
                    importlib.import_module('app.api.scientific_agent')
                except ModuleNotFoundError as error:
                    missing = 'pi_client' if mode == 'legacy-overlay' else 'pi_contracts'
                    assert error.name == 'scientific_agent.' + missing, error
                else:
                    raise AssertionError('missing Pi dependency was hidden')
            else:
                api = importlib.import_module('app.api.scientific_agent')
                contracts = importlib.import_module('scientific_agent.pi_contracts')
                client = importlib.import_module('scientific_agent.pi_client')
                transport = importlib.import_module('scientific_agent.agent_transport')
                assert client.ContractError is contracts.ContractError
                assert api.WorkerError is transport.WorkerError is client.WorkerError
                assert type(api.app.state.worker) is transport.WorkspaceAgentClient
                for module in (contracts, client, transport):
                    assert pathlib.Path(module.__file__).parent == package_path
                for name in ('agent_client', 'agent_projection', 'pi_projection', 'pi_report_versions'):
                    assert importlib.util.find_spec('scientific_agent.' + name) is None
                assert 'scientific_agent.crew' not in sys.modules
                assert 'crewai' not in sys.modules
                assert 'agent_service' not in sys.modules
                assert 'pi_worker.runtime' not in sys.modules
        assert list(package.__path__) == original_paths
''')


class OverlayImportTests(unittest.TestCase):
    def probe(self, mode):
        result = subprocess.run([sys.executable, '-B', '-c', PROBE, str(ROOT), mode],
                                cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_dedicated_image_preserves_canonical_pi_module_identity_without_crewai(self):
        self.probe('present')

    def test_retired_package_overlay_fails_without_extension_fallback(self):
        self.probe('legacy-overlay')

    def test_incomplete_extension_fails_without_dependency_fallback(self):
        self.probe('missing-dependency')


if __name__ == '__main__':
    unittest.main()
