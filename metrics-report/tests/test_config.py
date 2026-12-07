"""Tests for reading the job configuration."""

import json
from pathlib import Path

import pytest

from metrics_report.config import (
    BUCKET_KEYS,
    DEFAULT_ARBORIST_URL,
    DEFAULT_AUDIT_SERVICE_URL,
    JobConfig,
    load_bucket_config,
    load_config,
    parse_excluded_subs,
    parse_report_month,
)
from metrics_report.month import ReportMonth
from tests.fakes import BUCKET, NOW

BUCKET_CREDS = {
    "manifest_bucket_name": BUCKET.name,
    "aws_access_key_id": BUCKET.aws_access_key_id,
    "aws_secret_access_key": BUCKET.aws_secret_access_key,
}
INVALID_BUCKET_CREDS = [
    [],
    "bucket",
    *({**BUCKET_CREDS, key: None} for key in BUCKET_KEYS),
    *({**BUCKET_CREDS, key: ""} for key in BUCKET_KEYS),
]


@pytest.fixture
def creds_path(tmp_path: Path) -> str:
    """A valid credentials file."""
    path = tmp_path / "creds.json"
    path.write_text(json.dumps(BUCKET_CREDS))
    return str(path)


def test_load_config_reads_sower_environment(creds_path: str) -> None:
    """Every setting comes from the environment and the credentials file."""
    environ = {
        "ACCESS_TOKEN": "token",
        "INPUT_DATA": '{"month": "2026-08"}',
        "EXCLUDED_SUBS": "12,34",
        "AUDIT_SERVICE_URL": "http://audit.example/",
        "ARBORIST_URL": "http://arborist.example/",
    }
    assert load_config(environ, NOW, creds_path) == JobConfig(
        access_token="token",
        month=ReportMonth(2026, 8),
        excluded_subs=frozenset({12, 34}),
        audit_service_url="http://audit.example",
        arborist_url="http://arborist.example",
        bucket=BUCKET,
    )


def test_load_config_defaults(creds_path: str) -> None:
    """Without optional settings, the job reports last month with no exclusions."""
    assert load_config({"ACCESS_TOKEN": "token"}, NOW, creds_path) == JobConfig(
        access_token="token",
        month=ReportMonth(2026, 9),
        excluded_subs=frozenset(),
        audit_service_url=DEFAULT_AUDIT_SERVICE_URL,
        arborist_url=DEFAULT_ARBORIST_URL,
        bucket=BUCKET,
    )


@pytest.mark.parametrize("environ", [{}, {"ACCESS_TOKEN": ""}])
def test_load_config_requires_access_token(
    environ: dict[str, str], creds_path: str
) -> None:
    """The job cannot run without the dispatcher's token."""
    with pytest.raises(ValueError):
        load_config(environ, NOW, creds_path)


@pytest.mark.parametrize("input_data", [None, "", "null", "{}", '{"month": null}'])
def test_missing_month_defaults_to_last_full_month(input_data: str | None) -> None:
    """A dispatch without a month reports the last full month."""
    assert parse_report_month(input_data, NOW) == ReportMonth(2026, 9)


@pytest.mark.parametrize(
    "input_data",
    [
        "not json",
        "[]",
        '"2026-09"',
        '{"month": 202609}',
        '{"month": "2026-9"}',
        '{"Month": "2026-09"}',
        '{"month": "2026-09", "extra": 1}',
        '{"month": "2026-10"}',  # the current month
        '{"month": "2027-01"}',
        '{"month": "2026-00"}',
        '{"month": "0000-01"}',
        '{"month": "9999-12"}',  # its stop bound is past datetime's last year
    ],
)
def test_invalid_input_is_rejected(input_data: str) -> None:
    """Malformed input, unknown keys, and invalid or unfinished months are rejected."""
    with pytest.raises(ValueError):
        parse_report_month(input_data, NOW)


@pytest.mark.parametrize(
    "value, expected",
    [
        ("", frozenset()),
        ("12", frozenset({12})),
        (" 12, 34,,56 ,", frozenset({12, 34, 56})),
        ("12,12", frozenset({12})),
    ],
)
def test_parse_excluded_subs(value: str, expected: frozenset[int]) -> None:
    """The exclusion list is comma-separated, and blanks are ignored."""
    assert parse_excluded_subs(value) == expected


@pytest.mark.parametrize("value", ["abc", "-1", "1.5", "12;34", "١٢"])
def test_parse_excluded_subs_rejects_non_integers(value: str) -> None:
    """An entry that is not a plain integer fails the job instead of being skipped."""
    with pytest.raises(ValueError):
        parse_excluded_subs(value)


def test_missing_credentials_file_is_rejected(tmp_path: Path) -> None:
    """A missing credentials file is a configuration error."""
    with pytest.raises(ValueError):
        load_bucket_config(str(tmp_path / "missing.json"))


@pytest.mark.parametrize("creds", INVALID_BUCKET_CREDS)
def test_credentials_without_every_bucket_key_are_rejected(
    tmp_path: Path, creds: object
) -> None:
    """The credentials file must hold a JSON object with every bucket key set."""
    path = tmp_path / "creds.json"
    path.write_text(json.dumps(creds))
    with pytest.raises(ValueError):
        load_bucket_config(str(path))
