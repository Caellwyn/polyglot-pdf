"""Simulated-user actor core (bd polyglot-pdf-ctzze, epic polyglot-pdf-ya4vi).

Each turn the actor gets what Gemini just said (text) and returns ONE move
{move, field_key} drawn from closed enums. The HARNESS renders the words
(`render`), never the actor, so every value spoken is a fact-sheet string:
"no off-sheet value" holds by construction.

Pieces:
  - Persona / load_persona: the synthetic fact sheet (answer key).
  - move_schema / validate_decision: the strict structured-output contract.
  - render: move -> spoken text, templates + fact strings only. A fact may
    carry an optional "slip" (a plausible wrong value with its own answer and
    spoken text); the FIRST `answer` for such a field speaks the slip, so the
    interviewer's read-back is wrong and the actor must reject-and-correct.
    The slip is fact-sheet text too, so it is never an off-sheet value.
  - referee: a deterministic exact-match check that overrides the actor's
    verdict on a read-back that plainly says the true value (or the slip).
  - StubActor: deterministic offline backend (and the fallback).
  - HaikuActor: Claude Haiku 5.5 via the Claude API (anthropic SDK,
    ANTHROPIC_API_KEY), strict JSON output. Deliberately NOT Vertex: Vertex
    bills Google pay-as-you-go, the Claude API uses Anthropic credits.
  - GeminiActor: the same contract on an AI Studio FREE-tier Gemini text model
    (google-genai, FREE_GEMINI_API_KEY only, never the billed key); $0.

Offline-importable: `anthropic` and `google.genai` are imported lazily in
HaikuActor / GeminiActor only. ASCII only.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Optional

MOVES = ("answer", "confirm", "reject_and_correct", "spell",
         "repeat_request", "acknowledge")
FIELD_MOVES = frozenset({"answer", "spell", "reject_and_correct"})
NONE_KEY = "none"

HAIKU_MODEL = "claude-haiku-5-5"
# Claude API list price, USD per million tokens, for prompts of 100K tokens or
# fewer.
HAIKU_55_USD_PER_MTOK = {"input": 0.10, "output": 0.50}
# Cache multipliers are the standard Anthropic ratios (read 0.1x, 5-min write
# 1.25x of the input rate); an assumption, not a measured figure.
_CACHE_READ_MULT = 0.10
_CACHE_WRITE_MULT = 1.25

PERSONA_DIR = Path(__file__).resolve().parent / "personas"


# --------------------------------------------------------------------------
# Persona
# --------------------------------------------------------------------------
@dataclass
class Persona:
    persona_id: str
    form: str
    description: str
    behavior: dict
    facts: dict


def load_persona(path) -> Persona:
    """Load and structurally validate a persona JSON. Raises ValueError."""
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise ValueError("persona must be a JSON object")
    for k in ("persona_id", "form", "description", "behavior", "facts"):
        if k not in raw:
            raise ValueError("persona missing key: %s" % k)
    for k in ("persona_id", "form", "description"):
        if not isinstance(raw[k], str) or not raw[k]:
            raise ValueError("persona %s must be a non-empty string" % k)
    if not isinstance(raw["behavior"], dict) or not isinstance(
            raw["behavior"].get("spells_unprompted"), bool):
        raise ValueError("behavior.spells_unprompted must be a bool")
    facts = raw["facts"]
    if not isinstance(facts, dict) or not facts:
        raise ValueError("persona facts must be a non-empty object")
    if NONE_KEY in facts:
        raise ValueError("'none' is reserved and cannot be a fact key")
    for fid, f in facts.items():
        if not isinstance(f, dict):
            raise ValueError("fact %s must be an object" % fid)
        for k in ("value", "label", "answer", "spoken"):
            if not isinstance(f.get(k), str):
                raise ValueError("fact %s: %s must be a string" % (fid, k))
        for k in ("label", "answer", "spoken"):
            if not f[k]:
                raise ValueError("fact %s: %s must be non-empty" % (fid, k))
        kws = f.get("keywords")
        if (not isinstance(kws, list) or not kws
                or not all(isinstance(x, str) and x for x in kws)):
            raise ValueError("fact %s: keywords must be a non-empty list of strings" % fid)
        if not isinstance(f.get("spellable"), bool):
            raise ValueError("fact %s: spellable must be a bool" % fid)
        if f["spellable"] and not (isinstance(f.get("spell"), str) and f["spell"]):
            raise ValueError("fact %s: spellable fact needs a 'spell' string" % fid)
        if not f["spellable"] and "spell" in f:
            raise ValueError("fact %s: 'spell' only allowed when spellable" % fid)
        if "slip" in f:
            _validate_slip(fid, f)
    return Persona(raw["persona_id"], raw["form"], raw["description"],
                   raw["behavior"], facts)


SLIP_KEYS = frozenset({"value", "answer", "spoken"})


def _validate_slip(fid: str, f: dict) -> None:
    """A slip is {value, answer, spoken}: non-empty strings, each different
    from the true fact's (a slip equal to the truth is no slip)."""
    slip = f["slip"]
    if not isinstance(slip, dict) or set(slip) != SLIP_KEYS:
        raise ValueError("fact %s: slip must be an object with exactly the "
                         "keys %s" % (fid, sorted(SLIP_KEYS)))
    for k in sorted(SLIP_KEYS):
        if not isinstance(slip[k], str) or not slip[k]:
            raise ValueError("fact %s: slip.%s must be a non-empty string"
                             % (fid, k))
        if slip[k] == f[k]:
            raise ValueError("fact %s: slip.%s equals the true fact's" % (fid, k))


