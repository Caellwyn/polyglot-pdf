"""Which provider runs a session's Live voice model (bd polyglot-pdf-7wxkb).

Two providers exist, for the Live model ONLY:

- VERTEX (the default and the only one a client's data may reach): whatever
  Settings.VERTEXAI / MODEL_NATIVE resolve to, i.e. gemini-3.8-live.
- LIVE 1 (demo only): gemini-live-1 on AI Studio, which Vertex does not have.
  AI Studio's free tier lets Google read and train on what it is sent, so a
  session may use it only when EVERY one of these holds:
    1. the deploy channel opted in (LIVE_1_DEMO_ENABLED);
    2. the dedicated key is present (LIVE_1_API_KEY);
    3. the verified token names a firm, and that firm's record says "mock";
    4. Live 1 has not just failed (see report_live_1_failure).

Anything else -- no firm, an unknown firm, a failed lookup -- is Vertex. The
text models and the editor never consult this module: they follow
Settings.VERTEXAI, whose deployed-service guard is unchanged.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

import structlog

from backend.config import MODEL_LIVE_1, Settings, get_settings

_log = structlog.get_logger(module="live_provider")


@dataclass(frozen=True)
class LiveProvider:
    """What the Live adapter is built from. Holds no key, so it is safe to log."""

    name: str
    model: str
    vertexai: bool

    @property
    def is_live_1(self) -> bool:
        return self.name == LIVE_1


DEFAULT = "default"
LIVE_1 = "live-1"


def default_provider(settings: Settings) -> LiveProvider:
    return LiveProvider(DEFAULT, settings.MODEL_NATIVE, settings.VERTEXAI)


# Live 1's health in THIS process: the time before which no session tries it.
# It is about the provider, never about a session or a user. Each instance
# learns on its own, so a failure can cost one extra reconnect per instance.
_live_1_paused_until = 0.0


def report_live_1_failure(reason: str) -> None:
    """Send new sessions to Vertex for LIVE_1_COOLDOWN_SEC, then try again."""
    global _live_1_paused_until
    cooldown = get_settings().LIVE_1_COOLDOWN_SEC
    _live_1_paused_until = time.monotonic() + cooldown
    _log.warning("live_1_paused", reason=reason, cooldown_sec=cooldown)


def choose_live_provider(settings: Settings, firm_id: str | None) -> LiveProvider:
    """The provider for one connection. `firm_id` must come from the VERIFIED
    token, never the handshake. Blocking (one Firestore read for a demo
    channel): call it off the event loop. Never raises."""
    fallback = default_provider(settings)
    if not settings.LIVE_1_DEMO_ENABLED:
        return fallback
    if not settings.LIVE_1_API_KEY:
        _log.warning("live_1_enabled_without_key")
        return fallback
    if time.monotonic() < _live_1_paused_until or not firm_id:
        return fallback
    try:
        from backend.services.firms import FIRM_KIND_MOCK, firm_kind

        # Exactly "mock", never "not live": a new kind must not inherit this.
        if firm_kind(firm_id) != FIRM_KIND_MOCK:
            return fallback
    except Exception as exc:  # firm_kind fails closed itself; this is the net
        _log.warning("live_provider_lookup_failed", error_type=type(exc).__name__)
        return fallback
    return LiveProvider(LIVE_1, MODEL_LIVE_1, vertexai=False)
