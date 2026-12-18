# gemini-live-1: caching, cost and accuracy on the free tier (bd polyglot-pdf-zxzuv)

**Date:** 2026-12-17 (UTC). **Model:** `gemini-live-1` on AI Studio, SDK 2.8.0.
**Spend:** $0 to Google. Every run used `--free-only`, which takes the key of a
project with no billing account. Costs below are computed from reported token counts
at the published rates.

**Prior work:** none answers this. Every earlier Live run (2.5, 3.8) reported the
cached-token field as absent, and `gemini-live-1` was released on 2026-12-16.

## 1. How the cache behaves

`live1_cache_probe.py`, output in `data/live1/cache_probe_20261217.txt`.

- **Cached tokens come in blocks: 4096k - 982.** Every value in the probe was 3,114,
  7,210 or 11,306. In the form runs one usage event adds up every model call in a user
  turn, so its cached value is a sum of those (within 2 tokens), and its prompt value
  can be two or three times the trim trigger without the context having passed it.
- **A block is usable once an earlier request with the same prefix was about 1,066
  tokens longer than 4096k.** In the probe, 5,415 tokens earned the first block and
  4,296 did not; 9,892 earned the second and 8,440 did not. The form runs narrow it:
  the second block first appears when the previous call was between about 9,250 and
  9,350 tokens, and the third never appeared up to 12,852 (section 5).
- **Blocks carried over between sessions** minutes apart (first turn of `history`).
- After a history trim only the fixed part (instructions + tools, about 5,415 tokens)
  still matches, so one block is the usual minimum on today's prompt.
- **A hit is never guaranteed.** Four events partway through the form runs had no
  cached tokens at all, three of them right after a reconnect.

## 2. Today's trimming breaks Live 1

All W-7 runs use the Haiku simulated user, persona `w7_ana_nospell_v1` and the same
form version (`5f255774...`) as the 3.8 baseline. Temperature 0.4, spell-back clip on.

