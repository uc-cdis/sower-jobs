"""
Lambda function that S3 Batch Operations calls once per DICOM series.

Each task names one image of a series (see ``aws.write_manifest``). The function zips every
image directly inside that image's folder, and writes the zip next to the folder::

    patient_001/brain_mri/t2/image_001.dcm   (task key)
    patient_001/brain_mri/t2.zip             (bundle written)

The zip is streamed from S3 to S3 with a multipart upload, so neither the images nor the zip
are held in memory or on disk. The MD5 and size of the zip are computed while it is written,
and returned in the task's ``resultString``, which S3 puts in the job's completion report.
The job reads them from there (``aws.read_bundles``) to create the indexd records.

A few DICOM header fields of the series' first image are returned too (see ``DICOM_FIELDS``).

This module needs only boto3 (in the Lambda runtime) and pydicom, so it can be deployed on its
own.
"""

import hashlib
import io
import json
import logging
import posixpath
import shutil
import zipfile
from urllib.parse import unquote_plus

import boto3
from botocore.exceptions import ClientError, HTTPClientError, IncompleteReadError
from botocore.exceptions import ConnectionError as BotoConnectionError
from pydicom.datadict import tag_for_keyword
from pydicom.filereader import read_partial

# Multipart parts must be at least 5 MiB, except the last. 16 MiB parts allow zips up to
# 160 GiB (S3 allows 10,000 parts).
PART_SIZE = 16 * 1024 * 1024
COPY_CHUNK_SIZE = 1024 * 1024

# S3 Batch Operations retries tasks that return TemporaryFailure.
RETRYABLE_S3_ERRORS = {
    "SlowDown",
    "InternalError",
    "ServiceUnavailable",
    "RequestTimeout",
}
# Timeouts and dropped connections, including while reading an image. botocore retries API
# calls itself, but not reads of a response body that is already streaming.
NETWORK_ERRORS = (HTTPClientError, BotoConnectionError, IncompleteReadError)

# Every entry gets this timestamp, so the zip's MD5 depends only on the images' names and
# contents. The S3 LastModified time would change whenever an image is copied.
ZIP_ENTRY_TIME = (1980, 1, 1, 0, 0, 0)

# The only DICOM header fields read, by DICOM keyword, and their names in the result: the
# imaging_file properties in the data dictionary. Headers can hold patient names, birth dates
# and more, so nothing outside this list is ever read out.
DICOM_FIELDS = {
    "PatientID": "patient_id",
    "StudyInstanceUID": "study_instance_uid",
    "SeriesInstanceUID": "series_instance_uid",
    "Modality": "modality",
    "BodyPartExamined": "body_part_examined",
}
# Parsing stops after the last of these tags, which all come early in the header, so the
# first MiB of the first image holds them.
LAST_DICOM_TAG = max(tag_for_keyword(keyword) for keyword in DICOM_FIELDS)
HEADER_BYTES = 1024 * 1024

logger = logging.getLogger(__name__)
s3 = boto3.client("s3")


def series_prefix(image_key: str) -> str:
    """Return the folder of ``image_key``, with a trailing slash."""
    return posixpath.dirname(image_key) + "/"


def bundle_key(series: str) -> str:
    """Return the key of the zip for the series folder ``series`` (which ends in ``/``)."""
    return series.rstrip("/") + ".zip"


