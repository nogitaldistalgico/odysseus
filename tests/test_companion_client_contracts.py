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
        return True

    monkeypatch.setattr(auth_helpers, "_is_api_token_request", resolve)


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
