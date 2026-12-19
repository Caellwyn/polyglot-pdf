"""--free-only key guard: idempotent, refuses a missing or billed-equal key."""

import pytest

from backend.scripts.free_only_key import free_only_key


def test_called_twice_on_one_env_returns_the_same_key():
    env = {"FREE_GEMINI_API_KEY": "free-k", "GEMINI_API_KEY": "billed-k",
           "GOOGLE_API_KEY": "g-k", "GOOGLE_GENAI_USE_VERTEXAI": "true"}
    assert free_only_key(env) == "free-k"
    assert free_only_key(env) == "free-k"  # the real run calls it twice


def test_billed_key_and_vertex_switches_are_removed():
    env = {"FREE_GEMINI_API_KEY": "free-k", "GEMINI_API_KEY": "billed-k",
           "GOOGLE_API_KEY": "g-k", "GOOGLE_GENAI_USE_VERTEXAI": "true",
           "GOOGLE_GENAI_USE_ENTERPRISE": "true"}
    free_only_key(env)
    assert set(env) == {"FREE_GEMINI_API_KEY"}


@pytest.mark.parametrize("env", [
    {},
    {"FREE_GEMINI_API_KEY": "  "},
    {"FREE_GEMINI_API_KEY": "k", "GEMINI_API_KEY": "k"},
    {"FREE_GEMINI_API_KEY": "k", "GOOGLE_API_KEY": "k"},
])
def test_refuses_missing_or_billed_equal_key(env):
    with pytest.raises(SystemExit):
        free_only_key(env)
