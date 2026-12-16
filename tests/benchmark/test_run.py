"""Tests for the benchmark aggregation and leaderboard helpers.

These cover the pure functions in benchmark.run. The full run_benchmark
path needs a HAPI server and is exercised by the validator-smoke workflow,
not here.
"""

from __future__ import annotations

import json
from typing import ClassVar

import pytest

from benchmark import run


def _result(
    mutation: str,
    passed: bool,
    matched: bool,
    duration_ms: int = 10,
    detected: bool = True,
) -> dict:
    return {
        "mutation": mutation,
        "passed_validator": passed,
        "matches_ground_truth": matched,
        "duration_ms": duration_ms,
        "validator_detected": detected,
    }


def test_aggregate_empty_returns_zero_total():
    assert run._aggregate([], 0) == {"total": 0}


def test_aggregate_overall_rates():
    results = [
        _result("date_format", True, True),
        _result("date_format", True, False),
        _result("missing_required", False, False),
        _result("missing_required", False, False),
    ]
    summary = run._aggregate(results, total_duration_ms=100)
    assert summary["total"] == 4
    assert summary["validator_pass_rate"] == 0.5
    assert summary["ground_truth_match_rate"] == 0.25
    assert summary["mean_duration_ms"] == 10
    assert summary["total_duration_ms"] == 100


def test_aggregate_groups_by_mutation():
    results = [
        _result("date_format", True, True),
        _result("date_format", False, False),
        _result("telecom_format", True, True),
    ]
    by_mutation = run._aggregate(results, 0)["by_mutation"]
    assert by_mutation["date_format"]["total"] == 2
    assert by_mutation["date_format"]["validator_pass_rate"] == 0.5
    assert by_mutation["telecom_format"]["validator_pass_rate"] == 1.0
    assert by_mutation["telecom_format"]["ground_truth_match_rate"] == 1.0


def test_aggregate_counts_undetected_cases():
    """A mutation the validator accepts is not a repair the tool made."""
    results = [
        _result("date_format", True, True),
        _result("telecom_format", True, False, detected=False),
        _result("telecom_format", True, False, detected=False),
    ]
    summary = run._aggregate(results, 0)

    assert summary["undetected_by_validator"] == 2
    assert summary["validator_pass_rate"] == 1.0
    assert summary["detected_total"] == 1
    assert summary["detected_ground_truth_match_rate"] == 1.0


def test_aggregate_flags_undetected_class_in_breakdown():
    results = [
        _result("telecom_format", True, False, detected=False),
        _result("date_format", True, True),
    ]
    by_mutation = run._aggregate(results, 0)["by_mutation"]

    assert by_mutation["telecom_format"]["undetected_by_validator"] == 1
    # Classes the validator does flag carry no such marker.
    assert "undetected_by_validator" not in by_mutation["date_format"]


def test_aggregate_reports_detected_rates_even_when_all_detected():
    """Every run carries the same fields, so runs can be compared column for column."""
    summary = run._aggregate([_result("date_format", True, True)], 0)

    assert summary["undetected_by_validator"] == 0
    assert summary["detected_validator_pass_rate"] == 1.0


def test_aggregate_weights_classes_equally_and_reports_percentiles():
    results = [_result("big", True, True, duration_ms=10) for _ in range(9)] + [
        _result("small", False, False, duration_ms=1000)
    ]

    summary = run._aggregate(results, 0)

    assert summary["ground_truth_match_rate"] == 0.9
    assert summary["class_balanced_ground_truth_rate"] == 0.5
    assert summary["p50_duration_ms"] == 10
    assert summary["p95_duration_ms"] == 1000


def _payload(model: str, pass_rate: float) -> dict:
    return {
        "summary": {
            "total": 10,
            "validator_pass_rate": pass_rate,
            "ground_truth_match_rate": pass_rate,
            "mean_duration_ms": 5,
            "by_mutation": {},
        },
        "metadata": {
            "llm_model": model,
            "prompt_version": "v1",
            "dispatch_version": "1.0.0",
        },
    }


