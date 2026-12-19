---
date: 2026-12-18
bead: polyglot-pdf-xgqju
title: "Simulated user: a free Gemini actor (--actor gemini), scored against the persona fact sheet"
sprint: 26
tags: [harness, testing]
---

## Trigger

The simulated user that drives whole-form voice test runs chose its moves with
Claude Haiku. The Claude API credits paying for that expired on 2026-12-18, and
testing is free-tier only until further notice. Bead `polyglot-pdf-xgqju`, a
child of the gemini-live-1 migration epic (`polyglot-pdf-i6vv4`), asked for a
free-tier Gemini actor behind the same interface.

The bead's first exit criterion was "picks the same move as Haiku at least 95%
of the time". Checking the disagreements by hand showed Haiku was the one in
error in most of them: it rejects read-backs that are correct. The maintainer
then changed the bar (2026-12-17): the simulated user must be accurate against
the persona fact sheet and must not introduce errors. The change is logged on
the bead.

## What shipped

- `scripts/spikes/sim_user/actor.py`: `GeminiActor`, a `gemini-3.1-flash-lite`
  text actor on the AI Studio free tier. It reads only `FREE_GEMINI_API_KEY`,
  refuses to start when that key equals the billed key, and prices itself at
  $0. A turn with no words in it (empty, dots, `<no speech>` / `{pause}`
  markers) returns `repeat_request` without any request. `HaikuActor` is
  unchanged.
- `scripts/spikes/measure_form_session_costs.py`: `--actor gemini`, which
  requires `--free-only`; the per-decision cost now comes from the actor's own
  rate card when it has one.
- `scripts/spikes/sim_actor_replay.py`: replays recorded Haiku turns through
  the Gemini actor and scores both actors against the fact sheet. A read-back
  that contains the field's true value is judged right automatically; every
  other single read-back carries a hand verdict (`HAND_VERDICTS`). The scorer
  and the replay are pinned to the 22 run files the first replay sampled
  (`--runs-from`), because new recorded runs would otherwise change the sample.
- Measured on 2026-12-18, free tier, $0 (full numbers and every disagreement
  in `scripts/spikes/sim_actor_gemini_findings.md`):
  - 270 recorded turns replayed with the shipped actor. Of 136 judged
    read-backs it gets 133 right on its own and 136 after the harness's
    referee; it never confirms a wrong value. Haiku on the same turns: 124 and
    132, with one wrong value confirmed before the referee caught it.
  - Agreement with Haiku is 93.7% of moves. In the 17 differences Gemini is
    the one at fault once (it offers a true fact when asked which form to
    open).
  - One whole W-7 with the free actor: complete in 46 turns, 22 of 22 fields
    correct against the fact sheet, no off-sheet value, no gate violation, no
    fallback to the stub.
  - The free tier allows 500 actor calls a day, about 10 W-7 runs.

Exit criteria as amended: 1 PASS (136 of 136 after the referee, 0 wrong values
confirmed, all 17 disagreements listed with who was right), 2 PASS (the whole
W-7 above, under `--free-only`), 3 PASS (500 calls a day, about 10 W-7 runs).

Review record. Fresh-eyes (Sonnet), one round, NO-GAPS: its suggestion to pin
the final replay file in a test was adopted; two minor items (retry detection
by message text; two stale sentences in the findings file) are filed as bd
`polyglot-pdf-vn4py`. Opus cross-surface review, two rounds: round 1 found that
the replay tool would take the Gemini-driven W-7 committed here as a Haiku
baseline in any replay not pinned to the original run list; fixed (`load_all`
skips and counts a run another actor drove), re-reviewed, NO-GAPS. It also
found that the experimentation skill still says "Vertex only" with no
free-tier exception; that predates this branch and is filed as bd
`polyglot-pdf-3lbaa`.

Not done here: an I-90 run with the free actor, and run-to-run spread across
several W-7 runs.

## Lessons

- "Agrees with the reference actor" is only a good bar when the reference is
  right. Before using one model's choices as the answer key for another, hand
  check a sample of the disagreements against the real ground truth. Here that
  check reversed the conclusion: the cheaper actor was the more accurate one.
- A seeded sample over "every recorded run" silently changes when a new run
  file lands. Pin the population a committed result was drawn from, and make
  the regression test build its sample the same way.
- One verdict table needs one rule per shape of turn. Two turns of the same
  shape (a read-back followed by a question for another field) had different
  hand verdicts until the builder flagged it.
- A file that records who produced it is only useful if its readers check.
  The run files already named their actor; the replay tool read every one as
  Haiku's until a run from a second actor was committed beside them.

## Doc freshness

No tier-1 or tier-2 doc describes the simulated user's actor choice, so none
was changed. The harness's own module docstring and `--actor` help text were
updated. The findings file is the reference for the numbers.

## Files touched

- `scripts/spikes/sim_user/actor.py` -- `GeminiActor`, `is_silence`, free-key guard
- `scripts/spikes/measure_form_session_costs.py` -- `--actor gemini`, per-actor cost
- `scripts/spikes/sim_actor_replay.py` -- new: replay and fact-sheet scorer
- `scripts/spikes/sim_actor_gemini_findings.md` -- new: method, results, limits
- `backend/tests/unit/test_sim_user_actor.py`, `test_sim_actor_replay.py`,
  `test_sim_user_harness.py` -- tests for the above
- `scripts/spikes/data/sim_user/gemini_actor/*.json` -- replay results
- `scripts/spikes/data/live1/*20261218T104859Z*` -- the whole W-7 run
