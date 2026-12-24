"""Shared fixtures. Job settings and AWS credentials are set before any dicom_bundling import."""

import io
import json
import os
import tempfile

import boto3
import pytest
from moto import mock_aws
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage

SETTINGS = {
    "dicom-bundling": {
        "aws_account_id": "123456789012",
        "bundler_lambda_arn": "arn:aws:lambda:us-east-1:123456789012:function:dicom-bundler",
        "batch_operations_role_arn": "arn:aws:iam::123456789012:role/dicom-bundler-batch",
        "work_bucket": "work",
        "allowed_buckets": ["images"],
        "indexd_user": "bundler",
        "indexd_password": "test-password",  # pragma: allowlist secret
        "poll_seconds": 0,
    }
}
with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as creds:
    json.dump(SETTINGS, creds)
os.environ.update(
    {
        "CREDS_PATH": creds.name,
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",  # pragma: allowlist secret
        "AWS_DEFAULT_REGION": "us-east-1",
    }
)

from dicom_bundling import aws, bundler  # noqa: E402


@pytest.fixture
def s3(monkeypatch):
    """Return a moto S3 client with buckets ``images`` and ``work``, used by all modules."""
    with mock_aws():
        client = boto3.client("s3")
        client.create_bucket(Bucket="images")
        client.create_bucket(Bucket="work")
        monkeypatch.setattr(aws, "s3", client)
        monkeypatch.setattr(bundler, "s3", client)
        yield client


@pytest.fixture
def put_series(s3):
    """Return a function that puts distinct 1000-byte objects at keys in ``images``."""

    def put(keys):
        contents = {}
        for i, key in enumerate(keys):
            contents[key] = bytes((i + j) % 256 for j in range(1000))
            s3.put_object(Bucket="images", Key=key, Body=contents[key])
        return contents

    return put


@pytest.fixture
def dicom_file():
    """Return a function that makes a small DICOM MR image with the given header fields."""

    def make(pixel_bytes=1000, **fields):
        meta = FileMetaDataset()
        meta.MediaStorageSOPClassUID = MRImageStorage
        meta.MediaStorageSOPInstanceUID = "1.2.3.4"
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
        header = Dataset()
        header.file_meta = meta
        for keyword, value in fields.items():
            setattr(header, keyword, value)
        header.PixelData = bytes(pixel_bytes)
        header["PixelData"].VR = "OB"
        data = io.BytesIO()
        header.save_as(data, enforce_file_format=True)
        return data.getvalue()

    return make
