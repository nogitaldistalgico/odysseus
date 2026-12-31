"""``POST /api/session/{id}/message`` names the message it stored."""

import asyncio

import pytest

from tests.helpers.database import isolated_session_database


@pytest.fixture
def post(tmp_path, monkeypatch):
    import routes.history.history_routes as history

    monkeypatch.setattr(history, "_verify_session_owner", lambda *a, **k: None)
    monkeypatch.setattr(history, "effective_user", lambda request: "alice")
    monkeypatch.setattr(history, "reserve_message_upload_references", lambda *a, **k: None)
    with isolated_session_database(tmp_path) as (manager, database):
        manager.create_session(
            session_id="sid", name="t", endpoint_url="x", model="m", rag=False, owner="alice"
        )
        route = next(
            r for r in history.setup_history_routes(manager).routes
            if r.path == "/api/session/{session_id}/message"
        )

        def call(body):
            class Request:
                async def json(self):
                    return body

            return asyncio.run(route.endpoint(Request(), "sid"))

        yield call, database


def test_id_is_the_database_id_and_cannot_be_forged(post):
    call, database = post

    answer = call({"role": "user", "content": "hi", "metadata": {"_db_id": "forged"}})

    db = database.SessionLocal()
    try:
        [row] = db.query(database.ChatMessage).filter_by(session_id="sid").all()
        assert answer == {"status": "ok", "id": row.id}
        assert row.id != "forged"
    finally:
        db.close()


def test_no_id_when_the_session_is_gone(post):
    call, database = post
    db = database.SessionLocal()
    try:
        db.query(database.Session).filter_by(id="sid").delete()
        db.commit()
    finally:
        db.close()

    answer = call({"role": "user", "content": "hi", "metadata": {"_db_id": "forged"}})

    assert answer == {"status": "ok"}
