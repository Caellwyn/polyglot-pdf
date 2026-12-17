---
date: 2026-12-17
bead: polyglot-pdf-7wxkb
title: "Demo firms run the voice model on gemini-live-1, with automatic fallback to Vertex (also bd polyglot-pdf-vswq2)"
sprint: 26
tags: [security, conventions]
---

## Trigger

The maintainer wants a deployed demo on `gemini-live-1` before Vertex has it, with live clients on Vertex. Plan: `docs/sprint_26_live-1-migration_plan.md`, epic `polyglot-pdf-i6vv4`, exit criterion 3. AI Studio was authorized for demos and free testing on 2026-12-16.

## What shipped

- **Provider choice per session** (`backend/services/live_provider.py`). Live 1 needs the channel switch, its own key, and a verified token whose firm record says exactly `kind: mock`. Everything else is Vertex. `VERTEXAI` and its deployed guard are untouched, so text models and the editor cannot follow.
- **The notice.** `session_ready` carries `demo_data_notice`, and the client shows "use made-up details" in the form language for as long as that session lasts.
- **The fallback.** The Live 1 adapter supervises its own session. A refused or slow connect, or a bad close, pauses Live 1 in that process for `LIVE_1_COOLDOWN_SEC` and then sends the existing `gemini_session_dropped`. The browser's ordinary reconnect already carries every answer, so no recovery path was added on the client.
- Both channel files ship with the switch `false`. No deploy happened here.

**Drill, real app, free tier, $0 to Google** (3.8 on AI Studio stood in for Vertex):

| Case | Result |
|---|---|
| Live 1 killed mid-form | 3.8 open in about 0.6 s, all 22 answers identical, next answer heard, filled, confirmed, advanced |
| Live 1 refuses the connection | 3.8 opened, 23 confirmed answers intact |
| Firm kind `live` | 6 of 6 sessions opened 3.8, no notice |

Not exercised: the deployed service, the real Vertex endpoint, and a real quota refusal.

Filed: `polyglot-pdf-4capq` (the model wrote "Not Applicable" into a field before the user spoke, 1 of 7 reconnects on 3.8) and `polyglot-pdf-lja0g` (a refused Vertex connection shows the user nothing; pre-existing).

`vswq2` criterion 3 names an "existing error" for the case where Vertex also fails. There is none, which is what `lja0g` is for. The half that holds is "no retry loop": only the Live 1 adapter is supervised.

Review: fresh-eyes (Sonnet) returned no gaps. The Opus cross-surface pass found three, all adopted:

- Routine closes (1000, 1008) first reconnected to Live 1 without a pause. Someone typing in manual mode would have been interrupted every two minutes, because AI Studio counts only what the model hears. Now every unexpected ending pauses Live 1.
- Four places still said a deployed service never uses AI Studio, and a new table row changed what "as above" meant in the row below it.
- Marking a firm `mock` was described as a billing matter only, in the admin console, the scripts and several comments. It now also decides whether voice sessions may reach AI Studio. The first fix covered only changing a firm's kind; a second pass found that creating one, and five more sentences, had been missed. The set should have been listed before the first fix.

The pass also filed `polyglot-pdf-tt0z9` (a reconnect in manual mode makes the assistant speak; pre-existing).

## Lessons

- **Pause the provider before telling the client.** The client reconnects at once. Told first, it can be given the provider that just failed.
- **A local backend writes to the shared Firestore.** The first drill wrote four sessions under `drill-firm` to the demo project's usage records, because `record_session_end` has no off switch. Stub the database before a local run that names a firm (bd memory `local-backend-writes-shared-firestore`).
- **The drill found what the tests could not.** The notice passed all its tests as a full-width bar that covered the page header.

## Doc freshness

Updated: `ai-models.md`, `config-deployment.md`, `security-posture.md`, `promotion-tiers.md`, `ws-protocol.md`, `websocket-routing.md`, `context-compression.md`, `technical_guide.md`. Two-stamp warnings in `ws-protocol.md` and others predate this branch.

## Files touched

- `admin-console/src/components/MockFirmWarning.tsx`, `admin-console/src/pages/FirmDetailPage.tsx`, `FirmsPage.tsx`, `scripts/backfill_firm_kind.py`, `scripts/bootstrap_firm.py`, `backend/services/firms.py` (docstring), `README.md`, `.claude/skills/experimentation/SKILL.md`
- `backend/services/live_provider.py`, `backend/config.py`, `backend/dependencies.py`, `backend/routes/websocket_routes.py`, `backend/services/form_filling_service.py`, `backend/adapters/live_ai_gemini.py`
- `frontend/src/demo/DemoDataNotice.tsx`, `demoDataNoticeTranslations.ts`, `frontend/src/schema-forms/components/SchemaForm.tsx`, `frontend/src/shared/connection.ts`, `frontend/src/webFormConnection.ts`
- `deploy/channels/staging.env`, `deploy/channels/demo.env`
- Tests: `test_live_provider.py`, `test_live_1_fallback.py`, `test_live_ai_gemini.py`, `DemoDataNotice.test.tsx`, `translationMapLockstep.test.ts`
