"""Tests for uploading report files to S3."""

from collections.abc import Iterator
from urllib.parse import parse_qs, urlsplit

import pytest
from botocore.stub import Stubber

from metrics_report.reports import Report
from metrics_report.storage import ReportStorage
from tests.fakes import BUCKET, RUN_ID

REPORT = Report(
    filename="logins_2026-09.tsv",
    columns=("month", "sub", "idp", "logins"),
    rows=(("2026-09", "123", "ras", "12"),),
)
KEY = f"metrics-report/{RUN_ID}/logins_2026-09.tsv"


@pytest.fixture(autouse=True)
def isolated_aws_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's AWS profile and region out of the tests."""
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/nonexistent")
    for name in ("AWS_PROFILE", "AWS_DEFAULT_REGION", "AWS_REGION"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def storage() -> ReportStorage:
    """Storage built from the credentials file settings."""
    return ReportStorage.from_config(BUCKET)


@pytest.fixture
def s3(storage: ReportStorage) -> Iterator[Stubber]:
    """Stubbed S3 calls for `storage`."""
    with Stubber(storage.s3_client) as stubber:
        yield stubber


def test_upload_puts_the_file_under_the_run_folder(
    storage: ReportStorage, s3: Stubber
) -> None:
    """Each run's files go to `metrics-report/<run id>/<file name>`."""
    expected_params = {
        "Bucket": "test-bucket",
        "Key": KEY,
        "Body": REPORT.to_tsv(),
        "ContentType": "text/tab-separated-values",
    }
    s3.add_response("put_object", {}, expected_params=expected_params)
    storage.upload(RUN_ID, REPORT)
    s3.assert_no_pending_responses()


def test_upload_returns_a_signed_link_that_expires_in_an_hour(
    storage: ReportStorage, s3: Stubber
) -> None:
    """The link is a SigV4 presigned GET for the uploaded key."""
    s3.add_response("put_object", {})
    url = urlsplit(storage.upload(RUN_ID, REPORT))
    query = parse_qs(url.query)
    assert (
        url.netloc,
        url.path,
        query["X-Amz-Algorithm"],
        query["X-Amz-Expires"],
    ) == ("test-bucket.s3.amazonaws.com", f"/{KEY}", ["AWS4-HMAC-SHA256"], ["3600"])
