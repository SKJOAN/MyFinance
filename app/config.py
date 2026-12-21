"""Konfigurasjon fra miljøvariabler (se .env.example)."""
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str = os.getenv(
        "DATABASE_URL", "postgresql+psycopg://myfinance:myfinance@db:5432/myfinance"
    )
    # Startverdier for AI. Kan endres i appen under Innstillinger, og det som er
    # lagret der vinner over disse.
    ai_provider: str = os.getenv("AI_PROVIDER", "ollama")
    anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "")
    openai_api_key: str = os.getenv("OPENAI_API_KEY", "")
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    # Eksisterende Ollama-instans. Standard peker på Docker-verten.
    ollama_url: str = os.getenv("OLLAMA_URL", "http://host.docker.internal:11434").rstrip("/")
    ollama_model: str = os.getenv("OLLAMA_MODEL", "")
    default_account: str = os.getenv("DEFAULT_ACCOUNT", "Brukskonto")
    version: str = os.getenv("APP_VERSION", "lokal")[:7]
    branch: str = os.getenv("APP_BRANCH", "")
    max_upload_mb: int = int(os.getenv("MAX_UPLOAD_MB", "10"))


settings = Settings()
