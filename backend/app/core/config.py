"""
Application configuration loaded from environment variables.
Uses pydantic-settings for type-safe, validated configuration.
"""

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import List
import json


def resolve_dir_with_fallback(configured_dir: str, *fallback_parts: str) -> Path:
    """Resolve a configured directory path, falling back to local repo paths for dev/test."""
    configured = Path(configured_dir).resolve()
    if configured.exists() and configured.is_dir():
        return configured

    cwd = Path.cwd().resolve()
    for candidate in (
        cwd.joinpath(*fallback_parts),
        cwd.parent.joinpath(*fallback_parts),
    ):
        resolved = candidate.resolve()
        if resolved.exists() and resolved.is_dir():
            return resolved

    return configured


class Settings(BaseSettings):
    # ── Database ───────────────────────────────────────────
    # Default: SQLite (zero-config). Override with PostgreSQL URL for production:
    #   postgresql+asyncpg://user:pass@localhost:5432/idp_db
    DATABASE_URL: str = "sqlite+aiosqlite:///./idp_dev.db"

    # ── CORS ─────────────────────────────────────────────
    CORS_ORIGINS: str = '["http://localhost:5173"]'

    @property
    def cors_origins_list(self) -> List[str]:
        return json.loads(self.CORS_ORIGINS)

    # ── JWT Authentication ─────────────────────────────────
    JWT_SECRET_KEY: str = "change-me-to-a-random-secret-in-production"
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # ── Google OAuth ───────────────────────────────────────
    # Required for Google Sign-In server-side ID token verification.
    # Obtain from: Google Cloud Console → APIs & Services → Credentials
    GOOGLE_CLIENT_ID: str = ""

    # ── LLM Providers (Gemini / Groq / OpenAI-compatible) ──
    LLM_PROVIDER: str = "gemini"  # "gemini" | "groq" | "openai_compatible" | "ollama"
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-flash-latest"
    GROQ_API_KEY: str = ""
    GROQ_MODEL: str = "openai/gpt-oss-120b"
    LLM_BASE_URL: str = ""
    LLM_API_KEY: str = ""
    LLM_MODEL: str = ""
    PRELOAD_READ_CONTEXT: bool = True
    RATE_LIMIT_COOLDOWN_SECONDS: float = 60.0
    AGENT_MAX_ITERATIONS: int = 6
    TOOL_RESULT_MAX_CHARS: int = 4000
    UI_RESULT_MAX_CHARS: int = 20000

    # ── GitHub MCP Server ──────────────────────────────────
    GITHUB_TOKEN: str = ""
    GITHUB_ORG: str = "academic-idp"

    # ── Kubernetes MCP Server ──────────────────────────────
    KUBECONFIG: str = ""

    # ── ArgoCD MCP Server ──────────────────────────────────
    ARGOCD_URL: str = ""
    ARGOCD_TOKEN: str = ""

    # ── MCP Configuration ──────────────────────────────────
    MCP_CONFIG_PATH: str = "../mcp_config.json"

    # ── IaC, K8s & CI/CD MCP Paths ─────────────────────────
    IAC_DIR: str = "/app/iac"
    WORKFLOWS_DIR: str = "/app/.github/workflows"
    K8S_DIR: str = "/app/k8s"

    # ── Formal Verification & Blast Radius ─────────────────
    CEGIS_MAX_REPAIRS: int = 2
    BLAST_RADIUS_GAMMA: float = 0.65
    BLAST_RADIUS_BLOCK_THRESHOLD: float = 90.0

    def resolve_iac_dir(self) -> Path:
        """Resolve the Terraform IaC directory with local repo fallbacks."""
        return resolve_dir_with_fallback(self.IAC_DIR, "iac")

    def resolve_workflows_dir(self) -> Path:
        """Resolve the GitHub Actions workflows directory with local repo fallbacks."""
        return resolve_dir_with_fallback(self.WORKFLOWS_DIR, ".github", "workflows")

    def resolve_k8s_dir(self) -> Path:
        """Resolve the Kubernetes manifests directory with local repo fallbacks."""
        return resolve_dir_with_fallback(self.K8S_DIR, "k8s")

    # ── Staging Workspace ──────────────────────────────────
    STAGING_ROOT: str = "./staging"
    STAGING_TTL_MINUTES: int = 60
    TF_PLUGIN_CACHE_DIR: str = ""

    # ── App ──────────────────────────────────────────────
    APP_NAME: str = "Academic IDP"
    APP_VERSION: str = "0.2.0"
    DEBUG: bool = True

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=True, extra="ignore")


settings = Settings()
