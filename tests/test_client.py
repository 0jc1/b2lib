import importlib.metadata
import os
from unittest.mock import MagicMock

import pytest
from b2sdk.v2.exception import (
    B2ConnectionError,
    FileNotPresent,
    InvalidAuthToken,
    NonExistentBucket,
    TooManyRequests,
    Unauthorized,
)

import b2lib
import b2lib.client
from b2lib import B2Client


def names(bucket):
    """Every file name in *bucket*, one entry per version."""
    return [
        version.file_name for version, _ in bucket.ls(recursive=True, latest_only=False)
    ]


def raises(error):
    """A callable that raises *error* whatever it is given."""
    return MagicMock(side_effect=error)


def test_version_matches_the_package():
    assert b2lib.__version__ == importlib.metadata.version("b2lib")


class TestConstructor:
    @pytest.mark.parametrize("key_id, key", [("", "key"), ("id", ""), (None, None)])
    def test_requires_credentials(self, key_id, key):
        with pytest.raises(ValueError, match="credentials"):
            B2Client(key_id, key, "example")

    def test_requires_a_bucket(self):
        with pytest.raises(ValueError, match="bucket_name"):
            B2Client("id", "key", "")

    def test_unknown_default_bucket(self, b2):
        with pytest.raises(NonExistentBucket):
            B2Client(b2.key_id, b2.key, "no-such-bucket")


class TestBucketResolution:
    def test_uri_reads_from_the_bucket_it_names(self, b2, client):
        b2.bucket.upload_bytes(b"default", "a.txt")
        b2.other_bucket.upload_bytes(b"other", "a.txt")

        assert client.download_file_bytes("a.txt") == b"default"
        assert client.download_file_bytes("b2://example/a.txt") == b"default"
        assert client.download_file_bytes("b2://archive/a.txt") == b"other"

    def test_other_bucket_is_looked_up_once(self, b2, client, monkeypatch):
        b2.other_bucket.upload_bytes(b"other", "a.txt")
        client.file_exists("b2://archive/a.txt")
        monkeypatch.setattr(
            client.b2_api, "get_bucket_by_name", raises(AssertionError("looked up"))
        )

        assert client.file_exists("b2://archive/a.txt") is True

    def test_failed_lookup_never_reads_the_default_bucket(self, b2, client):
        b2.bucket.upload_bytes(b"default", "a.txt")

        for read in (
            client.download_file_bytes,
            client.file_exists,
            client.get_file_size,
            client.get_authorized_download_url,
        ):
            with pytest.raises(NonExistentBucket):
                read("b2://no-such-bucket/a.txt")

    def test_failed_lookup_never_deletes_from_the_default_bucket(
        self, b2, client, monkeypatch
    ):
        b2.bucket.upload_bytes(b"default", "a.txt")
        b2.other_bucket.upload_bytes(b"other", "a.txt")
        monkeypatch.setattr(
            client.b2_api, "get_bucket_by_name", raises(B2ConnectionError("timeout"))
        )

        with pytest.raises(B2ConnectionError):
            client.delete_file("b2://archive/a.txt")
        assert names(b2.bucket) == ["a.txt"]
        assert names(b2.other_bucket) == ["a.txt"]


