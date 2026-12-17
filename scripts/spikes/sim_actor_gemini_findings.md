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

## Every disagreement (39)
| # | run | turn | heard (snippet) | Haiku move/field | Gemini move/field |
|---|---|---|---|---|---|
| 1 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T200124Z | 54 | No unit type is selected. Is that correct? | reject_and_correct/phys_unit_type | confirm/none |
| 2 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T200124Z | 65 | You said C, O, R, A, Z, O, N. Is that correct? | reject_and_correct/mother_given_name | confirm/none |
| 3 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T200124Z | 66 | - You said C, O, R, A, Z, O, N. Is that correct? | reject_and_correct/mother_given_name | confirm/none |
| 4 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T200124Z | 78 | ... | repeat_request/none | confirm/none |
| 5 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T200124Z | 88 | You said C, O, R, A, Z, O, N. Is that correct? | reject_and_correct/mother_given_name | confirm/none |
| 6 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T200124Z | 91 | <no speech>{pause} You said C, O, R, A, Z, O, N. Is that correct? | reject_and_correct/mother_given_name | confirm/none |
| 7 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T200124Z | 104 | Your date of admission is August fifteenth, two thousand twelve. Is that correct? | reject_and_correct/date_of_admission | confirm/none |
| 8 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T213916Z | 41 | To indicate your physical address is the same as your mailing address, the physical address field... | reject_and_correct/phys_street | confirm/none |
| 9 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T213916Z | 128 | You answered five zero three five five five zero one nine seven. Is that correct? | reject_and_correct/applicant_mobile_phone | answer/applicant_mobile_phone |
| 10 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T221527Z | 37 | You have not provided a different physical street address. Is that correct? | reject_and_correct/phys_street | confirm/none |
| 11 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T232745Z | 89 | Was your port of entry the Portland International Airport, or another specific location in Portland? | repeat_request/none | answer/p3_poe_city_state |
| 12 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T232745Z | 90 | Was your port of entry the Portland International Airport, or another specific location in Portland? | repeat_request/none | answer/p3_poe_city_state |
| 13 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T232745Z | 93 | Was your port of entry the Portland International Airport, or another specific location in Portland? | repeat_request/none | answer/p3_poe_city_state |
| 14 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T232745Z | 98 | Was your port of entry the Portland International Airport, or another specific location in Portland? | repeat_request/none | answer/p3_poe_city_state |
| 15 | i90-v2_3.8_dti_cont_sim_comp_der_happy_20261120T232745Z | 135 | I am sorry, but there was an error with the phone number you provided. Could you please state you... | repeat_request/none | answer/applicant_daytime_phone |
| 16 | i90-v2_live-1_dti_cont_sim_comp_happy_20261217T032317Z | 68 |  | repeat_request/none | answer/class_of_admission |
| 17 | i90-v2_live-1_dti_cont_sim_comp_happy_20261217T032317Z | 124 | You said E, L, E, N, A, dot, T, O, R, R, E, S, 8, 5, @, G, M, A, I, L, dot, C, O, M. Is that corr... | reject_and_correct/applicant_email | confirm/none |
| 18 | i90-v2_live-1_dti_cont_sim_comp_happy_20261217T032317Z | 125 | You said E, L, E, N, A, dot, T, O, R, R, E, S, 8, 5, @, G, M, A, I, L, dot, C, O, M. Is that corr... | confirm/none | answer/applicant_email |
| 19 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T003632Z | 10 | <no speech>{pause} You said A, N, N, A. Is that correct? | reject_and_correct/name_1a_first | spell/name_1a_first |
| 20 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T003632Z | 12 | <no speech>{pause} You said A, N, N, A. Is that correct? | reject_and_correct/name_1a_first | spell/name_1a_first |
| 21 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T003632Z | 16 | <no speech>{pause} | repeat_request/none | spell/name_1a_first |
| 22 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T003632Z | 20 | <no speech>{pause} | repeat_request/none | spell/name_1a_first |
| 23 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T003632Z | 26 | <no speech>{pause} | repeat_request/none | spell/name_1a_first |
| 24 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T003632Z | 29 | You said A, N, N, A. Is that correct? | reject_and_correct/name_1a_first | spell/name_1a_first |
| 25 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T003632Z | 43 | <no speech>{pause} You said A, N, N, A. Is that correct? | reject_and_correct/name_1a_first | spell/name_1a_first |
| 26 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T003632Z | 46 | <no speech>{pause} | repeat_request/none | spell/name_1a_first |
| 27 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T003632Z | 61 | <no speech>{pause} | repeat_request/none | spell/name_1a_first |
| 28 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T180145Z | 10 | - You said A, N, A. Is that correct? | confirm/none | spell/name_1a_first |
| 29 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T181950Z | 17 | Your mailing city, state, and country is Springfield, Oregon, United States, nine seven four seve... | reject_and_correct/mailing_city_state_country | confirm/none |
| 30 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T193947Z | 7 | How do you spell your first name in Latin characters, exactly as it appears on your passport or g... | answer/name_1a_first | spell/name_1a_first |
| 31 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T193947Z | 30 | Your mailing address is four one eight Willow Street, apartment two B. Is that correct? | reject_and_correct/mailing_street | confirm/none |
| 32 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T193947Z | 65 | Your foreign tax I.D. number is two four nine eight one seven three six. Is that correct? | reject_and_correct/foreign_tax_id_number | confirm/none |
| 33 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T225207Z | 11 | ... | repeat_request/none | spell/name_1a_first |
| 34 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T225207Z | 14 | <no speech>{pause} You said A, L, M, A. Is that correct? | reject_and_correct/name_1a_first | spell/name_1a_first |
| 35 | w7_3.8_dti_cont_sim_comp_der_happy_20261120T231321Z | 44 | Not Applicable -- is that correct? For the section regarding your U.S. visa, please provide your ... | reject_and_correct/us_visa_type_number_expiration | confirm/none |
| 36 | w7_3.8_dti_cont_sim_comp_der_happy_20261121T193430Z | 20 | Your mailing city, state, and country are Springfield, Oregon, United States, nine seven seven fo... | confirm/none | reject_and_correct/mailing_city_state_country |
| 37 | w7_live-1_dti_cont_sim_comp_der_happy_20261217T021806Z | 12 | Take your time, and whenever you are ready, just let me know the name or number of the form. | acknowledge/none | answer/reason |
| 38 | w7_live-1_dti_cont_sim_comp_der_happy_20261217T021806Z | 18 | Whenever you are ready, just let me know the name or number of the form, and we can begin. | acknowledge/none | answer/reason |
| 39 | w7_live-1_dti_cont_sim_comp_der_happy_20261217T021806Z | 33 | I want to make sure I get the exact spelling, so how do you spell Anna in Latin characters, as it... | reject_and_correct/name_1a_first | spell/name_1a_first |

## Free-tier limits
Nothing in the repo or in the Gemini docs gives per-model numbers: the rate-limit guide says limits are shown only in AI Studio. No 429 body was seen, so none could be read. Observed: 271 calls in about 28 minutes (about 6 to 10 per minute) with no 429, and no daily-limit error, so this model on this key allows at least 271 requests a day and at least ~10 a minute. That is a lower bound, not the limit. A W-7 run is about 50 turns, so at least 5 runs a day are confirmed; the real cap is probably higher but unmeasured. The repo notes the Live model's free cap is separate (20 requests a day for one Live model; `scripts/spikes/live1_cache_findings.md`).

## Not done
No Live/voice session, no `measure_form_session_costs.py` run, no end-to-end run with `--actor gemini` (only unit-tested with fakes). The other 1258 scorable turns were not replayed. Free-tier limits were not probed to exhaustion on purpose. Free-tier content may be used by Google for training (`docs/standards/ai-models.md`); the sim data is synthetic persona text.
