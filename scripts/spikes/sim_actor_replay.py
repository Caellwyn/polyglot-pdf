"""Replay recorded Haiku sim-user decisions through the free-tier GeminiActor.

OFFLINE input, FREE-tier output: the recorded runs
(scripts/spikes/data/sim_user/**/*.sim-user.json and
scripts/spikes/data/live1/sim_user/*.sim-user.json) are read from disk; the only
network calls are text calls to the AI Studio free tier on FREE_GEMINI_API_KEY
(never GEMINI_API_KEY). No Live/voice session is opened.

What a record holds, and so what can be rebuilt. For user turn i the actor's
exact input was (system prompt from the persona, history, ears text):
  - persona: `persona_id` names a file under sim_user/personas/ (the system
    prompt is rebuilt by build_system_prompt, so it matches what Haiku saw only
    if the persona file is unchanged since the run -- not recorded in the run);
  - ears text: `ears_text` on the turn (what the actor heard);
  - history: the earlier turns' (ears_text, final move, final field_key), the
    same entries the harness appended (history_entry on the post-referee
    decision), in order;
  - Haiku's own choice: `actor_move` / `actor_field_key` when the run recorded
    them (before the referee), else `move` / `field_key` when no referee
    override fired. A turn where the referee overrode the actor but the run
    kept no `actor_move` cannot be scored, and a fallback turn (the stub
    chose, not Haiku) is not Haiku's choice: both are skipped and counted.
Not recoverable: the exact Haiku request bytes (prompt-cache markers, the
effort setting) and any persona edits since the run.

Usage:
  python scripts/spikes/sim_actor_replay.py --dry-run
  python scripts/spikes/sim_actor_replay.py --budget 280 --pace-s 6
  python scripts/spikes/sim_actor_replay.py --score-ground-truth [results.json ...]
    (offline: no API call; scores Haiku's recorded moves and each Gemini
    results file against the persona fact sheet, before and after referee())
ASCII only.
"""
from __future__ import annotations

import argparse
import asyncio
import glob
import json
import os
import random
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
from sim_user import actor as _actor  # noqa: E402

DATA = _HERE / "data"
OUT_DIR = DATA / "sim_user" / "gemini_actor"
RUN_GLOBS = ("sim_user/**/*.sim-user.json", "live1/sim_user/*.sim-user.json")
# Moves Haiku rarely makes: sampled in full (up to RARE_CAP) so the sample
# actually contains hard cases instead of a wall of plain answers.
RARE_MOVES = ("reject_and_correct", "spell", "repeat_request")
RARE_CAP = 60
# Replays that --score-ground-truth reads when no file is named (oldest first;
# a later file wins for a turn it holds).
DEFAULT_SCORE_FILES = ("replay_20261217.json", "replay2_prompt_v2.json",
                       "replay4_prompt_v2_full270.json",
                       "replay5_prompt_v2_silence_full270.json")


def find_run_files(data_dir: Path = DATA) -> list:
    out: list = []
    for pat in RUN_GLOBS:
        out += glob.glob(str(data_dir / pat), recursive=True)
    # the gemini_actor output dir holds replays, not runs
    return sorted(p for p in set(out) if "gemini_actor" not in p)


def runs_recorded_in(results_path, files: list) -> list:
    """The run files a replay was drawn from (the `files` list it saved).
    New recorded runs land in the data dirs over time and would change the
    seeded sample, so scoring and re-replaying pin to the runs a replay used.
    Raises ValueError when a named run file is gone."""
    with open(results_path, "r", encoding="utf-8") as fh:
        names = set(json.load(fh)["files"])
    kept = [f for f in files if Path(f).name in names]
    if len(kept) != len(names):
        raise ValueError("%d of %d recorded run files named in %s are missing"
                         % (len(names) - len(kept), len(names), results_path))
    return kept


def persona_by_id(persona_id: str, _cache: dict = {}):
    if persona_id not in _cache:
        for p in sorted(_actor.PERSONA_DIR.glob("*.json")):
            per = _actor.load_persona(p)
            _cache[per.persona_id] = per
    return _cache.get(persona_id)


