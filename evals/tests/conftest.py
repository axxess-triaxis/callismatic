"""Same isolation as tests/conftest.py: never read the developer's .env, AWS profile or model keys."""

import dotenv
import pytest

dotenv.load_dotenv = lambda *_args, **_kwargs: False


@pytest.fixture(autouse=True)
def no_real_services(monkeypatch, tmp_path):
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "aws-config-absent"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "aws-credentials-absent"))
    for name in ("AWS_PROFILE", "GROQ_API_KEY", "NEBIUS_API_KEY", "GITHUB_STEP_SUMMARY", "CALLISMATIC_PAID_FALLBACK",
                 "AXXESS_SUITE_PAID_MODELS", "AXXESS_AI_PAID_PROVIDERS"):
        monkeypatch.delenv(name, raising=False)
