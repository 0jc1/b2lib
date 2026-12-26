"""Unified Backblaze B2 client.

Combines uploads (with retries, or in parts), downloads, download links,
listing and deletion in a single class. Credentials are passed
explicitly -- the library has no dependency on any application config.

Bucket resolution
-----------------
File locations are stored as ``b2://<bucket>/<key>`` URIs. That bucket
name is the source of truth for *where* the object lives -- independent
of whatever default bucket the client was constructed with. Operations
on existing files extract the bucket from the path and address that
bucket directly. Uploads always go to the configured default bucket
since new objects need a destination.

This avoids the failure mode where flipping the configured bucket
(dev/prod cutover, or fixing a mis-environed worker) makes every
previously-stored row 404 even though the underlying object is still
present in its original bucket.

If the bucket a path names cannot be looked up, the operation raises. It
never falls back to the default bucket, where the same key can be a
different file.
"""

import hashlib
import io
import logging
import os
import tempfile
import time
from collections.abc import Iterator
from typing import Any, Protocol
from urllib.parse import quote

from b2sdk.v2 import B2Api, Bucket, InMemoryAccountInfo
from b2sdk.v2.exception import FileNotPresent, InvalidAuthToken

from b2lib.paths import build_b2_uri, extract_b2_bucket, strip_b2_prefix

logger = logging.getLogger("b2lib")

DEFAULT_MAX_UPLOAD_RETRIES = 3
DEFAULT_RETRY_DELAY_SECONDS = 10


class TokenCache(Protocol):
    """Where a `B2Client` may keep download tokens between calls.

    Any object with these two methods works, such as a thin wrapper around
    Redis. Errors raised here reach the caller, so a cache that can be
    unavailable should treat that as a miss.
    """

    def get(self, key: str) -> str | None:
        """Return the stored value, or ``None`` if there is none."""

    def set(self, key: str, value: str, ttl: int) -> None:
        """Keep *value* for *ttl* seconds."""