class TestUpload:
    @pytest.fixture
    def local_file(self, tmp_path):
        path = tmp_path / "video.mp4"
        path.write_bytes(b"video")
        return str(path)

    @pytest.fixture
    def sleeps(self, monkeypatch):
        """The delays between attempts, without waiting for them."""
        delays = []
        monkeypatch.setattr(b2lib.client.time, "sleep", delays.append)
        return delays

    @pytest.fixture
    def flaky_upload(self, client, monkeypatch):
        """Make the first uploads fail with the given errors."""

        def fail_with(*errors):
            bucket = client._create_upload_bucket()
            upload = MagicMock(side_effect=[*errors, MagicMock(size=5, id_="file-id")])
            monkeypatch.setattr(bucket, "upload_local_file", upload)
            monkeypatch.setattr(client, "_create_upload_bucket", lambda: bucket)
            return upload

        return fail_with

    def test_upload(self, b2, client, local_file):
        result = client.upload_file(
            local_file, "vods/1/video.mp4", metadata={"user_id": "1"}
        )

        stored = b2.bucket.get_file_info_by_name("vods/1/video.mp4")
        assert result == {
            "file_name": "vods/1/video.mp4",
            "file_path": "b2://example/vods/1/video.mp4",
            "file_size": 5,
            "file_id": stored.id_,
        }
        assert stored.file_info["user_id"] == "1"

    def test_retries_with_a_growing_delay(
        self, client, local_file, sleeps, flaky_upload
    ):
        upload = flaky_upload(B2ConnectionError("reset"), RuntimeError("odd"))

        assert client.upload_file(local_file, "v.mp4")["file_id"] == "file-id"
        assert upload.call_count == 3
        assert sleeps == [10, 20]

    def test_gives_up_after_the_last_attempt(
        self, client, local_file, sleeps, flaky_upload
    ):
        error = B2ConnectionError("reset")
        upload = flaky_upload(error, error, error)

        with pytest.raises(RuntimeError, match="after 2 attempts") as caught:
            client.upload_file(local_file, "v.mp4", max_retries=2, retry_delay=1)
        assert caught.value.__cause__ is error
        assert upload.call_count == 2
        assert sleeps == [1]

    def test_single_attempt_does_not_wait(
        self, client, local_file, sleeps, flaky_upload
    ):
        flaky_upload(B2ConnectionError("reset"))

        with pytest.raises(RuntimeError, match="after 1 attempts"):
            client.upload_file(local_file, "v.mp4", max_retries=1)
        assert sleeps == []

    def test_does_not_retry_while_the_interpreter_shuts_down(
        self, client, local_file, sleeps, flaky_upload
    ):
        upload = flaky_upload(
            RuntimeError("cannot schedule new futures after interpreter shutdown")
        )

        with pytest.raises(RuntimeError, match="cannot schedule new futures"):
            client.upload_file(local_file, "v.mp4")
        assert upload.call_count == 1
        assert sleeps == []

    def test_missing_local_file(self, client, tmp_path):
        with pytest.raises(FileNotFoundError):
            client.upload_file(str(tmp_path / "missing.mp4"), "v.mp4")


class TestChunkedUpload:
    def test_parts_become_one_file(self, b2, client):
        file_id = client.start_large_upload("vods/1/big.mp4", metadata={"user_id": "1"})
        # Parts can arrive in any order; only the SHA-1 list has to be sorted.
        second = client.upload_large_part(file_id, 2, b"B" * 50)
        first = client.upload_large_part(file_id, 1, b"A" * 200)
        result = client.finish_large_upload(file_id, [first, second])

        assert result == {
            "file_name": "vods/1/big.mp4",
            "file_path": "b2://example/vods/1/big.mp4",
            "file_size": 250,
            "file_id": file_id,
        }
        assert client.download_file_bytes("vods/1/big.mp4") == b"A" * 200 + b"B" * 50

    def test_cancel_leaves_nothing_behind(self, b2, client):
        file_id = client.start_large_upload("vods/1/big.mp4")
        client.upload_large_part(file_id, 1, b"A" * 200)
        client.cancel_large_upload(file_id)

        assert names(b2.bucket) == []
        assert list(b2.bucket.list_unfinished_large_files()) == []


class TestDownload:
    def test_to_a_path(self, b2, client, tmp_path):
        b2.bucket.upload_bytes(b"video", "vods/1/video.mp4")
        target = str(tmp_path / "out.mp4")

        assert client.download_file("vods/1/video.mp4", target) == target
        assert (tmp_path / "out.mp4").read_bytes() == b"video"

    @pytest.mark.parametrize(
        "name, suffix, expected",
        [
            ("vods/1/video.mp4", "", ".mp4"),
            ("vods/1/video.mp4", ".mov", ".mov"),
            ("vods.v2/video", "", ""),
        ],
    )
    def test_to_a_temp_file(self, b2, client, name, suffix, expected):
        b2.bucket.upload_bytes(b"video", name)

        path = client.download_to_temp(name, suffix)
        try:
            assert os.path.splitext(path)[1] == expected
            with open(path, "rb") as f:
                assert f.read() == b"video"
        finally:
            os.remove(path)

    def test_failed_download_removes_the_temp_file(self, client, monkeypatch, tmp_path):
        monkeypatch.setattr(b2lib.client.tempfile, "tempdir", str(tmp_path))

        with pytest.raises(FileNotPresent):
            client.download_to_temp("missing.mp4")
        assert list(tmp_path.iterdir()) == []

    def test_bytes_leave_no_temp_file(self, b2, client, monkeypatch, tmp_path):
        monkeypatch.setattr(b2lib.client.tempfile, "tempdir", str(tmp_path))
        b2.bucket.upload_bytes(b"{}", "a.json")

        assert client.download_file_bytes("a.json") == b"{}"
        assert list(tmp_path.iterdir()) == []


