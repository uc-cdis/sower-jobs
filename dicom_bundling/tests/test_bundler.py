"""Tests for the bundler Lambda, against moto S3."""

import hashlib
import io
import json
import os
import zipfile
from urllib.parse import quote

import pydicom
from botocore.exceptions import ClientError, ReadTimeoutError
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

from dicom_bundling import bundler


def run_task(key, bucket="images"):
    """Invoke the handler with one task for ``key`` and return the task's result."""
    event = {
        "invocationSchemaVersion": "2.0",
        "invocationId": "inv-1",
        "job": {"id": "job-1", "userArguments": {}},
        "tasks": [
            {"taskId": "task-1", "s3Bucket": bucket, "s3Key": quote(key, safe="/")}
        ],
    }
    response = bundler.handler(event, None)
    assert response["invocationId"] == "inv-1"
    [result] = response["results"]
    assert result["taskId"] == "task-1"
    return result


def read_zip(s3, key):
    """Return the zip's raw bytes and its entries' contents."""
    data = s3.get_object(Bucket="images", Key=key)["Body"].read()
    with zipfile.ZipFile(io.BytesIO(data)) as bundle:
        return data, {name: bundle.read(name) for name in bundle.namelist()}


def test_bundles_series_next_to_its_folder_with_md5_and_size(s3, put_series):
    """Only the folder's direct images are zipped; the result has the zip's real MD5 and size."""
    images = put_series(
        [
            "data/patient_001/mri/series_1/img2.dcm",
            "data/patient_001/mri/series_1/img1.dcm",
            "data/patient_001/mri/series_1/img3.dcm",
        ],
    )
    put_series(
        [
            "data/patient_001/mri/series_1/nested/other.dcm",
            "data/patient_001/mri/series_1/old.zip",
            "data/patient_001/mri/s2/x",
        ]
    )

    result = run_task("data/patient_001/mri/series_1/img2.dcm")

    assert result["resultCode"] == "Succeeded", result
    data, entries = read_zip(s3, "data/patient_001/mri/series_1.zip")
    assert list(entries) == ["img1.dcm", "img2.dcm", "img3.dcm"]
    assert entries == {key.rsplit("/", 1)[1]: body for key, body in images.items()}
    assert json.loads(result["resultString"]) == {
        "bundle": "data/patient_001/mri/series_1.zip",
        "md5": hashlib.md5(data).hexdigest(),
        "size": len(data),
        "images": 3,
        "dicom": dict.fromkeys(
            bundler.DICOM_FIELDS.values()
        ),  # these images aren't DICOM
    }


def test_rebundling_gives_the_same_md5(s3, put_series):
    """The MD5 depends only on image names and contents, not on when images were written."""
    put_series(["p/s/se/a.dcm", "p/s/se/b.dcm"])
    first = json.loads(run_task("p/s/se/a.dcm")["resultString"])
    put_series(["p/s/se/a.dcm", "p/s/se/b.dcm"])  # same contents, new LastModified
    second = json.loads(run_task("p/s/se/b.dcm")["resultString"])
    assert first == second
    data, _ = read_zip(s3, "p/s/se.zip")
    with zipfile.ZipFile(io.BytesIO(data)) as bundle:
        assert {entry.date_time for entry in bundle.infolist()} == {
            bundler.ZIP_ENTRY_TIME
        }


def test_large_bundle_is_uploaded_in_several_parts(s3, monkeypatch):
    """A zip bigger than one part is uploaded in parts, and its MD5 is still correct."""
    monkeypatch.setattr(bundler, "PART_SIZE", 5 * 1024 * 1024)
    s3.put_object(
        Bucket="images", Key="p/s/se/big.dcm", Body=os.urandom(12 * 1024 * 1024)
    )

    result = run_task("p/s/se/big.dcm")

    assert result["resultCode"] == "Succeeded", result
    head = s3.head_object(Bucket="images", Key="p/s/se.zip")
    assert head["ETag"].endswith('-3"')  # three parts
    data, _ = read_zip(s3, "p/s/se.zip")
    assert json.loads(result["resultString"])["md5"] == hashlib.md5(data).hexdigest()


def test_keys_with_spaces_and_plus_signs(s3, put_series):
    """URL-encoded task keys with spaces and plus signs are decoded correctly."""
    put_series(["case 1/mri+contrast/series 1/img 1.dcm"])
    result = run_task("case 1/mri+contrast/series 1/img 1.dcm")
    assert result["resultCode"] == "Succeeded", result
    _, entries = read_zip(s3, "case 1/mri+contrast/series 1.zip")
    assert list(entries) == ["img 1.dcm"]


def test_missing_bucket_is_a_permanent_failure(s3):
    """Errors that retrying cannot fix fail the task permanently."""
    result = run_task("p/s/se/a.dcm", bucket="no-such-bucket")
    assert result["resultCode"] == "PermanentFailure"
    assert "NoSuchBucket" in result["resultString"]


def test_throttling_is_a_temporary_failure_and_leaves_no_upload(
    s3, put_series, monkeypatch
):
    """Throttling is retried, and the unfinished upload is aborted."""
    put_series(["p/s/se/a.dcm"])

    def slow_down(**kwargs):
        raise ClientError(
            {"Error": {"Code": "SlowDown", "Message": "slow"}}, "GetObject"
        )

    monkeypatch.setattr(s3, "get_object", slow_down)

    result = run_task("p/s/se/a.dcm")

    assert result["resultCode"] == "TemporaryFailure"
    assert "Uploads" not in s3.list_multipart_uploads(Bucket="images")
    assert "Contents" not in s3.list_objects_v2(Bucket="images", Prefix="p/s/se.zip")


