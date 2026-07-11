"""b2lib: unified Backblaze B2 client."""

from b2lib.client import B2Client
from b2lib.paths import (
    B2_PREFIX,
    build_b2_uri,
    extract_b2_bucket,
    is_b2_path,
    strip_b2_prefix,
)

__all__ = [
    "B2Client",
    "B2_PREFIX",
    "build_b2_uri",
    "extract_b2_bucket",
    "is_b2_path",
    "strip_b2_prefix",
]

__version__ = "0.1.0"
