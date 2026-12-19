"""Offline tests for scripts/spikes/sim_actor_replay.py (no network)."""
import sys
from pathlib import Path

_SPIKES = str(Path(__file__).resolve().parents[3] / "scripts" / "spikes")
if _SPIKES not in sys.path:
    sys.path.insert(0, _SPIKES)

import sim_actor_replay as rp  # noqa: E402


def _turn(n, text, move, key, **extra):
    return {"turn": n, "ears_text": text, "move": move, "field_key": key,
            **extra}


RUN = {"persona_id": "p", "user_turns": [
    _turn(1, "q1", "answer", "a"),
    _turn(2, "readback", "confirm", "none", referee="reject_to_confirm",
          actor_move="reject_and_correct", actor_field_key="a"),
    _turn(3, "q2", "answer", "b", fallback_used=True),
    _turn(4, "rb2", "confirm", "none", referee="reject_to_confirm"),
    _turn(5, "q3", "answer", "c"),
]}


def test_rebuild_history_and_haiku_choice():
    turns, skipped = rp.rebuild_turns(RUN, "r")
    assert [t["turn"] for t in turns] == [1, 2, 5]
    t2 = turns[1]
    # Haiku's own choice (pre-referee), not the final rendered move
    assert (t2["haiku_move"], t2["haiku_field"]) == ("reject_and_correct", "a")
    # history holds the FINAL (post-referee) moves of every earlier turn
    assert t2["history"] == [{"model_text": "q1", "move": "answer",
                              "field_key": "a"}]
    assert [h["model_text"] for h in turns[2]["history"]] == [
        "q1", "readback", "q2", "rb2"]
    assert sum(skipped.values()) == 2
    assert any("fallback" in k for k in skipped)
    assert any("no actor_move" in k for k in skipped)


def test_sample_is_seeded_and_capped():
    turns = [{"run": "r", "turn": i, "haiku_move": "answer"}
             for i in range(50)]
    a = rp.choose_sample(turns, 10, seed=1)
    assert a == rp.choose_sample(turns, 10, seed=1)
    assert len(a) == 10


def test_summary_counts_and_disagreements():
    def r(hm, hf, gm, gf, fb=False):
        return {"haiku_move": hm, "haiku_field": hf, "gemini_move": gm,
                "gemini_field": gf, "gemini_fallback": fb,
                **rp.compare(hm, hf, gm, gf)}
    res = [r("answer", "a", "answer", "a"), r("answer", "a", "answer", "b"),
           r("confirm", "none", "answer", "a"), r("answer", "a", "x", "y", True)]
    s = rp.summarize(res)
    assert (s["scored"], s["move_same"], s["field_same"]) == (3, 2, 1)
    assert s["gemini_fallbacks"] == 1
    assert len(rp.disagreements(res)) == 2


def test_ground_truth_scoring_rules():
    assert rp.gt_correct("right", "confirm") == (True, True)
    assert rp.gt_correct("right", "reject_and_correct") == (False, False)
    # a wrong read-back: reject is strict-correct; a spell/answer of the true
    # value is only functionally correct; a confirm is never correct
    assert rp.gt_correct("wrong", "reject_and_correct") == (True, True)
    assert rp.gt_correct("wrong", "spell") == (False, True)
    assert rp.gt_correct("wrong", "confirm") == (False, False)
    assert rp.gt_correct("not_readback", "spell") == (True, True)
    assert rp.gt_correct(None, "confirm") == (None, None)


def test_gt_summary_counts_wrong_confirms_and_referee_overrides():
    def r(v, move, ref=None):
        s, f = rp.gt_correct(v, move)
        return {"ground_truth": v, "gemini_fallback": False,
                "gemini_move": move, "gemini_referee": ref,
                "gt_strict_ok": s, "gt_functional_ok": f}
    res = [r("wrong", "confirm"), r("wrong", "confirm", "confirm_to_reject"),
           r("right", "confirm"), r("wrong", "spell")]
    s = rp.gt_summary(res)
    assert s["judged"] == 4 and s["strict_ok"] == 1 and s["functional_ok"] == 2
    assert s["wrong_readback_confirmed"] == 2
    assert s["wrong_confirms_referee_overrides"] == 1


