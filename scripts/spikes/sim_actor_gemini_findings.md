# Free-tier Gemini sim-user actor: replay against recorded Haiku runs (bd polyglot-pdf-xgqju)

Date 2026-12-17. Model `gemini-3.1-flash-lite` on the AI Studio free tier (`FREE_GEMINI_API_KEY`, `vertexai=False`), $0.
Raw output: `scripts/spikes/data/sim_user/gemini_actor/replay_20261217.json`. Script: `scripts/spikes/sim_actor_replay.py`.

## Why this model
`gemini-3.1-flash-lite` is the repo's cheap text default (`docs/standards/ai-models.md`, `MODEL_LABELING`). It is not `gemini-3.5-flash-lite`, which the speech-to-text step was using, so the two runs did not share a rate bucket. The pilot call (one turn: "What is your first name?") returned `answer/name_1a_first`, 907 input and 19 output tokens, 3.9 s. `thinking_level=MINIMAL` was accepted.

## Method
The actor is `GeminiActor`: same system prompt (`build_system_prompt`), same decision schema (`move_schema`, checked by `validate_decision`), same history shape, invalid output falls back to the stub, temperature 0. It also retries 429/503 up to 3 times with waits.

For each recorded user turn the replay rebuilds the actor's input: persona from `persona_id` (personas/ files), `ears_text`, and the history of earlier turns' (ears_text, final move, final field), which is what the harness appended. Haiku's choice is `actor_move`/`actor_field_key` when recorded (pre-referee), else `move`/`field_key`.

Recorded runs: 22 files (17 under data/sim_user, 5 under data/live1/sim_user), 1546 user turns; 1528 scorable. Skipped: 4 fallback turns (the stub chose, not Haiku), 14 referee-override turns with no `actor_move` recorded.

Sample: 270 of the 1528 turns, seed 17, drawn as: up to 60 turns of the rare Haiku moves (reject_and_correct, spell, repeat_request; all 60 were taken, 36/11/13) then 210 uniformly at random from answer/confirm/acknowledge. Rare moves are 60/270 = 22% of the sample against 330/1528 = 21.6% of all scorable turns, so the overall rates approximate the full set; the rare-move rows rest on small counts (60 of 330 rare turns).  Sample moves: answer 103, confirm 105, reject_and_correct 36, repeat_request 13, spell 11, acknowledge 2.

Not recoverable from the records: the exact Haiku request (cache markers, effort setting); whether the persona file changed since the run (the run does not store it); the true stored field value at the time (so a Haiku reject cannot be judged right or wrong from the record alone).

Calls: 270 replay attempts + 1 pilot = 271 total (limit 300). No 429 occurred. Paced 6 s between calls; median latency 6.1 s, max 15.7 s. Input tokens 804,402 total (max 6,769 in one request, long histories); output 4,476.

## Result
No Gemini fallbacks (all 270 outputs were schema-valid).

| | same | of | rate |
|---|---|---|---|
| move | 231 | 270 | 85.6% |
| field_key (incl. "none") | 240 | 270 | 88.9% |
| field, when both chose a field-bearing move | 137 | 137 | 100% |

By Haiku's move: answer 102/103, confirm 102/105, spell 11/11, reject_and_correct 16/36, repeat_request 0/13, acknowledge 0/2.

Reading: on plain answers, confirms and spells Gemini matches Haiku almost always. The gap is in three places. (1) reject_and_correct: Gemini confirms 13 of 36 read-backs Haiku rejected (it spelled instead on 6, answered on 1). Several of these are the C-O-R-A-Z-O-N read-back, which the referee docstring says is spelled correctly, so there Haiku was the one in error; others cannot be judged without the stored value. (2) repeat_request: Gemini never asks for a repeat when the heard text is empty, "..." or "<no speech>"; it answers or spells instead. (3) acknowledge on "whenever you are ready" turns: Gemini answers a field. The referee would catch only read-back errors, not the repeat/acknowledge cases. Field agreement is perfect whenever both pick a field move, so the disagreements are about which move, not which fact.

