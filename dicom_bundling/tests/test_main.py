"""Tests for the job's flow. AWS and indexd calls are replaced; Arborist is a local HTTP server."""

import json

import pytest

from dicom_bundling import aws, config, main

KEYS = ["p1/mri/se1/a.dcm", "p1/mri/se2/a.dcm", "p2/ct/se1/a.dcm"]
AUTHZ = ["/programs/my_program/projects/my_project"]


class FakeAws:
    """
    Stands in for the AWS and indexd calls.

    ``zipped`` lists, per round, the series that get a zip. ``indexed`` gets each zip that is
    indexed; ``index_statuses`` says which zips' records aren't ``"created"``.
    """

    def __init__(self, monkeypatch, zipped, statuses=("Active", "Complete")):
        self.zipped = list(zipped)
        self.statuses = statuses
        self.manifests = []
        self.polls = []
        self.indexed = []
        self.index_statuses = {}
        monkeypatch.setattr(aws, "write_manifest", self.write_manifest)
        monkeypatch.setattr(aws, "create_bundle_job", self.create_bundle_job)
        monkeypatch.setattr(aws, "job_status", self.job_status)
        monkeypatch.setattr(aws, "read_bundles", self.read_bundles)
        monkeypatch.setattr(main, "index_bundle", self.index_bundle)

    def write_manifest(self, bucket, image_keys):
        self.manifests.append(list(image_keys))
        return "arn", "etag"

    def create_bundle_job(self, manifest_arn, manifest_etag, description):
        return f"job-{len(self.manifests)}"

    def job_status(self, job_id):
        self.polls.append(job_id)
        polls = self.polls.count(job_id)
        return self.statuses[min(polls, len(self.statuses)) - 1], []

    def read_bundles(self, job_id):
        series = self.zipped.pop(0)
        return [
            {"bucket": "images", "bundle": s.rstrip("/") + ".zip", "md5": "m"}
            for s in series
        ]

    def index_bundle(self, session, bundle, authz):
        self.indexed.append(bundle["bundle"])
        return self.index_statuses.get(bundle["bundle"], "created")


def test_failed_series_are_retried_until_every_series_has_a_zip(monkeypatch):
    """Each round only bundles the series still without a zip, and waits for its job."""
    fake = FakeAws(monkeypatch, zipped=[["p1/mri/se1/", "p2/ct/se1/"], ["p1/mri/se2/"]])

    summary = main.bundle_and_index("images", KEYS, AUTHZ)

    assert fake.manifests == [KEYS, ["p1/mri/se2/a.dcm"]]
    assert fake.polls == ["job-1", "job-1", "job-2", "job-2"]
    assert fake.indexed == ["p1/mri/se1.zip", "p2/ct/se1.zip", "p1/mri/se2.zip"]
    assert summary == {"created": 3, "exists": 0, "conflicts": [], "not_bundled": []}


def test_retrying_stops_after_a_round_without_progress(monkeypatch):
    """Series that fail again in a round where nothing got zipped are reported, not retried."""
    fake = FakeAws(monkeypatch, zipped=[["p1/mri/se1/"], []])

    summary = main.bundle_and_index("images", KEYS, AUTHZ)

    assert len(fake.manifests) == 2
    assert summary["not_bundled"] == ["p1/mri/se2/", "p2/ct/se1/"]


def test_retrying_stops_after_max_rounds(monkeypatch):
    """No more than MAX_ROUNDS Batch Operations jobs are started."""
    monkeypatch.setattr(config, "MAX_ROUNDS", 1)
    fake = FakeAws(monkeypatch, zipped=[["p1/mri/se1/"]])

    summary = main.bundle_and_index("images", KEYS, AUTHZ)

    assert len(fake.manifests) == 1
    assert len(summary["not_bundled"]) == 2


def test_an_error_keeps_the_counts_so_far(monkeypatch):
    """If indexing fails, the records already created are counted, next to the error."""
    fake = FakeAws(monkeypatch, zipped=[["p1/mri/se1/", "p1/mri/se2/"]])
    index_bundle = fake.index_bundle

    def fail_on_second(session, bundle, authz):
        if "se2" in bundle["bundle"]:
            raise RuntimeError("indexd is down")
        return index_bundle(session, bundle, authz)

    monkeypatch.setattr(main, "index_bundle", fail_on_second)

    summary = main.bundle_and_index("images", KEYS, AUTHZ)

    assert summary["created"] == 1
    assert summary["error"] == "RuntimeError: indexd is down"
    assert summary["not_bundled"] == ["p1/mri/se2/", "p2/ct/se1/"]


