"""Compose account-owned Telegram connections and inbox delivery."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

import boto3

from fareflare.accounts import Accounts
from fareflare.store import Store

if TYPE_CHECKING:
    from fareflare.service import MonitoringService
    from fareflare.telegram_accounts import TelegramConnections


class InboxSink:
    """An account's durable alert history is its default inbox."""

    def __init__(self, accounts: Accounts):
        self.accounts = accounts

    def send(self, delivery: dict) -> bool | None:
        if delivery.get("webhook_id") is not None:
            return False
        return self.accounts.validate_account_active(delivery.get("tenant", "")) or None


@dataclass(frozen=True)
class TelegramRuntime:
    connections: TelegramConnections
    webhook_secret: str


def build_telegram(
    store: Store, accounts: Accounts, public_url: str, *, service: MonitoringService | None = None
):
    arn = os.environ.get("FAREFLARE_CUSTOMER_TELEGRAM_SECRET_ARN")
    if not arn:
        return None
    from fareflare.telegram_accounts import TelegramConnections

    region = os.environ.get("AWS_REGION", "us-east-1")
    config = json.loads(
        boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=arn)[
            "SecretString"
        ]
    )
    connections = TelegramConnections(
        store,
        accounts,
        config["bot_token"],
        config["bot_username"],
        public_url,
        clock=accounts.clock,
        service=service,
    )
    return TelegramRuntime(connections, config["webhook_secret"])
