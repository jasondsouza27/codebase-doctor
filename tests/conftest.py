import pytest

LLM_ENV_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch, tmp_path_factory):
    """Keep tests offline, deterministic, and away from the developer's real index cache."""
    for var in LLM_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CODEBASE_DOCTOR_CACHE_DIR", str(tmp_path_factory.mktemp("cache")))
