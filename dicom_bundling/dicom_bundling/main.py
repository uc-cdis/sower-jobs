"""
Sower job that zips each DICOM series under an S3 prefix and registers the zips in indexd.

Sower passes the request's ``input`` as ``INPUT_DATA``, and the caller's token as
``ACCESS_TOKEN``. Lines printed with ``[out] `` are what ``GET /job/output`` returns.

1. Check the request, and that the caller may run the job and create records under ``authz``.
2. Find the series folders, and start a Batch Operations job that zips each one (``aws``).
3. Wait for it, then create an indexd record for each zip in its completion report.
4. Start a new Batch Operations job for the series that got no zip, up to ``MAX_ROUNDS``.
5. Output how many records were created or already existed, the conflicting records' URLs,
   and the series folders without a zip.

Errors are output as ``{"error"}`` too, and the job still exits 0: Kubernetes would otherwise
run it again, zipping the series a second time.
"""

import json
import os
import re
import time
import traceback

import requests

from dicom_bundling import aws, config
from dicom_bundling.bundler import bundle_key, series_prefix
from dicom_bundling.indexd import index_bundle

# Batch Operations job statuses after which nothing changes, and the report is written.
FINISHED = {"Complete", "Failed", "Cancelled"}
SERIES_PATTERN = re.compile(r"^/?[^/]+(/[^/]+)*/?$")


class RequestError(Exception):
    """A request the job refuses."""


def main() -> None:
    """Run the job, and output its summary or the error."""
    try:
        output = run(json.loads(os.environ["INPUT_DATA"]), os.environ["ACCESS_TOKEN"])
    except RequestError as error:
        output = {"error": str(error)}
    except Exception as error:
        traceback.print_exc()
        output = {"error": f"{type(error).__name__}: {error}"}
    print(f"[out] {json.dumps(output)}")


def run(request: dict, token: str) -> dict:
    """
    Check the request, then bundle and index its series.

    Args:
        request (dict): ``{"bucket", "prefix", "series_pattern", "authz"}``.
        token (str): The caller's access token.

    Returns:
        dict: The summary from ``bundle_and_index``.

    Raises:
        RequestError: If the job refuses the request.
    """
    bucket = request.get("bucket")
    prefix = request.get("prefix", "")
    series_pattern = request.get("series_pattern", aws.DEFAULT_SERIES_PATTERN)
    authz = request.get("authz")

    if bucket not in config.ALLOWED_BUCKETS:
        raise RequestError(f"Bucket {bucket} is not allowed")
    if not SERIES_PATTERN.match(series_pattern):
        raise RequestError(f"Invalid series_pattern {series_pattern!r}")
    if (
        not authz
        or not isinstance(authz, list)
        or not all(isinstance(p, str) for p in authz)
    ):
        raise RequestError("authz must be a non-empty list of resource paths")
    if not may_run(token, authz):
        raise RequestError(
            f"Not allowed to run this job, or to create records under {authz}"
        )

    image_keys, skipped = aws.find_series(bucket, prefix, series_pattern)
    print(
        f"Found {len(image_keys)} series in s3://{bucket}/{prefix} ({skipped} objects skipped)"
    )
    if not image_keys:
        raise RequestError(
            f"No folders matching {series_pattern} with images under s3://{bucket}/{prefix}"
        )

    return bundle_and_index(bucket, image_keys, authz)


def may_run(token: str, authz: list[str]) -> bool:
    """
    Return whether the caller may run the job and create indexd records under ``authz``.

    Args:
        token (str): The caller's access token.
        authz (list[str]): The resource paths the records will get.

    Returns:
        bool: Whether Arborist allows all of ``config.JOB_ACCESS_REQ`` and indexd ``create``
        on each path.
    """
    create = {"service": "indexd", "method": "create"}
    response = requests.post(
        f"{config.ARBORIST_URL.rstrip('/')}/auth/request",
        json={
            "user": {"token": token},
            "requests": [*config.JOB_ACCESS_REQ]
            + [{"resource": path, "action": create} for path in authz],
        },
        timeout=30,
    )
    return response.status_code == 200 and response.json().get("auth") is True


def bundle_and_index(bucket: str, image_keys: list[str], authz: list[str]) -> dict:
    """
    Zip the series and index the zips, retrying failed series in new rounds.

    A round is one Batch Operations job. It stops when every series has a zip, after a round
    that zipped nothing (retrying then won't help), after ``config.MAX_ROUNDS``, or on an
    error.

    Args:
        bucket (str): Source bucket.
        image_keys (list[str]): One image key per series, from ``aws.find_series``.
        authz (list[str]): The resource paths for the indexd records.

    Returns:
        dict: ``{"created", "exists", "conflicts", "not_bundled"}``: the number of indexd
        records created and already there, the URLs of the zips whose existing record
        doesn't match (see ``indexd.index_bundle``), and the series folders without an
        indexed zip. Plus ``"error"`` if one stopped it.
    """
    summary = {"created": 0, "exists": 0, "conflicts": []}
    # Series not done yet, by the key of their zip.
    remaining = {bundle_key(series_prefix(key)): key for key in image_keys}
    try:
        with requests.Session() as session:
            for round_number in range(1, config.MAX_ROUNDS + 1):
                manifest_arn, manifest_etag = aws.write_manifest(
                    bucket, list(remaining.values())
                )
                job_id = aws.create_bundle_job(
                    manifest_arn,
                    manifest_etag,
                    f"Bundle {len(remaining)} DICOM series in s3://{bucket} (round {round_number})",
                )
                print(
                    f"Round {round_number}: Batch Operations job {job_id}, {len(remaining)} series"
                )
                status, failure_reasons = wait_for(job_id)
                if failure_reasons:
                    print(f"Round {round_number}: failure reasons {failure_reasons}")

                bundles = aws.read_bundles(job_id)
                for bundle in bundles:
                    indexed = index_bundle(session, bundle, authz)
                    if indexed == "conflict":
                        summary["conflicts"].append(f"s3://{bucket}/{bundle['bundle']}")
                    else:
                        summary[indexed] += 1
                    remaining.pop(bundle["bundle"], None)
                print(
                    f"Round {round_number}: {status}, {len(bundles)} zipped and indexed"
                )
                if not remaining or not bundles:
                    break
    except Exception as error:
        traceback.print_exc()
        summary["error"] = f"{type(error).__name__}: {error}"
    summary["not_bundled"] = [series_prefix(key) for key in remaining.values()]
    return summary


def wait_for(job_id: str) -> tuple[str, list[str]]:
    """Wait until the Batch Operations job is finished; return its status and failure reasons."""
    while True:
        status, failure_reasons = aws.job_status(job_id)
        if status in FINISHED:
            return status, failure_reasons
        time.sleep(config.POLL_SECONDS)


if __name__ == "__main__":
    main()
