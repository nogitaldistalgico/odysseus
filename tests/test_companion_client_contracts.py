"""Contracts the companion client relies on that upstream tightened.

Note writes: browser clients must send a concurrency token (409 without one),
a bearer API token may omit it. Email drafts: a token may release a staged
draft only as the owner's interactive client (agent:privileged) with
email:send.
"""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import src.auth_helpers as auth_helpers
from routes.email import email_helpers
from tests.helpers.note_routes_client import notes_routes_harness


@pytest.fixture
def notes(monkeypatch, tmp_path):
    with notes_routes_harness(monkeypatch, tmp_path) as harness:
        yield harness


@pytest.fixture
def as_token(monkeypatch):
    """Every request arrives on a bearer token owned by alice."""
    def resolve(request):
        request.state.api_token = True
        request.state.api_token_owner = "alice"
        request.state.api_token_scopes = as_token_scopes
        return True

    as_token_scopes = ["chat"]
    monkeypatch.setattr(auth_helpers, "_is_api_token_request", resolve)
    return as_token_scopes


async def test_token_toggles_by_position_without_a_concurrency_token(notes, as_token):
    notes.seed("n1", "- [ ] a\n- [ ] b")
    r = await notes.call("POST", "/api/notes/n1/items/1/toggle")
    assert r.status_code == 200
    assert [i["done"] for i in r.json()["items"]] == [False, True]
    assert notes.content("n1") == "- [ ] a\n- [x] b"


async def test_token_saves_a_body_without_a_concurrency_token(notes, as_token):
    notes.seed("n1", "old")
    r = await notes.call("PUT", "/api/notes/n1", json={"title": "T", "content": "new"})
    assert r.status_code == 200
    assert notes.content("n1") == "new"


async def test_a_stale_concurrency_token_is_still_refused_for_a_token(notes, as_token):
    base = notes.seed("n1", "- [ ] a")
    assert (await notes.call("PUT", "/api/notes/n1", json={"content": "- [ ] a\n- [ ] b"})).status_code == 200
    r = await notes.call("POST", "/api/notes/n1/items/0/toggle", json={"base_updated_at": base})
    assert r.status_code == 409


async def test_browser_still_needs_a_concurrency_token(notes):
    notes.seed("n1", "- [ ] a")
    assert (await notes.call("POST", "/api/notes/n1/items/0/toggle")).status_code == 409
    assert (await notes.call("PUT", "/api/notes/n1", json={"content": "x"})).status_code == 409
    assert notes.content("n1") == "- [ ] a"


async def test_a_token_write_never_loses_what_it_replaces(notes, as_token):
    # Saves by one person inside a few minutes share a version. A write that
    # does not say what it replaces keeps its predecessor regardless.
    notes.seed("n1", "v1")
    for text in ("v2", "v3", "v4"):
        assert (await notes.call("PUT", "/api/notes/n1", json={"content": text})).status_code == 200
    versions = (await notes.call("GET", "/api/notes/n1/versions")).json()["versions"]
    kept = [(await notes.call("GET", f"/api/notes/n1/versions/{v['id']}")).json() for v in versions]
    assert all(any(text in str(k) for k in kept) for text in ("v1", "v2", "v3"))


async def test_a_token_without_the_chat_scope_reaches_no_notes(notes, as_token):
    notes.seed("n1", "secret")
    as_token[:] = ["email:read"]
    assert (await notes.call("GET", "/api/notes")).status_code == 403
    assert (await notes.call("GET", "/api/notes/n1")).status_code == 403


async def test_a_token_cannot_manage_note_sharing(notes, as_token):
    notes.seed("n1", "x")
    assert (await notes.call("GET", "/api/notes/n1/shares")).status_code == 403
    assert (await notes.call("DELETE", "/api/notes/n1/share/bob")).status_code == 403


@pytest.mark.parametrize("helper", [
    auth_helpers.require_user_api_aware,
    lambda request: auth_helpers.require_privilege_api_aware(request, "can_use_research"),
])
def test_api_aware_routes_require_the_chat_scope(helper):
    with pytest.raises(HTTPException) as exc:
        helper(_token("email:read"))
    assert exc.value.status_code == 403


@pytest.mark.parametrize(("scopes", "allowed"), [(("chat",), False), (("chat", "agent:privileged"), True)])
async def test_shell_tasks_need_the_interactive_client(monkeypatch, scopes, allowed):
    import routes.task.task_routes as task_routes

    monkeypatch.setattr(task_routes, "owner_has_admin_task_privileges", lambda user: True)

    class Reached(Exception):
        pass

    def no_db():
        raise Reached

    monkeypatch.setattr(task_routes, "SessionLocal", no_db)
    router = task_routes.setup_task_routes(task_scheduler=SimpleNamespace())
    create = next(r.endpoint for r in router.routes if r.path == "/api/tasks" and "POST" in r.methods)
    request = _token(*scopes)
    request.headers = {}
    body = task_routes.TaskCreate(name="x", task_type="action", action="run_script", prompt="id", schedule="daily", scheduled_time="08:00")
    with pytest.raises(Reached if allowed else HTTPException) as exc:
        await create(request, body)
    if not allowed:
        assert exc.value.status_code == 403


def _token(*scopes):
    return SimpleNamespace(state=SimpleNamespace(
        current_user="api", api_token=True, api_token_owner="alice", api_token_scopes=list(scopes),
    ))


def test_interactive_client_with_send_scope_may_release_a_draft():
    request = _token("chat", "agent:privileged", "email:send")
    assert email_helpers.require_email_approval(request) == "alice"


@pytest.mark.parametrize("scopes", [
    ("email:send",), ("chat", "email:read", "email:draft", "email:send"), ("chat", "agent:privileged"),
])
def test_other_tokens_may_not_release_a_draft(scopes):
    with pytest.raises(HTTPException) as exc:
        email_helpers.require_email_approval(_token(*scopes))
    assert exc.value.status_code == 403


def test_browser_session_may_release_a_draft():
    request = SimpleNamespace(state=SimpleNamespace(current_user="alice", api_token=False))
    assert email_helpers.require_email_approval(request) == "alice"
