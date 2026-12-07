"""Fake Arborist, audit-service HTTP server, and in-memory storage."""

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import urlsplit

from metrics_report.config import BucketConfig
from metrics_report.month import ReportMonth
from metrics_report.reports import Report

NOW = datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc)
RUN_ID = "20261014T120000Z"
SEPTEMBER = ReportMonth(2026, 9)
# 2026-09-01T00:00:00Z and 2026-10-01T00:00:00Z in epoch seconds.
SEPTEMBER_BOUNDS = "start=1788220800&stop=1790812800"
BUCKET = BucketConfig(
    name="test-bucket",
    aws_access_key_id="test-key-id",
    aws_secret_access_key="test-secret",  # pragma: allowlist secret
)


@dataclass
class RecordedRequest:
    """
    One request the fake server received.

    Attributes:
        target (str): The path and query string, as sent.
        headers (dict[str, str]): The request headers.
        body (Any): The parsed JSON body, or None for a `GET`.
    """

    target: str
    headers: dict[str, str]
    body: Any


@dataclass
class FakeGen3:
    """Canned Arborist and audit-service responses, and the requests received."""

    url: str = ""
    arborist_status: int = 200
    arborist_auth: bool = True
    audit_status: int = 200
    audit_groups: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    requests: list[RecordedRequest] = field(default_factory=list)

    def audit_requests(self) -> list[RecordedRequest]:
        """Return the requests sent to audit-service."""
        return [r for r in self.requests if r.target.startswith("/log/")]


class FakeGen3Handler(BaseHTTPRequestHandler):
    """Request handler; subclasses set `fake` to the `FakeGen3` they serve."""

    fake: FakeGen3

    def do_GET(self) -> None:
        """Serve `GET /log/{category}` as audit-service does with `groupby`."""
        self._record(body=None)
        if self.fake.audit_status != 200:
            self._respond(self.fake.audit_status, {"detail": "audit query failed"})
            return
        category = urlsplit(self.path).path.removeprefix("/log/")
        data = self.fake.audit_groups.get(category, [])
        self._respond(200, {"nextTimeStamp": None, "data": data})

    def do_POST(self) -> None:
        """Serve Arborist's `POST /auth/request`."""
        length = int(self.headers.get("Content-Length", 0))
        self._record(body=json.loads(self.rfile.read(length)))
        self._respond(self.fake.arborist_status, {"auth": self.fake.arborist_auth})

    def log_message(self, format: str, *args: Any) -> None:
        """Keep test output quiet."""

    def _record(self, body: Any) -> None:
        self.fake.requests.append(
            RecordedRequest(target=self.path, headers=dict(self.headers), body=body)
        )

    def _respond(self, status: int, body: Any) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class FakeStorage:
    """Keeps uploaded files in memory and returns fake URLs."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def upload(self, run_id: str, report: Report) -> str:
        """Store the file contents under `<run_id>/<file name>`."""
        self.files[f"{run_id}/{report.filename}"] = report.to_tsv()
        return f"https://bucket.example/{run_id}/{report.filename}"
