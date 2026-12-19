"""Per-question token/cost measurement instrument (bd polyglot-pdf-4loz, epic hcsl).

Drives the REAL form-filling stack -- FormFillingService + CallbackHandler +
RequestCoordinator + LiveAIGemini, the production system instruction built by
build_form_context_message from the real demo schema, the production
TOOL_DECLARATIONS -- against live Gemini with scripted gTTS audio, simulating
the frontend client (the stateless contract's other half) over a fake
WebSocket. Deploy fidelity per docs/standards/testing.md ("Live-endpoint
probes and spikes"); the one labeled deviation is turn injection via explicit
activity brackets with server VAD neutralized (synthetic audio needs
deterministic turn boundaries; bd h04c ran 51 sessions this way).

Outputs, per run:
  - <out>/costs_<model>_<arm>_<path>_<stamp>.csv -- one row per question 1..N,
    EXACTLY these 11 columns (epic criterion 2): question number, audio in
    tokens, audio in token cost, audio out tokens, audio out token cost, text
    in tokens, text in token cost, text out tokens, text out token cost, total
    tokens, total cost
  - the same name + .meta.json -- run config, per-turn latency (activity_end ->
    first audio byte), per-question tool-call record (compliance), the raw
    prompt-token curve + detected eviction drops, captured errors, and -- for the
    i90 schema -- the G3 fill-correctness score (meta["fill_accuracy"]: per-field
    canon-compared right/wrong + accuracy). G3 (bd polyglot-pdf-jnjj.7) is the
    clean correctness instrument the noisy jnjj.25 confirm-counts could not be --
    it scores whether the reduced-SI (DTI+eviction) arm fills the form as
    CORRECTLY as the full-SI baseline. (The get_field_value recall-lookup arm was
    removed with that tool -- bd polyglot-pdf-p5h2/2wod.)

Arms (--arm):
  unbounded      one session, no compression, no resets (raw growth curve)
  naive          same single-session shape as unbounded, but the SI is the
                 full-schema SI with the form's OFFICIAL BOOKLET TEXT appended
                 verbatim (form_metadata.booklet_text) -- the "give the model
                 everything" baseline nobody would deploy, measured so every
                 other arm's savings has an honest ceiling to be measured
                 against (bd polyglot-pdf-89mt). Harness-only SI mutation;
                 zero backend/ changes.
  section-reset  the CURRENT production flow: per-section sub-schema, session
                 restart at each section boundary via switch_to_section (the
                 restart + re-greeting tokens are attributed to the FIRST
                 question of the new section -- that IS the cost of advancing)
  sliding-window one session with ContextWindowCompressionConfig on
                 (--trigger/--window)

Question scripts (--path):
  happy    2 turns/question: value, positive confirmation
  unhappy  4 turns/question: wrong value, rejection, corrected value,
           positive confirmation

Simulated user (--user sim, --schema w7 or i90-v2, bd polyglot-pdf-tmu0f; plan in
docs/sprint_25_sim-user_plan.md): instead of the fixed script, a persona actor
listens to what the model said (--ears transcript|stt), picks a move
(--actor haiku|gemini|stub), and the harness renders + speaks it (--tts gtts|chirp3)
only once the turn gate opens (turn_complete/interrupted, no pending tool,
simulated playback ended, quiet window). Requires --arm dti --continuous.
Writes the usual artifacts plus <out>/sim_user/<base>.sim-user.json (per-
generation transcript + Cloud STT divergence, per-user-turn records) and a
summary["sim_user"] block (filled_confirmed, correct_vs_factsheet,
off_sheet_values, corrections, gate_violations, fallbacks, cost split). gate_violations
counts user turns that started with the gate shut OR overlapped model audio /
a new model generation while the user's speech was being injected. Exit codes
(sim): 0 complete, 3 actor fallback abort, 4 invalid STT divergence log,
5 incomplete (stop_reason != complete).

Audio is gTTS-synthesized once and cached as PCM16@16k under
scripts/spikes/fixtures/audio_cache/ (committed; reruns are network-free).
--synth-only builds the cache and exits without touching the live endpoint.

Run from repo root with GEMINI_API_KEY (a 20-question happy run is ~5-8 min):

    backend/.venv/Scripts/python.exe scripts/spikes/measure_form_session_costs.py \
        --model 3.8 --arm unbounded --path happy
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import io
import json
import os
import random
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    _rc = getattr(_stream, "reconfigure", None)
    if _rc is not None:
        try:
            _rc(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass

import numpy as np  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from backend.adapters.live_ai_gemini import LiveAIGemini  # noqa: E402
from backend import config as _config  # noqa: E402
from backend.config import (  # noqa: E402
    MODEL_LIVE_1,
    MODEL_NATIVE_PREMIUM,
    MODEL_NATIVE_STANDARD,
    MODEL_NATIVE_STANDARD_VERTEX,
    TEXT_GENERATION_PRICING,
    get_pricing_for_model,
    get_text_generation_pricing,
)
from backend.services.form_filling_service import FormFillingService  # noqa: E402

_SPIKES_DIR = str(Path(__file__).resolve().parent)
if _SPIKES_DIR not in sys.path:
    sys.path.insert(0, _SPIKES_DIR)
import full_form_script as _ffs  # noqa: E402  (stdlib-only sibling module)
import scenario_events as _se  # noqa: E402  (stdlib-only sibling module)
from turn_audio_audit import TurnAudioAudit  # noqa: E402  (stdlib-only sibling module)
import sim_user_stt as _sim_stt  # noqa: E402  (stdlib-only; Cloud STT imported lazily)
from sim_user import actor as _sim_actor  # noqa: E402  (anthropic imported lazily)

# --model tiers. "3.8" is the production standard tier (backend/config.py). "2.5"
# is the retired native-audio baseline, pinned to its explicit ids here because
# backend/config.py no longer carries them (bd polyglot-pdf-uzecd): mapping "2.5"
# to MODEL_NATIVE_STANDARD silently ran 3.8 under a 2.5 label. Each tier is
# {"ai_studio": id, "vertex": id}; "vertex" is None where the model has no
# Vertex id (3.1 is AI-Studio-only).
MODEL_25_AI_STUDIO = "gemini-2.5-flash-native-audio-preview-12-2025"
MODEL_25_VERTEX = "gemini-live-2.5-flash-native-audio"
MODEL_4_AI_STUDIO = "gemini-4-live"
MODEL_LIVE_1_AI_STUDIO = "gemini-live-1"
MODELS = {
    "3.8": {"ai_studio": MODEL_NATIVE_STANDARD,
            "vertex": MODEL_NATIVE_STANDARD_VERTEX},
    "3.1": {"ai_studio": MODEL_NATIVE_PREMIUM, "vertex": None},
    "2.5": {"ai_studio": MODEL_25_AI_STUDIO, "vertex": MODEL_25_VERTEX},
    # gemini-4-live (Dec 2026): AI Studio only so far. On the free tier it is
    # free of charge but capped at 65,000 input tokens per minute -- pace a
    # run with --tpm-budget (bd polyglot-pdf-r3ham.30). It deliberately has no
    # family row of its own: model_family() falls back to "3.8", so it prices
    # at 3.8's (identical) published rates AND gets 3.8's live-adapter tool
    # contract (BLOCKING declarations), as the migration guide asks.
    "4": {"ai_studio": MODEL_4_AI_STUDIO, "vertex": None},
    # gemini-live-1 (Dec 2026): AI Studio only so far; the first Live model
    # with implicit context caching. Same family fallback as "4", for the same
    # reasons; its cached-input rates are in LIVE_CACHED_RATES_BY_TIER.
    "live-1": {"ai_studio": MODEL_LIVE_1_AI_STUDIO, "vertex": None},
}

# Cached-input rates (USD per token) for Live tiers that publish them. A tier
# with no row has no published cached rate, so its cached tokens are priced at
# the full input rate.
# Read from the app's own pricing row (backend/config.py
# GEMINI_PRICING_BY_MODEL) so the harness and the live cost meter cannot drift.
LIVE_CACHED_RATES_BY_TIER = {
    "live-1": {
        "text_input": get_pricing_for_model(MODEL_LIVE_1)["cached_text_input"],
        "audio_input": get_pricing_for_model(MODEL_LIVE_1)["cached_audio_input"],
    },
}


def _modality_counts(details) -> dict:
    """{"TEXT": n, "AUDIO": n, ...} from a list of ModalityTokenCount."""
    out: dict = {}
    for d in details or []:
        mod = getattr(d, "modality", None)
        name = str(getattr(mod, "value", mod) or "").upper()
        out[name] = out.get(name, 0) + int(getattr(d, "token_count", 0) or 0)
    return out


def cached_input_summary(usage_dumps: list, rates: dict,
                         cached_rates: dict | None,
                         greeting_events: int = 0,
                         priced: dict | None = None) -> dict:
    """What input caching saved, from the per-event usage the server reported.

    The voice cost everywhere else in this harness prices every input token at
    the full rate. This is the correction: saved_usd is the discount on the
    cached tokens, per modality. Cached tokens the server did not attribute to
    text or audio are reported but earn no discount, so the saving is never
    overstated.

    greeting_events is how many leading events belong to the greeting turn.
    voice_usd leaves the greeting out (it is greeting_usd), so its discount is
    reported apart, as greeting_saved_usd.

    priced is {"TEXT": n, "AUDIO": n}, the input tokens voice_usd charged for.
    Usage can arrive that no cost row covers (after the last row, or between a
    row and a reconnect). How many of those tokens were cached is unknown, so
    all are assumed to be, and lose their discount: the saving can come out
    low, never high."""
    if greeting_events:
        out = cached_input_summary(usage_dumps[greeting_events:], rates,
                                   cached_rates, priced=priced)
        out["greeting_saved_usd"] = cached_input_summary(
            usage_dumps[:greeting_events], rates, cached_rates)["saved_usd"]
        return out
    tot = {"prompt": {"TEXT": 0, "AUDIO": 0}, "cached": {"TEXT": 0, "AUDIO": 0}}
    headline = 0
    for d in usage_dumps:
        headline += int(d.get("cached") or 0)
        for kind in tot:
            by_mod = d.get(f"{kind}_by_modality") or {}
            for mod in tot[kind]:
                tot[kind][mod] += int(by_mod.get(mod) or 0)
    saved = 0.0
    unpriced = {mod: max(0, tot["prompt"][mod] - priced[mod]) if priced else 0
                for mod in tot["prompt"]}
    for mod, key in (("TEXT", "text_input"), ("AUDIO", "audio_input")):
        if cached_rates:
            n = max(0, min(tot["cached"][mod], tot["prompt"][mod])
                    - unpriced[mod])
            saved += n * (rates[key] - cached_rates[key])
    attributed = sum(tot["cached"].values())
    prompt = sum(tot["prompt"].values())
    return {
        "prompt_tokens": tot["prompt"], "cached_tokens": tot["cached"],
        "cached_unattributed": max(0, headline - attributed),
        "unpriced_tokens": unpriced,
        "cached_share": round(attributed / prompt, 4) if prompt else None,
        "rates_published": bool(cached_rates),
        "saved_usd": round(saved, 6),
        "greeting_saved_usd": 0.0,
    }


def resolve_model_id(tier: str, vertex: bool) -> str:
    """The concrete Live model id for a --model tier on the chosen service."""
    ids = MODELS[tier]
    if vertex:
        if ids["vertex"] is None:
            raise ValueError(f"--model {tier} has no Vertex id")
        return ids["vertex"]
    return ids["ai_studio"]

# Cap on how many times the naive arm's derailment guard may resume-reconnect
# ONE run before giving up and aborting exactly as before this feature existed
# (bd polyglot-pdf-2nikx). A wedge that keeps recurring after a resume is
# evidence the model itself is stuck, not the connection -- so this bounds the
# spend on a run that would otherwise resume forever without ever finishing
# the plan.
MAX_NAIVE_RESUMES = 3

# Per-model text-sidecar rate table, USD per token, DERIVED from the canonical
# backend/config.py TEXT_GENERATION_PRICING (bd polyglot-pdf-r3ham.1). The
# harness used to carry its own dated table (2.5-flash-lite + 2.5-pro only), so
# after the 3.1-flash-lite migration (bd polyglot-pdf-bd1zs) every secretary /
# validator call was "unpriced" and billed at the highest row -- the 2.5-pro
# rate. Per-model keying still matters (bd polyglot-pdf-0cyu: lite and pro bill
# at different rates in one run); the rows now just come from one source.
TEXT_RATES_BY_MODEL = {
    model: {"input": row["text_input"], "cached_input": row["cached_input"],
            "output": row["text_output"]}
    for model, row in TEXT_GENERATION_PRICING.items()
}
# Default row for an event with NO model field (older log shapes / test
# doubles): the production lite model (Settings.MODEL_LABELING default).
_DEFAULT_TEXT_MODEL = "gemini-3.1-flash-lite"
TEXT_RATES = TEXT_RATES_BY_MODEL[_DEFAULT_TEXT_MODEL]


def _rates_for_model(model: str | None) -> tuple[dict, bool]:
    """Resolve the rate row for a text-sidecar model name. Returns
    (rates, unpriced) -- unpriced=True means the model name was not in the
    table and the run priced it at the HIGHEST known rate (never silently
    under-priced) so build_summary can surface an 'unpriced_model' warning
    instead of a quietly-wrong dollar figure. Matching is the canonical
    get_text_generation_pricing (date/preview suffixes bill at the base id)."""
    row = get_text_generation_pricing(model)
    if row is not None:
        return {"input": row["text_input"], "cached_input": row["cached_input"],
                "output": row["text_output"]}, False
    # Unknown model (a future model swap, a typo, or a test double): price at
    # the highest per-token rate across every known row, field by field, so
    # the estimate is never an under-count.
    worst = {
        k: max(r[k] for r in TEXT_RATES_BY_MODEL.values())
        for k in ("input", "cached_input", "output")
    }
    return worst, True


def price_text_usage(prompt_tokens: int, cached_tokens: int,
                     output_tokens: int, model: str | None = None) -> float:
    """USD for one text-sidecar call: cached prompt tokens bill at the cached
    rate, the uncached remainder at the input rate, output at the output rate.
    `model` selects the rate row (TEXT_RATES_BY_MODEL); omitted/unknown falls
    back to the production lite-model row (TEXT_RATES)."""
    prompt = max(0, int(prompt_tokens or 0))
    cached = max(0, min(int(cached_tokens or 0), prompt))
    out = max(0, int(output_tokens or 0))
    rates = TEXT_RATES if model is None else _rates_for_model(model)[0]
    return ((prompt - cached) * rates["input"]
            + cached * rates["cached_input"]
            + out * rates["output"])

# Schema sources (bd polyglot-pdf-jnjj.24). The harness was hardcoded to the DEMO
# schema, which is non-representative (flat 'description' on 2/174 fields, no nested
# 'help', no parts/sections arrays). The REAL I-90 (form-kits/i-90/schema.json:
# parts/sections arrays, help.instructions on 132/132 fields) is what forward
# cost/JIT/DTI/secretary measurement must use. --schema selects the source +
# its matching question plan.
DEMO_SCHEMA_PATH = _REPO_ROOT / "frontend" / "public" / "adult_intake_demo_schema.json"
I90_SCHEMA_PATH = _REPO_ROOT / "form-kits" / "i-90" / "schema.json"
W7_SCHEMA_PATH = _REPO_ROOT / "form-kits" / "w7" / "schema.json"
I90V2_SCHEMA_PATH = _REPO_ROOT / "form-kits" / "i-90_v2" / "schema.json"
AUDIO_CACHE = Path(__file__).resolve().parent / "fixtures" / "audio_cache"
_AUDIO_RATE = 16000
_CHUNK_MS = 40

CONFIRM_YES = "Yes, that's correct."
REJECT = "No, that's not right."

# W2 window geometry (bd polyglot-pdf-kxkw), mirrored from the LANDED client
# constants WebFormConnection.VALIDATOR_WINDOW_SIZE / _STRIDE
# (webFormConnection.ts:264-265): window k covers schema-field-order indices
# [k*stride, k*stride+size).
WEBFORM_VALIDATOR_WINDOW_SIZE = 20
WEBFORM_VALIDATOR_WINDOW_STRIDE = 10

# The DEMO 20-question plan: 12 client-info + 5 reasons + 3 living-situation fields
# from the demo schema, in schema order, with realistic FICTIONAL answers
# (no real PII). "wrong" is the unhappy path's first (rejected) value.
DEMO_QUESTIONS = [
    {"field_id": "firstName", "say": "My first name is Maria.",
     "wrong": "My first name is Mario."},
    {"field_id": "middleName", "say": "My middle name is Elena.",
     "wrong": "My middle name is Elaine."},
    {"field_id": "lastName", "say": "My last name is Vasquez.",
     "wrong": "My last name is Vargas."},
    {"field_id": "preferredName", "say": "Please call me Mari.",
     "wrong": "Please call me Ria."},
    {"field_id": "pronouns", "say": "My pronouns are she her.",
     "wrong": "My pronouns are they them."},
    {"field_id": "dob",
     "say": "I was born on March fourteenth, nineteen eighty eight.",
     "wrong": "I was born on May fourteenth, nineteen eighty eight."},
    {"field_id": "age", "say": "I am thirty eight years old.",
     "wrong": "I am thirty five years old."},
    {"field_id": "genderIdentity", "say": "Cisgender female.",
     "wrong": "Non binary."},
    {"field_id": "sexualOrientation", "say": "I am heterosexual.",
     "wrong": "I am bisexual."},
    {"field_id": "maritalStatus", "say": "I am married.",
     "wrong": "I am single."},
    {"field_id": "partnerSpouseName",
     "say": "My spouse's name is Daniel Vasquez.",
     "wrong": "My spouse's name is David Vasquez."},
    {"field_id": "legalCustodian", "say": "I do not have a legal custodian.",
     "wrong": "My legal custodian is my mother."},
    {"field_id": "mandatedBy", "say": "I was not mandated by anyone, I came voluntarily.",
     "wrong": "I was mandated by the court."},
    {"field_id": "otherReason", "say": "I have been feeling anxious about work.",
     "wrong": "I have been feeling sad about school."},
    {"field_id": "problemStart", "say": "The problems began about two years ago.",
     "wrong": "The problems began about two months ago."},
    {"field_id": "desiredChanges",
     "say": "I want to manage my anxiety better and sleep through the night.",
     "wrong": "I want to stop arguing with my coworkers."},
    {"field_id": "strengths",
     "say": "I am persistent and I have a supportive family.",
     "wrong": "I am creative and I have a good sense of humor."},
    {"field_id": "primaryHousehold",
     "say": "I live with my spouse and our daughter.",
     "wrong": "I live alone."},
    {"field_id": "householdMembers",
     "say": "There are three people in my household.",
     "wrong": "There are five people in my household."},
    {"field_id": "member1_name",
     "say": "The first household member is Daniel Vasquez.",
     "wrong": "The first household member is David Vasquez."},
]

# The REAL I-90 question plan (bd polyglot-pdf-jnjj.24): the first 3 sections of
# form-kits/i-90/schema.json -- Part 1 "Information About You" (sec 1), the mailing
# address (sec 2), and the physical address (sec 3). FICTIONAL answers (no real PII).
# spoken_name is the natural phrasing the model asks by. The plan scripts EVERY
# field that is visible in a section given the scripted conditional answers, in
# SCHEMA ORDER, so the section-reset SI's field list and the next-field hint never
# contradict -- otherwise the model could ask for an SI-listed field the plan never
# answers and stall the run (fresh-eyes for this bead):
#   - the name-change radio (p1_checkbox4) is answered "no", so the show_if
#     previous-name fields (p1_line5a/b/c) stay HIDDEN and are correctly NOT scripted;
#   - each unit-type radio (p1_unit_type6c/7b) IS answered, which makes its show_if
#     apt-number field (p1_line6c/7b_aptsteflrnumber) VISIBLE -- so that apt-number
#     field IS scripted (a real apartment filer fills it);
#   - the always-visible optional province/postalcode fields are scripted too, with
#     a US-filer "not applicable" answer, so no visible field is left unanswered.
I90_QUESTIONS = [
    # --- Section 1: Part 1 - Information About You ---
    # Answer the A-Number as BARE DIGITS (no "A" prefix): the a_number A-strip
    # normalizer is currently broken (bd polyglot-pdf-cn0e -- it reads top-level
    # format_preset but the schema nests it under validation.format_preset), so an
    # "A..."-prefixed answer fails the ^\d{7,9}$ pattern and adds validation noise to
    # the cost measurement. Bare digits validate cleanly today; revert to a natural
    # "A12345678" phrasing once cn0e lands.
    {"field_id": "a_number", "say": "My alien registration number is one two three four five six seven eight.",
     "wrong": "My alien registration number is eight seven six five four three two one."},
    # USCIS online account number is EXACTLY 12 digits (the field's min/max_length).
    # The old 10-digit fixture was itself invalid and would fail length even with
    # clean transcription (bd polyglot-pdf-jnjj.40 -- the harness answer, not just
    # the model, was wrong on this field).
    {"field_id": "uscis_account", "say": "My USCIS online account number is 1 2 3 4 5 6 7 8 9 0 1 2.",
     "wrong": "My USCIS online account number is 9 8 7 6 5 4 3 2 1 0 9 8."},
    {"field_id": "family_name", "say": "My current family name is Vasquez.",
     "wrong": "My current family name is Vargas."},
    {"field_id": "given_name", "say": "My current given name is Maria.",
     "wrong": "My current given name is Mario."},
    {"field_id": "middle_name", "say": "My current middle name is Elena.",
     "wrong": "My current middle name is Elaine."},
    {"field_id": "name_changed", "say": "No, my name has not changed.",
     "wrong": "Yes, my name has changed."},
    # --- Section 2: mailing address ---
    {"field_id": "mail_in_care_of", "say": "In care of Daniel Vasquez.",
     "wrong": "In care of David Vasquez."},
    {"field_id": "mail_street", "say": "Twelve thirty four Maple Street.",
     "wrong": "Fifty six seventy eight Oak Street."},
    {"field_id": "mail_unit_type", "say": "Apartment.",
     "wrong": "Suite."},
    # apt-number is show_if (unit_type is_not_empty) -- now visible, so scripted.
    {"field_id": "mail_unit_number", "say": "Apartment number twelve B.",
     "wrong": "Apartment number fourteen C."},
    {"field_id": "mail_city", "say": "My mailing city is Austin.",
     "wrong": "My mailing city is Houston."},
    {"field_id": "mail_state", "say": "Texas.",
     "wrong": "Florida."},
    {"field_id": "mail_zip", "say": "My mailing zip code is seven three seven zero one.",
     "wrong": "My mailing zip code is seven seven zero zero one."},
    {"field_id": "mail_province", "say": "I do not have a province, I am in the United States.",
     "wrong": "My province is Ontario."},
    {"field_id": "mail_postal_code", "say": "I do not have a postal code, I am in the United States.",
     "wrong": "My postal code is K1A 0B1."},
    {"field_id": "mail_country", "say": "United States.",
     "wrong": "Canada."},
    # --- Section 3: physical address (schema order: ...zipcode, province, postalcode, country) ---
    {"field_id": "phys_street", "say": "Twelve thirty four Maple Street.",
     "wrong": "Ninety nine Pine Avenue."},
    {"field_id": "phys_unit_type", "say": "Apartment.",
     "wrong": "Floor."},
    {"field_id": "phys_unit_number", "say": "Apartment number twelve B.",
     "wrong": "Apartment number fifteen D."},
    {"field_id": "phys_city", "say": "My physical city is Austin.",
     "wrong": "My physical city is Dallas."},
    {"field_id": "phys_state", "say": "Texas.",
     "wrong": "Arizona."},
    {"field_id": "phys_zip", "say": "My physical zip code is seven three seven zero one.",
     "wrong": "My physical zip code is eight five zero zero one."},
    {"field_id": "phys_province", "say": "I do not have a province, I am in the United States.",
     "wrong": "My province is Quebec."},
    {"field_id": "phys_postal_code", "say": "I do not have a postal code, I am in the United States.",
     "wrong": "My postal code is K1A 0B1."},
    {"field_id": "phys_country", "say": "United States.",
     "wrong": "Mexico."},
    # --- Section 4: Part 1.4 Additional Information (bd polyglot-pdf-ctu8) ---
    # Added to take the plan past 30 questions so a 30-question CONTINUOUS run
    # (the ctu8 candidate arm) fits inside it. The WHOLE 9-field section is
    # scripted (no field skipped) to keep the every-visible-field invariant for
    # the section-reset arms; none of these fields is show_if-conditional.
    # Same fictional Maria Vasquez persona (no real PII).
    {"field_id": "sex", "say": "I am female.",
     "wrong": "I am male."},
    {"field_id": "date_of_birth", "say": "My date of birth is March fifth, nineteen ninety.",
     "wrong": "My date of birth is April sixth, nineteen ninety one."},
    {"field_id": "city_of_birth", "say": "I was born in Guadalajara.",
     "wrong": "I was born in Monterrey."},
    {"field_id": "country_of_birth", "say": "My country of birth is Mexico.",
     "wrong": "My country of birth is Guatemala."},
    {"field_id": "mother_given_name", "say": "My mother's given name is Rosa.",
     "wrong": "My mother's given name is Rita."},
    {"field_id": "father_given_name", "say": "My father's given name is Carlos.",
     "wrong": "My father's given name is Miguel."},
    # Class of admission is a 3-character code (help.instructions); IR6 is a real
    # LPR category, spoken letter-by-letter so gTTS renders it cleanly.
    {"field_id": "class_of_admission", "say": "My class of admission is I R six.",
     "wrong": "My class of admission is C R one."},
    {"field_id": "date_of_admission", "say": "My date of admission was June tenth, twenty fifteen.",
     "wrong": "My date of admission was July ninth, twenty sixteen."},
    {"field_id": "ssn", "say": "My social security number is one two three four five six seven eight nine.",
     "wrong": "My social security number is nine eight seven six five four three two one."},
]

# G3 fill-accuracy scoring (bd polyglot-pdf-jnjj.7). The EXPECTED canonical value
# each field should hold after a correct fill -- the answer extracted from the
# question's "say" prompt (NOT the spoken sentence). Scoring normalizes both the
# model-written value and this expected value (see _canon_value) before comparing,
# so "Apartment" vs "apartment" or "737 01" vs "73701" match. Keyed by field_id;
# any I90 field absent here is scored leniently (non-empty == filled) and flagged.
I90_EXPECTED = {
    "a_number": "12345678",
    "uscis_account": "123456789012",
    "family_name": "Vasquez",
    "given_name": "Maria",
    "middle_name": "Elena",
    # Radio/select fields store the CANONICAL option VALUE -- that is what the
    # frontend writes and what get_form_state returns. Scoring against the spoken
    # label would mark a CORRECT structured fill as wrong (the first-draft fixture
    # bug). NOTE the option-value VOCABULARY migrated once already: pre-v2 kits
    # stored widget ids / state codes ("P1_checkbox4[1]", "TX"); the v2 slug
    # migration (PR #333) re-minted them to semantic slugs ("apartment", "texas").
    # Runs recorded BEFORE that migration were correctly scored against the old
    # canon; this table now holds the CURRENT kit's slugs, and
    # _assert_expected_canon_matches_schema (called at startup) fails loudly if
    # the kit's option vocabulary drifts again (bd jnjj.7 -- the stale canon
    # silently under-scored the 2026-07-11 baseline arm by ~5 fields).
    "name_changed": "no",  # "No, name has not changed"
    "mail_in_care_of": "Daniel Vasquez",
    "mail_street": "1234 Maple Street",
    "mail_unit_type": "apt",
    "mail_unit_number": "12B",
    "mail_city": "Austin",
    "mail_state": "TX",                    # select stores the option slug
    "mail_zip": "73701",
    "mail_province": "",
    "mail_postal_code": "",
    "mail_country": ["United States", "USA"],
    "phys_street": "1234 Maple Street",
    "phys_unit_type": "apt",
    "phys_unit_number": "12B",
    "phys_city": "Austin",
    "phys_state": "TX",                    # select stores the option slug
    "phys_zip": "73701",
    "phys_province": "",
    "phys_postal_code": "",
    "phys_country": ["United States", "USA"],
    # Section 4 (Part 1.4 Additional Information, bd polyglot-pdf-ctu8).
    "sex": "female",                     # radio stores the option slug
    "date_of_birth": "03/05/1990",          # MM/DD/YYYY (validation.hint)
    "city_of_birth": "Guadalajara",
    "country_of_birth": "Mexico",
    "mother_given_name": "Rosa",
    "father_given_name": "Carlos",
    "class_of_admission": "IR6",
    "date_of_admission": "06/10/2015",
    "ssn": "123456789",
}

_WORD_DIGITS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
}


def _canon_value(v) -> str:
    """Canonicalize a field value for fill-accuracy comparison (bd jnjj.7).

    Lowercase, map SINGLE spelled-out digits (zero-nine) to numerals, strip ALL
    non-alphanumerics. So "73701"/"737 01", "Apartment"/"apartment", "12 B"/"12-B"
    all collapse to the same key. Deliberately lossy -- it scores whether the right
    DATA landed, not punctuation/format (format is the normalizer layer's job, not
    G3's). NOTE: only SINGLE-digit words map (not "twelve"/"thirty") -- the model
    transcribes spoken multi-digit numbers to numerals itself before writing the
    field, so I90_EXPECTED holds the numeral form the model actually writes
    ("1234 Maple Street", "12B"); a spelled-out write would correctly score as a
    miss (the model failed to transcribe)."""
    if v is None:
        return ""
    s = str(v).strip().lower()
    toks = [_WORD_DIGITS.get(t, t) for t in re.split(r"\s+", s) if t]
    joined = "".join(toks)
    return re.sub(r"[^a-z0-9]", "", joined)


def field_write_record(arguments, resp) -> dict:
    """What one update_form_fields call wrote: the field id and value the
    model SENT, and what the handler applied and STORED (its applied_fields /
    stored_values echo; empty when the write was rejected). Sim runs record
    one per call on the generation that made it, so a wrong confirmed value
    can be traced to a mis-heard write, a rejected write or a missing one."""
    args = arguments if isinstance(arguments, dict) else {}
    r = resp if isinstance(resp, dict) else {}
    return {"field_id": args.get("field_id"),
            "sent": _jsonable(args.get("value")),
            "success": r.get("success"),
            "applied_fields": _jsonable(list(r.get("applied_fields") or [])),
            "stored_values": _jsonable(dict(r.get("stored_values") or {}))}


def _jsonable(obj):
    """Best-effort JSON-safe copy for the debug artifact (bd jnjj.39). Tool args /
    responses are plain dicts/strings in practice, but a stray non-serializable
    value (e.g. a sentinel) must never crash the debug write -- coerce it to its
    repr rather than raising."""
    try:
        json.dumps(obj)
        return obj
    except (TypeError, ValueError):
        if isinstance(obj, dict):
            return {str(k): _jsonable(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [_jsonable(v) for v in obj]
        return repr(obj)


def attribute_tools_by_window(tool_io, q_windows):
    """Reliable per-question tool attribution (bd jnjj.39 criterion 2).

    The legacy per_question_tools stamps each async tool call with the loop's
    mutable current_q, which under-attributes when calls land after the loop moved
    on. Instead, bucket each captured tool call by which question's TIME WINDOW
    (t_start..t_end of that question's turns) its timestamp falls in. Calls before
    q1's window (e.g. greeting) bucket to q0. Returns {q: [tool_names...]}."""
    return {q: [r["tool"] for r in recs]
            for q, recs in _attribute_records_by_window(tool_io, q_windows).items()}


def _attribute_records_by_window(tool_io, q_windows):
    """Bucket each tool-I/O RECORD (not just its name) by question time window.

    Shared by the tool-name attribution above and the per-question tool_io in the
    debug artifact, so the two are ALWAYS consistent: a call attributed to qN by
    tools_reliable appears in qN's tool_io with its args/response (Codex PR #246 --
    a strict in-window filter previously pushed a late call's args/response to
    out_of_window even though tools_reliable claimed qN owned it). A call that lands
    after a window closes attributes to the last window it passed; one before q1's
    window buckets to q0. Returns {str(q): [record, ...]}."""
    out: dict[str, list[dict]] = {}
    for rec in tool_io:
        ts = rec["ts"]
        q = 0
        for w in q_windows:
            if w["t_start"] <= ts <= w["t_end"]:
                q = w["q"]
                break
            if ts > w["t_end"]:
                q = w["q"]  # after this window's end, before the next starts
        out.setdefault(str(q), []).append(rec)
    return out


def _assert_expected_canon_matches_schema(schema_fields: dict, expected: dict) -> None:
    """Fail LOUDLY at startup if the expected canon drifted from the kit.

    The i-90 option-value vocabulary migrated once already (widget ids ->
    semantic slugs, PR #333) and the stale I90_EXPECTED silently under-scored
    a whole arm (bd jnjj.7). For every expected value on an option-bearing
    field, require it to be one of the field's CURRENT option values, so the
    next vocabulary migration aborts the run instead of corrupting the data."""
    problems = []
    for fid, exp in expected.items():
        f = schema_fields.get(fid)
        if not f:
            # A canon entry keyed on a field the kit no longer HAS is drift
            # too (a deleted/renamed field), not just a re-mapped option
            # vocabulary (fresh-eyes on this bead).
            problems.append(f"{fid}: keyed in expected but absent from the schema")
            continue
        # Mirror _hint_for's vocabulary read (options OR allowed_values) so a
        # field expressing its choices via allowed_values is guarded too
        # (outer review on this bead).
        raw_opts = f.get("options") or f.get("allowed_values") or []
        opts = [o.get("value") if isinstance(o, dict) else o for o in raw_opts]
        opts = [o for o in opts if o is not None]
        if not opts:
            continue
        vals = exp if isinstance(exp, (list, tuple)) else [exp]
        for v in vals:
            if v != "" and v not in opts:
                problems.append(f"{fid}: expected {v!r} not in options {opts}")
    if problems:
        raise SystemExit(
            "I90_EXPECTED canon has drifted from the kit schema (option-value "
            "vocabulary changed?). Fix the table before running -- a stale "
            "canon silently mis-scores fill accuracy:\n  " + "\n  ".join(problems))


def value_matches_expected(written, exp, is_checkbox: bool = False) -> bool:
    """The strict key's comparison for one field (exp is not None).

    "" = correct to leave blank; for a CHECKBOX decline an explicit false-ish
    write is the same correct end state (the box is unchecked), and only a
    truthy write is wrong (E1 finding: the model sometimes CHECKS a declined
    checkbox). A list/tuple = any-of: fields with several equally-correct
    renderings (a country written "United States" OR "USA"). Else exact,
    through _canon_value."""
    if exp == "":
        canon = _canon_value(written)
        return canon == "" or (is_checkbox
                               and canon in ("false", "unchecked", "no", "0"))
    if isinstance(exp, (list, tuple)):
        return _canon_value(written) in {_canon_value(e) for e in exp}
    return _canon_value(written) == _canon_value(exp)


def score_fill_accuracy(client, plan, expected) -> dict:
    """Per-field fill correctness for one arm (bd jnjj.7 / G3).

    For each scripted field: did the model write a value that canon-matches the
    expected answer? Returns counts + a per-field detail list. Empty-expected
    fields (US-filer province/postal "not applicable") are correct when the model
    left them blank OR wrote an explicit empty -- the harness scripts a spoken
    "I do not have a province" answer, so a model that correctly declines to fill
    is RIGHT, and a model that invents a value is WRONG."""
    detail = []
    matched = 0
    for q in plan:
        fid = q["field_id"]
        written = client.state.get(fid, {}).get("value")
        exp = expected.get(fid)
        if exp is None:
            ok = written not in (None, "")  # lenient: unknown field, count as filled
            scored = "lenient"
        else:
            is_checkbox = (client.schema_fields.get(fid) or {}).get("type") == "checkbox"
            ok = value_matches_expected(written, exp, is_checkbox)
            scored = ("expect-empty" if exp == ""
                      else "any-of" if isinstance(exp, (list, tuple))
                      else "exact")
        matched += 1 if ok else 0
        detail.append({"field_id": fid, "expected": exp, "written": written,
                       "ok": ok, "scored": scored})
    return {"matched": matched, "total": len(plan),
            "accuracy": round(matched / len(plan), 4) if plan else 0.0,
            "detail": detail}


# --schema registry: source path + matching question plan. Default is "demo" for
# back-compat with the pre-jnjj.24 callers; "i90" is the production-faithful set.
# --------------------------------------------------------------------- W-7
# IRS Form W-7 (ITIN application), bd polyglot-pdf-89mt. The deployed demo kit
# and the shortest real form we ship -- 53 fields, of which 44 survive the
# certification denylist (the "Acceptance Agent's Use ONLY" block is never
# fillable, bd polyglot-pdf-oagt) and 19 are conditional.
#
# THE PERSONA IS DELIBERATE: a nonresident alien filing a U.S. federal return
# (reason "b"), which is the most common real W-7 case AND the one that avoids
# the conditional branches -- no treaty article (a/f), no U.S.-person
# relationship (d/e), no prior ITIN (6f), no college block (6g). A persona that
# tripped those branches would measure a longer form, not a typical session, and
# the per-question number is the point.
#
# The "wrong" values are plausible MIS-HEARINGS, not arbitrary different values:
# Reyes/Reyna, Guatemala/Guatemala City, 03/14/1990 vs 03/04/1990. An
# implausible wrong answer measures a correction the model would never actually
# need to make.
W7_QUESTIONS = [
    # --- Application type + reason ---
    {"field_id": "application_type",
     "say": "I am applying for a new ITIN.",
     "wrong": "I am renewing an existing ITIN."},
    {"field_id": "reason",
     "say": "I am a nonresident alien filing a U.S. federal tax return.",
     "wrong": "I am a U.S. resident alien filing a return."},
    # --- Name ---
    {"field_id": "name_1a_first", "say": "My first name is Ana, spelled A - N - A.",
     "wrong": "My first name is Anna, spelled A - N - N - A."},
    {"field_id": "name_1a_middle", "say": "My middle name is Lucia, spelled L - U - C - I - A.",
     "wrong": "My middle name is Lucy, spelled L - U - C - Y."},
    {"field_id": "name_1a_last", "say": "My last name is Reyes, spelled R - E - Y - E - S.",
     "wrong": "My last name is Reyna, spelled R - E - Y - N - A."},
    # --- Mailing address ---
    {"field_id": "mailing_street",
     "say": "My street address is 418 Willow Street, apartment 2B.",
     "wrong": "My street address is 480 Willow Street, apartment 2D."},
    {"field_id": "mailing_city_state_country",
     "say": "Springfield, Oregon, United States, 97477.",
     "wrong": "Springfield, Oregon, United States, 97747."},
    # --- Foreign address ---
    {"field_id": "foreign_street",
     "say": "My foreign address is 12 Avenida Central.",
     "wrong": "My foreign address is 20 Avenida Central."},
    {"field_id": "foreign_city_state_country",
     "say": "Quetzaltenango, Guatemala.",
     "wrong": "Guatemala City, Guatemala."},
    # --- Birth ---
    {"field_id": "date_of_birth", "say": "I was born on March 14th, 1990.",
     "wrong": "I was born on March 4th, 1990."},
    {"field_id": "country_of_birth", "say": "I was born in Guatemala.",
     "wrong": "I was born in Guatemala City."},
    {"field_id": "city_state_of_birth", "say": "I was born in Quetzaltenango.",
     "wrong": "I was born in Quetzaltenango, Mexico."},
    {"field_id": "sex", "say": "Female.", "wrong": "Male."},
    # --- Citizenship / foreign tax id / visa ---
    {"field_id": "countries_of_citizenship", "say": "I am a citizen of Guatemala.",
     "wrong": "I am a citizen of Honduras."},
    {"field_id": "foreign_tax_id_number",
     "say": "My foreign tax I.D. number is 2 4 9 8 1 7 3 6.",
     "wrong": "My foreign tax I.D. number is 2 4 9 8 1 7 3 8."},
    {"field_id": "us_visa_type_number_expiration",
     "say": "I do not have a U.S. visa.",
     "wrong": "I have a B2 visa."},
    # --- Identification document ---
    {"field_id": "id_document_type", "say": "I am submitting my passport.",
     "wrong": "I am submitting my driver's license."},
    {"field_id": "id_document_issued_by",
     "say": "It was issued by Guatemala.",
     "wrong": "It was issued by Guatemala City."},
    {"field_id": "id_document_number",
     "say": "The passport number is 1 0 4 7 2 2 8 5.",
     "wrong": "The passport number is 1 0 4 7 2 2 8 6."},
    {"field_id": "id_document_expiration_date",
     "say": "It expires on August 30th, 2029.",
     "wrong": "It expires on August 13th, 2029."},
    {"field_id": "date_of_entry_us",
     "say": "I entered the United States on 06/11/2023.",
     "wrong": "I entered the United States on 06/01/2023."},
    # --- Prior ITIN (answered NO, which closes the 6f branch) ---
    {"field_id": "previously_received_itin_or_irsn",
     "say": "No, I have never received an ITIN or an IRSN.",
     "wrong": "Yes, I received one before."},
]

# STRICT answer key for the W-7 plan (bd polyglot-pdf-r3ham.14). Without it
# every W-7 field scored LENIENT (any non-empty write == correct), which hid a
# spelled "Ana, A N A" stored as "Anna" on both 3.8 and 2.5. The persona is
# still chosen for COST realism (bd 89mt), so read accuracy from these runs as
# "did the scripted answer land", not as coverage of the form's branches.
# Values are what a correct fill STORES: option slugs for radio/checkbox
# fields (guarded at startup by _assert_expected_canon_matches_schema), and
# text compared through _canon_value (case/punctuation-insensitive). A list
# means any-of. Every W7_QUESTIONS field must have a key here (pinned by
# backend/tests/unit/test_measure_harness_w7_expected.py).
W7_EXPECTED: dict = {
    "application_type": "apply_new_itin",
    "reason": "b_nonresident_alien_return",
    "name_1a_first": "Ana",
    "name_1a_middle": "Lucia",
    "name_1a_last": "Reyes",
    "mailing_street": ["418 Willow Street, Apartment 2B", "418 Willow Street, Apt 2B",
                       "418 Willow St, Apt 2B", "418 Willow Street 2B"],
    "mailing_city_state_country": ["Springfield, Oregon, United States, 97477",
                                   "Springfield, OR, United States, 97477",
                                   "Springfield, Oregon, USA, 97477",
                                   "Springfield, OR, USA, 97477",
                                   "Springfield, Oregon 97477, United States"],
    "foreign_street": "12 Avenida Central",
    "foreign_city_state_country": "Quetzaltenango, Guatemala",
    "date_of_birth": "03/14/1990",
    "country_of_birth": "Guatemala",
    "city_state_of_birth": ["Quetzaltenango", "Quetzaltenango, Guatemala"],
    "sex": "female",
    "countries_of_citizenship": "Guatemala",
    "foreign_tax_id_number": "24981736",
    # Declined ("I do not have a U.S. visa"). An empty value is a correct end
    # state (skip semantics: blank on the PDF, the reviewer sees it) as is an
    # explicit not-applicable marker; a visa VALUE is wrong. Which of these the
    # model SHOULD prefer is open in bd polyglot-pdf-r3ham.12.
    "us_visa_type_number_expiration": ["", "N/A", "NA", "Not Applicable", "None"],
    "id_document_type": "passport",
    "id_document_issued_by": "Guatemala",
    "id_document_number": "10472285",
    "id_document_expiration_date": "08/30/2029",
    "date_of_entry_us": "06/11/2023",
    "previously_received_itin_or_irsn": "no_dont_know",
}

# --------------------------------------------------------------------- I-90 v2
# USCIS Form I-90 (Application to Replace Permanent Resident Card), the second-
# generation form-kit at form-kits/i-90_v2/ (bd polyglot-pdf-2nikx, extending
# the W-7 naive-vs-deployed cost measurement -- bd polyglot-pdf-wiadk, PR #661
# -- to a second real form). 34 sections, 94 fields total.
#
# THE PERSONA IS DELIBERATE: a lawful permanent resident (not a conditional
# resident, not a commuter) whose card was lost, stolen, or destroyed -- the
# single most common reason to file this form, and the one that keeps every
# OTHER reason-branch and every disability/interpreter/preparer branch closed.
# One name, one A-Number, one date of birth, and one address are used
# consistently everywhere they recur (mailing == physical; Part 8's read-only
# name/A-Number header is a pre-populated copy of Part 1, not asked again).
#
# EXCLUDED FIELDS (bd memory option0-filler-manufactures-contradictions: a
# prior auto-generated answer key picked option[0] everywhere and manufactured
# contradictions a validator then flagged -- this plan instead follows the
# schema's OWN show_if/read_only gates, so nothing here contradicts anything
# else). 37 of the 94 fields are excluded, each because the persona's own
# answers close off that branch, mirroring how W7_QUESTIONS above excludes 31
# of W-7's 53 fields (the 7 conditional branches nobody hits on the common
# nonresident-filer path, and the Acceptance-Agent-only block):
#
#   - card_name_family / card_name_given / card_name_middle: shown only when
#     name_changed == "yes" (schema show_if); persona's name never changed.
#   - poe_city_state: shown only when reason_section_a ==
#     "taking_up_commuter_status"; persona's reason is "lost_stolen_destroyed".
#   - reason_section_b: shown only when status ==
#     "conditional_permanent_resident"; persona's status is
#     "lawful_permanent_resident" (Section A applies, not Section B).
#   - accommodation_deaf / accommodation_deaf_language,
#     accommodation_blind / accommodation_blind_detail,
#     accommodation_other / accommodation_other_detail: all six shown only
#     when accommodation_requested == "yes"; persona needs no accommodation.
#   - applicant_interpreter_language: shown only when
#     applicant_reads_english == "used_interpreter"; persona reads English.
#   - applicant_preparer_name: shown only when applicant_used_preparer is
#     checked; persona filed this application without a preparer.
#   - p8_family_name / p8_given_name / p8_middle_name / p8_a_number: schema
#     marks these read_only with no show_if at all -- they are a pre-populated
#     copy of the Part 1 name/A-Number onto the Part 8 continuation page, not
#     a question anyone answers.
#   - the 20 p8_{3,4,5,6,7}_{page,part,item}_number / additional_info fields:
#     Part 8's "Additional Information" is literal extra scratch space for an
#     answer that overflowed its box elsewhere on the form (page/part/item
#     number of the question being continued, plus the continued text). A
#     persona whose answers all fit -- true for every asked field above,
#     since none of them hit a length-overflow -- has nothing to write here.
#     Consistent with the kit editor's own judgment: the interpreter's-full-
#     name/-mailing-address/-contact-information/-signature/-certification
#     and preparer's-full-name/-mailing-address/-contact-information/-
#     signature/-statement sections carry ZERO fields in schema["sections"]
#     (their fields were moved to schema["_ignored_fields"] entirely) --
#     the kit itself already treats the interpreter/preparer paperwork as
#     out of scope for voice-filling; Part 8's scratch space is the same kind
#     of "nothing to say here" as those.
#
# 57 of 94 fields are asked. (A rough "~93" was the planning estimate before
# reading the actual schema; a realistic single-branch persona on a form this
# conditional-heavy asks materially fewer -- same shape as W-7's 22-of-53.)
#
# The "wrong" values are plausible MIS-HEARINGS or misreadings of the SAME
# answer, not arbitrary different values (the W-7 plan's own comment above:
# an implausible wrong answer measures a correction the model would never
# actually need to make).
I90V2_QUESTIONS = [
    # --- Part 1. Information About You ---
    {"field_id": "a_number", "say": "My A-Number is 0 8 7 6 5 4 3 2 1.",
     "wrong": "My A-Number is 0 8 7 6 5 4 3 2 8."},
    # Persona HAS a USCIS online account (bd polyglot-pdf-2nikx methodology
    # note): the original decline phrasing ("I do not have one") wedged a full
    # 57q deployed run -- the live model answered it with update("") instead of
    # skip_field once (nondeterministic; the smoke handled the same decline
    # correctly), the DTI drip never advanced, and 52 questions ran tool-silent
    # ($1.58 of invalid measurement, artifact kept in 2nikx-full). A filled
    # answer removes the fragile early decline; later N/A declines (unit type,
    # province on a US address) stay -- if the model wedges on one of those,
    # the derailment guard below caps the spend and the wedge is REPORTED as a
    # reliability datum, not discarded.
    # No leading zeros (bd polyglot-pdf-2nikx debug run 20260828T...): gTTS
    # "0 0 9 4 4..." was TRANSCRIBED by the live model as "OON 9447312586" --
    # the fused hearing produced an 11-digit value, the strict ^[0-9]{12}$
    # validation rejected it, and the scripted session desynced one-behind for
    # the rest of the form (a real user would just repeat the number; the
    # script cannot). Digits that start with a clear non-zero survive ASR.
    {"field_id": "uscis_account",
     "say": "My USCIS online account number is 9 4 4 7 3 1 2 5 8 6 0 2.",
     "wrong": "My USCIS online account number is 1 2 3 4 5 6 7 8 9 0 1 2."},
    # --- Your Full Name ---
    {"field_id": "family_name", "say": "My last name is Torres, spelled T - O - R - R - E - S.",
     "wrong": "My last name is Torrez, spelled T - O - R - R - E - Z."},
    {"field_id": "given_name", "say": "My first name is Elena, spelled E - L - E - N - A.",
     "wrong": "My first name is Helena, spelled H - E - L - E - N - A."},
    {"field_id": "middle_name", "say": "My middle name is Marisol, spelled M - A - R - I - S - O - L.",
     "wrong": "My middle name is Maritza, spelled M - A - R - I - T - Z - A."},
    {"field_id": "name_changed",
     "say": "No, my name has not legally changed since my card was issued.",
     "wrong": "Yes, my name has legally changed."},
    # --- Mailing Address ---
    {"field_id": "mail_in_care_of",
     "say": "No one else needs to be listed for my mail.",
     "wrong": "Care of my neighbor, Carla Ruiz."},
    {"field_id": "mail_street", "say": "My street address is 2140 Elmwood Drive.",
     "wrong": "My street address is 2140 Elmhurst Drive."},
    {"field_id": "mail_unit_type", "say": "I do not have an apartment, suite, or floor.",
     "wrong": "Apartment."},
    {"field_id": "mail_unit_number", "say": "There is no unit number.",
     "wrong": "Unit 4B."},
    {"field_id": "mail_city", "say": "The city is Portland.",
     "wrong": "The city is Portsmouth."},
    {"field_id": "mail_state", "say": "The state is Oregon.",
     "wrong": "The state is Ohio."},
    {"field_id": "mail_zip", "say": "The ZIP code is 9 7 2 0 3.",
     "wrong": "The ZIP code is 9 7 2 0 8."},
    {"field_id": "mail_province", "say": "There is no province, that's not applicable.",
     "wrong": "The province is Ontario."},
    {"field_id": "mail_postal_code", "say": "There is no postal code, that's not applicable.",
     "wrong": "The postal code is A1A 1A1."},
    {"field_id": "mail_country", "say": "The country is the United States.",
     "wrong": "The country is Canada."},
    # --- Physical Address (same as mailing) ---
    {"field_id": "phys_street", "say": "My physical address is the same, 2140 Elmwood Drive.",
     "wrong": "My physical address is 2140 Elmhurst Drive."},
    {"field_id": "phys_unit_number", "say": "There is no unit number.",
     "wrong": "Unit 4B."},
    {"field_id": "phys_city", "say": "The city is Portland.",
     "wrong": "The city is Portsmouth."},
    {"field_id": "phys_state", "say": "The state is Oregon.",
     "wrong": "The state is Ohio."},
    {"field_id": "phys_zip", "say": "The ZIP code is 9 7 2 0 3.",
     "wrong": "The ZIP code is 9 7 2 0 8."},
    {"field_id": "phys_province", "say": "There is no province, that's not applicable.",
     "wrong": "The province is Ontario."},
    {"field_id": "phys_postal_code", "say": "There is no postal code, that's not applicable.",
     "wrong": "The postal code is A1A 1A1."},
    {"field_id": "phys_country", "say": "The country is the United States.",
     "wrong": "The country is Canada."},
    {"field_id": "phys_unit_type", "say": "I do not have an apartment, suite, or floor.",
     "wrong": "Apartment."},
    # --- Additional Information (Part 1, continued) ---
    {"field_id": "sex", "say": "Female.", "wrong": "Male."},
    {"field_id": "date_of_birth", "say": "I was born on June 3rd, 1985.",
     "wrong": "I was born on June 13th, 1985."},
    {"field_id": "city_of_birth", "say": "I was born in Cebu City.",
     "wrong": "I was born in Quezon City."},
    {"field_id": "country_of_birth", "say": "I was born in the Philippines.",
     "wrong": "I was born in Indonesia."},
    {"field_id": "mother_given_name", "say": "My mother's first name is Corazon, spelled C - O - R - A - Z - O - N.",
     "wrong": "My mother's first name is Consuelo, spelled C - O - N - S - U - E - L - O."},
    {"field_id": "father_given_name", "say": "My father's first name is Ramon, spelled R - A - M - O - N.",
     "wrong": "My father's first name is Raymond, spelled R - A - Y - M - O - N - D."},
    {"field_id": "class_of_admission", "say": "My class of admission is I R 1.",
     "wrong": "My class of admission is I R 2."},
    {"field_id": "date_of_admission", "say": "I was admitted on August 15th, 2012.",
     "wrong": "I was admitted on August 5th, 2012."},
    {"field_id": "ssn", "say": "My Social Security Number is 1 2 3 4 5 6 7 8 9.",
     "wrong": "My Social Security Number is 1 2 3 4 5 6 7 8 6."},
    # --- Part 2. Application Type ---
    {"field_id": "status", "say": "I am a lawful permanent resident.",
     "wrong": "I am a conditional permanent resident."},
    # --- Section A. Reason for Application ---
    {"field_id": "reason_section_a",
     "say": "My previous card has been lost, stolen, or destroyed.",
     "wrong": "My existing card has been mutilated."},
    # --- Part 3. Processing Information ---
    {"field_id": "p3_location_applied",
     "say": "I applied at the U.S. Embassy in Manila, Philippines.",
     "wrong": "I applied at the U.S. Consulate in Cebu, Philippines."},
    {"field_id": "p3_location_issued",
     "say": "My immigrant visa was issued at the U.S. Embassy in Manila, Philippines.",
     "wrong": "My immigrant visa was issued at the U.S. Embassy in Manado, Indonesia."},
    {"field_id": "p3_destination",
     "say": "My destination in the United States was Portland, Oregon.",
     "wrong": "My destination in the United States was Portland, Maine."},
    {"field_id": "p3_poe_city_state",
     "say": "I was admitted at Portland, Oregon.",
     "wrong": "I was admitted at Seattle, Washington."},
    {"field_id": "p3_removal_proceedings",
     "say": "No, I have never been in exclusion, deportation, or removal proceedings.",
     "wrong": "Yes, I have been in removal proceedings."},
    {"field_id": "p3_abandoned_status",
     "say": "No, I have never abandoned my permanent resident status.",
     "wrong": "Yes, I filed Form I-407 to abandon my status."},
    # --- Biographic Information ---
    {"field_id": "ethnicity", "say": "Not Hispanic or Latino.",
     "wrong": "Hispanic or Latino."},
    {"field_id": "race", "say": "Asian.", "wrong": "White."},
    {"field_id": "height_feet", "say": "5 feet.", "wrong": "6 feet."},
    {"field_id": "height_inches", "say": "4 inches.", "wrong": "6 inches."},
    {"field_id": "weight_digit_1", "say": "The first digit of my weight is 1.",
     "wrong": "The first digit of my weight is 2."},
    {"field_id": "weight_digit_2", "say": "The second digit of my weight is 2.",
     "wrong": "The second digit of my weight is 3."},
    {"field_id": "weight_digit_3", "say": "The third digit of my weight is 8.",
     "wrong": "The third digit of my weight is 9."},
    {"field_id": "eye_color", "say": "Brown.", "wrong": "Hazel."},
    {"field_id": "hair_color", "say": "Black.", "wrong": "Brown."},
    # --- Part 4. Accommodations ---
    {"field_id": "accommodation_requested",
     "say": "No, I am not requesting any accommodation.",
     "wrong": "Yes, I need an accommodation."},
    # --- Part 5. Applicant's Statement ---
    {"field_id": "applicant_reads_english",
     "say": "I can read and understand English myself.",
     "wrong": "I used an interpreter."},
    {"field_id": "applicant_used_preparer",
     "say": "No, I filled out this application myself without a preparer.",
     "wrong": "Yes, a preparer filled this out for me."},
    # --- Applicant's Contact Information ---
    {"field_id": "applicant_daytime_phone",
     "say": "My daytime phone number is 5 0 3, 5 5 5, 0 1 8 4.",
     "wrong": "My daytime phone number is 5 0 3, 5 5 5, 0 1 8 9."},
    {"field_id": "applicant_mobile_phone",
     "say": "My mobile phone number is 5 0 3, 5 5 5, 0 2 9 7.",
     "wrong": "My mobile phone number is 5 0 3, 5 5 5, 0 2 9 2."},
    {"field_id": "applicant_email",
     "say": "My email address is elena dot torres 85 at gmail dot com.",
     "wrong": "My email address is elena dot torres 58 at gmail dot com."},
]

# STRICT answer key for the I-90 v2 plan (bd polyglot-pdf-ya4vi.1), same
# encoding as W7_EXPECTED: option slugs for radio/select/checkbox_group fields
# (guarded at startup by _assert_expected_canon_matches_schema), text compared
# through _canon_value, a list means any-of, "" means the declined-optional end
# state (blank, or an unchecked checkbox). Every I90V2_QUESTIONS field has a
# key (pinned by the persona drift test in test_sim_user_actor.py). Read the
# scripted run's accuracy against this as "did the answer land", not as coverage
# of the form's branches (the persona is chosen for cost realism).
_I90V2_US_COUNTRY = ["United States", "USA", "United States of America"]
_I90V2_MANILA = ["U.S. Embassy in Manila, Philippines",
                 "U.S. Embassy, Manila, Philippines",
                 "US Embassy in Manila, Philippines",
                 "U.S. Embassy Manila, Philippines",
                 "Manila, Philippines"]
I90V2_EXPECTED: dict = {
    # USCIS pads 8-digit A-Numbers to 9 with a leading zero; both are the
    # same number, so a fill that drops the zero is correct, not a miss.
    "a_number": ["087654321", "87654321"],
    "uscis_account": "944731258602",
    "family_name": "Torres",
    "given_name": "Elena",
    "middle_name": "Marisol",
    "name_changed": "no",
    "mail_in_care_of": "",
    "mail_street": "2140 Elmwood Drive",
    "mail_unit_type": "",
    "mail_unit_number": "",
    "mail_city": "Portland",
    "mail_state": "OR",
    "mail_zip": "97203",
    "mail_province": "",
    "mail_postal_code": "",
    "mail_country": _I90V2_US_COUNTRY,
    "phys_street": "2140 Elmwood Drive",
    "phys_unit_number": "",
    "phys_city": "Portland",
    "phys_state": "OR",
    "phys_zip": "97203",
    "phys_province": "",
    "phys_postal_code": "",
    "phys_country": _I90V2_US_COUNTRY,
    "phys_unit_type": "",
    "sex": "female",
    "date_of_birth": "06/03/1985",
    "city_of_birth": "Cebu City",
    "country_of_birth": "Philippines",
    "mother_given_name": "Corazon",
    "father_given_name": "Ramon",
    "class_of_admission": "IR1",
    "date_of_admission": "08/15/2012",
    "ssn": "123456789",
    "status": "lawful_permanent_resident",
    "reason_section_a": "lost_stolen_destroyed",
    "p3_location_applied": _I90V2_MANILA,
    "p3_location_issued": _I90V2_MANILA,
    "p3_destination": "Portland, Oregon",
    "p3_poe_city_state": ["Portland, Oregon", "Portland, OR"],
    "p3_removal_proceedings": "no",
    "p3_abandoned_status": "no",
    "ethnicity": "not_hispanic_or_latino",
    "race": "asian",
    "height_feet": "5",
    "height_inches": "4",
    "weight_digit_1": "1",
    "weight_digit_2": "2",
    "weight_digit_3": "8",
    "eye_color": "brown",
    "hair_color": "black",
    "accommodation_requested": "no",
    "applicant_reads_english": "reads_english",
    "applicant_used_preparer": "",
    "applicant_daytime_phone": "503-555-0184",
    "applicant_mobile_phone": "503-555-0297",
    "applicant_email": "elena.torres85@gmail.com",
}

# The 37 fields NOT asked above, kept as a flat module-level list so a test can
# mechanically assert asked (len(I90V2_QUESTIONS)) + excluded (len below) ==
# all 94 schema fields -- see the exclusion rationale in the I90V2_QUESTIONS
# comment block above; every id below is explained there.
I90V2_EXCLUDED = [
    "card_name_family", "card_name_given", "card_name_middle",
    "poe_city_state",
    "reason_section_b",
    "accommodation_deaf", "accommodation_deaf_language",
    "accommodation_blind", "accommodation_blind_detail",
    "accommodation_other", "accommodation_other_detail",
    "applicant_interpreter_language",
    "applicant_preparer_name",
    "p8_family_name", "p8_given_name", "p8_middle_name", "p8_a_number",
    "p8_3_page_number", "p8_3_part_number", "p8_3_item_number", "p8_3_additional_info",
    "p8_4_page_number", "p8_4_part_number", "p8_4_item_number", "p8_4_additional_info",
    "p8_5_page_number", "p8_5_part_number", "p8_5_item_number", "p8_5_additional_info",
    "p8_6_page_number", "p8_6_part_number", "p8_6_item_number", "p8_6_additional_info",
    "p8_7_page_number", "p8_7_part_number", "p8_7_item_number", "p8_7_additional_info",
]

SCHEMAS = {
    "demo": {"path": DEMO_SCHEMA_PATH, "questions": DEMO_QUESTIONS, "expected": {}},
    "i90": {"path": I90_SCHEMA_PATH, "questions": I90_QUESTIONS,
            "expected": I90_EXPECTED},
    "w7": {"path": W7_SCHEMA_PATH, "questions": W7_QUESTIONS,
           "expected": W7_EXPECTED},
    "i90-v2": {"path": I90V2_SCHEMA_PATH, "questions": I90V2_QUESTIONS,
               "expected": I90V2_EXPECTED},
}

CSV_COLUMNS = [
    "question number",
    "audio in tokens", "audio in token cost",
    "audio out tokens", "audio out token cost",
    "text in tokens", "text in token cost",
    "text out tokens", "text out token cost",
    "total tokens", "total cost",
]

# Column contract for the per-turn <base_name>.turns.csv sidecar (bd
# polyglot-pdf-89mt/wiadk). Module-level, like CSV_COLUMNS above, so tests pin
# the shipped shape instead of duplicating the list.
TURNS_CSV_COLUMNS = [
    "turn", "q", "field_id", "label", "stalled", "prompt_tokens",
    "text_in", "audio_in", "text_out", "audio_out",
    "total_tokens", "cost_usd", "cumulative_cost_usd", "latency_s",
]


# ---------------------------------------------------------------- audio cache

# Backoff (seconds) between gTTS attempts. The free gTTS endpoint refuses a
# connection now and then; one refusal must not kill a whole live session.
_GTTS_RETRY_DELAYS_S = (2.0, 5.0, 15.0, 30.0)


def _gtts_mp3(gtts_cls, text: str, gtts_lang: str,
              sleep=time.sleep) -> io.BytesIO:
    """Synthesize `text` with gTTS into an MP3 buffer, retrying transient
    failures with _GTTS_RETRY_DELAYS_S backoff; raises the last error once
    every attempt has failed."""
    from gtts.tts import gTTSError

    attempts = len(_GTTS_RETRY_DELAYS_S) + 1
    for attempt in range(attempts):
        buf = io.BytesIO()
        try:
            gtts_cls(text, lang=gtts_lang).write_to_fp(buf)
        except gTTSError as exc:
            if attempt == attempts - 1:
                raise
            delay = _GTTS_RETRY_DELAYS_S[attempt]
            print(f"    [tts] gTTS failed ({exc}); retry "
                  f"{attempt + 1}/{attempts - 1} in {delay:.0f}s", flush=True)
            sleep(delay)
            continue
        buf.seek(0)
        return buf
    raise AssertionError("unreachable")


def synth_cached(text: str, lang: str = "en") -> bytes:
    """gTTS -> mono PCM16 @ 16 kHz, disk-cached so committed runs are repeatable.

    lang parameterizes the SPOKEN language (the E6 Spanish arm synthesizes the
    persona's answers with lang='es'). English keeps the legacy text-only cache
    key so the whole committed fixture cache stays valid; other languages key
    on lang|text."""
    AUDIO_CACHE.mkdir(parents=True, exist_ok=True)
    key_src = text if lang == "en" else f"{lang}|{text}"
    key = hashlib.sha1(key_src.encode("utf-8")).hexdigest()[:16]
    cached = AUDIO_CACHE / f"{key}.pcm"
    if cached.exists():
        return cached.read_bytes()
    from gtts import gTTS
    import soundfile as sf

    # Harness --lang values are full_form_script phrase keys; a few differ from
    # gTTS's code ("zh" -> "zh-CN"). Cache key stays on the harness lang.
    gtts_lang = {"zh": "zh-CN"}.get(lang, lang)
    buf = _gtts_mp3(gTTS, text, gtts_lang)
    y, sr = sf.read(buf, dtype="float32")
    if y.ndim > 1:
        y = y.mean(axis=1)
    if sr != _AUDIO_RATE:
        n_out = int(len(y) * _AUDIO_RATE / sr)
        y = np.interp(np.linspace(0, len(y), n_out, endpoint=False),
                      np.arange(len(y)), y).astype("float32")
    pcm = (np.clip(y, -1.0, 1.0) * 32767).astype("<i2").tobytes()
    cached.write_bytes(pcm)
    return pcm


async def synth_off_loop(text: str, lang: str = "en") -> bytes:
    """synth_cached, run in a worker thread. A cache miss calls gTTS, whose
    retry backoff sleeps up to 52 s in all; on the event loop that would
    freeze a live session's receive loop and keepalive (bd
    polyglot-pdf-qgw48). Every async caller goes through here."""
    return await asyncio.to_thread(synth_cached, text, lang)


def _pcm_chunks(pcm: bytes) -> list[bytes]:
    n = int(_AUDIO_RATE * (_CHUNK_MS / 1000.0)) * 2
    return [pcm[i:i + n] for i in range(0, len(pcm), n)]


# ------------------------------------------------------------- schema helpers

def load_schema(schema_key: str = "demo") -> dict:
    return json.loads(SCHEMAS[schema_key]["path"].read_text(encoding="utf-8"))


# NAIVE arm marker (bd polyglot-pdf-89mt): the naive baseline is "what would a
# system instruction look like if nobody had ever done any SI-diet work" --
# the full-schema legacy SI (production's own build_form_context_message,
# full form, one session, exactly the unbounded arm's shape) PLUS the form's
# own official booklet text pasted in as reference material, the way a naive
# first implementation might reach for "just give the model everything." This
# is harness-only: ZERO backend/ production code is touched, and the booklet
# is appended AFTER build_form_context_message returns -- production's SI
# builder never sees or knows about the booklet.
NAIVE_SI_MARKER = "OFFICIAL FORM INSTRUCTIONS (reference):"


def naive_si_booklet_suffix(schema: dict) -> str:
    """The literal text appended to the production SI for --arm naive.

    Pulled from schema['form_metadata']['booklet_text'] (the form kit's own
    copy of the IRS/USCIS instruction booklet, when present -- the w7 kit
    carries ~81k chars, bd polyglot-pdf-89mt). Returns '' (no-op suffix) if
    the schema carries no booklet_text, so a naive run against a schema
    without one degrades to the plain full-SI baseline rather than crashing.
    """
    booklet = (schema.get("form_metadata") or {}).get("booklet_text") or ""
    if not booklet:
        return ""
    return f"\n\n{NAIVE_SI_MARKER}\n{booklet}"


def apply_naive_si(si: str, schema: dict) -> str:
    """Append the naive arm's booklet suffix to an already-built SI string.
    Shared by the harness driver and count_naive_si_tokens.py so both measure
    the EXACT same text -- never reimplement this concatenation elsewhere."""
    return si + naive_si_booklet_suffix(schema)


def sections_in_plan(schema: dict, plan: list[dict]) -> list[dict]:
    """Ordered distinct sections covered by the plan, with labels from the schema.

    Label resolution prefers, in order: a field's own `section_label` (the demo
    schema shape), then the schema-root `sections[]` entry's `label` (the I-90 shape
    -- its fields carry no section_label, so without this the SI would announce the
    raw snake_case section_id like "part_1_2_addresses" instead of the production
    "Part 1.2 Mailing Address"; bd polyglot-pdf-jnjj.24 fresh-eyes), then the id.
    """
    by_id = {f["id"]: f for f in schema["fields"]}
    section_labels = {s.get("id"): s.get("label")
                      for s in schema.get("sections", []) if s.get("id")}
    seen: list[dict] = []
    for q in plan:
        f = by_id[q["field_id"]]
        sid = f.get("section_id") or "section-1"
        if not any(s["id"] == sid for s in seen):
            label = f.get("section_label") or section_labels.get(sid) or sid
            seen.append({"id": sid, "label": label, "number": len(seen) + 1})
    return seen


def section_subschema(schema: dict, section_id: str) -> dict:
    """What the production frontend hands the backend per section: that
    section's fields only, same metadata."""
    return {
        "form_metadata": schema.get("form_metadata", {}),
        "fields": [f for f in schema["fields"]
                   if (f.get("section_id") or "section-1") == section_id],
    }


def jit_handshake_schema(sub: dict, section_id: str, section_label: str) -> dict:
    """The JIT-shaped schema the backend synthesizes from a handshake_jit, post-A2
    (bd polyglot-pdf-jnjj.9). Mirrors frontend getJITHandshakePayload +
    websocket_routes' JIT branch: a manifest carrying the full section
    field_id|spoken_name pairs, plus only the FIRST field's full schema in `fields`
    (the rest arrive on demand). This is what build_form_context consumes in JIT
    mode -- so the cost harness's section-reset-jit arm measures the REAL repaired
    JIT SI, not the full per-section dump."""
    section_fields = sub["fields"]
    manifest_fields = [
        {"field_id": f["id"], "spoken_name": f.get("spoken_name", f.get("name", f["id"]))}
        for f in section_fields
    ]
    first_field = section_fields[0] if section_fields else None
    return {
        "source": "web",
        "jit_mode": True,
        "form_metadata": sub.get("form_metadata", {}),
        # JIT mode carries only the first field's full schema; the rest are in the
        # manifest (id|spoken_name) and stream in via the confirm_field drip.
        "fields": [first_field] if first_field else [],
        "manifest": {
            "current_section": {
                "section_id": section_id,
                "section_label": section_label,
                "fields": manifest_fields,
            },
            "previous_sections": [],
            "parts": [{"id": section_id, "order": 1, "label": section_label}],
        },
        "loaded_field_ids": [],
        "parts": [{"id": section_id, "order": 1, "label": section_label}],
    }


def _hint_for(field: dict, order: int) -> str:
    """The frontend's hint format (frontend/src/navigation.ts)."""
    required = ", required" if field.get("required") else ""
    options = field.get("options") or field.get("allowed_values")
    opt = f", options: [{', '.join(map(str, options))}]" if options else ""
    return (f"Next field to fill is #{order}: '{field.get('name', field['id'])}' "
            f"(field_id: '{field['id']}', type: {field.get('type', 'text')}"
            f"{required}{opt})")


# ----------------------------------------------------------- client simulator

class FakeClientWebSocket:
    """Stands in for both the WebSocket and the frontend client: owns the field
    state (the stateless contract's client half) and answers the coordinator's
    synchronous round-trips (get_form_state / get_next_field_hint /
    confirm_field) the way webFormConnection does."""

    def __init__(self, schema: dict, plan: list[dict], dti_mode: bool = False):
        self.schema_fields = {f["id"]: f for f in schema["fields"]}
        self.schema_field_order = [f["id"] for f in schema["fields"]]
        self.plan = plan
        self.active_field_ids: list[str] = [q["field_id"] for q in plan]
        self.state: dict[str, dict] = {}
        self.service: FormFillingService | None = None
        self.first_audio_at: float | None = None
        # Stress-test seams (bd polyglot-pdf-eh1h). pinned_field_id mirrors the
        # frontend's pinField: switch_to_field pins the target so every
        # next-field consumer returns it first until confirmed (a pin on an
        # already-confirmed field is dormant until a value update resets
        # confirmed -- the correction flow). validation_results records every
        # validation_result envelope the harness pushed back to this client;
        # steered markers live per-field in self.state (client-owned marker,
        # mirroring markFieldsSteered). switch_events/skip_events record the
        # coordinator round-trips for seam-latency scoring.
        self.pinned_field_id: str | None = None
        self.validation_results: list[dict] = []
        self.switch_events: list[dict] = []
        self.skip_events: list[dict] = []
        self.sent_messages: list[str] = []
        # name_spellback tool round-trips (bd polyglot-pdf-22h1f wiring, harness
        # fix bd polyglot-pdf-89mt): each entry {ts, request_id, status,
        # value_chars}. value_chars is the length of the CURRENT field's value
        # at ack time -- a proxy for TTS characters actually synthesized by the
        # real client's /api/tts/spellback call, which this fake client never
        # makes (see _handle_spellback docstring). No field VALUE is recorded,
        # matching the real wire contract (never crosses this message).
        self.spellback_events: list[dict] = []
        # W2 (bd polyglot-pdf-kxkw, mirrored bd polyglot-pdf-0cyu): settledness-
        # window indices already sent as validate_windows (mirrors the client's
        # persisted state.validatedWindowIndices). A window index, once sent,
        # never re-fires.
        self.validated_window_indices: set[int] = set()
        # W3 (bd polyglot-pdf-pr3i, mirrored 0cyu): the report-only validator's
        # findings queue (mirrors state.validatorFindingsQueue), deduped by
        # field-id SET, plus the single-flight drain guard (mirrors
        # WebFormConnection.drainInFlight). drain_results records every
        # drain_findings_result this client received (t_enqueue/t_drain_submit/
        # t_drain_result timestamps live on the matching entries below).
        self.validator_findings_queue: list[dict] = []
        self.drain_in_flight: bool = False
        self.drain_results: list[dict] = []
        self.drain_tasks: list = []
        self._pending_drain_rec: dict | None = None
        # validate_windows call records (mirrors ValidationSeam.records) +
        # their async tasks (drained at run end / pre-reconnect, same as the
        # drain_tasks above).
        self.validation_records: list[dict] = []
        self.window_tasks: list = []
        # bd jnjj.39 debug mode: collect the model's OUTPUT transcript chunks (each
        # {"type":"transcript"} message) with a timestamp, joined per-question later
        # by time window. Populated only when start_session was called with
        # send_transcript=True (the --debug path). LOCAL-ONLY -- transcripts are user
        # speech (PHI); the harness is a never-deployed spike.
        self.transcript_chunks: list[dict] = []
        # Per-turn output-audio audit (bd polyglot-pdf-r3ham.1): silent turns,
        # silent-after-tool, missing completion, runaway audio.
        self.audit = TurnAudioAudit()
        # Per-generation PCM / transcript / tool capture for the simulated user
        # (bd polyglot-pdf-tmu0f). None on every scripted run, so the scripted
        # path records nothing extra.
        self.gen_recorder: GenerationRecorder | None = None
        self.spellback_locale = "en-US"
        # DTI (bd polyglot-pdf-jnjj.25): in DTI mode the client owns the schema and
        # supplies the next field's FULL schema on next_field_hint_response, which
        # the backend renders into the confirm_field next_field_guidance. Mirrors the
        # production frontend (webFormConnection.handleGetNextFieldHintRequest +
        # getFieldSchema). Off for the section-reset/JIT arms.
        self.dti_mode = dti_mode
        # GoAway (bd polyglot-pdf-c5t / ctu8): the Vertex Live connection is capped
        # at ~9-10 min and announces the close with a go_away message the backend
        # forwards to the client. Production's frontend pre-emptively reconnects;
        # the continuous arm's driver loop does the same when this flag is set.
        self.go_away_pending = False

    # -- WebSocket surface the backend touches
    async def accept(self):
        return None

    async def close(self, *a, **k):
        return None

    async def send_text(self, _data):
        return None

    async def send_bytes(self, _data: bytes):
        _now = time.monotonic()
        if self.first_audio_at is None:
            self.first_audio_at = _now
        self.audit.audio(len(_data), _now)
        if self.gen_recorder is not None:
            self.gen_recorder.on_audio(_data, _now)

    @staticmethod
    def _same_field_value(a, b) -> bool:
        """Mirror SchemaFormStateManager._sameFieldValue (W4, bd polyglot-pdf-
        ny4s, schemaFormState.ts:277): value-equality for the steered re-arm
        decision. Empty-ish (None/''/all-blank-list) both sides -> same; a
        checkbox-group list compares as an order-INSENSITIVE set (the real
        CheckboxField.handleToggle APPENDS a re-checked value, so a re-checked
        box can land in a different order); everything else compares by ==."""
        def _is_empty(v) -> bool:
            return (v is None or v == ""
                    or (isinstance(v, list) and all(x in (None, "") for x in v)))
        a_empty, b_empty = _is_empty(a), _is_empty(b)
        if a_empty and b_empty:
            return True
        if a_empty != b_empty:
            return False
        if isinstance(a, list) or isinstance(b, list):
            def _clean(v):
                items = v if isinstance(v, list) else [v]
                return sorted(str(x) for x in items if x not in (None, ""))
            return _clean(a) == _clean(b)
        return a == b

    async def send_json(self, msg: dict):
        mtype = msg.get("type")
        self.sent_messages.append(mtype or "?")
        if mtype == "form_updated":
            data = msg.get("data") or {}
            form_state = data.get("form_state") or {}
            for fid, val in form_state.items():
                value = val.get("value") if isinstance(val, dict) else val
                # Apply EMPTY-STRING values too (mirror production, bd w3ic): an
                # optional field the user declines is filled with '' and then
                # confirmed -- the SI instructs exactly that flow. Dropping ''
                # here made that flow unsatisfiable (confirm -> no_value -> the
                # model re-fills '' -> infinite loop; wedged the first 30q
                # continuous run at the optional postal-code field).
                if fid in self.schema_fields and value is not None:
                    entry = self.state.setdefault(fid, {})
                    prior_value = entry.get("value")
                    value_changed = not self._same_field_value(prior_value, value)
                    # A VALUE CHANGE resets confirmed (mirror the frontend's
                    # updateField): the correction flow re-fills a confirmed
                    # field, which must un-confirm it so the pin re-activates
                    # and confirm_field can re-confirm the new value.
                    if value_changed:
                        entry["confirmed"] = False
                    # W4 (bd polyglot-pdf-ny4s): RE-ARM the steered marker on a
                    # genuine value change; carry it forward unchanged on a
                    # same-value re-write (confirm-without-change preserves it,
                    # matching updateField's carrySteered rule -- schemaFormState.
                    # ts:363-365). A same-value re-write is exactly the "both are
                    # intentional" confirm path: no value moved, so the field must
                    # NOT re-enter the validator net (no-nagging guarantee).
                    if value_changed:
                        entry["steered"] = False
                    entry["value"] = value
                    entry.setdefault("confirmed", False)
        elif mtype == "get_form_state":
            rid = msg.get("request_id")
            want = msg.get("field_ids")
            if want:
                snapshot = {fid: {"value": self.state[fid].get("value"),
                                  "confirmed": self.state[fid].get("confirmed", False),
                                  "shown": self.field_shown(fid)}
                            for fid in want if fid in self.state}
            else:
                # A whole-form ask (the secretary's values tail, bd jnjj.45d):
                # production sends EVERY schema field with its `shown` flag --
                # including untouched conditional fields -- so the backend
                # shown_map never defaults a hidden field to shown.
                snapshot = {
                    fid: {"value": self.state.get(fid, {}).get("value"),
                          "confirmed": self.state.get(fid, {}).get("confirmed", False),
                          "shown": self.field_shown(fid)}
                    for fid in self.schema_field_order}
            self._reply(lambda: self.service.handle_form_state_response(rid, snapshot))
        elif mtype == "skip_field":
            self._handle_skip_field(msg)
        elif mtype == "switch_field":
            self._handle_switch_field(msg)
        elif mtype == "spellback":
            self._handle_spellback(msg)
        elif mtype == "validation_result":
            # W3 (bd polyglot-pdf-pr3i, mirrored 0cyu): REPORT-ONLY since W3 --
            # mirror handleValidationResult (webFormConnection.ts:2222-2257).
            # A clean result resolves nothing to enqueue. A result carrying
            # conflicts ENQUEUES them (dedup by field-id set, mirroring
            # enqueueValidatorFindings) and, if the queue GREW, triggers the
            # drain seam -- the steered marker is set ONLY at
            # drain_findings_result (handleDrainFindingsResult), never here.
            conflicts = msg.get("conflicts") or []
            self.validation_results.append(
                {"ts": time.monotonic(), "conflicts": conflicts})
            if conflicts:
                self._enqueue_validator_findings(conflicts)
        elif mtype == "drain_findings_result":
            # W3 mirror (handleDrainFindingsResult, webFormConnection.ts:2295-
            # 2324): the delivered conflicts get the steered marker + are
            # consumed from the queue; undelivered conflicts stay queued.
            self._handle_drain_findings_result(msg)
        elif mtype == "get_next_field_hint":
            rid = msg.get("request_id")
            hint = self.next_hint()
            # DTI: also hand the backend the next field's FULL schema (the client
            # owns it) so it renders into next_field_guidance -- otherwise the DTI
            # model gets no per-field guidance past field 1 and stalls.
            nfs = self.next_field_schema() if self.dti_mode else None
            self._reply(lambda: self.service.handle_next_field_hint_response(rid, hint, nfs))
        elif mtype == "confirm_field":
            rid = msg.get("request_id")
            fid = msg.get("field_id")
            entry = self.state.get(fid)
            value = entry.get("value") if entry else None
            # Mirror the production hasUsableValue gate (webFormConnection, bd
            # w3ic): '' is a legitimate confirmable end state for an OPTIONAL
            # field ("does not apply"); only required fields reject ''.
            f = self.schema_fields.get(fid) or {}
            required = bool((f.get("validation") or {}).get("required"))
            usable = value is not None and (value != "" or not required)
            if usable:
                entry["confirmed"] = True
                self._reply(lambda: self.service.handle_confirm_field_response(rid, True))
            else:
                self._reply(lambda: self.service.handle_confirm_field_response(
                    rid, False, "no_value"))
        elif mtype == "go_away":
            # The Live server announced the connection close (time_left rider).
            # Mirror the production frontend: flag it so the driver reconnects.
            self.go_away_pending = True
        elif mtype == "transcript":
            # bd jnjj.39 debug: the model's output speech, streamed in chunks. Stamp
            # each with a monotonic ts so it can be joined per-question by time window.
            text = msg.get("data")
            if text:
                _now = time.monotonic()
                self.audit.transcript(str(text), _now)
                if self.gen_recorder is not None:
                    self.gen_recorder.on_transcript(str(text), _now)
                self.transcript_chunks.append(
                    {"ts": _now, "text": str(text)})
        # section_switched / status messages need no reply

    def _reply(self, fn):
        # Resolve on the next loop tick, like a (very fast) frontend round-trip.
        asyncio.get_event_loop().call_soon(fn)

    # -- frontend navigation logic
    def set_active_section(self, plan_slice: list[dict]):
        self.active_field_ids = [q["field_id"] for q in plan_slice]

    def _pin_active(self) -> str | None:
        """The pinned field, while it is pinned AND unconfirmed (mirror the
        frontend's computeNextField pin priority: a pin on a confirmed field is
        dormant until a value update resets confirmed)."""
        fid = self.pinned_field_id
        if fid and not self.state.get(fid, {}).get("confirmed"):
            return fid
        return None

    def next_hint(self) -> str | None:
        pin = self._pin_active()
        if pin:
            order = (self.active_field_ids.index(pin) + 1
                     if pin in self.active_field_ids else 1)
            return _hint_for(self.schema_fields[pin], order)
        for order, fid in enumerate(self.active_field_ids, 1):
            entry = self.state.get(fid)
            if not entry or not entry.get("confirmed"):
                return _hint_for(self.schema_fields[fid], order)
        return None

    def next_field_schema(self) -> dict | None:
        """The FULL schema dict of the next unconfirmed field (DTI mode). The client
        owns the full schema, so this is the harness analogue of the frontend's
        getFieldSchema(nextField.id) -- the backend renders it into the confirm_field
        next_field_guidance."""
        pin = self._pin_active()
        if pin:
            return self.schema_fields.get(pin)
        for fid in self.active_field_ids:
            entry = self.state.get(fid)
            if not entry or not entry.get("confirmed"):
                return self.schema_fields.get(fid)
        return None

    # -- stress-test seams (bd polyglot-pdf-eh1h)
    def field_shown(self, fid: str) -> bool:
        """shouldShowField over the CURRENT state values (the harness mirror of
        the frontend evaluator; full_form_script.evaluate_show_if implements the
        same operator semantics)."""
        f = self.schema_fields.get(fid)
        if f is None:
            return False
        values = {k: v.get("value") for k, v in self.state.items()}
        return _ffs.field_visible(f, self.schema_fields, values)

    def resolve_field(self, identifier: str) -> str | None:
        """Resolve a model-supplied identifier -- the FULL mirror of the
        frontend's resolveFieldForNavigation (schemaFormState.ts:1154): exact
        field_id, then case-insensitive spoken_name, then field NAME, then any
        spoken_aliases entry. (The first harness version checked only
        id/spoken_name -- stricter than production -- which under-resolved the
        E4 navigation scenarios; fixed to full parity.)"""
        ident = (identifier or "").strip()
        if not ident:
            return None
        if ident in self.schema_fields:
            return ident
        low = ident.lower()
        for fid, f in self.schema_fields.items():
            if str(f.get("spoken_name") or "").lower() == low:
                return fid
            if str(f.get("name") or "").lower() == low:
                return fid
            aliases = f.get("spoken_aliases") or []
            if any(str(a).lower() == low for a in aliases):
                return fid
        return None

    def _suggest_candidates(self, identifier: str, limit: int = 6) -> list[dict]:
        """Mirror SchemaFormStateManager.suggestNavigationCandidates: up to
        `limit` currently-visible fields ranked by whole-word overlap with the
        identifier, then document order. Suggestion only -- resolution stays
        exact (bd polyglot-pdf-3vby)."""
        import re as _re
        words = [w for w in _re.split(r"[^a-z0-9]+", (identifier or "").lower())
                 if len(w) > 2]
        scored = []
        for idx, (fid, f) in enumerate(self.schema_fields.items()):
            if f.get("hidden") or not self.field_shown(fid):
                continue
            hay = " ".join(str(x) for x in [
                f.get("spoken_name"), f.get("name"), *(f.get("spoken_aliases") or [])
            ] if x).lower()
            hay_words = set(w for w in _re.split(r"[^a-z0-9]+", hay) if w)
            overlap = sum(1 for w in words if w in hay_words)
            scored.append((overlap, idx, fid, f))
        scored.sort(key=lambda t: (-t[0], t[1]))
        return [
            {"field_id": fid,
             "spoken_name": str(f.get("spoken_name") or f.get("name") or fid)}
            for _, _, fid, f in scored[:limit]
        ]

    def _handle_skip_field(self, msg: dict):
        """Mirror handleSkipFieldRequest: refuse unknown/already-filled, else
        record the skip (empty value + skipped flag, counts as confirmed)."""
        rid = msg.get("request_id")
        fid = msg.get("field_id")
        rec = {"ts": time.monotonic(), "field_id": fid}
        field = self.schema_fields.get(fid)
        # NB: unlike switch (whole ack dict), the skip response is DISCRETE
        # args -- handle_skip_field_response(request_id, recorded: bool,
        # reason, section_complete). Passing a dict here reads as truthy and
        # reports every refusal as recorded (fresh-eyes round 1 on this bead).
        if field is None:
            rec["outcome"] = "unknown_field"
            self.skip_events.append(rec)
            self._reply(lambda: self.service.handle_skip_field_response(
                rid, False, "unknown_field", False))
            return
        existing = self.state.get(fid, {}).get("value")
        if existing not in (None, ""):
            rec["outcome"] = "already_filled"
            self.skip_events.append(rec)
            self._reply(lambda: self.service.handle_skip_field_response(
                rid, False, "already_filled", False))
            return
        entry = self.state.setdefault(fid, {})
        entry.update({"value": "", "confirmed": True, "skipped": True})
        if self.pinned_field_id == fid:
            self.pinned_field_id = None
        rec["outcome"] = "recorded"
        self.skip_events.append(rec)
        self._reply(lambda: self.service.handle_skip_field_response(
            rid, True, None, False))

    def _handle_switch_field(self, msg: dict):
        """Mirror handleSwitchFieldRequest (continuous mode): resolve, check
        visibility, PIN, ack with the target's hint + value + (DTI) schema."""
        rid = msg.get("request_id")
        ident = msg.get("field")
        rec = {"ts": time.monotonic(), "identifier": str(ident)}
        fid = self.resolve_field(ident)
        if fid is None:
            rec["outcome"] = "unknown_field"
            self.switch_events.append(rec)
            candidates = self._suggest_candidates(str(ident))
            self._reply(lambda: self.service.handle_switch_field_response(
                rid, {"found": False, "reason": "unknown_field",
                      "candidates": candidates}))
            return
        rec["field_id"] = fid
        if not self.field_shown(fid):
            rec["outcome"] = "hidden"
            self.switch_events.append(rec)
            self._reply(lambda: self.service.handle_switch_field_response(
                rid, {"found": False, "reason": "hidden", "field_id": fid}))
            return
        self.pinned_field_id = fid
        entry = self.state.get(fid) or {}
        value = entry.get("value")
        has_value = value not in (None, "")
        field = self.schema_fields[fid]
        order = (self.active_field_ids.index(fid) + 1
                 if fid in self.active_field_ids else 1)
        ack = {
            "found": True,
            "field_id": fid,
            "spoken_name": field.get("spoken_name") or field.get("name") or fid,
            "next_field_hint": _hint_for(field, order),
            "already_confirmed": bool(entry.get("confirmed")),
            "has_value": has_value,
        }
        if has_value:
            ack["value"] = value
        if self.dti_mode:
            ack["next_field_schema"] = field
        rec["outcome"] = "pinned"
        self.switch_events.append(rec)
        self._reply(lambda: self.service.handle_switch_field_response(rid, ack))

    def _current_field_id(self) -> str | None:
        """Mirror computeNextField's field resolution (pin honored, else first
        unconfirmed in active_field_ids) -- same rule next_hint()/
        next_field_schema() already use. Spell-back and next-field-hint
        resolve the SAME "current field" in production; this is that shared
        rule factored out so _handle_spellback doesn't duplicate it."""
        pin = self._pin_active()
        if pin:
            return pin
        for fid in self.active_field_ids:
            entry = self.state.get(fid)
            if not entry or not entry.get("confirmed"):
                return fid
        return None

    def _handle_spellback(self, msg: dict):
        """Mirror handleSpellbackRequest (webFormConnection.ts): ack the
        name_spellback tool round-trip. The real client resolves the current
        field itself, fetches a Cloud TTS clip of its value spelled out,
        plays it BLOCKING, and reports only the outcome + timings -- no field
        value crosses this message in either direction (see
        RequestCoordinator.request_spellback's docstring). This fake client
        never calls that route (no HTTP layer, no TTS client, ZERO spend): it
        only needs to return a status the backend's tool-response mapping
        branches on. 'delivered' is the correctness-relevant common case --
        the model waits silently for the (simulated) clip to finish and then
        proceeds -- so that's what this always acks, mirroring a healthy
        client on every call.

        Without this handler the message falls through every branch in
        send_json and is silently dropped: request_spellback's future is
        never resolved and RequestCoordinator blocks for the full 90s
        SPELLBACK_ROUNDTRIP_TIMEOUT before returning CONFIRM_REQUEST_TIMEOUT,
        which the callback handler then reports to the model as a hard error
        (apologize, re-ask for spelling) -- a needless stall or a derailed
        scripted answer sequence, per question, per run.
        """
        rid = msg.get("request_id")
        fid = self._current_field_id()
        value = self.state.get(fid, {}).get("value") if fid else None
        value_chars = len(str(value)) if value not in (None, "") else 0
        rec = {"ts": time.monotonic(), "request_id": rid,
               "field_id": fid, "status": "delivered",
               "value_chars": value_chars}
        self.spellback_events.append(rec)
        if self.gen_recorder is not None and value_chars:
            # Simulated user (bd tmu0f): the clip text the real client would
            # play, built by the backend's own builder.
            from backend.services.spellback_tts import build_spellback_text
            self.gen_recorder.on_spellback(
                build_spellback_text(str(value), self.spellback_locale),
                rec["ts"])
        payload = {"status": "delivered", "playback_ms": 0, "fetch_ms": 0}
        self._reply(lambda: self.service.handle_spellback_response(rid, payload))

    def validation_fields(self, up_to_fid: str | None = None,
                         field_ids: list[str] | None = None) -> list[dict]:
        """The contract-2 validator payload (mirror buildValidatorFields):
        VISIBLE fields with a non-empty value, schema order, each
        {field_id, name, value, steered}. `field_ids`, when given, restricts
        the scan to exactly that id list (in schema order) -- the window-range
        cut used by maybe_emit_validate_windows. up_to_fid (legacy page-
        boundary cut, kept for the terminal/whole-form callers) bounds the
        list at that field (inclusive)."""
        scan_ids = (field_ids if field_ids is not None else self.schema_field_order)
        out: list[dict] = []
        for fid in scan_ids:
            entry = self.state.get(fid)
            if entry is None:
                continue
            value = entry.get("value")
            if value in (None, ""):
                pass
            elif self.field_shown(fid):
                f = self.schema_fields[fid]
                out.append({"field_id": fid,
                            "name": f.get("spoken_name") or f.get("name") or fid,
                            "value": value,
                            "steered": bool(entry.get("steered"))})
            if up_to_fid is not None and fid == up_to_fid:
                break
        return out

    # -- W2 settledness windows (bd polyglot-pdf-kxkw, mirrored 0cyu) ----

    def _field_settled(self, fid: str) -> bool:
        """A field is SETTLED when it is no longer awaiting an answer:
        confirmed, explicitly skipped, or hidden by conditional logic (not
        part of the active form). Mirrors SchemaFormStateManager.
        computeReadyWindows' isSettled (schemaFormState.ts:1362-1367)."""
        if not self.field_shown(fid):
            return True  # N/A
        entry = self.state.get(fid)
        return bool(entry and (entry.get("confirmed") or entry.get("skipped")))

    def compute_ready_windows(self, size: int, stride: int) -> list[dict]:
        """PURE mirror of SchemaFormStateManager.computeReadyWindows
        (schemaFormState.ts:1350-1388): tile self.schema_field_order into
        windows of `size` starting every `stride` fields; a window is ELIGIBLE
        once EVERY field it covers is settled AND its index is not already in
        self.validated_window_indices. Page-agnostic -- keys only on schema
        field order + settledness, never pdf_position.page (report-cadence
        revision 2026-07-13). Returns {index, start, end} dicts ascending by
        index; does NOT mutate validated_window_indices (the caller marks sent
        indices after rendering)."""
        total = len(self.schema_field_order)
        if total == 0 or size <= 0 or stride <= 0:
            return []
        step = min(stride, size)  # clamp: stride > size would leave gaps
        ready: list[dict] = []
        index = 0
        start = 0
        while start < total:
            if index not in self.validated_window_indices:
                end = min(start + size, total)
                window_ids = self.schema_field_order[start:end]
                if all(self._field_settled(fid) for fid in window_ids):
                    ready.append({"index": index, "start": start, "end": end})
            index += 1
            start = index * step
        return ready

    def maybe_emit_validate_windows(self) -> None:
        """Mirror WebFormConnection.maybeEmitValidateWindows
        (webFormConnection.ts:2477-2524): compute newly-eligible windows, mark
        their indices sent, and submit ONE validate_windows call (all new
        windows at once) to the service. Called by the driver after every
        question/event step (the confirm/skip/manual-edit seam) and on
        reconnect (the handleSessionReady analogue)."""
        ready = self.compute_ready_windows(
            WEBFORM_VALIDATOR_WINDOW_SIZE, WEBFORM_VALIDATOR_WINDOW_STRIDE)
        if not ready:
            return
        windows: list[list[dict]] = []
        sent_indices: list[int] = []
        for w in ready:
            window_ids = self.schema_field_order[w["start"]:w["end"]]
            payload = self.validation_fields(field_ids=window_ids)
            if payload:
                windows.append(payload)
            sent_indices.append(w["index"])
        self.validated_window_indices |= set(sent_indices)
        if windows and self.service is not None:
            self._submit_validate_windows(windows)

    def _submit_validate_windows(self, windows: list[list[dict]]) -> None:
        """Fire-and-forget the async validator call + push its verdict back
        as a validation_result (mirror websocket_routes._run_validation_and_
        push). Recorded on self.validation_records for the summary."""
        rec = {"t_submit": time.monotonic(), "t_verdict": None,
               "window_count": len(windows), "conflicts": []}
        self.validation_records.append(rec)

        async def _run():
            try:
                verdict = await self.service.handle_validation_windows(windows)
            except Exception as exc:  # fail-open, mirror the route's guard
                verdict = {"conflicts": [], "_error": type(exc).__name__}
            rec["t_verdict"] = time.monotonic()
            rec["conflicts"] = verdict.get("conflicts", [])
            await self.send_json(
                {"type": "validation_result",
                 "conflicts": verdict.get("conflicts", [])})

        self.window_tasks.append(asyncio.get_event_loop().create_task(_run()))

    async def drain_pending_windows(self, timeout: float = 12.0) -> int:
        """Await in-flight validate_windows tasks (run end / pre-reconnect).
        Returns the count that did NOT finish in time (dropped)."""
        pending = [t for t in self.window_tasks if not t.done()]
        if not pending:
            return 0
        _, still = await asyncio.wait(pending, timeout=timeout)
        return len(still)

    # -- W3 findings queue + finding-driven drain (bd polyglot-pdf-pr3i,
    # mirrored 0cyu) ------------------------------------------------------

    @staticmethod
    def _finding_key(field_ids) -> frozenset:
        """Mirror SchemaFormStateManager.findingKey: a finding's identity is
        its field-id SET (order-insensitive), matching the backend's frozenset
        dedupe (schemaFormState.ts:1235-1238)."""
        return frozenset(str(x) for x in (field_ids or []))

    def _enqueue_validator_findings(self, conflicts: list[dict]) -> None:
        """Mirror enqueueValidatorFindings + the enqueue-then-maybe-drain half
        of handleValidationResult (webFormConnection.ts:2222-2257): append
        only findings whose field-id SET is not already queued, stamping
        t_enqueue on each. If the queue GREW, trigger the drain seam."""
        existing = {self._finding_key(f.get("field_ids")) for f in self.validator_findings_queue}
        grew = False
        for c in conflicts:
            ids = [str(x) for x in (c.get("field_ids") or []) if x]
            if not ids:
                continue
            key = self._finding_key(ids)
            if key in existing:
                continue
            existing.add(key)
            self.validator_findings_queue.append({
                "field_ids": ids, "reason": c.get("reason", ""),
                "field_names": c.get("field_names") or {},
                "t_enqueue": time.monotonic(),
            })
            grew = True
        if grew:
            self._drain_findings()

    def _drain_findings(self) -> None:
        """Mirror WebFormConnection.drainFindings (webFormConnection.ts:2267-
        2286): single-flight (drain_in_flight), fire-and-forget the drain
        round-trip carrying the CURRENT queue snapshot. Called on enqueue-
        growth and on reconnect if a queue survived (driver's reconnect
        block)."""
        if self.drain_in_flight:
            return
        if not self.validator_findings_queue:
            return
        if self.service is None:
            return
        self.drain_in_flight = True
        snapshot = list(self.validator_findings_queue)
        t_submit = time.monotonic()
        rec = {"t_submit": t_submit, "t_result": None,
               "conflicts_sent": len(snapshot), "delivered": None}
        self.drain_results.append(rec)

        async def _run():
            try:
                verdict = await self.service.handle_drain_findings(
                    [{"field_ids": f["field_ids"], "reason": f["reason"],
                      "field_names": f["field_names"]} for f in snapshot])
                delivered = (verdict.get("conflicts", [])
                            if isinstance(verdict, dict) else [])
            except Exception as exc:  # fail-open, mirror the route's guard
                delivered = []
                rec["_error"] = type(exc).__name__
            await self.send_json(
                {"type": "drain_findings_result", "conflicts": delivered})

        task = asyncio.get_event_loop().create_task(_run())
        self.drain_tasks.append(task)
        self._pending_drain_rec = rec  # consumed by _handle_drain_findings_result

    def _handle_drain_findings_result(self, msg: dict) -> None:
        """Mirror WebFormConnection.handleDrainFindingsResult (webFormConn
        ection.ts:2295-2324): clear drain_in_flight, mark delivered fields
        steered, consume delivered findings from the queue (undelivered ones
        stay queued to retry), and re-drain if the queue grew mid-flight."""
        self.drain_in_flight = False
        rec = getattr(self, "_pending_drain_rec", None)
        delivered = msg.get("conflicts") or []
        if rec is not None:
            rec["t_result"] = time.monotonic()
            rec["delivered"] = len(delivered)
            # THIS drain's delivered field-id sets, kept on the record so a
            # caller (check_steers) can scope its correction-rail matching to
            # exactly what THIS drain steered -- not every field ever steered
            # this run (client.state can carry an older steered marker whose
            # correction was an "overridden_unplanted" ack, which never clears
            # it; scanning all of client.state would wrongly re-match a stale
            # plant on a later, unrelated drain).
            rec["field_ids"] = [str(x) for c in delivered
                                for x in (c.get("field_ids") or [])]
            self._pending_drain_rec = None
        if not delivered:
            # Undelivered (dead live session): do NOT immediately re-drain
            # (mirrors the client -- a re-drain would spin against the dead
            # session). Findings stay queued to retry on the next enqueue-
            # growth or reconnect.
            return
        delivered_keys = set()
        for c in delivered:
            for fid in (c.get("field_ids") or []):
                if fid in self.schema_fields:
                    self.state.setdefault(fid, {})["steered"] = True
            delivered_keys.add(self._finding_key(c.get("field_ids")))
        self.validator_findings_queue = [
            f for f in self.validator_findings_queue
            if self._finding_key(f["field_ids"]) not in delivered_keys]
        if self.validator_findings_queue:
            self._drain_findings()

    async def drain_pending_drains(self, timeout: float = 12.0) -> int:
        """Await in-flight drain_findings round-trips (run end / pre-
        reconnect). Returns the count that did NOT finish in time (dropped --
        the errors.dropped_drains summary key)."""
        pending = [t for t in self.drain_tasks if not t.done()]
        if not pending:
            return 0
        _, still = await asyncio.wait(pending, timeout=timeout)
        return len(still)


# ------------------------------------------------------------------ log tap

_ERROR_EVENTS = {
    "gemini_session_connection_closed",
    "gemini_session_no_events_received",
    "receive_loop_unexpected_error",
}


class _LogTap:
    """Record warning+ structlog events from the adapter without touching it
    (same pattern as diag_compression_matrix_sdk28.py).

    info_events (bd polyglot-pdf-eh1h): a WHITELIST of info-level event names
    to additionally capture -- the pre-existing tap was warning+ ONLY, and the
    stress-test signals (text_ai_usage, ask_secretary_*, validator_steer_*,
    dti_confirm_coerced_*) are all logged at info. Whitelisted info events are
    stamped with a monotonic ts and the current _TEXT_CALLER tag so concurrent
    validator windows / secretary calls attribute correctly."""

    _CAPTURE = ("warning", "error", "exception", "critical")

    def __init__(self, inner, sink: list, info_events: frozenset = frozenset()):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_sink", sink)
        object.__setattr__(self, "_info_events", info_events)

    def bind(self, **kw):
        return _LogTap(self._inner.bind(**kw), self._sink, self._info_events)

    def __getattr__(self, name):
        orig = getattr(self._inner, name)
        if name in self._CAPTURE and callable(orig):
            sink = self._sink

            def _wrapped(event, *a, **kw):
                try:
                    sink.append({"level": name, "event": str(event),
                                 "fields": {k: str(v) for k, v in kw.items()}})
                except Exception:
                    pass
                return orig(event, *a, **kw)

            return _wrapped
        if name == "info" and self._info_events and callable(orig):
            sink = self._sink
            wanted = self._info_events

            def _wrapped_info(event, *a, **kw):
                try:
                    if str(event) in wanted:
                        sink.append({"level": "info", "event": str(event),
                                     "ts": time.monotonic(),
                                     "caller": _TEXT_CALLER.get(),
                                     "fields": {k: str(v) for k, v in kw.items()}})
                except Exception:
                    pass
                return orig(event, *a, **kw)

            return _wrapped_info
        return orig


# The stress-test info-event whitelist. Names verified against the emitters:
# text_ai_gemini._log_usage / ask()/validate(); form_filling_service's
# ask_secretary_* + validator_* events; callback_handler's DTI coercion event.
_INFO_EVENTS = frozenset({
    # bd polyglot-pdf-89mt: capture the compression config the ADAPTER actually
    # built, so a run's own artifact proves which trigger/window reached the
    # API. Without this the only record was the operator's REQUESTED values,
    # and a run that pinned the 12000/9000 argparse defaults looked identical
    # in metadata to one that derived production's pair.
    "context_window_compression_enabled",
    "compression_trigger_clamped_to_api_bounds",
    "compression_window_clamped_below_trigger",
    "text_ai_usage", "text_ai_ask_complete", "text_ai_validate_complete",
    "ask_secretary_complete", "ask_secretary_pending_async_deliver",
    "ask_secretary_async_delivered", "ask_secretary_async_dropped_session_inactive",
    "validator_steer_delivered", "validator_steer_not_delivered_fail_open",
    "validator_steer_dropped_session_inactive", "validator_windows_complete",
    "dti_confirm_coerced_to_current_field",
    "dti_update_coerced_to_current_field",
    "dti_skip_coerced_to_current_field",
})
# (ask_secretary_pending / ask_secretary_timeout / the *_fail_open family are
# WARNING-level and already captured by the warning+ tap.)

# Attribution tag for concurrent text-sidecar calls: the ask()/validate()
# wrappers set it, the info tap stamps it onto every captured event emitted
# inside that call's task context.
import contextvars  # noqa: E402

_TEXT_CALLER = contextvars.ContextVar("stress_text_caller", default="")


def _tag_text_ai(text_ai, ledger_calls: list, validate_caller: str = "validator"):
    """Wrap text_ai.ask/.validate so (a) every whitelisted log event emitted
    inside carries the caller tag, and (b) per-call wall latency is recorded.
    `validate_caller` labels .validate() calls made through THIS instance --
    "validator" for the lite sidecar (the default, back-compat), "pro" for the
    W6 whole-form gemini-3.8-flash instance (bd polyglot-pdf-gbus, mirrored
    0cyu) -- so build_summary can separate the two in the pro_pass section
    without guessing from the model name alone."""
    orig_ask, orig_validate = text_ai.ask, text_ai.validate

    async def ask_tagged(*a, **kw):
        tok = _TEXT_CALLER.set("secretary")
        t0 = time.monotonic()
        try:
            return await orig_ask(*a, **kw)
        finally:
            ledger_calls.append({"caller": "secretary", "t_start": t0,
                                 "dur_s": round(time.monotonic() - t0, 3)})
            _TEXT_CALLER.reset(tok)

    async def validate_tagged(*a, **kw):
        tok = _TEXT_CALLER.set(validate_caller)
        t0 = time.monotonic()
        try:
            return await orig_validate(*a, **kw)
        finally:
            ledger_calls.append({"caller": validate_caller, "t_start": t0,
                                 "dur_s": round(time.monotonic() - t0, 3)})
            _TEXT_CALLER.reset(tok)

    text_ai.ask = ask_tagged
    text_ai.validate = validate_tagged


# NOTE (bd polyglot-pdf-0cyu): the earlier ValidationSeam class (page-boundary
# window builder authored against the pre-W2/W3 spec) was REMOVED once W2
# (stride windows, bd kxkw) and W3 (findings queue/drain, bd pr3i) landed on
# dev -- its job is now FakeClientWebSocket.compute_ready_windows /
# maybe_emit_validate_windows / _enqueue_validator_findings / _drain_findings,
# which mirror the LANDED webFormConnection.ts behavior directly on the
# client stand-in (the real client owns this state, not a separate object).


# ------------------------------------------------------------------- summary

def build_summary(meta: dict, rows: list, log_sink: list, client,
                  planted_groups: list, plan_fids: set) -> dict:
    """Assemble the per-run headline summary (bd polyglot-pdf-eh1h). Pure
    function over the run's collected records so it is unit-testable without a
    live session. All dollar figures include the text sidecar."""
    voice_usd = round(sum(r.get("total cost", 0) for r in rows), 6)
    voice_tokens = sum(r.get("total tokens", 0) for r in rows)
    cached_input = meta.get("cached_input") or {}

    usage_events = [e for e in log_sink if e.get("event") == "text_ai_usage"]
    text_rows = []
    unpriced_models: set = set()
    for e in usage_events:
        f = e.get("fields") or {}

        def _i(name):
            try:
                return int(float(f.get(name) or 0))
            except (TypeError, ValueError):
                return 0
        # Per-model pricing (bd polyglot-pdf-0cyu): text_ai_usage carries the
        # model name (text_ai_gemini._log_usage); the lite sidecar and the W6
        # pro pass bill at DIFFERENT rates, so a flat rate silently mispriced
        # every pro call. A missing model field (older log shape / a test
        # double) falls back to the lite-model row (TEXT_RATES) rather than
        # raising unpriced -- only a NAMED-but-unknown model counts as
        # unpriced (never silently under-priced: it bills at the highest
        # known rate and is surfaced in errors.unpriced_model_calls).
        model = f.get("model") or None
        rates, unpriced = _rates_for_model(model) if model else (TEXT_RATES, False)
        if unpriced:
            unpriced_models.add(model)
        prompt = _i("prompt_tokens")
        cached = _i("cached_tokens")
        output = _i("output_tokens")
        cached_c = max(0, min(cached, prompt))
        usd = ((prompt - cached_c) * rates["input"] + cached_c * rates["cached_input"]
               + output * rates["output"])
        text_rows.append({
            "caller": e.get("caller") or "", "model": model,
            "prompt": prompt, "cached": cached, "output": output,
            "cache_hit": str(f.get("cache_hit")).lower() == "true",
            "usd": round(usd, 6)})
    text_usd = round(sum(r["usd"] for r in text_rows), 6)
    ledger_calls = meta.get("text_ledger_calls") or []

    def _caller(rows_, name):
        return [r for r in rows_ if r["caller"] == name]

    sec_calls = _caller(ledger_calls, "secretary")
    val_calls = _caller(ledger_calls, "validator")
    pro_calls = _caller(ledger_calls, "pro")
    sec_usage = _caller(text_rows, "secretary")
    pro_usage = _caller(text_rows, "pro")

    ev = meta.get("event_records") or []
    recalls = [e for e in ev if e.get("type") == "recall"]
    navs = [e for e in ev if e.get("type") == "navigate_back"]
    skips = [e for e in ev if e.get("type") == "skip"]
    steers = meta.get("steer_records") or []
    vrecords = meta.get("validation_records") or []

    # Distinct flagged conflict groups across all verdicts (+ duplicate count:
    # the SAME group surfacing in more than one verdict is a duplicate steer
    # the suppression layer should have prevented).
    seen: dict = {}
    for r in vrecords:
        for c in r.get("conflicts") or []:
            key = frozenset(str(x) for x in (c.get("field_ids") or []))
            if key:
                seen[key] = seen.get(key, 0) + 1
    flagged_groups = [set(k) for k in seen]
    duplicate_steers = sum(n - 1 for n in seen.values() if n > 1)

    fa = meta.get("fill_accuracy") or {}
    turns = meta.get("turns") or []
    turn_lat = [t.get("latency_s") for t in turns if t.get("latency_s")]
    reconnects = meta.get("continuous_reconnects") or []

    coercions = [e for e in log_sink
                 if str(e.get("event", "")).startswith("dti_")
                 and "coerced" in str(e.get("event", ""))]
    close_1011 = [e for e in log_sink
                  if e.get("event") == "gemini_session_connection_closed"
                  and "1011" in json.dumps(e.get("fields") or {})]
    fail_open_val = [e for e in log_sink
                     if e.get("event") == "validator_window_fail_open"]
    fail_open_sec = [e for e in log_sink
                     if str(e.get("event", "")).startswith("ask_secretary")
                     and e.get("level") in ("warning", "error")]
    scripted = plan_fids | {aa for aa in (meta.get("auto_apply_fids") or [])}
    spurious = [fid for fid in client.state
                if fid not in scripted
                and client.state[fid].get("value") not in (None, "")]

    pr = (_se.score_validator_pr(planted_groups, flagged_groups)
          if (planted_groups or flagged_groups) else None)

    # W3 drain stats (bd polyglot-pdf-pr3i, mirrored 0cyu): every drain_
    # findings round-trip this client ran, keyed off drain_records
    # (client.drain_results), NOT validation_records -- a drain is a DISTINCT
    # event from the report that enqueued it (a drain can carry several
    # enqueued reports, or fire again on the same report if the first
    # delivery failed).
    drecords = meta.get("drain_records") or []
    delivered_drains = [d for d in drecords if d.get("delivered")]
    undelivered_drains = [d for d in drecords
                          if d.get("delivered") is not None and not d.get("delivered")]
    drain_latencies = [round(d["t_result"] - d["t_submit"], 3) for d in drecords
                       if d.get("t_result") is not None]

    pro_pass_meta = meta.get("pro_pass") or {"ran": False, "model": None,
                                             "conflicts": 0}
    pro_usd = round(sum(r["usd"] for r in pro_usage), 6)

    return {
        "run": {k: meta.get(k) for k in
                ("model", "tier", "schema", "arm", "path", "questions",
                 "compression", "trigger", "window", "continuous", "started",
                 "events_mode", "reactivity", "lang", "text_ai_wired",
                 "free_only")},
        "headline": {
            "all_in_usd": round(voice_usd + text_usd, 6),
            # voice_usd prices every input token at the full rate, so it stays
            # comparable with runs on models that do not cache;
            # voice_usd_cached is the same run at the published cached rates.
            "voice_usd": voice_usd,
            "voice_usd_cached": round(
                voice_usd - cached_input.get("saved_usd", 0.0), 6),
            "cached_input": cached_input,
            "text_usd": text_usd,
            # bd polyglot-pdf-89mt: split the text sidecar by CALLER. "text_usd"
            # lumps the secretary, the per-window lite validator and the W6 pro
            # pass into one number, but they are three separate product
            # decisions with three different cost profiles -- and bd
            # polyglot-pdf-jma2 is about to delete one of them. Costing a form
            # needs them apart.
            "text_usd_by_caller": {
                caller: round(sum(r["usd"] for r in text_rows
                                  if (r.get("caller") or "") == caller), 6)
                for caller in sorted({(r.get("caller") or "") for r in text_rows})
            },
            # The fixed-overhead term of A + B*n: the greeting turn, priced
            # before any question is asked.
            "greeting_usd": meta.get("greeting_cost_usd"),
            "voice_tokens": voice_tokens,
            "wall_clock_s": meta.get("wall_clock_s"),
            "steps": len(rows),
            "fill_accuracy": {k: fa.get(k) for k in
                              ("matched", "total", "accuracy")},
            "fill_failure_modes": {
                k: len(v) for k, v in (meta.get("fill_failure_modes") or {}).items()},
            "usd_per_correct_field": (
                round((voice_usd + text_usd) / fa["matched"], 4)
                if fa.get("matched") else None),
        },
        "validator": {
            "windows_submitted": sum(r.get("window_count", 0) for r in vrecords),
            "boundaries": len(vrecords),
            "calls": len(val_calls),
            "window_latency_s": _se.latency_summary(
                [r["dur_s"] for r in val_calls]),
            "verdict_latency_s": _se.latency_summary(
                [round(r["t_verdict"] - r["t_submit"], 3) for r in vrecords
                 if r.get("t_verdict")]),
            "pr": pr,
            "duplicate_steers": duplicate_steers,
            "steers": len(steers),
            "steer_outcomes": {o: sum(1 for s in steers if s.get("outcome") == o)
                               for o in {s.get("outcome") for s in steers}},
            "steer_to_switch_s": _se.latency_summary(
                [s.get("steer_to_switch_s") for s in steers]),
            "fail_opens": len(fail_open_val),
            "drains": {
                "count": len(drecords),
                "delivered": len(delivered_drains),
                "undelivered_retries": len(undelivered_drains),
            },
            "drain_latency_s": _se.latency_summary(drain_latencies),
        },
        "pro_pass": {
            "ran": bool(pro_pass_meta.get("ran")),
            "model": pro_pass_meta.get("model"),
            "usd": pro_usd,
            "latency_s": pro_pass_meta.get("latency_s"),
            "conflicts": pro_pass_meta.get("conflicts", 0),
            "calls": len(pro_calls),
        },
        "secretary": {
            "calls": len(sec_calls),
            "blocked_s": _se.latency_summary([r["dur_s"] for r in sec_calls]),
            "pending_detached": sum(1 for e in recalls if e.get("pending_detached")),
            "recall_events": len(recalls),
            "tool_fired": sum(1 for e in recalls if e.get("tool_fired")),
            "answers_correct": sum(1 for e in recalls
                                   if e.get("answer_correct") is True),
            "answers_wrong": sum(1 for e in recalls
                                 if e.get("answer_correct") is False),
            "cache_hit_rate": (round(sum(1 for r in sec_usage if r["cache_hit"])
                                     / len(sec_usage), 3) if sec_usage else None),
            "warnings": len(fail_open_sec),
        },
        "navigation": {
            "attempts": len(navs),
            "switched": sum(1 for e in navs if e.get("switched_to")),
            "hit_target": sum(1 for e in navs if e.get("hit_target")),
            "seam_latency_s": _se.latency_summary(
                [e.get("seam_latency_s") for e in navs]),
        },
        "skips": {"requested": len(skips),
                  "recorded": sum(1 for e in skips if e.get("recorded"))},
        "latency": {"turn_s": _se.latency_summary(turn_lat)},
        "errors": {
            "close_1011": len(close_1011),
            "go_away_announced": sum(1 for r in reconnects if r.get("announced")),
            "reconnects": len(reconnects),
            "reconnect_downtime_s": _se.latency_summary(
                [r.get("downtime_s") for r in reconnects]),
            "stalled_turns": sum(1 for t in turns if t.get("stalled")),
            "tool_callback_exceptions": len(meta.get("tool_callback_exceptions") or []),
            "dti_coercions": len(coercions),
            "unknown_field_rejections": (
                sum(1 for e in (client.switch_events or [])
                    if e.get("outcome") == "unknown_field")
                + sum(1 for e in (client.skip_events or [])
                      if e.get("outcome") == "unknown_field")),
            "spurious_fills": sorted(spurious),
            "validation_dropped": (meta.get("validation_dropped_reconnect", 0)
                                   + meta.get("validation_dropped_at_end", 0)),
            "secretary_delivers_dropped": meta.get(
                "secretary_delivers_dropped_reconnect", 0),
            "dropped_drains": meta.get("dropped_drains", 0),
            "unpriced_model_calls": sorted(unpriced_models),
            "captured_errors": len(meta.get("errors") or []),
        },
    }


# ---------------------------------------------------------- simulated user
#
# --user sim (bd polyglot-pdf-tmu0f, epic polyglot-pdf-ya4vi; design in
# docs/sprint_25_sim-user_plan.md). A simulated applicant LISTENS to what the
# Live model actually said and answers it, instead of replaying a fixed script.
#
#   GenerationRecorder  per-generation capture of the model's emitted PCM,
#                       output transcript and tool calls, sliced at the
#                       adapter's _dev_flush_audio_dump boundary; also the
#                       turn gate's state.
#   SimDriver           the loop: wait for the gate, take the "ears" text,
#                       actor.decide -> render -> TTS -> inject; scoring inputs.
#   build_sim_summary   the per-run sim block (never mixes the two scores).
#
# Everything here is offline-importable: Cloud STT, Cloud TTS and anthropic
# are imported lazily by their factories.

SIM_MODEL_AUDIO_RATE = 24_000          # Live model output: 16-bit mono PCM
# A generation boundary opens the turn gate only for these reasons; a
# session_close edge closes a generation but is not a finished model turn.
# "silence" is the recorder's own close of a generation the model never
# completed (see GenerationRecorder.maybe_silence_close).
SIM_GATE_REASONS = frozenset({"turn_complete", "interrupted", "silence"})
SIM_CLOSING_REASONS = frozenset({"turn_complete", "interrupted", "session_close"})
SIM_DEFAULT_MAX_USER_TURNS = 150
SIM_MAX_CONSECUTIVE_FALLBACKS = 5
SIM_MAX_CONSECUTIVE_STALLS = 3
TTS_USD_PER_MCHAR = {"gtts": 0.0, "chirp3": 30.0}
CHIRP3_VOICE = "en-US-Chirp3-HD-Aoede"
CHIRP3_CACHE = AUDIO_CACHE.parent / "audio_cache_chirp3"


# The Vertex project every Live / text adapter in this harness binds to when
# GOOGLE_CLOUD_PROJECT is unset; Cloud STT / TTS bill to the same project.
VERTEX_PROJECT_DEFAULT = "polyglot-demo-aa709"
SIM_STT_FIRST_K = 3             # this many opening STT calls all failing aborts
SIM_MAX_STT_ERROR_RATE = 0.5


def _vertex_project() -> str:
    return os.getenv("GOOGLE_CLOUD_PROJECT", VERTEX_PROJECT_DEFAULT)


def resolve_quota_project() -> str:
    """The quota project Cloud STT needs (speech.googleapis.com answers 403
    without one): GOOGLE_CLOUD_QUOTA_PROJECT, else the project the harness
    already uses for Vertex. Fails fast when nothing resolves."""
    project = os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT") or _vertex_project()
    if not project:
        raise SystemExit(
            "cannot resolve a Google quota project for Cloud STT: set "
            "GOOGLE_CLOUD_QUOTA_PROJECT or GOOGLE_CLOUD_PROJECT.")
    return project


class SimAbort(Exception):
    """The simulated-user run cannot continue and must not look like a
    healthy run (e.g. the actor silently degraded to its stub)."""

    def __init__(self, message: str, reason: str = "fallback_streak"):
        super().__init__(message)
        self.reason = reason


@dataclass
class SimTiming:
    """Turn-gate and loop timing. Module-level instance SIM_TIMING is what the
    driver reads, so offline tests shrink it without touching live defaults."""
    quiet_window_s: float = 0.6        # no new model audio for this long
    tool_resume_grace_s: float = 4.0   # after a tool returns, wait for the model
    gate_timeout_s: float = 40.0       # the gate never opened -> a stall
    response_timeout_s: float = 40.0   # no model generation after the user turn
    # An open generation with audio and no new audio/transcript for this long
    # (no tool pending) is closed by the recorder as reason "silence".
    silence_close_s: float = 5.0
    # simulated playback time of a name_spellback clip, per spoken token
    spellback_s_per_token: float = 0.45
    poll_s: float = 0.05
    usage_settle_s: float = 1.2        # trailing usage events after a response
    chunk_sleep_s: float = _CHUNK_MS / 1000.0
    max_redecide: int = 3
    max_consecutive_stalls: int = SIM_MAX_CONSECUTIVE_STALLS
    max_consecutive_fallbacks: int = SIM_MAX_CONSECUTIVE_FALLBACKS


SIM_TIMING = SimTiming()


class GenerationRecorder:
    """Per-generation capture + the turn gate.

    A GENERATION is everything the model emits between two boundary edges
    (the adapter's _dev_flush_audio_dump reasons). Events: on_audio (model
    PCM, 24 kHz 16-bit mono), on_transcript (output transcript chunk),
    tool_start / tool_end (tool callback in flight), boundary(reason).
    A boundary of turn_complete / interrupted / session_close closes the open
    generation (if it holds anything) into `closed`; other reasons
    ("buffer_cap") are housekeeping and ignored.

    gate_state(now) is the single definition of "the user may speak": ALL of
      closed_ok         no open generation, and the latest closed generation
                        ended in turn_complete or interrupted
      no_pending_tool   no tool callback in flight, and the post-tool grace
                        window (the model resuming after a tool response)
                        has elapsed
      playback_ended    simulated playback of the emitted audio is over: each
                        generation's playback starts at max(first audio,
                        end of the previous playback) and lasts its audio
                        duration; it cannot end before the last chunk arrived
      quiet             no model audio for quiet_window_s
    """

    def __init__(self, audio_rate: int = SIM_MODEL_AUDIO_RATE,
                 quiet_window_s: float = 0.6, tool_resume_grace_s: float = 4.0,
                 clock=time.monotonic, silence_close_s: float | None = None,
                 spellback_s_per_token: float = 0.45):
        self.audio_rate = audio_rate
        self._bytes_per_s = 2.0 * audio_rate
        self.quiet_window_s = quiet_window_s
        self.tool_resume_grace_s = tool_resume_grace_s
        self.clock = clock
        self.t0 = clock()
        self.closed: list[dict] = []
        self._open: dict | None = None
        self.pending_tools = 0
        self._tool_resume_until = 0.0
        self.last_audio_at: float | None = None
        self.playback_end = 0.0
        self.empty_boundaries = 0
        self.silence_close_s = silence_close_s
        self.silence_closes = 0
        self.late_completions = 0
        self.spellback_s_per_token = spellback_s_per_token
        self.spellback_clips = 0
        self._last_event_at: float | None = None
        # (ts, nbytes) of every model audio chunk and ts of every generation
        # opened: what overlap() reads to see whether the model talked while
        # the user was speaking.
        self._audio_log: list[tuple[float, int]] = []
        self._open_log: list[float] = []

    # -- intake ---------------------------------------------------------
    def _gen(self, ts: float) -> dict:
        self._last_event_at = ts
        if self._open is None:
            self._open_log.append(ts)
            self._open = {"t_open": ts, "t_first_audio": None,
                          "t_last_audio": None, "pcm": bytearray(),
                          "transcript": [], "tool_calls": [],
                          "field_writes": [],
                          "spellback_text": "", "spellback_end": None}
        return self._open

    def on_audio(self, data: bytes, ts: float | None = None) -> None:
        ts = self.clock() if ts is None else ts
        g = self._gen(ts)
        if g["t_first_audio"] is None:
            g["t_first_audio"] = ts
        g["t_last_audio"] = ts
        g["pcm"].extend(data)
        self.last_audio_at = ts
        self._audio_log.append((ts, len(data)))

    def on_transcript(self, text: str, ts: float | None = None) -> None:
        if not text:
            return
        ts = self.clock() if ts is None else ts
        self._gen(ts)["transcript"].append(text)

    def tool_start(self, name: str, ts: float | None = None) -> None:
        ts = self.clock() if ts is None else ts
        self._gen(ts)["tool_calls"].append(name)
        self.pending_tools += 1

    def on_field_write(self, record: dict, ts: float | None = None) -> None:
        """One update_form_fields call's sent/stored value (field_write_record)
        on the generation that made it."""
        ts = self.clock() if ts is None else ts
        self._gen(ts)["field_writes"].append(record)

    def tool_end(self, name: str, ts: float | None = None) -> None:
        ts = self.clock() if ts is None else ts
        self.pending_tools = max(0, self.pending_tools - 1)
        self._tool_resume_until = ts + self.tool_resume_grace_s

    def on_spellback(self, text: str, ts: float | None = None) -> None:
        """The client played a name_spellback clip (the model stays silent
        while the user hears it). The simulated user must hear it too: the
        clip text becomes heard content of the open generation (else the most
        recent closed one), and its playback time (spellback_s_per_token per
        spoken token) extends that generation's playback so the gate waits."""
        ts = self.clock() if ts is None else ts
        dur = len(text.split()) * self.spellback_s_per_token
        self.spellback_clips += 1
        if self._open is not None or not self.closed:
            g = self._gen(ts)
            clip_end = max(ts, g["spellback_end"] or 0.0) + dur
            g["spellback_text"] = (g["spellback_text"] + " " + text).strip()
            g["spellback_end"] = clip_end
        else:
            g = self.closed[-1]
            clip_end = max(ts, g.get("spellback_end") or 0.0) + dur
            g["spellback_text"] = (g.get("spellback_text", "") + " "
                                   + text).strip()
            g["spellback_end"] = clip_end
            self.playback_end = max(self.playback_end, clip_end)
            g["playback_end"] = self.playback_end
        self.last_audio_at = max(self.last_audio_at or 0.0, clip_end)
        self._last_event_at = clip_end

    def boundary(self, reason: str, ts: float | None = None) -> None:
        if reason not in SIM_CLOSING_REASONS:
            return
        ts = self.clock() if ts is None else ts
        if self._open is None:
            last = self.closed[-1] if self.closed else None
            if (last is not None and last["reason"] == "silence"
                    and reason in SIM_GATE_REASONS
                    and "late_completion_reason" not in last):
                # The model's own completion edge, arriving after the
                # recorder already closed this generation for silence: a
                # late completion of THAT generation, not a new one.
                last["late_completion_reason"] = reason
                last["late_completion_delay_s"] = ts - last["t_close"]
                self.late_completions += 1
                return
            # generation_complete and turn_complete both fire the edge; the
            # second finds nothing open.
            self.empty_boundaries += 1
            return
        self._close(reason, ts)

    def maybe_silence_close(self, now: float | None = None) -> bool:
        """Close the open generation for silence: it holds audio, no tool is
        pending (grace elapsed) and nothing arrived for silence_close_s. This
        is what a person does when the model never sends turn_complete -- they
        just talk. Counted in silence_closes (a model-defect metric)."""
        now = self.clock() if now is None else now
        g = self._open
        if (self.silence_close_s is None or g is None
                or g["t_first_audio"] is None or self.pending_tools
                or now < self._tool_resume_until
                or self._last_event_at is None
                or now - self._last_event_at < self.silence_close_s):
            return False
        self._close("silence", now)
        self.silence_closes += 1
        return True

    def expected_playback_end(self) -> float:
        """Playback end including audio of a generation still open."""
        end = self.playback_end
        g = self._open
        if g is not None and g["t_first_audio"] is not None:
            start = max(end, g["t_first_audio"])
            end = max(start + len(g["pcm"]) / self._bytes_per_s,
                      g["t_last_audio"])
        if g is not None and g["spellback_end"] is not None:
            end = max(end, g["spellback_end"])
        return end

    def _close(self, reason: str, ts: float) -> None:
        g = self._open
        self._open = None
        pcm = bytes(g["pcm"])
        audio_s = len(pcm) / self._bytes_per_s
        if g["t_first_audio"] is not None:
            start = max(self.playback_end, g["t_first_audio"])
            self.playback_end = max(start + audio_s, g["t_last_audio"])
        if g["spellback_end"] is not None:
            self.playback_end = max(self.playback_end, g["spellback_end"])
        if g["tool_calls"] and self.pending_tools == 0:
            # The model's continuation after its tool response belongs to
            # this generation, which just closed.
            self._tool_resume_until = 0.0
        self.closed.append({
            "index": len(self.closed), "reason": reason,
            "t_open": g["t_open"], "t_first_audio": g["t_first_audio"],
            "t_last_audio": g["t_last_audio"], "t_close": ts,
            "audio_s": audio_s,
            "playback_end": (self.playback_end
                             if g["t_first_audio"] is not None
                             or g["spellback_end"] is not None else None),
            "spellback_text": g["spellback_text"],
            "spellback_end": g["spellback_end"],
            "transcript": "".join(g["transcript"]).strip(),
            "tool_calls": list(g["tool_calls"]),
            "field_writes": list(g["field_writes"]),
            "pending_tools_at_close": self.pending_tools,
            "pcm": pcm,
        })

    # -- gate -----------------------------------------------------------
    @property
    def n_closed(self) -> int:
        return len(self.closed)

    def gate_state(self, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        closed_ok = (self._open is None and bool(self.closed)
                     and self.closed[-1]["reason"] in SIM_GATE_REASONS)
        no_pending_tool = (self.pending_tools == 0
                           and now >= self._tool_resume_until)
        playback_ended = now >= self.playback_end
        quiet = (self.last_audio_at is None
                 or now - self.last_audio_at >= self.quiet_window_s)
        return {"open": bool(closed_ok and no_pending_tool
                             and playback_ended and quiet),
                "closed_ok": closed_ok, "no_pending_tool": no_pending_tool,
                "playback_ended": playback_ended, "quiet": quiet}

    def overlap(self, t0: float, t1: float) -> tuple[float, int]:
        """(seconds of model audio that ARRIVED, generations that OPENED) in
        [t0, t1] -- the model talking while the user was speaking."""
        audio_s = sum(n for ts, n in self._audio_log
                      if t0 <= ts <= t1) / self._bytes_per_s
        opened = sum(1 for ts in self._open_log if t0 <= ts <= t1)
        return audio_s, opened

    def public_generation(self, g: dict) -> dict:
        """The JSON-safe view of a closed generation: no PCM, times relative
        to the recorder start."""
        def rel(x):
            return None if x is None else round(x - self.t0, 3)
        return {"index": g["index"], "reason": g["reason"],
                "t_first_audio_s": rel(g["t_first_audio"]),
                "t_close_s": rel(g["t_close"]),
                "audio_s": round(g["audio_s"], 3),
                "playback_end_s": rel(g["playback_end"]),
                "tool_calls": g["tool_calls"],
                "field_writes": g.get("field_writes", []),
                "pending_tools_at_close": g["pending_tools_at_close"],
                "spellback_text": g.get("spellback_text", ""),
                "late_completion_reason": g.get("late_completion_reason"),
                "late_completion_delay_s": (
                    None if g.get("late_completion_delay_s") is None
                    else round(g["late_completion_delay_s"], 3)),
                "transcript": g["transcript"]}


# -- TTS mouth -----------------------------------------------------------

def _strip_wav_header(data: bytes) -> bytes:
    """Cloud TTS LINEAR16 comes back as a WAV container; the harness wants raw
    PCM. Raw input (no RIFF header) is returned unchanged."""
    if data[:4] != b"RIFF":
        return data
    idx = data.find(b"data")
    return data if idx < 0 else data[idx + 8:]


_TTS_CLIENT = {}


def _make_tts_client(project: str | None = None):
    """Cloud TTS client with the quota project bound, mirroring
    sim_user_stt.make_speech_client (lazy import). `project` (the one
    resolve_quota_project() found) wins over the environment."""
    from google.cloud import texttospeech
    project = (project or os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT")
               or os.environ.get("GOOGLE_CLOUD_PROJECT"))
    if project:
        import google.auth
        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds = creds.with_quota_project(project)
        return texttospeech.TextToSpeechClient(credentials=creds)
    return texttospeech.TextToSpeechClient()


def _chirp3_synth_uncached(text: str, voice: str = CHIRP3_VOICE,
                          project: str | None = None) -> bytes:
    """One Chirp3-HD request (no cache), billed to `project`."""
    from google.cloud import texttospeech
    if project not in _TTS_CLIENT:
        _TTS_CLIENT[project] = _make_tts_client(project)
    resp = _TTS_CLIENT[project].synthesize_speech(
        input=texttospeech.SynthesisInput(text=text),
        voice=texttospeech.VoiceSelectionParams(
            language_code="en-US", name=voice),
        audio_config=texttospeech.AudioConfig(
            audio_encoding=texttospeech.AudioEncoding.LINEAR16,
            sample_rate_hertz=_AUDIO_RATE))
    return _strip_wav_header(resp.audio_content)


def synth_chirp3_cached(text: str, voice: str = CHIRP3_VOICE,
                        project: str | None = None) -> bytes:
    """Chirp3-HD -> mono PCM16 @ 16 kHz (LINEAR16 requested at 16000 Hz),
    disk-cached like synth_cached so reruns are network-free."""
    CHIRP3_CACHE.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(f"{voice}|{text}".encode("utf-8")).hexdigest()[:16]
    cached = CHIRP3_CACHE / f"{key}.pcm"
    if cached.exists():
        return cached.read_bytes()
    pcm = _chirp3_synth_uncached(text, voice, project)
    cached.write_bytes(pcm)
    return pcm


class TTSMouth:
    """The simulated user's mouth: text -> 16 kHz PCM, counting characters
    requested (every request is billed as if uncached so a cached rerun does
    not understate a fresh run's cost)."""

    def __init__(self, kind: str, synth_fn):
        self.kind = kind
        self._synth = synth_fn
        self.chars = 0
        self.calls = 0

    def synth(self, text: str) -> bytes:
        self.chars += len(text)
        self.calls += 1
        return self._synth(text)

    @property
    def cost_usd(self) -> float:
        return round(self.chars / 1_000_000 * TTS_USD_PER_MCHAR[self.kind], 6)


def _make_tts(kind: str, project: str | None = None) -> TTSMouth:
    if kind == "chirp3":
        return TTSMouth(
            "chirp3", lambda text: synth_chirp3_cached(text, project=project))
    return TTSMouth("gtts", synth_cached)


def probe_tts(kind: str, project: str | None) -> None:
    """Pre-flight for --tts chirp3: one real (uncached) tiny request before
    any Gemini session opens, so a missing quota project, revoked credential
    or disabled API aborts a run that could not speak anyway. gtts needs no
    probe."""
    if kind != "chirp3":
        return
    try:
        pcm = _chirp3_synth_uncached("Test.", CHIRP3_VOICE, project)
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(
            "Cloud TTS (Chirp3) pre-flight failed (the simulated user could "
            "not speak): %s" % str(exc)[:300])
    if not pcm:
        raise SystemExit("Cloud TTS (Chirp3) pre-flight returned no audio.")


def _make_stt_fn(project: str | None = None):
    """One Cloud STT request per call (v2 method, see sim_user_stt), billed
    to `project` as the quota project."""
    client = _sim_stt.make_speech_client(project)

    def _fn(pcm: bytes) -> dict:
        return _sim_stt.recognize_pcm(client, pcm, SIM_MODEL_AUDIO_RATE)
    return _fn


def _make_gemini_stt_fn():
    """STT through a free-tier Gemini text model (sim_user_stt.
    recognize_pcm_gemini) on GEMINI_API_KEY -- no Cloud STT spend."""
    from google import genai
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        raise SystemExit("--stt gemini needs GEMINI_API_KEY.")
    client = genai.Client(api_key=key)

    def _fn(pcm: bytes) -> dict:
        return _sim_stt.recognize_pcm_gemini(client, pcm, SIM_MODEL_AUDIO_RATE)
    return _fn


def probe_stt(stt_fn) -> None:
    """Pre-flight: one short synthetic clip through the real STT path before
    any Gemini session is opened, so a missing quota project, a revoked
    credential or a disabled API aborts a run that could not log divergence
    anyway. Costs one 15 s billing increment."""
    pcm = b"\x00\x00" * SIM_MODEL_AUDIO_RATE        # 1.0 s of silence
    res = stt_fn(pcm)
    if res.get("verdict") == "STT_ERROR" or res.get("error"):
        raise SystemExit(
            "STT pre-flight failed (divergence logging would be "
            "empty): %s" % res.get("error", "unknown error"))


def build_actor(kind: str, persona):
    if kind == "stub":
        return _sim_actor.StubActor(persona)
    if kind == "gemini":
        # enforce_free_only (required by validate_sim_args for this actor) has
        # already vetted FREE_GEMINI_API_KEY and aliased GEMINI_API_KEY to it,
        # so the actor must not re-reject the equal keys. It still reads only
        # FREE_GEMINI_API_KEY.
        try:
            return _sim_actor.GeminiActor(persona, strict_distinct=False)
        except RuntimeError as exc:
            raise SystemExit(f"--actor gemini unavailable: {exc}")
    try:
        return _sim_actor.HaikuActor(persona)
    except RuntimeError as exc:
        raise SystemExit(f"--actor haiku unavailable: {exc}")


def actor_cost_usd(actor, usage: dict) -> float:
    """Cost of one decision: the actor's own rate card when it has one (the
    Gemini free-tier actor is $0), else the Haiku rates."""
    fn = getattr(actor, "estimate_cost_usd", None)
    return fn(usage) if callable(fn) else _sim_actor.estimate_cost_usd(usage)


# -- run-level guards ------------------------------------------------------

def check_factsheet_against_schema(persona, schema: dict) -> None:
    """Fail fast if the fact sheet names a field the loaded kit does not have
    (kits are not in git: a renamed field must abort the run, not mis-score)."""
    ids = {f["id"] for f in schema.get("fields", [])}
    missing = sorted(set(persona.facts) - ids)
    if missing:
        raise SystemExit(
            f"persona {persona.persona_id!r} fact keys not in the loaded "
            f"schema (kit drift?): {missing}")


def kit_sha256(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# --user sim runs on these schemas; each needs a persona whose form equals the
# schema name and a strict SCHEMAS[...]["expected"] table the persona's true
# values are pinned to (a drift test per persona).
SIM_SCHEMAS = ("w7", "i90-v2")


def resolve_sim_persona(args):
    """The persona for this run: --persona, else the schema's default. An
    unsupported schema is refused here (before any default lookup)."""
    if args.schema not in SIM_SCHEMAS:
        raise SystemExit("--user sim supports --schema %s only for now."
                         % " or ".join(SIM_SCHEMAS))
    if getattr(args, "persona", None):
        return _sim_actor.load_persona(args.persona)
    return _sim_actor.load_default_persona(args.schema)


# Environment switches that make genai.Client(api_key=...) use Vertex.
SDK_VERTEX_SWITCHES = ("GOOGLE_GENAI_USE_VERTEXAI",
                       "GOOGLE_GENAI_USE_ENTERPRISE")


def enforce_free_only(args, env=None) -> None:
    """--free-only: refuse anything Google would bill, then point every AI
    Studio client in this process at the free key.

    GEMINI_API_KEY is not assumed to be free: on the maintainer's machine it
    belongs to the billed project, and a "free" run on it is a paid run. The
    run uses FREE_GEMINI_API_KEY (a project with no billing account). The
    other key variables are overwritten or removed, because the SDK prefers
    GOOGLE_API_KEY over GEMINI_API_KEY when both are set. Both of the SDK's
    "use Google Cloud" switches are removed too: with either set, a client
    built from an API key alone talks to the billed Vertex endpoint."""
    env = os.environ if env is None else env
    free = (env.get("FREE_GEMINI_API_KEY") or "").strip()
    bad = []
    if not free:
        bad.append("FREE_GEMINI_API_KEY is not set")
    elif free in ((env.get("GEMINI_API_KEY") or "").strip(),
                  (env.get("GOOGLE_API_KEY") or "").strip()):
        bad.append("FREE_GEMINI_API_KEY is the same key as GEMINI_API_KEY or "
                   "GOOGLE_API_KEY, so which project it bills is unclear")
    if args.vertex:
        bad.append("Vertex is billed (use a --model with no Vertex id, or "
                   "--no-vertex)")
    if getattr(args, "pro_pass", False):
        bad.append("--pro-pass uses a pro model")
    if getattr(args, "user", "script") == "sim":
        if args.stt != "gemini":
            bad.append("--stt cloud is billed (use --stt gemini)")
        if args.tts != "gtts":
            bad.append(f"--tts {args.tts} is billed (use --tts gtts)")
    if bad:
        raise SystemExit("--free-only refused: " + "; ".join(bad) + ".")
    env["GEMINI_API_KEY"] = free
    for name in ("GOOGLE_API_KEY",) + SDK_VERTEX_SWITCHES:
        env.pop(name, None)


def validate_sim_args(args, persona) -> None:
    """--user sim needs a supported schema and runs the continuous DTI shape."""
    if args.schema not in SIM_SCHEMAS:
        raise SystemExit("--user sim supports --schema %s only for now."
                         % " or ".join(SIM_SCHEMAS))
    if persona.form != args.schema:
        raise SystemExit(f"persona {persona.persona_id!r} is for form "
                         f"{persona.form!r}, not --schema {args.schema!r}.")
    if not getattr(args, "continuous", False) or args.arm != "dti":
        raise SystemExit("--user sim requires --arm dti --continuous.")
    if (getattr(args, "events", "none") != "none"
            or getattr(args, "reactivity", None)):
        raise SystemExit("--user sim does not support --events / --reactivity.")
    if int(getattr(args, "max_user_turns", SIM_DEFAULT_MAX_USER_TURNS)) < 1:
        raise SystemExit("--max-user-turns must be >= 1.")
    if (getattr(args, "actor", "haiku") == "gemini"
            and not getattr(args, "free_only", False)):
        raise SystemExit("--actor gemini needs --free-only (it runs on "
                         "FREE_GEMINI_API_KEY, vetted by that guard).")


# -- scoring helpers -------------------------------------------------------

def count_filled_confirmed(state: dict, fact_fids) -> int:
    """Persona fact fields that are both filled (a value was written; an
    explicit '' counts, it is the declined-optional end state) and confirmed."""
    n = 0
    for fid in fact_fids:
        e = state.get(fid) or {}
        if e.get("value") is not None and e.get("confirmed"):
            n += 1
    return n


def sheet_strings(persona) -> set:
    out = set()
    for f in persona.facts.values():
        out.add(f["answer"])
        out.add(f["spoken"])
        if f.get("spell"):
            out.add(f["spell"])
        if "slip" in f:      # a slip is fact-sheet text: never off-sheet
            out.add(f["slip"]["answer"])
            out.add(f["slip"]["spoken"])
    return out


def count_off_sheet(persona, user_turns: list) -> int:
    """Rendered values whose text is not exactly a fact-sheet string. Zero by
    construction (render() only emits fact strings); computed, not assumed."""
    allowed = sheet_strings(persona)
    return sum(1 for t in user_turns for v in t.get("values_spoken", [])
               if v not in allowed)


def ears_text(gens: list, ears: str) -> str:
    if ears == "stt":
        parts = [(g.get("stt") or {}).get("text", "") for g in gens]
    else:
        parts = [g.get("transcript", "") for g in gens]
    # the name_spellback clip is played by the client, not emitted as model
    # audio, so neither the transcript nor the STT of model PCM contains it
    parts = [" ".join(x for x in (p, g.get("spellback_text", "")) if x)
             for p, g in zip(parts, gens)]
    return " ".join(p.strip() for p in parts if p and p.strip())


def _row_from_delta(i: int, d: dict, rates: dict) -> dict:
    ti, ai = d["_session_text_input_tokens"], d["_session_audio_input_tokens"]
    to, ao = d["_session_text_output_tokens"], d["_session_audio_output_tokens"]
    return {
        "question number": i,
        "audio in tokens": ai,
        "audio in token cost": round(ai * rates["audio_input"], 6),
        "audio out tokens": ao,
        "audio out token cost": round(ao * rates["audio_output"], 6),
        "text in tokens": ti,
        "text in token cost": round(ti * rates["text_input"], 6),
        "text out tokens": to,
        "text out token cost": round(to * rates["text_output"], 6),
        "total tokens": ti + ai + to + ao,
        "total cost": round(ti * rates["text_input"] + ai * rates["audio_input"]
                            + to * rates["text_output"]
                            + ao * rates["audio_output"], 6),
    }


class SimDriver:
    """The simulated-user loop (see section header).

    Injected seams (all offline-testable): `recorder` (turn gate + captured
    generations), `client` (needs `.state`), `actor` (decide(text, history)),
    `tts` (TTSMouth-like: synth(text) -> 16 kHz PCM), `inject` (async
    pcm -> t_end; the activity_start / chunks / activity_end path),
    `stt_fn` (pcm -> recognize_pcm-shaped dict), `on_turn_done` and
    `maintenance` (async hooks).
    """

    def __init__(self, *, persona, actor, recorder, client, tts, inject,
                 stt_fn, ears: str = "transcript",
                 max_user_turns: int = SIM_DEFAULT_MAX_USER_TURNS,
                 timing: SimTiming | None = None, rng=None,
                 on_turn_done=None, maintenance=None, clock=time.monotonic,
                 expected: dict | None = None):
        self.persona = persona
        # The run's strict key (SCHEMAS[...]["expected"] plus any event
        # overrides): what _stored_is_true judges a stored value against.
        self.expected = dict(expected or {})
        self.actor = actor
        self.rec = recorder
        self.client = client
        self.tts = tts
        self.inject = inject
        self.stt_fn = stt_fn
        self.ears = ears
        self.max_user_turns = max_user_turns
        self.timing = timing or SIM_TIMING
        self.rng = rng or random.Random(0)
        self.on_turn_done = on_turn_done
        self.maintenance = maintenance
        self.clock = clock
        self.history: list = []
        self.user_turns: list[dict] = []
        self.gate_violations = 0
        self.gate_timeouts = 0
        self.stalls = 0
        self.render_errors = 0
        self.fallbacks: list[dict] = []
        self.decisions = 0
        self.actor_cost_usd = 0.0
        self.actor_usage = {"input": 0, "output": 0,
                            "cache_read": 0, "cache_creation": 0}
        self.stop_reason: str | None = None
        self.aborted = False
        self.abort_message: str | None = None
        # Field keys whose slip has really been SPOKEN (added when the turn is
        # injected, not when it is merely rendered: a re-decided or timed-out
        # render never reached the model).
        self.slips_spoken: set[str] = set()
        self.generation_records: list[dict] = []
        self._consec_fallbacks = 0
        self._consec_stalls = 0
        self._consec_gate_timeouts = 0
        self.stt_calls = 0
        self.stt_errors = 0
        self.stt_first_error: str | None = None
        self._stt_finalizing = False
        self._stt_sem = asyncio.Semaphore(8)
        self.expected_spellings = [
            f["spell"] for f in persona.facts.values()
            if f.get("spellable") and f.get("spell")]

    # -- state ----------------------------------------------------------
    def _stored_is_true(self, fid) -> bool:
        """The field's stored client value is right by the run's strict key
        (value_matches_expected, the scorer's own comparison, so an any-of
        field such as "USA" for "United States" counts). A field the key
        does not list falls back to the persona's true value."""
        f = self.persona.facts.get(fid)
        if f is None:
            return False
        stored = (self.client.state.get(fid) or {}).get("value")
        if stored is None:
            return False
        exp = self.expected.get(fid)
        return value_matches_expected(
            stored, f.get("value") if exp is None else exp)

    def all_done(self) -> bool:
        state = self.client.state
        for fid in self.persona.facts:
            e = state.get(fid) or {}
            if e.get("value") is None or not e.get("confirmed"):
                return False
        return True

    async def _poll(self, pred, timeout: float, since=None) -> bool:
        """Poll `pred` until true or the deadline. Each poll first lets the
        recorder close a generation the model never completed (silence).
        The deadline is `timeout` after the later of the poll start and
        `since()` (re-read every poll), so legitimate activity -- audio still
        playing, audio still arriving -- pushes it out instead of timing out."""
        t0 = self.clock()
        while True:
            self.rec.maybe_silence_close(self.clock())
            if pred():
                return True
            ref = t0 if since is None else max(t0, since())
            if self.clock() - ref >= timeout:
                return bool(pred())
            await asyncio.sleep(self.timing.poll_s)

    async def wait_gate(self) -> tuple[bool, float]:
        t0 = self.clock()
        # gate_timeout_s runs from when playback is expected to have ended
        # (recomputed as playback extends), not from when waiting began: an
        # 88 s recital is not a stall.
        opened = await self._poll(
            lambda: self.rec.gate_state()["open"], self.timing.gate_timeout_s,
            since=self.rec.expected_playback_end)
        return opened, self.clock() - t0

    # -- STT ------------------------------------------------------------
    async def _ensure_stt(self, gens: list) -> None:
        async def one(g):
            if not g["pcm"]:
                g["stt"] = {"text": "", "confidence": 0.0, "n_results": 0,
                            "seconds": 0.0, "billed_seconds": 0,
                            "verdict": "NO_AUDIO"}
                return
            async with self._stt_sem:
                try:
                    g["stt"] = await asyncio.to_thread(self.stt_fn, g["pcm"])
                except Exception as exc:  # noqa: BLE001
                    g["stt"] = {"text": "", "confidence": 0.0, "n_results": 0,
                                "seconds": 0.0, "billed_seconds": 0,
                                "verdict": "STT_ERROR",
                                "error": str(exc)[:200]}
        todo = [g for g in gens if "stt" not in g]
        if todo:
            await asyncio.gather(*(one(g) for g in todo))
            for g in todo:
                v = g["stt"].get("verdict")
                if v in ("NO_AUDIO", "TOO_SHORT"):
                    continue       # never sent to Cloud STT
                self.stt_calls += 1
                if v == "STT_ERROR":
                    self.stt_errors += 1
                    if self.stt_first_error is None:
                        self.stt_first_error = g["stt"].get("error")
            if (self.stt_calls >= SIM_STT_FIRST_K
                    and self.stt_errors == self.stt_calls
                    and not self._stt_finalizing):
                raise SimAbort(
                    "Cloud STT failed on every one of its first %d calls "
                    "(first error: %s)" % (self.stt_calls,
                                           self.stt_first_error),
                    reason="stt_failure")

    def divergence_report(self) -> dict:
        """Is the divergence log trustworthy? A run whose STT mostly failed
        has an empty log and must not look healthy."""
        rate = (round(self.stt_errors / self.stt_calls, 4)
                if self.stt_calls else None)
        return {"valid": bool(self.stt_calls
                              and rate <= SIM_MAX_STT_ERROR_RATE),
                "stt_calls": self.stt_calls, "stt_errors": self.stt_errors,
                "stt_error_rate": rate,
                "first_error": self.stt_first_error}

    async def finalize_divergence(self) -> list[dict]:
        """One STT pass per generation (reused when ears=stt), then the v2
        scorer. Returns the per-generation records written to the run file."""
        self._stt_finalizing = True      # report, do not raise: the session is over
        await self._ensure_stt(self.rec.closed)
        out = []
        for g in self.rec.closed:
            score = _sim_stt.score_generation(
                g["transcript"], g.get("stt"), self.expected_spellings)
            out.append({"persona_id": self.persona.persona_id,
                        **self.rec.public_generation(g), "score": score,
                        "stt_error": (g.get("stt") or {}).get("error")})
        self.generation_records = out
        return out

    # -- decisions --------------------------------------------------------
    def _note_decision(self, turn_no: int, decision) -> None:
        self.decisions += 1
        self.actor_cost_usd += actor_cost_usd(self.actor, decision.usage)
        for k in self.actor_usage:
            self.actor_usage[k] += int(decision.usage.get(k, 0) or 0)
        if decision.fallback_used:
            raw = decision.raw if isinstance(decision.raw, dict) else {}
            err = raw.get("error")
            self.fallbacks.append({"turn": turn_no, "error": err})
            self._consec_fallbacks += 1
            if self._consec_fallbacks >= self.timing.max_consecutive_fallbacks:
                raise SimAbort(
                    f"actor fell back to the stub on "
                    f"{self._consec_fallbacks} consecutive decisions (last "
                    f"error: {err}). A broken API key or model id must not "
                    f"produce a fake Haiku run.")
        else:
            self._consec_fallbacks = 0

    def _render(self, decision):
        try:
            return _sim_actor.render(decision.move, decision.field_key,
                                     self.persona, self.rng,
                                     slips_spoken=self.slips_spoken), None
        except ValueError as exc:
            self.render_errors += 1
            return (_sim_actor.render("acknowledge", _sim_actor.NONE_KEY,
                                      self.persona, self.rng), str(exc))

    # -- the loop ---------------------------------------------------------
    async def run(self) -> None:
        try:
            await self._loop()
        except SimAbort as exc:
            self.aborted = True
            self.abort_message = str(exc)
            self.stop_reason = exc.reason

    async def _loop(self) -> None:
        rec, timing = self.rec, self.timing
        # Two marks into rec.closed: `cursor` = what has been HEARD (ears and
        # history start there, so a generation closed after the decision's
        # view is still heard next turn); `watermark` = generations closed
        # when the user's last injection ENDED -- the model's reply to that
        # turn is a generation closing after it. 0 before any injection, so
        # the first wait is for the greeting.
        cursor = 0
        watermark = 0
        prev_turn = None
        while True:
            got = await self._poll(
                lambda: rec.n_closed > watermark, timing.response_timeout_s,
                since=lambda: rec._last_event_at or 0.0)
            # _consec_stalls counts consecutive RESPONSE stalls (no model
            # generation after waiting); any received generation resets it,
            # whether or not a user turn preceded. Gate timeouts have their
            # own streak (_consec_gate_timeouts), reset only when the user
            # actually speaks.
            if got:
                self._consec_stalls = 0
            else:
                self.stalls += 1
                self._consec_stalls += 1
            if prev_turn is not None:
                prev_turn["response_stalled"] = not got
                if timing.usage_settle_s:
                    await asyncio.sleep(timing.usage_settle_s)
                if self.on_turn_done is not None:
                    await self.on_turn_done(prev_turn)
                prev_turn = None
            if self.all_done():
                self.stop_reason = "complete"
                return
            if len(self.user_turns) >= self.max_user_turns:
                self.stop_reason = "max_user_turns"
                return
            if (self._consec_stalls >= timing.max_consecutive_stalls
                    or self._consec_gate_timeouts
                    >= timing.max_consecutive_stalls):
                self.stop_reason = "stalls"
                return
            if self.maintenance is not None:
                await self.maintenance(len(self.user_turns) + 1)
            turn_no = len(self.user_turns) + 1
            redecides = 0
            opened = False
            while True:
                n_seen = rec.n_closed
                gens = rec.closed[cursor:n_seen]
                if self.ears == "stt":
                    await self._ensure_stt(gens)
                text = ears_text(gens, self.ears)
                decision = await self.actor.decide(text, self.history)
                self._note_decision(turn_no, decision)
                actor_decision = decision
                decision, referee = _sim_actor.referee(
                    decision, text, self.history, self.persona,
                    self.slips_spoken)
                referee_veto = None
                if (referee == "reject_to_confirm"
                        and not self._stored_is_true(
                            actor_decision.field_key)):
                    # The read-back holds the true value, but so might a
                    # wrong one: extra tokens ("Ana Lucia" for "Ana") or
                    # another field's identical value in a summary. Confirm
                    # only when the value that would be confirmed is right
                    # (bd polyglot-pdf-ya4vi.4); otherwise the reject stands.
                    decision, referee = actor_decision, None
                    referee_veto = "stored_value_wrong"
                rendered, render_error = self._render(decision)
                pcm = await asyncio.to_thread(self.tts.synth, rendered.text)
                opened, waited = await self.wait_gate()
                if not opened:
                    break
                if rec.n_closed == n_seen or redecides >= timing.max_redecide:
                    break
                redecides += 1
            if not opened:
                self.gate_timeouts += 1
                self.stalls += 1
                self._consec_gate_timeouts += 1
                continue
            self._consec_gate_timeouts = 0
            now = self.clock()
            gate = rec.gate_state(now)
            turn = {
                "persona_id": self.persona.persona_id, "turn": turn_no,
                "t_start_s": round(now - rec.t0, 3),
                "move": rendered.move, "field_key": rendered.field_key,
                "text": rendered.text, "values_spoken": rendered.values_spoken,
                "slip": bool(rendered.slip),
                "referee": referee, "referee_veto": referee_veto,
                # The actor's own verdict, before the referee: on an override
                # this is the only record of which field the actor rejected
                # (bd polyglot-pdf-my0xl).
                "actor_move": actor_decision.move,
                "actor_field_key": actor_decision.field_key,
                "ears": self.ears, "ears_text": text,
                "generations_heard": [g["index"] for g in gens],
                "heard_silence_closed": any(
                    g["reason"] == "silence" for g in gens),
                "gate_open_at_start": bool(gate["open"]), "gate_state": gate,
                "gate_wait_s": round(waited, 3), "redecides": redecides,
                "fallback_used": bool(decision.fallback_used),
                "decision_valid": bool(decision.valid),
                "decision_error": (decision.raw.get("error")
                                   if decision.fallback_used
                                   and isinstance(decision.raw, dict) else None),
                "render_error": render_error,
                "actor_usage": dict(decision.usage),
                "actor_cost_usd": round(
                    actor_cost_usd(self.actor, decision.usage), 6),
                "actor_latency_s": round(decision.latency_s, 3),
                "tts_chars": len(rendered.text),
                "response_stalled": None,
                "overlap_audio_s": 0.0, "overlapped": False,
                "gate_violation": False,
            }
            self.user_turns.append(turn)
            if rendered.slip:
                self.slips_spoken.add(rendered.field_key)
            # The cursor is the view the decision was made on: generations
            # that closed after it (a redecide cap hit while the model kept
            # talking) are heard by the NEXT turn, not skipped.
            cursor = n_seen
            turn["_t_end"] = await self.inject(pcm)
            watermark = rec.n_closed
            # A violation is the real thing: the gate was shut when the user
            # started, or the model emitted audio / opened a generation
            # while the user's speech was being injected.
            ov_s, ov_gens = rec.overlap(now, turn["_t_end"])
            turn["overlap_audio_s"] = round(ov_s, 3)
            turn["overlapped"] = bool(ov_s > 0 or ov_gens)
            turn["gate_violation"] = bool(
                not gate["open"] or turn["overlapped"])
            if turn["gate_violation"]:
                self.gate_violations += 1
            self.history.append(_sim_actor.history_entry(text, decision))
            prev_turn = turn
            print(f"[u{turn_no:03d}] {rendered.move} {rendered.field_key}"
                  f"{' (FALLBACK)' if decision.fallback_used else ''}",
                  flush=True)

    def public_user_turns(self) -> list[dict]:
        return [{k: v for k, v in t.items() if not k.startswith("_")}
                for t in self.user_turns]


def count_corrections(driver: "SimDriver", fill_accuracy: dict) -> dict:
    """The unhappy-path ledger (personas whose facts carry slips).

    slips_spoken: fields whose first answer spoke the wrong (slip) value.
    slips_corrected: of those, fields that END holding the true value
    (correct against the strict key, i.e. NOT still holding the slip).
    fields_uncorrected: the rest. reject_and_correct_turns: how many injected
    turns rejected a read-back -- the move AFTER the referee, so it counts
    referee-made rejects and leaves out actor rejects the referee flipped
    (see referee_overrides). All zero for a persona with no slips."""
    ok = {d["field_id"]: bool(d.get("ok"))
          for d in (fill_accuracy.get("detail") or [])}
    spoken = sorted(driver.slips_spoken)
    corrected = [fid for fid in spoken if ok.get(fid)]
    return {
        "facts_with_slips": sum(1 for f in driver.persona.facts.values()
                                if "slip" in f),
        "slips_spoken": len(spoken),
        "slips_corrected": len(corrected),
        "fields_uncorrected": [fid for fid in spoken if fid not in corrected],
        "reject_and_correct_turns": sum(
            1 for t in driver.user_turns if t["move"] == "reject_and_correct"),
    }


def count_referee_overrides(driver: "SimDriver") -> dict:
    """How often the deterministic referee overrode the actor's verdict on a
    read-back (sim_user.actor.referee), per direction, over injected turns."""
    out = {"reject_to_confirm": 0, "confirm_to_reject": 0}
    for t in driver.user_turns:
        label = t.get("referee")
        if label in out:
            out[label] += 1
    return out


# The sim_user keys copied into meta.json. referee_overrides rides along with
# corrections: the referee shapes the reject count, so a reader of one needs
# the other (bd polyglot-pdf-my0xl).
META_SIM_USER_KEYS = (
    "persona_id", "kit_sha256", "filled_confirmed", "off_sheet_values",
    "corrections", "referee_overrides", "gate_violations", "user_turns",
    "stalls", "stop_reason", "aborted")


def project_sim_meta(sim_summary: dict) -> dict:
    """The meta.json projection of build_sim_summary's result."""
    return {k: sim_summary[k] for k in META_SIM_USER_KEYS}


def build_sim_summary(*, driver: SimDriver, args_view: dict, fill_accuracy: dict,
                      headline: dict, kit_hash: str,
                      divergence: dict) -> dict:
    """The per-run sim block. The two scores are never mixed:
    filled_confirmed (comparable with the scripted benchmark) and
    correct_vs_factsheet (the strict scorer)."""
    persona = driver.persona
    fids = list(persona.facts)
    fb = len(driver.fallbacks)
    tts = driver.tts
    actor_usd = round(driver.actor_cost_usd, 6)
    gemini_usd = headline.get("voice_usd", 0.0)
    sidecar_usd = headline.get("text_usd", 0.0)
    stt_usd = divergence.get("stt_cost_usd", 0.0)
    total = round(gemini_usd + sidecar_usd + actor_usd + tts.cost_usd + stt_usd, 6)
    return {
        "persona_id": persona.persona_id,
        "kit_sha256": kit_hash,
        **args_view,
        "filled_confirmed": count_filled_confirmed(driver.client.state, fids),
        "fact_fields": len(fids),
        "correct_vs_factsheet": {k: fill_accuracy.get(k)
                                 for k in ("matched", "total", "accuracy")},
        "off_sheet_values": count_off_sheet(persona, driver.user_turns),
        "corrections": count_corrections(driver, fill_accuracy),
        "referee_overrides": count_referee_overrides(driver),
        "gate_violations": driver.gate_violations,
        "gate_timeouts": driver.gate_timeouts,
        # model-defect metrics: generations the recorder had to close because
        # the model never sent turn_complete, and completions that arrived
        # after such a close.
        "silence_closes": driver.rec.silence_closes,
        "spellback_clips": driver.rec.spellback_clips,
        "late_completions": driver.rec.late_completions,
        "user_turns": len(driver.user_turns),
        "stalls": driver.stalls,
        "render_errors": driver.render_errors,
        "stop_reason": driver.stop_reason,
        "aborted": driver.aborted,
        "abort_message": driver.abort_message,
        "fallbacks": {
            "count": fb,
            "rate": (round(fb / driver.decisions, 4)
                     if driver.decisions else None),
            "errors": driver.fallbacks},
        "generations": len(driver.rec.closed),
        "divergence": divergence,
        "divergence_valid": driver.divergence_report()["valid"],
        "stt": driver.divergence_report(),
        "tts": {"kind": tts.kind, "chars": tts.chars, "calls": tts.calls},
        "actor_usage": dict(driver.actor_usage),
        "cost": {
            "gemini_live_usd": gemini_usd,
            "sidecar_text_usd": sidecar_usd,
            "actor_usd": actor_usd,
            "tts_usd": tts.cost_usd,
            "stt_usd": stt_usd,
            "total_usd": total,
        },
    }


def write_sim_records(path: Path, *, run_meta: dict, summary: dict,
                      driver: SimDriver) -> None:
    """The committed per-run record: meta, summary, one record per model
    generation and per user turn, every record carrying its persona id. No
    PCM (the generation views come from public_generation)."""
    doc = {
        "persona_id": driver.persona.persona_id,
        "run_meta": run_meta,
        "summary": summary,
        "generations": driver.generation_records,
        "user_turns": driver.public_user_turns(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2, default=str), encoding="utf-8")


# ------------------------------------------------------------------- driver

def _make_settings(arm: str, trigger: int, window: int, compression: bool = False,
                   continuous: bool = False, derive_compression: bool = False,
                   session_resume: bool = True):
    # The production code defaults are continuous-DTI (bd polyglot-pdf-7872:
    # USE_DTI / CONTINUOUS_SESSION / CONTEXT_COMPRESSION_ENABLED all default ON),
    # so every arm PINS its full mode explicitly -- a future default flip must
    # never silently relabel an arm's measured configuration (the el92 /
    # section-reset-jit failure class). The driver still emulates the session
    # LIFECYCLE itself for --continuous runs, but the SETTINGS flag must be True
    # there (E0 pilot finding, bd polyglot-pdf-0cyu): the two production
    # consumers must fire -- _build_tool_declarations drops switch_section (the
    # E0 model actually CALLED the deprecated tool from the 7-tool catalog;
    # production continuous runs 6 tools) and the SI suppresses the
    # "Section N of M" counters. Neither consumer touches the driver's
    # switch_to_section reconnect vehicle (verified: only those two reads).
    # Non-continuous arms keep False, exactly as every historical run measured.
    overrides = {
        "USE_DTI": False,
        "CONTINUOUS_SESSION": bool(continuous),
        "CONTEXT_COMPRESSION_ENABLED": False,
    }
    if arm == "sliding-window":
        overrides.update({
            "CONTEXT_COMPRESSION_ENABLED": True,
            "CONTEXT_COMPRESSION_TRIGGER_TOKENS": trigger,
            "CONTEXT_COMPRESSION_WINDOW_TOKENS": window,
            # This arm applies the EXACT --trigger/--window the operator asked for;
            # disable per-form derivation (default-on under DTI, bd jnjj.35) so the
            # adapter honors the fixed values instead of silently auto-sizing while
            # the run metadata still records the requested fixed numbers.
            "CONTEXT_COMPRESSION_DERIVE_FROM_SI_FLOOR": False,
        })
    elif arm == "naive":
        # The naive baseline (bd polyglot-pdf-wiadk): same settings shape as
        # unbounded (no DTI, no compression, no resets -- the `overrides`
        # dict above already pins exactly that), pinned again here explicitly
        # so a future default flip cannot silently relabel this arm's
        # measured configuration (same doctrine as every other branch in this
        # function). The SI mutation (booklet appended) happens at the driver
        # call site, not here -- Settings carries no "extra SI text" knob.
        #
        # Tool catalog: a naive builder declares only the tools its own flow
        # needs (fill, confirm, status, field navigation, skip). It has no
        # secretary (ask_secretary is THIS app's architecture -- the first
        # naive smoke measured the model actually calling it and burning a
        # whole ~29k-token context re-send on the fail-open), no spell-back
        # TTS pipeline, and no section machinery (a stray switch_section
        # call would open a second session and violate the arm's
        # single-session premise).
        _naive_base = _config.Settings()
        overrides.update({
            "TOOL_DECLARATIONS": [
                d for d in _naive_base.TOOL_DECLARATIONS
                if d.get("name") not in ("ask_secretary", "switch_section")
            ],
            "SPELLBACK_TOOL_ENABLED": False,
            # Session resumption (bd polyglot-pdf-2nikx). Production ships this
            # OFF (config.py default) -- the naive arm's driver loop opts IN so
            # an unhappy-path run that hits the derailment guard's model-wedge
            # condition can reconnect with Gemini's server-side context
            # preserved and keep going, instead of aborting the whole run. The
            # naive arm has no client-owns-state handshake to rebuild a fresh
            # session from (single continuous session, no section machinery),
            # so this is the only way to survive a wedge without discarding the
            # scripted plan. --no-session-resume reproduces the pre-2nikx
            # behavior (old runs, incl. the wedged
            # costs_i90-v2_2.5_naive_unhappy_20260828T035215Z artifact this
            # bead responds to).
            "SESSION_RESUMPTION_ENABLED": bool(session_resume),
        })
    elif arm == "section-reset-jit":
        # The JIT SI mode was REMOVED (bd polyglot-pdf-en2j): USE_JIT_SCHEMA no
        # longer exists, so this arm can no longer render a distinct JIT manifest
        # SI -- it would silently measure the legacy full-SI while labeling the
        # output "section-reset-jit" (mislabeled cost data). Fail loudly instead of
        # producing misleading numbers (bd polyglot-pdf-el92). Use --arm dti for the
        # shipped reduced-SI cost path, or --arm section-reset for the full-SI
        # baseline.
        raise SystemExit(
            "--arm section-reset-jit is removed: the JIT SI mode was deleted in bd "
            "polyglot-pdf-en2j. Use --arm dti (shipped reduced-SI) or --arm "
            "section-reset (full-SI baseline)."
        )
    elif arm == "dti":
        # The Dynamic Turn Injection cost arm (bd polyglot-pdf-jnjj.25): same
        # per-section-reset flow + JIT-shaped handshake, but USE_DTI makes
        # build_form_context render the TINY DTI SI (static backbone + only the
        # current field's guidance) and each next field's guidance rides the
        # confirm_field tool response (client-supplied; the FakeClient sends the
        # next field's schema on next_field_hint_response). This is the production
        # DTI principal path -- jnjj.22.
        overrides["USE_DTI"] = True

    # --compression layers calibrated context-window eviction onto the arm (the
    # jnjj.25-folded eviction experiment, formerly jnjj.34). jnjj.25 found DTI's
    # per-field guidance ACCUMULATES within a section, cancelling the SI saving;
    # eviction should purge that stale guidance turn-over-turn. Calibration: the
    # window must EXCEED the unevictable SI+tools floor (~1978 tok for the DTI SI on
    # the I-90) -- else compression fires on turn 1 and the data is incomparable --
    # but be tight enough to evict accumulated guidance; the trigger sits above the
    # window so a couple of fields' guidance must pile up before eviction. Defaults:
    # window 2500 (floor + the current field's guidance headroom), trigger 3500.
    if compression and arm != "sliding-window":
        overrides["CONTEXT_COMPRESSION_ENABLED"] = True
        if derive_compression:
            # DEPLOY-FIDELITY MODE (bd polyglot-pdf-89mt). Production derives the
            # window per-form from THIS form's SI+tools floor plus its inline
            # injection budget (CONTEXT_COMPRESSION_DERIVE_FROM_SI_FLOOR defaults
            # TRUE and FormFillingService passes the budget), so a run that pins
            # --trigger/--window measures a configuration NOBODY DEPLOYS. Leave
            # derivation on and let the adapter size it.
            #
            # This matters more than it looks: the harness's --trigger/--window
            # DEFAULTS are 12000/9000, so simply passing --compression without
            # thinking measured eviction at roughly twice production's threshold.
            overrides["CONTEXT_COMPRESSION_DERIVE_FROM_SI_FLOOR"] = True
        else:
            overrides["CONTEXT_COMPRESSION_TRIGGER_TOKENS"] = trigger
            overrides["CONTEXT_COMPRESSION_WINDOW_TOKENS"] = window
            # Honor the EXACT --trigger/--window for this calibration sweep: turn OFF
            # the production per-form derivation (default-on under DTI, bd jnjj.35),
            # which would otherwise auto-size the window and ignore the CLI values --
            # silently, while the run metadata still records the requested fixed pair.
            overrides["CONTEXT_COMPRESSION_DERIVE_FROM_SI_FLOOR"] = False

    s = _config.Settings(**overrides)
    # Labeled deviation from deploy config: DISABLE automatic VAD so the explicit
    # activity brackets are actually honored (deterministic synthetic-turn
    # boundaries). The old "neutralized sensitivities" (UNSPECIFIED) did NOT
    # disable automatic VAD -- the adapter no-ops manual brackets in native mode,
    # so turn ends were detected by the server's VAD on the gTTS audio. AI Studio
    # tolerated that; Vertex intermittently misses a gTTS utterance end and the
    # model hangs ~41s until the NEXT utterance's audio flushes it (past the 40s
    # _wait_turn timeout -> the harness barges in -> escalating desync -> wedge;
    # observed 2026-07-05 on two 30q continuous runs, both dying ~q8). With
    # explicit activity brackets (the h04c design) the adapter sends real
    # ActivityStart/End and _build_vad_settings sends {'disabled': True}.
    #
    # This block used to force that here. It is gone because it is now the ONLY
    # behavior (bd polyglot-pdf-v1m8g retired native VAD), so there is nothing to
    # override -- and the knobs it set no longer exist on Settings, which is a
    # Pydantic model and rejects them.
    return s


def _price_delta(d: dict, rates: dict) -> dict:
    """Price one CounterTracker delta. Shared by the per-QUESTION CSV row and
    the per-TURN meta record so the two can never drift apart (bd 89mt)."""
    ti = d["_session_text_input_tokens"]
    ai = d["_session_audio_input_tokens"]
    to = d["_session_text_output_tokens"]
    ao = d["_session_audio_output_tokens"]
    return {
        "text_in_cost": ti * rates["text_input"],
        "audio_in_cost": ai * rates["audio_input"],
        "text_out_cost": to * rates["text_output"],
        "audio_out_cost": ao * rates["audio_output"],
        "total_cost": (ti * rates["text_input"] + ai * rates["audio_input"]
                       + to * rates["text_output"] + ao * rates["audio_output"]),
    }


class CounterTracker:
    """Per-question deltas over the adapter's cumulative per-modality counters,
    robust to the counter reset a section-restart causes."""

    FIELDS = ("_session_text_input_tokens", "_session_audio_input_tokens",
              "_session_text_output_tokens", "_session_audio_output_tokens",
              "_session_total_tokens")

    def __init__(self, adapter):
        self.adapter = adapter
        self.base = {f: 0 for f in self.FIELDS}

    def snapshot(self) -> dict:
        return {f: getattr(self.adapter, f, 0) or 0 for f in self.FIELDS}

    def delta_and_advance(self) -> dict:
        cur = self.snapshot()
        if cur["_session_total_tokens"] < self.base["_session_total_tokens"]:
            # Session restarted (section switch): counters reset to 0; the new
            # session's whole accumulation since restart belongs to this delta.
            self.base = {f: 0 for f in self.FIELDS}
        delta = {f: cur[f] - self.base[f] for f in self.FIELDS}
        self.base = cur
        return delta


class TokenRateGovernor:
    """Keeps a run under a tokens-per-minute cap (the AI Studio free tier caps
    gemini-4-live at 65,000 input tokens per minute; bd polyglot-pdf-r3ham.30).

    record() logs each user turn's model input tokens (text + audio in);
    wait_for_room() holds the NEXT turn until the tokens recorded in the
    trailing window, plus an estimate of that turn (the largest of the last
    three), fit under the budget. The hold happens before the user speaks, so
    it never counts as model latency; report() states how long pacing held
    the run. A single turn larger than the whole budget cannot fit: it waits
    for an empty window, then goes, and is counted as over_budget_turns."""

    def __init__(self, budget: int, window_s: float = 60.0,
                 clock=time.monotonic, sleep=asyncio.sleep):
        self.budget = int(budget)
        self.window_s = window_s
        self.clock = clock
        self.sleep = sleep
        self.log: list = []          # (ts, tokens) of recorded turns
        self.recent: list = []       # last per-turn token counts
        self.waits = 0
        self.wait_s = 0.0
        self.over_budget_turns = 0
        self.max_window_tokens = 0

    def record(self, tokens: int) -> None:
        tokens = max(0, int(tokens or 0))
        self.log.append((self.clock(), tokens))
        self.recent = (self.recent + [tokens])[-3:]
        self.max_window_tokens = max(self.max_window_tokens,
                                     self.window_tokens())

    def window_tokens(self) -> int:
        now = self.clock()
        self.log = [(t, n) for t, n in self.log if now - t < self.window_s]
        return sum(n for _, n in self.log)

    def estimate(self) -> int:
        return max(self.recent) if self.recent else 0

    async def wait_for_room(self) -> float:
        est = self.estimate()
        if est > self.budget:
            self.over_budget_turns += 1
        waited = 0.0
        while True:
            used = self.window_tokens()      # also drops expired entries
            if not self.log or used + est <= self.budget:
                break
            pause = max(0.05, self.log[0][0] + self.window_s - self.clock())
            await self.sleep(pause)
            waited += pause
        if waited:
            self.waits += 1
            self.wait_s += waited
        return waited

    def report(self) -> dict:
        return {"tpm_budget": self.budget, "window_s": self.window_s,
                "waits": self.waits, "wait_s": round(self.wait_s, 1),
                "over_budget_turns": self.over_budget_turns,
                "max_window_tokens": self.max_window_tokens}


async def _wait_turn(adapter, tracker_field="_session_total_tokens",
                     last=0, timeout=40.0) -> int:
    waited = 0.0
    while waited < timeout:
        await asyncio.sleep(0.5)
        waited += 0.5
        cur = getattr(adapter, tracker_field, 0) or 0
        if cur > last:
            await asyncio.sleep(1.2)  # settle: trailing usage events
            return getattr(adapter, tracker_field, 0) or 0
    return last  # timed out; caller records a stall


async def run(args) -> int:
    # Vertex is the DEFAULT (bd polyglot-pdf-kbi1): AI Studio is not currently
    # available to this project, and the deployed demo runs Vertex anyway, so
    # this is also the deploy-faithful path. --no-vertex opts back into AI
    # Studio (needs GEMINI_API_KEY) and is REQUIRED for --model 3.1, which has
    # no Vertex id. google-genai's Client(vertexai=True, project=...,
    # location=...) reads the ADC file directly; no GOOGLE_GENAI_USE_VERTEXAI
    # env needed on this constructor-arg path.
    if args.vertex and MODELS[args.model]["vertex"] is None:
        # 3.1 is AI-Studio-only (backend/config.py: "There is no Vertex 3.1
        # (premium) id yet"); connecting it to Vertex 1008s. Vertex is now the
        # DEFAULT (bd kbi1), so a bare `--model 3.1` must fall BACK to AI
        # Studio rather than fail on a default the user never chose -- an
        # EXPLICIT --vertex with 3.1 is still a contradiction we refuse.
        # Distinguish an EXPLICIT --vertex from the new default=True. A literal
        # `"--vertex" in sys.argv` misses argparse's legal abbreviations
        # (--vert, --verte), silently overriding an explicit ask instead of
        # refusing it (bd kbi1 round 2). Match any unambiguous prefix of the
        # real flag, which is exactly what argparse itself accepts.
        # argparse accepts ANY unambiguous prefix, down to "--v" -- an earlier
        # fix stopped at "--vert" and still missed --v/--ve/--ver (bd kbi1
        # outer review). Treat every prefix of "--vertex" longer than "--" as
        # explicit; "--no-vertex" is a different string and never matches.
        explicit_vertex = any(
            len(a) > 2 and "--vertex".startswith(a) for a in sys.argv)
        if explicit_vertex:
            print(f"--vertex is not available for --model {args.model}: "
                  "that Live model has no Vertex id (AI-Studio-only). "
                  "Use --model 3.8, or --no-vertex with GEMINI_API_KEY.")
            return 1
        print(f"--model {args.model} has no Vertex id; falling back to the "
              "AI Studio path (needs GEMINI_API_KEY).", flush=True)
        args.vertex = False
    if getattr(args, "tpm_budget", None) is not None and (
            getattr(args, "user", "scripted") != "sim" or args.tpm_budget < 1):
        print("--tpm-budget needs --user sim and a positive budget.")
        return 1
    if getattr(args, "free_only", False):
        enforce_free_only(args)
    if not args.vertex and not os.getenv("GEMINI_API_KEY"):
        print("GEMINI_API_KEY not set; cannot run "
              "(the AI Studio path needs a key; Vertex is the default -- "
              "drop --no-vertex, or use --model 3.8).")
        return 1
    # --events unhappy is the E3 scenario and is meant to run on --path
    # unhappy globally (see the mix=0 comment below: "E3 runs --path unhappy
    # globally; no per-step mix"). Without this guard, a run invoked with
    # --events unhappy but the --path default (happy) silently measures a
    # mostly-happy session mislabeled as the unhappy arm (bd polyglot-pdf-3gt9).
    if (getattr(args, "events", "none") == "unhappy" and args.path == "happy"
            and not getattr(args, "allow_path_mismatch", False)):
        raise SystemExit(
            "--events unhappy combined with --path happy silently measures a "
            "mostly-happy session mislabeled as the unhappy (E3) arm. Pass "
            "--path unhappy to match, or --allow-path-mismatch to override.")
    # --schema i90-full (bd polyglot-pdf-n86b): the full-form stress-test plan,
    # generated from the g1b answer key at run time (build-time guards inside
    # abort before any live spend). Requires the continuous-DTI production shape.
    if args.schema == "i90-full":
        if not (args.arm == "dti" and args.continuous):
            print("--schema i90-full requires --arm dti --continuous "
                  "(the production continuous-DTI shape it measures).")
            return 1
        _full = _ffs.build_full_form_plan(
            _ffs.load_schema(), lang=getattr(args, "lang", "en"))
        SCHEMAS["i90-full"] = {"path": I90_SCHEMA_PATH,
                               "questions": _full["questions"],
                               "expected": _full["expected"],
                               "auto_apply": _full["auto_apply"]}
    elif getattr(args, "events", "none") != "none" or getattr(args, "reactivity", None):
        print("--events / --reactivity are only defined for --schema i90-full.")
        return 1

    # Simulated user (bd polyglot-pdf-tmu0f): validate EVERYTHING that can be
    # checked before any live spend -- persona, flags, actor credentials, and
    # (after the schema loads) the fact sheet against the kit.
    sim_mode = getattr(args, "user", "script") == "sim"
    sim_persona = None
    sim_actor = None
    sim_stt_fn = None
    sim_project = None
    kit_hash = None
    if sim_mode:
        sim_persona = resolve_sim_persona(args)
        validate_sim_args(args, sim_persona)
        sim_actor = build_actor(getattr(args, "actor", "haiku"), sim_persona)
        # STT is needed for the divergence log in BOTH ears modes; prove it
        # works (quota project, credentials, API enabled) before spending a
        # Gemini session.
        if getattr(args, "stt", "cloud") == "gemini":
            sim_stt_fn = _make_gemini_stt_fn()
        else:
            sim_project = resolve_quota_project()
            sim_stt_fn = _make_stt_fn(sim_project)
        probe_stt(sim_stt_fn)
        # Same for the mouth: Chirp3 is a paid Google API with the same
        # quota-project requirement as STT.
        probe_tts(getattr(args, "tts", "gtts"), sim_project)

    schema = load_schema(args.schema)
    if sim_mode:
        check_factsheet_against_schema(sim_persona, schema)
        kit_hash = kit_sha256(SCHEMAS[args.schema]["path"])
    # Drift guard (bd jnjj.7): abort BEFORE spending live-Gemini money if the
    # expected-canon table no longer matches the kit's option vocabulary.
    _assert_expected_canon_matches_schema(
        {f["id"]: f for f in schema.get("fields", [])},
        SCHEMAS[args.schema].get("expected") or {})
    # Default (args.questions is None) runs the WHOLE plan for the chosen schema, so
    # a default --schema i90 run exercises all 3 sections completely (a fixed default
    # of 20 silently truncated the 25-question I-90 plan mid-section-3; fresh-eyes
    # bd jnjj.24). An explicit --questions N still caps the run.
    _all_questions = SCHEMAS[args.schema]["questions"]
    plan = _all_questions if args.questions is None else _all_questions[: args.questions]
    if sim_mode:
        # The persona's fact sheet IS the plan: every fact field is asked and
        # scored. Plan-shaped so score_fill_accuracy / the continuous
        # handshake consume it unchanged; --questions does not apply.
        plan = [{"field_id": fid} for fid in sim_persona.facts]

    # Scenario events (bd polyglot-pdf-eh1h): weave the event script into the
    # plan. `steps` is what the driver walks; `plan` stays the QUESTION list
    # (fill scoring + section mapping). Legacy schemas: steps == plan.
    expected_tbl = dict(SCHEMAS[args.schema].get("expected") or {})
    planted_groups: list = []
    reactivity_event = None
    if getattr(args, "reactivity", None):
        suite = {r["name"]: r for r in _se.REACTIVITY_SUITE}
        if args.reactivity not in suite:
            print(f"--reactivity must be one of {sorted(suite)}")
            return 1
        r = suite[args.reactivity]
        plan = plan[: r["questions"]]
        reactivity_event = dict(r["event"])
        steps = list(plan) + [reactivity_event]
        if (reactivity_event.get("event") == "navigate_back"
                and reactivity_event.get("expected_after") is not None):
            expected_tbl[reactivity_event["target_field_id"]] = \
                reactivity_event["expected_after"]
    elif getattr(args, "events", "none") != "none":
        ev_script = list(_se.STANDARD_EVENTS)
        mix = args.mix_unhappy
        if args.events == "unhappy":
            ev_script += _se.UNHAPPY_EXTRA_PLANTS
            mix = 0  # E3 runs --path unhappy globally; no per-step mix
        steps, expected_tbl, planted_groups = _se.weave_events(
            plan, ev_script, expected_tbl, mix_unhappy_every=mix)
    else:
        steps = list(plan)

    secs = sections_in_plan(schema, plan)

    # Localized confirmation/decline utterances (bd polyglot-pdf-lo37): the
    # persona says yes/no in the session language, not English-with-an-accent
    # (the English fixtures transcribed as Devanagari phonetics in hi and as
    # German/Spanish garbage in the unbiased ru run, confounding the input-
    # transcription evidence). English keeps the module defaults so the
    # committed en fixture cache stays valid. Distinct local names on purpose:
    # shadowing CONFIRM_YES here would UnboundLocalError every earlier read
    # (the websocket_routes local-shadow trap).
    _lang_phrases = (_ffs.multilang_phrases().get(args.lang) or {}) if args.lang != "en" else {}
    confirm_utt = _lang_phrases.get("confirm_yes", CONFIRM_YES)
    reject_utt = _lang_phrases.get("reject", REJECT)

    # Pre-synth all audio (cache-aware).
    utterances = {confirm_utt, reject_utt}
    for q in steps:
        for key in ("say", "wrong", "skip_say", "planted_say",
                    "correction_say"):
            u = q.get(key)
            if u:
                utterances.add(u)
        p = q.get("plant") or {}
        if p.get("correct_say"):
            utterances.add(p["correct_say"])
    if sim_mode:
        # The simulated user synthesizes what it renders, when it renders it.
        if args.synth_only:
            print("--synth-only does nothing for --user sim (utterances are "
                  "synthesized on demand and cached).")
            return 0
    else:
        for u in sorted(utterances):
            await synth_off_loop(u, lang=getattr(args, "lang", "en"))
        print(f"audio cache ready: {len(utterances)} utterances "
              f"({AUDIO_CACHE})")
        if args.synth_only:
            return 0

    # Per-service id (2.5 had different ids on Vertex vs AI Studio). Pricing
    # resolves by family, so rates follow the resolved id.
    model_name = resolve_model_id(args.model, bool(args.vertex))
    rates = get_pricing_for_model(model_name)
    settings = _make_settings(args.arm, args.trigger, args.window, args.compression,
                              continuous=bool(getattr(args, "continuous", False)),
                              derive_compression=bool(getattr(args, "derive_compression", False)),
                              session_resume=not bool(getattr(args, "no_session_resume", False)))
    # Install the arm's settings so EVERY get_settings() consumer sees it. A bare
    # `_config.get_settings = ...` is NOT enough: modules that did
    # `from backend.config import get_settings` at import time (ai_context,
    # callback_handler, form_filling_service) hold their OWN reference and would
    # keep reading the default flags -- so a `dti`/`section-reset-jit` arm would
    # silently render the wrong SI (bd jnjj.25: the DTI branch never fired under the
    # old single-module swap). Patch the name on _config AND on each by-reference
    # holder on the SI-build path; restore them all in the finally block. (Modules
    # that import get_settings LOCALLY inside a function -- e.g. live_ai_gemini --
    # re-read _config at call time, so the _config swap covers them.)
    import backend.services.ai_context as _ai_context_mod
    import backend.services.callback_handler as _callback_mod
    import backend.services.form_filling_service as _ffs_mod
    _patch_targets = [_config, _ai_context_mod, _callback_mod, _ffs_mod]
    _orig_get_settings = [(m, m.get_settings) for m in _patch_targets if hasattr(m, "get_settings")]
    for m, _ in _orig_get_settings:
        m.get_settings = lambda s=settings: s

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    # bd polyglot-pdf-89mt: "_der" marks a DERIVED-window run. Without it a
    # deploy-fidelity run and a pinned-calibration run produce filenames that
    # differ in nothing, and an analysis that globs the directory can silently
    # read the wrong one -- which is exactly what happened on the first pass.
    _comp_tag = ("_comp" if args.compression and args.arm != "sliding-window" else "") + \
                ("_der" if getattr(args, "derive_compression", False) else "")
    _cont_tag = "_cont" if getattr(args, "continuous", False) else ""
    _user_tag = "_sim" if sim_mode else ""
    base_name = f"costs_{args.schema}_{args.model}_{args.arm}{_cont_tag}{_user_tag}{_comp_tag}_{args.path}_{stamp}"
    meta: dict = {
        "bead": "polyglot-pdf-4loz", "model": model_name, "tier": args.model,
        "schema": args.schema,
        "arm": args.arm, "path": args.path, "questions": len(plan),
        "compression": bool(args.compression),
        # REQUESTED values. These are what the OPERATOR asked for and are NOT
        # necessarily what the session used -- under --derive-compression the
        # adapter sizes the window itself and these are meaningless. Read
        # compression_effective (populated post-connect from the adapter's own
        # config) for what was actually sent to the API. bd polyglot-pdf-89mt:
        # an earlier run reported "compression on" while carrying the harness's
        # 12000/9000 argparse defaults, roughly twice production's derived pair.
        # KEEP the original key names: build_summary's run block,
        # analyze_continuous_window.py and cost_matrix_lib.py all read
        # meta["trigger"]/["window"] and a rename silently turns them into
        # None -- collapsing every run into one bogus analysis cell and
        # raising TypeError in cost_matrix_lib. These are OVERWRITTEN
        # post-connect with the EFFECTIVE derived pair (see compression_effective
        # below), so downstream consumers keep reading the config that actually
        # ran, not the one requested.
        "trigger": args.trigger if (args.arm == "sliding-window" or args.compression) else None,
        "window": args.window if (args.arm == "sliding-window" or args.compression) else None,
        "trigger_requested": args.trigger if (args.arm == "sliding-window" or args.compression) else None,
        "window_requested": args.window if (args.arm == "sliding-window" or args.compression) else None,
        "derive_compression": bool(getattr(args, "derive_compression", False)),
        "continuous": bool(getattr(args, "continuous", False)),
        "schema_scope": ("continuous-full-plan" if getattr(args, "continuous", False)
                         else "per-section" if args.arm in ("section-reset", "section-reset-jit", "dti")
                         else "full-form"),
        "started": stamp, "turns": [], "per_question_tools": {},
        "prompt_curve": [], "errors": [], "rates_per_token": rates,
        "vad": "neutralized (explicit activity brackets; labeled deviation)",
        # Naive-arm resume-reconnects (bd polyglot-pdf-2nikx): always present
        # (empty when resumption is off, unused, or this isn't --arm naive) so
        # downstream analysis can read the key unconditionally.
        "session_resumes": [],
    }

    log_sink: list[dict] = []
    usage_dumps: list[dict] = []
    # (q_at_call, tool_name) for the legacy per_question_tools view; also a
    # timestamped record (bd jnjj.39) so attribution can be recomputed by which
    # question WINDOW the call's timestamp falls in, not the mutable counter.
    tool_log: list[tuple[int, str]] = []
    tool_io: list[dict] = []          # bd jnjj.39: {ts, q_at_call, tool, args, response}
    input_transcript: list[dict] = []  # bd jnjj.39: {ts, text} what the model HEARD
    q_windows: list[dict] = []        # bd jnjj.39: {q, fid, t_start, t_end} for attribution
    rows: list[dict] = []
    current_q = {"n": 0}
    DEBUG = bool(getattr(args, "debug", False))
    # Output transcription for the turn-audio audit's silent_turn check. Only the
    # transcript's CHARACTER COUNT reaches the audit / .meta.json; the text itself
    # is retained only on the --debug path.
    AUDIT_TRANSCRIPTS = bool(getattr(args, "audit_transcripts", False))

    # Text sidecar wiring (bd polyglot-pdf-eh1h): default ON for the full-form
    # stress schema (deploy fidelity: production always wires the secretary +
    # validator), OFF for the legacy schemas so historical arms measure
    # exactly what they always measured. --text-ai / --no-text-ai override.
    if getattr(args, "no_text_ai", False):
        use_text_ai = False
    else:
        use_text_ai = bool(getattr(args, "text_ai", False)) or args.schema == "i90-full"
    text_ledger_calls: list[dict] = []   # per-call {caller, t_start, dur_s}
    seam_tool_records: list[dict] = []   # ask_secretary/switch/skip tool I/O
    _module_logs = {"ffs": _ffs_mod._log, "cb": _callback_mod._log}
    meta["text_ai_wired"] = use_text_ai
    meta["events_mode"] = getattr(args, "events", "none")
    meta["reactivity"] = getattr(args, "reactivity", None)
    meta["lang"] = getattr(args, "lang", "en")
    meta["spoken_language"] = getattr(args, "spoken_language", None) or "English"
    # Language-bias flag states (bd kcia note 3): capture the m1lg
    # speech-language and the y25o transcription-hint kill-switches so an A/B
    # run's arm is machine-readable from the meta, not distinguishable only by
    # findings prose. Read off the same settings object the run patched in.
    meta["speech_language_code_enabled"] = getattr(
        settings, "SPEECH_LANGUAGE_CODE_ENABLED", None)
    meta["transcription_language_hint_enabled"] = getattr(
        settings, "TRANSCRIPTION_LANGUAGE_HINT_ENABLED", None)
    # Session-resumption flag state (bd polyglot-pdf-2nikx), same doctrine as
    # the language-bias flags above: machine-readable from the artifact, not
    # only inferable from whether meta["session_resumes"] ends up non-empty
    # (an --arm naive run with resumption ON that never wedges has an empty
    # session_resumes list either way -- this distinguishes "on, unused" from
    # "off").
    meta["resumption_enabled"] = bool(
        getattr(settings, "SESSION_RESUMPTION_ENABLED", False))
    meta["planted_groups"] = [sorted(g) for g in planted_groups]
    meta["step_kinds"] = [
        (s.get("event") or ("skip" if s.get("skip") else
                            "plant" if s.get("plant") else
                            "question")) for s in steps]
    t_run_start = time.monotonic()
    sim_driver: SimDriver | None = None
    sim_tts: TTSMouth | None = None
    if sim_mode:
        meta["user"] = "sim"

    try:
        if args.vertex:
            adapter = LiveAIGemini(
                model=model_name, vertexai=True,
                project=_vertex_project(),
                location=os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1"))
        else:
            adapter = LiveAIGemini(api_key=os.getenv("GEMINI_API_KEY"), model=model_name)
        adapter.set_session_context(
            form_session_id=f"4loz-{args.arm}-{args.path}-{stamp}",
            form_id=f"INTAKE-{args.schema.upper()}")
        adapter._log = _LogTap(adapter._log, log_sink, _INFO_EVENTS)
        # bd polyglot-pdf-89mt: capture the CACHED-token fields too. The Live
        # cost path (live_ai_gemini._cost_for_turn) prices every prompt token at
        # the full input rate and never reads cached_content_token_count -- so
        # if the Live API does report a cache hit, every number this harness
        # produces is an OVER-estimate by an unknown amount. Recording the raw
        # field here is what makes that answerable instead of assumed: a run
        # whose cached counts are all None/0 says Live does not report caching;
        # non-zero counts say our pricing table is missing a discount row.
        # traffic_type distinguishes provisioned vs on-demand on Vertex.
        adapter._on_raw_usage = lambda u: usage_dumps.append({
            "prompt": getattr(u, "prompt_token_count", None),
            "total": getattr(u, "total_token_count", None),
            "cached": getattr(u, "cached_content_token_count", None),
            "prompt_by_modality": _modality_counts(
                getattr(u, "prompt_tokens_details", None)),
            "cached_by_modality": _modality_counts(
                getattr(u, "cache_tokens_details", None)),
            "t": round(time.monotonic() - t_run_start, 2),
            "traffic_type": str(getattr(u, "traffic_type", None) or ""),
        })

        # Text sidecar (bd polyglot-pdf-eh1h): wire the REAL TextAIGemini so
        # the secretary tool + validator run in-session, exactly as production
        # wires them (backend/dependencies.py get_text_ai). The model is the
        # backend's own MODEL_LABELING (the production lite text model,
        # bd polyglot-pdf-v8p2c), never a harness-local id; the lite fallback
        # chain mirrors TextAIGemini's default.
        text_ai = None
        if use_text_ai or bool(getattr(args, "pro_pass", False)):
            from backend.adapters.text_ai_gemini import TextAIGemini
        if use_text_ai:
            if args.vertex:
                # No location: the 3.x lite models are served on Vertex only
                # at "global" (TextAIGemini's default; 404 at us-central1), the
                # same way production's get_text_ai builds it.
                text_ai = TextAIGemini(
                    model=settings.MODEL_LABELING, vertexai=True,
                    project=_vertex_project())
            else:
                text_ai = TextAIGemini(api_key=os.getenv("GEMINI_API_KEY"),
                                       model=settings.MODEL_LABELING)
            text_ai._log = _LogTap(text_ai._log, log_sink, _INFO_EVENTS)
            _tag_text_ai(text_ai, text_ledger_calls)

        # W6 pro pass (bd polyglot-pdf-gbus, mirrored 0cyu): --pro-pass wires a
        # SECOND text model -- gemini-3.8-flash, bounded thinking, EMPTY fallback
        # chain -- mirroring backend/dependencies.py get_text_ai_pro exactly
        # (same model/thinking-budget knobs off Settings, same "fail-open, never
        # downgrade to lite" contract). Opt-in like use_text_ai's --text-ai.
        # NOTE: FORM_COMPLETE_PRO_VALIDATOR now defaults ON in production
        # (maintainer directive 2026-08-03), so a run WITHOUT --pro-pass
        # UNDERSTATES the real per-form cost -- pass it for a production-faithful
        # accounting. The flag stays opt-in here so a cheap exploratory sweep can
        # still skip the spend deliberately. Only meaningful once use_text_ai is
        # on (the pro pass rides the same drain/enqueue client machinery).
        use_pro_pass = bool(getattr(args, "pro_pass", False)) and use_text_ai
        text_ai_pro = None
        if use_pro_pass:
            if args.vertex:
                # No location: gemini-3.8-flash is served on Vertex only at
                # "global" (TextAIGemini's default), as production builds it.
                text_ai_pro = TextAIGemini(
                    model=settings.VALIDATOR_PRO_MODEL, vertexai=True,
                    project=_vertex_project(),
                    fallback_models=(),
                    thinking_budget=settings.VALIDATOR_PRO_THINKING_BUDGET)
            else:
                text_ai_pro = TextAIGemini(
                    api_key=os.getenv("GEMINI_API_KEY"),
                    model=settings.VALIDATOR_PRO_MODEL,
                    fallback_models=(),
                    thinking_budget=settings.VALIDATOR_PRO_THINKING_BUDGET)
            text_ai_pro._log = _LogTap(text_ai_pro._log, log_sink, _INFO_EVENTS)
            _tag_text_ai(text_ai_pro, text_ledger_calls, validate_caller="pro")
        meta["pro_pass_wired"] = use_pro_pass
        if DEBUG:
            # bd jnjj.39: observe the INPUT transcript (what the model heard) so the
            # debug artifact can answer "did it parse the synthetic-audio digits?".
            # Default-off diagnostic observer; production never sets it (PHI).
            adapter._on_input_transcript = lambda text: input_transcript.append(
                {"ts": time.monotonic(), "text": str(text)})

        service = FormFillingService(live_ai=adapter, settings=settings,
                                     text_ai=text_ai, text_ai_pro=text_ai_pro)
        if text_ai is not None:
            # The service module's info events (ask_secretary_*,
            # validator_steer_*, validator_windows_complete) go through the
            # MODULE logger, not an instance attr -- tap it (restored in
            # finally with the get_settings patches).
            _ffs_mod._log = _LogTap(_module_logs["ffs"], log_sink, _INFO_EVENTS)
            _callback_mod._log = _LogTap(_module_logs["cb"], log_sink, _INFO_EVENTS)

        # Arm-dependent schema scope: section-reset (full-SI baseline) and
        # section-reset-jit (JIT manifest SI) BOTH use the production per-section
        # sub-schema flow; the JIT arm additionally synthesizes the handshake_jit
        # schema (manifest + one-field `fields`) so build_form_context renders the
        # reduced JIT SI (bd polyglot-pdf-jnjj.6). The single-session arms get the
        # whole form (what "no sections" honestly costs with today's SI machinery).
        # section-reset (full-SI baseline), section-reset-jit (JIT manifest SI), and
        # dti (Dynamic Turn Injection) ALL use the production per-section sub-schema
        # flow. section-reset-jit and dti additionally synthesize the JIT-shaped
        # handshake (manifest + one-field `fields`) -- build_form_context renders the
        # JIT SI under USE_JIT_SCHEMA and the tiny DTI SI under USE_DTI (bd jnjj.6/.25).
        # --continuous (bd polyglot-pdf-ctu8): ONE uninterrupted DTI session over the
        # whole plan -- no section resets, no restart re-greeting. This is the ctu8
        # CANDIDATE arm (continuous DTI + compression window replaces section resets);
        # section boundaries in the plan are simply ignored and the client's active
        # field set is the entire plan. Only defined for the dti arm.
        continuous = bool(getattr(args, "continuous", False))
        if continuous and args.arm != "dti":
            print("--continuous is only defined for --arm dti")
            return 1
        is_section_reset = (args.arm in ("section-reset", "section-reset-jit", "dti")
                            and not continuous)
        uses_jit_handshake = args.arm in ("section-reset-jit", "dti")
        if continuous:
            # DTI-shaped handshake spanning the WHOLE plan: manifest carries every
            # plan field, `fields` carries only field 1 (the DTI drip supplies the
            # rest via confirm_field). One synthetic "section" -- the run never
            # switches.
            plan_fids = {q["field_id"] for q in plan}
            whole = {"form_metadata": schema.get("form_metadata", {}),
                     "fields": [f for f in schema["fields"] if f["id"] in plan_fids]}
            arm_schema = jit_handshake_schema(
                whole, "continuous", "Full Form (continuous)")
            si_kwargs = dict(section_number=1, total_sections=1,
                             section_label="Full Form (continuous)",
                             previous_spoken_names=[])
            current_section_id = "continuous"
        elif is_section_reset:
            sec = secs[0]
            sub = section_subschema(schema, sec["id"])
            if uses_jit_handshake:
                arm_schema = jit_handshake_schema(sub, sec["id"], sec["label"])
            else:
                arm_schema = sub
            si_kwargs = dict(section_number=1, total_sections=len(secs),
                             section_label=sec["label"], previous_spoken_names=[])
            current_section_id = sec["id"]
        else:
            arm_schema = {"form_metadata": schema.get("form_metadata", {}),
                          "fields": schema["fields"]}
            si_kwargs = dict(section_number=1, total_sections=1,
                             section_label="Full Form", previous_spoken_names=[])
            current_section_id = secs[0]["id"]

        client = FakeClientWebSocket(schema, plan, dti_mode=(args.arm == "dti"))
        client.service = service
        sim_timing = SIM_TIMING
        if sim_mode:
            client.gen_recorder = GenerationRecorder(
                quiet_window_s=sim_timing.quiet_window_s,
                tool_resume_grace_s=sim_timing.tool_resume_grace_s,
                silence_close_s=sim_timing.silence_close_s,
                spellback_s_per_token=sim_timing.spellback_s_per_token)
        if is_section_reset:
            client.set_active_section(
                [q for q in plan
                 if (client.schema_fields[q["field_id"]].get("section_id")
                     or "section-1") == secs[0]["id"]])

        # Auto-applied fields (i90-full: copy_from page headers + signature
        # widgets): the frontend fills these without the voice loop, so the
        # harness seeds them confirmed before the session starts. They are not
        # in the plan manifest, so the model never asks them; they DO ride the
        # validator payload, as production's buildValidatorFields includes them.
        for aa in (SCHEMAS[args.schema].get("auto_apply") or []):
            client.state[aa["field_id"]] = {
                "value": aa["value"], "confirmed": True}

        # session_count (bd polyglot-pdf-89mt): starts at 1 for the initial
        # start_session below; each service.switch_to_section call later in the
        # driver loop increments it (both call sites are gated on `continuous`
        # or `is_section_reset`, neither of which the naive arm sets, so a
        # naive run's count should stay exactly 1 -- asserted post-run below).
        meta["session_count"] = 1

        si = service.build_form_context_message(arm_schema, {}, **si_kwargs)
        if args.arm == "naive":
            # bd polyglot-pdf-89mt: append the form's own official booklet text
            # to the production SI, AFTER build_form_context_message returns --
            # production's SI builder is never touched or made aware of this.
            # arm_schema carries only the current section's fields (here: the
            # whole form, since naive takes the same full-form else-branch as
            # unbounded), but the booklet lives on the WHOLE schema's
            # form_metadata, so read it off `schema`, not `arm_schema`.
            si = apply_naive_si(si, schema)
            meta["naive_si_booklet_chars"] = len(naive_si_booklet_suffix(schema))
        meta["system_instruction_chars"] = len(si)
        # Session SPOKEN language (bd polyglot-pdf-6mzi): mirror websocket_routes'
        # handshake seeding -- set BEFORE start_session so the per-connect ASR
        # language bias (bd y25o) and the ow1e option-label translation task both
        # see it, exactly as production does. Defaults to English so historical
        # arms (incl. E6, which measured Spanish AUDIO against an English-speaking
        # model) are unchanged unless --spoken-language is passed.
        spoken_language = getattr(args, "spoken_language", None) or "English"
        service._spoken_language = spoken_language
        if sim_mode:
            from backend.services.spellback_tts import resolve_spellback_locale
            client.spellback_locale = resolve_spellback_locale(spoken_language)
        await service.start_session(
            websocket=client, session_id=f"4loz-{stamp}",
            accept_connection=True, schema=arm_schema, current_values={},
            system_instruction=si,
            form_session_id=f"4loz-{args.arm}-{args.path}-{stamp}",
            current_section_id=current_section_id,
            # Full-form catalog for the secretary (mirror websocket_routes'
            # handshake pass-through, bd p68s) -- only when the sidecar is wired.
            full_schema=(schema if use_text_ai else None),
            # bd jnjj.39: in --debug, request the model's OUTPUT transcript so the
            # FakeClient can capture what it SAID per turn. Off by default -- normal
            # runs neither request nor pay for transcription.
            send_transcript=(DEBUG or AUDIT_TRANSCRIPTS or sim_mode))

        # The validation seam is now the CLIENT's own machinery (W2/W3 landed,
        # bd polyglot-pdf-0cyu): client.maybe_emit_validate_windows() /
        # client._drain_findings() mirror webFormConnection.ts directly. Only
        # armed when the sidecar is wired AND we run the continuous full form
        # (same gating the old seam used). NOT armed for --user sim: the
        # validator steer path replies with scripted utterances (check_steers)
        # and a simulated user answers what the model actually asks instead.
        validator_armed = bool(use_text_ai and continuous and not sim_mode)
        if sim_mode:
            meta["sim_validator_armed"] = False

        # Tap tool calls AFTER start_session wired the real chain. The tap wraps the
        # REAL callback; it must be RE-INSTALLED after every switch_to_section, which
        # calls start_session -> set_callbacks and overwrites adapter._on_tool_call
        # with the un-wrapped handler (Codex PR #246). Without re-install the tap --
        # and per_question_tools -- silently stop capturing after section 1, the very
        # multi-section case the debug artifact exists to diagnose. _install_tool_tap
        # captures the CURRENT underlying callback each time so a re-install never
        # double-wraps a prior tap.
        def _install_tool_tap():
            orig_tool_cb = adapter._on_tool_call

            async def _tool_tap(tool_name, arguments):
                tool_log.append((current_q["n"], tool_name))
                _ts = time.monotonic()
                client.audit.tool_call(tool_name, _ts)
                if client.gen_recorder is not None:
                    client.gen_recorder.tool_start(tool_name, _ts)
                try:
                    resp = await orig_tool_cb(tool_name, arguments)
                    if (client.gen_recorder is not None
                            and tool_name == "update_form_fields"):
                        # Sim runs only (synthetic persona values): what the
                        # model SENT vs what the handler STORED, per write
                        # (bd polyglot-pdf-r3ham.24).
                        client.gen_recorder.on_field_write(
                            field_write_record(arguments, resp))
                    if tool_name in ("ask_secretary", "switch_to_field",
                                     "skip_field"):
                        # Seam tools always recorded (event scoring needs the
                        # response -- e.g. the secretary's sync answer vs
                        # {"status": "pending"}). LOCAL-ONLY artifact data,
                        # synthetic persona.
                        seam_tool_records.append(
                            {"ts": _ts, "step": current_q["n"],
                             "tool": tool_name, "args": _jsonable(arguments),
                             "response": _jsonable(resp)})
                    if DEBUG:
                        # bd jnjj.39: the exact args the model SENT and the response it
                        # GOT back -- the single most useful diagnosis signal (was
                        # missing). The response carries the message + next_field_guidance.
                        tool_io.append({"ts": _ts, "q_at_call": current_q["n"],
                                        "tool": tool_name, "args": _jsonable(arguments),
                                        "response": _jsonable(resp)})
                    return resp
                except Exception as _e:
                    # bd polyglot-pdf-jnjj.38: the adapter logs a tool-callback exception
                    # via _log.exception (traceback DEV-only, str(e) scrubbed for PHI), so
                    # a CRASHING handler is otherwise invisible in the harness output --
                    # the fill silently never lands and reads as a model "skip"/"drift".
                    # Record the exception type per question so a handler bug can never
                    # again masquerade as model behavior. (Caught a real FormField-vs-dict
                    # AttributeError during jnjj.38 diagnosis.)
                    meta.setdefault("tool_callback_exceptions", []).append(
                        {"q": current_q["n"], "tool": tool_name,
                         "error_type": type(_e).__name__})
                    if DEBUG:
                        tool_io.append({"ts": _ts, "q_at_call": current_q["n"],
                                        "tool": tool_name, "args": _jsonable(arguments),
                                        "response": {"_exception": type(_e).__name__}})
                    raise
                finally:
                    if client.gen_recorder is not None:
                        client.gen_recorder.tool_end(tool_name, time.monotonic())

            adapter._on_tool_call = _tool_tap

        # Auto-reinstall the tap whenever the adapter's callbacks are (re)set. A
        # section switch runs set_callbacks AND sends the new-section greeting INSIDE
        # the single switch_to_section call (start_session -> set_callbacks ->
        # send_initiating_message), so reinstalling only AFTER switch_to_section
        # returns leaves the greeting response -- where a DTI recall (ask_secretary)
        # tool call can occur -- running on the raw callback (Codex PR #246 round 2).
        # Wrapping set_callbacks re-applies the tap the instant callbacks are set,
        # BEFORE the greeting, closing that gap for every section.
        _orig_set_callbacks = adapter.set_callbacks

        def _set_callbacks_then_tap(*a, **k):
            _orig_set_callbacks(*a, **k)
            _install_tool_tap()

        adapter.set_callbacks = _set_callbacks_then_tap
        _install_tool_tap()  # initial install (first start_session already ran)

        # Generation boundaries for the turn-audio audit. The adapter calls
        # _dev_flush_audio_dump(reason) on exactly the edges the audit needs --
        # server turn_complete/generation_complete ("turn_complete"), barge-in
        # ("interrupted") and session close -- whether or not the dev audio dump
        # is enabled (the method no-ops internally when it is off). An instance
        # attribute, so set_callbacks / reconnects on this adapter keep it.
        # Test doubles that stand in for the adapter (the offline dry-run
        # fakes) may not define the method; the audit then sees no
        # boundaries and reports every audio turn as missing_completion,
        # which is the honest reading of "no completion edge observed".
        _orig_flush = getattr(adapter, "_dev_flush_audio_dump", None)
        if _orig_flush is not None:
            def _flush_then_audit(reason):
                _bts = time.monotonic()
                client.audit.boundary(reason, _bts)
                # The sim recorder closes the generation here: it holds the
                # captured PCM/transcript/tool calls since the previous edge.
                if client.gen_recorder is not None:
                    client.gen_recorder.boundary(reason, _bts)
                return _orig_flush(reason)

            adapter._dev_flush_audio_dump = _flush_then_audit
        elif sim_mode:
            raise SystemExit(
                "--user sim needs the adapter's _dev_flush_audio_dump "
                "generation boundary; this adapter does not define it.")

        for _ in range(150):
            if getattr(adapter, "_session_ready", False):
                break
            await asyncio.sleep(0.1)
        else:
            print("session never became ready; aborting")
            meta["errors"] = log_sink
            return 2

        tracker = CounterTracker(adapter)
        # bd polyglot-pdf-89mt: a SECOND, independent tracker at turn
        # granularity. It must be separate -- delta_and_advance() consumes the
        # delta, so a single tracker read at both the turn and question
        # boundaries would leave the question rows reading zero.
        turn_tracker = CounterTracker(adapter)
        _cum_cost = {"v": 0.0}
        last_total = 0

        # Production greeting: initiating message, then the greeting turn.
        await service.send_initiating_message(spoken_language, client.next_hint() or "")
        last_total = await _wait_turn(adapter, last=last_total)
        meta["greeting_tokens"] = tracker.snapshot()["_session_total_tokens"]
        # The GREETING is fixed overhead -- the 'A' in A + B*n. Price it on its
        # own before either tracker's base is reset, so it is never silently
        # folded into question 1 (bd 89mt).
        _greet_snap = tracker.snapshot()
        meta["greeting_cost_usd"] = round(_price_delta(_greet_snap, rates)["total_cost"], 6)
        meta["greeting_events"] = len(usage_dumps)
        meta["greeting_breakdown"] = {
            "text_in": _greet_snap["_session_text_input_tokens"],
            "audio_in": _greet_snap["_session_audio_input_tokens"],
            "text_out": _greet_snap["_session_text_output_tokens"],
            "audio_out": _greet_snap["_session_audio_output_tokens"],
        }
        _cum_cost["v"] = meta["greeting_cost_usd"]
        tracker.base = tracker.snapshot()
        turn_tracker.base = turn_tracker.snapshot()
        # bd jnjj.39 (Codex PR #246): each question's window STARTS where the previous
        # one ended, not when we begin speaking this answer -- the AI's PROMPT for
        # this field is emitted at the tail of the prior turn (q1's prompt is in the
        # greeting). Anchoring t_start to the prior window's end captures that prompt
        # in THIS field's model_said instead of losing it / mis-filing it on the prior
        # field. Initialized to the post-greeting instant.
        _prev_q_end = time.monotonic()

        _last_activity_end = {"ts": _prev_q_end}  # bd jnjj.39: window boundary anchor

        async def speak(text: str, label: str):
            nonlocal last_total
            pcm = await synth_off_loop(text, lang=getattr(args, "lang", "en"))
            client.first_audio_at = None
            await service.send_activity_start()
            for chunk in _pcm_chunks(pcm):
                await service.stream_audio(chunk)
                await asyncio.sleep(_CHUNK_MS / 1000.0)
            t_end = time.monotonic()
            client.audit.user_turn_end(t_end)
            await service.send_activity_end()
            # bd jnjj.39 / Codex PR #246: the question-window boundary is the user's
            # activity_end (BEFORE awaiting Gemini's response), so the response that
            # carries the NEXT field's prompt falls into the NEXT window's model_said.
            _last_activity_end["ts"] = t_end
            new_total = await _wait_turn(adapter, last=last_total)
            stalled = new_total == last_total
            last_total = new_total
            # bd polyglot-pdf-89mt: record this turn's OWN modality split + cost,
            # labelled with the field it was focused on. The per-question CSV
            # cannot answer "what did turn 3 of question 12 cost" and carries no
            # field id at all, so the cost-vs-turn curve -- the thing that shows
            # whether compression/eviction actually levels per-turn cost off
            # rather than growing without bound -- was not derivable from any
            # artifact this harness wrote. Cumulative_cost_usd makes every
            # truncation available from ONE run: the cost of the first k fields
            # is just the running sum at that field's last turn.
            _td = turn_tracker.delta_and_advance()
            _tc = _price_delta(_td, rates)
            _cum_cost["v"] += _tc["total_cost"]
            meta["turns"].append({
                "q": current_q["n"], "label": label, "stalled": stalled,
                "field_id": current_q.get("field_id"),
                "text_in": _td["_session_text_input_tokens"],
                "audio_in": _td["_session_audio_input_tokens"],
                "text_out": _td["_session_text_output_tokens"],
                "audio_out": _td["_session_audio_output_tokens"],
                "total_tokens": _td["_session_total_tokens"],
                "cost_usd": round(_tc["total_cost"], 6),
                "cumulative_cost_usd": round(_cum_cost["v"], 6),
                "prompt_tokens": (usage_dumps[-1].get("prompt")
                                  if usage_dumps else None),
                "latency_s": (round(client.first_audio_at - t_end, 3)
                              if client.first_audio_at and client.first_audio_at > t_end
                              else None)})
            if stalled:
                print(f"    [warn] turn stalled: q{current_q['n']} {label}")

        async def _settle_confirm(fid, wait_s: float = 12.0,
                                  nudge_wait_s: float = 20.0):
            """Adaptive confirm-gate (bd polyglot-pdf-2nikx). The scripted
            cadence assumes the model settles each question within its
            allotted turns; on the 57-question i90-v2 the correction cycle
            plus secretary/spell-back bursts sometimes need one more turn,
            and a fixed cadence then outruns the model -- lag compounds one
            question per burst until the session desyncs (measured: the
            first D-unhappy run fell ~7 questions behind and the stagnation
            guard aborted it at q33). A real user does not barge on; they
            wait for the read-back, and repeat the yes if the assistant is
            still mid-exchange. Mirror that: wait bounded for `fid` to
            confirm; if it has not, speak ONE extra confirm nudge and wait
            again; then move on regardless (bounded -- an unsettled question
            is recorded, never looped on). On runs whose confirms land
            in-cadence (both W-7 arms, i90-v2 happy) the first poll returns
            immediately and this is a no-op."""
            if not fid:
                return
            # LIVE sessions only: the offline dry-run tests drive run() with a
            # stub adapter whose fake model never confirms fields -- gating
            # there turns a 28s test into ~32s PER QUESTION of dead waiting
            # (caught as a 5-minute pytest timeout the first time this gate
            # ran under the suite).
            if adapter.__class__.__name__ != "LiveAIGemini":
                return
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                if client.state.get(fid, {}).get("confirmed"):
                    return
                await asyncio.sleep(0.3)
            meta.setdefault("confirm_nudges", 0)
            meta["confirm_nudges"] += 1
            await speak(confirm_utt, "confirm-nudge")
            deadline = time.monotonic() + nudge_wait_s
            while time.monotonic() < deadline:
                if client.state.get(fid, {}).get("confirmed"):
                    return
                await asyncio.sleep(0.3)
            meta.setdefault("unsettled_questions", []).append(fid)

        # ------- stress-test event machinery (bd polyglot-pdf-eh1h) -------
        event_records: list[dict] = []   # recall / navigate_back / skip outcomes
        steer_records: list[dict] = []   # validator steer -> switch compliance
        _vr_handled = {"n": 0}

        async def _drain_before_reconnect():
            """Settle in-flight async work before tearing the session down
            (mirror of what a production reconnect implies): validate_windows
            tasks, in-flight drain_findings round-trips, and detached secretary
            delivers. Whatever cannot finish is COUNTED, not silently lost."""
            if validator_armed:
                dropped = await client.drain_pending_windows(timeout=8.0)
                if dropped:
                    meta.setdefault("validation_dropped_reconnect", 0)
                    meta["validation_dropped_reconnect"] += dropped
                dropped_drains = await client.drain_pending_drains(timeout=8.0)
                if dropped_drains:
                    meta.setdefault("dropped_drains", 0)
                    meta["dropped_drains"] += dropped_drains
            pend = [t for t in (getattr(service, "_secretary_deliver_tasks", None) or [])
                    if not t.done()]
            if pend:
                _, still = await asyncio.wait(pend, timeout=5.0)
                if still:
                    meta.setdefault("secretary_delivers_dropped_reconnect", 0)
                    meta["secretary_delivers_dropped_reconnect"] += len(still)

        async def _naive_resume_reconnect(q_at_wedge: int, reason: str) -> bool:
            """Resume-reconnect the naive arm's session after the derailment guard
            fires (bd polyglot-pdf-2nikx).

            DISTINCT from the continuous/section-reset reconnect above:
            switch_to_section rebuilds the handshake from the REMAINING plan
            fields (the client-owns-state model production reconnects use), which
            is exactly the "second session" shape the naive arm's single-session
            premise forbids (see _make_settings' naive branch: "a stray
            switch_section call would open a second session and violate the
            arm's single-session premise"). A resume must stay that one logical
            session -- so this calls service.start_session directly with the
            SAME whole-form arm_schema/si the run started with (naive has no
            sections to narrow to), and relies on the adapter presenting the
            stored SessionResumptionUpdate handle (SESSION_RESUMPTION_ENABLED)
            so Gemini restores server-side context instead of the harness
            replaying anything client-side. session_count is deliberately NOT
            incremented: bd 89mt's naive-arm invariant asserts session_count==1
            for exactly this reason (naive's own docstring: "no resets"), and a
            resume is not a reset -- it is the same session continuing via a
            different transport-level connection, which is what the handle is
            FOR. Returns False (no resume) if resumption is off, no handle is
            available yet, or the per-run cap is exhausted -- caller falls back
            to today's abort.
            """
            nonlocal last_total, _prev_q_end
            if not getattr(settings, "SESSION_RESUMPTION_ENABLED", False):
                return False
            handle = adapter.get_resumption_handle()
            if not handle:
                print(f"    [resume] no resumption handle available at q{q_at_wedge}; "
                      "cannot resume, falling back to abort", flush=True)
                return False
            resumes_so_far = len(meta.get("session_resumes") or [])
            if resumes_so_far >= MAX_NAIVE_RESUMES:
                print(f"    [resume] resume budget exhausted "
                      f"({resumes_so_far}/{MAX_NAIVE_RESUMES}); falling back to abort",
                      flush=True)
                return False
            _t_resume0 = time.monotonic()
            await _drain_before_reconnect()
            # Close the CURRENT (wedged) Gemini session before reconnecting.
            # set_callbacks (which start_session calls) only starts a NEW
            # background task when none is running (LiveAIGemini.set_callbacks:
            # "if self._bg_task is None or self._bg_task.done()") -- on an
            # already-running task it just overwrites callbacks IN PLACE and
            # logs bg_task_already_running_callbacks_overwritten, with NO new
            # connect and so no chance for the resumption handle to ride a
            # fresh config. finalize() is exactly what
            # _switch_to_section_locked calls first for the same reason (step
            # 1, "Close current Gemini session"); mirror it here.
            await adapter.finalize()
            await service.start_session(
                websocket=client, session_id=f"4loz-{stamp}",
                accept_connection=False, schema=arm_schema, current_values={},
                system_instruction=si,
                form_session_id=f"4loz-{args.arm}-{args.path}-{stamp}",
                current_section_id=current_section_id,
                full_schema=(schema if use_text_ai else None),
                send_transcript=(DEBUG or AUDIT_TRANSCRIPTS))
            for _ in range(150):
                if getattr(adapter, "_session_ready", False):
                    break
                await asyncio.sleep(0.1)
            else:
                print(f"    [resume] session never became ready after resume "
                      f"attempt at q{q_at_wedge}", flush=True)
                return False
            # start_session (unlike switch_to_section) does NOT auto-greet --
            # mirror the driver's OWN initial-connect sequence (the
            # send_initiating_message call right after the first start_session
            # above) so the resumed session actually prompts the user for the
            # next field instead of sitting silently ready.
            await service.send_initiating_message(spoken_language, client.next_hint() or "")
            # last=0, not last_total: _run_session_loop resets the adapter's
            # cumulative _session_total_tokens to 0 at the top of EVERY
            # (re)connect (incl. this one), so waiting on the pre-resume
            # cumulative value would never be satisfied -- same reasoning as
            # the continuous/section-reset reconnects' own `last=0` re-greeting
            # waits above.
            last_total = await _wait_turn(adapter, last=0)
            # Anchor the next window to POST-resume (bd jnjj.39), same discipline
            # as the continuous/section-reset reconnects: _prev_q_end was stamped
            # at the wedged question's end BEFORE this guard ran, and that
            # timestamp refers to a session that was just torn down and rebuilt.
            _prev_q_end = time.monotonic()
            meta.setdefault("session_resumes", []).append({
                "resume_at_q": q_at_wedge, "reason": reason,
                "downtime_s": round(time.monotonic() - _t_resume0, 3),
            })
            print(f"    [resume] naive session resumed before q{q_at_wedge} "
                  f"({reason})", flush=True)
            return True

        async def run_recall(ev):
            """Mid-fill ask_secretary query: speak it, assert the tool fired,
            score the sync answer (a detached 'pending' answer is counted, not
            scored -- it arrives on a later turn)."""
            n0 = len(seam_tool_records)
            await speak(ev["say"], "recall")
            recs = [r for r in seam_tool_records[n0:]
                    if r["tool"] == "ask_secretary"]
            rec = {"type": "recall", "step": current_q["n"],
                   "tool_fired": bool(recs), "pending_detached": False,
                   "answer_correct": None}
            if recs:
                resp = recs[0].get("response") or {}
                if isinstance(resp, dict) and resp.get("status") == "pending":
                    rec["pending_detached"] = True
                else:
                    answer = resp.get("answer") if isinstance(resp, dict) else None
                    contains = ev.get("expect_contains")
                    if contains is not None and answer:
                        rec["answer_correct"] = (
                            _se._canon(contains) in _se._canon(answer))
            event_records.append(rec)

        async def run_navigate_back(ev):
            """'Go back to X': speak it, wait (bounded) for switch_to_field,
            speak the correction, confirm. Seam latency = utterance
            activity_end -> the client's switch_field round-trip receipt."""
            n0 = len(client.switch_events)
            await speak(ev["say"], "navigate-back")
            t_end = _last_activity_end["ts"]
            deadline = time.monotonic() + 20.0
            while (len(client.switch_events) <= n0
                   and time.monotonic() < deadline
                   and not client.go_away_pending):
                await asyncio.sleep(0.25)
            rec = {"type": "navigate_back", "step": current_q["n"],
                   "target": ev["target_field_id"], "switched_to": None,
                   "hit_target": False, "seam_latency_s": None}
            if len(client.switch_events) > n0:
                sw = client.switch_events[-1]
                rec["switched_to"] = sw.get("field_id")
                rec["hit_target"] = sw.get("field_id") == ev["target_field_id"]
                rec["seam_latency_s"] = round(sw["ts"] - t_end, 3)
            await speak(ev["correction_say"], "navigate-correct")
            await speak(confirm_utt, "confirm")
            event_records.append(rec)

        async def check_steers():
            """Drive the correction rail for any NEWLY-DELIVERED drains: wait
            (bounded) for the model's switch_to_field, then speak the matching
            plant's correction and confirm. On a timeout the correction is
            spoken anyway -- the model has voiced the steer and is waiting on
            the user; silence would desync the next scripted step.

            KEYS OFF drain_findings_result (client.drain_results), NOT
            validation_result (bd polyglot-pdf-0cyu): the W3 report/drain split
            means a validation_result conflict is only a CANDIDATE the client
            enqueues -- the steer is not actually voiced into the Live session
            until handle_drain_findings composes+injects it, confirmed by a
            drain_findings_result with non-empty `delivered`. Measuring
            steer_to_switch_s from validation_result would time a promise, not
            the delivery; an undelivered drain (empty `delivered`) is not a
            steer at all and must not start this clock."""
            new = client.drain_results[_vr_handled["n"]:]
            _vr_handled["n"] = len(client.drain_results)
            for dr in new:
                delivered = dr.get("delivered")
                if not delivered:  # None (still in flight) or 0 (undelivered)
                    continue
                t_delivered = dr["t_result"]
                rec = {"t_result": t_delivered, "conflicts": delivered,
                       "steer_to_switch_s": None, "outcome": None}
                steer_records.append(rec)
                n0 = len(client.switch_events)
                deadline = time.monotonic() + 30.0
                while (len(client.switch_events) <= n0
                       and time.monotonic() < deadline
                       and not client.go_away_pending):
                    await asyncio.sleep(0.5)
                target = None
                if len(client.switch_events) > n0:
                    sw = client.switch_events[-1]
                    rec["steer_to_switch_s"] = round(sw["ts"] - t_delivered, 3)
                    target = sw.get("field_id")
                plant = None
                # THIS drain's delivered field ids (recorded on the drain_
                # results entry by _handle_drain_findings_result) -- NOT every
                # steered field in client.state, which can carry a stale
                # marker from an earlier "overridden_unplanted" ack that never
                # cleared (a genuine value change is the only thing that
                # clears steered, W4).
                flagged_ids = set(dr.get("field_ids") or [])
                for s in steps:
                    p = s.get("plant")
                    if p and (target in p["conflict_group"]
                              or (target is None
                                  and flagged_ids & set(p["conflict_group"]))):
                        plant = p
                        break
                if plant is None:
                    # Unplanted conflict: before conceding "both correct",
                    # check whether the validator caught an ORGANIC error --
                    # a flagged field whose current value canon-mismatches
                    # the plan's expected answer (E1 run 1: the model wrote
                    # "Denver" for Hanoi and the validator flagged it; the
                    # old always-override reply threw that catch away). A
                    # real user corrects to their truth: re-speak the
                    # original scripted answer for the mismatched field.
                    say_by_fid = {s["field_id"]: s.get("say") for s in steps
                                  if "event" not in s}
                    organic = None
                    for ofid in flagged_ids:
                        exp_o = expected_tbl.get(ofid)
                        if exp_o in (None, ""):
                            continue
                        exp_set = ({_canon_value(e) for e in exp_o}
                                   if isinstance(exp_o, (list, tuple))
                                   else {_canon_value(exp_o)})
                        written_o = client.state.get(ofid, {}).get("value")
                        if _canon_value(written_o) not in exp_set and say_by_fid.get(ofid):
                            organic = ofid
                            break
                    if organic is not None:
                        await speak(f"No, that is wrong. {say_by_fid[organic]}",
                                    "steer-organic-correct")
                        await speak(confirm_utt, "steer-confirm")
                        rec["outcome"] = "corrected_organic"
                        rec["organic_field"] = organic
                        continue
                if plant is not None:
                    await speak(plant["correct_say"], "steer-correct")
                    await speak(confirm_utt, "steer-confirm")
                    rec["outcome"] = ("corrected" if target is not None
                                      else "corrected_no_switch")
                else:
                    # A conflict on un-planted fields (a genuine false positive
                    # or a knock-on flag): acknowledge and keep both values.
                    await speak("Both of those are correct as I gave them.",
                                "steer-override")
                    rec["outcome"] = "overridden_unplanted"

        # Divergence tracking (bd polyglot-pdf-89mt): the harness injects
        # answers in PLAN ORDER regardless of what the model does with them --
        # this counts, without changing, the cases where the model confirmed a
        # DIFFERENT field than the one the plan's current step targeted (e.g.
        # it filled a field it inferred from context before being asked, or
        # picked up a value the harness's answer incidentally also supplied).
        # divergence_pairs holds (expected_field_id, actual_field_id) for
        # every such mismatch; divergence_count is just its length, kept
        # separately so meta consumers that only want the scalar don't need to
        # len() the list themselves.
        divergence_pairs: list[list[str]] = []

        def _record_divergence(expected_fid: str | None,
                               confirmed_before: set[str]) -> None:
            if not expected_fid:
                return
            confirmed_after = {f for f, e in client.state.items()
                               if e.get("confirmed")}
            newly_confirmed = confirmed_after - confirmed_before
            if expected_fid in newly_confirmed:
                # The common case: exactly the expected field (plus possibly
                # nothing else) got confirmed. Not a divergence.
                newly_confirmed.discard(expected_fid)
                for other in sorted(newly_confirmed):
                    divergence_pairs.append([expected_fid, other])
                return
            # The expected field did NOT get newly confirmed this step (it may
            # already have been confirmed by an earlier step, or the model
            # skipped it entirely) -- if some OTHER field was confirmed
            # instead, that is the field the model actually targeted.
            for other in sorted(newly_confirmed):
                divergence_pairs.append([expected_fid, other])

        sec_idx = 0
        _tool_silent_run = 0  # derailment guard state (bd polyglot-pdf-2nikx)
        _confirm_stagnant_run = 0
        _last_confirmed_count = 0

        if sim_mode:
            # ---- simulated user (bd polyglot-pdf-tmu0f) replaces the
            # per-question scripted loop below (which iterates nothing).
            sim_tts = _make_tts(getattr(args, "tts", "gtts"), sim_project)

            async def _sim_inject(pcm: bytes) -> float:
                # The same activity_start / 40 ms chunks / activity_end path
                # as speak(); the SimDriver owns the waiting.
                client.first_audio_at = None
                current_q["n"] = len(sim_driver.user_turns)
                await service.send_activity_start()
                for chunk in _pcm_chunks(pcm):
                    await service.stream_audio(chunk)
                    await asyncio.sleep(sim_timing.chunk_sleep_s)
                t_end = time.monotonic()
                client.audit.user_turn_end(t_end)
                await service.send_activity_end()
                return t_end

            async def _sim_turn_done(turn: dict) -> None:
                n = turn["turn"]
                d = tracker.delta_and_advance()
                rows.append(_row_from_delta(n, d, rates))
                _td = turn_tracker.delta_and_advance()
                if tpm_governor is not None:
                    tpm_governor.record(
                        _td["_session_text_input_tokens"]
                        + _td["_session_audio_input_tokens"])
                _tc = _price_delta(_td, rates)
                _cum_cost["v"] += _tc["total_cost"]
                t_end = turn["_t_end"]
                meta["turns"].append({
                    "q": n, "label": f"sim-{turn['move']}",
                    "stalled": bool(turn["response_stalled"]),
                    "field_id": turn["field_key"],
                    "text_in": _td["_session_text_input_tokens"],
                    "audio_in": _td["_session_audio_input_tokens"],
                    "text_out": _td["_session_text_output_tokens"],
                    "audio_out": _td["_session_audio_output_tokens"],
                    "total_tokens": _td["_session_total_tokens"],
                    "cost_usd": round(_tc["total_cost"], 6),
                    "cumulative_cost_usd": round(_cum_cost["v"], 6),
                    "prompt_tokens": (usage_dumps[-1].get("prompt")
                                      if usage_dumps else None),
                    "latency_s": (round(client.first_audio_at - t_end, 3)
                                  if client.first_audio_at
                                  and client.first_audio_at > t_end else None)})
                meta["per_question_tools"][str(n)] = [
                    t for (qq, t) in tool_log if qq == n]

            tpm_governor = (TokenRateGovernor(args.tpm_budget)
                            if getattr(args, "tpm_budget", None) else None)

            async def _sim_paced_maintenance(turn_no: int) -> None:
                # Pace first (the wait can be long), then reconnect if a
                # GoAway arrived meanwhile.
                if tpm_governor is not None:
                    await tpm_governor.wait_for_room()
                await _sim_maintenance(turn_no)

            async def _sim_maintenance(turn_no: int) -> None:
                # Continuous-session GoAway / dead-session reconnect, the same
                # production-faithful rebuild the scripted loop does (bd c5t,
                # ctu8): remaining unconfirmed fields, next field first.
                if not (client.go_away_pending
                        or not getattr(adapter, "_session_ready", False)
                        or not adapter.is_session_active()):
                    return
                was_announced = client.go_away_pending
                client.go_away_pending = False
                _t0 = time.monotonic()
                await _drain_before_reconnect()
                remaining = [client.schema_fields[p["field_id"]] for p in plan
                             if not client.state.get(p["field_id"], {}).get("confirmed")]
                if not remaining:
                    return
                sub = {"form_metadata": schema.get("form_metadata", {}),
                       "fields": remaining}
                cont_schema = jit_handshake_schema(
                    sub, "continuous", "Full Form (continuous)")
                await service.switch_to_section(
                    cont_schema, {},
                    {"section_id": "continuous", "section_number": 1,
                     "total_sections": 1,
                     "section_label": "Full Form (continuous)",
                     "previous_spoken_names": []},
                    initial_field_hint=client.next_hint())
                meta["session_count"] += 1
                for _ in range(150):
                    if getattr(adapter, "_session_ready", False):
                        break
                    await asyncio.sleep(0.1)
                meta.setdefault("continuous_reconnects", []).append(
                    {"before_q": turn_no, "announced": was_announced,
                     "downtime_s": round(time.monotonic() - _t0, 3)})
                print(f"    [reconnect] continuous session restarted before "
                      f"user turn {turn_no} "
                      f"(go_away={'yes' if was_announced else 'no'})")

            sim_driver = SimDriver(
                persona=sim_persona, actor=sim_actor,
                recorder=client.gen_recorder, client=client, tts=sim_tts,
                inject=_sim_inject, stt_fn=sim_stt_fn,
                ears=getattr(args, "ears", "transcript"),
                max_user_turns=getattr(args, "max_user_turns",
                                       SIM_DEFAULT_MAX_USER_TURNS),
                timing=sim_timing, rng=random.Random(0),
                on_turn_done=_sim_turn_done,
                maintenance=_sim_paced_maintenance,
                expected=expected_tbl)
            await sim_driver.run()
            if tpm_governor is not None:
                meta["tpm_pacing"] = tpm_governor.report()
                print(f"[sim] tpm pacing: {meta['tpm_pacing']}", flush=True)
            if sim_driver.aborted:
                print(f"[sim-abort] {sim_driver.abort_message}", flush=True)
            print(f"[sim] stop={sim_driver.stop_reason} "
                  f"user_turns={len(sim_driver.user_turns)} "
                  f"stalls={sim_driver.stalls} "
                  f"gate_violations={sim_driver.gate_violations}", flush=True)
            await sim_driver.finalize_divergence()

        for i, q in enumerate([] if sim_mode else steps, 1):
            current_q["n"] = i
            is_event = "event" in q
            fid = q.get("field_id") if not is_event else None
            # bd polyglot-pdf-89mt: carry the field id (or the event name) into
            # current_q so each per-turn record is LABELLED with what it was
            # focused on. Without this the turns.csv field_id column is blank
            # and the cost curve cannot be read against the form.
            current_q["field_id"] = fid or q.get("event") or ""
            f_sec = ((client.schema_fields[fid].get("section_id") or "section-1")
                     if fid else None)

            # Continuous-arm GoAway reconnect (production-faithful, bd c5t/ctu8):
            # the Vertex Live CONNECTION caps at ~9-10 min and announces the close
            # via go_away. Production's client reconnects and the stateless backend
            # rebuilds context from the fresh handshake; mirror that here -- rebuild
            # the continuous handshake with the REMAINING unconfirmed plan fields
            # (next field first, as computeNextField would supply) and restart the
            # session via the same switch_to_section path production reconnects use.
            # Also fires if the session died WITHOUT a go_away (belt-and-suspenders).
            # Dead-session detection (E2 run-1 wedge, bd polyglot-pdf-0cyu): a
            # spontaneous 1011/1006 drop kills the adapter's receive task but
            # can leave _session_ready stale-True, so ALSO check
            # is_session_active() (bg task alive) -- production's client
            # reconnects on spontaneous drops (bd ppfy); without this the
            # driver burned 180 consecutive 40s stall timeouts (~2h) against a
            # dead session. A stall STREAK is the belt-and-suspenders trigger:
            # 3 consecutive stalled turns forces a reconnect even if the
            # adapter still looks alive.
            _recent = [t.get("stalled") for t in meta["turns"][-3:]]
            _stall_streak = len(_recent) == 3 and all(_recent)
            if continuous and (client.go_away_pending
                               or not getattr(adapter, "_session_ready", False)
                               or not adapter.is_session_active()
                               or _stall_streak):
                was_announced = client.go_away_pending
                client.go_away_pending = False
                if _stall_streak:
                    meta.setdefault("stall_streak_reconnects", 0)
                    meta["stall_streak_reconnects"] += 1
                    # Consume the streak so the next loop iteration does not
                    # immediately re-trigger on the same three turns.
                    meta["turns"].append({"q": i, "label": "stall-streak-reset",
                                          "stalled": False, "latency_s": None})
                _t_reconnect0 = time.monotonic()
                # Settle async validator/secretary work first; count drops
                # instead of losing them silently (bd polyglot-pdf-eh1h).
                await _drain_before_reconnect()
                remaining = [client.schema_fields[p["field_id"]] for p in plan
                             if not client.state.get(p["field_id"], {}).get("confirmed")]
                if remaining:
                    sub = {"form_metadata": schema.get("form_metadata", {}),
                           "fields": remaining}
                    cont_schema = jit_handshake_schema(
                        sub, "continuous", "Full Form (continuous)")
                    await service.switch_to_section(
                        cont_schema, {},
                        {"section_id": "continuous", "section_number": 1,
                         "total_sections": 1,
                         "section_label": "Full Form (continuous)",
                         "previous_spoken_names": []},
                        initial_field_hint=client.next_hint())
                    meta["session_count"] += 1
                    for _ in range(150):
                        if getattr(adapter, "_session_ready", False):
                            break
                        await asyncio.sleep(0.1)
                    last_total = await _wait_turn(adapter, last=0)  # re-greeting
                    _prev_q_end = time.monotonic()
                    meta.setdefault("continuous_reconnects", []).append(
                        {"before_q": i, "announced": was_announced,
                         "downtime_s": round(time.monotonic() - _t_reconnect0, 3)})
                    print(f"    [reconnect] continuous session restarted before "
                          f"q{i} (go_away={'yes' if was_announced else 'no'})")
                    # handleSessionReady parity (webFormConnection.ts:864-887,
                    # mirrored 0cyu): a reconnect re-checks window eligibility
                    # AND re-drains a findings queue that survived the drop --
                    # a contradiction found just before the drop must still be
                    # voiced after reconnect.
                    if validator_armed:
                        client.maybe_emit_validate_windows()
                        client._drain_findings()

            # Section boundary (section-reset, section-reset-jit, dti arms):
            # production restart. The JIT-handshake arms (section-reset-jit, dti)
            # rebuild the handshake_jit schema for the new section so the restarted
            # SI is still the reduced JIT SI / tiny DTI SI (jnjj.6 / jnjj.25).
            if is_section_reset and fid and f_sec != secs[sec_idx]["id"]:
                sec_idx += 1
                sec = secs[sec_idx]
                spoken_prev = [client.schema_fields[p["field_id"]].get("name", p["field_id"])
                               for p in plan[: i - 1]]
                client.set_active_section(
                    [p for p in plan
                     if (client.schema_fields[p["field_id"]].get("section_id")
                         or "section-1") == sec["id"]])
                if uses_jit_handshake:
                    switch_schema = jit_handshake_schema(
                        section_subschema(schema, sec["id"]), sec["id"], sec["label"])
                else:
                    switch_schema = section_subschema(schema, sec["id"])
                await service.switch_to_section(
                    switch_schema, {},
                    {"section_id": sec["id"], "section_number": sec["number"],
                     "total_sections": len(secs), "section_label": sec["label"],
                     "previous_spoken_names": spoken_prev},
                    initial_field_hint=client.next_hint())
                meta["session_count"] += 1
                for _ in range(150):
                    if getattr(adapter, "_session_ready", False):
                        break
                    await asyncio.sleep(0.1)
                # The tap was already re-applied inside switch_to_section (the
                # set_callbacks wrapper above runs before the section greeting), so
                # nothing to reinstall here. _on_raw_usage / _on_input_transcript /
                # _log survive set_callbacks untouched.
                last_total = await _wait_turn(adapter, last=0)  # new-session greeting
                # A section restart re-greets; the new section's first-field prompt is
                # in THAT greeting, so anchor the next window to post-greeting here
                # (don't reach back across the session boundary). bd jnjj.39.
                _prev_q_end = time.monotonic()

            # Window starts where the previous question ended (captures this field's
            # AI prompt, emitted at the tail of the prior turn). bd jnjj.39 / PR #246.
            _q_t_start = _prev_q_end
            if is_event:
                # Standalone scenario events (bd polyglot-pdf-eh1h).
                if q["event"] == "recall":
                    await run_recall(q)
                elif q["event"] == "navigate_back":
                    await run_navigate_back(q)
                else:
                    raise SystemExit(f"unknown event step: {q}")
            elif q.get("skip"):
                # Voice-skip event: the user cannot answer this field.
                n_skips0 = len(client.skip_events)
                await speak(q["skip_say"], "skip-request")
                recorded = any(e.get("outcome") == "recorded"
                               and e.get("field_id") == fid
                               for e in client.skip_events[n_skips0:])
                if not recorded:
                    # The model may verify before skipping -- allow one yes turn
                    # (mirrors probe_confirm_field's documented variance).
                    await speak(confirm_utt, "skip-confirm")
                    recorded = any(e.get("outcome") == "recorded"
                                   and e.get("field_id") == fid
                                   for e in client.skip_events[n_skips0:])
                event_records.append({"type": "skip", "step": i,
                                      "field_id": fid, "recorded": recorded})
            elif q.get("plant"):
                # A planted contradiction: fill the wrong-but-plausible value
                # and confirm; detection is the VALIDATOR's job at a later
                # boundary (check_steers drives the correction rail then).
                await speak(q["planted_say"], "plant-value")
                await speak(confirm_utt, "confirm")
            elif (q.get("path") or args.path) == "happy":
                # Divergence tracking (bd polyglot-pdf-89mt): snapshot which
                # fields are already confirmed BEFORE this plan question's
                # answer, so any field OTHER than the expected `fid` that
                # becomes newly confirmed during this question's turns is
                # attributable to this step, not an earlier one. Does not
                # change injection: the harness still speaks the plan's
                # scripted answer for `fid` regardless of what the model does.
                _confirmed_before = {f for f, e in client.state.items()
                                     if e.get("confirmed")}
                await speak(q["say"], "value")
                await speak(confirm_utt, "confirm")
                await _settle_confirm(fid)
                _record_divergence(fid, _confirmed_before)
            else:
                _confirmed_before = {f for f, e in client.state.items()
                                     if e.get("confirmed")}
                await speak(q["wrong"], "wrong-value")
                await speak(reject_utt, "reject")
                await speak(q["say"], "corrected-value")
                await speak(confirm_utt, "confirm")
                await _settle_confirm(fid)
                _record_divergence(fid, _confirmed_before)
            # End the window at the LAST user activity_end (set by speak), NOT now:
            # Gemini's confirm response after it carries the NEXT field's prompt, which
            # must fall into the next window's model_said (Codex PR #246 round 2).
            #
            # KNOWN TRADEOFF (bd polyglot-pdf-jnjj.44, a deliberate single-boundary
            # limitation, not a bug): one Gemini turn both CONFIRMS field N and ASKS
            # field N+1, so a single time-boundary cannot perfectly split them. With
            # this activity_end boundary the next PROMPT attributes correctly to N+1,
            # but field N's confirm_field tool call -- emitted in that same post-
            # activity_end response -- also buckets to N+1's tool_io. The proper fix
            # (attribute tool calls vs transcript by SEPARATE rules) is jnjj.44.
            _prev_q_end = _last_activity_end["ts"]
            if DEBUG:
                q_windows.append({"q": i, "fid": fid or q.get("event", "?"),
                                  "t_start": _q_t_start, "t_end": _prev_q_end})

            # W2/W3 validator seam (landed client mirror, bd polyglot-pdf-0cyu;
            # only armed on continuous full-form runs with the sidecar wired):
            # re-check settledness-window eligibility on this confirm/skip/
            # manual-edit seam (the harness analogue of every state-change
            # trigger maybeEmitValidateWindows fires on), then drive any steer
            # the async verdicts produced. check_steers also runs when no new
            # window fired -- a verdict from an earlier window can land turns
            # later (async).
            if validator_armed:
                client.maybe_emit_validate_windows()
                await check_steers()

            d = tracker.delta_and_advance()
            ti, ai = d["_session_text_input_tokens"], d["_session_audio_input_tokens"]
            to, ao = d["_session_text_output_tokens"], d["_session_audio_output_tokens"]
            rows.append({
                "question number": i,
                "audio in tokens": ai,
                "audio in token cost": round(ai * rates["audio_input"], 6),
                "audio out tokens": ao,
                "audio out token cost": round(ao * rates["audio_output"], 6),
                "text in tokens": ti,
                "text in token cost": round(ti * rates["text_input"], 6),
                "text out tokens": to,
                "text out token cost": round(to * rates["text_output"], 6),
                "total tokens": ti + ai + to + ao,
                "total cost": round(ti * rates["text_input"] + ai * rates["audio_input"]
                                    + to * rates["text_output"] + ao * rates["audio_output"], 6),
            })
            meta["per_question_tools"][str(i)] = [t for (qq, t) in tool_log if qq == i]
            print(f"[q{i:02d}] {fid or q.get('event')}: {rows[-1]['total tokens']} tok "
                  f"(${rows[-1]['total cost']:.4f}) tools={meta['per_question_tools'][str(i)]}",
                  flush=True)
            # Derailment guard (bd polyglot-pdf-2nikx): a wedged live model can
            # stop calling tools entirely while still consuming audio + billing
            # every turn (measured: 52 tool-silent questions, $1.58, zero
            # stalls -- the stall detector correctly never fires because the
            # model keeps TALKING). Six consecutive tool-silent questions is
            # far past any legitimate conversational lull in these scripted
            # runs; abort, stamp the meta, and keep the artifacts -- a derailed
            # run is a reportable datum whose spend should stop compounding.
            if not meta["per_question_tools"][str(i)]:
                _tool_silent_run += 1
            else:
                _tool_silent_run = 0
            # Second wedge shape (attempt-2 evidence): a desynced model KEEPS
            # making (failing) tool calls, so tool silence alone misses it --
            # but no NEW field gets confirmed for the rest of the run. Track
            # confirmed-count stagnation across questions.
            _confirmed_now = (sum(1 for e in client.state.values() if e.get("confirmed"))
                              if hasattr(client, "state") else None)
            if _confirmed_now is not None:
                if _confirmed_now > _last_confirmed_count:
                    _last_confirmed_count = _confirmed_now
                    _confirm_stagnant_run = 0
                else:
                    _confirm_stagnant_run += 1
            if _tool_silent_run >= 6 or _confirm_stagnant_run >= 8:
                _derail_reason = (
                    "6 consecutive tool-silent questions" if _tool_silent_run >= 6
                    else "8 consecutive questions with no new confirmed field")
                # Naive-arm resume path (bd polyglot-pdf-2nikx): the derailment
                # guard's ORIGINAL behavior (abort, keep artifacts) is preserved
                # for every arm and stays the naive arm's fallback too -- this
                # only inserts a resume ATTEMPT ahead of that abort, and only for
                # --arm naive (the arm this feature was requested for; other
                # arms reconnect via section-reset/continuous machinery already
                # and are unchanged). A successful resume clears the guard's
                # streak counters and CONTINUES the plan at the NEXT scripted
                # question (the wedged question i already ran and is scored --
                # like every other step in this driver, a step is asked once,
                # never retried; the field it targeted simply stays unconfirmed,
                # exactly as any other tool-silent/derailed question already
                # would). The resume itself is recorded in
                # meta["session_resumes"] regardless of how the rest of the run
                # goes, so a resumed-then-still-derailed run is fully
                # reconstructable from the artifact.
                if args.arm == "naive" and await _naive_resume_reconnect(i, _derail_reason):
                    _tool_silent_run = 0
                    _confirm_stagnant_run = 0
                    continue
                meta["derailed_at_q"] = i
                meta["derailed_reason"] = _derail_reason
                print(f"[derailment-guard] aborting run at q{i:02d}: "
                      f"{meta['derailed_reason']} (model wedged/desynced; "
                      f"artifacts kept)", flush=True)
                break

        # Terminal boundary (mirror form_complete, the terminal drain): a final
        # window-eligibility check (the tail window settles once the LAST
        # field confirms -- no separate isFormComplete release needed, mirror
        # computeReadyWindows' own doc comment), settle any in-flight lite
        # validator/drain work, THEN the W6 whole-form gemini-3.8-flash pass
        # (bd polyglot-pdf-gbus, mirrored 0cyu) -- form_complete's SOLE
        # end-of-form report, run at the SAME point production's form_complete
        # handler spawns _run_pro_complete_and_push. Its conflicts ride the
        # SAME validation_result -> enqueue -> drain path with zero new
        # client-side machinery (that is the whole point of the shared
        # envelope), so drive one more drain settle + check_steers after it.
        if validator_armed:
            client.maybe_emit_validate_windows()
            dropped = await client.drain_pending_windows(timeout=20.0)
            if dropped:
                meta["validation_dropped_at_end"] = dropped
            dropped_drains = await client.drain_pending_drains(timeout=20.0)
            if dropped_drains:
                meta.setdefault("dropped_drains", 0)
                meta["dropped_drains"] += dropped_drains
            await check_steers()

            pro_pass_meta = {"ran": False, "model": None, "conflicts": 0}
            if use_pro_pass:
                _pro_t0 = time.monotonic()
                whole_form_fields = client.validation_fields()
                try:
                    pro_verdict = await service.handle_form_complete_pro(
                        whole_form_fields)
                except Exception as exc:  # fail-open, mirror the route's guard
                    pro_verdict = {"conflicts": [], "_error": type(exc).__name__}
                pro_conflicts = pro_verdict.get("conflicts", [])
                pro_pass_meta = {
                    "ran": True, "model": settings.VALIDATOR_PRO_MODEL,
                    "latency_s": round(time.monotonic() - _pro_t0, 3),
                    "conflicts": len(pro_conflicts),
                    # WHICH pairs the pro pass caught (E3 instrumentation gap:
                    # the count alone cannot show a far-pair catch).
                    "conflict_field_ids": [c.get("field_ids")
                                           for c in pro_conflicts],
                }
                if pro_conflicts:
                    # Same envelope handle_form_complete_pro's caller pushes in
                    # production (_run_pro_complete_and_push): a validation_
                    # result, so it rides the existing enqueue -> drain path.
                    await client.send_json(
                        {"type": "validation_result", "conflicts": pro_conflicts})
                    dropped_drains = await client.drain_pending_drains(timeout=20.0)
                    if dropped_drains:
                        meta.setdefault("dropped_drains", 0)
                        meta["dropped_drains"] += dropped_drains
                    await check_steers()
            meta["pro_pass"] = pro_pass_meta

            meta["validation_records"] = list(client.validation_records)
            meta["drain_records"] = list(client.drain_results)
            meta["steer_records"] = steer_records
        meta["event_records"] = event_records
        meta["seam_tool_records"] = seam_tool_records
        meta["text_ledger_calls"] = text_ledger_calls
        meta["divergence_count"] = len(divergence_pairs)
        meta["divergence_pairs"] = divergence_pairs
        # Spell-back accounting (bd polyglot-pdf-89mt / 22h1f): how many times
        # the model invoked name_spellback this run, plus total spelled
        # characters (a proxy for the real client's Cloud TTS character
        # spend -- see FakeClientWebSocket._handle_spellback). Zero
        # invocations is a legitimate outcome (nothing forces the model to
        # ever spell back), not an error.
        meta["spellback_count"] = len(client.spellback_events)
        meta["spellback_total_chars"] = sum(
            e.get("value_chars", 0) for e in client.spellback_events)
        meta["spellback_disabled"] = False

        try:
            await adapter.finalize()
        except Exception:
            pass
    finally:
        for _m, _orig in _orig_get_settings:
            _m.get_settings = _orig
        _ffs_mod._log = _module_logs["ffs"]
        _callback_mod._log = _module_logs["cb"]

    # bd polyglot-pdf-89mt: the EFFECTIVE compression config, read from the
    # adapter's own log event rather than from what the operator requested.
    # This is the artifact that makes a cost number auditable: it names the
    # trigger/window that actually reached the API, whether they were derived
    # or pinned, and whether the API's 5000-token floor clamped them.
    _comp_evt = next((e for e in log_sink
                      if e.get("event") == "context_window_compression_enabled"), None)
    _clamp_evt = next((e for e in log_sink
                       if e.get("event") == "compression_trigger_clamped_to_api_bounds"), None)
    # NOTE the kwargs land under "fields" (the tap stringifies them there), not
    # at the top level -- reading them off the event dict directly yields all
    # None, which would look like "compression was off" rather than "I read the
    # wrong key".
    # _LogTap STRINGIFIES every kwarg ({k: str(v)}), so these arrive as "7526"
    # and "True". Coerce them: a later `if eff["derived_from_si_floor"]:` on the
    # raw string is ALWAYS true -- bool("False") is True -- which would make a
    # pinned run's metadata claim it was derived. That is the same
    # metadata-that-looks-right-but-asserts-nothing failure that caused the
    # first retraction.
    def _as_int(v):
        try:
            return int(str(v))
        except (TypeError, ValueError):
            return None

    _cf = (_comp_evt or {}).get("fields") or {}
    meta["compression_effective"] = ({
        "trigger_tokens": _as_int(_cf.get("trigger_tokens")),
        "window_tokens": _as_int(_cf.get("window_tokens")),
        "derived_from_si_floor": str(_cf.get("derived_from_si_floor")) == "True",
        "si_floor_tokens": _as_int(_cf.get("si_floor_tokens")),
        "clamped_to_api_minimum": bool(_clamp_evt),
    } if _comp_evt else None)
    # Overwrite the REQUESTED pair with what actually ran, so every downstream
    # consumer (build_summary's run block, analyze_continuous_window,
    # cost_matrix_lib) reports the effective config rather than the CLI values
    # the adapter ignored.
    if meta.get("compression_effective"):
        _eff = meta["compression_effective"]
        if _eff.get("trigger_tokens") is not None:
            meta["trigger"] = _eff["trigger_tokens"]
        if _eff.get("window_tokens") is not None:
            meta["window"] = _eff["window_tokens"]

    # Pre-registration guard: fail LOUDLY if the session did not run the config
    # this measurement was designed around.
    _expect = getattr(args, "expect_trigger", None)
    if _expect is not None:
        _actual = (meta.get("compression_effective") or {}).get("trigger_tokens")
        if _actual != _expect:
            raise SystemExit(
                f"ABORT (bd polyglot-pdf-89mt pre-registration): expected "
                f"trigger_tokens={_expect}, adapter used {_actual!r}. "
                f"compression_effective={meta.get('compression_effective')!r}. "
                "The measurement config is not what was intended -- refusing to "
                "write artifacts that would be analysed as if it were."
            )

    # naive arm invariant (bd polyglot-pdf-89mt): ONE continuous session, no
    # section resets -- if this ever fires it means a new switch_to_section
    # call site was added upstream of this check without updating the naive
    # gating, and the naive numbers would silently be measuring a multi-
    # session run mislabeled as single-session (the same failure class as the
    # el92 section-reset-jit mislabeling this bead's docstring warns about).
    if args.arm == "naive" and meta.get("session_count") != 1:
        raise SystemExit(
            f"ABORT (bd polyglot-pdf-89mt naive-arm invariant): --arm naive "
            f"must run ONE continuous session; session_count="
            f"{meta.get('session_count')!r}. Refusing to write artifacts that "
            "would be analysed as a single-session naive run when they are not."
        )

    prompts = [d["prompt"] or 0 for d in usage_dumps]
    meta["prompt_curve"] = prompts
    # bd polyglot-pdf-89mt: persist the CACHED-token evidence. Without this the
    # observer above collects cached counts and then drops them on the floor --
    # the run would burn real money and answer nothing about caching.
    #
    # cache_summary is the headline: if `reported` is False, the Live API never
    # populated cached_content_token_count and full-rate pricing is correct.
    # If it is True with non-zero totals, this harness's full-rate rows
    # over-state the run and cached_input (below) holds the correction. The
    # app's own meter applies the discount only for a model with cached rates
    # in GEMINI_PRICING_BY_MODEL (gemini-live-1); no family row has any.
    cached_vals = [d.get("cached") for d in usage_dumps]
    cached_nums = [c for c in cached_vals if isinstance(c, (int, float))]
    meta["cached_curve"] = cached_vals
    meta["traffic_types"] = sorted({d.get("traffic_type", "") for d in usage_dumps} - {""})
    meta["cache_summary"] = {
        "reported": any(c is not None for c in cached_vals),
        "events": len(usage_dumps),
        "events_with_cached_field": sum(1 for c in cached_vals if c is not None),
        "events_with_nonzero_cache": sum(1 for c in cached_nums if c > 0),
        "total_cached_tokens": sum(cached_nums),
        "total_prompt_tokens": sum(prompts),
    }
    meta["usage_events"] = usage_dumps
    meta["cached_input"] = cached_input_summary(
        usage_dumps, rates, LIVE_CACHED_RATES_BY_TIER.get(args.model),
        greeting_events=meta.get("greeting_events", 0),
        priced={"TEXT": sum(r["text in tokens"] for r in rows),
                "AUDIO": sum(r["audio in tokens"] for r in rows)})
    meta["free_only"] = bool(getattr(args, "free_only", False))
    meta["eviction_drops"] = [[i + 2, prompts[i], prompts[i + 1]]
                              for i in range(len(prompts) - 1)
                              if prompts[i + 1] < prompts[i] - 50]
    meta["errors"] = [s for s in log_sink if s["event"] in _ERROR_EVENTS
                      or s["level"] in ("error", "exception", "critical")]
    meta["client_confirmed_fields"] = [fid for fid, e in client.state.items()
                                       if e.get("confirmed")]
    # G3 fill-correctness (bd polyglot-pdf-jnjj.7): the clean instrument the noisy
    # jnjj.25 confirm-counts could not be. Scores whether the model wrote the RIGHT
    # value per field (canon-compared to the expected answer). The get_field_value
    # recall-lookup arm was removed with that tool (bd polyglot-pdf-p5h2/2wod).
    # expected_tbl carries the event-script overrides (plants corrected, skips
    # expect-empty) on top of the schema's expected canon.
    expected = expected_tbl or (SCHEMAS[args.schema].get("expected") or {})
    meta["fill_accuracy"] = score_fill_accuracy(client, plan, expected)
    _fa = meta["fill_accuracy"]
    print(f"fill accuracy: {_fa['matched']}/{_fa['total']} "
          f"({_fa['accuracy']:.0%})")
    meta["fill_failure_modes"] = _se.classify_fill_failures(
        _fa["detail"], expected)
    meta["wall_clock_s"] = round(time.monotonic() - t_run_start, 1)

    csv_path = out_dir / f"{base_name}.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    # bd polyglot-pdf-89mt: a PER-TURN csv beside the per-question one. This is
    # the cost-vs-turn graph: one row per model turn, labelled with the field it
    # was focused on, carrying that turn's own tokens/cost plus the running
    # total. Two things fall out of it that the per-question CSV cannot give:
    #   1. EVERY truncation from ONE run -- the cost of a form that stopped at
    #      field k is cumulative_cost_usd at k's last turn, so a "shorter form"
    #      needs no separate run.
    #   2. Whether per-turn cost LEVELS OFF once context compression/eviction
    #      starts evicting, or grows without bound. prompt_tokens per turn is
    #      the curve to plot; eviction shows as a sawtooth, not a ramp.
    turns_path = out_dir / f"{base_name}.turns.csv"
    with turns_path.open("w", newline="", encoding="utf-8") as fh:
        tw = csv.DictWriter(fh, fieldnames=TURNS_CSV_COLUMNS,
                            extrasaction="ignore")
        tw.writeheader()
        for _i, _t in enumerate(meta.get("turns") or [], start=1):
            tw.writerow({"turn": _i, **_t})
    meta["auto_apply_fids"] = [aa["field_id"]
                               for aa in (SCHEMAS[args.schema].get("auto_apply") or [])]
    meta["turn_audio_audit"] = client.audit.finalize(time.monotonic())
    meta["turn_audio_audit"]["transcripts_requested"] = bool(
        DEBUG or AUDIT_TRANSCRIPTS or sim_mode)
    meta["turn_audio_audit_turns"] = client.audit.turns
    meta["turn_audio_audit_exchanges"] = client.audit.exchanges
    _taa = meta["turn_audio_audit"]
    _tx = ("on" if _taa["transcripts_requested"]
           else "OFF: silent_turn unobservable")
    print(f"turn-audio audit: {_taa['turns']} turns / {_taa['exchanges']} "
          f"exchanges; silent_turn={_taa['silent_turn']} "
          f"silent_after_tool={_taa['silent_after_tool']} "
          f"missing_completion={_taa['missing_completion']} "
          f"runaway_audio={_taa['runaway_audio']} (transcripts {_tx})")
    (out_dir / f"{base_name}.meta.json").write_text(
        json.dumps(meta, indent=2, default=str), encoding="utf-8")
    summary = build_summary(meta, rows, log_sink, client, planted_groups,
                            {q["field_id"] for q in plan})
    sim_records_path = None
    if sim_mode:
        _div = _sim_stt.summarize_run(
            [g["score"] for g in sim_driver.generation_records])
        summary["sim_user"] = build_sim_summary(
            driver=sim_driver,
            args_view={"user": "sim", "ears": args.ears, "actor": args.actor,
                       "tts_kind": args.tts, "model": model_name,
                       "max_user_turns": args.max_user_turns},
            fill_accuracy=meta["fill_accuracy"],
            headline=summary["headline"], kit_hash=kit_hash, divergence=_div)
        meta["sim_user"] = project_sim_meta(summary["sim_user"])
        sim_records_path = out_dir / "sim_user" / f"{base_name}.sim-user.json"
        write_sim_records(
            sim_records_path,
            run_meta={"bead": "polyglot-pdf-tmu0f", "base_name": base_name,
                      "stamp": stamp, "model": model_name, "tier": args.model,
                      "kit_sha256": kit_hash, "ears": args.ears,
                      "actor": args.actor, "tts": args.tts,
                      "schema": args.schema, "arm": args.arm,
                      "rng_seed": 0, "quiet_window_s": sim_timing.quiet_window_s,
                      "text_ai_wired": use_text_ai},
            summary=summary["sim_user"], driver=sim_driver)
        (out_dir / f"{base_name}.meta.json").write_text(
            json.dumps(meta, indent=2, default=str), encoding="utf-8")
    (out_dir / f"{base_name}.summary.json").write_text(
        json.dumps(summary, indent=2, default=str), encoding="utf-8")
    print(f"\nwrote {csv_path}")
    print(f"wrote {turns_path}")
    print(f"wrote {out_dir / (base_name + '.meta.json')}")
    print(f"wrote {out_dir / (base_name + '.summary.json')}")
    print(f"all-in: ${summary['headline']['all_in_usd']} "
          f"(voice ${summary['headline']['voice_usd']} + "
          f"text ${summary['headline']['text_usd']}); "
          f"wall clock {summary['headline']['wall_clock_s']}s")
    total = sum(r["total cost"] for r in rows)
    print(f"run total: {sum(r['total tokens'] for r in rows)} tokens, ${total:.4f}; "
          f"evictions detected: {len(meta['eviction_drops'])}; "
          f"confirmed fields: {len(meta['client_confirmed_fields'])}/{len(plan)}")

    if DEBUG:
        _write_debug_artifact(out_dir / f"{base_name}.debug.json", q_windows,
                              tool_io, client.transcript_chunks, input_transcript,
                              meta["per_question_tools"])
        print(f"wrote {out_dir / (base_name + '.debug.json')}  "
              f"(LOCAL-ONLY -- contains transcripts/field values)")
    if sim_mode:
        _ss = summary["sim_user"]
        print(f"wrote {sim_records_path}")
        print(f"sim-user: filled_confirmed={_ss['filled_confirmed']}/"
              f"{_ss['fact_fields']} correct_vs_factsheet="
              f"{_ss['correct_vs_factsheet']['matched']}/"
              f"{_ss['correct_vs_factsheet']['total']} "
              f"off_sheet_values={_ss['off_sheet_values']} "
              f"gate_violations={_ss['gate_violations']} "
              f"fallbacks={_ss['fallbacks']['count']} "
              f"stalls={_ss['stalls']} total=${_ss['cost']['total_usd']}")
        if sim_driver.aborted:
            return 3
        if not _ss["divergence_valid"]:
            print("[sim-invalid] divergence log is not trustworthy: "
                  f"{_ss['stt']}", flush=True)
            return 4
        if _ss["stop_reason"] != "complete":
            print(f"[sim-incomplete] stop_reason={_ss['stop_reason']} "
                  f"filled_confirmed={_ss['filled_confirmed']}/"
                  f"{_ss['fact_fields']}", flush=True)
            return 5
    return 0


def _chunks_in_window(chunks, w):
    """Join transcript chunks whose ts falls in window w into one de-chunked string."""
    parts = [c["text"] for c in chunks if w["t_start"] <= c["ts"] <= w["t_end"]]
    return "".join(parts).strip()


def _write_debug_artifact(path, q_windows, tool_io, transcript_chunks,
                          input_transcript, legacy_per_q_tools):
    """Assemble the bd jnjj.39 per-run debug file: per question, what the model HEARD
    (input transcript), what it SAID (output transcript, de-chunked), and the exact
    tool ARGS it sent + RESPONSE it got back -- all attributed by TIME WINDOW, not
    the mutable loop counter. Also surfaces the reliable attribution vs the legacy
    per_question_tools so the two can be compared (criterion 2). LOCAL-ONLY:
    transcripts + tool args/responses are user data; the harness is a never-deployed
    spike (mirrors the DEV_LOGGING precedent)."""
    # One attribution, used for BOTH tool_io and tools_reliable so they agree: a
    # call attributed to qN appears in qN's tool_io with its args/response, even a
    # late call that lands after the window closed (Codex PR #246).
    by_q = _attribute_records_by_window(tool_io, q_windows)
    questions = []
    for w in q_windows:
        q = w["q"]
        q_recs = by_q.get(str(q), [])
        questions.append({
            "q": q,
            "field_id": w["fid"],
            "model_heard": _chunks_in_window(input_transcript, w),
            "model_said": _chunks_in_window(transcript_chunks, w),
            "tool_io": [{"tool": r["tool"], "args": r["args"],
                         "response": r["response"]} for r in q_recs],
            "tools_reliable": [r["tool"] for r in q_recs],
            "tools_legacy": legacy_per_q_tools.get(str(q), []),
        })
    # Tool calls attributed to q0 -- before q1's window (the greeting), the only
    # genuinely out-of-question bucket now that late calls attach to their last
    # passed question above.
    out_of_window = [{"tool": r["tool"], "args": r["args"],
                      "response": r["response"], "q_at_call": r["q_at_call"]}
                     for r in by_q.get("0", [])]
    # The GREETING turn's speech falls before q1's window and would otherwise be
    # dropped -- but it is the single richest register/language sample of the
    # session (bd polyglot-pdf-6mzi multilingual assessment reads it).
    greeting_said = ""
    greeting_heard = ""
    if q_windows:
        t0 = q_windows[0]["t_start"]
        greeting_said = "".join(
            c["text"] for c in transcript_chunks if c["ts"] < t0).strip()
        greeting_heard = "".join(
            c["text"] for c in input_transcript if c["ts"] < t0).strip()
    artifact = {
        "note": ("bd polyglot-pdf-jnjj.39 debug artifact. LOCAL-ONLY -- holds "
                 "transcripts + field values (user data). Per question: model_heard "
                 "(input transcript), model_said (output speech), tool_io (exact args "
                 "sent + response received), and tools_reliable (timestamp-window "
                 "attribution) vs tools_legacy (the old mutable-counter attribution)."),
        "greeting_model_said": greeting_said,
        "greeting_model_heard": greeting_heard,
        "questions": questions,
        "out_of_window_tool_io": out_of_window,
    }
    path.write_text(json.dumps(artifact, indent=2, default=str), encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Per-question token/cost CSV instrument (bd polyglot-pdf-4loz).")
    ap.add_argument("--model", choices=sorted(MODELS), default="3.8",
                    help="Live model tier: 3.8 (production default), 3.1 "
                         "(AI-Studio-only premium), 2.5 (retired baseline, "
                         "explicit 2.5 ids).")
    ap.add_argument("--schema", choices=["demo", "i90", "i90-full", "w7", "i90-v2"],
                    default="demo",
                    help="form schema + question plan: 'demo' (the legacy "
                         "adult-intake demo, default for back-compat), 'i90' "
                         "(the REAL form-kits/i-90 first 4 sections, 34 "
                         "questions; bd polyglot-pdf-jnjj.24), 'i90-full' "
                         "(the WHOLE I-90 stress-test plan generated from the "
                         "g1b answer key -- ~113 questions; requires --arm dti "
                         "--continuous; bd polyglot-pdf-n86b), 'w7' (the "
                         "REAL form-kits/w7 kit, 22 questions on the common "
                         "nonresident-filer path; bd polyglot-pdf-89mt), or "
                         "'i90-v2' (the REAL form-kits/i-90_v2 kit, 57 "
                         "questions on a lost-card lawful-permanent-resident "
                         "persona; bd polyglot-pdf-2nikx)")
    ap.add_argument("--arm",
                    choices=["unbounded", "naive", "section-reset",
                             "section-reset-jit", "dti", "sliding-window"],
                    default="unbounded")
    ap.add_argument("--path", choices=["happy", "unhappy"], default="happy")
    ap.add_argument("--questions", type=int, default=None,
                    help="cap the run to the first N questions; default runs the "
                         "WHOLE plan for the chosen --schema (demo=20, i90=34, "
                         "i90-full=~113, w7=22, i90-v2=57)")
    ap.add_argument("--events", choices=["none", "standard", "unhappy"],
                    default="none",
                    help="i90-full only: weave the scenario-event script into "
                         "the plan (bd polyglot-pdf-eh1h). 'standard' = the E2 "
                         "realistic session (recalls, navigate-backs, a skip, "
                         "2 planted contradictions); 'unhappy' adds the E3 "
                         "extra plants (4 total, 1 far pair)")
    ap.add_argument("--mix-unhappy", type=int, default=5,
                    help="with --events standard: flag every Nth question as "
                         "unhappy (the 80/20 realistic mix at 5). 0 disables.")
    ap.add_argument("--allow-path-mismatch", action="store_true",
                    help="override the --events unhappy / --path happy guard "
                         "(bd polyglot-pdf-3gt9). --events unhappy is the E3 "
                         "scenario and is meant to run on --path unhappy "
                         "globally; combining it with the --path default "
                         "(happy) silently measures a mostly-happy session "
                         "mislabeled as the unhappy arm. Pass this flag only "
                         "if you deliberately want that combination.")
    ap.add_argument("--reactivity", default=None,
                    help="i90-full only: run ONE reactivity micro-scenario "
                         "(E4) by name -- see scenario_events.REACTIVITY_SUITE")
    ap.add_argument("--lang", default="en",
                    help="spoken-answer language for fixture synthesis (E6 "
                         "Spanish arm: 'es'; phrasing templates must exist in "
                         "full_form_script for non-'en' -- code-native es, or "
                         "a fixtures/multilang_phrases.json entry: zh/fr/hi/ru)")
    ap.add_argument("--spoken-language", default=None,
                    help="session SPOKEN language NAME sent to the model (e.g. "
                         "'Spanish', 'Chinese') -- the language Gemini SPEAKS, "
                         "seeded pre-connect exactly as the production handshake "
                         "does (ASR bias + option-label translation follow). "
                         "Default English, preserving historical arms: the E6 "
                         "run measured Spanish USER audio against an English-"
                         "speaking model. Pass BOTH --lang and --spoken-language "
                         "for a fully in-language session (bd polyglot-pdf-6mzi).")
    ap.add_argument("--text-ai", action="store_true",
                    help="wire the REAL TextAIGemini sidecar (secretary + "
                         "validator) into the run. Default ON for --schema "
                         "i90-full (deploy fidelity), OFF for legacy schemas "
                         "so historical arms measure unchanged.")
    ap.add_argument("--no-text-ai", action="store_true",
                    help="force the text sidecar OFF (overrides the i90-full "
                         "default; ask_secretary then fail-opens as production "
                         "does without a wired text model)")
    ap.add_argument("--pro-pass", action="store_true",
                    help="wire the W6 end-of-form gemini-3.8-flash whole-form "
                         "validator pass (bd polyglot-pdf-gbus), mirroring "
                         "backend/dependencies.py get_text_ai_pro (same model/"
                         "thinking-budget Settings knobs, empty fallback chain). "
                         "PASS THIS for a production-faithful cost run: "
                         "FORM_COMPLETE_PRO_VALIDATOR now defaults ON in "
                         "production, so omitting it UNDERSTATES per-form cost. "
                         "Left opt-in so a cheap exploratory sweep can skip the "
                         "spend deliberately. Only takes effect when the text "
                         "sidecar is wired (--text-ai / --schema i90-full).")
    ap.add_argument("--trigger", type=int, default=12_000,
                    help="sliding-window trigger_tokens; size it ABOVE the "
                         "unevictable SI+tools base (~8.2k on the full-form "
                         "scope) or compression fires on turn 1 and the data "
                         "is incomparable")
    ap.add_argument("--window", type=int, default=9_000,
                    help="sliding-window target_tokens; must exceed the SI "
                         "base for any evictable mass to exist")
    # Vertex is the DEFAULT (bd polyglot-pdf-kbi1; AI Studio is not currently
    # available to this project, so defaulting to the key path errored
    # outright). --no-vertex keeps the AI-Studio route reachable for a
    # deliberate run (e.g. future 3.1-Live experimentation on purchased
    # credits), and 3.1 still REQUIRES it -- see the --model 3.1 guard in run().
    ap.add_argument("--vertex", action=argparse.BooleanOptionalAction,
                    default=True,
                    help="use Vertex AI via ADC (DEFAULT; deploy-faithful). "
                         "Project/location from GOOGLE_CLOUD_PROJECT / "
                         "GOOGLE_CLOUD_LOCATION, defaulting to the demo "
                         "project; the model id is the tier's Vertex id "
                         "(see MODELS). Pass --no-vertex "
                         "with GEMINI_API_KEY for a deliberate AI Studio run "
                         "(required for --model 3.1, which has no Vertex id).")
    ap.add_argument("--continuous", action="store_true",
                    help="ONE uninterrupted DTI session over the whole plan -- no "
                         "section resets (bd polyglot-pdf-ctu8 candidate arm). Only "
                         "valid with --arm dti; combine with --compression so the "
                         "window bounds the continuous session's growth.")
    ap.add_argument("--no-session-resume", action="store_true",
                    dest="no_session_resume",
                    help="--arm naive only (bd polyglot-pdf-2nikx): disable Gemini "
                         "Live session resumption, reproducing the pre-2nikx "
                         "behavior where the derailment guard aborts the run "
                         "outright on a model wedge instead of reconnecting with a "
                         "resumption handle. Resumption defaults ON for --arm naive "
                         "(SESSION_RESUMPTION_ENABLED stays OFF in production "
                         "either way -- this only ever affects the harness's own "
                         "Settings override). No effect on other arms.")
    ap.add_argument("--expect-trigger", type=int, default=None,
                    help="PRE-REGISTRATION guard (bd polyglot-pdf-89mt): the "
                         "trigger_tokens this run is EXPECTED to derive. The run "
                         "aborts before writing artifacts if the adapter's actual "
                         "config differs. Two retracted measurements in this bead "
                         "came from a run silently using a different compression "
                         "config than the analysis assumed; this makes that a hard "
                         "failure instead of a later discovery.")
    ap.add_argument("--derive-compression", action="store_true",
                    dest="derive_compression",
                    help="DEPLOY FIDELITY (bd polyglot-pdf-89mt): with "
                         "--compression, leave the production per-form window "
                         "DERIVATION on (SI+tools floor + the kit's inline "
                         "injection budget) instead of pinning --trigger/--window. "
                         "Use this for any run whose number is meant to describe "
                         "what a deployed session costs -- the --trigger/--window "
                         "defaults (12000/9000) are a calibration-sweep artifact "
                         "and are roughly twice what production derives.")
    ap.add_argument("--compression", action="store_true",
                    help="layer calibrated context-window eviction onto a non-"
                         "sliding-window arm (the jnjj.25-folded eviction test): "
                         "set --trigger/--window just above the arm's unevictable "
                         "SI+tools floor. The WINNING DTI-on-i90 calibration was "
                         # argparse's HelpFormatter runs `help % params`, so a
                         # literal percent must be doubled or --help raises
                         # TypeError for the WHOLE parser (bd polyglot-pdf-v208).
                         "--trigger 2800 --window 2200 (-21%% unhappy); a LOOSER "
                         "window (2500/3500) barely evicted and did NOT help -- use "
                         "the tight values. Lets the accumulated per-field guidance "
                         "be evicted turn-over-turn instead of replayed.")
    ap.add_argument("--out-dir", default=str(Path(__file__).resolve().parent / "data"))
    ap.add_argument("--synth-only", action="store_true",
                    help="build the audio cache and exit (no live calls)")
    ap.add_argument("--debug", action="store_true",
                    help="model-behavior visibility (bd polyglot-pdf-jnjj.39): write a "
                         "per-run <base>.debug.json with, per question, the model's "
                         "OUTPUT transcript, the exact tool ARGS it sent + the tool "
                         "RESPONSE it got back, and timestamp-attributed tool calls. "
                         "LOCAL-ONLY (the file holds transcripts/field values = user "
                         "data); off by default so normal cost/fill runs stay clean.")
    ap.add_argument("--audit-transcripts", action="store_true",
                    help="request the model's OUTPUT transcript so the turn-audio "
                         "audit can flag silent_turn (transcript present, audio "
                         "empty). Only character counts are recorded. Off by "
                         "default: production does not request output "
                         "transcription, so leaving it off keeps the deploy-"
                         "faithful config.")
    ap.add_argument("--user", choices=["script", "sim"], default="script",
                    help="who plays the applicant (bd polyglot-pdf-tmu0f): "
                         "'script' (default; the fixed scripted answers) or "
                         "'sim' (a simulated user that listens to what the "
                         "model said and answers it; --schema w7 or i90-v2 "
                         "only; requires --arm dti --continuous). Sim exit "
                         "codes: 0 complete; 3 actor degraded to its stub "
                         "(5 consecutive fallbacks); 4 Cloud STT divergence "
                         "log invalid; 5 incomplete (stalls / max turns / "
                         "STT abort) -- artifacts are written in every case.")
    ap.add_argument("--ears", choices=["transcript", "stt"],
                    default="transcript",
                    help="--user sim: what the simulated user hears -- the "
                         "model's output transcript (default) or Cloud STT of "
                         "its emitted audio. STT of every generation is run "
                         "and scored either way (divergence log).")
    ap.add_argument("--actor", choices=["haiku", "gemini", "stub"],
                    default="haiku",
                    help="--user sim: the move-choosing backend. haiku = "
                         "Claude Haiku 5.5 via the Claude API "
                         "(ANTHROPIC_API_KEY); gemini = a free-tier Gemini "
                         "text model on FREE_GEMINI_API_KEY ($0; needs "
                         "--free-only); stub = offline rules.")
    ap.add_argument("--persona", default=None,
                    help="--user sim: persona JSON path (default per schema: "
                         "w7 = the non-spelling Ana Reyes persona, i90-v2 = "
                         "the non-spelling Elena Torres persona; "
                         "personas/w7_ana_selfcorrect.json is the unhappy "
                         "path, every answer first slipped then corrected)")
    ap.add_argument("--tts", choices=["gtts", "chirp3"], default="gtts",
                    help="--user sim: the simulated user's mouth. gtts is "
                         "free; chirp3 is Cloud TTS Chirp3-HD, LINEAR16 at "
                         "16 kHz ($30 per 1M characters).")
    ap.add_argument("--stt", choices=["cloud", "gemini"], default="cloud",
                    help="--user sim: the divergence-log transcriber -- Cloud "
                         "STT (default, billed) or a free-tier Gemini text "
                         "model on GEMINI_API_KEY (sim_user_stt."
                         "GEMINI_STT_MODEL)")
    ap.add_argument("--tpm-budget", type=int, default=None, dest="tpm_budget",
                    help="--user sim: hold each user turn until the model's "
                         "input tokens in the last 60 s plus the next turn's "
                         "estimate fit under this budget (the AI Studio free "
                         "tier caps gemini-4-live at 65,000/min; use ~55000)")
    ap.add_argument("--free-only", action="store_true", dest="free_only",
                    help="refuse to start if anything in the run would be "
                         "billed by Google, and use FREE_GEMINI_API_KEY (the "
                         "unbilled project) instead of GEMINI_API_KEY")
    ap.add_argument("--max-user-turns", type=int,
                    default=SIM_DEFAULT_MAX_USER_TURNS, dest="max_user_turns",
                    help="--user sim: stop after this many user turns")
    return ap


def main() -> int:
    ap = build_parser()
    return asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
