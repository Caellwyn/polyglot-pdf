"""gemini-live-1 cost meter: cached input is priced at Google's published rate.

The Live adapter's per-turn cost, session_cost_usd() (read by the ledger and
the per-link spend cap through websocket_routes._session_cost_usd) and the
measurement harness all price cached input tokens per modality:
cost = (input - cached) * full rate + cached * cached rate. Only models with
an explicit GEMINI_PRICING_BY_MODEL row carrying cached rates get the
discount; every family row (3.8, 3.1, 2.5) prices cached tokens at full rate.

ASCII only.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from google.genai import types

from backend.adapters.live_ai_gemini import LiveAIGemini
from backend.dependencies import get_live_1_ai
from backend.services import live_provider
from backend.tests.unit.test_live_provider import _settings
from backend.config import (
    GEMINI_PRICING_BY_FAMILY,
    MODEL_LIVE_1,
    MODEL_NATIVE_STANDARD,
    get_pricing_for_model,
    live_input_cost_usd,
    model_family,
)

_PER_1M = 1_000_000
# Google's published gemini-live-1 LIST prices, per 1M tokens (2026-12-16).
# Written as the human figures so a drifted table fails against the number
# someone read off the page, not against itself.
PUBLISHED_LIVE_1_PER_1M = {
    "text_input": 0.75,
    "audio_input": 3.00,
    "text_output": 4.50,
    "audio_output": 12.00,
    "cached_text_input": 0.0375,
    "cached_audio_input": 0.15,
}


def _mod(modality, n):
    return types.ModalityTokenCount(modality=modality, token_count=n)


class _Session:
    def __init__(self, usage):
        self._usage = usage
        self._gen = None

    async def send_realtime_input(self, **_kw):
        return None

    def receive(self):
        if self._gen is None:
            usage = self._usage

            async def gen():
                yield SimpleNamespace(
                    usage_metadata=usage, tool_call=None, server_content=None)
            self._gen = gen()
        return self._gen


class _Ctx:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


def _usage(cached_text=0, cached_audio=0, headline=None, details=True,
           text_in=6000, audio_in=4000, text_out=20):
    """One usage report: text_in/audio_in prompt tokens, text_out response."""
    cache_details = []
    if cached_text:
        cache_details.append(_mod(types.Modality.TEXT, cached_text))
    if cached_audio:
        cache_details.append(_mod(types.Modality.AUDIO, cached_audio))
    if headline is None:
        headline = cached_text + cached_audio
    return SimpleNamespace(
        prompt_token_count=text_in + audio_in,
        response_token_count=text_out,
        total_token_count=text_in + audio_in + text_out,
        cached_content_token_count=headline,
        cache_tokens_details=cache_details if details else None,
        prompt_tokens_details=[_mod(types.Modality.TEXT, text_in),
                               _mod(types.Modality.AUDIO, audio_in)],
        response_tokens_details=[_mod(types.Modality.TEXT, text_out)],
    )


async def _run(model, usage, adapter=None):
    """Drive one usage report through the real per-turn handler.

    adapter: an already-built adapter to drive instead of constructing one.
    Returns (adapter, the log.info('token_usage') kwargs, structured metadata)."""
    if adapter is None:
        adapter = LiveAIGemini(model=model)
    adapter._log = MagicMock()
    adapter._audio_queue = asyncio.Queue()
    adapter._text_queue = asyncio.Queue()
    adapter._form_session_id = "fs"
    adapter._form_id = "form"
    fake_live = MagicMock()
    fake_live.connect.return_value = _Ctx(_Session(usage))
    adapter._client = SimpleNamespace(aio=SimpleNamespace(live=fake_live))
    with patch("backend.adapters.live_ai_gemini.get_structured_logger") as gl:
        await asyncio.wait_for(adapter._run_session_loop(), timeout=1.0)
    token_usage = [c.kwargs for c in adapter._log.info.call_args_list
                   if c.args and c.args[0] == "token_usage"][0]
    metadata = gl.return_value.log_gemini_api_response.call_args.kwargs["metadata"]
    await adapter.finalize()
    return adapter, token_usage, metadata


def _live1_expected(text_in, audio_in, text_out, cached_text, cached_audio):
    r = PUBLISHED_LIVE_1_PER_1M
    return ((text_in - cached_text) * r["text_input"]
            + cached_text * r["cached_text_input"]
            + (audio_in - cached_audio) * r["audio_input"]
            + cached_audio * r["cached_audio_input"]
            + text_out * r["text_output"]) / _PER_1M


# --- the pricing row -------------------------------------------------------

def test_live_1_row_is_explicit_and_matches_the_published_prices():
    row = get_pricing_for_model(MODEL_LIVE_1)
    assert set(row) == set(PUBLISHED_LIVE_1_PER_1M)
    for key, per_1m in PUBLISHED_LIVE_1_PER_1M.items():
        assert row[key] == pytest.approx(per_1m / _PER_1M), key


def test_live_1_keeps_the_3_8_family_contract_but_not_the_3_8_price_row():
    # The adapter branches on model_family() for the tool/wire contract.
    assert model_family(MODEL_LIVE_1) == "3.8"
    # ... but its price is NOT the plain 3.8 row: that row has no cached rates.
    assert get_pricing_for_model(MODEL_LIVE_1) is not GEMINI_PRICING_BY_FAMILY["3.8"]
    assert "cached_text_input" not in GEMINI_PRICING_BY_FAMILY["3.8"]
    assert "cached_audio_input" in get_pricing_for_model(MODEL_LIVE_1)


def test_no_family_row_publishes_cached_rates():
    for family, row in GEMINI_PRICING_BY_FAMILY.items():
        assert not {"cached_text_input", "cached_audio_input"} & set(row), family


def test_the_harness_reads_its_cached_rates_from_the_app_row():
    mfsc = _harness()
    row = get_pricing_for_model(MODEL_LIVE_1)
    assert mfsc.LIVE_CACHED_RATES_BY_TIER["live-1"] == {
        "text_input": row["cached_text_input"],
        "audio_input": row["cached_audio_input"],
    }


def _harness():
    scripts = str(Path(__file__).resolve().parents[3] / "scripts" / "spikes")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import measure_form_session_costs as mfsc
    return mfsc


@pytest.mark.parametrize("events", [
    # (text in, audio in, cached text, cached audio) per usage event
    [(6000, 4000, 4000, 3000)],
    [(6000, 4000, 0, 3000), (7000, 500, 5870, 0)],
    [(6000, 4000, 0, 0)],
    [(6000, 0, 6000, 0), (0, 4000, 0, 4000), (9000, 2500, 2870, 1200)],
])
def test_the_harness_and_the_app_price_the_same_usage_the_same(events):
    """The harness prices every input token at the full rate and subtracts
    cached_input_summary's saved_usd; the app prices through
    live_input_cost_usd. Same usage, same dollars."""
    mfsc = _harness()
    row = get_pricing_for_model(MODEL_LIVE_1)
    dumps = [{"cached": ct + ca,
              "prompt_by_modality": {"TEXT": t, "AUDIO": a},
              "cached_by_modality": {"TEXT": ct, "AUDIO": ca}}
             for t, a, ct, ca in events]
    saved = mfsc.cached_input_summary(
        dumps, row, mfsc.LIVE_CACHED_RATES_BY_TIER["live-1"])["saved_usd"]
    full = sum(t * row["text_input"] + a * row["audio_input"]
               for t, a, _, _ in events)
    app = sum(sum(live_input_cost_usd(row, t, a, ct, ca))
              for t, a, ct, ca in events)
    assert full - saved == pytest.approx(app, abs=1e-6)
    if any(ct or ca for _, _, ct, ca in events):
        assert saved > 0


# --- the arithmetic helper -------------------------------------------------

class TestLiveInputCost:
    ROW = get_pricing_for_model(MODEL_LIVE_1)

    def test_no_cached_tokens_is_the_plain_full_rate(self):
        t, a = live_input_cost_usd(self.ROW, 1000, 500)
        assert t == pytest.approx(1000 * self.ROW["text_input"])
        assert a == pytest.approx(500 * self.ROW["audio_input"])

    def test_cached_is_clamped_to_the_input_of_that_modality(self):
        # 900 cached audio claimed against 500 audio input: only 500 discount.
        _, a = live_input_cost_usd(self.ROW, 0, 500, 0, 900)
        assert a == pytest.approx(500 * self.ROW["cached_audio_input"])

    def test_negative_cached_counts_never_make_a_negative_cost(self):
        t, a = live_input_cost_usd(self.ROW, 100, 100, -50, -50)
        assert t == pytest.approx(100 * self.ROW["text_input"])
        assert a == pytest.approx(100 * self.ROW["audio_input"])

    def test_a_row_without_cached_rates_ignores_cached_tokens(self):
        row = GEMINI_PRICING_BY_FAMILY["3.8"]
        t, a = live_input_cost_usd(row, 1000, 500, 1000, 500)
        assert t == pytest.approx(1000 * row["text_input"])
        assert a == pytest.approx(500 * row["audio_input"])


# --- through the real per-turn handler -------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("cached_text,cached_audio", [
    (4000, 0),      # cached text only
    (0, 3000),      # cached audio only
    (4000, 3000),   # both
    (0, 0),         # nothing cached: unchanged
])
async def test_live_1_session_cost_uses_cached_rates_per_modality(
        cached_text, cached_audio):
    adapter, _, _ = await _run(
        MODEL_LIVE_1, _usage(cached_text=cached_text, cached_audio=cached_audio))
    expected = _live1_expected(6000, 4000, 20, cached_text, cached_audio)
    assert adapter.session_cost_usd() == pytest.approx(expected)
    assert adapter._session_total_cost == pytest.approx(expected)


@pytest.mark.asyncio
async def test_the_adapter_get_live_1_ai_builds_records_the_cached_cost(monkeypatch):
    """The deployed constructor (backend/dependencies.py), not a look-alike:
    fails if the adapter it builds is priced off the plain 3.8 row."""
    # The fake session ends on its own, which the Live 1 supervisor may count
    # as a failure; keep that pause out of other tests.
    monkeypatch.setattr(live_provider, "_live_1_paused_until", 0.0)
    built = get_live_1_ai(_settings())
    adapter, _, _ = await _run(
        None, _usage(cached_text=4000, cached_audio=3000), adapter=built)
    assert adapter is built
    assert adapter.session_cost_usd() == pytest.approx(
        _live1_expected(6000, 4000, 20, 4000, 3000))
    plain_3_8 = GEMINI_PRICING_BY_FAMILY["3.8"]
    assert adapter.session_cost_usd() < (
        6000 * plain_3_8["text_input"] + 4000 * plain_3_8["audio_input"]
        + 20 * plain_3_8["text_output"])


@pytest.mark.asyncio
async def test_live_1_cached_input_is_cheaper_than_the_plain_3_8_row():
    """Fails if Live 1 silently falls back to the plain 3.8 row."""
    adapter, _, _ = await _run(
        MODEL_LIVE_1, _usage(cached_text=4000, cached_audio=3000))
    plain_3_8 = GEMINI_PRICING_BY_FAMILY["3.8"]
    full = (6000 * plain_3_8["text_input"] + 4000 * plain_3_8["audio_input"]
            + 20 * plain_3_8["text_output"])
    assert adapter.session_cost_usd() < full
    assert adapter.session_cost_usd() == pytest.approx(
        _live1_expected(6000, 4000, 20, 4000, 3000))


@pytest.mark.asyncio
async def test_per_turn_cost_in_the_structured_event_is_the_cached_cost():
    _, token_usage, metadata = await _run(
        MODEL_LIVE_1, _usage(cached_text=4000, cached_audio=3000))
    expected = _live1_expected(6000, 4000, 20, 4000, 3000)
    assert metadata["cost_estimate_usd"] == pytest.approx(expected, abs=1e-8)
    assert token_usage["turn_cost_usd"] == pytest.approx(expected, abs=1e-6)


@pytest.mark.asyncio
async def test_cached_token_counts_are_in_both_per_turn_log_lines():
    _, token_usage, metadata = await _run(
        MODEL_LIVE_1, _usage(cached_text=4000, cached_audio=3000))
    assert token_usage["cached_text_input_tokens"] == 4000
    assert token_usage["cached_audio_input_tokens"] == 3000
    assert metadata["cached_text_input"] == 4000
    assert metadata["cached_audio_input"] == 3000


@pytest.mark.asyncio
async def test_a_model_without_published_cached_rates_is_priced_as_before():
    """cached > 0 on 3.8: cost is byte-identical to the no-cache cost."""
    cached, _, _ = await _run(
        MODEL_NATIVE_STANDARD, _usage(cached_text=4000, cached_audio=3000))
    plain, _, _ = await _run(MODEL_NATIVE_STANDARD, _usage())
    p = GEMINI_PRICING_BY_FAMILY["3.8"]
    expected = 6000 * p["text_input"] + 4000 * p["audio_input"] + 20 * p["text_output"]
    assert cached.session_cost_usd() == plain.session_cost_usd() == expected


@pytest.mark.asyncio
async def test_headline_cached_without_modality_details_earns_no_discount():
    """Cached reported, details missing: unattributed tokens stay full price
    (cost may be over- never under-stated; the spend cap errs safe)."""
    adapter, token_usage, _ = await _run(
        MODEL_LIVE_1, _usage(headline=5000, details=False))
    assert adapter.session_cost_usd() == pytest.approx(
        _live1_expected(6000, 4000, 20, 0, 0))
    assert token_usage["cached_text_input_tokens"] == 0


@pytest.mark.asyncio
async def test_cached_above_input_never_prices_more_than_the_input_tokens():
    adapter, _, _ = await _run(
        MODEL_LIVE_1, _usage(cached_text=9000, cached_audio=9000))
    # clamped to the 6000 text / 4000 audio input tokens actually billed
    assert adapter.session_cost_usd() == pytest.approx(
        _live1_expected(6000, 4000, 20, 6000, 4000))
    assert adapter.session_cost_usd() > 0


@pytest.mark.asyncio
async def test_the_model_name_rides_the_per_turn_structured_event():
    """Live 1 (unbilled key) sessions are told apart from Vertex ones by the
    model on the structured per-turn event (the stdout lines also carry it via
    the adapter's bound logger)."""
    adapter = LiveAIGemini(model=MODEL_LIVE_1)
    adapter._log = MagicMock()
    adapter._audio_queue = asyncio.Queue()
    adapter._text_queue = asyncio.Queue()
    adapter._form_session_id = "fs"
    adapter._form_id = "form"
    fake_live = MagicMock()
    fake_live.connect.return_value = _Ctx(_Session(_usage()))
    adapter._client = SimpleNamespace(aio=SimpleNamespace(live=fake_live))
    with patch("backend.adapters.live_ai_gemini.get_structured_logger") as gl:
        await asyncio.wait_for(adapter._run_session_loop(), timeout=1.0)
    assert gl.return_value.log_gemini_api_response.call_args.kwargs["model"] == MODEL_LIVE_1
    await adapter.finalize()
