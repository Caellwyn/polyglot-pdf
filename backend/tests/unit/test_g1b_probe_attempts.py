"""The whole-form probe's per-call timing and attempt cap.

latency_s covers every attempt plus the waits between them; attempt_s covers the
last attempt alone. Reading the first as a call time is what made free-tier
retries look like three-minute calls (bd polyglot-pdf-r3ham.18).
"""

import asyncio
import importlib
import sys
from types import SimpleNamespace

import pytest

_PROBE = "backend.scripts.probe_g1b_model_size_bakeoff"
_CORPUS = "backend.scripts.g1b_corpus"


@pytest.fixture
def probe(monkeypatch):
    """The probe, imported with a stub corpus. The real corpus module reads an
    untracked form kit at import, so importing it here would fail in CI. The
    probe is dropped from sys.modules afterwards: no other test may see it bound
    to the stub."""
    monkeypatch.setitem(sys.modules, _CORPUS, SimpleNamespace(
        build_corpus=lambda size: [], corpus_fingerprint=lambda: "stub"))
    monkeypatch.delitem(sys.modules, _PROBE, raising=False)
    # record sys.path so the probe's own insert is undone
    monkeypatch.setattr(sys, "path", list(sys.path))
    module = importlib.import_module(_PROBE)
    yield module
    sys.modules.pop(_PROBE, None)


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now


class _Client:
    """Fails `failures` times, then answers; every call takes `call_s`."""

    def __init__(self, clock, failures, call_s):
        self.calls = 0
        self._clock, self._failures, self._call_s = clock, failures, call_s
        self.aio = SimpleNamespace(models=self)

    async def generate_content(self, **_kw):
        self.calls += 1
        self._clock.now += self._call_s
        if self.calls <= self._failures:
            raise TimeoutError()
        return SimpleNamespace(
            text='{"conflicts": []}',
            usage_metadata=SimpleNamespace(
                prompt_token_count=100, candidates_token_count=6,
                thoughts_token_count=20, total_token_count=126))


@pytest.fixture
def clock(monkeypatch, probe):
    c = _Clock()

    async def _sleep(seconds):
        c.now += seconds

    monkeypatch.setattr(probe, "time", SimpleNamespace(time=c.time))
    monkeypatch.setattr(
        probe, "asyncio", SimpleNamespace(wait_for=asyncio.wait_for, sleep=_sleep))
    return c


def _call(probe, client):
    return asyncio.run(probe._run(client, "gemini-3.8-flash", []))


def test_attempt_s_excludes_failed_attempts_and_waits(probe, clock):
    client = _Client(clock, failures=2, call_s=10.0)
    r = _call(probe, client)
    assert client.calls == 3 and r["retries"] == 2 and r["error"] == ""
    assert r["attempt_s"] == pytest.approx(10.0)
    # 3 calls of 10 s, plus the 1.5 s and 3.0 s backoffs
    assert r["latency_s"] == pytest.approx(34.5)
    assert r["total_tok"] == 126


def test_one_try_makes_one_call_and_reports_the_failure(probe, clock, monkeypatch):
    monkeypatch.setattr(probe, "_MAX_TRIES", 1)
    client = _Client(clock, failures=1, call_s=10.0)
    r = _call(probe, client)
    assert client.calls == 1
    assert r["error"] == "TimeoutError"
    assert r["latency_s"] == pytest.approx(10.0)


def test_max_tries_flag_reaches_the_call_loop(probe, monkeypatch):
    monkeypatch.setattr(
        "sys.argv", ["probe", "--dry-run", "--max-tries", "1", "--sizes", "20",
                     "--models", "no-such-model"])
    with pytest.raises(SystemExit):
        asyncio.run(probe.main())
    assert probe._MAX_TRIES == 1


def test_max_tries_below_one_is_refused(probe, monkeypatch):
    monkeypatch.setattr("sys.argv", ["probe", "--dry-run", "--max-tries", "0"])
    with pytest.raises(SystemExit, match="max-tries"):
        asyncio.run(probe.main())
