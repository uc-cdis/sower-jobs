"""Tests for creating indexd records, against a local HTTP server standing in for indexd."""

import base64

import pytest
import requests

from dicom_bundling import config
from dicom_bundling.indexd import index_bundle

BUNDLE = {
    "bucket": "images",
    "bundle": "p/s/se.zip",
    "md5": "0cc175b9c0f1b6a831c399e269772661",  # pragma: allowlist secret
    "size": 1234,
    "images": 32,
    "dicom": {
        "patient_id": "patient_001",
        "modality": "MR",
        "body_part_examined": None,
    },
}
OTHER_MD5 = "92eb5ffee6ae2fec3ad71c777531578f"  # pragma: allowlist secret
URL = "s3://images/p/s/se.zip"
BASIC_AUTH = "Basic " + base64.b64encode(b"bundler:test-password").decode()


@pytest.fixture
def indexd(httpserver, monkeypatch):
    """Point the job at the local HTTP server as indexd."""
    monkeypatch.setattr(config, "INDEXD_URL", httpserver.url_for("").rstrip("/"))
    return httpserver


def existing_records(indexd, md5=None, authz=("/a",)):
    """Make the URL lookup return one record with ``md5`` and ``authz``, or none."""
    records = (
        [{"did": "dg/old", "urls": [URL], "hashes": {"md5": md5}, "authz": list(authz)}]
        if md5
        else []
    )
    indexd.expect_oneshot_request(
        "/index/", method="GET", query_string={"url": URL}
    ).respond_with_json({"records": records})


def test_creates_a_record_with_the_job_credentials(indexd):
    """A zip without a record gets one, with the job's credentials and the DICOM fields."""
    existing_records(indexd)
    indexd.expect_request(
        "/index/",
        method="POST",
        headers={"Authorization": BASIC_AUTH},
        json={
            "form": "object",
            "file_name": "se.zip",
            "size": 1234,
            "hashes": {"md5": BUNDLE["md5"]},
            "urls": [URL],
            "authz": ["/programs/my_program/projects/my_project"],
            "metadata": {"patient_id": "patient_001", "modality": "MR"},
        },
    ).respond_with_json({"did": "dg/new", "rev": "1", "baseid": "b"})

    with requests.Session() as session:
        status = index_bundle(
            session, BUNDLE, ["/programs/my_program/projects/my_project"]
        )

    assert status == "created"


def test_existing_records_are_left_alone(indexd):
    """A record with the same MD5 and authz exists; any other is a conflict. None changes."""
    existing_records(indexd, BUNDLE["md5"])
    existing_records(indexd, OTHER_MD5)
    existing_records(indexd, BUNDLE["md5"], authz=["/other"])

    with requests.Session() as session:
        assert index_bundle(session, BUNDLE, ["/a"]) == "exists"
        assert index_bundle(session, BUNDLE, ["/a"]) == "conflict"
        assert index_bundle(session, BUNDLE, ["/a"]) == "conflict"

    assert not [r for r, _ in indexd.log if r.method == "POST"]


def test_indexd_refusals_are_raised(indexd):
    """If indexd refuses a record, the job stops with the error."""
    existing_records(indexd)
    indexd.expect_request("/index/", method="POST").respond_with_data("no", status=403)

    with requests.Session() as session, pytest.raises(requests.HTTPError):
        index_bundle(session, BUNDLE, ["/a"])
