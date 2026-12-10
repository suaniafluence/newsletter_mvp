"""Configuration de l'application, lue depuis les variables d'environnement."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    # Application
    secret_key: str = field(default_factory=lambda: os.getenv("APP_SECRET_KEY", "dev-insecure-change-me"))
    public_base_url: str = field(
        default_factory=lambda: os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
    )
    database_url: str = field(
        default_factory=lambda: os.getenv(
            "DATABASE_URL", "postgresql+psycopg://newsletter:newsletter@localhost:5432/newsletter"
        )
    )
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", "./var")))
    allow_signup: bool = field(default_factory=lambda: _bool(os.getenv("ALLOW_SIGNUP"), True))
    require_email_verification: bool = field(
        default_factory=lambda: _bool(os.getenv("REQUIRE_EMAIL_VERIFICATION"), True)
    )
    cookie_secure: bool = field(default_factory=lambda: _bool(os.getenv("COOKIE_SECURE"), False))
    scheduler_enabled: bool = field(default_factory=lambda: _bool(os.getenv("SCHEDULER_ENABLED"), True))
    scheduler_interval_seconds: int = field(
        default_factory=lambda: int(os.getenv("SCHEDULER_INTERVAL_SECONDS", "300"))
    )
    timezone: str = field(default_factory=lambda: os.getenv("APP_TIMEZONE", "Europe/Paris"))

    # SMTP système (comptes : vérification, mot de passe oublié, notifications)
    smtp_host: str = field(default_factory=lambda: os.getenv("SYSTEM_SMTP_HOST", "localhost"))
    smtp_port: int = field(default_factory=lambda: int(os.getenv("SYSTEM_SMTP_PORT", "587")))
    smtp_user: str = field(default_factory=lambda: os.getenv("SYSTEM_SMTP_USER", ""))
    smtp_password: str = field(default_factory=lambda: os.getenv("SYSTEM_SMTP_PASSWORD", ""))
    smtp_security: str = field(default_factory=lambda: os.getenv("SYSTEM_SMTP_SECURITY", "starttls"))
    smtp_from: str = field(
        default_factory=lambda: os.getenv("SYSTEM_SMTP_FROM", "Newsletter Studio <no-reply@localhost>")
    )

    # LLM par défaut pour l'instance (ex. Ollama local de l'administrateur)
    default_llm_base_url: str = field(default_factory=lambda: os.getenv("DEFAULT_LLM_BASE_URL", ""))
    default_llm_model: str = field(default_factory=lambda: os.getenv("DEFAULT_LLM_MODEL", ""))
    default_llm_api_key: str = field(default_factory=lambda: os.getenv("DEFAULT_LLM_API_KEY", "ollama"))
    # Admins autorisés à utiliser le LLM par défaut (emails séparés par des virgules ; vide = personne)
    default_llm_allowed_emails: str = field(
        default_factory=lambda: os.getenv("DEFAULT_LLM_ALLOWED_EMAILS", "")
    )

    # Recherche web et Google Drive (niveau instance)
    serper_api_key: str = field(default_factory=lambda: os.getenv("SERPER_API_KEY", ""))
    google_service_account_file: str = field(
        default_factory=lambda: os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "")
    )

    # Codex
    codex_bridge_dir: Path = field(
        default_factory=lambda: Path(
            os.getenv("CODEX_BRIDGE_DIR", str(Path(__file__).resolve().parents[2] / "codex_bridge"))
        )
    )
    codex_timeout_seconds: int = field(default_factory=lambda: int(os.getenv("CODEX_TIMEOUT_SECONDS", "900")))

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def codex_homes_dir(self) -> Path:
        return self.data_dir / "codex"

    @property
    def workspaces_dir(self) -> Path:
        return self.data_dir / "workspaces"

    def default_llm_allowed(self, email: str) -> bool:
        if not (self.default_llm_base_url and self.default_llm_model):
            return False
        allowed = {e.strip().lower() for e in self.default_llm_allowed_emails.split(",") if e.strip()}
        return email.lower() in allowed


@lru_cache
def get_settings() -> Settings:
    return Settings()