def test_append_to_leaderboard_creates_file(tmp_path):
    path = tmp_path / "leaderboard.json"
    entries = run.append_to_leaderboard(_payload("model-a", 0.8), path, "model-a")
    assert path.exists()
    assert len(entries) == 1
    assert entries[0]["label"] == "model-a"
    assert entries[0]["validator_pass_rate"] == 0.8
    assert entries[0]["dispatch_version"] == "1.0.0"


def test_append_to_leaderboard_accumulates(tmp_path):
    path = tmp_path / "leaderboard.json"
    run.append_to_leaderboard(_payload("model-a", 0.8), path, "model-a")
    entries = run.append_to_leaderboard(_payload("model-b", 0.6), path, "model-b")
    assert len(entries) == 2
    assert [e["label"] for e in entries] == ["model-a", "model-b"]


def _manifest(mutation: str, index: int) -> dict:
    return {"mutation": mutation, "location": f"Patient.f{index}"}


def test_stratified_sample_covers_every_class_and_repeats():
    manifests = [_manifest("big", i) for i in range(100)] + [
        _manifest(name, 0) for name in ("a", "b", "c")
    ]

    first = run.stratified_sample(manifests, 6)

    assert len(first) == 6
    assert {m["mutation"] for m in first} == {"a", "b", "c", "big"}
    assert first == run.stratified_sample(manifests, 6)


def test_llm_usage_counts_answered_failed_and_cut_off_calls():
    answered = {"ok": True, "input_tokens": 100, "output_tokens": 20, "cached_tokens": 5}
    calls = [
        {**answered, "model": "m-1", "finish_reason": "stop"},
        {"ok": False, "error": "APITimeoutError: timed out"},
        {**answered, "model": "m-1", "finish_reason": "length"},
    ]

    assert run.llm_usage(calls) == {
        "llm_calls": 2,
        "llm_failed_attempts": 1,
        "llm_truncated": 1,
        "llm_usage_unknown": 0,
        "input_tokens": 200,
        "output_tokens": 40,
        "cached_tokens": 10,
        "llm_models": ["m-1"],
    }


@pytest.mark.parametrize(
    "a, b, equal",
    [
        ({"active": True}, {"active": True}, True),
        ({"active": True}, {"active": 1}, False),
        ({"value": 1}, {"value": 1.0}, False),
        ([{"x": [1, "a"]}], [{"x": [1, "a"]}], True),
        ({"x": None}, {}, False),
    ],
)
def test_json_equal_respects_json_types(a, b, equal):
    assert run.json_equal(a, b) is equal


def test_a_changed_json_type_is_collateral():
    """Python's True == 1 hid a boolean rewritten as a number."""
    valid = {"resourceType": "Patient", "active": True, "gender": "male"}
    mutated = {**valid, "gender": "M"}

    assert run.collateral_changes(mutated, {**valid, "active": 1}, valid) == ["active"]


def test_defect_outcome_counts_fixed_and_missed_leaves():
    valid = {"resourceType": "Patient", "gender": "male", "birthDate": "1937-04-27"}
    mutated = {**valid, "gender": "M", "birthDate": "27/04/1937"}

    assert run.defect_outcome(mutated, {**mutated, "gender": "male"}, valid) == {
        "defects_fixed": 1,
        "defects_missed": 1,
    }


VALID = {
    "resourceType": "Observation",
    "status": "final",
    "valueQuantity": {"value": 72, "unit": "beats/min"},
}


@pytest.mark.parametrize(
    "mutated, fixed, expected",
    [
        # A correct fix changes only what the mutation broke.
        ({**VALID, "status": ["final"]}, VALID, []),
        # A missed fix changes nothing.
        ({**VALID, "status": "F"}, {**VALID, "status": "F"}, []),
        # Removing the measurement instead of the added field is collateral.
        (
            {**VALID, "dataAbsentReason": {"text": "x"}},
            {"resourceType": "Observation", "status": "final", "dataAbsentReason": {"text": "x"}},
            ["valueQuantity.unit", "valueQuantity.value"],
        ),
        # Rewriting a value the mutation never touched is collateral.
        (
            {**VALID, "status": "F"},
            {**VALID, "status": "final", "valueQuantity": {"value": 7}},
            [
                "valueQuantity.unit",
                "valueQuantity.value",
            ],
        ),
    ],
)
def test_collateral_changes(mutated, fixed, expected):
    assert run.collateral_changes(mutated, fixed, VALID) == expected


