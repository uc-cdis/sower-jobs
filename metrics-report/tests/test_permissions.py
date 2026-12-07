"""Tests for the dispatcher permission check."""

import pytest
import requests

from metrics_report.permissions import check_user_permission, required_permissions
from tests.fakes import FakeGen3

SOWER = {"resource": "/sower", "action": {"service": "job", "method": "access"}}
AUDIT_READ = {"service": "audit", "method": "read"}


def test_required_permissions_cover_sower_and_each_category_once() -> None:
    """The job needs Sower access plus audit read on every category it reports."""
    assert required_permissions(["presigned_url", "login", "login"]) == [
        SOWER,
        {"resource": "/services/audit/login", "action": AUDIT_READ},
        {"resource": "/services/audit/presigned_url", "action": AUDIT_READ},
    ]


def test_allowed_check_sends_token_and_requests_to_arborist(gen3: FakeGen3) -> None:
    """An allowed check returns quietly after Arborist evaluates the token."""
    check_user_permission(requests.Session(), gen3.url, "token", [SOWER])
    assert [(r.target, r.body) for r in gen3.requests] == [
        ("/auth/request", {"user": {"token": "token"}, "requests": [SOWER]})
    ]


@pytest.mark.parametrize("status, auth", [(200, False), (401, True), (500, True)])
def test_denial_or_arborist_error_is_rejected(
    gen3: FakeGen3, status: int, auth: bool
) -> None:
    """A missing grant fails the check, and so does an Arborist error status."""
    gen3.arborist_status, gen3.arborist_auth = status, auth
    with pytest.raises(PermissionError):
        check_user_permission(requests.Session(), gen3.url, "token", [SOWER])
