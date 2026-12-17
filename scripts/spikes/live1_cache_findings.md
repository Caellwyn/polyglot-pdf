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
- **A block is usable once an earlier request with the same prefix was somewhat longer
  than 4096k.** 5,415 tokens earned the first block; 4,296 did not. 9,892 earned the
  second; 8,440 did not.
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

The W-7 averages $0.61, -42% (goal: $0.53 or less). `live1_block_model.py` projected $0.61 for
those settings. It projects $0.52 if the fixed part grew to
about 8,750 tokens, which would keep a second block after each trim.

The I-90, same persona and form version (`9a296685...`) as the 3.8 baseline:

| Run | Trim settings | Correct | User turns | Uncached | Cached |
|---|---|---|---|---|---|
| 3.8 baseline, n=3 | 10,876 to 9,376 (derived) | 55, 57, 54 of 57 | 131, 124, 145 | $3.55 mean | none |
| Live 1 `T032317Z` | 14,400 to 12,400 | **57 of 57** | 125 | $3.69 | **$1.88 (-47%)** |

The I-90 goal is $1.77 or less, so it misses by $0.11. 56% of input tokens were
cached. The block model put the W-7's trim points at $1.68 on this form; this run used
a window 1,400 tokens larger.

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

## Limits

- One or two runs per setting. The 3.8 baseline is three.
- English only, one persona per form, clean synthetic speech.
- Neither these runs nor the 3.8 baseline included the end-of-form pro check.
- Costs leave out the opening greeting on both models (about 1 cent). The first four
  runs had their cached cost recomputed from their recorded usage after the first version
  took the greeting discount off a total that excludes it. The I-90 moved by $0.002.
  In all four, the cost rows cover every input token reported after the greeting.
