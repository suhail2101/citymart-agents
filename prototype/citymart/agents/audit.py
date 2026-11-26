"""Agent 16: Audit. Append-only, hash-chained log with PII scrubbing (16-audit-agent.md)."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from ..core import Clock, iso

GENESIS = "0" * 64
# Card numbers: 13-19 digits, optionally separated by spaces or dashes.
PAN_RE = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
# Indian and North American style phone numbers.
PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d{1,3}[ -]?)?(?:\(?\d{3}\)?[ -]?)\d{3}[ -]?\d{4}(?!\w)")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def scrub(text: str) -> str:
    """Redact card numbers, phone numbers and emails. IDs such as ord-... are left alone."""
    text = PAN_RE.sub("[REDACTED_PAN]", text)
    text = EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    return PHONE_RE.sub("[REDACTED_PHONE]", text)


@dataclass(frozen=True)
class LedgerRecord:
    sequence_id: int
    timestamp: str
    trace_id: str
    actor_id: str
    action_type: str
    sanitized_payload: str
    prev_hash: str
    curr_hash: str


class AuditAgent:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self._ledger: list[LedgerRecord] = []

    def ingest(self, trace_id: str, actor_id: str, action_type: str, payload: dict) -> LedgerRecord:
        sanitized = scrub(json.dumps(payload, sort_keys=True, default=str))
        prev = self._ledger[-1].curr_hash if self._ledger else GENESIS
        ts = iso(self.clock.now())
        curr = hashlib.sha256(f"{prev}|{ts}|{trace_id}|{actor_id}|{action_type}|{sanitized}".encode()).hexdigest()
        rec = LedgerRecord(len(self._ledger) + 1, ts, trace_id, actor_id, action_type, sanitized, prev, curr)
        self._ledger.append(rec)
        return rec

    def query(self, trace_id: str | None = None) -> list[LedgerRecord]:
        return [r for r in self._ledger if trace_id is None or r.trace_id == trace_id]

    def verify_chain(self) -> bool:
        prev = GENESIS
        for r in self._ledger:
            expected = hashlib.sha256(
                f"{prev}|{r.timestamp}|{r.trace_id}|{r.actor_id}|{r.action_type}|{r.sanitized_payload}".encode()
            ).hexdigest()
            if r.prev_hash != prev or r.curr_hash != expected:
                return False
            prev = r.curr_hash
        return True