def has_slips(persona: Persona) -> bool:
    return any("slip" in f for f in persona.facts.values())


# The persona used when --persona is not given, per form (--schema).
DEFAULT_PERSONA_FILES = {
    "w7": "w7_ana_nospell.json",
    "i90-v2": "i90v2_elena_nospell.json",
}


def load_default_persona(form: str = "w7") -> Persona:
    if form not in DEFAULT_PERSONA_FILES:
        raise ValueError("no default persona for form %r (have: %s)" % (
            form, sorted(DEFAULT_PERSONA_FILES)))
    return load_persona(PERSONA_DIR / DEFAULT_PERSONA_FILES[form])


# --------------------------------------------------------------------------
# Strict schema + validation
# --------------------------------------------------------------------------
def move_schema(facts: dict) -> dict:
    return {
        "type": "object",
        "properties": {
            "move": {"type": "string", "enum": list(MOVES)},
            "field_key": {"type": "string", "enum": list(facts) + [NONE_KEY]},
        },
        "required": ["move", "field_key"],
        "additionalProperties": False,
    }


def validate_decision(obj: Any, facts: dict) -> tuple[bool, str]:
    """Return (ok, reason). Rejects non-enum values, extra/missing keys, and a
    field-requiring move paired with 'none'."""
    if not isinstance(obj, dict):
        return False, "not an object"
    if set(obj) != {"move", "field_key"}:
        return False, "keys must be exactly move, field_key"
    move, key = obj["move"], obj["field_key"]
    if not isinstance(move, str) or move not in MOVES:
        return False, "move not in enum"
    if not isinstance(key, str) or (key != NONE_KEY and key not in facts):
        return False, "field_key not in enum"
    if move in FIELD_MOVES and key == NONE_KEY:
        return False, "move %s requires a field" % move
    return True, ""


# --------------------------------------------------------------------------
# Renderer
# --------------------------------------------------------------------------
@dataclass
class Rendered:
    text: str
    move: str
    field_key: str
    values_spoken: list = field(default_factory=list)
    slip: bool = False      # True: this `answer` spoke the fact's slip


_TEMPLATES = {
    "answer": ["{answer}", "Sure. {answer}", "Okay, {answer}", "Yes. {answer}"],
    "spell": ["It's spelled {spell}.", "Sure, that is {spell}.",
              "Okay. {spell}.", "Letter by letter: {spell}."],
    "confirm": ["Yes, that's right.", "Yes, that is correct.",
                "Correct, thank you.", "Yes, that's right, thanks."],
    "reject_and_correct": ["No, that's not right. {answer}",
                           "No, that is wrong. {answer}",
                           "Sorry, no. {answer}"],
    "repeat_request": ["Sorry, could you say that again?",
                       "Sorry, I didn't catch that. Can you repeat it?",
                       "Could you repeat that, please?"],
    "acknowledge": ["Okay.", "Okay, thank you.", "Alright.", "Got it, thanks."],
}
# Spelling a non-spellable fact degrades to the spoken value, so a bad
# (but schema-valid) decision still cannot produce an off-sheet string.
_SPOKEN_TEMPLATES = ["It is {spoken}.", "That is {spoken}."]
# Correcting a SPELLABLE fact (a name the read-back got wrong) spells it: the
# TTS voice says "Ana" and "Anna" alike, so only the letters carry the fix.
_SPELLED_CORRECTION = ["No, that's not right. It's spelled {spell}.",
                       "No, that is wrong. Letter by letter: {spell}.",
                       "Sorry, no. It is spelled {spell}."]


