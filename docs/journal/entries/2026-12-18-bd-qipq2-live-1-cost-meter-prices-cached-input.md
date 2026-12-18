---
date: 2026-12-18
bead: polyglot-pdf-qipq2
title: "The app's cost meter prices gemini-live-1 at list price with the cached-input discount"
sprint: 26
tags: [performance]
---

## Trigger

Two beads, one change: `polyglot-pdf-qipq2` (the Live cost meter ignored cached
input tokens) and `polyglot-pdf-tpaxf` (a gemini-live-1 session was priced by
whatever row `model_family()` fell back to). With gemini-live-1 switched on for
demo firms, every such session was being recorded at roughly the 3.8 price:
about $1.05 instead of $0.60 for a W-7 and about $3.50 instead of $1.50 for an
I-90. That figure feeds the usage rollups shown in the admin console and the
per-link spend ceiling, so the ceiling would also have tripped early.

The maintainer's decision (2026-12-17, in chat): record these sessions at
Google's published LIST price WITH the cached discount, not at zero, even while
the demo runs on the unbilled key. The recorded figure should say what a session
costs once it is paid for, and the ceiling should keep working.

## What shipped

- `backend/config.py`: `GEMINI_PRICING_BY_MODEL`, an exact-model table that
  `get_pricing_for_model` consults before the family fallback. It has one row,
  gemini-live-1: the four 3.8 rates plus `cached_text_input` (0.0375 per 1M)
  and `cached_audio_input` (0.15 per 1M). `model_family("gemini-live-1")` still
  returns `"3.8"`, because the adapter branches on the family for the tool and
  wire contract; price and contract are now two separate lookups.
- `live_input_cost_usd` (config.py) is the one arithmetic: per modality,
  `(input - cached) * full rate + cached * cached rate`. A row with no cached
  keys (every family row) prices every input token at the full rate, so 3.8,
  3.1 and 2.5 sessions cost exactly what they did.
- `backend/adapters/live_ai_gemini.py` reads `cache_tokens_details` per turn,
  prices input through that helper, and adds the cached counts to the
  `token_usage` line and the structured `gemini_api_response` metadata (counts
  only).
- `scripts/spikes/measure_form_session_costs.py` reads its cached rates from the
  same row instead of its own literals.

Decisions made while building, and why:

- **A headline cached total with no per-modality breakdown earns no discount.**
  Text and audio have different cached rates, so an unattributed count cannot be
  priced exactly; charging it at the full rate can overstate cost but never
  understate it, which is the safe direction for a spend ceiling. Real Live 1
  metadata attributes every cached token (`cached_unattributed: 0` on all
  recorded runs), so this is a guard, not a live path.
- **Cached counts are clamped to the modality's input tokens**, so a malformed
  report cannot produce a negative cost.
- **No new Firestore field.** The model name is already on every per-turn log
  line and on the session cost summary, which is enough to tell an unbilled
  gemini-live-1 session from a Vertex one.
- **`backend/utils/token_file_logger.py` (the local-dev file) was left alone**;
  its signature is fixed keyword arguments and nothing reads cached counts from
  it.

Checked against real data, not only fakes: the new helper was run over the
recorded usage events of four gemini-live-1 W-7 runs
(`scripts/spikes/data/live1/*.meta.json`) and reproduces the harness's
`saved_usd` to the last printed digit on each (0.3832, 0.5687, 0.6168, 0.6477).

Review. Fresh-eyes (Sonnet) took two rounds. Round 1 found three gaps, all
adopted: no test drove the adapter `get_live_1_ai` builds; the harness and the
app were pinned to the same cached rates but not the same answer; and
`logging-and-cost.md` said the harness shares the app's arithmetic function when
it shares only the rates. Round 2: no gaps. The Opus cross-surface review traced
all eleven changed contracts into their consumers and cleared in one pass; it
also confirmed against the installed SDK and about 370 recorded Live 1 usage
events that prompt token counts include cached tokens, so "input minus cached"
cannot under-state cost. One stale harness comment it flagged was reworded
here; the other non-blocking findings (two of them pre-existing) are filed
together as `polyglot-pdf-qx43b`.

## Lessons

- A pricing lookup that doubles as a behavior switch cannot be given a new key
  without changing behavior. `model_family()` picks both the rate row and the
  adapter's tool contract, so "add a family for the new model" would have
  changed how the adapter talks to it. When one lookup serves two purposes, add
  the second lookup instead of a new key.

## Doc freshness

Updated for this change: `docs/standards/logging-and-cost.md` (the exact-model
row, the cached arithmetic, the new log keys), `docs/standards/ai-models.md`
(where a model with its own price goes), `docs/components/voice-ai.md` (the
cost-tracking paragraph).

## Files touched

- `backend/config.py`
- `backend/adapters/live_ai_gemini.py`
- `backend/tests/unit/test_live_1_cost_meter.py` (new)
- `scripts/spikes/measure_form_session_costs.py`
- `docs/standards/logging-and-cost.md`
- `docs/standards/ai-models.md`
- `docs/components/voice-ai.md`
