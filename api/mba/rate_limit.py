"""In-process token buckets for the anonymous website endpoints (pop-up events, enquiries).

Per serverless instance only (Vercel runs several, each with its own buckets), so this stops a
single client hammering one instance, not a distributed flood. Keys are the visitor's IP (or a
phone number) held in memory only, never written anywhere or logged.

``client_ip``: Vercel puts the real client address first in ``X-Forwarded-For`` (and overwrites
any value the client sent); ``X-Real-IP`` and the socket peer are fallbacks for local runs.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time

from fastapi import HTTPException, Request

log = logging.getLogger(__name__)

MAX_KEYS = 10_000  # oldest-idle keys are dropped past this, so memory stays bounded


class TokenBucket:
    """``capacity`` requests at once, refilled at ``refill_per_second``."""

    def __init__(self, capacity: float, refill_per_second: float) -> None:
        self.capacity, self.rate = float(capacity), float(refill_per_second)
        self._buckets: dict[str, tuple[float, float]] = {}  # key -> (tokens, last refill, monotonic)
        self._lock = threading.Lock()

    def allow(self, key: str, cost: float = 1.0) -> bool:
        now = time.monotonic()
        with self._lock:
            tokens, last = self._buckets.get(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + (now - last) * self.rate)
            allowed = tokens >= cost
            self._buckets[key] = (tokens - cost if allowed else tokens, now)
            if len(self._buckets) > MAX_KEYS:
                for stale in sorted(self._buckets, key=lambda k: self._buckets[k][1])[: MAX_KEYS // 10]:
                    del self._buckets[stale]
            return allowed

    def check(self, key: str, message: str = "Too many requests. Please wait a minute and try again.") -> None:
        if not self.allow(key):
            raise HTTPException(429, message)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    first = forwarded.split(",", 1)[0].strip()
    if first:
        return first
    real = request.headers.get("x-real-ip", "").strip()
    if real:
        return real
    return request.client.host if request.client else "unknown"


_salt_warned = False


def ip_hash(ip: str) -> str | None:
    """Salted SHA-256 of the IP (salt: env ``MBA_IP_HASH_SALT``); None when the salt is not set."""
    global _salt_warned
    salt = os.getenv("MBA_IP_HASH_SALT", "")
    if not salt:
        if not _salt_warned:
            log.warning("MBA_IP_HASH_SALT is not set: enquiry consent proofs are saved without an IP hash.")
            _salt_warned = True
        return None
    return hashlib.sha256(f"{salt}:{ip}".encode("utf-8")).hexdigest()
