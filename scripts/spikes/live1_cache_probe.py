"""What sets the cached-token count on gemini-live-1? (bd polyglot-pdf-zxzuv)

Short TEXT sessions on the AI Studio free tier, using the exact config the
W-7 harness sends (it is built by the harness, then captured just before the
connect). Each arm changes one thing:

  exact     the production-shaped config, short turns
  history   no compression, about 1,500 tokens of new text per turn
  bigsi     no compression, a longer system instruction
  notools   no compression, no tools (a shorter fixed prefix)

Uses FREE_GEMINI_API_KEY only (see enforce_free_only). Four arms take about
five minutes: one session a minute, to stay under 65,000 tokens a minute.

  PYTHONPATH=. python scripts/spikes/live1_cache_probe.py [arm ...]
"""
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(_ROOT), str(_ROOT / "scripts" / "spikes")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import measure_form_session_costs as harness  # noqa: E402

MODEL = harness.MODEL_LIVE_1_AI_STUDIO
ARMS = ("exact", "history", "bigsi", "notools")
TURNS = ("Please just say hello back in three words.",
         "Good. Now say only the word ready.",
         "What is an ITIN, in one short sentence?",
         "Thanks. Say only the word okay.",
         "Say only the word fine.",
         "Say only the word done.")


def capture_config() -> dict:
    """The connect config the W-7 harness builds, captured without connecting."""
    from backend.adapters.live_ai_gemini import LiveAIGemini
    got = {}
    original = LiveAIGemini._build_live_config

    class Captured(BaseException):
        pass

    def capture(self, *a, **k):
        got["config"] = original(self, *a, **k)
        raise Captured()

    args = harness.build_parser().parse_args(
        ["--model", "live-1", "--no-vertex", "--free-only", "--schema", "w7",
         "--arm", "dti", "--continuous", "--compression",
         "--derive-compression", "--user", "sim", "--actor", "stub",
         "--stt", "gemini", "--max-user-turns", "1",
         "--out-dir", tempfile.mkdtemp()])
    original_probe = harness.probe_stt
    LiveAIGemini._build_live_config = capture
    harness.probe_stt = lambda fn: None
    try:
        asyncio.run(asyncio.wait_for(harness.run(args), 60))
    except (Captured, Exception):
        pass        # the capture stops the run on purpose
    finally:
        LiveAIGemini._build_live_config = original
        harness.probe_stt = original_probe
    if "config" not in got:
        raise SystemExit("the harness never built a Live config")
    return got["config"]


def arm_config(base: dict, arm: str, filler: str) -> dict:
    cfg = dict(base)
    if arm != "exact":
        cfg.pop("context_window_compression", None)
    if arm == "bigsi":
        cfg["system_instruction"] += (
            "\n\nREFERENCE (background only, do not mention):\n" + filler[:36000])
    if arm == "notools":
        cfg.pop("tools", None)
    return cfg


async def run_arm(client, base: dict, arm: str, filler: str) -> None:
    from google.genai import types
    print(arm, flush=True)
    t0 = time.time()

    async def read_turn(session, i):
        async for msg in session.receive():
            if msg.tool_call:
                await session.send_tool_response(function_responses=[
                    types.FunctionResponse(id=f.id, name=f.name,
                                           response={"result": "ok"})
                    for f in msg.tool_call.function_calls])
            u = msg.usage_metadata
            if u:
                print(f"  turn {i} t={time.time() - t0:.1f} "
                      f"prompt={u.prompt_token_count} "
                      f"cached={u.cached_content_token_count}", flush=True)

    async with client.aio.live.connect(
            model=MODEL, config=arm_config(base, arm, filler)) as session:
        for i, text in enumerate(TURNS):
            if arm == "history":
                start = 40000 + i * 5000
                text = ("Background notes, no reply needed on them:\n"
                        + filler[start:start + 5000] + "\n\n" + text)
            await session.send_client_content(
                turns=types.Content(role="user", parts=[types.Part(text=text)]),
                turn_complete=True)
            await asyncio.wait_for(read_turn(session, i), 45)
            await asyncio.sleep(3)


async def main(arms, base: dict) -> None:
    from google import genai
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    filler = (_ROOT / "docs" / "technical_guide.md").read_text(encoding="utf-8")
    for n, arm in enumerate(arms):
        if n:
            await asyncio.sleep(62)
        try:
            await run_arm(client, base, arm, filler)
        except Exception as e:
            print(f"  {arm} failed: {type(e).__name__}: {str(e)[:300]}")


if __name__ == "__main__":
    chosen = sys.argv[1:] or list(ARMS)
    unknown = sorted(set(chosen) - set(ARMS))
    if unknown:
        raise SystemExit(f"unknown arm {unknown}; choose from {ARMS}")
    # capture_config() runs --free-only, which points GEMINI_API_KEY at the
    # free key for the rest of this process.
    asyncio.run(main(chosen, capture_config()))