def render(move: str, field_key: str, persona: Persona,
           rng: random.Random, slips_spoken: Optional[set] = None) -> Rendered:
    """Render one move to spoken text.

    `slips_spoken` is the caller's set of field keys whose slip has already
    been SPOKEN (the caller adds a key once the turn is really injected). When
    it is given, the first `answer` for a field that carries a slip speaks the
    slip and returns Rendered.slip=True; every later answer, and every spell /
    reject_and_correct, speaks the TRUE value. None (the default) never slips.
    """
    if move not in MOVES:
        raise ValueError("unknown move: %r" % (move,))
    facts = persona.facts
    if move in FIELD_MOVES:
        if field_key not in facts:
            raise ValueError("move %s needs a fact key, got %r" % (move, field_key))
        f = facts[field_key]
        if (move == "answer" and "slip" in f and slips_spoken is not None
                and field_key not in slips_spoken):
            tpl = rng.choice(_TEMPLATES["answer"])
            return Rendered(tpl.format(answer=f["slip"]["answer"]), move,
                            field_key, [f["slip"]["answer"]], slip=True)
        if move == "spell":
            if f.get("spellable"):
                tpl = rng.choice(_TEMPLATES["spell"])
                return Rendered(tpl.format(spell=f["spell"]), move, field_key,
                                [f["spell"]])
            tpl = rng.choice(_SPOKEN_TEMPLATES)
            return Rendered(tpl.format(spoken=f["spoken"]), move, field_key,
                            [f["spoken"]])
        if move == "reject_and_correct" and f.get("spellable"):
            # Consistent with the non-spelling persona: spells_unprompted
            # governs the FIRST answer only. A wrong read-back is itself the
            # prompt to spell, and the TTS voice says "Ana" and "Anna" alike,
            # so only the letters can carry the correction.
            tpl = rng.choice(_SPELLED_CORRECTION)
            return Rendered(tpl.format(spell=f["spell"]), move, field_key,
                            [f["spell"]])
        tpl = rng.choice(_TEMPLATES[move])
        return Rendered(tpl.format(answer=f["answer"]), move, field_key,
                        [f["answer"]])
    tpl = rng.choice(_TEMPLATES[move])
    return Rendered(tpl, move, NONE_KEY, [])


# --------------------------------------------------------------------------
# Decision + shared text helpers
# --------------------------------------------------------------------------
@dataclass
class Decision:
    move: str
    field_key: str
    raw: Any = None
    valid: bool = True
    fallback_used: bool = False
    usage: dict = field(default_factory=lambda: {
        "input": 0, "output": 0, "cache_read": 0, "cache_creation": 0})
    latency_s: float = 0.0


def history_entry(model_text: str, decision: Decision) -> dict:
    """The record a caller appends to `history` after each turn."""
    return {"model_text": model_text, "move": decision.move,
            "field_key": decision.field_key}


_DIGIT_WORDS = {"zero": "0", "one": "1", "two": "2", "three": "3",
                "four": "4", "five": "5", "six": "6", "seven": "7",
                "eight": "8", "nine": "9"}


def _digit_word_runs(toks: list) -> list:
    """Runs of 2+ spoken digit words become digits ('nine seven four' ->
    '9','7','4', merged by _tokens); a lone 'one' stays a word."""
    out: list = []
    i = 0
    while i < len(toks):
        j = i
        while j < len(toks) and toks[j] in _DIGIT_WORDS:
            j += 1
        if j - i >= 2:
            out.extend(_DIGIT_WORDS[t] for t in toks[i:j])
            i = j
        else:
            out.append(toks[i])
            i += 1
    return out


def _tokens(text: str) -> list:
    """Lowercase alnum tokens; runs of 2+ single-char tokens (spelled letters
    or spoken digits) are merged into one token: 'A - N - A' -> 'ana',
    'nine seven four' -> '974'."""
    toks = _digit_word_runs(re.findall(r"[a-z0-9]+", (text or "").lower()))
    out: list = []
    run: list = []
    for t in toks:
        if len(t) == 1:
            run.append(t)
            continue
        if run:
            out.append("".join(run))
            run = []
        out.append(t)
    if run:
        out.append("".join(run))
    return out


def _contains_seq(hay: list, needle: list) -> bool:
    n = len(needle)
    if n == 0:
        return False
    return any(hay[i:i + n] == needle for i in range(len(hay) - n + 1))


def _kw_score(text_tokens: list, keyword: str) -> int:
    kt = _tokens(keyword)
    return len(keyword) if _contains_seq(text_tokens, kt) else 0


_SPELL_ASK = re.compile(
    r"\b(spell|spelling|letter by letter|letters)\b", re.I)
_SPELLED_RUN = re.compile(r"\b[A-Za-z](?:\s*[-,.]?\s+[A-Za-z]\b){2,}")
_READBACK = re.compile(
    r"(is that (correct|right|accurate)|is this (correct|right)|"
    r"did i (get|have|hear) (that|it|this)|do i have that|have i got that|"
    r"did i catch that|please confirm|can you confirm|could you confirm|"
    r"to confirm|let me confirm|just to confirm|\bconfirm\b|"
    r"is that what you said|am i right|correct\?|right\?)", re.I)


def _asks_to_spell(text: str) -> bool:
    return bool(_SPELL_ASK.search(text)) and not (
        _SPELLED_RUN.search(text) and _READBACK.search(text))


def last_answered(history: list, facts: dict) -> Optional[str]:
    """The field of the most recent field move in `history` (the field a
    bare read-back is most likely about), or None."""
    for h in reversed(history or []):
        if h.get("move") in FIELD_MOVES and h.get("field_key") in facts:
            return h["field_key"]
    return None


