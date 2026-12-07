"""Tests for the audit-service client."""

import pytest
import requests

from metrics_report.audit import AuditClient, AuditServiceError
from tests.fakes import SEPTEMBER, SEPTEMBER_BOUNDS, FakeGen3


@pytest.fixture
def client(gen3: FakeGen3) -> AuditClient:
    """A client for the fake audit-service."""
    return AuditClient(requests.Session(), gen3.url, "token")


def test_query_sends_month_groupby_filters_and_token(
    client: AuditClient, gen3: FakeGen3
) -> None:
    """The query has the month's UTC bounds, each groupby and filter value, and the token."""
    client.fetch_grouped_counts(
        "presigned_url",
        SEPTEMBER,
        groupby=["sub", "resource_paths"],
        filters={"action": ["download"], "status_code": ["200", "302"]},
    )
    (request,) = gen3.audit_requests()
    assert (request.target, request.headers["Authorization"]) == (
        f"/log/presigned_url?{SEPTEMBER_BOUNDS}&groupby=sub&groupby=resource_paths"
        "&action=download&status_code=200&status_code=302",
        "Bearer token",
    )


def test_returns_the_groups(client: AuditClient, gen3: FakeGen3) -> None:
    """The client returns audit-service's groups unchanged."""
    groups = [{"sub": 1, "idp": "ras", "count": 3}]
    gen3.audit_groups["login"] = groups
    result = client.fetch_grouped_counts(
        "login", SEPTEMBER, groupby=["sub", "idp"], filters={}
    )
    assert result == groups


@pytest.mark.parametrize("status", [400, 403, 500])
def test_error_status_raises(client: AuditClient, gen3: FakeGen3, status: int) -> None:
    """An audit-service error, such as a missing grant, fails the query."""
    gen3.audit_status = status
    with pytest.raises(AuditServiceError):
        client.fetch_grouped_counts("login", SEPTEMBER, groupby=["sub"], filters={})


def test_count_instead_of_groups_raises(client: AuditClient, gen3: FakeGen3) -> None:
    """A body whose `data` is not a list of groups is rejected."""
    gen3.audit_groups["login"] = 7
    with pytest.raises(AuditServiceError):
        client.fetch_grouped_counts("login", SEPTEMBER, groupby=["sub"], filters={})
