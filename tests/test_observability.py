import json
import logging
import secrets
from io import StringIO
from pathlib import Path

import pytest
from prometheus_client.parser import text_string_to_metric_families

from app import services
from app.observability import JsonFormatter


@pytest.fixture
def event_log():
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("auction")
    logger.addHandler(handler)
    try:
        yield stream
    finally:
        logger.removeHandler(handler)
        handler.close()


def samples(response):
    assert response.status_code == 200
    return [
        sample
        for family in text_string_to_metric_families(response.text)
        for sample in family.samples
    ]


def value(rows, name, **labels):
    return sum(
        s.value
        for s in rows
        if s.name == name and all(s.labels.get(k) == v for k, v in labels.items())
    )


def test_http_metrics_use_route_templates_and_count_errors(client):
    assert client.get("/api/v1/auctions/101").status_code == 404
    assert client.get("/api/v1/auctions/102").status_code == 404
    assert client.get("/health").status_code == 200
    rows = samples(client.get("/metrics"))
    assert (
        value(
            rows,
            "auction_http_requests_total",
            method="GET",
            route="/api/v1/auctions/{auction_id}",
            status="404",
        )
        == 2
    )
    assert value(rows, "auction_http_errors_total", status="404") == 2
    assert (
        value(rows, "auction_http_request_duration_seconds_count", route="/health") == 1
    )
    assert value(rows, "auction_database_ready") == 1
    assert value(rows, "auction_app_info", version="0.4.0") == 1
    assert not any(
        "101" in s.labels.values() or "102" in s.labels.values() for s in rows
    )
    assert not any(s.labels.get("route") == "/metrics" for s in rows)


def test_metrics_observe_domain_state_after_sale(client):
    from scripts.release_check import verify
    from tests.test_delivery import ClientAdapter

    assert value(samples(client.get("/metrics")), "auction_sold_lots") == 0
    verify(ClientAdapter(client), "development", "operator", "student123")
    rows = samples(client.get("/metrics"))
    assert value(rows, "auction_sold_lots") == 1
    assert value(rows, "auction_open_auctions") == 0


def test_missing_database_remains_observable_without_recreation(client):
    path = Path(client.app.state.database_path)
    path.unlink()
    assert client.get("/ready").status_code == 503
    rows = samples(client.get("/metrics"))
    assert value(rows, "auction_database_ready") == 0
    assert value(rows, "auction_database_problem", reason="missing_file") == 1
    assert not any(s.name == "auction_sold_lots" for s in rows)
    assert not path.exists()


def test_schema_failure_is_observable(client):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(client.app.state.database_path)) as connection:
        connection.execute("DROP TABLE sales")
        connection.commit()
    rows = samples(client.get("/metrics"))
    assert value(rows, "auction_database_ready") == 0
    assert value(rows, "auction_database_problem", reason="schema_or_sqlite") == 1


def test_database_permissions_recover_without_restarting(client, event_log):
    path = Path(client.app.state.database_path)
    mode = path.stat().st_mode & 0o777
    path.chmod(0)
    try:
        assert client.get("/ready").status_code == 503
        rows = samples(client.get("/metrics"))
        assert value(rows, "auction_database_ready") == 0
        assert value(rows, "auction_database_problem", reason="permissions") == 1
        events = [
            json.loads(line)
            for line in event_log.getvalue().splitlines()
            if line.startswith("{")
        ]
        assert any(
            e.get("component") == "database"
            and e.get("failure_reason") == "permissions"
            for e in events
        )
    finally:
        path.chmod(mode)
    assert client.get("/ready").status_code == 200
    assert value(samples(client.get("/metrics")), "auction_database_ready") == 1


def test_json_logs_and_metrics_never_include_request_contents(client, event_log):
    marker = secrets.token_urlsafe(24)
    response = client.get(
        "/" + marker + "?password=" + marker,
        headers={
            "Authorization": "Bearer " + marker,
            "Cookie": "auction_session=" + marker,
            "X-Request-ID": marker,
        },
    )
    assert (
        client.post(
            "/api/v1/auth/login", json={"username": "operator", "password": marker}
        ).status_code
        == 401
    )
    assert response.status_code == 404
    text = event_log.getvalue()
    assert marker not in text
    events = [json.loads(line) for line in text.splitlines() if line.startswith("{")]
    event = next(e for e in events if e.get("event") == "http_request")
    assert event["request_id"] == response.headers["x-request-id"]
    assert len(event["request_id"]) == 32
    assert event["route"] == "unmatched" and event["result"] == "client_error"
    assert {
        "timestamp",
        "level",
        "event",
        "route",
        "result",
        "request_id",
    } <= event.keys()
    assert marker not in client.get("/metrics").text


def test_unexpected_error_is_sanitized_and_counted(client, monkeypatch, event_log):
    marker = secrets.token_urlsafe(24)

    def broken(*args):
        raise RuntimeError(marker)

    monkeypatch.setattr(services, "list_auctions", broken)
    response = client.get("/api/v1/auctions")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert marker not in response.text + event_log.getvalue()
    rows = samples(client.get("/metrics"))
    assert (
        value(rows, "auction_http_errors_total", route="/api/v1/auctions", status="500")
        == 1
    )


def test_formatter_drops_raw_messages_and_exceptions():
    marker = secrets.token_urlsafe(24)
    record = logging.LogRecord(
        "uvicorn.error", logging.ERROR, __file__, 1, marker, (), None
    )
    record.event = [marker]
    encoded = JsonFormatter().format(record)
    assert marker not in encoded
    assert json.loads(encoded)["event"] == "server_event"


def test_unknown_http_method_has_bounded_label(client):
    assert client.request("CUSTOMMETHOD", "/health").status_code == 405
    rows = samples(client.get("/metrics"))
    assert value(rows, "auction_http_requests_total", method="OTHER", status="405") == 1
