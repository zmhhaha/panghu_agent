import pytest

from video_workbench import narrative_runtime
from video_workbench.animation_lab_model import ModelError
from video_workbench.narrative_learning_engine import NarrativeLearningEngine


@pytest.mark.parametrize('publication_mode', [None, 'automatic'])
def test_disabled_keeps_catalogue_available_without_model_settings(tmp_path, monkeypatch, publication_mode):
    monkeypatch.delenv('VIDEO_NARRATIVE_LEARNING_ENABLED', raising=False)
    if publication_mode is None:
        monkeypatch.delenv('VIDEO_NARRATIVE_PUBLICATION_MODE', raising=False)
    else:
        monkeypatch.setenv('VIDEO_NARRATIVE_PUBLICATION_MODE', publication_mode)
    monkeypatch.setenv('LLM_SERVICE_TOKEN_FILE', str(tmp_path / 'unavailable-token'))
    service = narrative_runtime.build_narrative_library(tmp_path / 'workbench.db')
    assert service.engine is None
    assert service.publication_mode == (publication_mode or 'reviewed')
    assert service.list_skills('owner', 'script') == []


def test_explicit_runtime_rejects_missing_assets_and_invalid_model(tmp_path, monkeypatch):
    monkeypatch.setenv('VIDEO_NARRATIVE_LEARNING_ENABLED', '1')
    monkeypatch.setenv('VIDEO_NARRATIVE_SOURCE_DNS', 'alidns')
    monkeypatch.setenv('VIDEO_NARRATIVE_REVIEW_CALIBRATED', '0')
    monkeypatch.setattr(narrative_runtime.shutil, 'which', lambda name: name)
    monkeypatch.setenv('NARRATIVE_ASR_MODEL_DIR', str(tmp_path / 'missing-assets'))
    with pytest.raises(ValueError, match='narrative_asr_model_assets_invalid'):
        narrative_runtime.build_narrative_library(tmp_path / 'workbench.db')

    def build_model(media):
        assert media.transport.resolver.provider == 'alidns'
        raise ModelError('visual_model_one_credential_required')

    monkeypatch.setattr(narrative_runtime, 'verify_asr_assets', lambda _: None)
    monkeypatch.setattr(NarrativeLearningEngine, 'from_env', build_model)
    with pytest.raises(ValueError, match='narrative_model_configuration_invalid.*one_credential_required'):
        narrative_runtime.build_narrative_library(tmp_path / 'workbench.db')


def test_initialized_model_is_closed_when_database_initialization_fails(tmp_path, monkeypatch):
    monkeypatch.setenv('VIDEO_NARRATIVE_LEARNING_ENABLED', '1')
    monkeypatch.setenv('VIDEO_NARRATIVE_SOURCE_DNS', 'system')
    monkeypatch.setenv('VIDEO_NARRATIVE_REVIEW_CALIBRATED', '0')
    monkeypatch.setattr(narrative_runtime.shutil, 'which', lambda name: name)
    monkeypatch.setattr(narrative_runtime, 'verify_asr_assets', lambda _: None)

    class ModelEngine:
        closed = False

        def close(self):
            self.closed = True

    engine = ModelEngine()
    monkeypatch.setattr(NarrativeLearningEngine, 'from_env', lambda _: engine)
    block = tmp_path / 'workbench-narrative'
    block.mkdir()
    (block / 'libraries.db').mkdir()
    with pytest.raises(Exception, match='unable to open database file'):
        narrative_runtime.build_narrative_library(tmp_path / 'workbench.db')
    assert engine.closed
