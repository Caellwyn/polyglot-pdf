# Sprint 26 -- move the voice model to gemini-live-1

Epic: `polyglot-pdf-i6vv4`. Directed by the maintainer 2026-12-16.

## Why

`gemini-live-1` (released 2026-12-16) is the first Live model with input caching:
cached input costs 95% less. It is on the Gemini API (AI Studio) now and not yet on
Vertex. The maintainer set three goals:

1. Cut the cost per form by at least 50%.
2. Keep or improve accuracy, measured with the adaptive simulated user.
3. Simplify: remove helper systems where goals 1 and 2 still hold.

And two conditions:

- A **working deployed demo on Live 1** now, before Vertex offers it, with easy
  fallback to Vertex for live clients. There are no live clients yet.
- **No paid Gemini testing.** Free-tier quota only, waiting for resets; cost is
  computed from the token counts the API reports. Claude API credits cover the
  Haiku simulated user until 2026-12-18, then a free Gemini replacement.

## What we measured on 2026-12-16 (free tier, $0)

- Live 1 connects with the exact production configuration and fills fields.
- **Caching works, in blocks.** In four probe sessions each model call had
  3,114, 7,210 or 11,306 cached tokens, 4,096 apart, or none. A block becomes usable once an earlier
  request with the same prefix was a few hundred tokens longer than the block
  boundary. A 4,296-token prefix got no hit; a 5,415-token one got 3,114.
- Cached blocks carried over between separate sessions minutes apart.
- Our fixed part (instructions + tools) is about 5,400 tokens, so one block fits.
  After each history trim only the fixed part still matches.
- **Letting history grow costs more, not less.** The part after the last full block
  is re-read at full price and is mostly audio, the most expensive input.
- **Today's trimming breaks Live 1.** On the first complete W-7, trimming at
  question 2 cut the context to 5,925 tokens, the size of the bare instructions. The
  current question's guidance was gone; the model re-asked question 1 and then asked
  "which form are we working on?" for about 20 turns, until a reconnect restored it.
  Live 1 trims about 1,400 tokens earlier and deeper than the settings say (asked to
  keep 8,161, it kept about 6,800), so it needs a larger window than 3.8 does.
- A session closes after 120 seconds with no activity (close code 1008). One session
  also closed after 8.5 minutes with code 1000 and no reason given.

Measured on complete W-7 runs (3.8 baseline: $1.06, 22 of 22, 48-49 user turns):

| Setting | Computed cost | Correct | User turns |
|---|---|---|---|
| Today's trimming (9,661 down to 8,161) | $0.85 (-20%) | 21 of 22 (one address in a different order) | 75, about 25 of them lost to the loop |
| Larger window (13,000 down to 11,000), run 1 | $0.62 (-41%) | 22 of 22 | 50 |
| Larger window, run 2 | $0.60 (-43%) | 22 of 22 | 47 |
| The app's derived default (13,062 down to 11,062) | $0.58 (-45%) | 22 of 22 | 49 |

On the I-90 (3.8 baseline $3.55, average 55.3 of 57):