class TestFileInfo:
    def test_file_exists(self, b2, client):
        b2.bucket.upload_bytes(b"clip", "clips/1/a.mp4")

        assert client.file_exists("b2://example/clips/1/a.mp4") is True
        assert client.file_exists("clips/1/a.mp4") is True
        assert client.file_exists("clips/1") is False
        assert client.file_exists("clips/1/missing.mp4") is False

    def test_rate_limit_is_not_a_missing_file(self, client, monkeypatch):
        monkeypatch.setattr(
            client.bucket, "get_file_info_by_name", raises(TooManyRequests())
        )

        with pytest.raises(TooManyRequests):
            client.file_exists("clips/1/a.mp4")

    def test_existence_check_does_not_list(self, b2, client, monkeypatch):
        b2.bucket.upload_bytes(b"clip", "a.mp4")
        monkeypatch.setattr(client.bucket, "ls", raises(AssertionError("listed")))

        assert client.file_exists("a.mp4") is True

    def test_get_file_size(self, b2, client):
        b2.bucket.upload_bytes(b"clip", "a.mp4")

        assert client.get_file_size("b2://example/a.mp4") == 4
        with pytest.raises(FileNotPresent):
            client.get_file_size("missing.mp4")

    def test_iter_file_names(self, b2, client):
        for name in ("clips/1/a.mp4", "clips/2/b.mp4", "clips.json", "vods/c.mp4"):
            b2.bucket.upload_bytes(b"x", name)
        b2.bucket.upload_bytes(b"newer", "clips/1/a.mp4")
        b2.other_bucket.upload_bytes(b"x", "clips/9/z.mp4")

        assert list(client.iter_file_names("clips")) == [
            "clips/1/a.mp4",
            "clips/2/b.mp4",
        ]
        assert len(list(client.iter_file_names())) == 4
        assert list(client.iter_file_names("b2://archive/clips")) == ["clips/9/z.mp4"]

    def test_failed_listing_raises(self, client, monkeypatch):
        monkeypatch.setattr(client.bucket, "ls", raises(TooManyRequests()))

        with pytest.raises(TooManyRequests):
            list(client.iter_file_names("clips"))


class TestDelete:
    def test_deletes_every_version_of_that_file_only(self, b2, client):
        b2.bucket.upload_bytes(b"old", "clips/1/a.mp4")
        b2.bucket.upload_bytes(b"new", "clips/1/a.mp4")
        b2.bucket.hide_file("clips/1/a.mp4")
        # Names that share the prefix, or sit next to it
        b2.bucket.upload_bytes(b"{}", "clips/1/a.mp4.json")
        b2.bucket.upload_bytes(b"x", "clips/1/b.mp4")

        assert client.delete_file("b2://example/clips/1/a.mp4") is True
        assert names(b2.bucket) == ["clips/1/a.mp4.json", "clips/1/b.mp4"]
        assert client.delete_file("b2://example/clips/1/a.mp4") is False

    def test_deletes_from_the_bucket_in_the_uri(self, b2, client):
        b2.bucket.upload_bytes(b"default", "a.txt")
        b2.other_bucket.upload_bytes(b"other", "a.txt")

        assert client.delete_file("b2://archive/a.txt") is True
        assert names(b2.bucket) == ["a.txt"]
        assert names(b2.other_bucket) == []

    @pytest.mark.parametrize("path", ["", "b2://example/", "b2://example", "clips/"])
    def test_a_path_without_a_file_deletes_nothing(self, b2, client, path):
        b2.bucket.upload_bytes(b"x", "clips/1/a.mp4")

        assert client.delete_file(path) is False
        assert names(b2.bucket) == ["clips/1/a.mp4"]

    def test_delete_one_version(self, b2, client):
        old = b2.bucket.upload_bytes(b"old", "a.txt")
        b2.bucket.upload_bytes(b"new", "a.txt")

        assert client.delete_file_version(old.id_, "a.txt") is True
        assert client.download_file_bytes("a.txt") == b"new"
        assert client.delete_file_version(old.id_, "a.txt") is False


class DictCache:
    def __init__(self):
        self.values = {}
        self.ttls = []

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, ttl):
        self.values[key] = value
        self.ttls.append(ttl)


class FakeHttp:
    """The endpoint b2lib calls itself, because b2sdk can't sign a disposition."""

    def __init__(self, raw):
        self.raw = raw
        self.requests = []

    def post_json_return_json(self, url, headers, params):
        self.requests.append((url, params))
        if headers["Authorization"] in self.raw.expired_auth_tokens:
            raise InvalidAuthToken("expired", "expired_auth_token")
        return {"authorizationToken": "signed-token"}


