"""Projected Live 1 voice cost per form from the measured cache-block rule.

NOT a measurement: it replays the recorded 3.8 sim-user runs' turn counts and
context growth under the rule in live1_cache_findings.md (cached tokens are
4096k - 982, usable once an earlier request with the same prefix passed 4096k
by about 1,066 tokens). Two model calls per user turn. No API calls.

  python scripts/spikes/live1_block_model.py      (from the repo root)
"""
import csv
import glob
import json
import statistics as st

TEXT, AUDIO = 0.75e-6, 3.0e-6
TEXT_CACHED, AUDIO_CACHED = 0.0375e-6, 0.15e-6
DATA = "scripts/spikes/data/"
CALLS_PER_TURN = 2
FIXED_3P8 = 5489        # instructions + tools, first prompt of the 3.8 runs


def read_turns(path):
    with open(path, encoding="utf-8") as fh:
        return [{k: float(r[k] or 0) for k in ("text_in", "audio_in", "cost_usd")}
                for r in csv.DictReader(fh)]


def cached_tokens(prompt: float, margin: int = 1066) -> int:
    k = int((prompt - margin) // 4096)
    return 4096 * k - 982 if k > 0 else 0


def input_cost(turns, fixed, trigger, window, growth, cache=True) -> float:
    """Input USD for a run. trigger/window are the EFFECTIVE trim points."""
    text = audio = cost = 0.0
    matched = fixed             # longest earlier prompt sharing this prefix
    for _ in range(turns):
        text += growth[0]
        audio += growth[1]
        if fixed + text + audio > trigger:
            keep = max(window - fixed, 0) / (text + audio)
            text, audio, matched = text * keep, audio * keep, fixed
        prompt = fixed + text + audio
        for _ in range(CALLS_PER_TURN):
            share = min(cached_tokens(matched), prompt) / prompt if cache else 0
            cost += (fixed + text) * (TEXT - share * (TEXT - TEXT_CACHED))
            cost += audio * (AUDIO - share * (AUDIO - AUDIO_CACHED))
            matched = prompt
    return cost


def main() -> None:
    raw = [t for t in read_turns(
        DATA + "r3ham/smoke/costs_w7_3.8_dti_cont_der_happy_20261117T222823Z"
        ".turns.csv") if t["text_in"]]
    growth = [(raw[-1][k] - raw[5][k]) / (len(raw) - 6) / CALLS_PER_TURN
              for k in ("text_in", "audio_in")]
    # The 3 benchmark runs of each form (sim_user_findings.md). The first I-90
    # file hit the turn cap and the later W-7 files are another persona.
    for name, pattern, keep in (("W-7", "*w7*", slice(0, 3)),
                                ("I-90", "*i90*", slice(1, 4))):
        runs = []
        for path in sorted(glob.glob(
                DATA + f"sim_user/bench/{pattern}.turns.csv"))[keep]:
            t = read_turns(path)
            with open(path.replace(".turns.csv", ".meta.json"),
                      encoding="utf-8") as fh:
                meta = json.load(fh)
            total = sum(x["cost_usd"] for x in t)
            spent_in = sum(x["text_in"] * TEXT + x["audio_in"] * AUDIO for x in t)
            runs.append((len(t), total, total - spent_in,
                         meta["trigger"], meta["window"]))
        turns = round(st.mean(r[0] for r in runs))
        actual = st.mean(r[1] for r in runs)
        output = st.mean(r[2] for r in runs)
        # scale so the uncached replay reproduces the measured input cost
        scale = (actual - output) / input_cost(
            turns, FIXED_3P8, runs[0][3], runs[0][4], growth, cache=False)
        print(f"{name}: 3.8 measured ${actual:.2f}, {turns} turns")
        # (fixed part, effective trigger, effective window). 11500 -> 9500
        # reproduces the W-7 runs at the 13000 -> 11000 setting; 12850 -> 10900
        # is the range the I-90 run at 14400 -> 12400 showed, which measured
        # $1.88, so the I-90 lines run about 15% high (the first line projects
        # $1.65 where two runs measured $1.47 and $1.52). 9300 is the smallest
        # fixed part that keeps two blocks across a trim.
        for fixed, trig, win in ((5415, 11500, 9500), (5415, 12850, 10900),
                                 (9300, 15500, 14200)):
            c = input_cost(turns, fixed, trig, win, growth) * scale + output
            print(f"  fixed part {fixed}, trims {trig} -> {win}: "
                  f"${c:.2f} ({c / actual - 1:+.0%})")


if __name__ == "__main__":
    main()