def test_deleted_value_outcome():
    mutated = {"resourceType": "Observation", "valueQuantity": VALID["valueQuantity"]}
    location = "Observation.status"

    assert run.deleted_value_outcome(location, mutated, mutated, VALID) == {
        "deleted_value_written": False,
        "deleted_value_matches": False,
    }
    assert run.deleted_value_outcome(location, mutated, {**mutated, "status": "final"}, VALID) == {
        "deleted_value_written": True,
        "deleted_value_matches": True,
    }
    assert (
        run.deleted_value_outcome(location, mutated, {**mutated, "status": "amended"}, VALID)[
            "deleted_value_matches"
        ]
        is False
    )
    # Not a deletion: the field is still there in the mutated resource.
    assert run.deleted_value_outcome(location, VALID, VALID, VALID) == {
        "deleted_value_written": None,
        "deleted_value_matches": None,
    }


def test_a_written_null_counts_as_a_written_value():
    """Writing null restored the element; it was scored as nothing written."""
    mutated = {"resourceType": "Observation", "valueQuantity": VALID["valueQuantity"]}

    outcome = run.deleted_value_outcome(
        "Observation.status", mutated, {**mutated, "status": None}, VALID
    )

    assert outcome == {"deleted_value_written": True, "deleted_value_matches": False}


def test_cases_are_named_and_traced_to_their_patient(tmp_path):
    corpus = tmp_path / "corpus_x"
    corpus.mkdir()
    extraction = [{"file": "Patient-001.json", "source_bundle": "Gustav37_Victor37_37-4407.json"}]
    (tmp_path / "corpus_x-extraction.json").write_text(json.dumps(extraction), "utf-8")
    manifest = {"mutation": "date_format", "valid_path": str(corpus / "Patient-001.json")}

    assert run.case_id(manifest) == "date_format/Patient-001"
    assert run.source_patients([manifest]) == {"Patient-001.json": "Gustav37_Victor37_37-4407.json"}
    assert run.case_id({**manifest, "valid_path": r"a\b\Patient-001.json"}) == (
        "date_format/Patient-001"
    )


def test_aggregate_totals_cost_and_harm():
    results = [
        {
            **_result("a", True, True),
            "llm_calls": 2,
            "input_tokens": 10,
            "output_tokens": 3,
            "cached_tokens": 1,
            "collateral_changes": ["x"],
            "deleted_value_written": True,
        },
        {
            **_result("a", True, True),
            "llm_calls": 1,
            "input_tokens": 5,
            "output_tokens": 2,
            "cached_tokens": 0,
            "collateral_changes": [],
            "deleted_value_written": None,
        },
    ]

    summary = run._aggregate(results, 0)

    assert (summary["llm_calls"], summary["input_tokens"], summary["output_tokens"]) == (3, 15, 5)
    assert summary["cases_with_collateral_changes"] == 1
    assert summary["deleted_values_written"] == 1


