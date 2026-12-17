"""Who may use gemini-live-1 on AI Studio (bd polyglot-pdf-7wxkb).

AI Studio's free tier lets Google train on what it is sent, so the property
under test is one-sided: every input that is not EXACTLY (channel opted in,
key present, verified firm whose record says "mock") must give Vertex.

Firestore is faked at get_db, one layer below firm_kind, so firm_kind's own
fail-closed branches are exercised rather than stubbed away.
"""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

import backend.routes.websocket_routes as wsr
from backend.config import MODEL_LIVE_1, MODEL_NATIVE_STANDARD_VERTEX, Settings
from backend.services.live_provider import choose_live_provider
from backend.tests.unit.test_ws_first_frame_credential import _HANDSHAKE, _ws


def _settings(**overrides):
    base = dict(VERTEXAI=True, MODEL_NATIVE="", LIVE_1_DEMO_ENABLED=True,
                LIVE_1_API_KEY="test-key")
    base.update(overrides)
    return Settings(**base)


def _store(monkeypatch, docs=None, error=None):
    """Fake the firms collection: {firm_id: doc}. A missing id does not exist."""
    monkeypatch.setenv("FIRMS_FIRESTORE_ENABLED", "true")
    reads = []

    def _document(firm_id):
        reads.append(firm_id)
        if error is not None:
            raise error
        doc = (docs or {}).get(firm_id)
        snap = MagicMock(exists=doc is not None)
        snap.to_dict.return_value = doc
        ref = MagicMock()
        ref.get.return_value = snap
        return ref

    db = MagicMock()
    db.collection.return_value.document.side_effect = _document
    monkeypatch.setattr("backend.services.auth.get_db", lambda: db)
    return reads


def _assert_vertex(provider):
    assert provider.vertexai is True
    assert provider.model == MODEL_NATIVE_STANDARD_VERTEX
    assert not provider.is_live_1


def test_a_demo_firm_on_an_opted_in_channel_gets_live_1(monkeypatch):
    _store(monkeypatch, {"demo": {"kind": "mock"}})
    provider = choose_live_provider(_settings(), "demo")
    assert provider.is_live_1
    assert provider.model == MODEL_LIVE_1
    assert provider.vertexai is False


@pytest.mark.parametrize("doc", [
    {"kind": "live"}, {}, {"kind": None}, {"kind": "MOCK"}, {"kind": "mock "},
    {"kind": "trial"}, None,
], ids=["live", "no-kind", "null", "upper", "padded", "new-kind", "no-such-firm"])
def test_any_firm_not_marked_mock_gets_vertex(monkeypatch, doc):
    _store(monkeypatch, {} if doc is None else {"firm": doc})
    _assert_vertex(choose_live_provider(_settings(), "firm"))


@pytest.mark.parametrize("firm_id", [None, ""])
def test_a_session_with_no_firm_gets_vertex(monkeypatch, firm_id):
    _store(monkeypatch, {"": {"kind": "mock"}, None: {"kind": "mock"}})
    _assert_vertex(choose_live_provider(_settings(), firm_id))


def test_a_failed_lookup_gets_vertex(monkeypatch):
    _store(monkeypatch, error=RuntimeError("firestore down"))
    _assert_vertex(choose_live_provider(_settings(), "demo"))


def test_a_lookup_that_raises_past_firm_kind_gets_vertex(monkeypatch):
    monkeypatch.setattr("backend.services.firms.firm_kind",
                        MagicMock(side_effect=RuntimeError("boom")))
    _assert_vertex(choose_live_provider(_settings(), "demo"))


def test_the_firm_store_being_off_gets_vertex(monkeypatch):
    _store(monkeypatch, {"demo": {"kind": "mock"}})
    monkeypatch.setenv("FIRMS_FIRESTORE_ENABLED", "false")
    _assert_vertex(choose_live_provider(_settings(), "demo"))


@pytest.mark.parametrize("off", [
    {"LIVE_1_DEMO_ENABLED": False}, {"LIVE_1_API_KEY": None}, {"LIVE_1_API_KEY": ""},
], ids=["switched-off", "no-key", "empty-key"])
def test_a_channel_that_has_not_opted_in_never_even_looks_up_the_firm(monkeypatch, off):
    reads = _store(monkeypatch, {"demo": {"kind": "mock"}})
    _assert_vertex(choose_live_provider(_settings(**off), "demo"))
    assert reads == []


@pytest.mark.parametrize("stored, read", [
    ("abc123", "abc123"), ("abc123\n", "abc123"), ("  abc123\r\n", "abc123"),
    ("", None), (" \n", None), (None, None),
], ids=["plain", "trailing-newline", "padded-crlf", "empty", "blank", "unset"])
def test_a_key_stored_with_stray_whitespace_is_read_clean(monkeypatch, stored, read):
    from backend.config import _env_secret

    if stored is None:
        monkeypatch.delenv("LIVE_1_TEST_SECRET", raising=False)
    else:
        monkeypatch.setenv("LIVE_1_TEST_SECRET", stored)
    assert _env_secret("LIVE_1_TEST_SECRET") == read


