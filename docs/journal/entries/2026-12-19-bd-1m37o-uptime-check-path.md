---
date: 2026-12-19
bead: polyglot-pdf-1m37o
title: "The three uptime checks probe /health again, not a Git Bash path"
tags: [hotfix, testing]
---

## Trigger

While reading staging logs after a deploy, 404s showed up for
`/C:/Program%20Files/Git/health`, sent by Google's uptime checker. All three
live checks (demo, staging, admin) had that path, so every probe failed and the
checks could not tell an outage from normal. The sites themselves answered 200
on `/health` throughout.

`scripts/setup-monitoring.sh` passes `--path="/health"`. Run from Git Bash on
Windows, that argument is rewritten to a Windows path before gcloud sees it,
and gcloud accepts the result.

Nobody was told because no alert policy watches the uptime checks, and the two
policies that do exist have no notification channel.

## What shipped

- The uptime function exports `MSYS2_ARG_CONV_EXCL='--path='`, which exempts
  that argument from the conversion and does nothing on Linux or macOS.
- The update arm now sets `--path` as well. Before, re-running the script
  updated only the period and timeout, so it could never have repaired a bad
  path.
- A test runs the real shell function against a recorder that stands in for
  gcloud, on both the create and update arms. With the guard removed, it fails
  on Windows showing `--path=C:/Program Files/Git/health`; with the path removed
  from the update arm, the update case alone fails.
- The three live checks were updated with the fixed function only, not the
  whole script, so metrics, policies and IAM were not touched. A before/after
  listing differs only in the three `path` values.

A search of every tracked `.sh` file for options whose value starts with `/`
found no other affected call.

Not done: attaching a notification channel or an alert policy to the uptime
checks. Both need a destination chosen by the maintainer (bd
polyglot-pdf-4znw1, which also covers docs that describe an alert on a failed
`/health` probe that does not exist).

Reviews: fresh-eyes (Sonnet) NO-GAPS in round 1; Opus cross-surface NO-GAPS in
round 1. Adopted: the test module docstring. Deferred: 4znw1. Left as is: the
test needs Git's `bash` on PATH rather than WSL's, like the repo's other
bash-backed tests.

## Lessons

- The old test asserted the script's text (`--path="/health"`), which was
  correct the whole time. What gcloud received was wrong. Where a shell sits
  between the text and the program, test what the program receives.
- Linux CI cannot reproduce the conversion, so the test also asserts the
  exemption itself; without that, removing the guard would pass CI.

## Doc freshness

`docs/standards/logging-and-cost.md`: the uptime-check row now covers the path
exemption and that no alert policy watches the checks.

## Files touched

- `scripts/setup-monitoring.sh`
- `tests/test_setup_monitoring_script.py`
- `docs/standards/logging-and-cost.md`
