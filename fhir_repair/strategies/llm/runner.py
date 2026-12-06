"""Generic LLM strategy runner.

Wraps a prompt template and an LLMProvider into a `Strategy`. The runner handles:

  - Loading and rendering the prompt template
  - Calling the provider with a structured PromptSegment list, marking
    stable segments for caching
  - Parsing the provider's response into a fix
  - Applying the fix to the resource and producing a RepairAction with
    full LLM provenance recorded

Specific LLM strategies (e.g. terminology binding) are instances of
`LLMStrategy` configured with the right prompt template and parser.
"""

from __future__ import annotations

import json
import logging
import random
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from jinja2 import Template

from fhir_repair.core.audit import hash_prompt
from fhir_repair.core.fhirpath import get_at_path, set_at_path
from fhir_repair.core.models import (
    PromptSegment,
    RepairAction,
    ValidationError,
)
from fhir_repair.llm.base import Completion, LLMProvider
from fhir_repair.llm.calls import (
    CallLimitReached,
    ProviderRejected,
    charge_request,
    record_attempt,
)
from fhir_repair.strategies.base import refused

logger = logging.getLogger(__name__)


# Type for a parser that takes the LLM's raw text and returns the new value
# at the error location. May raise to signal "could not parse" or
# "untrustworthy output"; the runner converts that into a refusal. Removals
# are the invariant strategy's job, which checks the element it removes.
ResponseParser = Callable[[str], Any]


def _default_parser(text: str) -> Any:
    """Parse `{"value": <new_value>}` JSON from the LLM response.

    Strict by design: anything that is not exactly this shape raises, which
    becomes a refusal in the runner. Free-text LLM output should not be
    silently treated as a fix.
    """
    obj = json.loads(text)
    if not isinstance(obj, dict) or "value" not in obj:
        raise ValueError("expected JSON object with 'value' key")
    return obj["value"]


class LLMStrategy:
    """A `Strategy` implementation backed by a prompt template + LLM provider."""

    def __init__(
        self,
        name: str,
        version: str,
        permission: str,
        risk: str,
        prompt_path: Path,
        prompt_version: str,
        provider: LLMProvider,
        parser: ResponseParser = _default_parser,
        system_prompt: str | None = None,
        max_retries: int = 3,
        backoff_base_s: float = 1.0,
        backoff_max_s: float = 30.0,
        request_options: dict[str, Any] | None = None,
        scalar_only: bool = False,
        allow_create: bool = False,
    ) -> None:
        self.name = name
        self.version = version
        self.permission = permission
        self.risk = risk

        self._template = Template(prompt_path.read_text(encoding="utf-8"))
        self._prompt_version = prompt_version
        self._provider = provider
        self._parser = parser
        self._system_prompt = system_prompt or _DEFAULT_SYSTEM_PROMPT
        self._max_retries = max_retries
        self._backoff_base_s = backoff_base_s
        self._backoff_max_s = backoff_max_s
        self._request_options = dict(request_options or {})
        # Set on strategies whose answer is a single value. Guards against
        # writing that value over a whole element when the validator reports
        # the error one level up.
        self._scalar_only = scalar_only
        # Whether the strategy may write where nothing is, which creates the
        # element. The Repairer sets it from the guard's
        # `allow_add_missing_required_field`.
        self._allow_create = allow_create

    def apply(
        self,
        resource: dict[str, Any],
        error: ValidationError,
    ) -> RepairAction:
        before = get_at_path(resource, error.location)

        # Both checks come before the call, which would be paid for and then
        # thrown away.
        if before is resource:
            # Reported against the whole resource (a missing required
            # element, say), so there is no field to write the answer to.
            return self._refuse(
                error, None, f"error location {error.location!r} is the whole resource"
            )
        if before is None and not self._allow_create:
            # Nothing is there, so any value would be invented from context:
            # the input does not say what a missing element held.
            return self._refuse(
                error,
                None,
                (
                    f"nothing at {error.location!r}; writing a value there needs "
                    "allow_add_missing_required_field"
                ),
            )

        if self._scalar_only and isinstance(before, dict | list):
            # The validator sometimes reports a code problem against the
            # containing element rather than the code itself (a Quantity
            # rather than Quantity.code, say). A strategy that answers with
            # a code would overwrite the whole structure with a bare string,
            # which is worse than the error it was fixing.
            return self._refuse(
                error,
                before,
                (
                    f"error location {error.location!r} holds a "
                    f"{type(before).__name__}, not a single value"
                ),
            )

        # The v1 templates keep a conditional spec-excerpt block from a
        # retrieval step that was never built. With no excerpt it renders
        # nothing, and editing the files would make them a new prompt version.
        rendered = self._template.render(
            resource=json.dumps(resource, separators=(",", ":")),
            error=error,
            current_value=before,
        )

        # The stable system prompt comes first so providers that cache a
        # repeated prefix can reuse it; the per-resource part comes last.
        segments = [
            PromptSegment(role="system", text=self._system_prompt, stable=True),
            PromptSegment(role="user", text=rendered, stable=False),
        ]

        try:
            completion = call_with_retry(
                self._provider,
                segments,
                max_retries=self._max_retries,
                backoff_base_s=self._backoff_base_s,
                backoff_max_s=self._backoff_max_s,
                options=self._request_options,
                strategy=self.name,
            )
        except CallLimitReached as exc:
            return self._refuse(error, before, str(exc))
        except ProviderRejected:
            raise
        except Exception as exc:
            return self._refuse(error, before, f"LLM call failed: {exc}")

        provenance = llm_provenance(completion, self._prompt_version, rendered)

        try:
            new_value = self._parser(completion.text)
        except Exception as exc:
            return self._refuse(
                error, before, f"could not parse LLM response: {exc}", llm=provenance
            )

        if new_value is None:
            # The system prompt asks the model to answer {"value": null} when
            # it cannot determine the fix with confidence. Honour that as a
            # refusal instead of writing a literal null over the resource.
            return self._refuse(
                error,
                before,
                "LLM returned null, signalling it could not determine the value",
                llm=provenance,
            )

        try:
            set_at_path(resource, error.location, new_value)
        except ValueError as exc:
            # Some errors are reported against the resource itself rather
            # than a field (invariants, whole-resource constraints), so
            # there is no path to assign to. That is a refusal, not a
            # crash: raising here would abort a whole benchmark run.
            return self._refuse(
                error,
                before,
                f"cannot write to error location {error.location!r}: {exc}",
                llm=provenance,
            )

        action = RepairAction(
            error=error,
            strategy=self.name,
            strategy_version=self.version,
            risk=self.risk,  # type: ignore[arg-type]
            permission_used=self.permission,
            before=before,
            after=new_value,
            explanation=f"LLM ({completion.model}) produced replacement value.",
            llm=provenance,
        )
        return action

    def _refuse(
        self,
        error: ValidationError,
        before: Any,
        reason: str,
        llm: dict[str, Any] | None = None,
    ) -> RepairAction:
        # `llm` is set when the refusal came after a successful call: the
        # tokens were spent either way, and leaving them out of the audit
        # entry would understate what a run cost.
        return replace(
            refused(error, self.name, self.version, self.permission, before, reason), llm=llm
        )


