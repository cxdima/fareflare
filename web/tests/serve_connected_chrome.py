"""A portal of its own for the extension's test: a connected Chrome is given every flight
that is due, so it must not share one with other tests."""

import json
import secrets
import time

from serve_portal import ARTIFACTS, ROOT, serve

from fareflare.accounts import Accounts
from fareflare.service import MonitoringService

FLIGHT = ROOT / "tests" / "fixtures" / "public_booking_usd.json"
STARTED = time.time()


def clock() -> float:
    """Starts on 2026-11-02, so that the recorded flight never departs."""
    return 1793653200 + time.time() - STARTED


def prepare(service: MonitoringService, accounts: Accounts) -> None:
    """An admin, and a traveller who watches one flight. The keys exist for this run only."""
    admin = accounts.create_admin("admin@example.com", secrets.token_urlsafe(16))["account"]["id"]
    traveller = accounts.register("traveller@example.com", secrets.token_urlsafe(16))
    tenant = traveller["account"]["id"]
    link = json.loads(FLIGHT.read_text())["page"]["url"]
    monitor = service.create_monitor(tenant, link, "watched-in-chrome")
    keys = {
        "chrome": accounts.connect_chrome(admin, "Test Chrome")["key"],
        "traveller": accounts.issue_api_key(tenant, "Test reader")["api_key"],
        "monitor": monitor["id"],
        "flight": monitor["target"]["url"],
    }
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / "connected-chrome.json").write_text(json.dumps(keys))


serve(8008, "connected-chrome-outbox", clock=clock, prepare=prepare)
