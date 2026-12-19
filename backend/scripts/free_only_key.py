"""--free-only key guard shared by the bake-off probes (no heavy imports, so it
is importable without the form kit the probes need at import time)."""

from __future__ import annotations

import os

# The SDK's "use Google Cloud" switches; either one routes an api_key client to
# the billed Vertex endpoint.
SDK_VERTEX_SWITCHES = ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_ENTERPRISE")


def free_only_key(env=None) -> str:
    """Return FREE_GEMINI_API_KEY after proving it is safe, or refuse the run.

    GEMINI_API_KEY on the maintainer's machine is the BILLED project, so a missing
    FREE key, or one equal to GEMINI_API_KEY / GOOGLE_API_KEY, refuses. On success
    the billed key variables and the SDK's use-Vertex switches are REMOVED from
    `env` (the caller passes the returned key to the client explicitly), so the
    function is idempotent: calling it again on the same env returns the same key.
    """
    env = os.environ if env is None else env
    free = (env.get("FREE_GEMINI_API_KEY") or "").strip()
    if not free:
        raise SystemExit("--free-only refused: FREE_GEMINI_API_KEY is not set.")
    if free in ((env.get("GEMINI_API_KEY") or "").strip(),
                (env.get("GOOGLE_API_KEY") or "").strip()):
        raise SystemExit("--free-only refused: FREE_GEMINI_API_KEY is the same key "
                         "as GEMINI_API_KEY or GOOGLE_API_KEY, so which project it "
                         "bills is unclear.")
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY") + SDK_VERTEX_SWITCHES:
        env.pop(name, None)
    return free
