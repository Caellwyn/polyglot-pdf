"""--skip-cases-in row selection for the bake-off probes (no heavy imports, so it
is importable without the form kit the probes need at import time)."""

from __future__ import annotations

import csv
import os


def _opt_int(v):
    return None if v in (None, "") else int(v)


def _opt_float(v):
    return None if v in (None, "") else float(v)


def load_prior_rows(paths, corpus_fp: str) -> list[dict]:
    """Rows from earlier result CSVs that a new run may skip: no error AND the
    same corpus_fp as this run's corpus. A row with a different (or missing)
    corpus_fp, or with a non-empty error, is NOT returned (it is re-run). Rows
    come back typed (size/flags/tokens as numbers, empty -> None). A key
    (model, size, case_id) that appears in several files is kept once, first
    file wins. Refuses (SystemExit) if a named file does not exist."""
    out: list[dict] = []
    seen: set = set()
    for path in paths:
        if not os.path.isfile(path):
            raise SystemExit(f"--skip-cases-in refused: no such file: {path}")
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("error") or r.get("corpus_fp") != corpus_fp:
                    continue
                key = (r["model"], int(r["size"]), r["case_id"])
                if key in seen:
                    continue
                seen.add(key)
                out.append({
                    "size": int(r["size"]), "model": r["model"],
                    "case_id": r["case_id"], "cls": r.get("cls", ""),
                    "is_contradiction": int(r["is_contradiction"]),
                    "detected": int(r["detected"]),
                    "n_flagged": int(r["n_flagged"]),
                    "latency_s": float(r["latency_s"]),
                    "in_tok": _opt_int(r.get("in_tok")),
                    "out_tok": _opt_int(r.get("out_tok")),
                    "think_tok": _opt_int(r.get("think_tok")),
                    "cost_usd": _opt_float(r.get("cost_usd")),
                    "error": "",
                    "source": os.path.basename(path),
                })
    return out


def select_prior_rows(paths, corpus_fp: str, models, sizes) -> list[dict]:
    """load_prior_rows narrowed to the models and sizes of the current run (a
    row for another model or size is neither skipped nor combined)."""
    ms, ss = set(models), set(sizes)
    return [r for r in load_prior_rows(paths, corpus_fp)
            if r["model"] in ms and r["size"] in ss]


def skip_keys(rows) -> set:
    return {(r["model"], r["size"], r["case_id"]) for r in rows}