def test_ground_truth_table_matches_run_stamps():
    assert rp.gt_key("costs_w7_x_20261120T003632Z", 10) == (
        "20261120T003632Z", 10)
    assert rp.gt_verdict("costs_w7_x_20261120T003632Z", 10) == "wrong"
    assert rp.gt_verdict("costs_w7_x_20261120T003632Z", 9999) is None


def test_followup_selection_takes_disagreements_plus_seeded_agreements(
        tmp_path):
    import json as _json
    turns = [{"run": "r", "turn": i, "haiku_move": "answer"}
             for i in range(10)]
    res = [{"run": "r", "turn": i, "move_same": i >= 3, "field_same": True,
            "haiku_move": "reject_and_correct" if i == 0 else "answer"}
           for i in range(10)]
    p = tmp_path / "prior.json"
    p.write_text(_json.dumps({"results": res}), encoding="utf-8")
    sel = rp.select_followup(turns, str(p), 2, seed=1)
    ids = [t["turn"] for t in sel]
    assert {0, 1, 2} <= set(ids) and len(ids) == 5
    only = rp.select_followup(turns, str(p), 2, seed=1, reject_only=True)
    assert [t["turn"] for t in only] == [0]


# ---------------------------------------------------------------------------
# Accuracy against the fact sheet (offline scorer)
# ---------------------------------------------------------------------------
import json  # noqa: E402

import pytest  # noqa: E402

STAMP_A, STAMP_B = "20261120T111111Z", "20261121T222222Z"


@pytest.mark.parametrize("verdict,move,expected", [
    ("right", "confirm", True), ("right", "reject_and_correct", False),
    ("right", "spell", False), ("right", "answer", False),
    ("wrong", "confirm", False), ("wrong", "reject_and_correct", True),
    ("wrong", "spell", True), ("wrong", "answer", True),
    ("wrong", "repeat_request", False), ("wrong", "acknowledge", False),
    ("either", "confirm", None), ("either", "reject_and_correct", None),
    ("question_follows", "confirm", None), ("question_follows", "answer", None),
    ("question_follows", "reject_and_correct", None),
])
def test_move_ok_for_every_verdict_kind_and_move(verdict, move, expected):
    assert rp.move_ok(verdict, move) is expected


@pytest.mark.parametrize("verdict", ["either", "question_follows"])
@pytest.mark.parametrize("move", ["confirm", "reject_and_correct", "answer"])
def test_either_and_question_follows_never_count_as_errors(verdict, move):
    assert rp.gt_correct(verdict, move) == (None, None)
    res = [{"ground_truth": verdict, "gemini_fallback": False,
            "gemini_move": move, "gemini_referee": None,
            "gt_strict_ok": None, "gt_functional_ok": None}]
    s = rp.gt_summary(res)
    assert s["judged"] == 0 and s["wrong_readback_confirmed"] == 0


def test_parse_hand_verdicts_resolves_short_stamps():
    t = rp.parse_hand_verdicts("111111Z:1 R,2 W,3 E,4 Q\n222222Z:9 R",
                               [STAMP_A, STAMP_B])
    assert t == {(STAMP_A, 1): "right", (STAMP_A, 2): "wrong",
                 (STAMP_A, 3): "either", (STAMP_A, 4): "question_follows",
                 (STAMP_B, 9): "right"}


@pytest.mark.parametrize("text,stamps", [
    ("999999Z:1 R", [STAMP_A, STAMP_B]),                     # unknown stamp
    ("111111Z:1 R", [STAMP_A, "20261122T111111Z"]),          # ambiguous
    ("111111Z:1 R,1 W", [STAMP_A]),                          # duplicate turn
    ("111111Z:1 X", [STAMP_A]),                              # unknown code
])
def test_parse_hand_verdicts_fails_loudly(text, stamps):
    with pytest.raises(ValueError):
        rp.parse_hand_verdicts(text, stamps)


