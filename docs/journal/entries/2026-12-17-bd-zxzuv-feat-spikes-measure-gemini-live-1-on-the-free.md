---
date: 2026-12-17
bead: polyglot-pdf-zxzuv
title: "Cost harness: gemini-live-1 on the free tier (--model live-1, --free-only, cached-token cost)"
sprint: 26
tags: [harness, performance, testing]
---

## Trigger

`gemini-live-1` was released on 2026-12-16 with 95% off cached input. The maintainer wants a deployed demo on it before Vertex has it, at least 50% lower cost, the same accuracy, and fewer helper systems, with no paid Gemini testing. This is the first task of epic `polyglot-pdf-i6vv4`, plan `docs/sprint_26_live-1-migration_plan.md`.

## What shipped

- **`--model live-1`**: AI Studio only. It falls back to the 3.8 model family for list prices and tool behaviour, as `--model 4` does.
- **`--free-only`**: uses `FREE_GEMINI_API_KEY` and refuses Vertex, Cloud STT, Chirp3 TTS, the pro pass, and a key that is missing or the same as the paid one. It also clears the two SDK switches that send a key-only client to Vertex.
- **Cached-input cost**: cached tokens per modality, and `voice_usd_cached` next to the unchanged `voice_usd`.
- **`live1_cache_probe.py`** and **`live1_block_model.py`**, the findings doc, the run data, and the sprint 26 plan.

Results: W-7 22 of 22 twice, at $0.62 and $0.60 (3.8: $1.06). I-90 57 of 57 at $1.88 (3.8: $3.55), one run. Both need a larger history window than 3.8 uses.

## Lessons

- **The default Gemini key was the billed one.** `GEMINI_API_KEY` on the maintainer's machine belongs to the project with billing on. A "free" run on the default environment would have been a paid run. Ask which project a key belongs to before the first call.
- **A cost projection assumes the conversation stays the same.** The first projection said tighter trimming would save the most. The first complete run showed the trim deleting the current question's guidance, and the model looped for about 20 turns. Run one complete form before recommending a setting.
- **Trim settings do not transfer between models.** Live 1 trims about 1,400 tokens earlier and deeper than it is asked to.
- **Local form copies can turn unrelated tests red.** Six tests read whatever kit is on disk. The baseline-era copies needed for a fair comparison made them fail; removing the copies cleared all six.

## Doc freshness

- No tier-2 component doc describes the spikes harness. `docs/standards/ai-models.md` and the other Vertex-only docs change with the provider bead (`polyglot-pdf-7wxkb`), when the behaviour does.
- The stacked-stamp warnings are in docs this branch does not touch.

## Files touched

- `scripts/spikes/measure_form_session_costs.py`, `live1_cache_probe.py`, `live1_block_model.py`, `live1_cache_findings.md`, `data/live1/`
- `backend/tests/unit/test_measure_harness_live1.py` (new), `test_turn_audio_audit.py`
- `docs/sprint_26_live-1-migration_plan.md` (new), `docs/INDEX.md`