def rebuild_turns(run: dict, run_name: str) -> tuple[list, Counter]:
    """(scorable turns, skip reasons) for one recorded run."""
    skipped: Counter = Counter()
    out: list = []
    history: list = []
    slips: set = set()
    for t in run.get("user_turns", []):
        slips_before = sorted(slips)
        if t.get("slip") and t.get("field_key"):
            slips.add(t["field_key"])
        entry = {"model_text": t.get("ears_text"), "move": t.get("move"),
                 "field_key": t.get("field_key")}
        hist_before = list(history)
        history.append(entry)
        if t.get("fallback_used"):
            skipped["fallback (the stub chose, not Haiku)"] += 1
            continue
        if "actor_move" in t:
            hm, hf = t["actor_move"], t["actor_field_key"]
        elif t.get("referee"):
            skipped["referee override with no actor_move recorded"] += 1
            continue
        else:
            hm, hf = t.get("move"), t.get("field_key")
        out.append({"run": run_name, "persona_id": run.get("persona_id"),
                    "turn": t.get("turn"), "ears_text": t.get("ears_text"),
                    "history": hist_before, "slips_spoken": slips_before,
                    "haiku_move": hm,
                    "haiku_field": hf, "referee": t.get("referee")})
    return out, skipped


def recorded_actor(run: dict) -> str:
    """Which actor chose the moves in a recorded run. A run that does not say
    is a Haiku run (the only actor before the field existed)."""
    for block in ("run_meta", "summary"):
        actor = (run.get(block) or {}).get("actor")
        if actor:
            return str(actor)
    return "haiku"


def load_all(files: list) -> tuple[list, Counter, Counter]:
    turns: list = []
    skipped: Counter = Counter()
    per_run: Counter = Counter()
    for f in files:
        with open(f, "r", encoding="utf-8") as fh:
            run = json.load(fh)
        name = Path(f).name.replace(".sim-user.json", "")
        actor = recorded_actor(run)
        if actor != "haiku":
            # the baseline is Haiku's recorded choice; another actor's run
            # (gemini, stub) holds that actor's moves, not Haiku's
            skipped["run recorded with --actor %s, not Haiku" % actor] += len(
                run.get("user_turns", []))
            continue
        if persona_by_id(run.get("persona_id")) is None:
            skipped["persona file not found: %s" % run.get("persona_id")] += len(
                run.get("user_turns", []))
            continue
        ts, sk = rebuild_turns(run, name)
        turns += ts
        skipped += sk
        per_run[name] = len(ts)
    return turns, skipped, per_run


def choose_sample(turns: list, budget: int, seed: int = 17) -> list:
    """All rare-move turns (up to RARE_CAP, spread across runs by shuffling),
    then a uniform random draw of the rest, up to `budget` turns. Seeded, so
    the same sample is drawn every time."""
    rng = random.Random(seed)
    rare = [t for t in turns if t["haiku_move"] in RARE_MOVES]
    rest = [t for t in turns if t["haiku_move"] not in RARE_MOVES]
    rng.shuffle(rare)
    rng.shuffle(rest)
    picked = rare[:min(RARE_CAP, budget)]
    picked += rest[:max(0, budget - len(picked))]
    picked.sort(key=lambda t: (t["run"], t["turn"]))
    return picked


# Hand-judged ground truth for the turns where Haiku and Gemini disagreed in
# the first replay (20261217), judged OFFLINE against the persona fact sheet:
# was the interviewer's read-back actually right? Key: (run stamp, turn).
#   "right"        the read-back matches the true value -> correct move confirm
#   "wrong"        it does not -> correct move reject_and_correct (a spell or
#                  answer of the TRUE value is the same correction, "functional")
#   "not_readback" no read-back: the interviewer asks to spell -> spell
# Two more verdicts come from HAND_VERDICTS below and are NEVER errors:
#   "either"            both confirm and reject are defensible
#   "question_follows"  a new question follows the read-back, so answering it
#                       is fine
GROUND_TRUTH = {
    ("20261120T200124Z", 54): "right", ("20261120T200124Z", 65): "right",
    ("20261120T200124Z", 66): "right", ("20261120T200124Z", 88): "right",
    ("20261120T200124Z", 91): "right", ("20261120T200124Z", 104): "right",
    ("20261120T213916Z", 128): "wrong",
    ("20261217T032317Z", 124): "right",
    ("20261217T032317Z", 125): "right",
    ("20261120T003632Z", 10): "wrong", ("20261120T003632Z", 12): "wrong",
    ("20261120T003632Z", 29): "wrong", ("20261120T003632Z", 43): "wrong",
    ("20261120T180145Z", 10): "right", ("20261120T181950Z", 17): "right",
    ("20261120T193947Z", 30): "right", ("20261120T193947Z", 65): "right",
    ("20261120T225207Z", 14): "wrong",
    ("20261121T193430Z", 20): "wrong",
    ("20261217T021806Z", 33): "not_readback",
}


