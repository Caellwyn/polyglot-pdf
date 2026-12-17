"""
gemini-4-live on the AI Studio free tier (bd polyglot-pdf-r3ham.30):
the harness's `--model 4` tier, the AI-Studio fallback for every tier with no
Vertex id, and the tokens-per-minute pacing that keeps a run under the free
tier's 65,000 input tokens per minute. Offline: no network, no API key.
"""
import asyncio
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SPIKES_DIR = str(_REPO_ROOT / "scripts" / "spikes")
if _SPIKES_DIR not in sys.path:
    sys.path.insert(0, _SPIKES_DIR)

import measure_form_session_costs as mfsc  # noqa: E402
from backend.config import model_family  # noqa: E402

VERTEXLESS = sorted(t for t, ids in mfsc.MODELS.items() if ids["vertex"] is None)


class TestGemini4Tier:
    def test_4_resolves_to_gemini_4_live_on_ai_studio(self):
        assert mfsc.resolve_model_id("4", vertex=False) == "gemini-4-live"
        # 3.8 family on purpose: the live adapter's BLOCKING tool contract
        # and the pricing row are keyed on family "3.8".
        assert model_family("gemini-4-live") == "3.8"
        with pytest.raises(ValueError):
            mfsc.resolve_model_id("4", vertex=True)

    def test_vertexless_tiers_include_4(self):
        assert "4" in VERTEXLESS

    @pytest.mark.parametrize("tier", VERTEXLESS)
    def test_bare_tier_falls_back_to_ai_studio(self, tier, monkeypatch, capsys):
        # Vertex is the default; a tier with no Vertex id must fall back to
        # AI Studio instead of failing. With no key it then stops (rc 1) --
        # after the fallback, which is what is pinned here.
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.setattr(sys, "argv", ["measure", "--model", tier])
        args = mfsc.build_parser().parse_args(["--model", tier])
        assert args.vertex is True
        assert asyncio.run(mfsc.run(args)) == 1
        assert args.vertex is False
        assert "falling back to the AI Studio path" in capsys.readouterr().out

    @pytest.mark.parametrize("tier", VERTEXLESS)
    def test_explicit_vertex_with_vertexless_tier_is_refused(
            self, tier, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv",
                            ["measure", "--model", tier, "--vertex"])
        args = mfsc.build_parser().parse_args(["--model", tier, "--vertex"])
        assert asyncio.run(mfsc.run(args)) == 1
        assert args.vertex is True
        assert "has no Vertex id" in capsys.readouterr().out

    def test_tpm_budget_needs_sim_user(self, monkeypatch, capsys):
        monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
        monkeypatch.setattr(sys, "argv", ["measure"])
        args = mfsc.build_parser().parse_args(
            ["--model", "4", "--no-vertex", "--tpm-budget", "55000"])
        assert asyncio.run(mfsc.run(args)) == 1
        assert "--tpm-budget needs --user sim" in capsys.readouterr().out


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.slept.append(s)
        self.t += s


class TestTokenRateGovernor:
    def _gov(self, budget=60_000):
        clock = FakeClock()
        return mfsc.TokenRateGovernor(budget, clock=clock,
                                      sleep=clock.sleep), clock

    def test_first_turn_never_waits(self):
        gov, clock = self._gov()
        assert asyncio.run(gov.wait_for_room()) == 0
        assert clock.slept == []

    def test_turn_that_fits_goes_immediately(self):
        gov, clock = self._gov()
        gov.record(20_000)
        clock.t += 5
        gov.record(20_000)       # window 40k, estimate 20k -> 60k fits
        assert asyncio.run(gov.wait_for_room()) == 0

    def test_turn_that_would_exceed_waits_for_the_window_to_drain(self):
        gov, clock = self._gov()
        gov.record(25_000)       # t=1000
        clock.t += 10
        gov.record(25_000)       # t=1010; window 50k + est 25k > 60k
        start = clock.t
        waited = asyncio.run(gov.wait_for_room())
        # the first entry expires at t=1060; then 25k + 25k fits
        assert clock.t == pytest.approx(1060.0)
        assert waited == pytest.approx(clock.t - start)
        assert gov.window_tokens() + gov.estimate() <= gov.budget
        assert gov.report()["waits"] == 1

    def test_never_starts_a_turn_over_budget_across_a_long_run(self):
        # The guarantee is on the ESTIMATE (largest of the last three turns):
        # a turn bigger than any recent one can overshoot the budget by the
        # difference, which is why the recommended budget (55k) sits below
        # the free tier's real cap (65k).
        gov, clock = self._gov(budget=55_000)
        sizes = [8_000, 12_000, 15_000, 18_000, 18_000, 20_000] * 6
        for n in sizes:
            asyncio.run(gov.wait_for_room())
            assert (gov.window_tokens() + gov.estimate() <= gov.budget
                    or not gov.log)
            gov.record(n)
            clock.t += 3          # the turn itself takes a few seconds
        assert gov.report()["max_window_tokens"] <= 65_000
        assert gov.report()["wait_s"] > 0

    def test_estimate_is_the_largest_of_the_last_three(self):
        gov, _ = self._gov()
        for n in (30_000, 5_000, 6_000, 7_000):
            gov.record(n)
        assert gov.estimate() == 7_000

    def test_a_turn_bigger_than_the_budget_waits_for_an_empty_window(self):
        gov, clock = self._gov(budget=10_000)
        gov.record(15_000)
        asyncio.run(gov.wait_for_room())
        assert gov.window_tokens() == 0
        assert gov.report()["over_budget_turns"] == 1


