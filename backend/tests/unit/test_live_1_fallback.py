"""Live 1 -> Vertex fallback (bd polyglot-pdf-vswq2).

The recovery itself is the client's ordinary reconnect, which carries every
answer. What these pin is that EVERY way a Live 1 session can end badly reaches
the client, that Live 1 is paused BEFORE the client is told (or the reconnect
would pick it again), and that an ending nobody should react to stays silent.
"""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

import backend.adapters.live_ai_gemini as lag
import backend.routes.websocket_routes as wsr
import backend.services.live_provider as lp
from backend.adapters.live_ai_gemini import LiveAIGemini
from backend.config import MODEL_LIVE_1
from backend.dependencies import get_live_1_ai, get_live_ai
from backend.tests.unit.test_live_provider import _settings, _store
from backend.tests.unit.test_ws_first_frame_credential import _HANDSHAKE, _ws


@pytest.fixture(autouse=True)
def _healthy_live_1(monkeypatch):
    monkeypatch.setattr(lp, "_live_1_paused_until", 0.0)
    monkeypatch.setattr(lag, "_FAILOVER_CONNECT_TIMEOUT_S", 0.3)
    monkeypatch.setattr(lag, "_FAILOVER_MIN_HEALTHY_S", 0.2)
    monkeypatch.setattr(lag, "_FAILOVER_IDLE_GRACE_S", 0.1)


def _run_session(ending, supervised=True, during=None):
    """Drive one adapter whose session loop is `ending(adapter)`. Returns what
    the provider choice and the client were told, in order."""
    told = []

    async def _main():
        adapter = LiveAIGemini(
            api_key="k", model=MODEL_LIVE_1,
            on_provider_failure=(lambda r: told.append(("pause", r))) if supervised else None)

        async def _dropped():
            told.append(("client", None))

        adapter._run_session_loop = lambda: ending(adapter)
        adapter.set_callbacks(on_form_update=None, on_session_dropped=_dropped)
        if during is not None:
            await during(adapter)
        await asyncio.sleep(0.8)
        leftover = adapter._bg_task
        if leftover is not None and not leftover.done():
            leftover.cancel()

    asyncio.run(_main())
    return told


async def _connect_fails(_adapter):
    return


async def _connect_hangs(_adapter):
    await asyncio.sleep(30)


def _closes(code, after):
    async def _ending(adapter):
        adapter._session_ready = True
        await asyncio.sleep(after)
        adapter._spontaneous_drop_code = code
    return _ending


@pytest.mark.parametrize("ending,reason", [
    (_connect_fails, "connect_failed"),
    (_connect_hangs, "connect_timeout"),
    (_closes(1007, 0.4), "closed_1007"),
    (_closes(None, 0.4), "closed_None"),
    # Too soon to be routine, whatever the code.
    (_closes(1000, 0.1), "closed_1000"),
    (_closes(1008, 0.1), "closed_1008"),
], ids=["refused", "hangs", "1007", "ended-without-a-code", "early-1000", "early-1008"])
def test_a_failure_pauses_live_1_first_and_then_tells_the_client(ending, reason):
    assert _run_session(ending) == [("pause", reason), ("client", None)]


@pytest.mark.parametrize("code", [1000, 1008])
def test_a_routine_close_reconnects_without_leaving_live_1(code):
    assert _run_session(_closes(code, 0.4)) == [("client", None)]


def test_an_adapter_without_failover_behaves_as_before():
    assert _run_session(_connect_fails, supervised=False) == []


def test_a_session_the_app_ended_is_not_a_failure():
    async def _finalize(adapter):
        await asyncio.sleep(0.1)
        await adapter.finalize()

    assert _run_session(_closes(1000, 5), during=_finalize) == []


def test_a_walk_away_closed_by_the_app_first_does_not_reconnect():
    """1008 idle close, then the route's own idle timeout inside the grace."""
    async def _idle_timeout(adapter):
        await asyncio.sleep(0.45)
        await adapter.finalize()

    assert _run_session(_closes(1008, 0.4), during=_idle_timeout) == []


@pytest.mark.parametrize("flag", ["_go_away_seen", "_close_after_flush", "_intentional_shutdown"])
def test_an_ending_the_client_already_handles_is_left_alone(flag):
    async def _ending(adapter):
        adapter._session_ready = True
        setattr(adapter, flag, True)
        await asyncio.sleep(0.1)
        adapter._spontaneous_drop_code = 1011

    assert _run_session(_ending) == []


