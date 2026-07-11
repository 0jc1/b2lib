"""Helpers for working with ``b2://<bucket>/<key>`` URIs.

The convention: databases store each file's location as a full
``b2://<bucket>/<key>`` URI so the bucket that actually holds the object
travels with the path, independent of whatever default bucket is
currently configured. These helpers parse and build those URIs.
"""

B2_PREFIX = "b2://"


def is_b2_path(file_path: str) -> bool:
    """Check if a file path refers to B2 cloud storage."""
    return file_path.startswith(B2_PREFIX)


def build_b2_uri(bucket_name: str, key: str) -> str:
    """Build a ``b2://<bucket>/<key>`` URI from a bucket name and key."""
    return f"{B2_PREFIX}{bucket_name}/{key.lstrip('/')}"


def strip_b2_prefix(file_path: str, bucket_name: str) -> str:
    """
    Strip the ``b2://<bucket>/`` prefix from a B2 path.
    Returns the relative file name (key) within the bucket.

    Examples:
        'b2://autovod1/downloads/1/video.mp4' -> 'downloads/1/video.mp4'
        'downloads/1/video.mp4'               -> 'downloads/1/video.mp4'
    """
    full_prefix = f"{B2_PREFIX}{bucket_name}/"
    if file_path.startswith(full_prefix):
        return file_path[len(full_prefix) :]
    elif file_path.startswith(B2_PREFIX):
        # Handle case where bucket name might differ
        parts = file_path[len(B2_PREFIX) :].split("/", 1)
        return parts[1] if len(parts) > 1 else file_path
    return file_path


def extract_b2_bucket(file_path: str) -> str | None:
    """Extract the bucket name from a ``b2://`` URI, or None for non-B2 paths.

    A path like ``b2://autovod1/downloads/1/foo.mp4`` is the source of
    truth for *which* bucket holds that object, independent of the
    currently configured default bucket. Callers use this to route reads
    to the original bucket so files don't disappear when the default
    bucket name changes (e.g. dev -> prod cutover, or recovering from a
    misconfigured worker that wrote to the wrong bucket).

    Examples:
        'b2://autovod1/downloads/1/video.mp4'   -> 'autovod1'
        'b2://autovod-prod/clips/1/c.mp4'       -> 'autovod-prod'
        'storage/vods/1/video.mp4'              -> None
        'downloads/1/video.mp4'                 -> None
    """
    if not file_path.startswith(B2_PREFIX):
        return None
    rest = file_path[len(B2_PREFIX) :]
    bucket = rest.split("/", 1)[0]
    return bucket or None