class MultipartUploadWriter:
    """
    Write-only file object that uploads to S3 in parts and hashes what it writes.

    ``zipfile`` writes the zip into it. Use ``complete()`` once the zip is closed, or
    ``abort()`` on error, so no unfinished upload is left behind.

    Args:
        bucket (str): Bucket to write to.
        key (str): Key of the object to create.
    """

    def __init__(self, bucket: str, key: str):
        self.bucket = bucket
        self.key = key
        self.md5 = hashlib.md5()
        self.size = 0
        self._buffer = bytearray()
        self._parts = []
        self._upload_id = s3.create_multipart_upload(
            Bucket=bucket, Key=key, ContentType="application/zip"
        )["UploadId"]

    def write(self, data: bytes) -> int:
        """
        Buffer ``data``, uploading a part whenever the buffer holds ``PART_SIZE`` bytes.

        Args:
            data (bytes): Bytes to write.

        Returns:
            int: The number of bytes written.
        """
        self.md5.update(data)
        self.size += len(data)
        self._buffer += data
        while len(self._buffer) >= PART_SIZE:
            self._upload_part(bytes(self._buffer[:PART_SIZE]))
            del self._buffer[:PART_SIZE]
        return len(data)

    def flush(self) -> None:
        """Do nothing: parts are uploaded by ``write`` and ``complete``. ``zipfile`` calls this."""

    def complete(self) -> None:
        """Upload the remaining bytes as the last part and finish the upload."""
        self._upload_part(bytes(self._buffer))
        self._buffer.clear()
        s3.complete_multipart_upload(
            Bucket=self.bucket,
            Key=self.key,
            UploadId=self._upload_id,
            MultipartUpload={"Parts": self._parts},
        )

    def abort(self) -> None:
        """Cancel the upload, so S3 discards the parts already uploaded."""
        s3.abort_multipart_upload(
            Bucket=self.bucket, Key=self.key, UploadId=self._upload_id
        )

    def _upload_part(self, data: bytes) -> None:
        part_number = len(self._parts) + 1
        response = s3.upload_part(
            Bucket=self.bucket,
            Key=self.key,
            UploadId=self._upload_id,
            PartNumber=part_number,
            Body=data,
        )
        self._parts.append({"PartNumber": part_number, "ETag": response["ETag"]})


def list_images(bucket: str, series: str) -> list[dict]:
    """
    Return the objects directly inside the folder ``series``, sorted by key.

    Objects in subfolders, folder placeholders (keys ending in ``/``) and zips are left out.

    Args:
        bucket (str): The bucket.
        series (str): The series folder, ending in ``/``.

    Returns:
        list[dict]: ``ListObjectsV2`` entries (``Key``, ``Size``, ``LastModified``, ...).
    """
    paginator = s3.get_paginator("list_objects_v2")
    images = []
    for page in paginator.paginate(Bucket=bucket, Prefix=series, Delimiter="/"):
        images.extend(
            obj
            for obj in page.get("Contents", [])
            if not obj["Key"].endswith(("/", ".zip"))
        )
    return sorted(images, key=lambda obj: obj["Key"])


def read_dicom_fields(head: bytes) -> dict:
    """
    Return the ``DICOM_FIELDS`` of the DICOM file that starts with ``head``.

    Args:
        head (bytes): The start of the file, up to ``HEADER_BYTES``.

    Returns:
        dict: One entry per ``DICOM_FIELDS`` name. A field is None if the header doesn't have
        it, or has it empty or as anything but a single text value; all are None if ``head``
        isn't DICOM.
    """
    try:
        header = read_partial(
            io.BytesIO(head),
            stop_when=lambda tag, vr, length: tag > LAST_DICOM_TAG,
            specific_tags=[tag_for_keyword(keyword) for keyword in DICOM_FIELDS],
            force=True,
        )
        values = {name: header.get(keyword) for keyword, name in DICOM_FIELDS.items()}
    except Exception:
        # Metadata is extra: a header pydicom can't read must not fail the zip.
        logger.warning("Could not read the DICOM header", exc_info=True)
        values = {}
    # Only single text values: str() of a sequence or list would print whatever it holds.
    return {
        name: values[name].strip() or None
        if isinstance(values.get(name), str)
        else None
        for name in DICOM_FIELDS.values()
    }


