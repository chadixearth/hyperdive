"""Unit tests for zero-leak provider configuration and .env resolution."""

from __future__ import annotations

from pathlib import Path
import pytest

from hyperdive.config import load_env_map, provider_statuses, resolve_provider


def test_resolved_provider_repr_and_status_never_leak_api_keys() -> None:
    secret = "sk-test-super-secret-value-99999"
    env = {"DEEPSEEK_API_KEY": secret}

    prov = resolve_provider("auto", env=env)
    assert prov.name == "deepseek"
    assert prov.api_key == secret
    assert secret not in repr(prov)
    assert "SET" in repr(prov)

    statuses = provider_statuses(env=env)
    serialized = str(statuses)
    assert secret not in serialized
    ds_row = next(r for r in statuses if r["provider"] == "deepseek")
    assert ds_row["status"] == "CONFIGURED"


def test_resolve_provider_missing_key_names_env_var_only() -> None:
    with pytest.raises(RuntimeError) as exc_info:
        resolve_provider("gemini", env={})
    assert "GEMINI_API_KEY" in str(exc_info.value)


def test_resolve_provider_auto_falls_back_to_local_ollama_and_env_precedence(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "# comment\nOLLAMA_MODEL=qwen2.5:14b\nGROQ_API_KEY=dotenv-val\n",
        encoding="utf-8",
    )
    merged = load_env_map(cwd=tmp_path, base_env={"GROQ_API_KEY": "proc-val"})
    assert merged["GROQ_API_KEY"] == "proc-val"
    assert merged["OLLAMA_MODEL"] == "qwen2.5:14b"

    ollama = resolve_provider("auto", env={"OLLAMA_MODEL": "llama3.2:latest"})
    assert ollama.name == "ollama"
    assert ollama.fast_model == "llama3.2:latest"
    assert ollama.api_key is None
