"""Product feature flags and collection-cost limits."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from fareflare.contracts import (
    CHECK_INTERVAL_SECONDS,
    LONGEST_INTERVAL_SECONDS,
    OLD_PRICE_SECONDS,
)
from fareflare.limits import FLIGHTS, ROUTE_SEARCHES, supported
from fareflare.sources import SOURCES


@dataclass(frozen=True)
class ProductConfig:
    product_name: str = "Fareflare"
    public_url: str = ""
    registration_mode: str = "open"
    billing_enabled: bool = False
    monitor_limit: int = 100
    min_interval_seconds: int = CHECK_INTERVAL_SECONDS
    global_target_limit: int = 100
    search_enabled: bool = False
    additional_hosts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            not isinstance(self.product_name, str)
            or not 1 <= len(self.product_name) <= 64
            or any(ord(c) < 32 for c in self.product_name)
        ):
            raise ValueError("Product name must contain 1–64 printable characters")
        if self.registration_mode not in ("open", "closed"):
            raise ValueError("Registration mode must be open or closed")
        if type(self.billing_enabled) is not bool or self.billing_enabled:
            raise ValueError("Billing is unavailable; keep FAREFLARE_BILLING_ENABLED=false")
        if type(self.search_enabled) is not bool:
            raise ValueError("search_enabled must be a boolean")
        intervals = (CHECK_INTERVAL_SECONDS, LONGEST_INTERVAL_SECONDS)
        for name, value, low, high in (
            ("monitor_limit", self.monitor_limit, 1, 100),
            ("min_interval_seconds", self.min_interval_seconds, *intervals),
            ("global_target_limit", self.global_target_limit, 1, 1000),
        ):
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"Invalid {name}")
        if any(
            not isinstance(host, str) or not re.fullmatch(r"[a-z0-9.-]+", host)
            for host in self.additional_hosts
        ):
            raise ValueError("Additional hosts must be explicit DNS names")
        if self.public_url:
            parsed = urlsplit(self.public_url)
            if (
                not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or parsed.path not in ("", "/")
                or parsed.scheme not in ("http", "https")
                or (
                    parsed.scheme == "http"
                    and parsed.hostname not in ("localhost", "127.0.0.1", "::1")
                )
            ):
                raise ValueError("Public URL must be an HTTPS origin, or local HTTP origin")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> ProductConfig:
        values = os.environ if environ is None else environ
        billing = values.get("FAREFLARE_BILLING_ENABLED", "false").lower()
        search = values.get("FAREFLARE_SEARCH_ENABLED", "false").lower()
        if billing not in ("true", "false"):
            raise ValueError("FAREFLARE_BILLING_ENABLED must be true or false")
        if search not in ("true", "false"):
            raise ValueError("FAREFLARE_SEARCH_ENABLED must be true or false")
        try:
            return cls(
                product_name=values.get("FAREFLARE_PRODUCT_NAME", "Fareflare"),
                public_url=values.get("FAREFLARE_PUBLIC_URL", "").rstrip("/"),
                registration_mode=values.get("FAREFLARE_REGISTRATION_MODE", "open"),
                billing_enabled=billing == "true",
                monitor_limit=int(values.get("FAREFLARE_MONITOR_LIMIT", "100")),
                min_interval_seconds=int(
                    values.get("FAREFLARE_MIN_INTERVAL", str(CHECK_INTERVAL_SECONDS))
                ),
                global_target_limit=int(values.get("FAREFLARE_GLOBAL_TARGET_LIMIT", "100")),
                search_enabled=search == "true",
                additional_hosts=tuple(
                    filter(None, values.get("FAREFLARE_ADDITIONAL_HOSTS", "").split(","))
                ),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid product configuration: {exc}") from exc

    def public(self) -> dict:
        return {
            "product_name": self.product_name,
            "billing_enabled": self.billing_enabled,
            "registration_mode": self.registration_mode,
            "capabilities": {"route_searches": self.search_enabled},
            # What a link may be, in the words the guide uses.
            "supported": {
                "flights": supported(FLIGHTS),
                "route_searches": supported(ROUTE_SEARCHES),
            },
            "limits": {
                "monitors": self.monitor_limit,
                "min_interval_seconds": self.min_interval_seconds,
                "global_targets": self.global_target_limit,
            },
            "sources": [
                {
                    "name": source.label,
                    "flights": source.flights(searches=self.search_enabled),
                    "min_interval_seconds": max(self.min_interval_seconds, source.interval_seconds),
                }
                for source in SOURCES
            ],
            # From this age on, a price is shown with the time it was read.
            "old_price_seconds": OLD_PRICE_SECONDS,
        }
