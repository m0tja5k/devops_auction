"""Write responses must describe committed data, including commit failures."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


class ResponseProbe:
    def __init__(self, application, database_path):
        self.application = application
        self.database_path = database_path
        self.visible_at_response_start = []

    async def __call__(self, scope, receive, send):
        async def observe(message):
            if (
                scope["type"] == "http"
                and scope["method"] == "POST"
                and scope["path"] == "/api/v1/auctions"
                and message["type"] == "http.response.start"
                and message["status"] == 201
            ):
                with closing(sqlite3.connect(self.database_path)) as observer:
                    count = observer.execute(
                        "SELECT COUNT(*) FROM auctions"
                    ).fetchone()[0]
                self.visible_at_response_start.append(count)
            await send(message)

        await self.application(scope, receive, observe)


@pytest.fixture
def observed_client(tmp_path, monkeypatch):
    monkeypatch.setenv("COOKIE_SECURE", "false")
    monkeypatch.setenv("SESSION_TTL_HOURS", "8")
    database_path = tmp_path / "transactions.db"
    probe = ResponseProbe(create_app(str(database_path)), database_path)
    credentials = {"username": "operator", "password": "student123"}
    with TestClient(probe, raise_server_exceptions=False) as client:
        assert client.post("/api/v1/auth/register", json=credentials).status_code == 201
        assert client.post("/api/v1/auth/login", json=credentials).status_code == 200
        yield client, probe, database_path


def auction_payload():
    start = datetime.now(UTC)
    return {
        "title": "Commit checkpoint",
        "starts_at": start.isoformat(),
        "ends_at": (start + timedelta(hours=1)).isoformat(),
        "commission_bps": 500,
    }


def test_write_is_committed_before_success_headers(observed_client):
    client, probe, _ = observed_client
    response = client.post("/api/v1/auctions", json=auction_payload())
    assert response.status_code == 201
    assert probe.visible_at_response_start == [1]
    assert client.get(f"/api/v1/auctions/{response.json()['id']}").status_code == 200


def test_failed_commit_returns_unavailable_without_success_headers(observed_client):
    client, probe, database_path = observed_client
    with closing(sqlite3.connect(database_path)) as setup:
        setup.executescript(
            "CREATE TABLE commit_checks (parent_id INTEGER REFERENCES auctions(id) "
            "DEFERRABLE INITIALLY DEFERRED);"
            "CREATE TRIGGER fail_auction_commit AFTER INSERT ON auctions "
            "BEGIN INSERT INTO commit_checks VALUES (NEW.id + 1); END;"
        )
    response = client.post("/api/v1/auctions", json=auction_payload())
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "DATABASE_UNAVAILABLE"
    assert probe.visible_at_response_start == []
    with closing(sqlite3.connect(database_path)) as observer:
        assert observer.execute("SELECT COUNT(*) FROM auctions").fetchone()[0] == 0
        assert observer.execute("SELECT COUNT(*) FROM commit_checks").fetchone()[0] == 0