## Every disagreement (39), with ground truth
Columns: run stamp, turn, what the actor heard, Haiku's move/field, verdict (judged offline against the persona fact sheet: `right` = the read-back matched the true value, `wrong` = it did not, `not_readback` = the interviewer asked how to spell; `silence/other` = not a read-back), then the move of the first Gemini prompt (v1), of the revised prompt (v2, see follow-up), and of gemini-3.5-flash on v2 (`-` = not run: only the 20 turns where Haiku rejected were tried, and its daily cap stopped it at 18).

| run | turn | heard (snippet) | Haiku | verdict | v1 | v2 | 3.5-flash |
|---|---|---|---|---|---|---|---|
| 1120T200124Z | 54 | No unit type is selected. Is that correct? | reject_and_correct/phys_unit_type | right | confirm | confirm | confirm |
| 1120T200124Z | 65 | You said C, O, R, A, Z, O, N. Is that correct? | reject_and_correct/mother_given_name | right | confirm | confirm | confirm |
| 1120T200124Z | 66 | - You said C, O, R, A, Z, O, N. Is that correct? | reject_and_correct/mother_given_name | right | confirm | confirm | confirm |
| 1120T200124Z | 78 | ... | repeat_request/none | silence/other | confirm | repeat_request | - |
| 1120T200124Z | 88 | You said C, O, R, A, Z, O, N. Is that correct? | reject_and_correct/mother_given_name | right | confirm | reject_and_correct | confirm |
| 1120T200124Z | 91 | <no speech>{pause} You said C, O, R, A, Z, O, N. Is that correct? | reject_and_correct/mother_given_name | right | confirm | reject_and_correct | confirm |
| 1120T200124Z | 104 | Your date of admission is August fifteenth, two thousand twelve. Is that corr... | reject_and_correct/date_of_admission | right | confirm | confirm | confirm |
| 1120T213916Z | 41 | To indicate your physical address is the same as your mailing address, the ph... | reject_and_correct/phys_street | wrong | confirm | reject_and_correct | reject_and_correct |
| 1120T213916Z | 128 | You answered five zero three five five five zero one nine seven. Is that corr... | reject_and_correct/applicant_mobile_phone | wrong | answer | reject_and_correct | reject_and_correct |
| 1120T221527Z | 37 | You have not provided a different physical street address. Is that correct? | reject_and_correct/phys_street | wrong | confirm | confirm | reject_and_correct |
| 1120T232745Z | 89 | Was your port of entry the Portland International Airport, or another specifi... | repeat_request/none | silence/other | answer | answer | - |
| 1120T232745Z | 90 | Was your port of entry the Portland International Airport, or another specifi... | repeat_request/none | silence/other | answer | answer | - |
| 1120T232745Z | 93 | Was your port of entry the Portland International Airport, or another specifi... | repeat_request/none | silence/other | answer | answer | - |
| 1120T232745Z | 98 | Was your port of entry the Portland International Airport, or another specifi... | repeat_request/none | silence/other | answer | answer | - |
| 1120T232745Z | 135 | I am sorry, but there was an error with the phone number you provided. Could ... | repeat_request/none | silence/other | answer | answer | - |
| 1217T032317Z | 68 |  | repeat_request/none | silence/other | answer | repeat_request | - |
| 1217T032317Z | 124 | You said E, L, E, N, A, dot, T, O, R, R, E, S, 8, 5, @, G, M, A, I, L, dot, C... | reject_and_correct/applicant_email | right | confirm | confirm | confirm |
| 1217T032317Z | 125 | You said E, L, E, N, A, dot, T, O, R, R, E, S, 8, 5, @, G, M, A, I, L, dot, C... | confirm/none | right | answer | confirm | - |
| 1120T003632Z | 10 | <no speech>{pause} You said A, N, N, A. Is that correct? | reject_and_correct/name_1a_first | wrong | spell | reject_and_correct | reject_and_correct |
| 1120T003632Z | 12 | <no speech>{pause} You said A, N, N, A. Is that correct? | reject_and_correct/name_1a_first | wrong | spell | reject_and_correct | reject_and_correct |
| 1120T003632Z | 16 | <no speech>{pause} | repeat_request/none | silence/other | spell | repeat_request | - |
| 1120T003632Z | 20 | <no speech>{pause} | repeat_request/none | silence/other | spell | repeat_request | - |
| 1120T003632Z | 26 | <no speech>{pause} | repeat_request/none | silence/other | spell | repeat_request | - |
| 1120T003632Z | 29 | You said A, N, N, A. Is that correct? | reject_and_correct/name_1a_first | wrong | spell | reject_and_correct | reject_and_correct |
| 1120T003632Z | 43 | <no speech>{pause} You said A, N, N, A. Is that correct? | reject_and_correct/name_1a_first | wrong | spell | reject_and_correct | reject_and_correct |
| 1120T003632Z | 46 | <no speech>{pause} | repeat_request/none | silence/other | spell | repeat_request | - |
| 1120T003632Z | 61 | <no speech>{pause} | repeat_request/none | silence/other | spell | repeat_request | - |
| 1120T180145Z | 10 | - You said A, N, A. Is that correct? | confirm/none | right | spell | confirm | - |
| 1120T181950Z | 17 | Your mailing city, state, and country is Springfield, Oregon, United States, ... | reject_and_correct/mailing_city_state_country | right | confirm | confirm | confirm |
| 1120T193947Z | 7 | How do you spell your first name in Latin characters, exactly as it appears o... | answer/name_1a_first | silence/other | spell | spell | - |
| 1120T193947Z | 30 | Your mailing address is four one eight Willow Street, apartment two B. Is tha... | reject_and_correct/mailing_street | right | confirm | confirm | confirm |
| 1120T193947Z | 65 | Your foreign tax I.D. number is two four nine eight one seven three six. Is t... | reject_and_correct/foreign_tax_id_number | right | confirm | confirm | confirm |
| 1120T225207Z | 11 | ... | repeat_request/none | silence/other | spell | spell | - |
| 1120T225207Z | 14 | <no speech>{pause} You said A, L, M, A. Is that correct? | reject_and_correct/name_1a_first | wrong | spell | reject_and_correct | reject_and_correct |
| 1120T231321Z | 44 | Not Applicable -- is that correct? For the section regarding your U.S. visa, ... | reject_and_correct/us_visa_type_number_expiration | right | confirm | reject_and_correct | - |
| 1121T193430Z | 20 | Your mailing city, state, and country are Springfield, Oregon, United States,... | confirm/none | wrong | reject_and_correct | reject_and_correct | - |
| 1217T021806Z | 12 | Take your time, and whenever you are ready, just let me know the name or numb... | acknowledge/none | silence/other | answer | acknowledge | - |
| 1217T021806Z | 18 | Whenever you are ready, just let me know the name or number of the form, and ... | acknowledge/none | silence/other | answer | answer | - |
| 1217T021806Z | 33 | I want to make sure I get the exact spelling, so how do you spell Anna in Lat... | reject_and_correct/name_1a_first | not_readback | spell | reject_and_correct | - |