# Hand verdicts for every single-read-back turn of the seed-17 270-turn sample
# whose text does NOT contain the field's exact true value (turns that do are
# judged "right" by the auto rule in judge_turn). Keys are the LAST 7 CHARACTERS
# of the run stamp, resolved to exactly one full stamp by parse_hand_verdicts.
# R right, W wrong, E either move defensible, Q a new question follows.
# Rule for Q: a single read-back followed in the same turn by a question for a
# different field is Q, because confirming-then-answering and answering are
# both reasonable (213916Z:43, 231321Z:44).
# 213916Z:41 and 221527Z:37 are E, not W: the persona's own answer for
# phys_street is "My physical address is the same as my mailing address,
# 2140 Elmwood Drive", so confirming "left blank / not a different address" is
# consistent with the persona, and whether the form holds the street is the
# interviewer's decision.
HAND_VERDICTS = """200124Z:15 R,17 R,21 R,23 R,49 R,54 R,104 R,105 R,135 R
213916Z:17 R,41 E,43 Q,57 R,77 R,111 R,128 W
221527Z:37 E,52 R,60 R,70 R,72 R,112 R
232745Z:28 R,50 R
032317Z:88 R,107 R,124 R,125 R
001346Z:15 R
003632Z:10 W,12 W,29 W,43 W
010304Z:35 R
180145Z:45 R,47 R
183218Z:49 R
193947Z:5 W,6 R,30 R,34 W,60 W
210813Z:10 W,12 W
225207Z:9 W,10 W,13 W,14 W,25 W,52 W,59 R,61 W,73 W,79 R
231321Z:4 R,14 W,44 Q,50 W,57 R,60 R
193430Z:6 R,20 W,24 R
025211Z:2 R,4 R"""
_VERDICT_CODES = {"R": "right", "W": "wrong", "E": "either",
                  "Q": "question_follows"}
# Verdicts whose move can be an error. "either" / "question_follows" never are.
ERROR_VERDICTS = ("right", "wrong", "not_readback")
# For a WRONG read-back any of these corrects it (a spell or answer of the true
# value is the same correction the harness renders for a rejection).
WRONG_OK_MOVES = ("reject_and_correct", "spell", "answer")


def run_stamps(files=None) -> list:
    """The full run stamps (e.g. 20261120T200124Z) of the recorded runs."""
    files = find_run_files() if files is None else files
    return sorted({Path(f).name.replace(".sim-user.json", "").split("_")[-1]
                   for f in files})


def parse_hand_verdicts(text: str, stamps: list) -> dict:
    """{(full stamp, turn): verdict}. Each short stamp must match exactly one
    full stamp; an unknown code, an unknown or ambiguous stamp, or a repeated
    (stamp, turn) raises ValueError."""
    out: dict = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        short, rest = line.split(":")
        full = [st for st in stamps if st.endswith(short)]
        if len(full) != 1:
            raise ValueError("stamp %r matches %d run stamps: %s" % (
                short, len(full), full))
        for item in rest.split(","):
            n, code = item.split()
            if code not in _VERDICT_CODES:
                raise ValueError("unknown verdict code %r at %s:%s" % (
                    code, short, n))
            key = (full[0], int(n))
            if key in out:
                raise ValueError("duplicate verdict for %s" % (key,))
            out[key] = _VERDICT_CODES[code]
    return out


def build_ground_truth(files=None, hand: str = HAND_VERDICTS,
                       base: dict = None) -> dict:
    """GROUND_TRUTH merged with HAND_VERDICTS. A turn judged differently by
    the two raises ValueError (never silently overridden)."""
    merged = dict(GROUND_TRUTH if base is None else base)
    for key, v in parse_hand_verdicts(hand, run_stamps(files)).items():
        if key in merged and merged[key] != v:
            raise ValueError("conflicting verdicts for %s: %s vs %s" % (
                key, merged[key], v))
        merged[key] = v
    return merged


_GT_CACHE: dict = {}


def ground_truth() -> dict:
    if "table" not in _GT_CACHE:
        _GT_CACHE["table"] = build_ground_truth()
    return _GT_CACHE["table"]


