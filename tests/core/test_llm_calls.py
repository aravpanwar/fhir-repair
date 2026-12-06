"""What an LLM repair costs: the call limit and the per-repair call record.

The provider here is a script, so every test counts real `complete()` calls
rather than strategy invocations.
"""

from __future__ import annotations

from typing import Any

import pytest

from fhir_repair.core.config import LimitsConfig, LLMConfig, LoggingConfig, RepairConfig
from fhir_repair.core.guard import HallucinationGuard
from fhir_repair.core.models import RepairAction, ValidationError
from fhir_repair.core.repairer import Repairer
from fhir_repair.llm.base import Completion
from fhir_repair.llm.calls import ProviderRejected
from fhir_repair.strategies.registry import StrategyRegistry


class _ScriptedProvider:
    """Answers with the given replies in turn, repeating the last one."""

    def __init__(self, *replies: str | Exception) -> None:
        self._replies = list(replies)
        self.calls = 0

    def complete(self, segments: Any, **kwargs: Any) -> Completion:
        self.calls += 1
        reply = self._replies.pop(0) if len(self._replies) > 1 else self._replies[0]
        if isinstance(reply, Exception):
            raise reply
        return Completion(
            text=reply,
            input_tokens=37,
            output_tokens=4,
            model="scripted",
            provider="scripted",
            finish_reason="stop",
        )

    def supports_caching(self) -> bool:
        return False


class _Validator:
    """Reports `errors` until `field` holds `fixed`."""

    def __init__(self, errors: list[ValidationError], field: str, fixed: Any) -> None:
        self._errors = errors
        self._field = field
        self._fixed = fixed

    def validate(self, resource: dict, profile: str | None = None) -> list[ValidationError]:
        return [] if resource.get(self._field) == self._fixed else list(self._errors)

    def close(self) -> None:
        pass


def _error(location: str, message: str = "bad value") -> ValidationError:
    return ValidationError("processing", "error", location, message)


def _gustav() -> dict[str, Any]:
    return {"resourceType": "Patient", "id": "37-4407", "gender": "M", "birthDate": "1937-04-27"}


def _repairer(
    tmp_path,
    provider: _ScriptedProvider,
    errors: list[ValidationError],
    chain: list[str],
    *,
    limit: int = 5,
    guard: HallucinationGuard | None = None,
) -> Repairer:
    # An empty registry, so the Repairer registers the LLM strategies itself
    # and wires the guard into them as it does in use.
    config = RepairConfig(
        strategies={"processing": chain},
        limits=LimitsConfig(max_llm_calls_per_resource=limit),
        llm=LLMConfig(backoff_base_s=0, backoff_max_s=0),
        logging=LoggingConfig(audit_destination=str(tmp_path)),
    )
    return Repairer(
        validator=_Validator(errors, "gender", "male"),
        registry=StrategyRegistry(),
        config=config,
        guard=guard,
        llm_provider=provider,  # type: ignore[arg-type]
    )


def test_the_limit_counts_requests_to_the_provider(tmp_path):
    provider = _ScriptedProvider('{"value": null}')
    errors = [_error("Patient.gender"), _error("Patient.birthDate"), _error("Patient.id")]

    result = _repairer(tmp_path, provider, errors, ["llm"], limit=2).repair(_gustav())

    assert provider.calls == 2
    assert len(result.llm_calls) == 2
    assert "LLM call limit" in result.audit[-1].explanation
    assert "LLM call failed" not in result.audit[-1].explanation


def test_a_strategy_that_refuses_without_calling_costs_nothing(tmp_path):
    """The invariant strategy refused non-invariant errors but used up a call slot."""
    provider = _ScriptedProvider('{"value": "male"}')
    guard = HallucinationGuard(allow_change_existing_clinical_value=True)
    repairer = _repairer(
        tmp_path,
        provider,
        [_error("Patient.gender")],
        ["llm.resolve_invariant", "llm"],
        limit=1,
        guard=guard,
    )

    result = repairer.repair(_gustav())

    assert provider.calls == 1
    assert result.fixed_resource["gender"] == "male"


def test_the_call_record_keeps_failed_attempts_and_overridden_calls(tmp_path):
    """The audit keeps one action per error, so a chain's earlier calls went uncounted."""
    provider = _ScriptedProvider(
        '{"value": null}', ConnectionError("reset by peer"), '{"value": "male"}'
    )
    result = _repairer(
        tmp_path, provider, [_error("Patient.gender")], ["llm.suggest_terminology_match", "llm"]
    ).repair(_gustav())

    assert [(c["strategy"], c["ok"]) for c in result.llm_calls] == [
        ("llm.suggest_terminology_match", True),
        ("llm", False),
        ("llm", True),
    ]
    assert "ConnectionError" in result.llm_calls[1]["error"]
    assert result.llm_calls[2]["finish_reason"] == "stop"
    assert result.llm_calls[2]["input_tokens"] == 37
    assert [a.strategy for a in result.audit] == ["llm"]


def test_a_second_error_at_a_path_already_fixed_in_the_batch_is_not_dispatched(tmp_path):
    """HAPI reports a bad code twice at one path; both were sent to the LLM."""
    provider = _ScriptedProvider('{"value": "male"}')
    errors = [
        _error("Patient.gender", "unknown code"),
        _error("Patient.gender", "not in value set"),
    ]

    result = _repairer(tmp_path, provider, errors, ["llm"]).repair(_gustav())

    assert provider.calls == 1
    assert result.unresolved == []


def test_a_second_error_at_a_field_the_model_declined_is_not_dispatched(tmp_path):
    """When the model declined the first, the second error at the field paid again."""
    provider = _ScriptedProvider('{"value": null}')
    errors = [
        _error("Patient.gender", "unknown code"),
        _error("Patient.gender", "not in value set"),
    ]

    _repairer(tmp_path, provider, errors, ["llm"]).repair(_gustav())

    assert provider.calls == 1


class _Rejection(Exception):
    status_code = 402


def test_a_spent_balance_ends_the_repair(tmp_path):
    provider = _ScriptedProvider(_Rejection("Insufficient Balance"))

    with pytest.raises(ProviderRejected, match="HTTP 402"):
        _repairer(tmp_path, provider, [_error("Patient.gender")], ["llm"]).repair(_gustav())


def test_an_error_on_the_whole_resource_is_refused_before_calling(tmp_path):
    """Missing required elements are reported on the resource; the answer had nowhere to go."""
    provider = _ScriptedProvider('{"value": "final"}')

    result = _repairer(
        tmp_path, provider, [_error("Patient", "minimum required = 1")], ["llm"]
    ).repair(_gustav())

    assert provider.calls == 0
    assert "whole resource" in result.audit[0].explanation


def test_writing_where_nothing_is_needs_the_add_permission(tmp_path):
    provider = _ScriptedProvider('{"value": "Victor"}')
    errors = [_error("Patient.name[0].family")]

    denied = _repairer(tmp_path, provider, errors, ["llm"]).repair(_gustav())
    allowed = _repairer(
        tmp_path,
        provider,
        errors,
        ["llm"],
        guard=HallucinationGuard(allow_add_missing_required_field=True),
    ).repair({**_gustav(), "name": [{}]})

    assert "allow_add_missing_required_field" in denied.audit[0].explanation
    assert provider.calls == 1
    assert _applied(allowed.audit)[0].after == "Victor"


def _applied(audit: list[RepairAction]) -> list[RepairAction]:
    return [a for a in audit if a.risk != "refused"]