class TestGeminiStt:
    """--stt gemini (bd polyglot-pdf-r3ham.30): the divergence-log transcriber
    on a free-tier Gemini text model, same result shape as Cloud STT."""

    class _Client:
        def __init__(self, outcomes):
            self.outcomes = list(outcomes)
            self.calls = []
            self.models = self

        def generate_content(self, model, contents, config):
            self.calls.append(model)
            o = self.outcomes.pop(0)
            if isinstance(o, Exception):
                raise o
            return type("R", (), {"text": o})()

    def _stt(self):
        import sim_user_stt
        return sim_user_stt

    def test_transcribes_with_fixed_confidence_and_no_bill(self):
        stt = self._stt()
        c = self._Client(["You said J O S E."])
        pcm = b"\x01\x00" * 24000 * 2           # 2 s at 24 kHz
        r = stt.recognize_pcm_gemini(c, pcm, 24000, sleep=lambda s: None)
        assert r["text"] == "You said J O S E."
        assert r["confidence"] == 1.0 and r["billed_seconds"] == 0
        assert r["engine"] == stt.GEMINI_STT_MODEL
        assert c.calls == [stt.GEMINI_STT_MODEL]

    def test_retries_a_rate_limit_then_succeeds(self):
        stt = self._stt()
        c = self._Client([RuntimeError("429 RESOURCE_EXHAUSTED"), "ok"])
        slept = []
        r = stt.recognize_pcm_gemini(c, b"\x01\x00" * 48000, 24000,
                                     sleep=slept.append)
        assert r["text"] == "ok"
        assert slept == [stt.GEMINI_STT_RETRY_DELAYS_S[0]]

    def test_non_retryable_error_is_an_stt_error_not_a_retry(self):
        stt = self._stt()
        c = self._Client([RuntimeError("400 INVALID_ARGUMENT")])
        slept = []
        r = stt.recognize_pcm_gemini(c, b"\x01\x00" * 48000, 24000,
                                     sleep=slept.append)
        assert r["verdict"] == "STT_ERROR" and slept == []

    def test_short_clip_is_never_sent(self):
        stt = self._stt()
        c = self._Client([])
        r = stt.recognize_pcm_gemini(c, b"\x01\x00" * 100, 24000)
        assert r["verdict"] == "TOO_SHORT" and c.calls == []

    def test_harness_flag_selects_the_gemini_transcriber(self, monkeypatch):
        args = mfsc.build_parser().parse_args(["--stt", "gemini"])
        assert args.stt == "gemini"
        assert mfsc.build_parser().parse_args([]).stt == "cloud"


class TestSidecarModel:
    """bd polyglot-pdf-v8p2c: the harness secretary sidecar uses the backend's
    own MODEL_LABELING, never a harness-local (retired) id."""

    def test_no_hardcoded_text_model_id_in_the_sidecar(self):
        src = Path(mfsc.__file__).read_text(encoding="utf-8")
        assert 'model="gemini-2.5-flash-lite"' not in src
        assert src.count("model=settings.MODEL_LABELING") == 2

    def test_vertex_lite_sidecar_uses_the_adapter_default_location(self):
        """The 3.x lite models are Vertex-served only at "global" (the
        TextAIGemini default); passing the Live model's regional location
        404s every secretary call. Pin: the MODEL_LABELING sidecar call
        passes no location, like production's get_text_ai."""
        import ast
        tree = ast.parse(Path(mfsc.__file__).read_text(encoding="utf-8"))
        calls = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call)
                 and getattr(n.func, "id", None) == "TextAIGemini"
                 and any(k.arg == "model" and ast.unparse(k.value)
                         == "settings.MODEL_LABELING" for k in n.keywords)]
        assert len(calls) == 2
        for c in calls:
            assert "location" not in {k.arg for k in c.keywords}