def test_build_ground_truth_refuses_a_silent_override():
    base = {(STAMP_A, 1): "wrong"}
    with pytest.raises(ValueError, match="conflicting"):
        rp.build_ground_truth(files=[f"x_{STAMP_A}.sim-user.json"],
                              hand="111111Z:1 R", base=base)
    ok = rp.build_ground_truth(files=[f"x_{STAMP_A}.sim-user.json"],
                               hand="111111Z:1 W", base=base)
    assert ok[(STAMP_A, 1)] == "wrong"


def test_shipped_hand_table_resolves_against_the_recorded_runs():
    table = rp.build_ground_truth()      # raises on ambiguity or conflict
    assert table[("20261120T213916Z", 41)] == "either"
    assert table[("20261120T221527Z", 37)] == "either"
    assert table[("20261120T213916Z", 43)] == "question_follows"
    assert len(table) >= 70


# -- scorer on synthetic turns (real persona, no files from the repo) ---------
PID = "w7_ana_nospell_v1"
OK_TEXT = "Your first name is Ana. Is that correct?"        # holds the true value
OTHER_TEXT = "Your first name is Anna. Is that correct?"    # does not


def _t(turn, text, move="confirm", field="none", stamp=STAMP_A):
    return {"run": "costs_x_" + stamp, "persona_id": PID, "turn": turn,
            "ears_text": text, "history": [{
                "model_text": "q", "move": "answer",
                "field_key": "name_1a_first"}],
            "slips_spoken": [], "haiku_move": move, "haiku_field": field}


def _results(path, rows):
    path.write_text(json.dumps({"results": [
        {"run": "costs_x_" + STAMP_A, "turn": n, "gemini_move": m,
         "gemini_field": f} for n, m, f in rows]}), encoding="utf-8")
    return str(path)


def test_scorer_auto_rule_hand_verdicts_and_skips(tmp_path):
    sample = [_t(1, OK_TEXT), _t(2, OTHER_TEXT), _t(3, OTHER_TEXT),
              _t(4, OTHER_TEXT), _t(5, OTHER_TEXT), _t(6, "Okay.")]
    table = {(STAMP_A, 2): "wrong", (STAMP_A, 3): "either",
             (STAMP_A, 4): "question_follows"}
    g = _results(tmp_path / "g.json", [
        (1, "confirm", "none"), (2, "confirm", "none"),
        (3, "reject_and_correct", "name_1a_first"),
        (4, "answer", "name_1a_first"), (5, "confirm", "none"),
        (6, "acknowledge", "none")])
    r = rp.score_ground_truth(sample, [g], table)
    assert r["single_readback"] == 5          # turn 6 has no read-back
    assert (r["judged"], r["right"], r["wrong"]) == (2, 1, 1)
    assert (r["skipped_either"], r["skipped_question_follows"]) == (1, 1)
    assert [u[0][1] for u in r["unjudged"]] == [5]
    gem = r["actors"]["gemini"]
    assert gem["correct_raw"] == 1             # right+confirm only
    assert gem["wrong_confirmed"] == 1         # the wrong read-back confirmed
    assert [e["turn"] for e in gem["errors"]] == [2]
    assert r["hand_vs_auto_conflicts"] == []


def test_scorer_referee_rescues_a_wrongly_rejected_right_readback(tmp_path):
    sample = [_t(1, OK_TEXT, move="reject_and_correct",
                 field="name_1a_first")]
    g = _results(tmp_path / "g.json", [(1, "reject_and_correct",
                                        "name_1a_first")])
    r = rp.score_ground_truth(sample, [g], {})
    for who in ("haiku", "gemini"):
        a = r["actors"][who]
        assert a["correct_raw"] == 0
        assert a["correct_after_referee"] == 1
        assert a["right_disputed"] == 0 and a["errors"] == []


