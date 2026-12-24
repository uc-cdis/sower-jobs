"""Tests for the S3 and Batch Operations calls."""

import csv
import io
import json

import pytest
from botocore.stub import ANY, Stubber

from dicom_bundling import aws, config

JOB_ID = "11111111-2222-3333-4444-555555555555"


def test_find_series_picks_one_image_per_series_folder(s3, put_series):
    """By default series folders are <patient>/<study>/<series>/; everything else is skipped."""
    put_series(
        [
            "data/patient_001/mri/series_1/img1.dcm",
            "data/patient_001/mri/series_1/img2.dcm",
            "data/patient_001/mri/series_2/img1.dcm",
            "data/patient_002/ct/series_1/img1.dcm",
            "data/patient_001/mri/series_1.zip",  # bundle from an earlier job
            "data/patient_001/mri/series_9/old.zip",  # a zip is never an image
            "data/patient_001/mri/series_1/nested/img.dcm",
            "data/patient_001/notes.txt",
            "data/patient_001/mri/series_3/",  # folder placeholder
            "other/patient_009/mri/series_1/img1.dcm",
        ],
    )

    for prefix in ("data", "/data/"):
        image_keys, skipped = aws.find_series("images", prefix)
        assert image_keys == [
            "data/patient_001/mri/series_1/img1.dcm",
            "data/patient_001/mri/series_2/img1.dcm",
            "data/patient_002/ct/series_1/img1.dcm",
        ]
        assert skipped == 5


def test_find_series_with_other_folder_patterns(s3, put_series):
    """The series pattern sets the folder depth, and can require fixed folder names."""
    put_series(
        [
            "patient_001/t2/img1.dcm",
            "patient_001/brain_mri/t2/DICOM/img1.dcm",
            "patient_001/brain_mri/t2/README.txt",
            "patient_002/brain_mri/flair/DICOM/img1.dcm",
            "patient_002/brain_mri/flair/dicom/img1.dcm",
        ]
    )
    assert aws.find_series("images", "", "*/*")[0] == ["patient_001/t2/img1.dcm"]
    assert aws.find_series("images", "", "*/*/*/DICOM")[0] == [
        "patient_001/brain_mri/t2/DICOM/img1.dcm",
        "patient_002/brain_mri/flair/DICOM/img1.dcm",
    ]
    assert aws.find_series("images", "", "patient_00[2]/*/*/*")[0] == [
        "patient_002/brain_mri/flair/DICOM/img1.dcm",
        "patient_002/brain_mri/flair/dicom/img1.dcm",
    ]


def test_find_series_at_bucket_root(s3, put_series):
    """An empty prefix means the patient folders are at the bucket root."""
    put_series(["patient_001/mri/series_1/img1.dcm"])
    assert aws.find_series("images", "") == (["patient_001/mri/series_1/img1.dcm"], 0)


def test_write_manifest_url_encodes_keys(s3):
    """Manifest keys are URL-encoded, and the returned ETag matches the object."""
    arn, etag = aws.write_manifest("images", ["p/s/se/a.dcm", "case 1/s+t/se/b,c.dcm"])

    key = arn.removeprefix("arn:aws:s3:::work/")
    assert key.startswith("dicom-bundling/manifests/") and key.endswith(".csv")
    obj = s3.get_object(Bucket="work", Key=key)
    assert obj["ETag"].strip('"') == etag
    # Batch Operations cannot read hand-written CSV manifests encrypted with SSE-KMS.
    assert obj["ServerSideEncryption"] == "AES256"
    assert obj["Body"].read().decode() == (
        "images,p/s/se/a.dcm\nimages,case%201/s%2Bt/se/b%2Cc.dcm\n"
    )


@pytest.fixture
def s3control(monkeypatch):
    """Return a Stubber for the service's s3control client; it checks calls against the API."""
    with Stubber(aws.s3control) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()


def test_create_bundle_job_reports_all_tasks(s3control):
    """The job calls the Lambda and reports every task, so succeeded tasks' MD5s are kept."""
    job_id = "11111111-2222-3333-4444-555555555555"
    s3control.add_response(
        "create_job",
        {"JobId": job_id},
        {
            "AccountId": config.AWS_ACCOUNT_ID,
            "ConfirmationRequired": False,
            "Operation": {
                "LambdaInvoke": {
                    "FunctionArn": config.BUNDLER_LAMBDA_ARN,
                    "InvocationSchemaVersion": "2.0",
                }
            },
            "Manifest": {
                "Spec": {
                    "Format": "S3BatchOperations_CSV_20180820",
                    "Fields": ["Bucket", "Key"],
                },
                "Location": {"ObjectArn": "arn:aws:s3:::work/m.csv", "ETag": "abc"},
            },
            "Report": {
                "Bucket": "arn:aws:s3:::work",
                "Prefix": "dicom-bundling/reports",
                "Format": "Report_CSV_20180820",
                "Enabled": True,
                "ReportScope": "AllTasks",
            },
            "Priority": 10,
            "RoleArn": config.BATCH_OPERATIONS_ROLE_ARN,
            "ClientRequestToken": ANY,
            "Description": "Bundle",
        },
    )
    assert aws.create_bundle_job("arn:aws:s3:::work/m.csv", "abc", "Bundle") == job_id


def test_job_status(s3control):
    """Status and failure reasons come from DescribeJob."""
    s3control.add_response(
        "describe_job",
        {
            "Job": {
                "Status": "Failed",
                "FailureReasons": [
                    {"FailureCode": "x", "FailureReason": "manifest unreadable"}
                ],
            }
        },
        {"AccountId": config.AWS_ACCOUNT_ID, "JobId": JOB_ID},
    )
    assert aws.job_status(JOB_ID) == ("Failed", ["manifest unreadable"])


def put_report(s3, job_id, rows):
    """Write a completion report for ``job_id`` with the given task rows, as S3 does."""
    prefix = f"dicom-bundling/reports/job-{job_id}"
    body = io.StringIO()
    csv.writer(body).writerows(rows)
    s3.put_object(Bucket="work", Key=f"{prefix}/results/r1.csv", Body=body.getvalue())
    s3.put_object(
        Bucket="work",
        Key=f"{prefix}/manifest.json",
        Body=json.dumps(
            {
                "Format": "Report_CSV_20180820",
                "Results": [
                    {
                        "TaskExecutionStatus": "succeeded",
                        "Bucket": "work",
                        "Key": f"{prefix}/results/r1.csv",
                    }
                ],
            }
        ),
    )


def test_read_bundles_from_completion_report(s3):
    """Succeeded rows give bundles; failed rows, and results S3 cut short, are left out."""
    result = {
        "bundle": "p/s/se 1.zip",
        "md5": "d41d8cd98f00b204e9800998ecf8427e",  # pragma: allowlist secret
        "size": 22,
    }
    put_report(
        s3,
        JOB_ID,
        [
            [
                "images",
                "p/s/se%201/a.dcm",
                "",
                "succeeded",
                "200",
                "",
                json.dumps(result),
            ],
            [
                "images",
                "p/s/se2/a.dcm",
                "",
                "failed",
                "500",
                "PermanentFailure",
                "boom",
            ],
            [
                "images",
                "p/s/se3/a.dcm",
                "",
                "succeeded",
                "200",
                "",
                '{"bundle": "cut sho',
            ],
        ],
    )
    assert aws.read_bundles(JOB_ID) == [{"bucket": "images", **result}]


def test_read_bundles_without_report(s3):
    """A job that stopped before writing a report has no bundles."""
    assert aws.read_bundles(JOB_ID) == []
