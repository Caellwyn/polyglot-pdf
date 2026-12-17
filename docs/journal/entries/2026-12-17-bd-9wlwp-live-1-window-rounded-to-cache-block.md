---
date: 2026-12-17
bead: polyglot-pdf-9wlwp
title: "gemini-live-1's trim window is rounded up to its next cache block; the I-90 meets the cost goal"
sprint: 26
tags: [performance]
---

## Trigger

The first complete I-90 on `gemini-live-1` cost $1.88 against a goal of $1.77, while the W-7 sat at -43%. The recorded token counts showed why: a cache block only counts once the previous call ran about 1,066 tokens past it, and the I-90's derived window (12,435) sat 1,400 tokens deeper into the second block than the W-7's (11,062), paying full price for them on every call.

## What shipped

- **Two more I-90 runs, free tier, at the W-7's sizes (13,000 to 11,000):** $1.47 and $1.52, both 57 of 57, against $3.55 and 55.3 of 57 on 3.8. Average $1.50, -58%.
- **`snap_window_to_live_1_cache_block`** in `backend/adapters/live_ai_gemini.py`: for `gemini-live-1` only, the derived window is rounded UP to the next point 2,870 tokens past a 4,096-token block, and the trigger sits the usual margin above it. A static window (derivation off) is sent as given. `gemini-3.8-live` is untouched.
- **`LIVE_1_COMPRESSION_WINDOW_HEADROOM_TOKENS` default 3500 -> 2000.** It is now the minimum room; the rounding adds the rest. 2,000 is what the two I-90 runs had (fixed part 5,910 + guidance budget 3,025 under an 11,000 window leaves 2,065).
- Result on the shipped prompt: every form whose largest guidance block is 3,152 tokens or less derives 11,062 with trigger 13,062. The W-7 is unchanged; the I-90 moves from 12,435.
- Findings, the block-model note and the sprint plan are corrected: a larger fixed prompt does not help, and the earlier $0.52 W-7 projection is withdrawn.

## Lessons

- **Where the window sits matters more than how big it is.** 1,400 tokens of extra window cost 28% more on the same form with no accuracy gain.
- **Check a projection against a second form before planning around it.** The block model reproduced the W-7 and ran 10 to 15% high on the I-90.

## Doc freshness

`docs/components/context-compression.md` (the Live 1 sizes row), `scripts/spikes/live1_cache_findings.md`, `docs/sprint_26_live-1-migration_plan.md`.

## Files touched

`backend/adapters/live_ai_gemini.py`, `backend/config.py`, `backend/tests/unit/test_live_ai_gemini.py`, `docs/components/context-compression.md`, `docs/sprint_26_live-1-migration_plan.md`, `scripts/spikes/live1_cache_findings.md`, `scripts/spikes/live1_block_model.py`, `scripts/spikes/data/live1/` (two runs).