@pytest.fixture
def run_job(monkeypatch, capsys):
    """Return a function that runs the job with ``request`` as input and returns its output."""

    def run(request, allowed=True):
        monkeypatch.setenv("INPUT_DATA", json.dumps(request))
        monkeypatch.setenv("ACCESS_TOKEN", "user-token")
        monkeypatch.setattr(main, "may_run", lambda token, authz: allowed)
        main.main()
        [out] = [
            line
            for line in capsys.readouterr().out.splitlines()
            if line.startswith("[out]")
        ]
        return json.loads(out.removeprefix("[out] "))

    return run


def test_job_outputs_a_summary(monkeypatch, run_job):
    """The output counts the records, and lists the conflicts and the series without a zip."""
    fake = FakeAws(monkeypatch, zipped=[["p1/mri/se1/", "p1/mri/se2/", "p2/ct/se1/"]])
    fake.index_statuses = {"p1/mri/se2.zip": "exists", "p2/ct/se1.zip": "conflict"}
    monkeypatch.setattr(aws, "find_series", lambda bucket, prefix, pattern: (KEYS, 0))

    output = run_job({"bucket": "images", "authz": AUTHZ})

    assert output == {
        "created": 1,
        "exists": 1,
        "conflicts": ["s3://images/p2/ct/se1.zip"],
        "not_bundled": [],
    }


def test_series_without_a_zip_are_listed(monkeypatch, run_job):
    """Series that got no zip in any round are listed in the output."""
    FakeAws(monkeypatch, zipped=[["p1/mri/se1/", "p1/mri/se2/"], []])
    monkeypatch.setattr(aws, "find_series", lambda bucket, prefix, pattern: (KEYS, 0))

    assert run_job({"bucket": "images", "authz": AUTHZ})["not_bundled"] == [
        "p2/ct/se1/"
    ]


@pytest.mark.parametrize(
    "request_, allowed, error",
    [
        ({"bucket": "other", "authz": AUTHZ}, True, "Bucket other is not allowed"),
        ({"bucket": "images", "authz": []}, True, "authz must be a non-empty list"),
        ({"bucket": "images", "authz": "/a"}, True, "authz must be a non-empty list"),
        (
            {"bucket": "images", "authz": AUTHZ, "series_pattern": "*//*"},
            True,
            "Invalid",
        ),
        ({"bucket": "images", "authz": AUTHZ}, False, "Not allowed to run this job"),
    ],
)
def test_refused_requests_start_nothing(monkeypatch, run_job, request_, allowed, error):
    """Bad requests, and callers without permission, fail before anything is listed or started."""
    monkeypatch.setattr(
        aws, "find_series", lambda *args: pytest.fail("listed the bucket")
    )
    assert run_job(request_, allowed)["error"].startswith(error)


def test_unexpected_errors_are_output(monkeypatch, run_job):
    """A crash still ends with an output, rather than a failed pod that Kubernetes reruns."""

    def find_series(*args):
        raise RuntimeError("S3 is down")

    monkeypatch.setattr(aws, "find_series", find_series)
    assert run_job({"bucket": "images", "authz": AUTHZ}) == {
        "error": "RuntimeError: S3 is down"
    }


def test_may_run_asks_arborist_for_the_job_and_each_authz_path(httpserver, monkeypatch):
    """By default the caller needs /sower access, indexd create on /programs and each path."""
    monkeypatch.setattr(config, "ARBORIST_URL", httpserver.url_for("/"))
    expected = {
        "user": {"token": "user-token"},
        "requests": [
            {"resource": "/sower", "action": {"service": "job", "method": "access"}},
            {
                "resource": "/programs",
                "action": {"service": "indexd", "method": "create"},
            },
            {
                "resource": "/programs/a",
                "action": {"service": "indexd", "method": "create"},
            },
            {
                "resource": "/programs/b",
                "action": {"service": "indexd", "method": "create"},
            },
        ],
    }
    httpserver.expect_ordered_request(
        "/auth/request", method="POST", json=expected
    ).respond_with_json({"auth": True})
    httpserver.expect_ordered_request("/auth/request", method="POST").respond_with_json(
        {"auth": False}
    )
    httpserver.expect_ordered_request("/auth/request", method="POST").respond_with_data(
        "bad token", status=401
    )

    assert main.may_run("user-token", ["/programs/a", "/programs/b"]) is True
    assert main.may_run("user-token", ["/programs/a"]) is False
    assert main.may_run("user-token", ["/programs/a"]) is False