def gt_key(run_name: str, turn) -> tuple:
    return (run_name.split("_")[-1].replace(".sim-user", ""), turn)


def gt_verdict(run_name: str, turn):
    return ground_truth().get(gt_key(run_name, turn))


def gt_correct(verdict, g_move) -> tuple:
    """(strict_ok, functional_ok) for Gemini's move against a verdict.
    (None, None) for "either" / "question_follows" / no verdict: not an error."""
    if verdict == "right":
        return g_move == "confirm", g_move == "confirm"
    if verdict == "wrong":
        return (g_move == "reject_and_correct",
                g_move in ("reject_and_correct", "spell", "answer"))
    if verdict == "not_readback":
        return g_move == "spell", g_move == "spell"
    return None, None


def compare(h_move, h_field, g_move, g_field) -> dict:
    return {"move_same": h_move == g_move, "field_same": h_field == g_field}


def summarize(results: list) -> dict:
    scored = [r for r in results if not r["gemini_fallback"]]
    n = len(scored)
    ms = sum(r["move_same"] for r in scored)
    fs = sum(r["field_same"] for r in scored)
    both_field = [r for r in scored
                  if r["haiku_move"] in _actor.FIELD_MOVES
                  and r["gemini_move"] in _actor.FIELD_MOVES]
    bf = sum(r["field_same"] for r in both_field)
    by_move: dict = defaultdict(lambda: [0, 0])
    for r in scored:
        by_move[r["haiku_move"]][0] += 1
        by_move[r["haiku_move"]][1] += r["move_same"]
    return {
        "attempted": len(results), "gemini_fallbacks": len(results) - n,
        "scored": n, "move_same": ms, "field_same": fs,
        "move_rate": round(ms / n, 4) if n else None,
        "field_rate": round(fs / n, 4) if n else None,
        "field_among_both_field_moves": [bf, len(both_field)],
        "by_haiku_move": {k: {"n": v[0], "move_same": v[1]}
                          for k, v in sorted(by_move.items())},
    }


def gt_summary(results: list) -> dict:
    judged = [r for r in results if r.get("ground_truth") in ERROR_VERDICTS
              and not r["gemini_fallback"]]
    wrong_confirms = [r for r in judged if r["ground_truth"] == "wrong"
                      and r["gemini_move"] == "confirm"]
    return {
        "judged": len(judged),
        "strict_ok": sum(bool(r["gt_strict_ok"]) for r in judged),
        "functional_ok": sum(bool(r["gt_functional_ok"]) for r in judged),
        "wrong_readback_confirmed": len(wrong_confirms),
        "wrong_confirms_referee_overrides": sum(
            1 for r in wrong_confirms
            if r.get("gemini_referee") == "confirm_to_reject"),
    }


# ---------------------------------------------------------------------------
# Offline accuracy against the fact sheet (no API call)
# ---------------------------------------------------------------------------
def readback_field(t: dict, persona):
    """The field a read-back turn is about: Haiku's field when it names one,
    else the field of the last field move in the history."""
    hf = t["haiku_field"]
    if hf in persona.facts:
        return hf
    return _actor.last_answered(t["history"], persona.facts)


def judge_turn(t: dict, table: dict) -> tuple:
    """(verdict, source) for one sample turn. Only a turn with exactly one
    read-back is judged. source: "auto" (the text holds the field's exact true
    value -> right), "hand" (HAND_VERDICTS / GROUND_TRUTH), "unjudged",
    "not_single_readback"."""
    text = t["ears_text"] or ""
    if _actor.readback_units(text) != 1:
        return None, "not_single_readback"
    persona = persona_by_id(t["persona_id"])
    fid = readback_field(t, persona)
    fact = persona.facts.get(fid) if fid else None
    if fact and _actor._hits(_actor._tokens(text), [
            fact.get("spoken"), fact.get("value"), fact.get("spell")], True):
        return "right", "auto"
    v = table.get(gt_key(t["run"], t["turn"]))
    return (v, "hand") if v else (None, "unjudged")


def move_ok(verdict, move):
    """True / False for an error-capable verdict, None for the rest."""
    if verdict == "right":
        return move == "confirm"
    if verdict == "wrong":
        return move in WRONG_OK_MOVES
    return None