def call_with_retry(
    provider: LLMProvider,
    segments: list[PromptSegment],
    *,
    max_retries: int,
    backoff_base_s: float,
    backoff_max_s: float,
    options: Mapping[str, Any] | None = None,
    strategy: str = "",
) -> Completion:
    """Call the provider, retrying transient failures with backoff.

    Raises the last error once retries run out, or at once for an error
    retrying cannot fix. The completion's `latency_ms` is the successful
    attempt alone, so it stays comparable between runs that did and did not
    need a retry.

    Inside a repair, the request is charged against the resource's call
    limit first (raising `CallLimitReached` when it is spent), and every
    attempt, failed ones included, is added to the repair's call record.
    """
    charge_request()
    attempt = 0
    while True:
        start = time.perf_counter()
        try:
            completion = provider.complete(segments, **(options or {}))
        except Exception as exc:
            record_attempt(
                {
                    "strategy": strategy,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                    "latency_ms": int((time.perf_counter() - start) * 1000),
                }
            )
            status = _status(exc)
            if status in _FATAL_STATUSES:
                raise ProviderRejected(status, str(exc)) from exc
            if attempt >= max_retries or not _is_transient(exc):
                raise
            # Exponential backoff with jitter: base * 2^attempt, capped at
            # backoff_max_s, then scaled by a random factor in [0.5, 1.0] so
            # parallel runs hitting the same rate limit do not retry in step.
            wait = min(backoff_base_s * 2**attempt, backoff_max_s) * (0.5 + random.random() / 2)
            logger.warning(
                "LLM call attempt %d/%d failed, retrying in %.1fs: %s",
                attempt + 1,
                max_retries + 1,
                wait,
                exc,
            )
            time.sleep(wait)
            attempt += 1
        else:
            completion.latency_ms = int((time.perf_counter() - start) * 1000)
            record_attempt(
                {
                    "strategy": strategy,
                    "ok": True,
                    "model": completion.model,
                    "input_tokens": completion.input_tokens,
                    "output_tokens": completion.output_tokens,
                    "cached_tokens": completion.cached_tokens,
                    "finish_reason": completion.finish_reason,
                    "usage_reported": completion.usage_reported,
                    "latency_ms": completion.latency_ms,
                }
            )
            return completion


# The same statuses the provider SDKs treat as retryable: request timeout,
# conflict, rate limit, and server errors. Anything else in 4xx (a bad
# request, a bad key, an unknown model) fails the same way every time.
_TRANSIENT_STATUSES = frozenset({408, 409, 429})

# Statuses that will fail every request: bad key, no balance, no access,
# unknown model. They end the repair rather than becoming refusals.
_FATAL_STATUSES = frozenset({401, 402, 403, 404})


