"""Bounded HTTP metrics and structured events without request contents."""

import json
import logging
import os
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from prometheus_client import (
    CollectorRegistry,
    Counter,
    GCCollector,
    Histogram,
    PlatformCollector,
    ProcessCollector,
    generate_latest,
)
from prometheus_client.core import GaugeMetricFamily
from starlette.responses import JSONResponse

from app.db import connect
from app.migrate import check_schema
from app.version import release_version

FAULTS = ("missing_file", "permissions", "schema_or_sqlite", "filesystem")
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


def database_failure_reason(database_path: str) -> str:
    path = Path(database_path)
    try:
        if not path.exists():
            return "missing_file"
        if not path.is_file():
            return "filesystem"
        if not os.access(path, os.R_OK | os.W_OK):
            return "permissions"
    except OSError:
        return "filesystem"
    return "none"


class JsonFormatter(logging.Formatter):
    def format(self, record):
        event = getattr(record, "event", "server_event")
        if not isinstance(event, str) or event not in {
            "http_request",
            "application_start",
            "application_stop",
        }:
            event = "server_event"
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "event": event,
            "route": "lifecycle" if event.startswith("application_") else "server",
            "request_id": None,
            "result": "server_error" if record.levelno >= logging.ERROR else "success",
        }
        if event == "http_request":
            for name in (
                "request_id",
                "method",
                "route",
                "status",
                "result",
                "duration_ms",
                "component",
                "failure_reason",
            ):
                if hasattr(record, name):
                    payload[name] = getattr(record, name)
        # Neither the raw message nor exception text is serialized. They may
        # contain SQL values, headers or input supplied by a caller.
        return json.dumps(payload, ensure_ascii=False, allow_nan=False)


def configure_logger():
    logger = logging.getLogger("auction")
    if not any(
        isinstance(handler.formatter, JsonFormatter) for handler in logger.handlers
    ):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.disabled = False
    return logger


class DatabaseCollector:
    def __init__(self, database_path):
        self.database_path = database_path

    def describe(self):
        yield GaugeMetricFamily("auction_database_ready", "Database schema is readable")
        yield GaugeMetricFamily(
            "auction_database_problem", "Database failure category", labels=["reason"]
        )
        yield GaugeMetricFamily(
            "auction_sold_lots", "Sold lots retained in the database"
        )
        yield GaugeMetricFamily("auction_open_auctions", "Auctions currently open")

    def collect(self):
        reason = database_failure_reason(self.database_path)
        sold = opened = None
        if reason == "none":
            try:
                with closing(connect(self.database_path, timeout=0.5)) as connection:
                    check_schema(connection)
                    sold = connection.execute(
                        "SELECT COUNT(*) FROM lots WHERE status = 'SOLD'"
                    ).fetchone()[0]
                    opened = connection.execute(
                        "SELECT COUNT(*) FROM auctions WHERE status = 'OPEN'"
                    ).fetchone()[0]
            except (sqlite3.Error, OSError):
                reason = database_failure_reason(self.database_path)
                if reason == "none":
                    reason = "schema_or_sqlite"
        yield GaugeMetricFamily(
            "auction_database_ready",
            "Database schema is readable",
            value=int(reason == "none"),
        )
        problems = GaugeMetricFamily(
            "auction_database_problem", "Database failure category", labels=["reason"]
        )
        for category in FAULTS:
            problems.add_metric([category], int(reason == category))
        yield problems
        if reason == "none":
            yield GaugeMetricFamily(
                "auction_sold_lots", "Sold lots retained in the database", value=sold
            )
            yield GaugeMetricFamily(
                "auction_open_auctions", "Auctions currently open", value=opened
            )


class ApplicationMetrics:
    def __init__(self, database_path):
        self.registry = CollectorRegistry()
        labels = ["method", "route", "status"]
        self.requests = Counter(
            "auction_http_requests",
            "Completed HTTP requests",
            labels,
            registry=self.registry,
        )
        self.errors = Counter(
            "auction_http_errors",
            "HTTP errors and interrupted responses",
            labels,
            registry=self.registry,
        )
        self.duration = Histogram(
            "auction_http_request_duration_seconds",
            "HTTP request duration",
            ["method", "route"],
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
            registry=self.registry,
        )
        info = release_version()
        self.info = GaugeMetricFamily(
            "auction_app_info",
            "Running application release",
            labels=["version", "revision"],
        )
        self.info.add_metric([info["version"], info["revision"]], 1)
        self.registry.register(self)
        self.registry.register(DatabaseCollector(database_path))
        ProcessCollector(registry=self.registry)
        PlatformCollector(registry=self.registry)
        GCCollector(registry=self.registry)

    def collect(self):
        yield self.info

    def render(self):
        return generate_latest(self.registry)


class RequestTelemetry:
    def __init__(self, app, metrics, logger):
        self.app, self.metrics, self.logger = app, metrics, logger

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request_id = uuid.uuid4().hex
        started = time.perf_counter()
        status_code, response_started, failed = 500, False, False

        async def tracked_send(message):
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                status_code, response_started = message["status"], True
                message = dict(message)
                message["headers"] = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() != b"x-request-id"
                ]
                message["headers"].append((b"x-request-id", request_id.encode("ascii")))
            await send(message)

        try:
            await self.app(scope, receive, tracked_send)
        except Exception:
            failed = True
            if response_started:
                raise RuntimeError("Response interrupted") from None
            response = JSONResponse(
                status_code=500,
                content={
                    "error": {
                        "code": "INTERNAL_ERROR",
                        "message": "Внутренняя ошибка сервиса",
                        "details": {},
                    }
                },
            )
            await response(scope, receive, tracked_send)
        finally:
            duration = time.perf_counter() - started
            route = getattr(scope.get("route"), "path", None) or "unmatched"
            method = scope.get("method") if scope.get("method") in METHODS else "OTHER"
            error = failed or status_code >= 400
            if route != "/metrics":
                self.metrics.requests.labels(method, route, str(status_code)).inc()
                self.metrics.duration.labels(method, route).observe(duration)
                if error:
                    self.metrics.errors.labels(method, route, str(status_code)).inc()
            result = (
                "server_error"
                if failed or status_code >= 500
                else ("client_error" if error else "success")
            )
            state = scope.get("state", {})
            reason = state.get("failure_reason")
            self.logger.log(
                logging.ERROR
                if result == "server_error"
                else (logging.WARNING if error else logging.INFO),
                "http_request",
                extra={
                    "event": "http_request",
                    "request_id": request_id,
                    "method": method,
                    "route": route,
                    "status": status_code,
                    "result": result,
                    "duration_ms": round(duration * 1000, 3),
                    "component": "database" if reason in FAULTS else "http",
                    "failure_reason": reason if reason in FAULTS else "none",
                },
            )