def test_scorer_right_readback_still_rejected_is_disputed(tmp_path):
    table = {(STAMP_A, 1): "right"}
    sample = [_t(1, OTHER_TEXT, move="reject_and_correct",
                 field="name_1a_first")]
    g = _results(tmp_path / "g.json", [(1, "reject_and_correct",
                                        "name_1a_first")])
    a = rp.score_ground_truth(sample, [g], table)["actors"]["gemini"]
    assert a["right_disputed"] == 1 and a["correct_after_referee"] == 0


def test_scorer_later_results_file_wins_per_turn(tmp_path):
    sample = [_t(1, OK_TEXT), _t(2, OK_TEXT)]
    old = _results(tmp_path / "old.json", [(1, "reject_and_correct",
                                            "name_1a_first"),
                                           (2, "confirm", "none")])
    new = tmp_path / "new.json"
    new.write_text(json.dumps({"results": [{
        "run": "costs_x_" + STAMP_A, "turn": 1, "gemini_move": "confirm",
        "gemini_field": "none"}]}), encoding="utf-8")
    r = rp.score_ground_truth(sample, [old, str(new)], {})
    assert r["gemini_sources"] == {"new.json": 1, "old.json": 1}
    assert r["actors"]["gemini"]["correct_raw"] == 2


def test_scorer_flags_a_hand_verdict_that_contradicts_the_auto_rule(tmp_path):
    r = rp.score_ground_truth([_t(1, OK_TEXT)], [_results(
        tmp_path / "g.json", [(1, "confirm", "none")])],
        {(STAMP_A, 1): "wrong"})
    assert r["hand_vs_auto_conflicts"] == [((STAMP_A, 1), "wrong")]


def test_scorer_reproduces_the_committed_replays():
    """The seed-17 sample against the committed replays (later wins). The last
    one is the full replay with the shipped actor, so it supplies every judged
    turn."""
    files = [str(rp.OUT_DIR / n) for n in rp.DEFAULT_SCORE_FILES]
    assert files[-1].endswith("replay5_prompt_v2_silence_full270.json")
    runs = rp.runs_recorded_in(files[0], rp.find_run_files())
    assert len(runs) == 22
    turns, _, _ = rp.load_all(runs)
    r = rp.score_ground_truth(rp.choose_sample(turns, 270, 17), files)
    assert (r["judged"], r["right"], r["wrong"]) == (136, 115, 21)
    assert (r["skipped_either"], r["skipped_question_follows"]) == (2, 2)
    assert r["unjudged"] == [] and r["gemini_missing"] == 0
    h, g = r["actors"]["haiku"], r["actors"]["gemini"]
    assert (h["correct_raw"], h["correct_after_referee"], h["right_disputed"],
            h["wrong_confirmed"]) == (124, 132, 4, 0)
    assert (g["correct_raw"], g["correct_after_referee"], g["right_disputed"],
            g["wrong_confirmed"]) == (133, 136, 0, 0)
    assert r["gemini_sources"] == {
        "replay5_prompt_v2_silence_full270.json": 136}


def test_the_full_replay_of_the_shipped_actor_holds_its_reported_agreement():
    """The committed full replay: every sampled turn scored, no fallback, and
    the move and field agreement with Haiku the findings file reports."""
    path = rp.OUT_DIR / "replay5_prompt_v2_silence_full270.json"
    rows = json.loads(path.read_text(encoding="utf-8"))["results"]
    assert len(rows) == 270
    assert sum(bool(x["gemini_fallback"]) for x in rows) == 0
    assert sum(x["gemini_move"] == x["haiku_move"] for x in rows) == 253
    assert sum(x["gemini_field"] == x["haiku_field"] for x in rows) == 254