def test_the_live_1_key_is_read_through_the_whitespace_guard():
    import inspect

    import backend.config as config

    assert 'LIVE_1_API_KEY: str | None = _env_secret("LIVE_1_API_KEY")' in inspect.getsource(config.Settings)


def test_the_switch_is_off_unless_the_environment_sets_it(monkeypatch):
    # The class default was read at import, so check the field's own default
    # in a process whose environment does not set it.
    import os

    if "LIVE_1_DEMO_ENABLED" in os.environ:
        pytest.skip("this environment sets the switch")
    assert Settings().LIVE_1_DEMO_ENABLED is False


def test_opting_in_does_not_loosen_the_deployed_guard(monkeypatch):
    """The text models and the editor follow VERTEXAI, which a deployed
    service still refuses to turn off even with Live 1 enabled."""
    monkeypatch.setenv("K_SERVICE", "polyglot-backend")
    with pytest.raises(ValidationError, match="not permitted on a deployed service"):
        _settings(VERTEXAI=False)
    settings = _settings()
    assert settings.VERTEXAI is True
    assert settings.MODEL_NATIVE == MODEL_NATIVE_STANDARD_VERTEX


# --- the route ---------------------------------------------------------------


def _connect(monkeypatch, docs, handshake_extra=None, live_1_ai=None):
    _store(monkeypatch, docs)
    monkeypatch.setattr(wsr, "_handle_fill_session", AsyncMock())
    monkeypatch.setattr(wsr, "verify_token", lambda tok, **_kw: {
        "uid": "u1", "firm_id": "firm-a", "firm_role": "employee"})
    monkeypatch.setattr(wsr, "settings", _settings())
    monkeypatch.setattr(wsr, "get_live_1_ai",
                        live_1_ai or (lambda _settings: "LIVE-1-ADAPTER"))
    frame = dict(_HANDSHAKE, token="t", **(handshake_extra or {}))
    ws, service = _ws(json.dumps(frame)), MagicMock()
    asyncio.run(wsr.fill_form_from_schema(ws, token=None, service=service))
    wsr._handle_fill_session.assert_awaited()
    ready = [c.args[0] for c in ws.send_json.await_args_list
             if c.args[0].get("type") == "session_ready"]
    assert len(ready) == 1
    return service, ready[0]


def test_a_demo_session_runs_on_live_1_and_shows_the_notice(monkeypatch):
    service, ready = _connect(monkeypatch, {"firm-a": {"kind": "mock"}})
    service.use_live_ai.assert_called_once_with("LIVE-1-ADAPTER")
    assert ready["demo_data_notice"] is True


def test_a_live_firms_session_keeps_vertex_and_shows_no_notice(monkeypatch):
    service, ready = _connect(monkeypatch, {"firm-a": {"kind": "live"}})
    service.use_live_ai.assert_not_called()
    assert ready["demo_data_notice"] is False


def test_the_handshake_cannot_name_its_own_firm(monkeypatch):
    service, ready = _connect(
        monkeypatch, {"firm-a": {"kind": "live"}, "demo": {"kind": "mock"}},
        handshake_extra={"firm_id": "demo"})
    service.use_live_ai.assert_not_called()
    assert ready["demo_data_notice"] is False


def test_a_live_1_client_that_cannot_be_built_leaves_the_session_on_vertex(monkeypatch):
    service, ready = _connect(
        monkeypatch, {"firm-a": {"kind": "mock"}},
        live_1_ai=MagicMock(side_effect=RuntimeError("bad key")))
    service.use_live_ai.assert_not_called()
    assert ready["demo_data_notice"] is False


def test_the_adapter_cannot_be_swapped_once_the_session_has_started():
    from backend.services.form_filling_service import FormFillingService

    service = FormFillingService.__new__(FormFillingService)
    service._audio_handler, service._live_ai = object(), "old"
    with pytest.raises(RuntimeError):
        service.use_live_ai("new")
    assert service._live_ai == "old"


def test_only_the_provider_rule_and_its_factory_name_the_live_1_key():
    """The key must not become reachable by the text models or the editor."""
    import pathlib

    backend = pathlib.Path(wsr.__file__).resolve().parents[1]
    users = sorted(
        p.relative_to(backend).as_posix() for p in backend.rglob("*.py")
        if not {"tests", ".venv"} & set(p.relative_to(backend).parts)
        and "LIVE_1_API_KEY" in p.read_text(encoding="utf-8"))
    assert users == ["config.py", "dependencies.py", "services/live_provider.py"]
