"""Chat turns never fall back silently to another model endpoint (409 contract)."""

import inspect
import types

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import routes.chat_routes as chat_routes
from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint
from core.database import Base, ModelEndpoint
from routes.endpoint_route_guard import (
    ENDPOINT_AMBIGUOUS,
    ENDPOINT_DISABLED,
    ENDPOINT_UNKNOWN,
    check_selected_endpoint,
    check_unbound_route,
    guard_selected_route,
    selected_route_fields,
)

_PROXY = "http://192.168.1.20:8450/v1"
_CODEX = "https://chatgpt.com/backend-api/codex"


@pytest.fixture
def db_factory():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    db = factory()
    db.add_all([
        ModelEndpoint(id="ep-alice", name="Proxy", base_url=_PROXY, owner="alice", is_enabled=True, api_key="ka"),
        ModelEndpoint(id="ep-bob", name="Proxy", base_url=_PROXY, owner="bob", is_enabled=True, api_key="kb"),
        ModelEndpoint(id="ep-off", name="Old", base_url="http://192.168.1.20:9000/v1", owner="alice", is_enabled=False),
        ModelEndpoint(id="ep-shared-off", name="Shared", base_url="http://192.168.1.20:9100/v1", owner=None, is_enabled=False),
    ])
    db.commit()
    db.close()
    return factory


def _code(exc_info):
    assert exc_info.value.status_code == 409
    detail = exc_info.value.detail
    assert set(detail) == {"code", "message", "endpoint_id"}
    assert "tool" not in detail["message"].lower() and "auto" not in detail["message"].lower()
    return detail["code"], detail["endpoint_id"]


def test_own_enabled_endpoint_passes(db_factory):
    check_selected_endpoint("ep-alice", "alice", session_factory=db_factory)


def test_missing_id_and_aliases_pass(db_factory):
    check_selected_endpoint(None, "alice", session_factory=db_factory)
    check_selected_endpoint("  ", "alice", session_factory=db_factory)
    check_selected_endpoint("cleanv3", "alice", aliases={"cleanv3"}, session_factory=db_factory)


def test_unknown_id_is_rejected(db_factory):
    with pytest.raises(HTTPException) as exc:
        check_selected_endpoint("ep-gone", "alice", session_factory=db_factory)
    assert _code(exc) == (ENDPOINT_UNKNOWN, "ep-gone")


def test_foreign_endpoint_counts_as_unknown(db_factory):
    with pytest.raises(HTTPException) as exc:
        check_selected_endpoint("ep-bob", "alice", session_factory=db_factory)
    assert _code(exc) == (ENDPOINT_UNKNOWN, "ep-bob")


def test_disabled_endpoint_is_rejected(db_factory):
    for endpoint_id in ("ep-off", "ep-shared-off"):
        with pytest.raises(HTTPException) as exc:
            check_selected_endpoint(endpoint_id, "alice", session_factory=db_factory)
        assert _code(exc) == (ENDPOINT_DISABLED, endpoint_id)


def test_single_user_mode_sees_every_endpoint(db_factory):
    check_selected_endpoint("ep-bob", None, session_factory=db_factory)


def _sess(**kw):
    base = dict(endpoint_id=None, endpoint_url=_PROXY + "/chat/completions", headers={})
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_unbound_chat_with_twins_is_ambiguous(db_factory):
    with pytest.raises(HTTPException) as exc:
        check_unbound_route(_sess(), None, session_factory=db_factory)
    assert _code(exc) == (ENDPOINT_AMBIGUOUS, None)


def test_unbound_chat_with_one_visible_match_passes(db_factory):
    # With owners set, alice sees only her own proxy endpoint.
    check_unbound_route(_sess(), "alice", session_factory=db_factory)


def test_bound_chat_and_chat_with_headers_pass(db_factory):
    check_unbound_route(_sess(endpoint_id="ep-alice"), None, session_factory=db_factory)
    check_unbound_route(_sess(headers={"Authorization": "Bearer x"}), None, session_factory=db_factory)
    check_unbound_route(_sess(endpoint_url=""), None, session_factory=db_factory)


def test_subscription_chat_with_stale_headers_is_still_checked(db_factory):
    db = db_factory()
    db.add_all([
        ModelEndpoint(id="cg-a", name="ChatGPT A", base_url=_CODEX, owner="alice", is_enabled=True),
        ModelEndpoint(id="cg-b", name="ChatGPT B", base_url=_CODEX, owner="alice", is_enabled=True),
    ])
    db.commit()
    db.close()
    sess = _sess(endpoint_url=_CODEX, headers={"Authorization": "Bearer stale"})
    with pytest.raises(HTTPException) as exc:
        check_unbound_route(sess, "alice", session_factory=db_factory)
    assert _code(exc)[0] == ENDPOINT_AMBIGUOUS


