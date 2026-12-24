"""Fareflare tests use isolated stores and do not load local credentials."""

import json
import os
from pathlib import Path

import boto3
import httpx
import pytest
from hypothesis import settings
from moto import mock_aws

from fareflare.service import MonitoringService
from fareflare.store import DynamoStore, SQLiteStore

EXAMPLE = Path(__file__).parents[1] / "examples/demo.json"

# Generated cases are fixed in CI, so a failure there can be reproduced; locally they
# vary from run to run. HYPOTHESIS_PROFILE=thorough searches much harder.
settings.register_profile("ci", derandomize=True, deadline=None)
settings.register_profile("dev", deadline=None)
settings.register_profile("thorough", deadline=None, max_examples=3000)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci" if os.environ.get("CI") else "dev"))


@pytest.fixture(scope="session", autouse=True)
def no_local_aws():
    """boto3 looks for this computer's AWS account whenever a client is created without
    credentials. No test may find one, whatever the shell or ~/.aws holds."""
    with pytest.MonkeyPatch.context() as patch:
        for name in [name for name in os.environ if name.startswith("AWS_")]:
            patch.delenv(name)
        for name in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
            patch.setenv(name, os.devnull)
        for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
            patch.setenv(name, "testing")
        yield


@pytest.fixture(scope="session", autouse=True)
def no_requests():
    """A price source, a bot or a webhook that a test gave no transport must not reach
    the real one. A server the test runs on this computer is not one of those."""

    def local_only(send):
        def guarded(self, request):
            if request.url.host in ("127.0.0.1", "localhost"):
                return send(self, request)
            raise AssertionError(f"A test sent a real request to {request.url.host}")

        return guarded

    with pytest.MonkeyPatch.context() as patch:
        for transport, name in (
            (httpx.HTTPTransport, "handle_request"),
            (httpx.AsyncHTTPTransport, "handle_async_request"),
        ):
            patch.setattr(transport, name, local_only(getattr(transport, name)))
        yield


@pytest.fixture
def flight_url():
    return json.loads(EXAMPLE.read_text())["url"]


@pytest.fixture
def clock():
    return [1793653200]  # 2026-11-02, before the real sample itinerary departs.


@pytest.fixture(params=["sqlite", "dynamo"])
def store(request, tmp_path):
    if request.param == "sqlite":
        yield SQLiteStore(tmp_path / "next.sqlite3")
        return
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(
            TableName="fareflare-tests",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": name, "AttributeType": kind}
                for name, kind in (("id", "S"), ("partition", "S"), ("due", "N"))
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "partition-due",
                    "KeySchema": [
                        {"AttributeName": "partition", "KeyType": "HASH"},
                        {"AttributeName": "due", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
        )
        yield DynamoStore("fareflare-tests", client=client)


@pytest.fixture
def service(store, clock):
    return MonitoringService(store, lambda: clock[0])