def test_a_replaced_session_is_not_reported():
    async def _restart(adapter):
        await asyncio.sleep(0.1)
        adapter._bg_task = asyncio.create_task(asyncio.sleep(5))

    assert _run_session(_closes(1011, 0.2), during=_restart) == []


def test_a_real_1011_through_the_receive_loop_pauses_before_it_notifies(monkeypatch):
    """The receive loop's own drop path, driven through the real loop."""
    from google.genai import errors as genai_errors

    class _Session:
        async def receive(self):
            await asyncio.sleep(0.05)
            raise genai_errors.APIError(1011, {"error": {"message": "x"}})
            yield  # pragma: no cover -- makes this an async generator

        def __getattr__(self, _name):
            return AsyncMock()

    class _Connect:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, *_exc):
            return False

    told = []

    async def _main():
        adapter = LiveAIGemini(api_key="k", model=MODEL_LIVE_1,
                               on_provider_failure=lambda r: told.append(("pause", r)))
        adapter._client = MagicMock()
        adapter._client.aio.live.connect = lambda **_kw: _Connect()

        async def _dropped():
            told.append(("client", None))

        adapter.set_callbacks(on_form_update=None, on_session_dropped=_dropped)
        await asyncio.sleep(2)

    asyncio.run(_main())
    assert told == [("pause", "closed_1011"), ("client", None)]


def test_only_the_live_1_adapter_is_supervised():
    assert get_live_1_ai(_settings())._on_provider_failure is lp.report_live_1_failure
    assert get_live_ai(_settings())._on_provider_failure is None


# --- cooldown ----------------------------------------------------------------


def test_a_failure_sends_new_sessions_to_vertex_until_the_cooldown_ends(monkeypatch):
    _store(monkeypatch, {"demo": {"kind": "mock"}})
    now = [1000.0]
    monkeypatch.setattr(lp, "time", MagicMock(monotonic=lambda: now[0]))
    monkeypatch.setattr(lp, "get_settings", lambda: _settings(LIVE_1_COOLDOWN_SEC=600))

    assert lp.choose_live_provider(_settings(), "demo").is_live_1
    lp.report_live_1_failure("closed_1011")
    assert not lp.choose_live_provider(_settings(), "demo").is_live_1
    now[0] += 599
    assert not lp.choose_live_provider(_settings(), "demo").is_live_1
    now[0] += 2
    assert lp.choose_live_provider(_settings(), "demo").is_live_1


# --- the two connections a user actually makes -------------------------------


def test_a_failed_live_1_session_continues_on_vertex_with_its_answers(monkeypatch):
    """Connect on Live 1, lose it, reconnect as the client does. The second
    session must run on the default adapter and be given every answer."""
    _store(monkeypatch, {"firm-a": {"kind": "mock"}})
    handled = AsyncMock()
    monkeypatch.setattr(wsr, "_handle_fill_session", handled)
    monkeypatch.setattr(wsr, "verify_token", lambda tok, **_kw: {
        "uid": "u1", "firm_id": "firm-a", "firm_role": "employee"})
    monkeypatch.setattr(wsr, "settings", _settings())
    monkeypatch.setattr(wsr, "get_live_1_ai", lambda _s: "LIVE-1")
    answers = {"name": {"value": "Ada Example", "confirmed": True}}

    def _open(**extra):
        ws = _ws(json.dumps(dict(_HANDSHAKE, token="t", **extra)))
        service = MagicMock()
        asyncio.run(wsr.fill_form_from_schema(ws, token=None, service=service))
        ready = next(c.args[0] for c in ws.send_json.await_args_list
                     if c.args[0].get("type") == "session_ready")
        return service, ready

    service, ready = _open()
    service.use_live_ai.assert_called_once_with("LIVE-1")
    assert ready["demo_data_notice"] is True

    lp.report_live_1_failure("closed_1011")

    service, ready = _open(current_values=answers, resume=True)
    service.use_live_ai.assert_not_called()
    assert ready["demo_data_notice"] is False
    assert handled.await_count == 2
    assert answers in list(handled.await_args.args) + list(handled.await_args.kwargs.values())
