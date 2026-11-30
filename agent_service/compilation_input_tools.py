"""Fixed bounded reader identity for frozen WikiSkill compilation inputs."""
from pathlib import Path
import hashlib

from .pi_cage import _read
from .contracts import digest

COMPILATION_INPUT_EXTENSION = Path(__file__).with_name('read_compilation_input_extension.mjs')
COMPILATION_INPUT_EXTENSION_SHA256 = 'e682b716835e3fda336e1b3a1b947f1acfd49dba53de7697ea3db0da3b3cf6c7'
COMPILATION_INPUT_ENVIRONMENT_NAME = 'tools-pi-compilation-input'
COMPILATION_EVIDENCE_ENVIRONMENT_NAME = 'tools-pi-compilation-evidence'
COMPILATION_EVIDENCE_EXTENSION = Path(__file__).with_name('read_compilation_evidence_extension.mjs')
COMPILATION_EVIDENCE_EXTENSION_SHA256 = '009e7eef1a2405840c744a43631a4e9c4a3d6aac6ac5365c1eda04f2e824ad4f'
COMPILATION_CHECKED_ENVIRONMENT_NAME = 'tools-pi-compilation-checked'
COMPILATION_CHECKED_EXTENSION = Path(__file__).with_name('checked_compilation_extension.mjs')
COMPILATION_CHECKED_FILES = {'checked_compilation_extension.mjs': '64424d6291699cc1a69d2f945005cb924dce5be77b3a78e6d42cb249b11d7405', 'compilation_output_preflight.mjs': '6017b379dd78ebaccbb9ad1814f83acc47d2a25d509006a5cceaa271a8eca663', 'read_compilation_evidence_extension.mjs': '009e7eef1a2405840c744a43631a4e9c4a3d6aac6ac5365c1eda04f2e824ad4f'}
COMPILATION_CHECKED_TOOLS_SHA256 = '5c25caf23dcf353641b44fb61ef06ced2869acd0abe10111bb1171e772a40c82'
COMPILATION_CAPACITY_ENVIRONMENT_NAME = 'tools-pi-compilation-checked-capacity'
COMPILATION_CAPACITY_EXTENSION = Path(__file__).with_name('checked_compilation_capacity_extension.mjs')
COMPILATION_CAPACITY_FILES = {
    'checked_compilation_capacity_extension.mjs': 'a11f94a21dfd8f1ca6e3a82c35fd9f2ecf6cc82a4242d010756dc3f4cd57af96',
    'compilation_output_preflight.mjs': '6017b379dd78ebaccbb9ad1814f83acc47d2a25d509006a5cceaa271a8eca663',
    'read_compilation_capacity_extension.mjs': 'c6b3cdd48c8fecf69ff306da4e77e3cdfc80a1c5d8de8e6260161e9d66595694',
}
COMPILATION_CAPACITY_TOOLS_SHA256 = '6e700fec05776687a51ab9c2f995b9d70e1a7d6272d75ac3ce937a4a38b71679'
COMPILATION_LARGE_ENVIRONMENT_NAME = 'tools-pi-compilation-checked-large'
COMPILATION_LARGE_EXTENSION = Path(__file__).with_name('checked_compilation_large_extension.mjs')
COMPILATION_LARGE_FILES = {'checked_compilation_large_extension.mjs': 'e9c43d554a0aed404192cff72fbbf1be0da21ba7255e061a3534d1ccd1e30ee0', 'read_compilation_large_extension.mjs': 'bdee54de8c59e56f7d40f4d9209ee7310056ae6f994d527a4f687f4033459fac', 'compilation_large_preflight.py': 'e51a9abbeda42ecb923de2885000d998c8dfe9c93b04037c779d9db5fff61f77', 'animation_wikiskill_incremental.py': '33fe6dcc2249ea03678a2d39ffa38458403e80b80768cb6d35d82770d74e4450', 'animation_wikiskill_contract.py': '29f99646eff20955d4382a0af7597dba5b0253c17e25c0bd84960e0c7f802f12', 'animation_wikiskill_compact.py': 'fe667429d0364222a32f305f8f1283b6f379d3e0dba60d49797a64cd577b096c'}
COMPILATION_LARGE_TOOLS_SHA256 = '36cd8f7f427d1e679a605d1851091e4e3476c705af3fbe4225330c087ce8b16e'


