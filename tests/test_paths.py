from b2lib.paths import (
    build_b2_uri,
    extract_b2_bucket,
    is_b2_path,
    strip_b2_prefix,
)


class TestIsB2Path:
    def test_b2_uri(self):
        assert is_b2_path("b2://autovod1/downloads/1/video.mp4") is True

    def test_relative_key(self):
        assert is_b2_path("downloads/1/video.mp4") is False

    def test_local_path(self):
        assert is_b2_path("storage/vods/1/video.mp4") is False


class TestBuildB2Uri:
    def test_basic(self):
        assert (
            build_b2_uri("autovod1", "downloads/1/video.mp4")
            == "b2://autovod1/downloads/1/video.mp4"
        )

    def test_strips_leading_slash_from_key(self):
        assert (
            build_b2_uri("autovod1", "/downloads/1/video.mp4")
            == "b2://autovod1/downloads/1/video.mp4"
        )

    def test_roundtrip(self):
        uri = build_b2_uri("bucket-a", "clips/2/c.mp4")
        assert extract_b2_bucket(uri) == "bucket-a"
        assert strip_b2_prefix(uri, "bucket-a") == "clips/2/c.mp4"


class TestStripB2Prefix:
    def test_matching_bucket(self):
        assert (
            strip_b2_prefix("b2://autovod1/downloads/1/video.mp4", "autovod1")
            == "downloads/1/video.mp4"
        )

    def test_different_bucket(self):
        assert (
            strip_b2_prefix("b2://other-bucket/downloads/1/video.mp4", "autovod1")
            == "downloads/1/video.mp4"
        )

    def test_relative_key_passthrough(self):
        assert (
            strip_b2_prefix("downloads/1/video.mp4", "autovod1")
            == "downloads/1/video.mp4"
        )

    def test_bucket_only_uri(self):
        # No key after the bucket: returned unchanged
        assert strip_b2_prefix("b2://autovod1", "other") == "b2://autovod1"


class TestExtractB2Bucket:
    def test_basic(self):
        assert (
            extract_b2_bucket("b2://autovod1/downloads/1/video.mp4") == "autovod1"
        )

    def test_hyphenated_bucket(self):
        assert extract_b2_bucket("b2://autovod-prod/clips/1/c.mp4") == "autovod-prod"

    def test_local_path(self):
        assert extract_b2_bucket("storage/vods/1/video.mp4") is None

    def test_relative_key(self):
        assert extract_b2_bucket("downloads/1/video.mp4") is None

    def test_empty_bucket(self):
        assert extract_b2_bucket("b2:///key") is None
