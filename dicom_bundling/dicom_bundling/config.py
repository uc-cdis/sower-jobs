"""
Job settings, from the "dicom-bundling" entry of the sower-jobs-g3auto secret.

The secret is mounted at ``/creds.json`` (``CREDS_PATH`` overrides that, e.g. in tests). See
the README for an example.
"""

import json
import os

JOB_NAME = "dicom-bundling"

with open(os.getenv("CREDS_PATH", "/creds.json")) as creds_file:
    _settings = json.load(creds_file).get(JOB_NAME, {})


def _required(name: str) -> str:
    if not _settings.get(name):
        raise ValueError(f"'{name}' must be set in the '{JOB_NAME}' job settings")
    return _settings[name]


AWS_ACCOUNT_ID = _required("aws_account_id")
BUNDLER_LAMBDA_ARN = _required("bundler_lambda_arn")
BATCH_OPERATIONS_ROLE_ARN = _required("batch_operations_role_arn")

# Job manifests and completion reports go under s3://WORK_BUCKET/WORK_PREFIX/.
WORK_BUCKET = _required("work_bucket")
WORK_PREFIX = _settings.get("work_prefix", "dicom-bundling").strip("/")

# The only source buckets jobs may bundle. The bundler Lambda's IAM role should allow the same.
ALLOWED_BUCKETS = set(_settings.get("allowed_buckets", []))

# Records are created with these credentials, not the caller's token: a token can expire long
# before a large job finishes. The caller's permission is checked when the job starts.
INDEXD_URL = _settings.get("indexd_url", "http://indexd-service").rstrip("/")
INDEXD_AUTH = (_settings.get("indexd_user", "gdcapi"), _required("indexd_password"))

ARBORIST_URL = _settings.get("job_requires", {}).get(
    "arborist_url", "http://arborist-service"
)
# What the caller needs to run the job, checked with their token, on top of indexd "create"
# on each authz path of the request. The job reads any prefix of an allowed bucket with its
# own role, so by default only callers who may create records anywhere can run it: the bar
# of the manifest indexing job.
JOB_ACCESS_REQ = _settings.get("job_requires", {}).get("job_access_req") or [
    {"resource": "/sower", "action": {"service": "job", "method": "access"}},
    {"resource": "/programs", "action": {"service": "indexd", "method": "create"}},
]

# Rounds of bundling: the first, plus retries of the series that failed.
MAX_ROUNDS = int(_settings.get("max_rounds", 3))
# Seconds between checks of a running Batch Operations job.
POLL_SECONDS = int(_settings.get("poll_seconds", 30))