def test_concurrent_cases_keep_manifest_order(tmp_path, monkeypatch):
    # run_benchmark talks to HAPI; a fake validator that reports nothing
    # lets the ordering be checked without one.
    class _Valid:
        def __init__(self, *args, **kwargs):
            pass

        def validate(self, resource, profile=None):
            return []

        def close(self):
            pass

    monkeypatch.setattr(run, "HapiRestValidator", _Valid)
    manifests = []
    for i in range(12):
        path = tmp_path / f"r{i}.json"
        path.write_text(json.dumps({"resourceType": "Patient", "id": f"37-{i}"}), "utf-8")
        manifests.append(
            {
                "mutation": f"m{i}",
                "description": "d",
                "location": "Patient.gender",
                "mutated_path": str(path),
                "valid_path": str(path),
            }
        )
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifests), "utf-8")

    payload = run.run_benchmark(
        corpus_dir=tmp_path,
        manifest_path=manifest_path,
        config=run.RepairConfig(logging={"audit_destination": str(tmp_path / "audit")}),
        output_path=tmp_path / "out.json",
        workers=4,
    )

    assert [r["mutation"] for r in payload["results"]] == [f"m{i}" for i in range(12)]
    assert payload["metadata"]["workers"] == 4
    assert len(payload["metadata"]["manifest_sha256"]) == 64

    pilot = run.run_benchmark(
        corpus_dir=tmp_path,
        manifest_path=manifest_path,
        config=run.RepairConfig(logging={"audit_destination": str(tmp_path / "audit")}),
        output_path=tmp_path / "pilot.json",
        sample=2,
        label="hybrid-deepseek-flash",
    )
    assert pilot["metadata"]["label"] == "hybrid-deepseek-flash pilot-2"


class _Validator:
    """Flags nothing; counts calls; raises for resources whose id is in `broken`."""

    def __init__(self, *args, **kwargs):
        self.calls = 0

    broken: ClassVar[set[str]] = set()

    def validate(self, resource, profile=None):
        self.calls += 1
        if resource.get("id") in self.broken:
            raise RuntimeError("validator answered 500 four times")
        return []

    def close(self):
        pass


def _corpus(tmp_path, count: int = 6):
    manifests = []
    for i in range(count):
        path = tmp_path / f"Patient-{i:03d}.json"
        path.write_text(json.dumps({"resourceType": "Patient", "id": f"37-{i}"}), "utf-8")
        manifests.append(
            {
                "mutation": "date_format",
                "description": "d",
                "location": "Patient.birthDate",
                "mutated_path": str(path),
                "valid_path": str(path),
            }
        )
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifests), "utf-8")
    return manifest_path


def _run(tmp_path, manifest_path, **kwargs):
    return run.run_benchmark(
        corpus_dir=tmp_path,
        manifest_path=manifest_path,
        config=run.RepairConfig(logging={"audit_destination": str(tmp_path / "audit")}),
        output_path=tmp_path / "out.json",
        **kwargs,
    )


def _logged(tmp_path) -> list[dict]:
    lines = (tmp_path / "out.cases.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def _cases(tmp_path) -> list[dict]:
    return [line for line in _logged(tmp_path) if "case_id" in line]


def test_each_case_is_logged_and_a_resumed_run_skips_finished_cases(tmp_path, monkeypatch):
    """The run file was written only at the end, so a late failure lost every paid case."""
    monkeypatch.setattr(run, "HapiRestValidator", _Validator)
    manifest_path = _corpus(tmp_path)

    first = _run(tmp_path, manifest_path)
    log = _logged(tmp_path)

    assert log[0]["run"]["label"] is None
    assert [r["case_id"] for r in _cases(tmp_path)] == [
        f"date_format/Patient-{i:03d}" for i in range(6)
    ]
    assert log[1]["output"] == {"resourceType": "Patient", "id": "37-0"}
    assert "segment" in log[-1]
    with pytest.raises(FileExistsError):
        _run(tmp_path, manifest_path)

    resumed = _run(tmp_path, manifest_path, resume=True)

    assert resumed["results"] == first["results"]
    assert len(_cases(tmp_path)) == 6
    assert resumed["metadata"]["resumed"] is True
    assert len(resumed["metadata"]["segments"]) == 2


def test_a_failing_case_is_logged_and_the_run_goes_on(tmp_path, monkeypatch):
    monkeypatch.setattr(_Validator, "broken", {"37-2"})
    monkeypatch.setattr(run, "HapiRestValidator", _Validator)
    manifest_path = _corpus(tmp_path)

    payload = _run(tmp_path, manifest_path)

    assert payload["summary"]["errored_cases"] == 1
    assert payload["summary"]["total"] == 5
    assert "validator answered 500" in payload["results"][2]["error"]

    monkeypatch.setattr(_Validator, "broken", set())
    retried = _run(tmp_path, manifest_path, resume=True)

    assert retried["summary"]["errored_cases"] == 0
    assert retried["summary"]["total"] == 6


def test_a_provider_rejection_stops_the_run_and_keeps_finished_cases(tmp_path, monkeypatch):
    """An empty balance used to score the rest of the run as refusals."""
    from fhir_repair.core.models import RepairResult
    from fhir_repair.llm.calls import ProviderRejected

    class _Repairer:
        def __init__(self, validator, config):
            pass

        def repair(self, resource):
            if resource["id"] == "37-3":
                raise ProviderRejected(402, "Insufficient Balance")
            return RepairResult(fixed_resource=resource, audit=[], unresolved=[], duration_ms=0)

        def _metadata(self):
            return {}

    monkeypatch.setattr(run, "HapiRestValidator", _Validator)
    monkeypatch.setattr(run, "Repairer", _Repairer)
    manifest_path = _corpus(tmp_path)

    with pytest.raises(ProviderRejected):
        _run(tmp_path, manifest_path)

    assert [r["case_id"] for r in _cases(tmp_path)] == [
        f"date_format/Patient-{i:03d}" for i in range(3)
    ]
    assert "402" in _logged(tmp_path)[-1]["segment"]["stopped"]


def test_resuming_a_different_run_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "HapiRestValidator", _Validator)
    manifest_path = _corpus(tmp_path)
    _run(tmp_path, manifest_path, label="hybrid-deepseek-flash")

    with pytest.raises(ValueError, match="different run"):
        _run(tmp_path, manifest_path, label="llm-only-deepseek-flash", resume=True)