class TestDownloadUrls:
    @pytest.fixture
    def http(self, b2):
        b2.raw.b2_http = FakeHttp(b2.raw)
        b2.raw.API_VERSION = "v3"
        return b2.raw.b2_http

    @pytest.fixture
    def tokens(self, client, monkeypatch):
        """Count the tokens requested from B2, each one different."""
        request = MagicMock(side_effect=[f"token-{n}" for n in range(1, 9)])
        monkeypatch.setattr(client.bucket, "get_download_authorization", request)
        return request

    def test_plain_url_has_no_token(self, client):
        url = client.get_download_url("b2://example/clips/1/a.mp4")

        assert url.endswith("/file/example/clips/1/a.mp4")

    def test_token_is_for_one_file_and_never_the_account_token(self, client):
        url = client.get_authorized_download_url("clips/1/a.mp4", duration=60)

        base, token = url.split("?Authorization=")
        assert base == client.get_download_url("clips/1/a.mp4")
        assert token.endswith("_clips/1/a.mp4_60")
        assert client.b2_api.account_info.get_account_auth_token() not in url

    def test_raises_when_the_key_may_not_share_files(self, b2):
        key = b2.api.create_key(["listBuckets", "readFiles"], "read-only")
        client = B2Client(key.id_, key.application_key, "example")

        with pytest.raises(Unauthorized):
            client.get_authorized_download_url("a.mp4")

    def test_disposition_is_signed_and_sent(self, client, http):
        url = client.get_authorized_download_url(
            "clips/1/a.mp4", 60, 'attachment; filename="my clip.mp4"'
        )

        assert url == (
            f"{client.get_download_url('clips/1/a.mp4')}?Authorization=signed-token"
            "&b2ContentDisposition=attachment%3B%20filename%3D%22my%20clip.mp4%22"
        )
        [(endpoint, params)] = http.requests
        assert endpoint.endswith("/b2api/v3/b2_get_download_authorization")
        assert params == {
            "bucketId": client.bucket.id_,
            "fileNamePrefix": "clips/1/a.mp4",
            "validDurationInSeconds": 60,
            "b2ContentDisposition": 'attachment; filename="my clip.mp4"',
        }

    def test_disposition_survives_an_expired_account_token(self, b2, client, http):
        b2.raw.expire_auth_token(client.b2_api.account_info.get_account_auth_token())

        url = client.get_authorized_download_url("a.mp4", 60, "attachment")
        assert "?Authorization=signed-token&" in url
        assert len(http.requests) == 2

    def test_expired_token_that_cannot_be_renewed(self, b2, client, http, monkeypatch):
        b2.raw.expire_auth_token(client.b2_api.account_info.get_account_auth_token())
        monkeypatch.setattr(
            client.b2_api.session, "authorize_automatically", lambda: False
        )

        with pytest.raises(InvalidAuthToken):
            client.get_authorized_download_url("a.mp4", 60, "attachment")

    def test_no_cache_by_default(self, client, tokens):
        client.get_authorized_download_url("a.mp4")
        client.get_authorized_download_url("a.mp4")

        assert tokens.call_count == 2

    def test_cache_reuses_the_token_for_the_same_request(self, client, tokens):
        client._token_cache = cache = DictCache()

        first = client.get_authorized_download_url("a.mp4", duration=3600)
        assert client.get_authorized_download_url("a.mp4", duration=3600) == first
        assert tokens.call_count == 1
        # A different file or lifetime needs its own token
        assert client.get_authorized_download_url("b.mp4", duration=3600) != first
        assert client.get_authorized_download_url("a.mp4", duration=1800) != first
        assert tokens.call_count == 3
        # At most a quarter of the lifetime, and never more than 15 minutes
        assert cache.ttls == [900, 900, 450]

    def test_cache_keeps_dispositions_apart(self, client, tokens, http):
        client._token_cache = DictCache()

        inline = client.get_authorized_download_url("a.mp4", 3600)
        attachment = client.get_authorized_download_url("a.mp4", 3600, "attachment")
        assert "token-1" in inline
        assert "signed-token" in attachment

    def test_short_lived_tokens_are_not_cached(self, client, tokens):
        client._token_cache = cache = DictCache()

        client.get_authorized_download_url("a.mp4", duration=60)
        client.get_authorized_download_url("a.mp4", duration=60)
        assert tokens.call_count == 2
        assert cache.values == {}

    def test_cache_is_passed_to_the_constructor(self, b2):
        cache = DictCache()
        client = B2Client(b2.key_id, b2.key, "example", token_cache=cache)

        client.get_authorized_download_url("a.mp4")
        assert len(cache.values) == 1
