---
date: 2026-12-19
bead: polyglot-pdf-r3ham.18
title: "End-of-form contradiction check moves from gemini-2.5-pro to gemini-3.8-flash"
sprint: 26
tags: [performance, testing]
---

## Trigger

`gemini-2.5-pro`, the model behind the one whole-form contradiction check run
when a form is finished, is past its 2026-10-20 Vertex retirement. The
maintainer picked `gemini-3.8-flash` (2026-12-17) and approved measuring the
last cases on Vertex (2026-12-18).

## What shipped

- `VALIDATOR_PRO_MODEL` defaults to `gemini-3.8-flash`, with a price row at the
  rates that apply from 2027-01-01. Thinking budget (512) and the 20 s
  fail-open limit are unchanged.
- The cost harness's `--pro-pass --vertex` path no longer forces a regional
  endpoint; the model is served only at `global`.
- The probe gained a 3.8-flash arm, `--free-only`, `--pace-s`,
  `--skip-cases-in` (resume from earlier result files), `--max-tries`, and two
  columns: `attempt_s` (last attempt alone) and `total_tok` (the API's total).
- Measured on the 42-case synthetic corpus with the shipped prompt: 27 of 27
  contradictions caught, 0 of 15 clean forms flagged, about $0.006 a form.
  Vertex answered 15 of 15 in 1.3 to 4.6 s. Details and limits:
  `scripts/spikes/validator_3_8_flash_findings.md`.
- One live call through the app's own service path on Vertex caught a planted
  contradiction in 5.4 s.
- Fresh-eyes review (Sonnet, 1 round): no blocking gap. Adopted: comments that
  still named the old model or its $0.0093 cost, an unmeasured claim about a
  zero thinking budget, a wrong probe docstring, and the live app-path check.
- Cross-surface review (Opus, 1 round): no behavioral gap. Fixed two wrong
  statements: the sprint 26 plan still said to drop this model for the cheap
  checker, and the new price and endpoint rows sat under older check dates.
  Deferred: bd polyglot-pdf-79gvn.

## Lessons

- A latency column that sums retries and waits is not a call time. The free-tier
  figures read as "three-minute calls" until the maintainer asked how one call
  could take that long. Record the single attempt next to the end-to-end time.
- Free-tier latency says nothing about Vertex latency. Accuracy transfers
  between the two endpoints; speed has to be measured where production runs.

## Doc freshness

Updated `ai-models.md`, `logging-and-cost.md` and `validation-delegation.md`. The
last one, and a comment in `backend/config.py`, warned of a 0.750 precision
that predates the shipped prompt; both now state the new measurement.

## Files touched

- `backend/config.py`, plus comments in `dependencies.py`, `text_ai_gemini.py`,
  `form_filling_service.py`, `validator_service.py`, `websocket_routes.py`
- `backend/scripts/probe_g1b_model_size_bakeoff.py`, `free_only_key.py`, `skip_cases.py`
- `scripts/spikes/measure_form_session_costs.py`
- `backend/tests/unit/`: `test_validator_model_3_8_flash.py`, `test_free_only_key.py`,
  `test_skip_cases.py`, `test_g1b_probe_attempts.py`, `test_pricing_tables.py`, `test_text_ai_gemini.py`
- `scripts/spikes/data/g1b_bakeoff_2026121*`, `scripts/spikes/validator_3_8_flash_findings.md`
