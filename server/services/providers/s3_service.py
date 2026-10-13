"""Object storage for uploaded files.

Uploads belong in S3 rather than on the instance. The container's /app/data
volume does not survive a deployment or an instance replacement, so a PDF
written there outlives neither -- while its row in Postgres does, leaving a
document the application believes it has and cannot read.

No credentials appear here or in the environment properties: boto3 resolves
the EC2 instance role on Elastic Beanstalk, and a developer's own profile
locally, so nothing secret has to be configured or rotated.
"""

import logging
import tempfile
from pathlib import Path

import boto3

from server.config import settings

logger = logging.getLogger(__name__)

# Created on first use, never at import. Constructing a client resolves
# credentials and a region, and requiring those to import the module would
# break the test suite and any local run without AWS access.
_client = None


class StorageNotConfigured(RuntimeError):
    """Raised when object storage is used without S3_BUCKET set."""


def get_client():
    """The shared S3 client, created once."""
    global _client

    if _client is None:
        _client = boto3.client("s3")

    return _client


def _require_bucket() -> str:
    if not settings.s3_configured:
        raise StorageNotConfigured(
            "S3_BUCKET is not set; object storage is unavailable."
        )

    return settings.S3_BUCKET


def build_key(user_id: int, filename: str) -> str:
    """Namespace an object by user.

    The per-user prefix keeps one user's objects separate and makes a future
    lifecycle or access policy expressible. It is not a security boundary on
    its own -- ownership is still checked in Postgres before anything is read.
    """
    return f"{settings.S3_PREFIX}/u{user_id}/{filename}"


def upload_file(local_path: Path, key: str) -> str:
    """Store a local file under ``key`` and return the key."""
    bucket = _require_bucket()

    # Encryption is requested explicitly rather than relying on the bucket
    # default, so objects stay encrypted even if that default is changed.
    get_client().upload_file(
        str(local_path),
        bucket,
        key,
        ExtraArgs={"ServerSideEncryption": "AES256"},
    )

    logger.info("Stored object %s", key)

    return key


def download_to_temp(key: str, suffix: str = ".pdf") -> Path:
    """Fetch an object into a temporary file and return its path.

    The caller owns the file and is responsible for deleting it. A temporary
    file is used rather than the upload directory because the local copy is
    needed only for the duration of one request.
    """
    bucket = _require_bucket()

    handle = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    handle.close()

    destination = Path(handle.name)

    get_client().download_file(bucket, key, str(destination))

    return destination


def delete_object(key: str) -> None:
    """Remove an object. Deleting one that is absent is not an error in S3."""
    bucket = _require_bucket()

    get_client().delete_object(Bucket=bucket, Key=key)

    logger.info("Deleted object %s", key)
