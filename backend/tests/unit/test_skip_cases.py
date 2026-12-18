"""--skip-cases-in row selection: which earlier result rows a new run may skip."""

import csv

import pytest

from backend.scripts.skip_cases import load_prior_rows, select_prior_rows, skip_keys

_FP = "fp-now"
_COLS = ["size", "model", "case_id", "cls", "is_contradiction", "detected",
         "n_flagged", "latency_s", "in_tok", "out_tok", "think_tok", "cost_usd",
         "error", "corpus_fp"]


def _row(case_id, **kw):
    r = {"size": 132, "model": "m1", "case_id": case_id, "cls": "c",
         "is_contradiction": 1, "detected": 1, "n_flagged": 1, "latency_s": 1.5,
         "in_tok": 100, "out_tok": 5, "think_tok": 7, "cost_usd": 0.01,
         "error": "", "corpus_fp": _FP}
    r.update(kw)
    return r


def _write(tmp_path, name, rows):
    p = tmp_path / name
    with open(p, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=_COLS)
        w.writeheader()
        w.writerows(rows)
    return str(p)


def test_same_corpus_fp_row_is_skipped_and_typed(tmp_path):
    p = _write(tmp_path, "a.csv", [_row("a", think_tok="")])
    rows = load_prior_rows([p], _FP)
    assert skip_keys(rows) == {("m1", 132, "a")}
    assert rows[0]["think_tok"] is None and rows[0]["in_tok"] == 100


def test_different_corpus_fp_row_is_not_skipped(tmp_path):
    p = _write(tmp_path, "a.csv", [_row("a", corpus_fp="old")])
    assert load_prior_rows([p], _FP) == []


def test_error_row_is_not_skipped(tmp_path):
    p = _write(tmp_path, "a.csv", [_row("a", error="TimeoutError"), _row("b")])
    assert skip_keys(load_prior_rows([p], _FP)) == {("m1", 132, "b")}


def test_other_model_or_size_is_not_selected(tmp_path):
    p = _write(tmp_path, "a.csv", [_row("a", model="m2"), _row("b", size=40),
                                   _row("c")])
    rows = select_prior_rows([p], _FP, ["m1"], [132])
    assert skip_keys(rows) == {("m1", 132, "c")}


def test_missing_file_is_refused(tmp_path):
    with pytest.raises(SystemExit, match="no such file"):
        load_prior_rows([str(tmp_path / "nope.csv")], _FP)


def test_key_in_two_files_is_kept_once(tmp_path):
    p1 = _write(tmp_path, "a.csv", [_row("a")])
    p2 = _write(tmp_path, "b.csv", [_row("a"), _row("b")])
    rows = load_prior_rows([p1, p2], _FP)
    assert [r["case_id"] for r in rows] == ["a", "b"]