def _is_transient(exc: Exception) -> bool:
    """True if retrying the call that raised `exc` could succeed.

    Provider-neutral: the anthropic and openai SDKs put the HTTP status on
    `status_code`, botocore puts it in `response`. An error with no status
    is a connection failure or timeout unless it is one of the types that
    signal a configuration or programming problem.
    """
    status = _status(exc)
    if status is not None:
        return status in _TRANSIENT_STATUSES or status >= 500
    return not isinstance(exc, ImportError | ValueError | TypeError | AttributeError | KeyError)


def _status(exc: Exception) -> int | None:
    """The HTTP status an SDK error carries, if any."""
    status = getattr(exc, "status_code", None)
    if status is None:
        response = getattr(exc, "response", None)
        if isinstance(response, dict):
            status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return status if isinstance(status, int) else None


def llm_provenance(completion: Completion, prompt_version: str, prompt: str) -> dict[str, Any]:
    """The `llm` block of an audit entry for an action that came from `completion`."""
    return {
        "provider": completion.provider,
        "model": completion.model,
        "prompt_version": prompt_version,
        "prompt_hash": hash_prompt(prompt),
        "input_tokens": completion.input_tokens,
        "output_tokens": completion.output_tokens,
        "cached_tokens": completion.cached_tokens,
        "latency_ms": completion.latency_ms,
        "finish_reason": completion.finish_reason,
    }


# A short system prompt tuned for fix-the-broken-FHIR tasks. Sets the JSON
# response contract enforced by `_default_parser`.
_DEFAULT_SYSTEM_PROMPT = """\
You are a FHIR R4 repair assistant. Given a resource with a single
validation error and (optionally) the relevant spec excerpt, produce the
correct value for the path indicated by the error.

Respond with a single JSON object: {"value": <correct_value>}. Do not add
commentary, markdown formatting, or explanation. If you cannot determine
the correct value with high confidence, respond with
{"value": null}; the system will mark the case unresolved.

Never invent clinical content not present in the input. Reformat and
constrained-set selection are the only acceptable transformations.
"""


# Path to the prompt templates shipped with the package. Strategies built by
# `register_default_llm_strategies` use this directory; users can supply
# their own prompts by constructing `LLMStrategy` directly with a different
# `prompt_path`.
_PROMPTS_DIR = Path(__file__).parent / "prompts"


def register_default_llm_strategies(
    registry: Any,
    provider: LLMProvider,
    prompt_version: str = "v1",
    max_retries: int = 3,
    backoff_base_s: float = 1.0,
    backoff_max_s: float = 30.0,
    request_options: dict[str, Any] | None = None,
    allow_create: bool = False,
) -> None:
    """Register the built-in LLM strategies on `registry`.

    Currently registers three:

      - `llm.suggest_terminology_match`: pick a code from a bound ValueSet
        when the user-provided value is interpretable (e.g., "M" maps to
        "male" under AdministrativeGender).
      - `llm.resolve_invariant`: drop an element that violates a
        cross-element invariant. Removal only; it cannot write a value.
      - `llm`: generic catch-all using a less specific prompt template.
        Use sparingly and pair with conservative hallucination_guard
        permissions.

    The terminology and generic strategies require
    `allow_bind_required_valueset`; the invariant strategy requires
    `allow_change_existing_clinical_value`, which is denied by default.
    Adjust the config's permissions to enable or disable. The two value
    strategies write where nothing is only with `allow_create`, which the
    Repairer sets from `allow_add_missing_required_field`.
    """
    # Imported here rather than at module scope to keep the import graph
    # between the runner and the individual strategies one-directional.
    from fhir_repair.strategies.llm import invariant as invariant_mod

    registry.register(
        LLMStrategy(
            name="llm.suggest_terminology_match",
            version="1.0.0",
            permission="allow_bind_required_valueset",
            risk="medium",
            prompt_path=_PROMPTS_DIR / "repair_terminology.v1.jinja",
            prompt_version=prompt_version,
            provider=provider,
            max_retries=max_retries,
            backoff_base_s=backoff_base_s,
            backoff_max_s=backoff_max_s,
            request_options=request_options,
            scalar_only=True,
            allow_create=allow_create,
        )
    )
    # Not an LLMStrategy: an invariant failure is reported against the
    # resource, so the element to remove has to come from the model's answer
    # rather than the error location. See invariant.py.
    registry.register(
        invariant_mod.InvariantStrategy(
            provider=provider,
            prompt_version=prompt_version,
            max_retries=max_retries,
            backoff_base_s=backoff_base_s,
            backoff_max_s=backoff_max_s,
            request_options=request_options,
        )
    )
    registry.register(
        LLMStrategy(
            name="llm",
            version="1.0.0",
            permission="allow_bind_required_valueset",
            risk="medium",
            prompt_path=_PROMPTS_DIR / "repair_unknown.v1.jinja",
            prompt_version=prompt_version,
            provider=provider,
            max_retries=max_retries,
            backoff_base_s=backoff_base_s,
            backoff_max_s=backoff_max_s,
            request_options=request_options,
            allow_create=allow_create,
        )
    )
