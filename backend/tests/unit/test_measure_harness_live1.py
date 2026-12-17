"""
gemini-live-1 in the sim-user cost harness (bd polyglot-pdf-zxzuv): the
`--model live-1` tier, the --free-only guard that keeps a run off every billed
Google service, and the cached-input arithmetic. Offline: no network, no key.
"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SPIKES_DIR = str(_REPO_ROOT / "scripts" / "spikes")
if _SPIKES_DIR not in sys.path:
    sys.path.insert(0, _SPIKES_DIR)

import measure_form_session_costs as mfsc  # noqa: E402
from backend.config import get_pricing_for_model, model_family  # noqa: E402

FREE_ARGS = ["--model", "live-1", "--no-vertex", "--free-only", "--user", "sim",
             "--stt", "gemini", "--tts", "gtts"]


def _args(*extra):
    return mfsc.build_parser().parse_args(FREE_ARGS + list(extra))


def _env(**over):
    env = {"FREE_GEMINI_API_KEY": "free", "GEMINI_API_KEY": "paid",
           "GOOGLE_API_KEY": "paid-too"}
    env.update(over)
    return {k: v for k, v in env.items() if v is not None}


def test_live_1_resolves_on_ai_studio_with_the_3_8_contract():
    assert mfsc.resolve_model_id("live-1", vertex=False) == "gemini-live-1"
    assert model_family("gemini-live-1") == "3.8"
    with pytest.raises(ValueError):
        mfsc.resolve_model_id("live-1", vertex=True)


class TestFreeOnly:
    def test_a_free_run_uses_only_the_free_key(self):
        env = _env()
        mfsc.enforce_free_only(_args(), env)
        assert env["GEMINI_API_KEY"] == "free"
        assert "GOOGLE_API_KEY" not in env

    @pytest.mark.parametrize("switch", ["GOOGLE_GENAI_USE_VERTEXAI",
                                        "GOOGLE_GENAI_USE_ENTERPRISE"])
    def test_an_sdk_vertex_switch_cannot_redirect_the_free_key(
            self, switch, monkeypatch):
        from google import genai
        for name in ("GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI",
                     "GOOGLE_GENAI_USE_ENTERPRISE"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("FREE_GEMINI_API_KEY", "free")
        monkeypatch.setenv("GEMINI_API_KEY", "paid")
        monkeypatch.setenv(switch, "true")
        # the switch really does redirect a key-only client
        assert genai.Client(api_key="free").vertexai
        mfsc.enforce_free_only(_args())
        assert not genai.Client(api_key="free").vertexai

    @pytest.mark.parametrize("extra, needle", [
        (("--vertex",), "Vertex"),
        (("--pro-pass",), "--pro-pass"),
        (("--stt", "cloud"), "--stt cloud"),
        (("--tts", "chirp3"), "--tts chirp3"),
    ])
    def test_billed_options_are_refused_and_the_env_is_untouched(
            self, extra, needle):
        env = _env()
        with pytest.raises(SystemExit) as e:
            mfsc.enforce_free_only(_args(*extra), env)
        assert needle in str(e.value)
        assert env == _env()

    @pytest.mark.parametrize("over", [
        {"FREE_GEMINI_API_KEY": None},
        {"FREE_GEMINI_API_KEY": "  "},
        {"GEMINI_API_KEY": "free"},
        {"GOOGLE_API_KEY": "free"},
    ])
    def test_missing_or_ambiguous_free_key_is_refused(self, over):
        with pytest.raises(SystemExit) as e:
            mfsc.enforce_free_only(_args(), _env(**over))
        assert "FREE_GEMINI_API_KEY" in str(e.value)

    def test_run_enforces_it_before_any_client_is_built(self, monkeypatch):
        monkeypatch.delenv("FREE_GEMINI_API_KEY", raising=False)
        monkeypatch.setenv("GEMINI_API_KEY", "paid")

        def _boom(*a, **k):
            raise AssertionError("a client was built before the guard")
        monkeypatch.setattr(mfsc, "LiveAIGemini", _boom, raising=False)
        monkeypatch.setattr(mfsc, "build_actor", _boom)
        monkeypatch.setattr(mfsc, "_make_gemini_stt_fn", _boom)
        with pytest.raises(SystemExit) as e:
            asyncio.run(mfsc.run(_args("--schema", "w7", "--arm", "dti",
                                       "--continuous")))
        assert "--free-only refused" in str(e.value)


class TestCachedInput:
    RATES = get_pricing_for_model("gemini-live-1")
    CACHED = mfsc.LIVE_CACHED_RATES_BY_TIER["live-1"]

    def _event(self, pt, pa, ct, ca, headline=None):
        return {"cached": ct + ca if headline is None else headline,
                "prompt_by_modality": {"TEXT": pt, "AUDIO": pa},
                "cached_by_modality": {"TEXT": ct, "AUDIO": ca}}

    def test_cached_rates_are_95_percent_off(self):
        for key, rate in self.CACHED.items():
            assert rate == pytest.approx(self.RATES[key] * 0.05)

    def test_each_modality_is_discounted_at_its_own_rate(self):
        got = mfsc.cached_input_summary(
            [self._event(1_000_000, 1_000_000, 800_000, 100_000),
             self._event(1_000_000, 0, 0, 0)], self.RATES, self.CACHED)
        assert got["saved_usd"] == pytest.approx(
            0.8 * (0.75 - 0.0375) + 0.1 * (3.00 - 0.15))
        assert got["cached_share"] == pytest.approx(0.3)
        assert got["cached_unattributed"] == 0

    def test_unattributed_cached_tokens_earn_no_discount(self):
        got = mfsc.cached_input_summary(
            [{"cached": 500, "prompt_by_modality": {"TEXT": 1000},
              "cached_by_modality": {}}], self.RATES, self.CACHED)
        assert got["saved_usd"] == 0
        assert got["cached_unattributed"] == 500

    def test_tokens_no_row_charged_for_lose_their_discount(self):
        ev = [self._event(1000, 500, 800, 300)]
        got = mfsc.cached_input_summary(ev, self.RATES, self.CACHED,
                                        priced={"TEXT": 900, "AUDIO": 100})
        # text: 100 uncharged, so 700 of 800; audio: 400 uncharged, so none
        assert got["saved_usd"] == pytest.approx(
            700 * (0.75 - 0.0375) / 1e6, abs=1e-6)
        assert got["unpriced_tokens"] == {"TEXT": 100, "AUDIO": 400}

    def test_a_tier_without_published_cached_rates_saves_nothing(self):
        got = mfsc.cached_input_summary(
            [self._event(1000, 0, 900, 0)], self.RATES, None)
        assert got["saved_usd"] == 0
        assert got["rates_published"] is False

    def test_absent_usage_fields_are_tolerated(self):
        got = mfsc.cached_input_summary(
            [{"cached": None, "prompt_by_modality": {},
              "cached_by_modality": {}}], self.RATES, self.CACHED)
        assert got["cached_share"] is None
        assert got["saved_usd"] == 0

    def test_modality_counts_reads_sdk_objects(self):
        from google.genai import types
        details = [types.ModalityTokenCount(modality="TEXT", token_count=7),
                   types.ModalityTokenCount(modality="AUDIO", token_count=None),
                   SimpleNamespace(modality="TEXT", token_count=3)]
        assert mfsc._modality_counts(details) == {"TEXT": 10, "AUDIO": 0}
        assert mfsc._modality_counts(None) == {}