def write_bundle(bucket: str, series: str, images: list[dict]) -> dict:
    """
    Stream ``images`` into a deflate-compressed zip next to the series folder.

    Each image is stored under its file name, with a fixed timestamp, so bundling the same
    images again gives the same zip and the same MD5. The ``DICOM_FIELDS`` are read from the
    first image as it is copied.

    Args:
        bucket (str): The bucket holding the images. The zip is written there too.
        series (str): The series folder, ending in ``/``.
        images (list[dict]): The images, as returned by ``list_images``.

    Returns:
        dict: ``{"bundle": key, "md5": hex digest, "size": bytes, "images": count,
        "dicom": fields}``, with ``fields`` from ``read_dicom_fields``.
    """
    key = bundle_key(series)
    dicom = None
    writer = MultipartUploadWriter(bucket, key)
    try:
        # The writer cannot seek, so zipfile writes each entry's sizes after its data.
        with zipfile.ZipFile(writer, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for image in images:
                entry = zipfile.ZipInfo(
                    posixpath.basename(image["Key"]), ZIP_ENTRY_TIME
                )
                entry.compress_type = zipfile.ZIP_DEFLATED
                # Lets zipfile decide whether the entry needs ZIP64 (over 2 GiB).
                entry.file_size = image["Size"]
                body = s3.get_object(Bucket=bucket, Key=image["Key"])["Body"]
                with bundle.open(entry, "w") as dest:
                    if dicom is None:
                        head = body.read(HEADER_BYTES)
                        dest.write(head)
                        dicom = read_dicom_fields(head)
                    shutil.copyfileobj(body, dest, COPY_CHUNK_SIZE)
        writer.complete()
    except BaseException:
        # A failed abort must not hide the original error. Uploads that are never aborted,
        # e.g. when Lambda times out, are removed by the bucket's lifecycle rule.
        try:
            writer.abort()
        except Exception:
            logger.exception("Could not abort the upload of %s", key)
        raise
    return {
        "bundle": key,
        "md5": writer.md5.hexdigest(),
        "size": writer.size,
        "images": len(images),
        "dicom": dicom,
    }


def bundle_task(task: dict) -> dict:
    """
    Bundle the series of one Batch Operations task and return the task's result.

    Args:
        task (dict): One entry of the event's ``tasks`` (invocation schema 2.0).

    Returns:
        dict: ``{"taskId", "resultCode", "resultString"}``. On success ``resultString`` is
        the JSON from ``write_bundle``; otherwise it is the error message.
    """
    bucket = task["s3Bucket"]
    # Manifest keys are URL-encoded (see aws.write_manifest).
    series = series_prefix(unquote_plus(task["s3Key"]))
    try:
        images = list_images(bucket, series)
        if images:
            bundle = write_bundle(bucket, series, images)
            result_code, result = "Succeeded", json.dumps(bundle, ensure_ascii=False)
        else:
            result_code, result = (
                "PermanentFailure",
                f"{series}: no images in the folder",
            )
    except ClientError as exc:
        retryable = exc.response["Error"]["Code"] in RETRYABLE_S3_ERRORS
        result_code = "TemporaryFailure" if retryable else "PermanentFailure"
        result = f"{series}: {exc}"
    except NETWORK_ERRORS as exc:
        result_code, result = "TemporaryFailure", f"{series}: {exc}"
    except Exception as exc:
        result_code, result = "PermanentFailure", f"{series}: {exc}"
    return {"taskId": task["taskId"], "resultCode": result_code, "resultString": result}


def handler(event: dict, context: object) -> dict:
    """
    Lambda entry point for S3 Batch Operations (invocation schema 2.0).

    Args:
        event (dict): The Batch Operations event, with one task per invocation.
        context (object): The Lambda context (unused).

    Returns:
        dict: The response Batch Operations expects, with one result per task.
    """
    return {
        "invocationSchemaVersion": "2.0",
        "treatMissingKeysAs": "PermanentFailure",
        "invocationId": event["invocationId"],
        "results": [bundle_task(task) for task in event["tasks"]],
    }
