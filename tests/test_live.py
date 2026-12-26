"""Checks against the real Backblaze B2, for what the simulator can't show.

Skipped unless these variables are set. Files are written under
``b2lib-smoke/`` and deleted again.

    B2_TEST_KEY_ID=... B2_TEST_KEY=... B2_TEST_BUCKET=... \
        uv run pytest tests/test_live.py
"""

import os
import uuid

import pytest
import requests

from b2lib import B2Client

KEY_ID = os.environ.get("B2_TEST_KEY_ID")
KEY = os.environ.get("B2_TEST_KEY")
BUCKET = os.environ.get("B2_TEST_BUCKET")

pytestmark = pytest.mark.skipif(
    not (KEY_ID and KEY and BUCKET), reason="B2_TEST_* variables are not set"
)


@pytest.fixture(scope="module")
def client():
    return B2Client(KEY_ID, KEY, BUCKET)


@pytest.fixture
def remote_name(client):
    name = f"b2lib-smoke/{uuid.uuid4().hex}/clip.mp4"
    yield name
    client.delete_file(name)


@pytest.fixture
def uploaded(client, remote_name, tmp_path):
    local = tmp_path / "clip.mp4"
    local.write_bytes(b"hello b2")
    return client.upload_file(str(local), remote_name, metadata={"source": "b2lib"})


def test_upload_read_and_delete(client, remote_name, uploaded):
    uri = uploaded["file_path"]
    folder = remote_name.rsplit("/", 1)[0]

    assert uri == f"b2://{BUCKET}/{remote_name}"
    assert client.file_exists(uri) is True
    assert client.get_file_size(uri) == 8
    assert client.download_file_bytes(uri) == b"hello b2"
    assert list(client.iter_file_names(folder)) == [remote_name]

    client.bucket.hide_file(remote_name)
    assert client.file_exists(uri) is False
    assert list(client.iter_file_names(folder)) == []

    # Removes the hidden version as well as the marker that hides it
    assert client.delete_file(uri) is True
    assert client.delete_file(uri) is False


def test_download_links(client, remote_name, uploaded):
    inline = requests.get(
        client.get_authorized_download_url(remote_name, duration=60), timeout=30
    )
    assert inline.status_code == 200
    assert inline.content == b"hello b2"

    disposition = 'attachment; filename="my clip.mp4"'
    attachment = requests.get(
        client.get_authorized_download_url(remote_name, 60, disposition), timeout=30
    )
    assert attachment.status_code == 200
    assert attachment.headers["Content-Disposition"] == disposition


def test_chunked_upload(client, remote_name):
    parts = [os.urandom(5_000_000), b"last part"]

    file_id = client.start_large_upload(remote_name)
    sha1s = [
        client.upload_large_part(file_id, n, part) for n, part in enumerate(parts, 1)
    ]
    result = client.finish_large_upload(file_id, sha1s)

    assert result["file_path"] == f"b2://{BUCKET}/{remote_name}"
    assert result["file_size"] == 5_000_009
    assert client.download_file_bytes(remote_name) == b"".join(parts)


def test_cancelled_upload_leaves_nothing(client, remote_name):
    file_id = client.start_large_upload(remote_name)
    client.cancel_large_upload(file_id)

    assert client.file_exists(remote_name) is False
    assert client.delete_file(remote_name) is False
