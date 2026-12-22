"""Zero-leak provider configuration & .env loader for HyperDive Phase 2."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Literal, Mapping

ApiStyle = Literal["openai", "anthropic"]


@dataclass(frozen=True, slots=True)
class ProviderPreset:
    """Static routing metadata for a supported LLM provider."""

    name: str
    api_style: ApiStyle
    base_url: str
    api_key_env: str | None
    fast_model: str
    slow_model: str
    supports_vision: bool = False
    extra_headers: tuple[tuple[str, str], ...] = ()


PROVIDER_PRESETS: dict[str, ProviderPreset] = {
    "deepseek": ProviderPreset(
        name="deepseek",
        api_style="openai",
        base_url="https://api.deepseek.com/v1",
        api_key_env="DEEPSEEK_API_KEY",
        fast_model="deepseek-chat",
        slow_model="deepseek-reasoner",
        supports_vision=False,
    ),
    "gemini": ProviderPreset(
        name="gemini",
        api_style="openai",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        api_key_env="GEMINI_API_KEY",
        fast_model="gemini-3.5-flash-lite",
        slow_model="gemini-3.8-flash",
        supports_vision=True,
    ),
    "openrouter": ProviderPreset(
        name="openrouter",
        api_style="openai",
        base_url="https://openrouter.ai/api/v1",
        api_key_env="OPENROUTER_API_KEY",
        fast_model="google/gemini-2.5-flash",
        slow_model="anthropic/claude-sonnet-4",
        supports_vision=True,
        extra_headers=(
            ("HTTP-Referer", "https://github.com/chadixearth/hyperdive"),
            ("X-Title", "HyperDive"),
        ),
    ),
    "groq": ProviderPreset(
        name="groq",
        api_style="openai",
        base_url="https://api.groq.com/openai/v1",
        api_key_env="GROQ_API_KEY",
        fast_model="llama-3.3-70b-versatile",
        slow_model="llama-3.3-70b-versatile",
        supports_vision=False,
    ),
    "cerebras": ProviderPreset(
        name="cerebras",
        api_style="openai",
        base_url="https://api.cerebras.ai/v1",
        api_key_env="CEREBRAS_API_KEY",
        fast_model="llama-3.3-70b",
        slow_model="qwen-3-32b",
        supports_vision=False,
    ),
    "anthropic": ProviderPreset(
        name="anthropic",
        api_style="anthropic",
        base_url="https://api.anthropic.com/v1",
        api_key_env="ANTHROPIC_API_KEY",
        fast_model="claude-haiku-4-5",
        slow_model="claude-sonnet-4-5",
        supports_vision=True,
    ),
    "openai": ProviderPreset(
        name="openai",
        api_style="openai",
        base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
        fast_model="gpt-4.1-mini",
        slow_model="gpt-4.1",
        supports_vision=True,
    ),
    "ollama": ProviderPreset(
        name="ollama",
        api_style="openai",
        base_url="http://127.0.0.1:11434/v1",
        api_key_env=None,
        fast_model="qwen2.5:7b",
        slow_model="qwen2.5:14b",
        supports_vision=False,
    ),
}

AUTO_PROVIDER_ORDER: tuple[str, ...] = (
    "deepseek",
    "gemini",
    "groq",
    "cerebras",
    "openrouter",
    "anthropic",
    "openai",
    "ollama",
)


@dataclass(frozen=True, slots=True)
class ResolvedProvider:
    """Resolved runtime provider configuration. Never repr/print `api_key`."""

    name: str
    api_style: ApiStyle
    base_url: str
    fast_model: str
    slow_model: str
    api_key_env: str | None
    api_key: str | None = None
    supports_vision: bool = False
    extra_headers: tuple[tuple[str, str], ...] = ()

    def __repr__(self) -> str:
        key_state = "SET" if self.api_key else ("none-required" if self.api_key_env is None else "MISSING")
        return (
            f"ResolvedProvider(name={self.name!r}, api_style={self.api_style!r}, "
            f"base_url={self.base_url!r}, fast_model={self.fast_model!r}, "
            f"slow_model={self.slow_model!r}, api_key={key_state})"
        )


def parse_dotenv(path: Path) -> dict[str, str]:
    """Read key=value lines from a local .env file without modifying process env."""
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key:
            out[key] = val
    return out


def load_env_map(cwd: Path | None = None, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Merge local `.env` values with process environment (process env wins)."""
    root = cwd or Path.cwd()
    merged = parse_dotenv(root / ".env")
    src_env = os.environ if base_env is None else base_env
    for k, v in src_env.items():
        if v:
            merged[k] = v
    return merged


