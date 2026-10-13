"""Object storage behaviour, with the AWS client replaced by a fake.

Nothing here reaches the network, resolves credentials or needs a bucket: the
point is that the module's contract -- key layout, encryption, and refusing to
act when unconfigured -- holds without an AWS account.
"""

from pathlib import Path

import pytest

from server.config import settings
from server.services.providers import s3_service


class FakeS3Client:
    """Records calls, and writes a known payload on download."""

    def __init__(self, payload: bytes = b"%PDF-1.4 fake"):
        self.payload = payload
        self.uploads = []
        self.downloads = []
        self.deletes = []

    def upload_file(self, local_path, bucket, key, ExtraArgs=None):  # noqa: N803
        self.uploads.append((local_path, bucket, key, ExtraArgs))

    def download_file(self, bucket, key, destination):
        self.downloads.append((bucket, key, destination))
        Path(destination).write_bytes(self.payload)

    def delete_object(self, Bucket, Key):  # noqa: N803
        self.deletes.append((Bucket, Key))


@pytest.fixture
def fake_client(monkeypatch):
    client = FakeS3Client()

    monkeypatch.setattr(settings, "S3_BUCKET", "test-bucket")
    monkeypatch.setattr(settings, "S3_PREFIX", "uploads")
    monkeypatch.setattr(s3_service, "_client", client)

    return client


@pytest.fixture
def unconfigured(monkeypatch):
    monkeypatch.setattr(settings, "S3_BUCKET", None)


# ------------------------------------------------------------------ keys


def test_build_key_namespaces_by_user(fake_client):
    assert s3_service.build_key(7, "report.pdf") == "uploads/u7/report.pdf"


def test_build_key_follows_the_configured_prefix(fake_client, monkeypatch):
    monkeypatch.setattr(settings, "S3_PREFIX", "docs")

    assert s3_service.build_key(1, "a.pdf") == "docs/u1/a.pdf"


# ---------------------------------------------------------------- upload


def test_upload_sends_the_bucket_key_and_encryption(fake_client, tmp_path):
    source = tmp_path / "report.pdf"
    source.write_bytes(b"%PDF-1.4")

    returned = s3_service.upload_file(source, "uploads/u7/report.pdf")

    assert returned == "uploads/u7/report.pdf"

    local_path, bucket, key, extra = fake_client.uploads[0]
    assert local_path == str(source)
    assert bucket == "test-bucket"
    assert key == "uploads/u7/report.pdf"
    # Explicit encryption, not inherited from the bucket default.
    assert extra == {"ServerSideEncryption": "AES256"}


# -------------------------------------------------------------- download


def test_download_writes_a_temporary_file_the_caller_owns(fake_client):
    destination = s3_service.download_to_temp("uploads/u7/report.pdf")

    try:
        assert destination.exists()
        assert destination.read_bytes() == fake_client.payload
        assert destination.suffix == ".pdf"

        bucket, key, path = fake_client.downloads[0]
        assert (bucket, key) == ("test-bucket", "uploads/u7/report.pdf")
        assert path == str(destination)
    finally:
        destination.unlink(missing_ok=True)


# ---------------------------------------------------------------- delete


def test_delete_passes_the_bucket_and_key(fake_client):
    s3_service.delete_object("uploads/u7/report.pdf")

    assert fake_client.deletes == [("test-bucket", "uploads/u7/report.pdf")]


# -------------------------------------------------- missing configuration


@pytest.mark.parametrize(
    "call",
    [
        lambda: s3_service.upload_file(Path("x.pdf"), "k"),
        lambda: s3_service.download_to_temp("k"),
        lambda: s3_service.delete_object("k"),
    ],
)
def test_operations_refuse_to_run_without_a_bucket(unconfigured, call):
    """Better a clear error than a confusing boto3 failure deep in a request."""

    with pytest.raises(s3_service.StorageNotConfigured):
        call()
