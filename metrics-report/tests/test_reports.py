"""Tests for building the report files."""

from collections.abc import Collection
from typing import Any

import pytest
import requests

from metrics_report.audit import AuditClient
from metrics_report.reports import (
    DOWNLOADS,
    EXPORTS,
    LOGINS,
    AuditReportSpec,
    build_audit_report,
    fetch_audit_report,
)
from tests.fakes import SEPTEMBER, SEPTEMBER_BOUNDS, FakeGen3


def _rows(
    spec: AuditReportSpec,
    groups: list[dict[str, Any]],
    excluded_subs: Collection[int] = (),
) -> list[tuple[str, ...]]:
    return list(build_audit_report(spec, SEPTEMBER, groups, excluded_subs).rows)


@pytest.mark.parametrize(
    "spec, filename, header",
    [
        (LOGINS, "logins_2026-09.tsv", b"month\tsub\tidp\tlogins\n"),
        (DOWNLOADS, "downloads_2026-09.tsv", b"month\tsub\tresource\tdownloads\n"),
        (
            EXPORTS,
            "exports_2026-09.tsv",
            b"month\tsub\tresource\tdestination\texports\n",
        ),
    ],
    ids=["logins", "downloads", "exports"],
)
def test_month_without_events_gives_only_the_header(
    spec: AuditReportSpec, filename: str, header: bytes
) -> None:
    """Each report has its agreed file name and columns, even with no events."""
    report = build_audit_report(spec, SEPTEMBER, [], excluded_subs=())
    assert (report.filename, report.to_tsv()) == (filename, header)


def test_rows_are_sorted_by_sub_with_no_sub_last() -> None:
    """There is one row per `sub` and breakdown, sorted numerically by `sub`."""
    groups = [
        {"sub": None, "resource_paths": ["/open"], "count": 7},
        {"sub": 456, "resource_paths": ["/a"], "count": 2},
        {"sub": 123, "resource_paths": ["/b"], "count": 12},
        {"sub": 123, "resource_paths": ["/a"], "count": 2},
        {"sub": 45, "resource_paths": ["/a"], "count": 1},
    ]
    assert _rows(DOWNLOADS, groups) == [
        ("2026-09", "45", "/a", "1"),
        ("2026-09", "123", "/a", "2"),
        ("2026-09", "123", "/b", "12"),
        ("2026-09", "456", "/a", "2"),
        ("2026-09", "", "/open", "7"),
    ]


def test_excluded_subs_are_left_out() -> None:
    """Non-researcher `sub`s from the exclusion list have no rows."""
    groups = [
        {"sub": 123, "idp": "ras", "count": 12},
        {"sub": 999, "idp": "ras", "count": 500},
    ]
    assert _rows(LOGINS, groups, excluded_subs={999}) == [
        ("2026-09", "123", "ras", "12")
    ]


def test_resource_paths_in_any_order_count_as_one_resource() -> None:
    """Groups with the same resource paths in a different order are merged."""
    groups = [
        {"sub": 123, "resource_paths": ["/b", "/a"], "count": 3},
        {"sub": 123, "resource_paths": ["/a", "/b", "/a"], "count": 4},
    ]
    assert _rows(DOWNLOADS, groups) == [("2026-09", "123", "/a,/b", "7")]


@pytest.mark.parametrize("resource_paths", [None, []])
def test_missing_resource_paths_give_an_empty_resource(
    resource_paths: list[str] | None,
) -> None:
    """A download with no resource paths gets an empty `resource` cell."""
    groups = [{"sub": 123, "resource_paths": resource_paths, "count": 1}]
    assert _rows(DOWNLOADS, groups) == [("2026-09", "123", "", "1")]


def test_exports_are_counted_per_resource_and_destination() -> None:
    """Each export row has a resource and a destination, empty if there is none."""
    groups = [
        {"sub": 123, "resource_paths": ["/a"], "destination": "terra", "count": 2},
        {"sub": 123, "resource_paths": ["/a"], "destination": None, "count": 1},
        {"sub": 123, "resource_paths": None, "destination": "terra", "count": 4},
    ]
    assert _rows(EXPORTS, groups) == [
        ("2026-09", "123", "", "terra", "4"),
        ("2026-09", "123", "/a", "", "1"),
        ("2026-09", "123", "/a", "terra", "2"),
    ]


@pytest.mark.parametrize(
    "spec, request_target",
    [
        (LOGINS, f"/log/login?{SEPTEMBER_BOUNDS}&groupby=sub&groupby=idp"),
        (
            DOWNLOADS,
            f"/log/presigned_url?{SEPTEMBER_BOUNDS}&groupby=sub&groupby=resource_paths"
            "&action=download&status_code=200&status_code=302",
        ),
        (
            EXPORTS,
            f"/log/export_data?{SEPTEMBER_BOUNDS}&groupby=sub&groupby=resource_paths"
            "&groupby=destination&type=pfb_export",
        ),
    ],
    ids=["logins", "downloads", "exports"],
)
def test_report_query(
    gen3: FakeGen3, spec: AuditReportSpec, request_target: str
) -> None:
    """Each report counts its events per `sub` and breakdown, with its filters."""
    audit = AuditClient(requests.Session(), gen3.url, "token")
    fetch_audit_report(spec, audit, SEPTEMBER, excluded_subs=())
    assert [r.target for r in gen3.audit_requests()] == [request_target]
