"""Ephemeral local browser fixture: actual portal, no AWS, Google requests or worker."""

import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import uvicorn  # noqa: E402

from fareflare.accounts import Accounts  # noqa: E402
from fareflare.mailer import FileMailer  # noqa: E402
from fareflare.portal import create_portal  # noqa: E402
from fareflare.product_config import ProductConfig  # noqa: E402
from fareflare.public_quotes import collection_refusal  # noqa: E402
from fareflare.refusals import RefusalLog  # noqa: E402
from fareflare.service import MonitoringService  # noqa: E402
from fareflare.store import SQLiteStore  # noqa: E402

ARTIFACTS = ROOT / "web" / "artifacts"


def serve(
    port: int,
    outbox: str,
    *,
    clock: Callable[[], float] = time.time,
    prepare: Callable[[MonitoringService, Accounts], None] | None = None,
) -> None:
    """Serve a new installation until the test run ends, after ``prepare`` has filled it."""
    with tempfile.TemporaryDirectory(prefix="fareflare-browser-") as directory:
        store = SQLiteStore(Path(directory) / "test.sqlite3")
        config = ProductConfig(public_url=f"http://127.0.0.1:{port}")
        # Account email lands here as files, so a test can open a reset or confirmation link.
        shutil.rmtree(ARTIFACTS / outbox, ignore_errors=True)
        accounts = Accounts(store, config, clock, mailer=FileMailer(ARTIFACTS / outbox))
        service = MonitoringService(
            store, clock, capability=collection_refusal, refusals=RefusalLog(store, clock)
        )
        app = create_portal(
            service,
            config,
            accounts,
            static_dir=ROOT / "web" / "dist",
            # Each browser test signs in several times; the production limit is per real visitor.
            auth_attempts_per_minute=120,
        )
        if prepare:
            prepare(service, accounts)
        uvicorn.run(app, host="127.0.0.1", port=port, access_log=False)


if __name__ == "__main__":
    serve(8007, "outbox")