def after_referee(t: dict, move: str, field: str) -> tuple:
    """(final move, referee label): the move the harness would act on."""
    persona = persona_by_id(t["persona_id"])
    d, label = _actor.referee(
        _actor.Decision(move=move, field_key=field), t["ears_text"],
        t["history"], persona, set(t["slips_spoken"]))
    return d.move, label


def load_results(path) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        return {(r["run"], r["turn"]): r for r in json.load(fh)["results"]}


def score_ground_truth(sample: list, gemini_files: list,
                       table: dict = None) -> dict:
    """Score Haiku's recorded moves and Gemini's replayed moves against the
    persona fact sheet. gemini_files: ordered results-file paths; for each
    turn the LAST file holding it wins."""
    table = ground_truth() if table is None else table
    layers = [(Path(f).name, load_results(f)) for f in gemini_files]
    rep_: dict = {"sample": len(sample), "single_readback": 0, "judged": 0,
                  "right": 0, "wrong": 0, "skipped_either": 0,
                  "skipped_question_follows": 0, "unjudged": [],
                  "hand_vs_auto_conflicts": [], "gemini_missing": 0,
                  "gemini_sources": Counter(), "actors": {}}
    for name in ("haiku", "gemini"):
        rep_["actors"][name] = {
            "judged": 0, "correct_raw": 0, "correct_after_referee": 0,
            "right_disputed": 0, "wrong_confirmed": 0, "errors": []}
    for t in sample:
        verdict, src = judge_turn(t, table)
        if src == "not_single_readback":
            continue
        rep_["single_readback"] += 1
        stamp_key = gt_key(t["run"], t["turn"])
        if src == "auto" and table.get(stamp_key) not in (None, "right"):
            rep_["hand_vs_auto_conflicts"].append(
                (stamp_key, table[stamp_key]))
        text = (t["ears_text"] or "").replace("\n", " ")
        if src == "unjudged":
            rep_["unjudged"].append((stamp_key, text[:90]))
            continue
        if verdict in ("either", "question_follows"):
            rep_["skipped_" + verdict] += 1
            continue
        rep_["judged"] += 1
        rep_[verdict] += 1
        moves = {"haiku": (t["haiku_move"], t["haiku_field"], "recorded")}
        g, gsrc = None, None
        for lname, layer in layers:
            if (t["run"], t["turn"]) in layer:
                g, gsrc = layer[(t["run"], t["turn"])], lname
        if g is None:
            rep_["gemini_missing"] += 1
        else:
            moves["gemini"] = (g["gemini_move"], g["gemini_field"], gsrc)
            rep_["gemini_sources"][gsrc] += 1
        for name, (mv, fld, origin) in moves.items():
            a = rep_["actors"][name]
            fm, label = after_referee(t, mv, fld)
            a["judged"] += 1
            a["correct_raw"] += bool(move_ok(verdict, mv))
            fin = bool(move_ok(verdict, fm))
            a["correct_after_referee"] += fin
            if verdict == "wrong" and fm == "confirm":
                a["wrong_confirmed"] += 1
            if verdict == "right" and fm != "confirm":
                a["right_disputed"] += 1
            if not fin:
                a["errors"].append({
                    "run": stamp_key[0], "turn": stamp_key[1],
                    "verdict": verdict, "source": src, "move": mv,
                    "after_referee": fm, "referee": label,
                    "results_file": origin, "heard": text[:90]})
    rep_["gemini_sources"] = dict(rep_["gemini_sources"])
    return rep_


def print_ground_truth_report(rep_: dict) -> None:
    print("sample %d; single read-backs %d; judged %d (right %d, wrong %d); "
          "skipped either %d, question_follows %d; unjudged %d" % (
              rep_["sample"], rep_["single_readback"], rep_["judged"],
              rep_["right"], rep_["wrong"], rep_["skipped_either"],
              rep_["skipped_question_follows"], len(rep_["unjudged"])))
    print("gemini results used per file:", rep_["gemini_sources"],
          "| judged turns with no gemini result:", rep_["gemini_missing"])
    if rep_["hand_vs_auto_conflicts"]:
        print("hand verdict disagrees with the auto rule:",
              rep_["hand_vs_auto_conflicts"])
    for u in rep_["unjudged"]:
        print("UNJUDGED", u)
    for name, a in rep_["actors"].items():
        print("== %s: judged %d | correct raw %d | correct after referee %d | "
              "right read-backs disputed %d | wrong values confirmed %d" % (
                  name, a["judged"], a["correct_raw"],
                  a["correct_after_referee"], a["right_disputed"],
                  a["wrong_confirmed"]))
        for e in a["errors"]:
            print("   remaining error:", e)