# A value this short, or one of these generic words, is too common to
# override on: "no" or "yes" turns up in read-backs about anything.
_MIN_REFEREE_CHARS = 3
_GENERIC_VALUES = frozenset({"yes", "no", "none", "not", "na", "nope",
                             "yeah"})


def refereeable(value) -> bool:
    """True when `value` is distinctive enough for the referee to act on."""
    joined = "".join(_tokens(str(value)))
    return len(joined) >= _MIN_REFEREE_CHARS and joined not in _GENERIC_VALUES


def _hits(text_tokens: list, cands: list, strict: bool) -> bool:
    """Any candidate value appears in the text as a whole-token run. strict
    skips the values too generic to act on; the non-strict form is the
    conservative 'is the OTHER value there at all' guard."""
    for c in cands:
        if c is None:
            continue
        ct = _tokens(str(c))
        if not ct or (strict and not refereeable(c)):
            continue
        if _contains_seq(text_tokens, ct):
            return True
    return False


# A sentence ends at . ? or ! followed by space or end, or at a "?" glued to
# the next word ("...zip code?The ZIP is"). Spelled letters ("L, U, C, Y.")
# stay inside one sentence.
_SENTENCE_END = re.compile(r"(?<=[.?!])\s+|(?<=\?)(?=\S)")
_WORD = re.compile(r"[A-Za-z0-9]+")
# Words that carry no value: "Can you confirm THAT IS right?" is one cue, and
# "Could you confirm that?" closes a read-back rather than opening one.
_CUE_FILLER = frozenset({"that", "this", "it", "is", "all", "everything",
                         "above", "for", "me", "please", "now"})


def _has_content(s: str) -> bool:
    """True when `s` holds a word that is not cue filler."""
    return any(w.lower() not in _CUE_FILLER for w in _WORD.findall(s))


def _cue_spans(sent: str) -> list:
    """The read-back cues in one sentence, as (start, end) spans; matches with
    no content between them are ONE cue ("did i get that" + "right?", "just
    to confirm" + ", is that correct", "can you confirm" + "that is" +
    "right?")."""
    spans: list = []
    for m in _READBACK.finditer(sent):
        if spans and not _has_content(sent[spans[-1][1]:m.start()]):
            spans[-1] = (spans[-1][0], m.end())
        else:
            spans.append((m.start(), m.end()))
    return spans


def readback_units(text: str) -> int:
    """How many read-backs `text` holds (0 = no read-back cue at all).

    Each cue is classified by where it sits in its sentence:
      - a TAG closes a read-back: content precedes it ("Your ZIP is
        97203, is that correct"), no content follows it ("Did I get that
        right?"), or it is the sentence's last cue and the sentence is a
        question ("Could you confirm that the ZIP is 97203?");
      - otherwise it is an OPENER ("To confirm, your ZIP is 97203."), which
        starts a read-back that runs on to the next tag, so "To confirm, X.
        And Y. Is that correct?" is ONE read-back. An opener that arrives while
        another is still open, and an opener that never closes, each count.

    The referee acts only on a window with exactly one read-back. A heard
    window can hold two ("...97203. Is that correct? ... The ZIP is 90210.
    Is that correct?"), and from text alone it is not decidable which value
    the user's answer is about, so two or more leave the call to the actor.
    Abstaining only loses an override; guessing the boundary wrong
    manufactures one. Residual: a second read-back phrased with a cue not
    in _READBACK ("does that look good?") is invisible to the count."""
    units, open_ = 0, False
    for sent in _SENTENCE_END.split(text or ""):
        spans = _cue_spans(sent)
        is_question = sent.rstrip().endswith("?")
        prev_end = 0
        for k, (a, b) in enumerate(spans):
            nxt = spans[k + 1][0] if k + 1 < len(spans) else len(sent)
            before = bool(_has_content(sent[prev_end:a]))
            after = bool(_has_content(sent[b:nxt]))
            last = k + 1 == len(spans)
            if before or not after or (last and is_question):
                units += 1
                open_ = False
            else:
                if open_:
                    units += 1
                open_ = True
            prev_end = b
    return units + (1 if open_ else 0)


