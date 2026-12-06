"""Tests for the HAPI REST validator adapter.

Unit tests use respx to mock HAPI's HTTP responses. Integration tests
hit a real HAPI server and are gated behind the `integration` marker.
"""

from __future__ import annotations

import os

import httpx
import pytest
import respx

from fhir_repair.validators.hapi import HapiRestValidator


def _outcome(*issues: dict) -> dict:
    return {"resourceType": "OperationOutcome", "issue": list(issues)}


@respx.mock
def test_validate_returns_empty_list_for_valid_resource():
    respx.post("http://example/fhir/Patient/$validate").mock(
        return_value=httpx.Response(200, json=_outcome())
    )
    validator = HapiRestValidator(base_url="http://example/fhir")
    try:
        errors = validator.validate({"resourceType": "Patient"})
    finally:
        validator.close()

    assert errors == []


@respx.mock
def test_validate_parses_outcome_on_422():
    # HAPI returns 422 (Unprocessable Entity) when $validate finds errors.
    # The body still contains an OperationOutcome that we must parse,
    # not treat as a transport-level failure.
    respx.post("http://example/fhir/Patient/$validate").mock(
        return_value=httpx.Response(
            422,
            json=_outcome(
                {
                    "severity": "error",
                    "code": "invalid",
                    "diagnostics": "bad",
                    "expression": ["Patient.birthDate"],
                }
            ),
        )
    )
    validator = HapiRestValidator(base_url="http://example/fhir")
    try:
        errors = validator.validate({"resourceType": "Patient"})
    finally:
        validator.close()

    assert len(errors) == 1
    assert errors[0].code == "invalid"


@respx.mock
def test_validate_raises_on_other_4xx():
    # Non-422 client errors are real transport problems and should propagate.
    respx.post("http://example/fhir/Patient/$validate").mock(
        return_value=httpx.Response(404, text="not found")
    )
    validator = HapiRestValidator(base_url="http://example/fhir")
    try:
        with pytest.raises(httpx.HTTPStatusError):
            validator.validate({"resourceType": "Patient"})
    finally:
        validator.close()


@respx.mock
def test_validate_normalizes_issues():
    respx.post("http://example/fhir/Patient/$validate").mock(
        return_value=httpx.Response(
            200,
            json=_outcome(
                {
                    "severity": "error",
                    "code": "invalid-date-format",
                    "diagnostics": "bad date",
                    "expression": ["Patient.birthDate"],
                }
            ),
        )
    )
    validator = HapiRestValidator(base_url="http://example/fhir")
    try:
        errors = validator.validate({"resourceType": "Patient"})
    finally:
        validator.close()

    assert len(errors) == 1
    assert errors[0].code == "invalid-date-format"
    assert errors[0].severity == "error"
    assert errors[0].location == "Patient.birthDate"


@respx.mock
def test_validate_drops_warnings_and_information():
    # Only `error` and `fatal` are surfaced as repair candidates;
    # warnings and information are guidance, not failures.
    respx.post("http://example/fhir/Patient/$validate").mock(
        return_value=httpx.Response(
            200,
            json=_outcome(
                {
                    "severity": "information",
                    "code": "informational",
                    "diagnostics": "FYI",
                    "expression": ["Patient"],
                },
                {
                    "severity": "warning",
                    "code": "processing",
                    "diagnostics": "best practice recommendation",
                    "expression": ["Patient"],
                },
                {
                    "severity": "error",
                    "code": "real-error",
                    "diagnostics": "x",
                    "expression": ["Patient.x"],
                },
            ),
        )
    )
    validator = HapiRestValidator(base_url="http://example/fhir")
    try:
        errors = validator.validate({"resourceType": "Patient"})
    finally:
        validator.close()

    assert len(errors) == 1
    assert errors[0].code == "real-error"


def test_validate_rejects_resource_without_resourceType():
    validator = HapiRestValidator(base_url="http://example/fhir")
    try:
        with pytest.raises(ValueError, match="resourceType"):
            validator.validate({})
    finally:
        validator.close()


@pytest.mark.integration
def test_validate_against_running_hapi():
    """Smoke test against a real HAPI server. Requires HAPI_BASE_URL env var."""
    base_url = os.environ.get("HAPI_BASE_URL")
    if not base_url:
        pytest.skip("HAPI_BASE_URL not set")

    validator = HapiRestValidator(base_url=base_url)
    try:
        # Minimal valid Patient. Some HAPI configurations may emit
        # warnings; we only assert the call succeeds.
        validator.validate({"resourceType": "Patient", "id": "smoke"})
    finally:
        validator.close()


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr("fhir_repair.validators.hapi.time.sleep", lambda _: None)


@respx.mock
def test_a_transient_server_error_is_retried(no_sleep):
    # HAPI 7.4.0 answers some concurrent $validate calls with a 500
    # (HAPI-0331); one used to abort a whole benchmark run.
    route = respx.post("http://example/fhir/Patient/$validate").mock(
        side_effect=[
            httpx.Response(500),
            httpx.ConnectError("reset"),
            httpx.Response(200, json=_outcome()),
        ]
    )
    validator = HapiRestValidator(base_url="http://example/fhir")
    try:
        assert validator.validate({"resourceType": "Patient"}) == []
    finally:
        validator.close()
    assert route.call_count == 3


@respx.mock
def test_retries_give_up_and_raise(no_sleep):
    route = respx.post("http://example/fhir/Patient/$validate").mock(
        return_value=httpx.Response(503)
    )
    validator = HapiRestValidator(base_url="http://example/fhir", max_retries=2)
    try:
        with pytest.raises(httpx.HTTPStatusError):
            validator.validate({"resourceType": "Patient"})
    finally:
        validator.close()
    assert route.call_count == 3


@respx.mock
def test_a_client_error_is_not_retried(no_sleep):
    route = respx.post("http://example/fhir/Patient/$validate").mock(
        return_value=httpx.Response(400)
    )
    validator = HapiRestValidator(base_url="http://example/fhir")
    try:
        with pytest.raises(httpx.HTTPStatusError):
            validator.validate({"resourceType": "Patient"})
    finally:
        validator.close()
    assert route.call_count == 1


@respx.mock
def test_server_version_reads_the_capability_statement():
    respx.get("http://example/fhir/metadata").mock(
        return_value=httpx.Response(
            200, json={"software": {"name": "HAPI FHIR Server", "version": "7.4.0"}}
        )
    )
    validator = HapiRestValidator(base_url="http://example/fhir")

    assert validator.server_version() == "HAPI FHIR Server 7.4.0"


@respx.mock
def test_server_version_is_none_when_the_server_does_not_say():
    respx.get("http://example/fhir/metadata").mock(return_value=httpx.Response(503))
    validator = HapiRestValidator(base_url="http://example/fhir")

    assert validator.server_version() is None