def _run_file(tmp_path, name, **blocks):
    run = {"persona_id": "w7_ana_nospell_v1",
           "user_turns": [_turn(1, "q1", "answer", "a"),
                          _turn(2, "q2", "answer", "b")], **blocks}
    path = tmp_path / (name + ".sim-user.json")
    path.write_text(json.dumps(run), encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("blocks", [
    {"run_meta": {"actor": "gemini"}},
    {"summary": {"actor": "gemini"}},
    {"run_meta": {"actor": "stub"}, "summary": {"actor": "stub"}},
])
def test_a_run_another_actor_drove_is_not_a_haiku_baseline(tmp_path, blocks):
    """Only Haiku's recorded moves are the baseline: a run driven by another
    actor is skipped whole and counted, whichever block names the actor."""
    files = [_run_file(tmp_path, "haiku_run", run_meta={"actor": "haiku"}),
             _run_file(tmp_path, "other_run", **blocks)]
    turns, skipped, per_run = rp.load_all(files)
    assert {t["run"] for t in turns} == {"haiku_run"}
    assert dict(per_run) == {"haiku_run": 2}
    actor = next(iter(blocks.values()))["actor"]
    assert skipped == {"run recorded with --actor %s, not Haiku" % actor: 2}


def test_a_run_that_names_no_actor_is_a_haiku_run(tmp_path):
    turns, skipped, _ = rp.load_all([_run_file(tmp_path, "legacy_run")])
    assert len(turns) == 2 and not skipped


def test_no_committed_run_from_another_actor_reaches_the_baseline():
    """Over every committed run file: each turn load_all returns comes from a
    run Haiku drove, and at least one committed run is from another actor (so
    the filter is exercised on real data)."""
    files = rp.find_run_files()
    actors = {}
    for f in files:
        with open(f, "r", encoding="utf-8") as fh:
            actors[Path(f).name.replace(".sim-user.json", "")] = (
                rp.recorded_actor(json.load(fh)))
    assert set(actors.values()) - {"haiku"}
    turns, _, _ = rp.load_all(files)
    assert {actors[t["run"]] for t in turns} == {"haiku"}


def test_scorer_counts_a_wrong_value_confirm_after_the_referee(tmp_path):
    """A confirm of a read-back that says the persona's recorded slip is wrong
    in the raw move; the referee turns it into a reject, so after the referee
    no wrong value is confirmed. A confirm the referee cannot catch stays."""
    slip_pid = "w7_ana_selfcorrect_v1"
    caught = dict(_t(1, "Your first name is Alma. Is that correct?"),
                  persona_id=slip_pid, slips_spoken=["name_1a_first"])
    missed = dict(_t(2, "Your first name is Anna. Is that correct?"),
                  persona_id=slip_pid, slips_spoken=["name_1a_first"])
    table = {(STAMP_A, 1): "wrong", (STAMP_A, 2): "wrong"}
    g = _results(tmp_path / "g.json", [(1, "confirm", "none"),
                                       (2, "confirm", "none")])
    a = rp.score_ground_truth([caught, missed], [g], table)["actors"]["gemini"]
    assert a["correct_raw"] == 0
    assert a["correct_after_referee"] == 1
    assert a["wrong_confirmed"] == 1
    assert [e["turn"] for e in a["errors"]] == [2]


def test_scorer_judges_only_turns_with_exactly_one_readback(tmp_path):
    two = ("Your first name is Ana. Is that correct? "
           "Your last name is Reyes. Is that correct?")
    assert rp._actor.readback_units(two) == 2
    g = _results(tmp_path / "g.json", [(1, "confirm", "none"),
                                       (2, "confirm", "none")])
    r = rp.score_ground_truth([_t(1, two), _t(2, "Okay.")], [g], {})
    assert r["single_readback"] == 0 and r["judged"] == 0
    assert r["unjudged"] == []


def test_runs_recorded_in_pins_the_run_set(tmp_path):
    p = tmp_path / "r.json"
    p.write_text(json.dumps({"files": ["a.sim-user.json"]}), encoding="utf-8")
    kept = rp.runs_recorded_in(str(p), ["x/a.sim-user.json",
                                        "x/new.sim-user.json"])
    assert kept == ["x/a.sim-user.json"]
    with pytest.raises(ValueError, match="missing"):
        rp.runs_recorded_in(str(p), ["x/new.sim-user.json"])
