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
