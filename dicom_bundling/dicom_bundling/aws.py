"""
S3 and S3 Batch Operations calls made by the job.

1. ``find_series`` lists the source prefix and picks one image per series folder.
2. ``write_manifest`` writes those images to a CSV manifest, and ``create_bundle_job`` starts a
   Batch Operations job that calls the bundler Lambda (``bundler.py``) once per manifest row.
3. Once the job is finished (``job_status``), ``read_bundles`` reads the bundles' keys, MD5s,
   sizes and DICOM fields from the job's completion report.
"""

import csv
import io
import json
import uuid
from fnmatch import fnmatchcase
from urllib.parse import quote

import boto3

from dicom_bundling import config

# Series folders are <prefix>/<patient>/<study>/<series>/ unless the caller says otherwise.
DEFAULT_SERIES_PATTERN = "*/*/*"

s3 = boto3.client("s3")
s3control = boto3.client("s3control")


def find_series(
    bucket: str, prefix: str, series_pattern: str = DEFAULT_SERIES_PATTERN
) -> tuple[list[str], int]:
    """
    Find the series folders under ``prefix``, and one image key in each.

    A series folder is a folder whose path below ``prefix`` matches ``series_pattern``, one
    path segment per pattern segment, so ``*`` never matches across a ``/``. For example
    ``*/*/*`` matches ``patient_001/brain_mri/t2``, and ``*/*`` matches ``patient_001/t2``.
    Images are the objects directly inside a series folder. All other objects, and zips
    (such as bundles written by an earlier job), are skipped.

    Args:
        bucket (str): Source bucket.
        prefix (str): Folder to search. ``""`` means the whole bucket.
        series_pattern (str): Pattern for series folder paths below ``prefix``.

    Returns:
        tuple[list[str], int]: The first image key of each series folder, sorted, and the
        number of objects skipped.
    """
    prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
    pattern = series_pattern.strip("/").split("/")
    first_image = {}
    skipped = 0
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            *folders, name = obj["Key"][len(prefix) :].split("/")
            is_series = len(folders) == len(pattern) and all(
                map(fnmatchcase, folders, pattern)
            )
            if not is_series or not name or name.endswith(".zip"):
                skipped += 1
                continue
            first_image.setdefault("/".join(folders), obj["Key"])
    return sorted(first_image.values()), skipped


def write_manifest(bucket: str, image_keys: list[str]) -> tuple[str, str]:
    """
    Write a Batch Operations CSV manifest with one row per series, and return its location.

    Each row names one image of a series rather than the series folder: S3 Batch Operations
    expects manifest rows to be objects. The bundler Lambda bundles the image's whole folder.
    Keys must be URL-encoded in the manifest, and the manifest must not be encrypted with
    SSE-KMS, which Batch Operations does not support for CSV manifests.

    Args:
        bucket (str): Source bucket, written in every row.
        image_keys (list[str]): One image key per series, from ``find_series``.

    Returns:
        tuple[str, str]: The manifest's object ARN and ETag, as ``create_job`` needs them.
    """
    rows = io.StringIO()
    writer = csv.writer(rows, lineterminator="\n")
    for key in image_keys:
        writer.writerow([bucket, quote(key, safe="/")])
    manifest_key = f"{config.WORK_PREFIX}/manifests/{uuid.uuid4()}.csv"
    response = s3.put_object(
        Bucket=config.WORK_BUCKET,
        Key=manifest_key,
        Body=rows.getvalue().encode(),
        ServerSideEncryption="AES256",
    )
    return f"arn:aws:s3:::{config.WORK_BUCKET}/{manifest_key}", response["ETag"].strip(
        '"'
    )


def create_bundle_job(manifest_arn: str, manifest_etag: str, description: str) -> str:
    """
    Start a Batch Operations job that calls the bundler Lambda for each manifest row.

    The completion report covers all tasks, not only failed ones, because the succeeded
    tasks' results hold the MD5s needed for indexd.

    Args:
        manifest_arn (str): The manifest's object ARN, from ``write_manifest``.
        manifest_etag (str): The manifest's ETag, from ``write_manifest``.
        description (str): Shown in the S3 console's job list.

    Returns:
        str: The job ID.
    """
    response = s3control.create_job(
        AccountId=config.AWS_ACCOUNT_ID,
        ConfirmationRequired=False,
        Operation={
            "LambdaInvoke": {
                "FunctionArn": config.BUNDLER_LAMBDA_ARN,
                "InvocationSchemaVersion": "2.0",
            }
        },
        Manifest={
            "Spec": {
                "Format": "S3BatchOperations_CSV_20180820",
                "Fields": ["Bucket", "Key"],
            },
            "Location": {"ObjectArn": manifest_arn, "ETag": manifest_etag},
        },
        Report={
            "Bucket": f"arn:aws:s3:::{config.WORK_BUCKET}",
            "Prefix": f"{config.WORK_PREFIX}/reports",
            "Format": "Report_CSV_20180820",
            "Enabled": True,
            "ReportScope": "AllTasks",
        },
        Priority=10,
        RoleArn=config.BATCH_OPERATIONS_ROLE_ARN,
        ClientRequestToken=str(uuid.uuid4()),
        Description=description[:256],
    )
    return response["JobId"]


def job_status(job_id: str) -> tuple[str, list[str]]:
    """
    Return the Batch Operations job's status (e.g. ``Active``, ``Complete``) and failure reasons.

    Args:
        job_id (str): ID of a job created by ``create_bundle_job``.

    Returns:
        tuple[str, list[str]]: The status, and the reasons AWS gives if the job failed.
    """
    job = s3control.describe_job(AccountId=config.AWS_ACCOUNT_ID, JobId=job_id)["Job"]
    return job["Status"], [
        reason["FailureReason"] for reason in job.get("FailureReasons", [])
    ]


def read_bundles(job_id: str) -> list[dict]:
    """
    Read the bundles a finished job wrote, from its completion report.

    S3 writes ``<report prefix>/job-<job_id>/manifest.json``, which lists the report's CSV
    files. Each CSV row is one task; its last column is the Lambda's ``resultString``.

    Args:
        job_id (str): ID of a finished job created by ``create_bundle_job``.

    Returns:
        list[dict]: One ``{"bucket", "bundle", "md5", "size", "images", "dicom"}`` per
        succeeded task. A succeeded task whose result cannot be read (S3 cuts results at
        1,024 characters) is left out, as is everything if the job has no report, e.g.
        because it failed before running any task.
    """
    report_prefix = f"{config.WORK_PREFIX}/reports/job-{job_id}"
    try:
        report_manifest = json.loads(
            _read(config.WORK_BUCKET, f"{report_prefix}/manifest.json")
        )
    except s3.exceptions.NoSuchKey:
        return []
    bundles = []
    for result_file in report_manifest["Results"]:
        rows = csv.reader(io.StringIO(_read(result_file["Bucket"], result_file["Key"])))
        for bucket, _key, _version, status, *_, result in rows:
            if status == "succeeded":
                try:
                    bundles.append({"bucket": bucket, **json.loads(result)})
                except json.JSONDecodeError:
                    pass
    return bundles


def _read(bucket: str, key: str) -> str:
    return s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode()
