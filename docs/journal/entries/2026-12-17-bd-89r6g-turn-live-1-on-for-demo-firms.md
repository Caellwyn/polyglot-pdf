---
date: 2026-12-17
bead: polyglot-pdf-89r6g
title: "Turn gemini-live-1 on for demo firms in both channel files"
sprint: 26
tags: [security, conventions]
---

## Trigger

PR 951 shipped Live 1 for demo firms switched off. The maintainer created the `LIVE_1_API_KEY` secret on 2026-12-17 and approved a staging deploy once local testing passes. Plan: `docs/sprint_26_live-1-migration_plan.md`, epic `polyglot-pdf-i6vv4`, exit criterion 3.

## What shipped

- Both `deploy/channels/staging.env` and `demo.env` set `LIVE_1_DEMO_ENABLED=true` and bind `LIVE_1_API_KEY=LIVE_1_API_KEY:latest`. They change together because `tests/test_deploy_channel_parity.py` requires the two files to match.
- `backend/config.py` reads the key through `_env_secret`, which removes surrounding whitespace and treats a blank value as unset. A secret saved with a trailing newline would otherwise be sent as an invalid header and every demo session would fall back to Vertex.
- `config-deployment.md` and `security-posture.md` describe the switch as on, and how to turn it off.

## Checks before this change

- The only firm marked `mock` in `polyglot-demo-aa709` is `staging-mock`; `acme-legal` is `live`. So no real firm's sessions move to AI Studio.
- `polyglot-backend-sa` holds `roles/secretmanager.secretAccessor` at project level, so it can read the new secret.
- The secret exists with one enabled version. Its value was not read.

## Consequences

- A demo deploy from this commit or later turns Live 1 on there for mock firms. Staging is deployed and verified first (bead `polyglot-pdf-g733i`).
- An investor demo signed in under `acme-legal` stays on Vertex. Showing Live 1 needs a login that belongs to a mock firm.
- The free key allows 20 Live 1 requests a day, shared with test runs that use the same key.

## Files touched

- `deploy/channels/staging.env`, `deploy/channels/demo.env`
- `backend/config.py`, `backend/tests/unit/test_live_provider.py`
- `docs/components/config-deployment.md`, `docs/standards/security-posture.md`