def compilation_tools(environment_name):
    if environment_name in {COMPILATION_CHECKED_ENVIRONMENT_NAME, COMPILATION_CAPACITY_ENVIRONMENT_NAME,
                            COMPILATION_LARGE_ENVIRONMENT_NAME}:
        return frozenset({'read_compilation_input', 'write', 'check_compilation_output'})
    if environment_name in {COMPILATION_INPUT_ENVIRONMENT_NAME, COMPILATION_EVIDENCE_ENVIRONMENT_NAME}:
        return frozenset({'read_compilation_input', 'write'})
    raise ValueError('compilation_input_environment_identity')


def compilation_input_environment_revision(environment):
    data = dict(environment)
    data.pop('revision', None)
    if (set(data) != {'name', 'tools', 'capabilities', 'image_digest', 'runtime_revision'}
            or set(data['tools']) != compilation_tools(data['name'])):
        raise ValueError('compilation_input_environment_identity')
    data['tools'] = sorted(data['tools'])
    data['capabilities'] = sorted(data['capabilities'])
    extension_sha256 = (COMPILATION_LARGE_TOOLS_SHA256 if data['name'] == COMPILATION_LARGE_ENVIRONMENT_NAME else COMPILATION_CAPACITY_TOOLS_SHA256
        if data['name'] == COMPILATION_CAPACITY_ENVIRONMENT_NAME else COMPILATION_CHECKED_TOOLS_SHA256
        if data['name'] == COMPILATION_CHECKED_ENVIRONMENT_NAME else COMPILATION_EVIDENCE_EXTENSION_SHA256
        if data['name'] == COMPILATION_EVIDENCE_ENVIRONMENT_NAME else COMPILATION_INPUT_EXTENSION_SHA256)
    return 'compile-' + extension_sha256 + '-' + digest(data)[:20]


def verified_compilation_input_extension(environment_name=COMPILATION_INPUT_ENVIRONMENT_NAME):
    if environment_name == COMPILATION_LARGE_ENVIRONMENT_NAME:
        if not COMPILATION_LARGE_FILES or digest(COMPILATION_LARGE_FILES) != COMPILATION_LARGE_TOOLS_SHA256:
            raise ValueError('compilation_input_extension_integrity')
        for name, checksum in COMPILATION_LARGE_FILES.items():
            if hashlib.sha256(_read(Path(__file__).with_name(name), 128 * 1024)).hexdigest() != checksum:
                raise ValueError('compilation_input_extension_integrity')
        return COMPILATION_LARGE_EXTENSION
    if environment_name in {COMPILATION_CHECKED_ENVIRONMENT_NAME, COMPILATION_CAPACITY_ENVIRONMENT_NAME}:
        capacity = environment_name == COMPILATION_CAPACITY_ENVIRONMENT_NAME
        files = COMPILATION_CAPACITY_FILES if capacity else COMPILATION_CHECKED_FILES
        expected = COMPILATION_CAPACITY_TOOLS_SHA256 if capacity else COMPILATION_CHECKED_TOOLS_SHA256
        if not files or digest(files) != expected:
            raise ValueError('compilation_input_extension_integrity')
        for name, checksum in files.items():
            raw = _read(Path(__file__).with_name(name), 128 * 1024)
            if hashlib.sha256(raw).hexdigest() != checksum:
                raise ValueError('compilation_input_extension_integrity')
        return COMPILATION_CAPACITY_EXTENSION if capacity else COMPILATION_CHECKED_EXTENSION
    if environment_name not in {COMPILATION_INPUT_ENVIRONMENT_NAME, COMPILATION_EVIDENCE_ENVIRONMENT_NAME}:
        raise ValueError('compilation_input_environment_identity')
    evidence = environment_name == COMPILATION_EVIDENCE_ENVIRONMENT_NAME
    extension = COMPILATION_EVIDENCE_EXTENSION if evidence else COMPILATION_INPUT_EXTENSION
    expected = COMPILATION_EVIDENCE_EXTENSION_SHA256 if evidence else COMPILATION_INPUT_EXTENSION_SHA256
    raw = _read(extension, 128 * 1024)
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError('compilation_input_extension_integrity')
    return extension