class B2Client:
    """Client for interacting with Backblaze B2.

    Args:
        key_id: B2 application key ID.
        application_key: B2 application key.
        bucket_name: Default bucket for uploads and relative-key reads.
        realm: B2 realm to authorize against (default "production").
        token_cache: Optional place to keep download tokens, so repeated
            links to the same file skip a request to B2. See `TokenCache`.
    """

    def __init__(
        self,
        key_id: str,
        application_key: str,
        bucket_name: str,
        realm: str = "production",
        token_cache: TokenCache | None = None,
    ):
        if not key_id or not application_key:
            raise ValueError("B2 credentials (key_id, application_key) are required")
        if not bucket_name:
            raise ValueError("bucket_name is required")

        self._key_id = key_id
        self._application_key = application_key
        self._realm = realm
        self._token_cache = token_cache
        self.bucket_name = bucket_name

        # Cache of `Bucket` SDK objects keyed by bucket name. Populated
        # lazily by `_resolve_bucket` when a path references a bucket
        # other than the default, so later calls for the same bucket don't
        # look it up again.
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
        except Exception:
            logger.exception("Error initializing B2Client")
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

        Raises if the lookup fails. Using the default bucket instead could
        read, or delete, a different file that has the same key.
        """
        bucket_name = extract_b2_bucket(file_path) or self.bucket_name
        bucket = self._bucket_cache.get(bucket_name)
        if bucket is None:
            bucket = self.b2_api.get_bucket_by_name(bucket_name)
            self._bucket_cache[bucket_name] = bucket
            logger.info(f"B2Client resolved alternate bucket: {bucket_name}")
        return bucket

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

    def get_authorized_download_url(
        self,
        file_path: str,
        duration: int = 86400,
        content_disposition: str | None = None,
    ) -> str:
        """
        Get a download URL that works for private buckets until it expires.

        The URL carries a token for this file only, never the account
        token, so it can be handed to a browser. B2 matches tokens by
        prefix: one for ``video.mp4`` also opens ``video.mp4.json``.

        Args:
            file_path: File path in B2 (full b2:// URI or relative key)
            duration: Token validity in seconds (default: 24 hours; B2
                allows up to 7 days). With a ``token_cache``, up to a
                quarter of it (15 minutes at most) may already have passed.
            content_disposition: Optional ``Content-Disposition`` to force
                on the response, e.g. ``"attachment"`` to make a browser
                save the file instead of playing it inline

        Returns:
            Download URL with authorization token

        Raises:
            Exception: If B2 does not issue a token
        """
        file_name = self.parse_file_path(file_path)
        bucket = self._resolve_bucket(file_path)
        auth_token = self._get_download_token(
            bucket, file_name, duration, content_disposition
        )

        url = f"{bucket.get_download_url(file_name)}?Authorization={auth_token}"
        if content_disposition:
            url += f"&b2ContentDisposition={quote(content_disposition)}"
        return url

    def _get_download_token(
        self,
        bucket: Bucket,
        file_name: str,
        duration: int,
        content_disposition: str | None,
    ) -> str:
        """Return a download token, from the cache if there is a recent one.

        A token is cached for at most a quarter of its lifetime (capped at 15
        minutes), so every URL handed out stays valid for at least 75% of the
        requested duration.
        """
        reuse_for = min(duration // 4, 900)
        if self._token_cache is None or reuse_for < 30:
            return self._request_download_token(
                bucket, file_name, duration, content_disposition
            )

        digest = hashlib.sha256(
            f"{bucket.id_}|{file_name}|{duration}|{content_disposition or ''}".encode()
        ).hexdigest()
        key = f"b2dl:{digest}"
        token = self._token_cache.get(key)
        if not token:
            token = self._request_download_token(
                bucket, file_name, duration, content_disposition
            )
            self._token_cache.set(key, token, ttl=reuse_for)
        return token

    def _request_download_token(
        self,
        bucket: Bucket,
        file_name: str,
        duration: int,
        content_disposition: str | None,
    ) -> str:
        """Ask B2 for a token that can download *file_name*.

        When *content_disposition* is given it is signed **into** the
        token. B2 rejects a request whose ``b2ContentDisposition`` query
        parameter was not part of the authorization it was issued with,
        and answers 401 -- which browsers render as a basic-auth
        credential prompt rather than a download. ``b2sdk``'s
        ``Bucket.get_download_authorization()`` does not expose the
        parameter, so that case goes through the SDK's own HTTP layer
        (keeping its retry/error handling) instead of the helper.
        """
        if not content_disposition:
            return bucket.get_download_authorization(
                file_name_prefix=file_name,
                valid_duration_in_seconds=duration,
            )

        def request() -> str:
            raw = self.b2_api.session.raw_api
            account_info = self.b2_api.account_info
            response = raw.b2_http.post_json_return_json(
                f"{account_info.get_api_url()}/b2api/{raw.API_VERSION}"
                "/b2_get_download_authorization",
                {"Authorization": account_info.get_account_auth_token()},
                {
                    "bucketId": bucket.id_,
                    "fileNamePrefix": file_name,
                    "validDurationInSeconds": duration,
                    "b2ContentDisposition": content_disposition,
                },
            )
            return response["authorizationToken"]

        try:
            return request()
        except InvalidAuthToken:
            # The account token lasts 24 hours. The SDK renews it for its own
            # calls, but this one bypasses that.
            if not self.b2_api.session.authorize_automatically():
                raise
            return request()

    # ==================== File Info ====================

    def file_exists(self, file_path: str) -> bool:
        """Check whether a file exists in the bucket the path points to.

        Uses a HEAD request rather than a listing, which B2 bills higher
        and rate-limits account-wide. API errors are raised so callers do
        not treat a rate limit as a missing file.
        """
        file_name = self.parse_file_path(file_path)
        bucket = self._resolve_bucket(file_path)
        try:
            bucket.get_file_info_by_name(file_name)
            return True
        except FileNotPresent:
            return False

    def get_file_size(self, file_path: str) -> int:
        """Size in bytes of a stored file (one HEAD request, no download).

        Raises:
            b2sdk.v2.exception.FileNotPresent: If the file does not exist
        """
        file_name = self.parse_file_path(file_path)
        bucket = self._resolve_bucket(file_path)
        return bucket.get_file_info_by_name(file_name).size

    def iter_file_names(self, folder: str = "") -> Iterator[str]:
        """Yield the name of every visible file under *folder*.

        Meant for bulk comparisons, where one listing replaces a HEAD per
        file: a folder of N files costs about N / 10,000 calls. Hidden
        files and unfinished large files are not returned. Errors
        propagate -- a failed listing must never be read as "nothing is
        there".

        Args:
            folder: Folder in B2 (full b2:// URI or relative key; default:
                the whole default bucket)
        """
        bucket = self._resolve_bucket(folder)
        for file_version, _ in bucket.ls(
            folder_to_list=self.parse_file_path(folder), recursive=True
        ):
            yield file_version.file_name

    # ==================== File Deletion ====================

    def delete_file(self, file_path: str) -> bool:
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

        try:
            deleted = False
            for file_version in bucket.list_file_versions(file_name):
                self.b2_api.delete_file_version(
                    file_version.id_, file_version.file_name
                )
                deleted = True
                logger.info(
                    f"Deleted B2 file version: {file_name} ({file_version.id_})"
                )
            return deleted
        except Exception:
            logger.exception(f"Error deleting B2 file {file_name}")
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
        except Exception:
            logger.exception(f"Error deleting file from B2: {file_name}")
            return False

    # ==================== File Uploads ====================

    def upload_file(
        self,
        local_file_path: str,
        remote_file_name: str,
        metadata: dict[str, str] | None = None,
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
            max_retries: Maximum number of upload attempts (default: 3).
                Pass 1 where a caller is waiting, such as a web request.
            retry_delay: Seconds to wait between retries, doubled after
                each failed attempt (default: 10)

        Returns:
            Dict with keys: file_name, file_path (b2:// URI), file_size,
            file_id

        Raises:
            FileNotFoundError: If local file doesn't exist
            RuntimeError: If upload fails after all retries
        """
        if not os.path.exists(local_file_path):
            raise FileNotFoundError(f"Local file not found: {local_file_path}")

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

            except Exception as e:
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

        raise RuntimeError(
            f"Failed to upload file to B2 after {max_retries} attempts: "
            f"{last_exception}"
        ) from last_exception

    # ==================== Chunked (large-file) Uploads ====================
    #
    # For data that arrives in pieces, such as a browser upload relayed one
    # request at a time. These go through ``B2Session`` on the shared client
    # rather than the SDK's upload manager: every part takes its upload URL
    # out of the pool for the duration of the call, so concurrent requests
    # never share a token.

    def start_large_upload(
        self,
        remote_file_name: str,
        metadata: dict[str, str] | None = None,
    ) -> str:
        """
        Start a chunked upload to the default bucket.

        Send the data with `upload_large_part`, then call
        `finish_large_upload`, or `cancel_large_upload` to give up. B2
        needs at least two parts, and at least 5 MB in each but the last.

        Args:
            remote_file_name: Destination path inside the bucket
            metadata: Optional file_info dict stored alongside the object

        Returns:
            File ID to pass to the other chunked-upload methods
        """
        response = self.b2_api.session.start_large_file(
            self.bucket.id_,
            remote_file_name,
            "b2/x-auto",
            metadata or {},
        )
        return response["fileId"]

    def upload_large_part(self, file_id: str, part_number: int, data: bytes) -> str:
        """Upload one part (1-based) of a chunked upload and return its SHA-1."""
        sha1 = hashlib.sha1(data).hexdigest()
        self.b2_api.session.upload_part(
            file_id,
            part_number,
            len(data),
            sha1,
            io.BytesIO(data),
        )
        return sha1

    def finish_large_upload(
        self, file_id: str, part_sha1_array: list[str]
    ) -> dict[str, Any]:
        """
        Assemble the uploaded parts into the final file.

        Args:
            file_id: File ID from `start_large_upload`
            part_sha1_array: SHA-1 of every part, in part order

        Returns:
            Dict with keys: file_name, file_path (b2:// URI), file_size,
            file_id
        """
        response = self.b2_api.session.finish_large_file(file_id, part_sha1_array)
        self.b2_api.account_info.clear_large_file_upload_urls(file_id)
        b2_path = build_b2_uri(self.bucket_name, response["fileName"])
        logger.info(
            f"Finished B2 large upload: {b2_path} ({response['contentLength']} bytes)"
        )
        return {
            "file_name": response["fileName"],
            "file_path": b2_path,
            "file_size": response["contentLength"],
            "file_id": response["fileId"],
        }

    def cancel_large_upload(self, file_id: str) -> None:
        """Abandon a chunked upload, discarding the parts already in B2."""
        self.b2_api.session.cancel_large_file(file_id)
        self.b2_api.account_info.clear_large_file_upload_urls(file_id)

    # ==================== File Downloads ====================

    def download_file(self, file_path: str, local_path: str) -> str:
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
            self.download_file(file_path, temp_path)
            return temp_path
        except Exception:
            # Clean up temp file on failure
            if os.path.exists(temp_path):
                os.remove(temp_path)
            logger.exception("Error downloading from B2")
            raise

    def download_file_bytes(self, file_path: str) -> bytes:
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
