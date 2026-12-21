"""AI-innstillinger lagres i databasen og redigeres i appen (/innstillinger).

Miljøvariabler brukes bare som startverdier til noe er lagret i appen.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings as env
from ..models import AppSetting

PREFIX = "ai."


@dataclass
class AIConfig:
    provider: str = "ollama"
    model: str = ""
    ollama_url: str = ""
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    gemini_api_key: str = ""

    def api_key_for(self, provider: str) -> str:
        return getattr(self, f"{provider}_api_key", "")

    @property
    def is_configured(self) -> bool:
        return bool(self.model)


def _defaults() -> AIConfig:
    return AIConfig(
        provider=env.ai_provider,
        model=env.ollama_model if env.ai_provider == "ollama" else "",
        ollama_url=env.ollama_url,
        anthropic_api_key=env.anthropic_api_key,
        openai_api_key=env.openai_api_key,
        gemini_api_key=env.gemini_api_key,
    )


def load_ai_config(session: Session) -> AIConfig:
    config = _defaults()
    rows = session.scalars(select(AppSetting).where(AppSetting.key.startswith(PREFIX))).all()
    names = {f.name for f in fields(AIConfig)}
    for row in rows:
        name = row.key.removeprefix(PREFIX)
        if name in names and row.value is not None:
            setattr(config, name, row.value)
    return config


def save_ai_config(session: Session, config: AIConfig) -> None:
    for name, value in asdict(config).items():
        key = PREFIX + name
        row = session.get(AppSetting, key)
        if row is None:
            session.add(AppSetting(key=key, value=value))
        else:
            row.value = value
    session.commit()