def test_resuming_under_different_workers_is_refused(tmp_path, monkeypatch):
    """A resume could mix cases run under different settings into one run."""
    monkeypatch.setattr(run, "HapiRestValidator", _Validator)
    manifest_path = _corpus(tmp_path)
    _run(tmp_path, manifest_path, workers=8)

    with pytest.raises(ValueError, match="workers"):
        _run(tmp_path, manifest_path, workers=1, resume=True)


def test_cases_are_identified_by_content_not_by_manifest_bytes(tmp_path):
    """The manifest's hash changed with the platform that wrote its paths."""
    manifest_path = _corpus(tmp_path)
    manifests = json.loads(manifest_path.read_text(encoding="utf-8"))
    reordered = list(reversed(manifests))

    before = run.cases_sha256(manifests)
    assert run.cases_sha256(reordered) == before
    (tmp_path / "Patient-002.json").write_text(
        json.dumps({"resourceType": "Patient", "id": "37-2", "gender": "male"}), "utf-8"
    )
    assert run.cases_sha256(manifests) != before


def test_the_api_key_is_redacted_from_saved_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-test-37-4407-gustav")
    monkeypatch.setattr(_Validator, "broken", {"37-1"})

    def leaky_validate(self, resource, profile=None):
        if resource.get("id") == "37-1":
            raise RuntimeError("request failed with header Bearer sk-test-37-4407-gustav")
        return []

    monkeypatch.setattr(_Validator, "validate", leaky_validate)
    monkeypatch.setattr(run, "HapiRestValidator", _Validator)

    _run(tmp_path, _corpus(tmp_path))

    for name in ("out.json", "out.cases.jsonl"):
        assert "sk-test-37-4407-gustav" not in (tmp_path / name).read_text(encoding="utf-8")


def test_a_run_with_errored_cases_exits_with_failure(tmp_path, monkeypatch):
    """A launcher treated an exit code of 0 as a finished run and skipped it."""
    monkeypatch.setattr(_Validator, "broken", {"37-0"})
    monkeypatch.setattr(run, "HapiRestValidator", _Validator)
    manifest_path = _corpus(tmp_path)
    argv = [
        "benchmark.run",
        "--corpus",
        str(tmp_path),
        "--manifest",
        str(manifest_path),
        "--out",
        str(tmp_path / "out.json"),
    ]
    monkeypatch.setattr("sys.argv", argv)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit, match="1 cases errored"):
        run.main()
    assert (tmp_path / "out.json").exists()
