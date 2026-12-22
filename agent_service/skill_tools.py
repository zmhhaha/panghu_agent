"""Identity of the separately admitted progressive animation Skill tools."""
import hashlib
from pathlib import Path

from .contracts import digest
from .pi_cage import _read


SKILL_TOOLS_ENVIRONMENT_NAME = 'tools-pi-animation-skills'
FILM_REVISION_ENVIRONMENT_NAME = 'tools-pi-film-revision-vision'
FILM_PREVIEW_ENVIRONMENT_NAME = 'tools-pi-film-preview'
FILM_PREVIEW_TOOLS = ('render_preview', 'inspect_frames', 'inspect_motion',
                      'compare_versions', 'save_checkpoint', 'restore_checkpoint')
FILM_PREVIEW_EXTENSION_SHA256 = '679eefff51329bc5aecea5bb9e30ae9473273dd00fcf1ddcf34f25d7ee450f36'
_ORIGINAL_PREVIEW_SHA256 = 'ad8f75a8e3b7a8551bf14496ac7c9b973c117e997b09cded556876d99f3f8c63'
_PREVIOUS_PREVIEW_SHA256 = 'c243e73501097ded09f79a62c3b57d917fbd47124215fc9c0c460a09c7ffecbf'
JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME = 'tools-pi-joint-plan-technical'
FILM_REVISION_EXTENSION_SHA256 = '82f61fe6a142a3ff1a9b00a118cbb90c1a77bef1803cdee84b0029640b58db28'
JOINT_PLAN_SKILL_TOOLS_SHA256 = 'fdf716d0c4ec184fc4c1db3b65fb00d28399321c56194d9c644e497c7cdf36b7'
SKILL_TOOLS_EXTENSION_SHA256 = '481e6d78e9601b0291d529a879d8d620eeecfc5f63508cf7c0cce1a4050610f6'
SKILL_TASK_EXTENSION_SHA256 = '12cb0a209d678ebf9ae829eae51f4aa5b500f2ffbaf105107d20135c595d395b'
TOOL_SCOPE = frozenset({'read_inputs', 'skill_search', 'skill_read', 'write'})
_FILES = {'read_skill_task_extension.mjs': SKILL_TASK_EXTENSION_SHA256,
          'skill_tools_extension.mjs': SKILL_TOOLS_EXTENSION_SHA256}


_REVISION_FILES = dict(_FILES, **{'read_film_revision_extension.mjs': FILM_REVISION_EXTENSION_SHA256})
_PREVIEW_FILES = dict(_REVISION_FILES, **{'film_preview_extension.mjs': FILM_PREVIEW_EXTENSION_SHA256})
_JOINT_PLAN_FILES = dict(_FILES, **{'joint_plan_skill_tools_extension.mjs': JOINT_PLAN_SKILL_TOOLS_SHA256})


def _extension_files(environment_name):
    if environment_name == FILM_PREVIEW_ENVIRONMENT_NAME:
        return _PREVIEW_FILES
    if environment_name == FILM_REVISION_ENVIRONMENT_NAME:
        return _REVISION_FILES
    if environment_name == JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME:
        return _JOINT_PLAN_FILES
    return _FILES


def skill_tools_environment_revision(environment, *, original_preview=False, previous_preview=False):
    data = dict(environment)
    data.pop('revision', None)
    if set(data) != {'name', 'tools', 'capabilities', 'image_digest', 'runtime_revision'}:
        raise ValueError('skill_tools_environment_identity')
    data['tools'], data['capabilities'] = sorted(data['tools']), sorted(data['capabilities'])
    extensions = _extension_files(data['name'])
    if original_preview and data['name'] == FILM_PREVIEW_ENVIRONMENT_NAME:
        extensions = dict(extensions, **{'film_preview_extension.mjs': _ORIGINAL_PREVIEW_SHA256})
    elif previous_preview and data['name'] == FILM_PREVIEW_ENVIRONMENT_NAME:
        extensions = dict(extensions, **{'film_preview_extension.mjs': _PREVIOUS_PREVIEW_SHA256})
    return 'skills-' + digest(dict(environment=data, extensions=extensions))


def verified_skill_tools_extensions(environment=SKILL_TOOLS_ENVIRONMENT_NAME):
    environment_name = environment if isinstance(environment, str) else environment.name
    if environment_name == FILM_PREVIEW_ENVIRONMENT_NAME and not isinstance(environment, str):
        if environment.revision != skill_tools_environment_revision(environment.model_dump(mode='json')):
            raise ValueError('skill_tools_extension_integrity')
    paths = []
    for name, checksum in _extension_files(environment_name).items():
        path = Path(__file__).with_name(name)
        if hashlib.sha256(_read(path, 128 * 1024)).hexdigest() != checksum:
            raise ValueError('skill_tools_extension_integrity')
        # Verify imported dependencies without registering their tools twice.
        if (environment_name in {FILM_REVISION_ENVIRONMENT_NAME, FILM_PREVIEW_ENVIRONMENT_NAME}
                and name == 'read_skill_task_extension.mjs'
                or environment_name == JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME and name == 'skill_tools_extension.mjs'):
            continue
        paths.append(path)
    return tuple(paths)
