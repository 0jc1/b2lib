"""Unified Backblaze B2 client.

Combines upload (with retries), download, deletion, existence checks and
authorized-URL generation into a single class. Credentials are passed
explicitly -- the library has no dependency on any application config.

Bucket resolution
-----------------
File locations are stored as ``b2://<bucket>/<key>`` URIs. That bucket
name is the source of truth for *where* the object lives -- independent
of whatever default bucket the client was constructed with. Read
operations (existence checks, download URLs, downloads, deletes by path)
extract the bucket from the path and address that bucket directly.
Uploads always go to the configured default bucket since new objects
need a destination.

This avoids the failure mode where flipping the configured bucket
(dev/prod cutover, or fixing a mis-environed worker) makes every
previously-stored row 404 even though the underlying object is still
present in its original bucket.
"""

import logging
import os
import tempfile
import time
from typing import Any, Optional

from b2sdk.v2 import B2Api, Bucket, InMemoryAccountInfo

from b2lib.paths import build_b2_uri, extract_b2_bucket, strip_b2_prefix

logger = logging.getLogger("b2lib")

DEFAULT_MAX_UPLOAD_RETRIES = 3
DEFAULT_RETRY_DELAY_SECONDS = 10


class B2Client:
    """Client for interacting with Backblaze B2.

    Args:
        key_id: B2 application key ID.
        application_key: B2 application key.
        bucket_name: Default bucket for uploads and relative-key reads.
        realm: B2 realm to authorize against (default "production").
    """

    def __init__(
        self,
        key_id: str,
        application_key: str,
        bucket_name: str,
        realm: str = "production",
    ):
        if not key_id or not application_key:
            raise ValueError("B2 credentials (key_id, application_key) are required")
        if not bucket_name:
            raise ValueError("bucket_name is required")

        self._key_id = key_id
        self._application_key = application_key
        self._realm = realm
        self.bucket_name = bucket_name

        # Cache of `Bucket` SDK objects keyed by bucket name. Populated
        # lazily by `_resolve_bucket` when a path references a bucket
        # other than the default. Keeps subsequent reads to the same
        # alternate bucket from re-authenticating against the B2 API.
        self._bucket_cache: dict[str, Bucket] = {}

        try:
            # Single upload worker reduces threading; avoids "cannot schedule
            # new futures after interpreter shutdown" when the process gets
            # SIGTERM during upload (Python 3.9+ shuts down ThreadPoolExecutor
            # early).
            self.b2_api = B2Api(InMemoryAccountInfo(), max_upload_workers=1)
            self.b2_api.authorize_account(realm, key_id, application_key)
            self.bucket = self.b2_api.get_bucket_by_name(bucket_name)
            self._bucket_cache[bucket_name] = self.bucket
            logger.info(f"B2Client connected to default bucket: {bucket_name}")
        except Exception as e:
            logger.error(f"Error initializing B2Client: {e}", exc_info=True)
            raise

    # ==================== Path Helpers ====================

    def parse_file_path(self, file_path: str) -> str:
        """
        Strip any ``b2://<bucket>/`` prefix from *file_path*.
        Returns the relative key within the bucket.

        Note: this strips the prefix regardless of which bucket appears
        in the URI. To address the *correct* bucket for a given key,
        pair this with `_resolve_bucket(file_path)`.
        """
        return strip_b2_prefix(file_path, self.bucket_name)

    def _resolve_bucket(self, file_path: str) -> Bucket:
        """Return the SDK ``Bucket`` object that actually holds *file_path*.

        - For ``b2://<bucket>/<key>`` paths, look up that bucket (cached).
        - For relative keys (no ``b2://`` prefix), use the configured
          default bucket.
        - If the SDK lookup fails (key revoked, bucket renamed, etc.),
          log and fall back to the default so we still attempt the read.
        """
        bucket_name = extract_b2_bucket(file_path) or self.bucket_name
        if bucket_name == self.bucket_name:
            return self.bucket

        cached = self._bucket_cache.get(bucket_name)
        if cached is not None:
            return cached

        try:
            bucket = self.b2_api.get_bucket_by_name(bucket_name)
            self._bucket_cache[bucket_name] = bucket
            logger.info(f"B2Client resolved alternate bucket: {bucket_name}")
            return bucket
        except Exception as e:
            logger.error(
                f"Could not resolve B2 bucket '{bucket_name}' for path "
                f"{file_path}: {e}. Falling back to default '{self.bucket_name}'.",
                exc_info=True,
            )
            return self.bucket

    def _create_upload_bucket(self) -> Bucket:
        """Create an isolated B2Api + bucket for a single upload.

        Large-file (multipart) uploads spawn internal SDK threads that
        share the B2Api's auth-token pool, causing
        ``UploadTokenUsedConcurrently`` errors when any other operation
        touches the same pool from a different thread. A dedicated,
        short-lived instance with its own token pool prevents this.
        """
        api = B2Api(InMemoryAccountInfo(), max_upload_workers=1)
        api.authorize_account(self._realm, self._key_id, self._application_key)
        return api.get_bucket_by_name(self.bucket_name)

    # ==================== URL Generation ====================

    def get_download_url(self, file_path: str) -> str:
        """
        Get a basic (unauthorized) download URL for a file in B2.
        Note: this will not work for private buckets.

        Args:
            file_path: File path in B2 (full b2:// URI or relative key)

        Returns:
            Download URL
        """
        file_name = self.parse_file_path(file_path)
        bucket = self._resolve_bucket(file_path)
        return bucket.get_download_url(file_name)

    def get_authorized_download_url(self, file_path: str, duration: int = 86400) -> str:
        """
        Generate a download URL authorized with the account auth token.

        Note: the account token grants access to everything the
        application key can reach, and its lifetime is managed by the
        SDK (not *duration*). Prefer `get_scoped_download_url` when the
        URL is handed to third parties.

        Args:
            file_path: File path in B2 (full b2:// URI or relative key)
            duration: Kept for call-site compatibility; not enforced

        Returns:
            Full download URL with authorization token
        """
        file_name = self.parse_file_path(file_path)
        bucket = self._resolve_bucket(file_path)

        try:
            download_url = bucket.get_download_url(file_name)

            try:
                auth_token = self.b2_api.account_info.get_account_auth_token()
                if auth_token:
                    return f"{download_url}?Authorization={auth_token}"
            except Exception as e:
                logger.error(f"Could not get auth token: {e}", exc_info=True)

            return download_url

        except Exception as e:
            logger.error(f"Error generating download URL: {e}", exc_info=True)
            raise

    def get_scoped_download_url(
        self, file_path: str, valid_duration_seconds: int = 3600 * 2
    ) -> str:
        """
        Get a download URL authorized with a per-file scoped token.

        Args:
            file_path: File path in B2 (full b2:// URI or relative key)
            valid_duration_seconds: How long the URL should be valid
                (default: 2 hours)

        Returns:
            Authorized download URL
        """
        file_name = self.parse_file_path(file_path)
        bucket = self._resolve_bucket(file_path)

        auth_token = bucket.get_download_authorization(
            file_name_prefix=file_name,
            valid_duration_in_seconds=valid_duration_seconds,
        )
        download_url = bucket.get_download_url(file_name)
        return f"{download_url}?Authorization={auth_token}"

    # ==================== File Existence ====================

    def file_exists(self, file_path: str) -> bool:
        """Check whether a file exists in the bucket the path points to."""
        file_name = self.parse_file_path(file_path)
        bucket = self._resolve_bucket(file_path)
        try:
            # Use folder_to_list_can_be_a_file so we can pass the full file path;
            # the SDK will first check if it's an exact file match before listing.
            for file_version, _ in bucket.ls(
                folder_to_list=file_name,
                folder_to_list_can_be_a_file=True,
                recursive=False,
                latest_only=True,
            ):
                if file_version.file_name == file_name:
                    return True
            return False
        except Exception as e:
            logger.error(
                f"Error checking B2 file existence for {file_name}: {e}", exc_info=True
            )
            return False

    # ==================== File Deletion ====================

    def delete_by_path(self, file_path: str) -> bool:
        """
        Delete all versions of a file from B2.

        Args:
            file_path: File path in B2 (full b2:// URI or relative key)

        Returns:
            True if at least one version was deleted, False if the file
            was not found
        """
        file_name = self.parse_file_path(file_path)
        bucket = self._resolve_bucket(file_path)
        # Narrow the listing to the parent folder so we don't scan the whole bucket
        parent_dir = "/".join(file_name.split("/")[:-1]) if "/" in file_name else ""

        try:
            deleted = False
            for file_version, _ in bucket.ls(
                folder_to_list=parent_dir,
                recursive=False,
                latest_only=False,
            ):
                if file_version.file_name == file_name:
                    self.b2_api.delete_file_version(
                        file_version.id_, file_version.file_name
                    )
                    deleted = True
                    logger.info(
                        f"Deleted B2 file version: {file_name} ({file_version.id_})"
                    )
            return deleted
        except Exception as e:
            logger.error(f"Error deleting B2 file {file_name}: {e}", exc_info=True)
            raise

    def delete_file_version(self, file_id: str, file_name: str) -> bool:
        """
        Delete a single file version from B2 by ID.

        Args:
            file_id: B2 file ID
            file_name: File name in B2

        Returns:
            True if successful, False otherwise
        """
        try:
            self.b2_api.delete_file_version(file_id, file_name)
            logger.info(f"Deleted file from B2: {file_name}")
            return True
        except Exception as e:
            logger.error(f"Error deleting file from B2: {e}", exc_info=True)
            return False

    # ==================== File Uploads ====================

    def upload_file(
        self,
        local_file_path: str,
        remote_file_name: str,
        metadata: Optional[dict[str, str]] = None,
        max_retries: int = DEFAULT_MAX_UPLOAD_RETRIES,
        retry_delay: int = DEFAULT_RETRY_DELAY_SECONDS,
    ) -> dict[str, Any]:
        """
        Upload a local file to the default bucket, with retry logic.
        The SDK automatically uses large-file (multipart) upload for
        files above its internal threshold.

        Args:
            local_file_path: Absolute path to the file on disk
            remote_file_name: Destination path inside the bucket
            metadata: Optional file_info dict stored alongside the object
            max_retries: Maximum number of upload attempts (default: 3)
            retry_delay: Seconds to wait between retries, doubled after
                each failed attempt (default: 10)

        Returns:
            Dict with keys: file_name, file_path (b2:// URI), file_size,
            file_id

        Raises:
            FileNotFoundError: If local file doesn't exist
            Exception: If upload fails after all retries
        """
        if not os.path.exists(local_file_path):
            raise FileNotFoundError(f"Local file not found: {local_file_path}")

        file_size = os.path.getsize(local_file_path)
        file_info = metadata or {}
        last_exception = None
        upload_bucket = self._create_upload_bucket()

        for attempt in range(1, max_retries + 1):
            try:
                logger.info(
                    f"Uploading {local_file_path} to B2 as {remote_file_name} "
                    f"(attempt {attempt}/{max_retries})..."
                )

                file_version = upload_bucket.upload_local_file(
                    local_file=local_file_path,
                    file_name=remote_file_name,
                    file_info=file_info,
                )

                b2_path = build_b2_uri(self.bucket_name, file_version.file_name)
                logger.info(
                    f"Uploaded to B2: {local_file_path} -> {b2_path} "
                    f"({file_version.size} bytes)"
                )
                return {
                    "file_name": file_version.file_name,
                    "file_path": b2_path,
                    "file_size": file_version.size,
                    "file_id": file_version.id_,
                }

            except RuntimeError as e:
                if "cannot schedule new futures" in str(e):
                    logger.warning(
                        f"Interpreter shutting down, aborting upload retries: {e}"
                    )
                    raise
                last_exception = e
                logger.error(
                    f"Error uploading file to B2 (attempt {attempt}/{max_retries}): {e}"
                )
                if attempt < max_retries:
                    logger.info(f"Retrying in {retry_delay} seconds...")
                    time.sleep(retry_delay)
                    retry_delay *= 2

            except Exception as e:
                last_exception = e
                logger.error(
                    f"Error uploading file to B2 (attempt {attempt}/{max_retries}): {e}"
                )
                if attempt < max_retries:
                    logger.info(f"Retrying in {retry_delay} seconds...")
                    time.sleep(retry_delay)
                    retry_delay *= 2

        raise Exception(
            f"Failed to upload file to B2 after {max_retries} attempts: "
            f"{last_exception}"
        ) from last_exception

    # ==================== File Downloads ====================

    def download_to_path(self, file_path: str, local_path: str) -> str:
        """
        Download a file from B2 to a specific local path.

        Args:
            file_path: File path in B2 (full b2:// URI or relative key)
            local_path: Local path to save the file

        Returns:
            Local path to the downloaded file
        """
        file_name = self.parse_file_path(file_path)
        bucket = self._resolve_bucket(file_path)

        logger.info(f"Downloading from B2: {bucket.name}/{file_name} -> {local_path}")
        downloaded_file = bucket.download_file_by_name(file_name)
        downloaded_file.save_to(local_path)
        logger.info(f"Downloaded {file_name} to {local_path}")
        return local_path

    def download_to_temp(self, file_path: str, suffix: str = "") -> str:
        """
        Download a file from B2 to a temporary file.

        The caller is responsible for cleaning up the temp file when done.

        Args:
            file_path: File path in B2 (full b2:// URI or relative key)
            suffix: Optional file extension for the temp file (e.g. '.mp4');
                inferred from the file name if omitted

        Returns:
            Path to the temporary file

        Raises:
            Exception: If download fails
        """
        file_name = self.parse_file_path(file_path)

        if not suffix and "." in file_name:
            suffix = os.path.splitext(file_name)[1]

        fd, temp_path = tempfile.mkstemp(suffix=suffix)
        os.close(fd)

        try:
            self.download_to_path(file_path, temp_path)
            return temp_path
        except Exception as e:
            # Clean up temp file on failure
            if os.path.exists(temp_path):
                os.remove(temp_path)
            logger.error(f"Error downloading from B2: {e}", exc_info=True)
            raise

    def download_bytes(self, file_path: str) -> bytes:
        """
        Download a file from B2 and return its content as bytes.

        Args:
            file_path: File path in B2 (full b2:// URI or relative key)

        Returns:
            File content as bytes

        Raises:
            Exception: If download fails
        """
        temp_path = self.download_to_temp(file_path)
        try:
            with open(temp_path, "rb") as f:
                return f.read()
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
