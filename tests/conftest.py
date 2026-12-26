"""An in-memory Backblaze account, built on the simulator that b2sdk ships."""

import pytest
from b2sdk.v2 import B2Api, B2HttpApiConfig, InMemoryAccountInfo, RawSimulator

import b2lib.client
from b2lib import B2Client


class FakeB2:
    """One account with two private buckets, ``example`` and ``archive``."""

    def __init__(self):
        self.raw = RawSimulator()
        self.key_id, self.key = self.raw.create_account()
        self.api = self.new_api(InMemoryAccountInfo())
        self.api.authorize_account("production", self.key_id, self.key)
        self.bucket = self.api.create_bucket("example", "allPrivate")
        self.other_bucket = self.api.create_bucket("archive", "allPrivate")
        # The simulator numbers files per bucket, so both buckets would hand
        # out the same file ids. Real ids are unique.
        archive = self.raw.bucket_name_to_bucket["archive"]
        archive.file_id_counter = iter(range(5000, 0, -1))

    def new_api(self, account_info, **kwargs):
        """Stand-in for ``B2Api`` whose instances all share this account."""
        config = B2HttpApiConfig(_raw_api_class=lambda *_args, **_kwargs: self.raw)
        return B2Api(account_info, api_config=config, **kwargs)


@pytest.fixture
def b2(monkeypatch):
    fake = FakeB2()
    monkeypatch.setattr(b2lib.client, "B2Api", fake.new_api)
    return fake


@pytest.fixture
def client(b2):
    return B2Client(b2.key_id, b2.key, "example")