| Setting | Computed cost | Correct | User turns |
|---|---|---|---|
| 14,400 down to 12,400 | $1.88 (-47%) | 57 of 57 | 125 |
| 13,000 down to 11,000 (the W-7's setting), run 1 | $1.47 (-59%) | 57 of 57 | 118 |
| 13,000 down to 11,000, run 2 | $1.52 (-57%) | 57 of 57 | 122 |

The two runs on the W-7's setting average $1.50 (-58%), inside the $1.77 goal.

**Where the window sits decides the cost.** A cache block only counts once the
previous call ran about 1,066 tokens past it, and whatever lies beyond the last
counted block is re-read at full price on every call. 11,000 sits just past the second
block; 12,400 sits 1,400 tokens deeper into it and gains nothing for them. The app now
rounds Live 1's window up to the next such point, so both forms run at 13,062 down to
11,062.

**A larger fixed prompt does not help.** Keeping two blocks across a trim needs a
fixed part of about 9,300 tokens, and the history then only fits in the third block's
range: the uncached tail is the same size and every call carries 4,096 more tokens.
The cost model puts that at $0.62 on the W-7 against $0.61 today. The W-7 therefore
stops near -43% on trim settings alone; what is left is how many calls a turn takes
and how long the model speaks. Details:
[`live1_cache_findings.md`](../scripts/spikes/live1_cache_findings.md).

## Design

**Settings.** Give Live 1 a larger window, so a trim can never remove the current
question's guidance, and place that window just past a 4,096-token cache block.
Accuracy decides first, then cost. The secretary trial below would move its
reference text into the prompt. That text is 30,000 to 36,000 tokens, which would add
about $0.13 to a W-7 and $0.29 to an I-90 even when fully cached, and it does not fit
the free tier's 65,000 tokens a minute, so it cannot be measured for free. The
recommendation recorded on `polyglot-pdf-b89i7` is to keep the secretary; the decision
is the maintainer's.

**Two providers, chosen per session, for the Live model only.** `VERTEXAI` today
switches the voice model, the text models and the editor together. The voice model
gets its own setting:

- Live firms, and any firm whose kind cannot be confirmed, always use Vertex
  `gemini-3.8-live`. `firm_kind()` already answers "live" when unsure.
- Demo (mock) firms use AI Studio `gemini-live-1`, only where the deploy channel
  turns it on.
- The rule "AI Studio never runs on a deployed service" narrows to "never for a live
  firm, never for anything but the Live model, and off unless the channel opts in".
  It stays fail-closed, and tests pin each part.

**Automatic fallback.** If Live 1 refuses the connection or drops on quota, the
session continues on Vertex 3.8. The browser already holds every field, so a
reconnect loses nothing. A short cooldown keeps the next sessions on Vertex until
Live 1 recovers. One setting turns Live 1 off completely. This is what makes the
demo dependable on a free key (65,000 tokens a minute, 20 requests a day).

**Demo data.** Free-tier content may be read by people at Google and used to improve
its products, so the app's normal privacy wording is not true for a Live 1 session.
Demo sessions show a short "demo -- please use made-up details" notice.

## Helper systems: decisions to make

All helpers together cost under $0.02 per form, so removing one is about
simplicity and speed, not money. Each is removed only if accuracy holds.

| System | Plan |
|---|---|
| End-of-form check on `gemini-2.5-pro` | Remove the separate pro model; its model is past retirement. Run the cheap checker over the whole form instead (existing bead `polyglot-pdf-r3ham.18`). |
| Secretary (looks up official instructions) | Trial: put the reference text in the cached prompt and drop the tool. |
| Spell-back clip (app spells the stored value aloud) | Trial last, strictest bar. It failed on 3.8 (2 of 15 read-backs wrong), and it lets the user hear a wrongly stored letter. |
| Cheap per-section checker | Keep: costs almost nothing and scored 1.000 on its test set. |
| Stored-value echo, confirmations, safety notices | Keep: part of the confirmation record or user safety. |
| History trimming | Keep and retune. Live sessions without it stop at 15 minutes. |

## Exit rubric

| # | Criterion | Verify |
|---|---|---|
| 1 | Computed Live cost averages <= $0.53 per W-7 (3 or more complete runs) and <= $1.77 per I-90 (2 or more), on the settings that ship. Baselines: $1.055 and $3.546. | `voice_usd_cached` in the committed run summaries |
| 2 | On those same runs, W-7 scores 22/22 every time and I-90 averages at least 55.3 of 57 (the 3.8 baseline), with the same persona and form version. | `correct_vs_factsheet` and `kit_sha256` in the summaries |
| 3 | A demo-firm session on the deployed demo runs on Live 1. With Live 1 forced to fail mid-form it continues on Vertex with every field intact. A live-firm session uses Vertex from the start. | test drive on staging, then the demo; model id in the session logs |
| 4 | Every helper marked as a trial above is either removed or kept with run evidence, and the pro model is gone. | findings doc + code |
| 5 | No test run in this sprint was billed by Google. | `free_only: true` in each run's `.meta.json` |

## Bead tree

| Child | Writes (surfaces) | Inherits | Order |
|---|---|---|---|
| A `polyglot-pdf-zxzuv` test tool: Live 1, free-only guard, cached cost | `scripts/spikes/measure_form_session_costs.py` + test | 1, 5 | first |
| B `polyglot-pdf-1ouif` tune trimming and prompt size to the cache blocks | `backend/config.py`, compression code in `backend/adapters/live_ai_gemini.py`, findings doc | 1, 2 | after A |
| B2 `polyglot-pdf-9wlwp` round Live 1's window up to its next cache block (split out of B: the I-90 half of the cost goal) | `backend/config.py`, compression code in `backend/adapters/live_ai_gemini.py`, findings doc | 1, 2 | after D and E |
| C `polyglot-pdf-qipq2` count cached tokens in the app's own cost meter and spend cap | usage code in `backend/adapters/live_ai_gemini.py`, price table | 1 | after B |
| D `polyglot-pdf-7wxkb` per-session provider choice, narrowed guard, demo notice | `backend/config.py`, `backend/dependencies.py`, `backend/routes/websocket_routes.py`, `deploy/channels/`, docs | 3 | next; does not wait for B or C |
| E `polyglot-pdf-vswq2` automatic fallback to Vertex, with cooldown | Live adapter connect path, `websocket_routes.py` | 3 | after D |
| F `polyglot-pdf-b89i7` trial: secretary, then spell-back | instructions + tool declarations | 2, 4 | after B |
| G `polyglot-pdf-g733i` staging, then demo, with a fallback drill | none (deploys) | 3 | after E; each deploy needs the maintainer's yes |
| H `polyglot-pdf-xgqju` free Gemini replacement for the Haiku simulated user | `scripts/spikes/sim_user/actor.py` | 2, 5 | any time; scored against recorded Haiku choices |

The demo path (D, E, G) goes first and does not wait for tuning or simplification.
B's free-tier measuring can run alongside it; its code change shares files with D and
E, so it lands after them or between them. H can run any time.

## Out of scope

- Moving live clients to Live 1. That waits for Vertex to offer it, then changes one
  setting.
- The PDF extractor and translation models (`r3ham.19`, `r3ham.20`).
- Live 1 thinking modes, and changing instructions mid-session (it breaks the cache).