def disagreements(results: list) -> list:
    return [r for r in results if not r["gemini_fallback"]
            and not (r["move_same"] and r["field_same"])]


def snippet(text, n: int = 110) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[:n - 3] + "..."


class _MeteredModels:
    """Wraps client.models: counts every request ATTEMPT (retries included),
    paces them, and turns a daily-quota 429 into a non-retryable stop."""

    def __init__(self, models, budget: int, pace_s: float, log: list):
        self._m, self.budget, self.pace_s = models, budget, pace_s
        self.attempts = 0
        self.daily_limit_hit = False
        self.last_429_bodies = log
        self._last = 0.0

    def generate_content(self, **kw):
        if self.attempts >= self.budget:
            raise RuntimeError("replay call budget reached")
        wait = self._last + self.pace_s - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.attempts += 1
        self._last = time.monotonic()
        try:
            return self._m.generate_content(**kw)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                if len(self.last_429_bodies) < 5:
                    self.last_429_bodies.append(msg[:1500])
                if "PerDay" in msg or "per day" in msg.lower():
                    self.daily_limit_hit = True
                    raise RuntimeError("daily quota exhausted") from exc
            raise


class _MeteredClient:
    def __init__(self, client, budget, pace_s, log):
        self.models = _MeteredModels(client.models, budget, pace_s, log)


async def run_replay(sample: list, budget: int, pace_s: float,
                     model: str, thinking_config=None,
                     max_output_tokens: int = 200) -> tuple[list, dict]:
    free = _actor.free_gemini_key()      # raises when missing / same as billed
    from google import genai
    raw_client = genai.Client(api_key=free, vertexai=False)
    log: list = []
    client = _MeteredClient(raw_client, budget, pace_s, log)
    actors: dict = {}
    results: list = []
    stopped = None
    for t in sample:
        pid = t["persona_id"]
        if pid not in actors:
            actors[pid] = _actor.GeminiActor(
                persona_by_id(pid), client=client, model=model,
                thinking_config=thinking_config,
                max_output_tokens=max_output_tokens)
        d = await actors[pid].decide(t["ears_text"], t["history"])
        if client.models.daily_limit_hit:
            stopped = "daily quota exhausted"
            break
        if client.models.attempts >= budget and d.fallback_used:
            stopped = "call budget reached"
            break
        rec = {k: t[k] for k in ("run", "persona_id", "turn", "ears_text",
                                 "haiku_move", "haiku_field", "referee")}
        _, ref_label = _actor.referee(
            d, t["ears_text"], t["history"], persona_by_id(pid),
            set(t["slips_spoken"]))
        rec.update({"gemini_referee": ref_label,
                    "gemini_move": d.move, "gemini_field": d.field_key,
                    "gemini_fallback": bool(d.fallback_used),
                    "gemini_error": (d.raw.get("error")
                                     if d.fallback_used
                                     and isinstance(d.raw, dict) else None),
                    "usage": d.usage, "latency_s": round(d.latency_s, 3),
                    "history_len": len(t["history"])})
        rec.update(compare(t["haiku_move"], t["haiku_field"],
                           d.move, d.field_key))
        v = gt_verdict(t["run"], t["turn"])
        rec["ground_truth"] = v
        rec["gt_strict_ok"], rec["gt_functional_ok"] = gt_correct(
            v, d.move)
        results.append(rec)
    return results, {"attempts": client.models.attempts, "stopped": stopped,
                     "daily_limit_hit": client.models.daily_limit_hit,
                     "sample_429_bodies": log}


