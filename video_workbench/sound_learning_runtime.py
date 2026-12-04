"""Build the sound learning worker using the workbench media and model settings."""

import os
from pathlib import Path
import shutil

from .sound_learning_service import SoundLearningService


def build_sound_library(workbench_db):
    workbench_db = Path(workbench_db)
    data_dir = workbench_db.with_name(workbench_db.stem + '-sound')
    library_db = data_dir / 'library.db'
    enabled = os.environ.get('VIDEO_SOUND_LEARNING_ENABLED',
                             os.environ.get('VIDEO_NARRATIVE_LEARNING_ENABLED', '0'))
    if enabled not in {'0', '1'}:
        raise ValueError('sound_learning_enabled_invalid')
    if enabled == '0':
        return SoundLearningService(library_db)

    from .animation_lab_model import ModelError, VisualModel
    from .narrative_learning_media import BilibiliNarrativeSource, ZipformerNarrativeASR
    from .remote_reference_media import PublicDNSResolver, PublicHTTPS, RemoteReferenceMedia
    from .sound_learning_engine import SoundLearningEngine
    from .sound_learning_media import SoundLearningMedia

    dns = os.environ.get('VIDEO_NARRATIVE_SOURCE_DNS', 'system')
    if dns not in {'system', *PublicDNSResolver.PROVIDERS}:
        raise ValueError('sound_learning_source_dns_invalid')
    if not all(shutil.which(executable) for executable in ('ffmpeg', 'ffprobe')):
        raise ValueError('sound_learning_media_runtime_unavailable')
    transport = None if dns == 'system' else PublicHTTPS(resolver=PublicDNSResolver(dns))
    remote = RemoteReferenceMedia(data_dir / 'media', transport=transport)
    recognizer = ZipformerNarrativeASR.from_env() if os.environ.get('NARRATIVE_ASR_MODEL_DIR') else None
    media = SoundLearningMedia(BilibiliNarrativeSource(remote, recognizer))
    try:
        model = VisualModel.from_env(timeout=60)
    except ModelError as error:
        raise ValueError(f'sound_learning_model_configuration_invalid: {error}') from None
    engine = SoundLearningEngine(media, model)
    try:
        return SoundLearningService(library_db, engine)
    except BaseException:
        engine.close()
        raise
