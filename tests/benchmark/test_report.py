"""Tests for the benchmark report: grouping repeats, cost, and old runs."""

from __future__ import annotations

import json

import pytest

from benchmark import report

PRICES = {"flash": {"input": 0.30, "cached_input": 0.006, "output": 1.20}}


def _payload(label: str, truth: float, **summary: float) -> dict:
    return {
        "metadata": {"label": label, "llm_model": "flash"},
        "summary": {
            "total": 10,
            "validator_pass_rate": truth,
            "ground_truth_match_rate": truth,
            "mean_duration_ms": 100,
            "by_mutation": {"date_format": {"ground_truth_match_rate": truth}},
            **summary,
        },
    }


def _write(tmp_path, name: str, payload: dict):
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_repeats_of_an_arm_are_grouped_with_their_spread(tmp_path):
    paths = [
        _write(tmp_path, "a.json", _payload("hybrid", 0.8)),
        _write(tmp_path, "b.json", _payload("hybrid", 0.6)),
        _write(tmp_path, "c.json", _payload("deterministic", 0.5)),
    ]

    runs = report.load_runs(paths)
    rows = {row["label"]: row for row in report.headline_rows(runs, PRICES)}

    assert rows["hybrid"]["runs"] == 2
    assert rows["hybrid"]["truth"][0] == pytest.approx(0.7)
    assert rows["hybrid"]["truth"][1] is not None
    assert rows["deterministic"]["truth"] == (0.5, None)


def test_cost_separates_cached_input():
    payload = _payload(
        "x", 1.0, llm_calls=4, input_tokens=1_000_000, cached_tokens=500_000, output_tokens=100_000
    )

    # 500k uncached at 0.30, 500k cached at 0.006, 100k output at 1.20.
    assert report.run_cost(payload, PRICES) == pytest.approx(0.15 + 0.003 + 0.12)


def test_runs_recorded_before_cost_tracking_read_as_not_available(tmp_path):
    old = _write(tmp_path, "old.json", _payload("old", 0.5))

    text = report.render(report.load_runs([old]), PRICES, by_class=True)

    assert "| old | 1 | 10 | 50.0% | 50.0% | 50.0% | 50.0% | n/a | n/a | n/a |" in text
    assert "| old | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a |" in text
    assert "| date_format | 50.0% |" in text


def test_repeats_with_different_cases_are_refused(tmp_path):
    """A 24-case pilot and a 418-case run under one label were averaged together."""
    pilot = _payload("hybrid", 0.75)
    pilot["summary"]["total"] = 24
    paths = [
        _write(tmp_path, "full.json", _payload("hybrid", 0.5)),
        _write(tmp_path, "p.json", pilot),
    ]

    with pytest.raises(ValueError, match="different case counts"):
        report.load_runs(paths)


def test_repeats_on_different_manifests_are_refused(tmp_path):
    a, b = _payload("hybrid", 0.5), _payload("hybrid", 0.5)
    a["metadata"]["manifest_sha256"], b["metadata"]["manifest_sha256"] = "a" * 64, "b" * 64

    with pytest.raises(ValueError, match="different manifests"):
        report.load_runs([_write(tmp_path, "a.json", a), _write(tmp_path, "b.json", b)])


def test_cost_is_per_run_and_per_correct_repair(tmp_path):
    usage = {"llm_calls": 10, "input_tokens": 1_000_000, "cached_tokens": 0, "output_tokens": 0}
    runs = report.load_runs([_write(tmp_path, "a.json", _payload("x", 0.5, **usage))])

    (row,) = report.headline_rows(runs, PRICES)

    # $0.30 over 10 cases, 5 of them correct.
    assert row["cost_per_1000_cases"] == pytest.approx(30.0)
    assert row["cost_per_correct"] == pytest.approx(0.06)
    assert row["llm_calls_per_case"] == pytest.approx(1.0)


def _case(case_id: str, source: str | None, matched: bool) -> dict:
    return {"case_id": case_id, "source": source, "matches_ground_truth": matched}


def _with_results(label: str, results: list[dict]) -> dict:
    payload = _payload(label, 0.5)
    payload["results"] = results
    return payload


def test_patient_interval_resamples_patients_and_is_repeatable():
    payload = _with_results(
        "x",
        [_case(f"c{i}", f"patient-{i % 4}", i % 4 != 0) for i in range(40)],
    )

    low, high = report.patient_interval([payload])

    assert 0.0 <= low < 0.75 < high <= 1.0
    assert report.patient_interval([payload]) == (low, high)
    assert report.patient_interval([_with_results("x", [_case("c", None, True)])]) is None


def test_repeat_agreement_counts_cases_that_flip():
    first = _with_results("x", [_case("a", "p", True), _case("b", "p", True)])
    second = _with_results("x", [_case("a", "p", True), _case("b", "p", False)])

    assert report.repeat_agreement([first, second]) == 0.5
    assert report.repeat_agreement([first]) is None


def test_repeats_that_ran_different_cases_are_refused(tmp_path):
    """Two same-size pilots with different sample seeds pooled as 100% agreement."""
    a = _with_results("pilot", [_case("a", "p", True)])
    b = _with_results("pilot", [_case("b", "p", True)])

    with pytest.raises(ValueError, match="different cases"):
        report.load_runs([_write(tmp_path, "a.json", a), _write(tmp_path, "b.json", b)])


def test_a_run_with_errored_cases_is_refused(tmp_path):
    payload = _payload("hybrid", 0.5, errored_cases=2)

    with pytest.raises(ValueError, match="errored cases"):
        report.load_runs([_write(tmp_path, "a.json", payload)])


def test_cost_per_correct_pools_spend_over_repeats():
    """Averaging per run reported $1 per correct for $2 spent on one correct repair."""
    summaries = [
        {"total": 10, "ground_truth_match_rate": 0.0},
        {"total": 10, "ground_truth_match_rate": 0.1},
    ]

    assert report.cost_per_correct([1.0, 1.0], summaries) == pytest.approx(2.0)


def test_output_agreement_compares_the_repaired_resources():
    first = _with_results("x", [{**_case("a", "p", False), "output_sha256": "1"}])
    second = _with_results("x", [{**_case("a", "p", False), "output_sha256": "2"}])

    assert report.repeat_agreement([first, second]) == 1.0
    assert report.repeat_agreement([first, second], key="output_sha256") == 0.0


def test_compare_arms_differences_cases_and_resamples_patients():
    hybrid = _with_results("h", [_case(f"c{i}", f"p{i % 5}", True) for i in range(20)])
    llm_only = _with_results("l", [_case(f"c{i}", f"p{i % 5}", i % 2 == 0) for i in range(20)])

    result = report.compare_arms([hybrid], [llm_only], resamples=500)

    assert result["cases"] == 20
    assert result["patients"] == 5
    assert result["difference"] == pytest.approx(0.5)
    assert (result["first_better"], result["second_better"], result["tied"]) == (10, 0, 10)
    low, high = result["interval"]
    assert low <= 0.5 <= high
    assert report.compare_arms([hybrid], [_with_results("x", [_case("c0", None, True)])]) is None


def test_off_peak_prices_are_half():
    table = {"_source": "note", "flash": {"input": 0.30, "cached_input": 0.006, "output": 1.20}}

    assert report.off_peak(table) == {
        "flash": {"input": 0.15, "cached_input": 0.003, "output": 0.6}
    }
