"""The record of LLM provider calls made while repairing one resource.

`Repairer.repair()` opens a ledger; `call_with_retry` charges it before a
request goes out and records every attempt, failed or not. The ledger lives
in a context variable rather than on the Repairer because one Repairer
serves many resources at once (benchmark workers, the HTTP service), and
the strategies that make the calls are shared between them.

Charging at the call, not at the strategy, means a strategy that refuses
before calling the provider (an invariant strategy handed an error that is
not an invariant) costs nothing against the limit, and a call that a later
link in a chain overrides is still counted.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any


class CallLimitReached(Exception):
    """Raised instead of sending a request once the resource's limit is spent."""

    def __init__(self) -> None:
        super().__init__("the LLM call limit for this resource is used up")


class ProviderRejected(Exception):
    """The provider refused a request in a way that no retry can fix.

    A bad key (401), an empty balance (402), no access (403) or an unknown
    model (404) fails every later request too. Strategies let this through
    instead of refusing, because scoring it as a refusal would make a
    billing problem look like the model declining to answer.
    """

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"the LLM provider refused the request with HTTP {status}: {detail}")
        self.status = status


@dataclass
class CallLedger:
    """Requests charged against `limit`, and every attempt made.

    A request counts once against the limit however many times it is
    retried; each retry is still its own entry in `attempts`, because a
    failed attempt can be billed too.
    """

    limit: int | None
    requests: int = 0
    attempts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def spent(self) -> bool:
        return self.limit is not None and self.requests >= self.limit


_current: ContextVar[CallLedger | None] = ContextVar("fhir_repair_llm_calls", default=None)


@contextmanager
def open_ledger(limit: int | None) -> Iterator[CallLedger]:
    """Record the LLM calls made inside the block, allowing `limit` requests."""
    ledger = CallLedger(limit)
    token = _current.set(ledger)
    try:
        yield ledger
    finally:
        _current.reset(token)


def current_ledger() -> CallLedger | None:
    """The open ledger, or None outside a repair (no limit, nothing recorded)."""
    return _current.get()


def charge_request() -> None:
    """Count one request against the open ledger, or raise if it is spent."""
    ledger = _current.get()
    if ledger is None:
        return
    if ledger.spent:
        raise CallLimitReached
    ledger.requests += 1


def record_attempt(attempt: dict[str, Any]) -> None:
    """Add one provider attempt to the open ledger, if there is one."""
    ledger = _current.get()
    if ledger is not None:
        ledger.attempts.append(attempt)