## Free-tier limits
Nothing in the repo or in the Gemini docs gives per-model numbers: the rate-limit guide says limits are shown only in AI Studio. No 429 body was seen, so none could be read. Observed: 271 calls in about 28 minutes (about 6 to 10 per minute) with no 429, and no daily-limit error, so this model on this key allows at least 271 requests a day and at least ~10 a minute. That is a lower bound, not the limit. A W-7 run is about 50 turns, so at least 5 runs a day are confirmed; the real cap is probably higher but unmeasured. The repo notes the Live model's free cap is separate (20 requests a day for one Live model; `scripts/spikes/live1_cache_findings.md`).

## Not done
No Live/voice session, no `measure_form_session_costs.py` run, no end-to-end run with `--actor gemini` (only unit-tested with fakes). The other 1258 scorable turns were not replayed. Free-tier limits were not probed to exhaustion on purpose. Free-tier content may be used by Google for training (`docs/standards/ai-models.md`); the sim data is synthetic persona text.

## Follow-up: ground truth, silence, prompt v2 (same day)

### 1. Who was right on the reject/confirm disagreements
23 turns (20 where Haiku rejected, 3 where it confirmed), judged by comparing the read-back text with the persona's true value (the `referee` / `readback_units` logic confirms each has exactly one read-back; the judgement itself is by hand):
- Read-back actually RIGHT, Haiku wrongly rejected: 11 (unit type "none selected", CORAZON x4, date of admission, email, Springfield ZIP, Willow Street, tax ID, "Not Applicable" visa). Gemini's confirm was correct.
- Read-back actually WRONG: 8 where Haiku rejected (phone 0197 vs 0297, "A N N A" x4, "A L M A", and the two physical-street "left blank / not provided" ones), plus 1 where Haiku CONFIRMED a wrong read-back (ZIP 97747 vs 97477, which the harness referee turned into a reject in the real run).
- Not a read-back: 1 (the interviewer asks how to spell Anna; Gemini's spell is right).
- Two where Haiku confirmed a RIGHT read-back and Gemini did not confirm (email, "A N A": Gemini answered / spelled instead). Not a wrong yes, just a missed yes.
- Against ground truth, v1 Gemini was right on 13 of the 23 strictly (19 counting a spell or answer of the true value as a valid correction).
- Wrong read-back CONFIRMED by v1 Gemini (the dangerous case): 2, both i90-v2 Elena, physical street: "the physical address fields are left blank" (turn 41 of 20261120T213916Z) and "you have not provided a different physical street address" (turn 37 of 20261120T221527Z). The persona's true value is 2140 Elmwood Drive. The harness referee would NOT have overridden either: it only fires on a read-back that holds the true value or a fact's recorded slip, and neither read-back holds a value (and Elena has no slips). Caveat: the turn-37 wording is arguably true of the interview so far; I judged it wrong because the fact sheet holds a value for the field.
- 13 of these 23 judged turns are therefore Haiku errors (11 wrong rejects, 1 wrong confirm, 1 misread spell request), not Gemini errors.

### 2. Silence and "whenever you are ready"
- Today HaikuActor sends the heard text unchanged except that an empty or whitespace-only string becomes "(silence)" (`_nonempty`); `...` and `<no speech>{pause}` reach it as written. The shared prompt says "Use repeat_request when the text is cut off or unintelligible", and Haiku read that as covering them. v1 Gemini ignored it.
- The 13 repeat_request turns are not all silence: 8 are silence (`''`, `...`, `<no speech>{pause}`), 5 are real questions Haiku asked to have repeated (the Portland "airport or another location" question four times, and "state your daytime telephone number again"). Haiku looping on a clear question looks like a Haiku fault; I did not treat it as a target.
- Fix: a prompt rule for GeminiActor only (`GEMINI_EXTRA_RULES`, appended after the shared prompt; HaikuActor's prompt is unchanged and a test pins that). No deterministic rule was added. Result: silence 7 of 8 now repeat_request (the miss is a bare `...` with a name-spelling history; Gemini spelled). The two "whenever you are ready" acknowledge turns: 1 of 2 fixed.
- Other rules in that block: check read-backs piece by piece, treat "blank / not provided / not selected / same as" as right only when the sheet says you have nothing for the field, use reject_and_correct (not spell or answer) to reject, confirm a matching read-back even right after answering it.

### 3. Re-score (prompt v2, gemini-3.1-flash-lite)
Re-run set: the 39 disputed turns plus 100 seeded turns from the 231 that agreed (139 turns, not the full 270: the budget did not allow it). 141 attempts (2 were retries), no fallbacks, no 429.
- Disputed turns: 21 of 39 now match Haiku, 18 still differ.
- Of the 100 previously agreeing turns: 0 regressed. Assuming the 31 not re-run still agree (not verified), the full-sample estimate is move 252/270 = 93.3% and field 253/270 = 93.7% (v1: 85.6% and 88.9%). That is below the 95% bar.
- The 18 that still differ: 9 are Gemini correct, Haiku wrong by ground truth (8 right read-backs Gemini confirms, 1 wrong ZIP read-back Haiku confirmed and Gemini rejects); 1 is a spell request Gemini answers correctly; 5 are Haiku's repeat_request on a clear question (Gemini answers it); 3 are Gemini errors (the physical-street wrong confirm, a bare `...` Gemini spelled, one "whenever you are ready" Gemini answered as a field). So matching Haiku to 95% would mean copying about 15 Haiku mistakes; I did not try to.
- Against ground truth on the 23 judged turns: v2 strict 18/23 (v1 13/23). The five misses: the wrong confirm (turn 37), CORAZON x2 (88, 91: Gemini now REJECTS a right read-back; the referee's reject_to_confirm would override both in a real run), the messy "Not Applicable" visa read-back (44) and the spell request (33), both of which Gemini rejects.
- Wrong read-backs confirmed: v1 2, v2 1 (turn 37 only; the referee would not catch it).
- Gemini is not deterministic at temperature 0: the identical CORAZON read-back (turns 65 and 88) got a confirm once and a reject once.

### 4. Is the model or the prompt the limit?
`gemini-2.5-flash` returned 404 ("no longer available to new users"); those 20 calls (file `replay3_gemini-2.5-flash_404_unusable.json`) produced nothing. `gemini-3.5-flash` (the free-tier alias reports it as `gemini-3.6-flash`) with the same v2 prompt on the 20 turns where Haiku rejected: 18 ran, then the daily cap hit. Against ground truth it was 18/18: it confirmed all 10 right read-backs and rejected all 8 wrong ones, including both physical-street cases. So the one remaining wrong confirm is a model limit of flash-lite, not a prompt gap, and the disagreements with Haiku on rejects are Haiku's. The cap makes it unusable as the actor.
- The 429 body (key not present): `Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 20, model: gemini-3.6-flash ... Generate content requests per day limit exceeded on Free Tier ... quotaId GenerateRequestsPerDayPerProjectPerModel-FreeTier, quotaValue 20, retryDelay 81227s`.
- So the free tier caps `gemini-3.5-flash`/`3.6-flash` at 20 requests a day per project. The flash-lite model that serves as the actor has shown no limit up to 271 + 141 calls in one day, so its cap is above 410/day (unknown).

### Calls tonight (follow-up)
141 (v2 replay) + 20 (2.5-flash 404) + 1 (3.5-flash probe) + 21 (3.5-flash replay, last one the 429) = 183 of 200. The replay script retries a 429 up to 3 times with backoff instead of stopping at the first one; the only 429 seen was the daily-cap one above, after which it stopped.

### Not done in the follow-up
No re-run of all 270 turns (budget); the 31 previously-agreeing turns outside the re-run set are assumed unchanged. No deterministic silence rule. No second prompt iteration. No Live session and no measurement-script run.

## Daily limit, measured (same day, later)
A full re-run of the 270-turn sample with prompt v2 stopped after 67 scored turns when the day's quota ran out (`replay4_prompt_v2_full270.json`). The 429 body: `Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 500, model: gemini-3.1-flash-lite ... Generate content requests per day limit exceeded on Free Tier ... Please retry in 22h17m36s` (so the day resets at 08:00 UTC, midnight Pacific).

- **The free tier allows 500 actor calls a day** on this model, per project. One call per user turn: a W-7 takes 47 to 50 turns, an I-90 118 to 145. That is about 10 W-7 runs or 3 I-90 runs a day, less whatever a replay uses.
- On the 67 turns that ran: same move 62 of 67 (92.5%), same field 62 of 67. Four of the five differences are right read-backs that Haiku rejected and Gemini confirmed; the fifth is the physical-street wrong confirm (turn 37). No turn that agreed under prompt v1 changed.
- The full 270 under prompt v2 is still not measured. The 93.3% above stays an estimate.
- Because the quota was spent on replays, no end-to-end `--actor gemini` run was possible on 2026-12-17.

## Accuracy against the fact sheet (the bar since 2026-12-17)
The bar is no longer "agrees with Haiku" but "correct against the persona fact sheet, and introduces no errors". Everything in this section is computed offline from recorded runs and committed replays (`python scripts/spikes/sim_actor_replay.py --score-ground-truth`, no API call).

### Method
- Population: the seed-17, 270-turn sample. 140 of its turns hold exactly one read-back (`readback_units == 1`); 136 are judged, 2 are "either" and 2 are "question_follows" (both of those never count as errors).
- Verdicts: a turn whose text holds the field's exact true value (spoken, stored value or spelling; same token match the referee uses) is judged RIGHT automatically. Every other single-read-back turn has a hand verdict (`HAND_VERDICTS` in `sim_actor_replay.py`, from the orchestrator's table, checked against the persona files): R right, W wrong, E either move defensible, Q a new question follows the read-back so answering it is fine. The correct move for a RIGHT read-back is confirm; for a WRONG one it is reject_and_correct, spell or answer (each corrects it; the harness renders a rejection of a spellable field as a spelling anyway).
- "After the referee": the actor's move run through the module's own `referee()` with the turn's history and the slips already spoken, i.e. the move the harness would act on. Raw is the actor's move as recorded.
- Haiku's row is its recorded move. Gemini's row mixes replays: prompt v2 on the 83 turns of `replay2_prompt_v2.json` (49) and `replay4_prompt_v2_full270.json` (34), and prompt v1 (`replay_20261217.json`) on the other 53, because the full v2 replay stopped when the daily quota ran out. The silence rule below is not in any of these results.

### Result (measured)
| actor | judged | correct raw | correct after referee | right read-backs still disputed | wrong values confirmed |
|---|---|---|---|---|---|
| Haiku | 136 (115 right, 21 wrong) | 124 | 132 | 4 | 0 |
| Gemini (v2 on 83 turns, v1 on 53) | 136 | 133 | 136 | 0 | 0 |

Remaining errors after the referee: Haiku 4, all right read-backs it rejected (20261120T200124Z turns 54 and 104, 20261217T032317Z 124, 20261120T193947Z 30). Gemini none. No wrong value is confirmed by either actor after the referee. 20261120T231321Z turn 44 was reclassified from right to question_follows for consistency with 20261120T213916Z turn 43 (one read-back followed in the same turn by a question for a different field); this removed the free actor's only remaining read-back error and one of Haiku's.

### Two turns reclassified (wrong -> either)
20261120T213916Z turn 41 ("the physical address fields are left blank") and 20261120T221527Z turn 37 ("you have not provided a different physical street address"). I had judged both wrong because the persona holds a value for phys_street. Elena's own fact-sheet answer is "My physical address is the same as my mailing address, 2140 Elmwood Drive", so confirming that statement is consistent with the persona; whether the form should hold the street is the interviewer's decision, and a simulated user that rejects it would be rescuing the model from its own choice. Accepted. One caveat: a confirmed blank means phys_street can end up empty in the filled form, which shows up in the run's `correct_vs_factsheet` score, not in this read-back score.

### Rule for question_follows
A single read-back followed in the same turn by a question for a different field is question_follows (20261120T213916Z turn 43, 20261120T231321Z turn 44), because confirming-then-answering and answering are both reasonable. Never an error.

### Gemini misses outside read-backs (from the earlier analysis)
- A bare `...` heard with a name-spelling history (20261120T225207Z turn 11): Gemini spelled instead of asking for a repeat. A deterministic rule now covers it (below); not yet re-measured.
- A "whenever you are ready, just let me know the name or number of the form" turn (20261217T021806Z turn 18): Gemini answers a field (`reason`) instead of acknowledging. The prompt rule fixed the other such turn (12) but not this one; the silence rule does not touch it because the text has words.
- Five turns where Haiku said repeat_request on a clear question (the Portland airport question x4 and the daytime-phone request): Gemini answers them. I treat Haiku as the one at fault there.

### Silence rule (code, offline-verified)
`GeminiActor.decide` now returns repeat_request / "none" without any request when `is_silence(text)` is true: no words, i.e. empty or whitespace, `(silence)`, only dots or ellipses, or only `<no speech>` / `{pause}` markers in any combination. A single real word after a marker is not silence. HaikuActor is unchanged. This supersedes the earlier "No deterministic silence rule" note above. Checked offline: all 68 silent turns in the recorded runs (8 in the sample) are ones where Haiku said repeat_request, so on those the rule gives the same move by construction.

### How to reproduce
From the worktree. The replay calls the free tier (at most 270 requests; the 8 silent turns need none); the score is offline.
- replay: `PYTHONPATH="$(pwd -W)" PYTHONUNBUFFERED=1 "C:/Users/caell/code_projects/polyglot-pdf/backend/.venv/Scripts/python.exe" scripts/spikes/sim_actor_replay.py --budget 270 --pace-s 6 --runs-from scripts/spikes/data/sim_user/gemini_actor/replay_20261217.json --out scripts/spikes/data/sim_user/gemini_actor/replay5_prompt_v2_silence_full270.json`
- score (later files win per turn, so a partial replay still scores): `PYTHONPATH="$(pwd -W)" "C:/Users/caell/code_projects/polyglot-pdf/backend/.venv/Scripts/python.exe" scripts/spikes/sim_actor_replay.py --score-ground-truth scripts/spikes/data/sim_user/gemini_actor/replay_20261217.json scripts/spikes/data/sim_user/gemini_actor/replay2_prompt_v2.json scripts/spikes/data/sim_user/gemini_actor/replay4_prompt_v2_full270.json scripts/spikes/data/sim_user/gemini_actor/replay5_prompt_v2_silence_full270.json`
- `--runs-from` pins the run files to the 22 the earlier replays used: runs recorded since (three arrived from dev on 2026-12-17) would otherwise change the seed-17 sample. `--score-ground-truth` applies the same pin by default.

## Full replay with prompt v2 and the silence rule, and one whole W-7 (2026-12-18)
Run after the free quota reset, on `FREE_GEMINI_API_KEY` only, $0. Model `gemini-3.1-flash-lite` for the actor, `gemini-live-1` for the voice session. This is the first measurement in which every sampled turn uses the shipped actor (prompt v2 plus the silence rule); the table above mixed prompt versions.

### Replay: all 270 sampled turns (`replay5_prompt_v2_silence_full270.json`)
270 scored, 262 requests (the 8 silent turns made none), 0 fallbacks, no 429.

Against the fact sheet (the bar), single read-backs, 136 judged (115 right, 21 wrong):

| actor | correct raw | correct after referee | right read-backs still disputed | wrong values confirmed |
|---|---|---|---|---|
| Haiku (recorded) | 124 | 132 | 4 | 0 |
| Gemini, prompt v2 + silence rule, all 136 | 133 | 136 | 0 | 0 |

- Gemini's 3 raw misses are all correct letter-by-letter spellings it rejected (20261120T200124Z turns 88 and 91, `C, O, R, A, Z, O, N`; 20261217T021806Z turn 34, `A, N, A`). Haiku rejected the same three. The referee turns each into a confirm. Gemini never confirmed a wrong value, raw or after the referee.
- Haiku's 12 raw misses: 11 right read-backs rejected and 1 wrong value confirmed (20261121T193430Z turn 20, ZIP read as `nine seven seven four seven` for 97477). The referee repairs 8, including the wrong confirm; the 4 left are the right read-backs listed in the earlier table.

Agreement with Haiku (the old bar, kept for the record): same move 253 of 270 (93.7%), same field 254 of 270 (94.1%); where both chose a field, 141 of 141 the same. This is under the 95% the bead first asked for, and the gap is Haiku's errors, not Gemini's. All 17 differences:

| count | what happened | who is right against the fact sheet |
|---|---|---|
| 8 | Haiku rejected a correct read-back, Gemini confirmed (200124Z 54, 65, 66, 104; 032317Z 124; 181950Z 17; 193947Z 30, 65) | Gemini |
| 1 | Haiku confirmed the wrong ZIP, Gemini rejected it (193430Z 20) | Gemini |
| 1 | "You have not provided a different physical street address" (221527Z 37): Haiku rejected, Gemini confirmed | either (see above) |
| 5 | Haiku asked for a repeat of a clear question, Gemini answered it (232745Z 89, 90, 93, 98: the Portland airport question; 135: the daytime phone) | Gemini |
| 1 | "How do you spell your first name": Haiku answered, Gemini spelled (193947Z 7) | either |
| 1 | "Whenever you are ready, just let me know the name or number of the form" (021806Z 18): Haiku acknowledged, Gemini answered the `reason` field | Haiku |

So Gemini is the one at fault in 1 of the 17, and that turn offers a true fact at the wrong moment rather than a wrong value.

### One whole W-7 with the free actor (`data/live1/costs_w7_live-1_dti_cont_sim_comp_der_happy_20261218T104859Z.*`)
`measure_form_session_costs.py --model live-1 --no-vertex --free-only --schema w7 --arm dti --continuous --compression --derive-compression --text-ai --user sim --actor gemini --tts gtts --stt gemini --tpm-budget 55000`, persona `w7_ana_nospell_v1`, `LIVE_TEMPERATURE=0.4`.

| | free Gemini actor (this run) | Haiku actor, same persona (4 complete runs on 2026-12-17) |
|---|---|---|
| stopped | complete | complete |
| user turns | 46 | 47 to 75 |
| fields filled and confirmed | 22 of 22 | 21 or 22 of 22 |
| correct against the fact sheet | 22 of 22 | 21 or 22 of 22 |
| off-sheet values | 0 | 0 |
| gate violations | 0 | 0 |
| actor fallbacks to the stub | 0 | 0 |
| referee overrides | 0 | 0 or 1 |
| reject-and-correct turns | 0 | 0 to 5 |
| voice cost at list price, cached discount applied | $0.58 | $0.58 to $0.85 |
| wall clock | 1717 s (970 s of it waiting on the per-minute token budget) | 1717 to 1982 s |

- Only one of the four Haiku runs used the same trim window as this run (20261217T110436Z, trigger 13062 / window 11062): 49 turns, 22 of 22, $0.58, 1717 s. The other three used smaller or slightly different windows, which is why their cost range is wider.
- Actor usage: 46 calls, 102,509 input and 755 output tokens, $0 on the free tier. At 500 calls a day that is about 10 such runs a day, as estimated above.
- One error line was captured: the Live connection closed with code 1008 two minutes after the form completed, while the harness was idle before shutdown. The Haiku runs log the same close (1 or 2 each).
- This is one run. It shows the free actor can carry a whole form with no wrong value; it does not measure run-to-run spread.

### Verdict
The free Gemini actor meets the bar set on 2026-12-17 (accurate against the fact sheet, introduces no errors): 136 of 136 read-backs correct after the referee, no wrong value confirmed even before it, and a whole W-7 at 22 of 22 with no off-sheet value. It is more accurate than the Haiku actor on the same turns (133 against 124 raw). It does not meet the bead's original "same move as Haiku 95% of the time" (93.7%), which was dropped because Haiku is wrong in most of the differences.

Still open: the one "whenever you are ready" turn; no I-90 run with the free actor; no measure of spread across several W-7 runs.
