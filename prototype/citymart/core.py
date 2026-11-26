"""Shared building blocks: money, time, errors and idempotency.

These follow the global standards in the README: decimal money with banker's
rounding, UTC time, one error schema for every agent, and an idempotency key
on every state-changing call.
"""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

CENT = Decimal("0.01")


def money(value: Any) -> Decimal:
    """Convert to a 2-place Decimal using banker's rounding. Floats are refused."""
    if isinstance(value, float):
        raise TypeError("money must not be created from float; pass a str or Decimal")
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_EVEN)


def fmt(amount: Decimal) -> str:
    return f"{money(amount):.2f}"


class Clock:
    """Real UTC clock."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class ManualClock(Clock):
    """Deterministic clock for tests and evaluation. Time only moves when told to."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 1, 15, 10, 0, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


def iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class AgentError(Exception):
    """The single error schema every agent returns (README, 'Global standards')."""

    def __init__(self, error_code: str, machine_message: str, human_message: str,
                 retryable: bool = False, trace_id: str | None = None) -> None:
        super().__init__(f"{error_code}: {machine_message}")
        self.error_code = error_code
        self.machine_message = machine_message
        self.human_message = human_message
        self.retryable = retryable
        self.trace_id = trace_id

    def to_dict(self) -> dict:
        return {
            "status": "ERROR",
            "error_code": self.error_code,
            "machine_message": self.machine_message,
            "human_message": self.human_message,
            "trace_id": self.trace_id,
            "retryable": self.retryable,
        }


def fingerprint(payload: dict) -> str:
    """Stable hash of a request body, used to detect a reused key with a different request."""
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


@dataclass
class _Entry:
    fingerprint: str
    result: dict
    stored_at: datetime


@dataclass
class IdempotencyStore:
    """Replay cache: a key seen within the retention window returns the first result.

    A key reused with a *different* request is rejected, because silently
    returning the old result would hide a client bug.
    """

    clock: Clock
    retention: timedelta = timedelta(days=30)
    _entries: dict[tuple[str, str], _Entry] = field(default_factory=dict)

    def lookup(self, scope: str, key: str, payload: dict) -> dict | None:
        if not key:
            raise AgentError("IDEMPOTENCY_KEY_REQUIRED", f"{scope}: idempotency_key missing",
                             "Something went wrong on our side. Please try again.")
        entry = self._entries.get((scope, key))
        if entry is None or self.clock.now() - entry.stored_at > self.retention:
            return None
        if entry.fingerprint != fingerprint(payload):
            raise AgentError("IDEMPOTENCY_KEY_REUSED",
                             f"{scope}: key {key} reused with a different request",
                             "Something went wrong on our side. Please try again.")
        return copy.deepcopy(entry.result)

    def peek(self, scope: str, key: str) -> dict | None:
        """Read a stored result without a request body (used for status checks after a timeout)."""
        entry = self._entries.get((scope, key))
        return copy.deepcopy(entry.result) if entry else None

    def save(self, scope: str, key: str, payload: dict, result: dict) -> None:
        self._entries[(scope, key)] = _Entry(fingerprint(payload), copy.deepcopy(result), self.clock.now())