def provider_statuses(env: Mapping[str, str] | None = None) -> list[dict[str, str]]:
    """Return values-free status rows for all supported providers (never leaks secrets)."""
    em = load_env_map() if env is None else env
    rows: list[dict[str, str]] = []
    for name in AUTO_PROVIDER_ORDER:
        preset = PROVIDER_PRESETS[name]
        if preset.api_key_env is None:
            status = "LOCAL"
            key_label = "none (local)"
        else:
            status = "CONFIGURED" if bool(em.get(preset.api_key_env, "").strip()) else "missing"
            key_label = preset.api_key_env
        rows.append(
            {
                "provider": name,
                "status": status,
                "key_env": key_label,
                "fast_model": em.get("OLLAMA_MODEL", preset.fast_model) if name == "ollama" else preset.fast_model,
                "slow_model": preset.slow_model,
                "base_url": em.get("OLLAMA_BASE_URL", preset.base_url) if name == "ollama" else preset.base_url,
            }
        )
    return rows


def resolve_provider(
    provider: str = "auto",
    *,
    env: Mapping[str, str] | None = None,
    fast_model: str | None = None,
    slow_model: str | None = None,
) -> ResolvedProvider:
    """Resolve provider credentials & models. Fails loudly naming the missing env var (never values)."""
    em = load_env_map() if env is None else env
    choice = provider.strip().lower()
    if choice == "auto":
        choice = em.get("HYPERDIVE_PROVIDER", "auto").strip().lower() or "auto"

    if choice == "auto":
        for candidate in AUTO_PROVIDER_ORDER:
            preset = PROVIDER_PRESETS[candidate]
            if preset.api_key_env is not None and em.get(preset.api_key_env, "").strip():
                choice = candidate
                break
        else:
            choice = "ollama"

    if choice not in PROVIDER_PRESETS:
        valid = ", ".join(sorted(PROVIDER_PRESETS))
        raise ValueError(f"Unknown provider {choice!r}. Choose one of: {valid}")

    preset = PROVIDER_PRESETS[choice]
    api_key = em.get(preset.api_key_env, "").strip() if preset.api_key_env else None
    if preset.api_key_env is not None and not api_key:
        raise RuntimeError(
            f"Missing API key for provider '{choice}': set environment variable "
            f"{preset.api_key_env} (or add it to your git-ignored .env file)."
        )

    base_url = preset.base_url
    resolved_fast = fast_model or em.get("HYPERDIVE_FAST_MODEL", "").strip() or preset.fast_model
    resolved_slow = slow_model or em.get("HYPERDIVE_SLOW_MODEL", "").strip() or preset.slow_model
    if choice == "ollama":
        base_url = em.get("OLLAMA_BASE_URL", preset.base_url).strip() or preset.base_url
        ollama_model = em.get("OLLAMA_MODEL", "").strip()
        if ollama_model and not fast_model:
            resolved_fast = ollama_model

    return ResolvedProvider(
        name=preset.name,
        api_style=preset.api_style,
        base_url=base_url.rstrip("/"),
        fast_model=resolved_fast,
        slow_model=resolved_slow,
        api_key_env=preset.api_key_env,
        api_key=api_key,
        supports_vision=preset.supports_vision,
        extra_headers=preset.extra_headers,
    )