def test_guard_checks_explicit_id_or_unbound_route(db_factory):
    # Explicit id: only the id counts, even if the chat is unbound with twins.
    guard_selected_route(_sess(), "ep-alice", None, session_factory=db_factory)
    with pytest.raises(HTTPException) as exc:
        guard_selected_route(_sess(endpoint_id="ep-alice"), "ep-off", "alice", session_factory=db_factory)
    assert _code(exc)[0] == ENDPOINT_DISABLED
    # No id: the unbound check decides.
    with pytest.raises(HTTPException) as exc:
        guard_selected_route(_sess(), None, None, session_factory=db_factory)
    assert _code(exc)[0] == ENDPOINT_AMBIGUOUS


def test_guard_lets_turn_through_when_lookup_fails():
    def broken_factory():
        raise RuntimeError("db down")

    guard_selected_route(_sess(), "ep-alice", "alice", session_factory=broken_factory)
    guard_selected_route(_sess(), None, "alice", session_factory=broken_factory)


def test_route_fields_fall_back_to_json_body():
    assert selected_route_fields({}, {"selected_endpoint_id": " ep-a ", "selected_model": "m"}) == {
        "selected_model": "m", "selected_endpoint_id": "ep-a", "selected_endpoint_url": "",
    }
    assert selected_route_fields({"selected_model": "form"}, {"selected_model": "json"})["selected_model"] == "form"
    assert selected_route_fields({}, None)["selected_endpoint_id"] == ""


class _JsonRouteRequest(_RouteRequest):
    def __init__(self, body):
        super().__init__("chat")
        self.headers = {"content-type": "application/json"}
        self._json = {**self._form, **body}

    async def json(self):
        return self._json


def _stream_with_db(monkeypatch, db_factory):
    endpoint = _chat_stream_endpoint(monkeypatch, "chat", {})
    monkeypatch.setattr(chat_routes, "SessionLocal", db_factory)
    reconciled = []
    monkeypatch.setattr(
        chat_routes, "_reconcile_selected_route_from_request",
        lambda request, sess, sid, fields, owner=None: reconciled.append(fields),
    )
    return endpoint, reconciled


@pytest.mark.asyncio
async def test_chat_stream_form_rejects_disabled_endpoint_before_streaming(monkeypatch, db_factory):
    endpoint, reconciled = _stream_with_db(monkeypatch, db_factory)
    request = _RouteRequest("chat")
    request._form["selected_endpoint_id"] = "ep-off"
    with pytest.raises(HTTPException) as exc:
        await endpoint(request)
    assert _code(exc) == (ENDPOINT_DISABLED, "ep-off")
    assert reconciled == []


@pytest.mark.asyncio
async def test_chat_stream_json_body_rejects_foreign_endpoint(monkeypatch, db_factory):
    endpoint, reconciled = _stream_with_db(monkeypatch, db_factory)
    with pytest.raises(HTTPException) as exc:
        await endpoint(_JsonRouteRequest({"selected_endpoint_id": "ep-bob", "selected_model": "selected-model"}))
    assert _code(exc) == (ENDPOINT_UNKNOWN, "ep-bob")
    assert reconciled == []


@pytest.mark.asyncio
async def test_chat_stream_json_route_reaches_reconciliation(monkeypatch, db_factory):
    endpoint, reconciled = _stream_with_db(monkeypatch, db_factory)
    request = _JsonRouteRequest({"selected_endpoint_id": "ep-alice", "selected_model": "selected-model"})
    try:
        response = await endpoint(request)
        async for _chunk in response.body_iterator:
            pass
    except HTTPException as exc:  # pragma: no cover - surfaced for debugging
        pytest.fail(f"unexpected {exc.status_code}: {exc.detail}")
    assert reconciled and reconciled[0]["selected_endpoint_id"] == "ep-alice"
    assert reconciled[0]["selected_model"] == "selected-model"


@pytest.mark.parametrize("handler", ["chat_endpoint", "chat_stream"])
def test_guard_runs_before_reconciliation_and_tool_approvals(handler):
    source = inspect.getsource(chat_routes.setup_chat_routes)
    body = source[source.index(f"async def {handler}("):]
    guard = body.index("guard_selected_route(")
    assert guard < body.index("_reconcile_selected_route_from_request(") < body.index("resolve_session_auth(")
    if handler == "chat_stream":
        assert guard < body.index("tool_approval_store.consume(")