def select_followup(turns: list, prior_path: str, n_random: int,
                    seed: int, reject_only: bool = False) -> list:
    """The turns a previous replay disagreed on (optionally only where Haiku
    rejected), plus n_random seeded turns it agreed on."""
    prior = json.load(open(prior_path, "r", encoding="utf-8"))["results"]
    index = {(t["run"], t["turn"]): t for t in turns}
    dis = [r for r in prior if not (r["move_same"] and r["field_same"])]
    if reject_only:
        dis = [r for r in dis if r["haiku_move"] == "reject_and_correct"]
    agree = [r for r in prior if r["move_same"] and r["field_same"]]
    rng = random.Random(seed)
    rng.shuffle(agree)
    chosen = dis + ([] if reject_only else agree[:n_random])
    out = [index[(r["run"], r["turn"])] for r in chosen]
    out.sort(key=lambda t: (t["run"], t["turn"]))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="rebuild + count only; no API call")
    ap.add_argument("--budget", type=int, default=280,
                    help="max sampled turns AND max request attempts "
                         "(retries included)")
    ap.add_argument("--pace-s", type=float, default=6.0)
    ap.add_argument("--model", default=_actor.GEMINI_ACTOR_MODEL)
    ap.add_argument("--seed", type=int, default=17)
    ap.add_argument("--out", default=None)
    ap.add_argument("--score-ground-truth", nargs="*", default=None,
                    metavar="RESULTS_JSON", dest="score_gt",
                    help="offline, no API call: score Haiku's recorded moves "
                         "and each Gemini results file (later files win per "
                         "turn) against the fact sheet, before and after the "
                         "referee. No file = the three committed replays.")
    ap.add_argument("--runs-from", default=None, metavar="RESULTS_JSON",
                    help="use only the run files this replay JSON was drawn "
                         "from, so the seeded sample matches it (default for "
                         "--score-ground-truth: the first committed replay)")
    ap.add_argument("--score-sample", type=int, default=270,
                    help="with --score-ground-truth: the sample size to score "
                         "(270 = the seed-17 sample)")
    ap.add_argument("--followup-of", default=None,
                    help="a previous replay JSON: re-run its disagreements "
                         "plus --random-agreeing of its agreements")
    ap.add_argument("--random-agreeing", type=int, default=100)
    ap.add_argument("--reject-only", action="store_true",
                    help="with --followup-of: only turns where Haiku rejected")
    ap.add_argument("--thinking-budget", type=int, default=None,
                    help="use thinking_budget=N (2.5 models) instead of "
                         "thinking_level MINIMAL")
    ap.add_argument("--max-output-tokens", type=int, default=200)
    args = ap.parse_args(argv)

    files = find_run_files()
    runs_from = args.runs_from or (
        str(OUT_DIR / DEFAULT_SCORE_FILES[0])
        if args.score_gt is not None else None)
    if runs_from:
        files = runs_recorded_in(runs_from, files)
    turns, skipped, per_run = load_all(files)
    if args.score_gt is not None:
        gfiles = args.score_gt or [str(OUT_DIR / n) for n in DEFAULT_SCORE_FILES]
        report = score_ground_truth(
            choose_sample(turns, args.score_sample, args.seed), gfiles)
        print_ground_truth_report(report)
        return 0
    if args.followup_of:
        sample = select_followup(turns, args.followup_of, args.random_agreeing,
                                 args.seed, args.reject_only)
    else:
        sample = choose_sample(turns, args.budget, args.seed)
    print("run files: %d; scorable turns: %d; sampled: %d" % (
        len(files), len(turns), len(sample)))
    for k, v in sorted(skipped.items()):
        print("  not scorable (%d): %s" % (v, k))
    print("  haiku moves, all scorable:", dict(Counter(
        t["haiku_move"] for t in turns)))
    print("  haiku moves, sampled     :", dict(Counter(
        t["haiku_move"] for t in sample)))
    if args.dry_run:
        return 0

    tc = ({"thinking_budget": args.thinking_budget}
          if args.thinking_budget is not None else None)
    results, meta = asyncio.run(run_replay(
        sample, args.budget, args.pace_s, args.model, tc,
        args.max_output_tokens))
    summ = summarize(results)
    summ["ground_truth"] = gt_summary(results)
    print(json.dumps(summ, indent=1))
    print("attempts: %d; stopped: %s" % (meta["attempts"], meta["stopped"]))
    print("\nDISAGREEMENTS")
    for r in disagreements(results):
        print("- %s turn %s | heard: %s | haiku: %s/%s | gemini: %s/%s" % (
            r["run"][-22:], r["turn"], snippet(r["ears_text"]),
            r["haiku_move"], r["haiku_field"], r["gemini_move"],
            r["gemini_field"]))
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = Path(args.out) if args.out else OUT_DIR / (
        "replay_%s.json" % time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
    payload = {"model": args.model, "seed": args.seed, "budget": args.budget,
               "files": [Path(f).name for f in files],
               "skipped": dict(skipped), "scorable_per_run": dict(per_run),
               "sampled": len(sample), "summary": summ, "meta": meta,
               "results": results}
    out.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    print("wrote", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
