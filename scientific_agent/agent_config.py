"""Operator-owned scientific execution settings; no model configuration here."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path


@dataclass(frozen=True, repr=False)
class AgentServiceSettings:
    base_url: str
    token: str

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        token = env.get('SCIENTIFIC_AGENT_SERVICE_TOKEN', '')
        path = env.get('SCIENTIFIC_AGENT_SERVICE_TOKEN_FILE')
        if path:
            try:
                source = Path(path)
                if not source.is_absolute() or not source.is_file() or source.stat().st_size > 4096:
                    raise ValueError()
                token = source.read_text(encoding='utf-8').strip()
            except (ValueError, OSError, UnicodeError):
                raise ValueError('Scientific Agent service credential is unavailable') from None
        return cls(env.get('SCIENTIFIC_AGENT_SERVICE_URL', ''), token)


def execution_backend(env=None):
    env = os.environ if env is None else env
    value = env.get('SCIENTIFIC_EXECUTION_BACKEND', 'agent-service')
    if value == 'pi':
        raise ValueError('The dedicated scientific Pi worker is retired; use agent-service')
    if value != 'agent-service':
        raise ValueError('Unsupported scientific execution backend')
    return value