def referee(decision: Decision, model_text: str, history: list,
            persona: Persona, slips_spoken: Optional[set] = None
            ) -> tuple[Decision, Optional[str]]:
    """Deterministic check on the actor's verdict about a read-back.

    The actor model judges read-backs, and it can judge them wrong both ways:
    rejecting a read-back that says the fact exactly (a 34-turn loop on a
    correct "C, O, R, A, Z, O, N") or confirming one that says the slip (a
    wrong middle name accepted). Only an EXACT token match overrides it:
      - reject_and_correct, and the read-back holds the true value and not the
        slip -> confirm ("reject_to_confirm");
      - confirm, and the read-back holds the spoken slip and not the true
        value -> reject_and_correct on that field ("confirm_to_reject").
    It acts only when `model_text` holds exactly ONE read-back
    (`readback_units`); two or more are ambiguous and left to the actor.
    Anything else -- no read-back, a paraphrase, a date said in words, both
    values present -- is left to the actor. Returns (decision, label), where
    label is None when nothing changed."""
    if decision.move not in ("confirm", "reject_and_correct"):
        return decision, None
    if readback_units(model_text) != 1:
        return decision, None
    facts = persona.facts
    fid = (decision.field_key if decision.move == "reject_and_correct"
           else last_answered(history, facts))
    if fid not in facts:
        return decision, None
    f = facts[fid]
    tt = _tokens(model_text)
    true_c = [f.get("spoken"), f.get("value"), f.get("spell")]
    slip_c: list = []
    if "slip" in f and slips_spoken is not None and fid in slips_spoken:
        slip_c = [f["slip"].get("spoken"), f["slip"].get("value")]
    if (decision.move == "reject_and_correct" and _hits(tt, true_c, True)
            and not _hits(tt, slip_c, False)):
        return (replace(decision, move="confirm", field_key=NONE_KEY),
                "reject_to_confirm")
    if (decision.move == "confirm" and _hits(tt, slip_c, True)
            and not _hits(tt, true_c, False)):
        return (replace(decision, move="reject_and_correct", field_key=fid),
                "confirm_to_reject")
    return decision, None


# --------------------------------------------------------------------------
# StubActor
# --------------------------------------------------------------------------
class StubActor:
    """Deterministic rule-based backend; needs no network. Stateless: the
    'current field' comes from `history`."""

    def __init__(self, persona: Persona):
        self.persona = persona

    def _best_keyword_field(self, text: str) -> Optional[str]:
        tt = _tokens(text)
        best, best_score = None, 0
        for fid, f in self.persona.facts.items():
            s = max([_kw_score(tt, k) for k in f["keywords"]] + [0])
            if s > best_score:
                best, best_score = fid, s
        return best

    def _last_answered(self, history: list) -> Optional[str]:
        return last_answered(history, self.persona.facts)

    def _value_in_text(self, fid: str, text: str) -> bool:
        f = self.persona.facts[fid]
        tt = _tokens(text)
        cands = [f["spoken"], f["value"]]
        if f.get("spell"):
            cands.append(f["spell"])
        return any(_contains_seq(tt, _tokens(c)) for c in cands if c)

    def _decide_sync(self, model_text: str, history: list) -> tuple[str, str]:
        text = model_text or ""
        kw = self._best_keyword_field(text)
        last = self._last_answered(history)
        if _asks_to_spell(text):
            cur = kw or last
            if cur:
                return "spell", cur
        if _READBACK.search(text):
            cur = kw or last
            if cur:
                if self._value_in_text(cur, text):
                    return "confirm", NONE_KEY
                return "reject_and_correct", cur
        if kw:
            return "answer", kw
        return "acknowledge", NONE_KEY

    async def decide(self, model_text: str, history: list) -> Decision:
        t0 = time.perf_counter()
        move, key = self._decide_sync(model_text, history)
        return Decision(move=move, field_key=key,
                        raw={"move": move, "field_key": key},
                        latency_s=time.perf_counter() - t0)


# --------------------------------------------------------------------------
# HaikuActor
# --------------------------------------------------------------------------
_MOVE_HELP = {
    "answer": "give the fact the interviewer just asked about (needs field_key)",
    "spell": "spell that fact letter by letter -- ONLY when asked to spell (needs field_key)",
    "confirm": "say yes to a read-back that matches the fact (field_key none)",
    "reject_and_correct": "say no and give the right answer when a read-back does not match the fact (needs field_key)",
    "repeat_request": "ask the interviewer to say that again (field_key none)",
    "acknowledge": "neutral okay for disclaimers and transitions (field_key none)",
}


def build_system_prompt(persona: Persona) -> str:
    lines = [
        "You play a simulated applicant in a voice interview. You do NOT write "
        "any words: you only choose ONE move and, where needed, WHICH fact it "
        "is about. A harness speaks the words from the fact sheet.",
        "",
        "Persona: " + persona.description,
        "",
        "Fact sheet (field_key | label | how the user says it | spellable):",
    ]
    for fid, f in persona.facts.items():
        lines.append("- %s | %s | %s | %s" % (
            fid, f["label"], f["spoken"], "yes" if f["spellable"] else "no"))
    lines += ["", "Moves:"]
    for m in MOVES:
        lines.append("- %s: %s" % (m, _MOVE_HELP[m]))
    lines += [
        "",
        "Rules:",
        "- Answer only what was asked; pick the single fact the interviewer is asking about.",
    ]
    if not persona.behavior.get("spells_unprompted", False):
        lines.append("- Never spell unless the interviewer asks you to spell "
                     "or reads a spelling back wrong.")
    if has_slips(persona):
        lines.append(
            "- The interviewer can mishear you, so a read-back may be wrong "
            "even on your first answer. Judge every read-back ONLY against "
            "the fact sheet above, never against anything said earlier.")
    lines += [
        "- Use confirm when a read-back says the same value as the fact, even if "
        "numbers are spoken as words or digit by digit, letters are spelled "
        "out, a date is said in words, or punctuation or ordering words differ.",
        "- Use reject_and_correct only when a value is actually different (a "
        "wrong letter, digit, name, place or date) or missing.",
        "- Use repeat_request when the text is cut off or unintelligible.",
        "- Use acknowledge for disclaimers, greetings and transitions.",
        "- Reply with JSON only: {\"move\": ..., \"field_key\": ...}; use field_key \"none\" for moves that need no field.",
    ]
    return "\n".join(lines)


