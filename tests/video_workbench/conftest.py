import pytest


@pytest.fixture(autouse=True)
def configure_workbench_issuer(monkeypatch):
    monkeypatch.setenv('SERVICE_AUTH_ISSUER', 'https://auth.example.test')
