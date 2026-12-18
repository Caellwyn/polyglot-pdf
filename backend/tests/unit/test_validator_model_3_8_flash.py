"""bd polyglot-pdf-r3ham.18: the whole-form end-of-form check runs on
gemini-3.8-flash (gemini-2.5-pro was retired on Vertex 2026-10-20).

Pins: the default model id, that its price row is found by the lookup and is not
confused with neighbouring keys, and that the pro adapter is still built with the
bounded thinking budget, an empty fallback chain, and the default `global`
Vertex location (3.8-flash is served only there).
"""

import pytest

from backend import config as config_mod
from backend.adapters.text_ai_gemini import TextAIGemini
from backend.config import Settings, get_text_generation_pricing
from backend.dependencies import get_text_ai_pro

_PER_1M = 1_000_000


def test_validator_default_model_is_gemini_3_8_flash(monkeypatch):
    monkeypatch.delenv("VALIDATOR_PRO_MODEL", raising=False)
    assert Settings().VALIDATOR_PRO_MODEL == "gemini-3.8-flash"


def test_3_8_flash_price_row_is_the_standing_2027_rate():
    row = get_text_generation_pricing("gemini-3.8-flash")
    assert row == {
        "text_input": 1.50 / _PER_1M,
        "cached_input": 0.15 / _PER_1M,
        "text_output": 7.50 / _PER_1M,
    }


def test_3_8_flash_dated_suffix_prices_at_the_base_row():
    assert (get_text_generation_pricing("gemini-3.8-flash-001")
            is get_text_generation_pricing("gemini-3.8-flash"))


def test_3_8_flash_lookup_is_not_confused_with_neighbouring_keys(monkeypatch):
    """Longest-prefix matching: a future gemini-3.8-flash-lite row must win for
    its own id and must not steal the flash id; the existing 3.x/2.5 rows keep
    their own prices."""
    lite = {"text_input": 1.0, "cached_input": 1.0, "text_output": 1.0}
    patched = dict(config_mod.TEXT_GENERATION_PRICING)
    patched["gemini-3.8-flash-lite"] = lite
    monkeypatch.setattr(config_mod, "TEXT_GENERATION_PRICING", patched)
    assert get_text_generation_pricing("gemini-3.8-flash-lite") is lite
    assert get_text_generation_pricing("gemini-3.8-flash") is patched["gemini-3.8-flash"]
    assert get_text_generation_pricing("gemini-3.8-flash") is not lite
    assert (get_text_generation_pricing("gemini-3.1-flash-lite")
            is patched["gemini-3.1-flash-lite"])
    assert get_text_generation_pricing("gemini-2.5-pro") is patched["gemini-2.5-pro"]


def test_3_8_flash_is_not_priced_by_a_shorter_unrelated_key():
    assert get_text_generation_pricing("gemini-3.8") is None
    assert get_text_generation_pricing("gemini-3.8-flash") is not (
        get_text_generation_pricing("gemini-2.5-flash"))


def test_pro_adapter_has_bounded_budget_empty_chain_and_global_location(monkeypatch):
    monkeypatch.delenv("VALIDATOR_PRO_MODEL", raising=False)
    s = Settings(FORM_COMPLETE_PRO_VALIDATOR=True)
    adapter = get_text_ai_pro(s)
    assert isinstance(adapter, TextAIGemini)
    assert adapter._model_name == "gemini-3.8-flash"
    assert adapter._model_chain == ["gemini-3.8-flash"]  # no lite-tier downgrade
    assert adapter._thinking_budget == 512
    assert adapter._location == "global"


def test_pro_adapter_is_off_when_flag_off():
    assert get_text_ai_pro(Settings(FORM_COMPLETE_PRO_VALIDATOR=False)) is None