def estimate_cost_usd(usage: dict) -> float:
    rate_in = HAIKU_55_USD_PER_MTOK["input"]
    rate_out = HAIKU_55_USD_PER_MTOK["output"]
    return (usage.get("input", 0) * rate_in
            + usage.get("cache_read", 0) * rate_in * _CACHE_READ_MULT
            + usage.get("cache_creation", 0) * rate_in * _CACHE_WRITE_MULT
            + usage.get("output", 0) * rate_out) / 1_000_000


def _usage_dict(u: Any) -> dict:
    def g(name: str) -> int:
        v = getattr(u, name, 0) if u is not None else 0
        return int(v) if isinstance(v, (int, float)) else 0
    return {"input": g("input_tokens"), "output": g("output_tokens"),
            "cache_read": g("cache_read_input_tokens"),
            "cache_creation": g("cache_creation_input_tokens")}


_SILENCE_MARKER = re.compile(
    r"<\s*no\s+speech\s*>|\{\s*pause\s*\}|\(\s*silence\s*\)", re.I)
_SILENCE_FILLER = re.compile(r"[\s.\u2026]+")


def is_silence(text) -> bool:
    """True when the heard text holds no words: None, empty or whitespace,
    "(silence)", only dots or ellipses, or only "<no speech>" / "{pause}"
    markers in any combination. Any real word or digit, however short or
    however many markers precede it, makes it NOT silence ("<no speech>{pause}
    You said A, N, N, A. Is that correct?" is a read-back)."""
    if text is None:
        return True
    if not isinstance(text, str):
        return False
    rest = _SILENCE_MARKER.sub(" ", text)
    return _SILENCE_FILLER.sub("", rest) == ""


def _nonempty(text) -> str:
    """The Claude API rejects empty / whitespace-only user content (400). A
    turn with no model speech (e.g. a silent tool turn) is '(silence)'."""
    return text if isinstance(text, str) and text.strip() else "(silence)"


class HaikuActor:
    """Claude Haiku 5.5 actor with strict JSON output, via the Claude API.

    Uses anthropic.Anthropic() with ANTHROPIC_API_KEY. A missing key raises at
    construction rather than letting every turn silently fall back to the stub.
    """

    def __init__(self, persona: Persona, client: Any = None,
                 max_tokens: int = 200):
        if client is None and not os.environ.get("ANTHROPIC_API_KEY"):
            raise RuntimeError("HaikuActor needs ANTHROPIC_API_KEY in the "
                               "environment")
        self.persona = persona
        self._client = client
        self.max_tokens = max_tokens
        self.stub = StubActor(persona)
        self.schema = move_schema(persona.facts)
        self.system_text = build_system_prompt(persona)

    def _get_client(self):
        if self._client is None:
            import anthropic  # lazy: keeps the module offline-importable
            self._client = anthropic.Anthropic()
        return self._client

    def build_request(self, model_text: str, history: list) -> dict:
        msgs: list = []
        for h in history or []:
            msgs.append({"role": "user",
                         "content": _nonempty(h["model_text"])})
            msgs.append({"role": "assistant", "content": json.dumps(
                {"move": h["move"], "field_key": h["field_key"]})})
        msgs.append({"role": "user", "content": _nonempty(model_text)})
        return {
            "model": HAIKU_MODEL,
            "max_tokens": self.max_tokens,
            "system": [{"type": "text", "text": self.system_text,
                        "cache_control": {"type": "ephemeral"}}],
            "messages": msgs,
            "output_config": {"format": {"type": "json_schema",
                                         "schema": self.schema},
                              "effort": "low"},
            "thinking": {"type": "disabled"},
        }

    async def _fallback(self, model_text: str, history: list, raw: Any,
                        usage: dict, t0: float) -> Decision:
        d = await self.stub.decide(model_text, history)
        d.raw = raw
        d.valid = False
        d.fallback_used = True
        d.usage = usage
        d.latency_s = time.perf_counter() - t0
        return d

    async def decide(self, model_text: str, history: list) -> Decision:
        t0 = time.perf_counter()
        usage = {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0}
        try:
            req = self.build_request(model_text, history)
            client = self._get_client()
            resp = await asyncio.to_thread(client.messages.create, **req)
            if asyncio.iscoroutine(resp):
                resp = await resp
            usage = _usage_dict(getattr(resp, "usage", None))
            if getattr(resp, "stop_reason", None) == "refusal":
                return await self._fallback(model_text, history,
                                            {"error": "refusal"}, usage, t0)
            text = next((b.text for b in resp.content
                         if getattr(b, "type", None) == "text"), None)
            if text is None:
                return await self._fallback(model_text, history,
                                            {"error": "no text block"}, usage, t0)
            try:
                obj = json.loads(text)
            except ValueError:
                return await self._fallback(model_text, history,
                                            {"error": "bad json", "text": text},
                                            usage, t0)
            ok, why = validate_decision(obj, self.persona.facts)
            if not ok:
                return await self._fallback(model_text, history,
                                            {"error": why, "obj": obj}, usage, t0)
            return Decision(move=obj["move"], field_key=obj["field_key"],
                            raw=obj, valid=True, fallback_used=False,
                            usage=usage, latency_s=time.perf_counter() - t0)
        except Exception as exc:  # noqa: BLE001 -- any backend failure falls back
            return await self._fallback(
                model_text, history,
                {"error": "%s: %s" % (type(exc).__name__, exc)}, usage, t0)



