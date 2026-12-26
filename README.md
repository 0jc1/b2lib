# b2lib

Backblaze B2 client for Python. One `B2Client` class covers uploads with retries, chunked uploads, bucket-aware downloads, download links, listing and deletion, on top of the official [b2sdk](https://github.com/Backblaze/b2-sdk-python).

Requires Python 3.10 or later.

## Install

With uv:

```bash
uv add "b2lib @ https://github.com/0jc1/b2lib/releases/download/v0.2.0/b2lib-0.2.0-py3-none-any.whl"
```

With pip:

```bash
pip install "b2lib @ https://github.com/0jc1/b2lib/releases/download/v0.2.0/b2lib-0.2.0-py3-none-any.whl"
```

Both install one exact release and don't need git. See [CHANGELOG.md](CHANGELOG.md) before you upgrade.

## Usage

```python
from b2lib import B2Client

client = B2Client(
    key_id="...",  # B2 application key ID
    application_key="...",  # B2 application key
    bucket_name="example",  # default bucket for uploads
)

# Upload (retries with exponential backoff; multipart handled by the SDK)
result = client.upload_file("/tmp/video.mp4", "vods/1/video.mp4")
# {'file_name': 'vods/1/video.mp4', 'file_path': 'b2://example/vods/1/video.mp4',
#  'file_size': ..., 'file_id': ...}

# Download
client.download_file("b2://example/vods/1/video.mp4", "/tmp/out.mp4")
temp_path = client.download_to_temp("vods/1/video.mp4")  # caller cleans up
data = client.download_file_bytes("vods/1/video.mp4")

# Look up
client.file_exists("vods/1/video.mp4")
client.get_file_size("vods/1/video.mp4")  # bytes
for name in client.iter_file_names("vods"):  # everything under vods/
    print(name)

# Delete
client.delete_file("b2://example/vods/1/video.mp4")  # all versions
client.delete_file_version(result["file_id"], result["file_name"])  # just one
```

### Paths and buckets

Every method that takes a path accepts either a relative key or a full `b2://bucket/key` URI. A URI always goes to the bucket it names. If you store the `file_path` that an upload returns, your files keep working after you change the default bucket.

If the bucket in a URI can't be looked up, the call raises. It never tries the default bucket instead, because the same key there could be a different file.

Helpers for working with the URIs directly:

```python
from b2lib import build_b2_uri, extract_b2_bucket, is_b2_path, strip_b2_prefix

build_b2_uri("example", "vods/1/video.mp4")  # 'b2://example/vods/1/video.mp4'
is_b2_path("b2://example/vods/1/video.mp4")  # True
extract_b2_bucket("b2://example/vods/1/video.mp4")  # 'example'
strip_b2_prefix("b2://example/vods/1/video.mp4", "example")  # 'vods/1/video.mp4'
```

### Download links

```python
# Works for private buckets until it expires. Safe to hand to a browser.
client.get_authorized_download_url("vods/1/video.mp4", duration=3600)

# Make the browser save the file instead of playing it
client.get_authorized_download_url(
    "vods/1/video.mp4",
    duration=3600,
    content_disposition='attachment; filename="video.mp4"',
)

# No token: public buckets only
client.get_download_url("vods/1/video.mp4")
```

An authorized link carries a token for that one file, never your account token. B2 matches tokens by prefix, so a link to `video.mp4` also opens `video.mp4.json`.

Each link costs one request to B2. If you create many links to the same files, pass a `token_cache` to reuse recent tokens. It can be any object with these two methods:

```python
class RedisTokenCache:
    def __init__(self, redis):
        self.redis = redis

    def get(self, key):
        return self.redis.get(key)  # needs decode_responses=True

    def set(self, key, value, ttl):
        self.redis.setex(key, ttl, value)


client = B2Client(..., token_cache=RedisTokenCache(redis))
```

Tokens are reused for a quarter of their lifetime, up to 15 minutes, so a link always has at least 75% of its `duration` left.

### Chunked uploads

For data that arrives in pieces, such as a large browser upload that you relay one request at a time:

```python
file_id = client.start_large_upload("vods/1/big.mp4")
sha1s = [
    client.upload_large_part(file_id, number, chunk)
    for number, chunk in enumerate(chunks, start=1)
]
result = client.finish_large_upload(file_id, sha1s)

# or give up and discard the parts
client.cancel_large_upload(file_id)
```

B2 needs at least two parts, and at least 5 MB in each except the last. Parts can be uploaded in any order or at the same time, as long as `sha1s` is in part order.

### Errors

Errors from B2 are raised as [b2sdk exceptions](https://b2-sdk-python.readthedocs.io/en/master/api/exception.html). Four methods add to that:

- `upload_file` raises `RuntimeError` once all its attempts have failed, with the last error as its cause.
- `file_exists` returns `False` only when B2 says the file isn't there. A rate limit or network error is raised.
- `delete_file` returns `False` if there was nothing to delete.
- `delete_file_version` returns `False` on any error, and logs it.

### Application key permissions

| Capability | Needed for |
|---|---|
| `listBuckets` | always |
| `readFiles` | downloads, `file_exists`, `get_file_size` |
| `writeFiles` | uploads |
| `shareFiles` | `get_authorized_download_url` |
| `listFiles` | `iter_file_names`, `delete_file` |
| `deleteFiles` | deletes |

Use a key limited to your bucket rather than the account's master key.

### Singletons and concurrency

The library ships no singleton; each application should wrap `B2Client` in its own factory wired to its config:

```python
from functools import lru_cache

from b2lib import B2Client

from app.config import Config


@lru_cache(maxsize=1)
def get_b2_client() -> B2Client:
    return B2Client(
        key_id=Config.B2_APPLICATION_KEY_ID,
        application_key=Config.B2_APPLICATION_KEY,
        bucket_name=Config.B2_BUCKET_NAME,
    )
```

`upload_file` uses a separate, short-lived `B2Api` instance with its own token pool, so concurrent uploads from different threads don't trigger `UploadTokenUsedConcurrently` errors on the shared client. For fully independent connection state per task (e.g. RQ jobs), construct a fresh `B2Client` instead of sharing the singleton.

### Logging

`b2lib` logs to the standard `logging` module under the `b2lib` logger name. Configure it like any other library logger:

```python
import logging

logging.getLogger("b2lib").setLevel(logging.INFO)
```

## Development

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

The tests run against an in-memory simulator. To also check against the real B2, set `B2_TEST_KEY_ID`, `B2_TEST_KEY` and `B2_TEST_BUCKET`; those tests delete the files they create.

To release, update the version in `pyproject.toml` and `src/b2lib/__init__.py`, the install links above and the changelog, then push a tag such as `v0.2.0`. The release workflow builds the package and attaches it to a GitHub release.