| Run | Trim settings | Correct | User turns | Uncached | Cached |
|---|---|---|---|---|---|
| 3.8 baseline, n=3 | 9,503 to 8,003 (derived) | 22, 22, 22 | 49, 48, 49 | $1.06 mean | none |
| Live 1 `T021806Z` | 9,661 to 8,161 (derived) | 21 of 22 | 75 | $1.23 | $0.85 |
| Live 1 `T025211Z` | 13,000 to 11,000 | 22 of 22 | 50 | $1.24 | **$0.62** |
| Live 1 `T044051Z` | 13,000 to 11,000 | 22 of 22 | 47 | $1.25 | **$0.60** |
| Live 1 `T110436Z` | 13,062 to 11,062 (derived, the app's default) | 22 of 22 | 49 | $1.15 | **$0.58** |

- In the first run the context fell to 5,925 tokens at question 2, the size of the
  bare instructions. The current question's guidance was gone. The model re-asked
  question 1, then asked which form it was filling for about 20 turns, until a
  reconnect restored the guidance. An 8-turn pilot on the same settings also lost its
  place at question 2.
- Ordinary trims landed near 6,800 tokens when 8,161 was asked for, and fired near
  8,300 rather than 9,661. That is consistent with Live 1 counting about 1,400 tokens
  the usage report does not show. This offset is inferred, not documented.
- With the larger window the loop did not occur and cost fell, in both runs.
- The one miss is ordering: it stored "Springfield, OR 97477, United States" where the
  strict scorer wants the ZIP last. No wrong fact was stored in any run.

## 3. Cost against the 50% goal

The W-7 averages $0.60 over three runs, -43% (goal: $0.53 or less). `live1_block_model.py` projects
$0.61 for those settings. An earlier version projected $0.52 for a fixed part of about
8,750 tokens; that assumed the second block was earned 500 tokens past the boundary.
The runs show about 1,066, and with that the larger fixed part projects $0.62
(section 5).

The I-90, same persona and form version (`9a296685...`) as the 3.8 baseline:

| Run | Trim settings | Correct | User turns | Uncached | Cached |
|---|---|---|---|---|---|
| 3.8 baseline, n=3 | 10,876 to 9,376 (derived) | 55, 57, 54 of 57 | 131, 124, 145 | $3.55 mean | none |
| Live 1 `T032317Z` | 14,400 to 12,400 | **57 of 57** | 125 | $3.69 | $1.88 (-47%) |
| Live 1 `T080538Z` | 13,000 to 11,000 | **57 of 57** | 118 | $3.13 | **$1.47 (-59%)** |
| Live 1 `T091741Z` | 13,000 to 11,000 | **57 of 57** | 122 | $3.23 | **$1.52 (-57%)** |

The I-90 goal is $1.77 or less. The first run missed it by $0.11 with a window 1,400
tokens larger than the W-7's. On the W-7's own settings the I-90 meets it twice,
averaging $1.50 (-58%): 61% of input tokens were cached, against 56%, and each call
carried less context, so the uncached cost fell as well ($3.18 against $3.69).
Section 5 explains the difference. The block model had projected $1.65 for these
settings; it runs high on this form.

**The app's default.** The window is derived per form: fixed part, plus the form's
largest guidance block, plus headroom. With 3,500 of headroom that gave 13,062 to
11,062 on the W-7 and 14,435 to 12,435 on the I-90, the expensive place. The default
is now 2,000 of headroom, rounded up to the next point 2,870 tokens past a cache block
(`snap_window_to_live_1_cache_block`, bd polyglot-pdf-9wlwp). Both forms derive
13,062 to 11,062. A form whose largest guidance block is over 3,152 tokens moves to
the next block, 17,158 to 15,158.

## 4. Connection behaviour

- **120 seconds with no activity closes the session** (code 1008). Seen after each
  finished form; it would also hit a person who goes to find their passport.
- The I-90 session ran 57 minutes before a GoAway warned of the close, matching
  Google's stated limit of about 60. 3.8 drops a session about every 10 minutes.
- Two of the three complete W-7 runs had one unexplained mid-form close, after 8.5 minutes (code
  1000) and 15 minutes (code 1011). The third W-7 and the
  I-90 had none. Our log does not keep Google's reason text. The
  1011 came near the free tier's 65,000-tokens-a-minute cap, but nothing confirms that
  as the cause. Reconnecting took about 0.8 s and lost no answers.
- **The daily cap is not counted per turn.** The free tier allows 20 requests a day,
  and one evening's runs reached 305 user turns without a refusal. It is probably
  counted per session.

## 5. Why the short form stops near -43%

Worked out from the usage already recorded in the four long runs. No new calls.

- **The newest 2,048 to 6,144 tokens of every call are never cached.** A call caches
  `4096k - 982` tokens, where k is the number of whole blocks the previous call passed
  by about 1,066 tokens. The two offsets are consistent with 982 unreported tokens in
  front of the prompt and a block becoming usable half a block (2,048 tokens) after it
  is passed. Both offsets are inferred from the counts, not documented.
- **13,000 to 11,000 already sits in the cheapest place for the second block.** Per
  call, the W-7 runs ranged from about 9,300 just after a trim to about 11,650 just
  before one. The second block needs about 9,260. Trimming any deeper would drop some
  calls to one block.
- **The I-90 run sat in a worse place.** At 14,400 to 12,400 its calls ranged from
  about 10,900 to 12,850: never enough for a third block (about 13,350), so each call
  re-read 3,700 to 5,600 tokens at full price where the W-7 re-read 2,100 to 4,400.
  That is why 56% of its input was cached against 60% on the W-7. Re-run at 13,000 to
  11,000 it ranged from about 9,300 to 11,650, the same as the W-7, and 61% was cached.
- **A trim costs one block once.** The first call after a trim matches only the fixed
  part and caches one block instead of two. About one user turn in five starts this
  way on both forms.
- **A larger fixed prompt does not help.** Keeping two blocks across a trim needs a
  fixed part of about 9,300 tokens, and then the same history only fits in the third
  block's range. The uncached tail is the same size, the trim still loses one block,
  and every call carries 4,096 more cached tokens. `live1_block_model.py` puts that at
  $0.62 on the W-7 against $0.61 today.
- **What is left on the W-7** is the number of model calls (two per user turn) and how
  long the model speaks. Spoken output is $0.12 of the $0.60, and the model's own
  speech stays in the context as audio, which costs four times text. Neither is a
  trim setting.

## Limits

- One or two runs per setting. The 3.8 baseline is three.
- The two I-90 runs at 13,000 to 11,000 set those sizes by hand. The app's default
  derives 13,062 to 11,062, which is 62 tokens larger. The W-7 has one run on the
  derived default (`T110436Z`); the I-90 has none.
- `T110436Z` lost its connection once mid-form (close code 1011, a server error) and
  reconnected in under a second with every answer kept.
- English only, one persona per form, clean synthetic speech.
- Neither these runs nor the 3.8 baseline included the end-of-form pro check.
- Costs leave out the opening greeting on both models (about 1 cent). The first four
  runs had their cached cost recomputed from their recorded usage after the first version
  took the greeting discount off a total that excludes it. The I-90 moved by $0.002.
  In all four, the cost rows cover every input token reported after the greeting.
