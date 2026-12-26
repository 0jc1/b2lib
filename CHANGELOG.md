# Changelog

## 0.2.0

First tagged release.

### Security

- `get_authorized_download_url` put the account's own token in the URL, giving anyone with the link everything the application key could do. It now uses a token for that one file, which expires after `duration`. If you shared links made by 0.1, treat them as leaked credentials. The token in them works for up to 24 hours.

### Fixed

- If the bucket named in a `b2://` URI couldn't be looked up, every operation used the default bucket instead, so a delete could remove a different file with the same key. It now raises.
- `file_exists` returned `False` on any error, so a rate limit looked like a missing file. It now raises, and uses a HEAD request instead of a listing.
- Deleting a file listed its whole folder. It now lists only that file's versions.

### Added

- Attachment links: `get_authorized_download_url(..., content_disposition="attachment")`.
- `token_cache`, to reuse download tokens between calls.
- Chunked uploads: `start_large_upload`, `upload_large_part`, `finish_large_upload` and `cancel_large_upload`.
- `get_file_size` and `iter_file_names`.
- Type hints are now visible to type checkers (`py.typed`).

### Changed

| 0.1 | 0.2 |
|---|---|
| `get_scoped_download_url(path, valid_duration_seconds)` | `get_authorized_download_url(path, duration)` |
| `delete_by_path(path)` | `delete_file(path)` |
| `download_to_path(path, local_path)` | `download_file(path, local_path)` |
| `download_bytes(path)` | `download_file_bytes(path)` |

- `upload_file` raises `RuntimeError` instead of a bare `Exception` when it gives up.
