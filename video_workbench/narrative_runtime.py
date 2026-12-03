"""Construct the two learning libraries using the workbench data volume."""
import argparse
import os
from pathlib import Path
import shutil

from agent_service.contracts import ServiceError

from .narrative_learning_service import NarrativeLearningService


def verify_asr_assets(directory):
    from .alignment_zipformer import MODEL, _asset_paths

    if not directory:
        raise ValueError('narrative_asr_model_directory_required')
    try:
        assets = _asset_paths(directory)
    except (OSError, ServiceError):
        raise ValueError('narrative_asr_model_assets_invalid') from None
    try:
        import numpy  # Installed in the workbench image for PCM conversion.
        from sherpa_onnx import OfflineRecognizer

        if not callable(getattr(OfflineRecognizer, 'from_zipformer_ctc', None)) or not callable(numpy.frombuffer):
            raise ImportError()
    except (ImportError, OSError):
        raise ValueError('narrative_asr_runtime_unavailable') from None
    return MODEL, assets


def build_narrative_library(workbench_db):
    workbench_db = Path(workbench_db)
    data_dir = workbench_db.with_name(workbench_db.stem + '-narrative')
    library_db = data_dir / 'libraries.db'
    enabled = os.environ.get('VIDEO_NARRATIVE_LEARNING_ENABLED', '0')
    if enabled not in {'0', '1'}:
        raise ValueError('narrative_learning_enabled_invalid')
    publication_mode = os.environ.get('VIDEO_NARRATIVE_PUBLICATION_MODE', 'reviewed')
    if publication_mode not in {'automatic', 'reviewed'}:
        raise ValueError('narrative_publication_mode_invalid')
    if enabled == '0':
        return NarrativeLearningService(library_db, publication_mode=publication_mode)

    from .animation_lab_model import ModelError
    from .narrative_learning_engine import NarrativeLearningEngine
    from .remote_reference_media import PublicDNSResolver, PublicHTTPS, RemoteReferenceMedia

    dns = os.environ.get('VIDEO_NARRATIVE_SOURCE_DNS', 'system')
    if dns not in {'system', *PublicDNSResolver.PROVIDERS}:
        raise ValueError('narrative_source_dns_invalid')
    if not all(shutil.which(executable) for executable in ('ffmpeg', 'ffprobe')):
        raise ValueError('narrative_media_runtime_unavailable')
    if os.environ.get('VIDEO_NARRATIVE_REVIEW_CALIBRATED', '0') not in {'0', '1'}:
        raise ValueError('narrative_review_calibrated_invalid')
    verify_asr_assets(os.environ.get('NARRATIVE_ASR_MODEL_DIR'))
    transport = None if dns == 'system' else PublicHTTPS(resolver=PublicDNSResolver(dns))
    media = RemoteReferenceMedia(data_dir / 'media', transport=transport)
    try:
        engine = NarrativeLearningEngine.from_env(media)
    except ModelError as error:
        raise ValueError(f'narrative_model_configuration_invalid: {error}') from None
    try:
        return NarrativeLearningService(library_db, engine, publication_mode=publication_mode)
    except BaseException:
        engine.close()
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verify-assets', required=True, metavar='DIRECTORY')
    args = parser.parse_args()
    try:
        model, assets = verify_asr_assets(args.verify_assets)
    except ValueError as error:
        parser.error(str(error))
    print(f'Verified {model} ({len(assets)} files) and the native recognition runtime')