def test_empty_folder_is_a_permanent_failure(s3):
    """A folder emptied after listing gives no zip, rather than an empty one."""
    result = run_task("p/s/se/deleted.dcm")
    assert result == {
        "taskId": "task-1",
        "resultCode": "PermanentFailure",
        "resultString": "p/s/se/: no images in the folder",
    }
    assert "Contents" not in s3.list_objects_v2(Bucket="images", Prefix="p/s/se.zip")


def test_read_timeout_is_a_temporary_failure(s3, put_series, monkeypatch):
    """Network errors while streaming an image are retried."""
    put_series(["p/s/se/a.dcm"])

    def time_out(**kwargs):
        raise ReadTimeoutError(endpoint_url="https://s3")

    monkeypatch.setattr(s3, "get_object", time_out)
    assert run_task("p/s/se/a.dcm")["resultCode"] == "TemporaryFailure"


def test_failed_abort_does_not_hide_the_original_error(s3, put_series, monkeypatch):
    """If aborting the upload fails too, the task still reports the original error."""
    put_series(["p/s/se/a.dcm"])

    def fail(code):
        def raise_error(**kwargs):
            raise ClientError({"Error": {"Code": code, "Message": code}}, "Op")

        return raise_error

    monkeypatch.setattr(s3, "get_object", fail("SlowDown"))
    monkeypatch.setattr(s3, "abort_multipart_upload", fail("AccessDenied"))

    result = run_task("p/s/se/a.dcm")

    assert result["resultCode"] == "TemporaryFailure"
    assert "SlowDown" in result["resultString"]


def test_reads_only_the_allow_listed_dicom_fields(s3, dicom_file):
    """The first image's allow-listed header fields are returned; other fields never are."""
    header = {
        "PatientID": "patient_001",
        "PatientName": "Doe^Jane",
        "PatientBirthDate": "19700101",
        "StudyInstanceUID": "1.2.3",
        "SeriesInstanceUID": "1.2.3.4",
        "Modality": "MR",
    }
    first = dicom_file(**header)
    s3.put_object(Bucket="images", Key="p/s/se/a.dcm", Body=first)
    s3.put_object(Bucket="images", Key="p/s/se/b.dcm", Body=dicom_file(Modality="CT"))

    result = run_task("p/s/se/b.dcm")

    assert result["resultCode"] == "Succeeded", result
    assert json.loads(result["resultString"])["dicom"] == {
        "patient_id": "patient_001",
        "study_instance_uid": "1.2.3",
        "series_instance_uid": "1.2.3.4",
        "modality": "MR",
        "body_part_examined": None,
    }
    assert "Doe" not in result["resultString"] and "1970" not in result["resultString"]
    _, entries = read_zip(s3, "p/s/se.zip")
    assert entries["a.dcm"] == first  # reading the header doesn't change what's zipped


def test_dicom_fields_are_read_from_the_start_of_a_large_image(
    s3, dicom_file, monkeypatch
):
    """Only the first HEADER_BYTES are parsed, and the whole image is still zipped."""
    monkeypatch.setattr(bundler, "HEADER_BYTES", 4096)
    image = dicom_file(pixel_bytes=3 * 1024 * 1024, Modality="MG")
    s3.put_object(Bucket="images", Key="p/s/se/a.dcm", Body=image)

    result = run_task("p/s/se/a.dcm")

    assert json.loads(result["resultString"])["dicom"]["modality"] == "MG"
    _, entries = read_zip(s3, "p/s/se.zip")
    assert entries["a.dcm"] == image


def test_dicom_fields_found_past_a_long_sequence_cut_off_by_header_bytes(
    s3, dicom_file, monkeypatch
):
    """Parsing stops after the allow-listed tags, so a long sequence after them doesn't matter."""
    monkeypatch.setattr(bundler, "HEADER_BYTES", 4096)
    frames = Dataset()
    frames.add_new(0x00291010, "OB", bytes(20_000))
    header = pydicom.dcmread(io.BytesIO(dicom_file(Modality="MG")))
    header.PerFrameFunctionalGroupsSequence = Sequence([frames])
    # As in real multi-frame images: the cut-off then can't be skipped by its length.
    header["PerFrameFunctionalGroupsSequence"].is_undefined_length = True
    frames.is_undefined_length_sequence_item = True
    data = io.BytesIO()
    header.save_as(data)
    s3.put_object(Bucket="images", Key="p/s/se/a.dcm", Body=data.getvalue())

    result = run_task("p/s/se/a.dcm")

    assert json.loads(result["resultString"])["dicom"]["modality"] == "MG"


def test_only_single_text_values_are_returned(s3, dicom_file):
    """Empty values, lists, and sequences where text belongs are None; their content never leaks."""
    leak = Dataset()
    leak.PatientName = "Doe^Jane"
    image = dicom_file(Modality="MR\\CT", BodyPartExamined="", StudyInstanceUID="1.2.3")
    with io.BytesIO(image) as data:
        header = pydicom.dcmread(data)
    header.add_new(0x00100020, "SQ", Sequence([leak]))  # PatientID, wrongly a sequence
    data = io.BytesIO()
    header.save_as(data)
    s3.put_object(Bucket="images", Key="p/s/se/a.dcm", Body=data.getvalue())

    result = run_task("p/s/se/a.dcm")

    assert json.loads(result["resultString"])["dicom"] == {
        "patient_id": None,
        "study_instance_uid": "1.2.3",
        "series_instance_uid": None,
        "modality": None,
        "body_part_examined": None,
    }
    assert "Doe" not in result["resultString"]
