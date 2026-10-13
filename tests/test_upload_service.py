"""Saving an uploaded PDF, with S3 mocked.

Covers both deployments: S3_BUCKET unset (development, tests) must behave as it
always did, and S3_BUCKET set must also store the object durably, because the
container's volume does not survive a deployment.
"""

import io

import pytest

from server.config import settings
from server.services.providers import s3_service
from server.services.rag import upload_service


class FakeUpload:
    """Stands in for FastAPI's UploadFile: a name and a readable stream."""

    def __init__(self, filename, payload=b"%PDF-1.4 fake"):
        self.filename = filename
        self.file = io.BytesIO(payload)


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    """Redirect writes away from the developer's data/uploads."""
    monkeypatch.setattr(upload_service, "UPLOAD_FOLDER", tmp_path)

    return tmp_path


@pytest.fixture
def stored_keys(monkeypatch):
    """Capture what would have been sent to S3."""
    calls = []

    def fake_upload(local_path, key):
        calls.append((local_path, key))
        return key

    monkeypatch.setattr(settings, "S3_BUCKET", "test-bucket")
    monkeypatch.setattr(settings, "S3_PREFIX", "uploads")
    monkeypatch.setattr(s3_service, "upload_file", fake_upload)

    return calls


def test_without_s3_the_file_is_saved_locally_and_no_key_is_returned(
    uploads, monkeypatch
):
    monkeypatch.setattr(settings, "S3_BUCKET", None)

    path, display_name, s3_key = upload_service.save_uploaded_file(
        FakeUpload("report.pdf"), user_id=7
    )

    assert s3_key is None
    assert path.exists()
    assert path.parent == uploads
    assert display_name == "report.pdf"


def test_with_s3_the_object_is_stored_and_the_key_returned(uploads, stored_keys):
    path, display_name, s3_key = upload_service.save_uploaded_file(
        FakeUpload("report.pdf"), user_id=7
    )

    assert s3_key == f"uploads/u7/{path.name}"
    assert stored_keys == [(path, s3_key)]

    # The local copy is still written: ingestion reads the file from disk.
    assert path.exists()
    assert display_name == "report.pdf"


def test_a_storage_failure_fails_the_upload(uploads, monkeypatch):
    """Better a visible error than a document that vanishes on the next deploy."""

    def explode(local_path, key):
        raise RuntimeError("s3 unavailable")

    monkeypatch.setattr(settings, "S3_BUCKET", "test-bucket")
    monkeypatch.setattr(s3_service, "upload_file", explode)

    with pytest.raises(RuntimeError):
        upload_service.save_uploaded_file(FakeUpload("report.pdf"), user_id=7)


def test_the_key_is_namespaced_by_user(uploads, stored_keys):
    _, _, first = upload_service.save_uploaded_file(
        FakeUpload("report.pdf"), user_id=1
    )
    _, _, second = upload_service.save_uploaded_file(
        FakeUpload("report.pdf"), user_id=2
    )

    assert first.startswith("uploads/u1/")
    assert second.startswith("uploads/u2/")
    assert first != second


# ------------------------------------------------- pre-existing behaviour


@pytest.mark.parametrize(
    "supplied, expected",
    [
        ("../../server/main.py", "main.py"),
        (r"..\..\server\main.py", "main.py"),
        ("/etc/passwd", "passwd"),
        ("...", "document.pdf"),
        ("", "document.pdf"),
    ],
)
def test_hostile_filenames_stay_inside_the_upload_directory(
    uploads, monkeypatch, supplied, expected
):
    """The traversal fix: a client-supplied name never decides the path."""
    monkeypatch.setattr(settings, "S3_BUCKET", None)

    path, display_name, _ = upload_service.save_uploaded_file(
        FakeUpload(supplied), user_id=3
    )

    assert path.resolve().parent == uploads.resolve()
    assert display_name == expected
    assert path.name.startswith("u3_")