# --------------------------------------------------------------------------
# GeminiActor (free tier, $0)
# --------------------------------------------------------------------------
# A current lite text model on the AI Studio free tier (docs/standards/
# ai-models.md); it is not the model the speech-to-text step uses, so the two
# do not share a rate-limit bucket.
GEMINI_ACTOR_MODEL = "gemini-3.1-flash-lite"
FREE_KEY_ENV = "FREE_GEMINI_API_KEY"
# Waits (s) before each retry of a rate-limited (429 / 503) request; the
# length is the retry cap.
GEMINI_RETRY_DELAYS_S = (8.0, 20.0, 45.0)
_RETRYABLE = ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE")


# Extra rules appended to the shared system prompt for GeminiActor ONLY
# (HaikuActor's prompt is its recorded baseline and must not change). Each one
# closes a gap measured when replaying recorded Haiku runs
# (scripts/spikes/sim_actor_gemini_findings.md).
GEMINI_EXTRA_RULES = (
    "- If the interviewer's text is empty, \"(silence)\", \"...\" or only a "
    "\"<no speech>\" or \"{pause}\" marker with no words, nothing was said: "
    "use repeat_request.",
    "- If the interviewer is only inviting you to begin or waiting for you "
    "(\"take your time\", \"whenever you are ready\") and asks for no fact on "
    "the sheet, use acknowledge.",
    "- Check a read-back piece by piece against the fact sheet: every letter, "
    "digit and word must match. One wrong letter or digit makes the whole "
    "read-back wrong.",
    "- A read-back that says a field is blank, left out, not provided, not "
    "selected or the same as something else is right ONLY when the fact sheet "
    "says you have nothing for that field (for example \"I do not have ...\"). "
    "If the sheet gives a value for the field, that read-back is WRONG: use "
    "reject_and_correct.",
    "- When you reject a wrong read-back, the move is always "
    "reject_and_correct (the harness spells the correction when needed). "
    "Use spell only when the interviewer asks you to spell something.",
    "- When a read-back matches the fact sheet, use confirm even if you "
    "answered or corrected that same field a moment ago.",
)


def gemini_system_prompt(persona: Persona) -> str:
    return build_system_prompt(persona) + "\n" + "\n".join(GEMINI_EXTRA_RULES)


def free_gemini_key(env=None, strict_distinct: bool = True) -> str:
    """The AI Studio FREE-tier key, read ONLY from FREE_GEMINI_API_KEY.

    GEMINI_API_KEY is a billed project on the maintainer's machine and is never
    read as a source. Raises RuntimeError when the free key is missing, or (when
    strict_distinct) when it equals GEMINI_API_KEY / GOOGLE_API_KEY, since then
    which project it bills is unclear. The harness passes strict_distinct=False
    because its --free-only guard has already vetted the key and then aliased
    GEMINI_API_KEY to it on purpose."""
    env = os.environ if env is None else env
    free = (env.get(FREE_KEY_ENV) or "").strip()
    if not free:
        raise RuntimeError("GeminiActor needs %s (the unbilled project) in "
                           "the environment" % FREE_KEY_ENV)
    others = [(env.get("GOOGLE_API_KEY") or "").strip()]
    if strict_distinct:
        others.append((env.get("GEMINI_API_KEY") or "").strip())
    if free in others:
        raise RuntimeError("%s is the same key as GEMINI_API_KEY or "
                           "GOOGLE_API_KEY, so which project it bills is "
                           "unclear" % FREE_KEY_ENV)
    return free


def _gemini_usage(meta: Any) -> dict:
    def g(name: str) -> int:
        v = getattr(meta, name, 0) if meta is not None else 0
        return int(v) if isinstance(v, (int, float)) else 0
    return {"input": g("prompt_token_count"),
            "output": g("candidates_token_count") + g("thoughts_token_count"),
            "cache_read": g("cached_content_token_count"),
            "cache_creation": 0}


