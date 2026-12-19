# End-of-form check on gemini-3.8-flash (bd polyglot-pdf-r3ham.18)

**Dates:** 2026-12-17 to 2026-12-18. **SDK:** google-genai 2.8.0.
**Instrument:** `backend/scripts/probe_g1b_model_size_bakeoff.py --models gemini-3.8-flash --sizes 132 --prod-prompt` (thinking budget 512, the production prompt `WHOLE_FORM_PRO_SI`).
**Corpus:** the 42 synthetic whole-form cases of `g1b_corpus.build_corpus(132)`: 27 with one planted contradiction, 15 clean. Fingerprint `2d281700907b`.

## Verdict
`gemini-3.8-flash` replaces `gemini-2.5-pro`: on this corpus it catches every planted contradiction, raises no false flag, and on Vertex answers well inside the app's 20 s limit.

## Runs
| run | endpoint | cases with a result | cost |
|---|---|---|---|
| `data/g1b_bakeoff_20261217T164720.csv` | AI Studio free tier | 15 | $0 |
| `data/g1b_bakeoff_20261218T032325.csv` | AI Studio free tier | 12 (a 13th timed out) | $0 |
| `data/g1b_bakeoff_20261218T202944.csv` | Vertex, `global` | 15 | $0.085 at the 2027 rates in our table, about half that at the introductory rates in force |

Each case has exactly one result. Both free-tier runs stopped at the daily quota; the timed-out case was re-run on Vertex.

**App path check (2026-12-18, one call, $0.003):** `get_text_ai_pro` and `FormFillingService.handle_form_complete_pro` with default settings on Vertex, on an 8-field made-up form with one planted contradiction: caught, 5.4 s including opening the connection, priced from the new table row.

## Accuracy (all 42 cases)
| | gemini-3.8-flash, production prompt | gemini-2.5-pro, probe prompt (2026-07-13, `w5_pro_farpair_findings.md`) |
|---|---|---|
| contradictions caught | 27 of 27 | 27 of 27 |
| of those, facts stated far apart on the form | 6 of 6 | 6 of 6 |
| clean forms wrongly flagged | 0 of 15 | 9 of 15 (precision 0.750) |

- The two columns used different prompts. The production prompt carries the instructions added to stop over-flagging after the July run, so the drop from 9 to 0 is the model and the prompt together, not the model alone.
- One caught case (`s132_futuredob_0`) carried a second group pairing date of birth with date of admission. It counts as caught.
- The cases are synthetic. Recall here is an upper bound on recall over real forms.
- The July run recorded fingerprint `6234c5c8f553`, which no tracked kit version reproduces. The case definitions are the same; the form data behind them is not proven byte-identical.

## Speed: the free tier is slow, the model is not
Single-attempt calls only (no retries in the time), same prompt and size:

| endpoint | calls | fastest | median | slowest | over 20 s |
|---|---|---|---|---|---|
| AI Studio free tier | 21 | 2.6 s | 15.7 s | 95.5 s | 7 |
| Vertex | 15 | 1.3 s | 2.1 s | 4.6 s | 0 |

A further 7 free-tier cases needed retries; their `latency_s` (up to 220 s) covers every attempt and the waits between, so it is not a call time. Since 2026-12-18 the probe also records `attempt_s`, the last attempt alone, and `--max-tries 1` turns retries off.

`VALIDATOR_PRO_TIMEOUT_SEC` stays at 20 s: more than four times the slowest Vertex call. Fifteen calls in one sitting do not describe a busy hour or a bad day on Vertex.

## Thinking tokens
The budget is a ceiling, and the model mostly does not think on this task. `thoughts_token_count` was present on 1 of 15 Vertex calls (252) and 4 of 27 free-tier calls (107 to 315). On the Vertex run the API's own total equals input + answer + reported thinking on all 15 calls, so no thinking was left out of the count. The free-tier runs did not record the total.

## Cost
Median 3,425 input and 56 answer tokens. Mean $0.0057 a call at the 2027 rates ($1.50 in / $7.50 out per 1M); `gemini-2.5-pro` measured $0.0093.
