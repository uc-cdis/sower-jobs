"""Create indexd records for bundles."""

import posixpath

import requests

from dicom_bundling import config

TIMEOUT_SECONDS = 30


def index_bundle(session: requests.Session, bundle: dict, authz: list[str]) -> str:
    """
    Create an indexd record for one bundle, unless a record already exists for its URL.

    The record is created with the job's indexd credentials (see ``config.INDEXD_AUTH``), with
    the series' DICOM header fields as its ``metadata``. The caller's permission to create
    records under ``authz`` is checked when the job starts. An existing record with a different
    MD5 or authz is reported as a conflict and left for someone to resolve, rather than adding
    a second record for the same URL. A different MD5 means the zip was rebuilt from changed
    images since it was indexed, so the record no longer matches its object.

    Args:
        session (requests.Session): Session to call indexd with.
        bundle (dict): ``{"bucket", "bundle", "md5", "size", "dicom"}``, from
            ``aws.read_bundles``.
        authz (list[str]): Arborist resource paths for the record, e.g.
            ``["/programs/my_program/projects/my_project"]``.

    Returns:
        str: ``"created"``, ``"exists"`` (same MD5 and authz), or ``"conflict"``.

    Raises:
        requests.HTTPError: If indexd rejects a request.
    """
    url = f"s3://{bundle['bucket']}/{bundle['bundle']}"
    existing = session.get(
        f"{config.INDEXD_URL}/index/", params={"url": url}, timeout=TIMEOUT_SECONDS
    )
    existing.raise_for_status()
    records = existing.json()["records"]
    if records:
        same = records[0]["hashes"].get("md5") == bundle["md5"] and set(
            records[0].get("authz") or []
        ) == set(authz)
        return "exists" if same else "conflict"

    created = session.post(
        f"{config.INDEXD_URL}/index/",
        auth=config.INDEXD_AUTH,
        json={
            "form": "object",
            "file_name": posixpath.basename(bundle["bundle"]),
            "size": bundle["size"],
            "hashes": {"md5": bundle["md5"]},
            "urls": [url],
            "authz": authz,
            "metadata": {k: v for k, v in (bundle.get("dicom") or {}).items() if v},
        },
        timeout=TIMEOUT_SECONDS,
    )
    created.raise_for_status()
    return "created"