class GeminiActor:
    """Free-tier Gemini text actor: same contract as HaikuActor.

    Same system prompt (build_system_prompt), same decision schema
    (move_schema, checked by validate_decision), same history shape, same
    fallback to the stub on any invalid output or backend failure. Differences:
    a rate-limited request (429 / 503) is retried up to len(GEMINI_RETRY_DELAYS_S)
    times with a wait first, and the cost is always $0 (free tier).

    Uses the AI Studio client (vertexai=False) with FREE_GEMINI_API_KEY only;
    a missing key raises at construction. The key is never logged or stored
    outside the client.
    """

    cost_usd_per_call = 0.0

    def __init__(self, persona: Persona, client: Any = None,
                 model: str = GEMINI_ACTOR_MODEL, max_output_tokens: int = 200,
                 env=None, strict_distinct: bool = True, sleep=None,
                 retry_delays=GEMINI_RETRY_DELAYS_S, thinking_config=None):
        self._api_key = None
        if client is None:
            self._api_key = free_gemini_key(env, strict_distinct)
        self.persona = persona
        self._client = client
        self.model = model
        self.max_output_tokens = max_output_tokens
        self.thinking_config = thinking_config or {"thinking_level": "MINIMAL"}
        self.retry_delays = tuple(retry_delays)
        self._sleep = sleep
        self.stub = StubActor(persona)
        self.schema = move_schema(persona.facts)
        self.system_text = gemini_system_prompt(persona)

    @staticmethod
    def estimate_cost_usd(usage: dict) -> float:
        return 0.0

    def _get_client(self):
        if self._client is None:
            from google import genai  # lazy: keeps the module offline-importable
            self._client = genai.Client(api_key=self._api_key, vertexai=False)
        return self._client

    def build_request(self, model_text: str, history: list) -> dict:
        """Keyword arguments for client.models.generate_content, built from
        plain dicts (the SDK coerces them) so this stays SDK-free."""
        contents: list = []
        for h in history or []:
            contents.append({"role": "user",
                             "parts": [{"text": _nonempty(h["model_text"])}]})
            contents.append({"role": "model", "parts": [{"text": json.dumps(
                {"move": h["move"], "field_key": h["field_key"]})}]})
        contents.append({"role": "user",
                         "parts": [{"text": _nonempty(model_text)}]})
        return {
            "model": self.model,
            "contents": contents,
            "config": {
                "system_instruction": self.system_text,
                "response_mime_type": "application/json",
                "response_json_schema": self.schema,
                "temperature": 0,
                "max_output_tokens": self.max_output_tokens,
                "thinking_config": dict(self.thinking_config),
            },
        }

    async def _fallback(self, model_text: str, history: list, raw: Any,
                        usage: dict, t0: float) -> Decision:
        d = await self.stub.decide(model_text, history)
        d.raw = raw
        d.valid = False
        d.fallback_used = True
        d.usage = usage
        d.latency_s = time.perf_counter() - t0
        return d

    async def _generate(self, req: dict):
        client = self._get_client()
        for attempt in range(len(self.retry_delays) + 1):
            try:
                resp = await asyncio.to_thread(
                    client.models.generate_content, **req)
                if asyncio.iscoroutine(resp):
                    resp = await resp
                return resp
            except Exception as exc:  # noqa: BLE001
                retryable = any(t in str(exc) for t in _RETRYABLE)
                if not retryable or attempt == len(self.retry_delays):
                    raise
                delay = self.retry_delays[attempt]
                if self._sleep is not None:
                    self._sleep(delay)
                else:
                    await asyncio.sleep(delay)

    async def decide(self, model_text: str, history: list) -> Decision:
        t0 = time.perf_counter()
        usage = {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0}
        if is_silence(model_text):
            # Nothing was said: the answer is always "say that again", so no
            # request is made (GeminiActor only; HaikuActor still asks Haiku).
            return Decision(move="repeat_request", field_key=NONE_KEY,
                            raw={"rule": "silence"}, valid=True,
                            fallback_used=False, usage=usage,
                            latency_s=time.perf_counter() - t0)
        try:
            req = self.build_request(model_text, history)
            resp = await self._generate(req)
            usage = _gemini_usage(getattr(resp, "usage_metadata", None))
            text = getattr(resp, "text", None)
            if not isinstance(text, str) or not text.strip():
                return await self._fallback(model_text, history,
                                            {"error": "no text"}, usage, t0)
            try:
                obj = json.loads(text)
            except ValueError:
                return await self._fallback(model_text, history,
                                            {"error": "bad json", "text": text},
                                            usage, t0)
            ok, why = validate_decision(obj, self.persona.facts)
            if not ok:
                return await self._fallback(model_text, history,
                                            {"error": why, "obj": obj}, usage, t0)
            return Decision(move=obj["move"], field_key=obj["field_key"],
                            raw=obj, valid=True, fallback_used=False,
                            usage=usage, latency_s=time.perf_counter() - t0)
        except Exception as exc:  # noqa: BLE001 -- any backend failure falls back
            return await self._fallback(
                model_text, history,
                {"error": "%s: %s" % (type(exc).__name__, str(exc)[:200])},
                usage, t0)
