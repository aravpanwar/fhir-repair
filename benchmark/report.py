"""Summarise benchmark run files as Markdown tables.

Usage:

    python -m benchmark.report RUN.json [RUN.json ...] [--prices PRICES.json] [--by-class]

Runs that share a label (`benchmark.run --label`) are repeats of one arm and
are reported together, with the spread across repeats. Repeats must have run
the same cases: runs with different case counts or manifests under one label
are refused rather than averaged. Cost is computed here from the recorded
token counts rather than stored in the run, because prices change and the
same run may be priced at peak or off-peak rates.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

DEFAULT_PRICES = Path(__file__).parent / "prices.json"

# Seed for the patient bootstrap (fingerprint.md), so a report is the same
# every time it is rendered.
BOOTSTRAP_SEED = 27373
BOOTSTRAP_RESAMPLES = 2000


def load_runs(paths: list[Path]) -> dict[str, list[dict[str, Any]]]:
    """Group run payloads by label, falling back to the file name."""
    runs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for path in paths:
        payload = json.loads(path.read_text(encoding="utf-8"))
        label = payload.get("metadata", {}).get("label") or path.stem
        runs[label].append(payload)
    for label, payloads in runs.items():
        _check_repeats(label, payloads)
    return dict(runs)


def _check_repeats(label: str, payloads: list[dict[str, Any]]) -> None:
    """Refuse to pool runs that did not run the same cases, or did not finish them."""
    for payload in payloads:
        errored = payload["summary"].get("errored_cases", 0)
        if errored:
            raise ValueError(
                f"a run labelled {label!r} has {errored} errored cases; resume it first"
            )
        ids = [r["case_id"] for r in payload.get("results", []) if "case_id" in r]
        if len(ids) != len(set(ids)):
            raise ValueError(f"a run labelled {label!r} lists a case more than once")
    totals = {p["summary"]["total"] for p in payloads}
    if len(totals) > 1:
        raise ValueError(f"runs labelled {label!r} have different case counts: {sorted(totals)}")
    manifests = {p.get("metadata", {}).get("manifest_sha256") for p in payloads}
    if len(manifests) > 1:
        raise ValueError(f"runs labelled {label!r} ran different manifests")
    case_sets = {
        frozenset(r["case_id"] for r in p.get("results", []) if "case_id" in r) for p in payloads
    }
    if len(case_sets) > 1:
        raise ValueError(f"runs labelled {label!r} ran different cases")


def run_cost(payload: dict[str, Any], prices: dict[str, Any]) -> float | None:
    """USD cost of one run from its token counts, or None if unpriced.

    Priced by the configured model id, since that is what the account is
    billed for even when the server routes it to another model.
    """
    model = payload.get("metadata", {}).get("llm_model")
    summary = payload["summary"]
    if "llm_calls" not in summary:
        return None  # recorded before token counts were kept
    if not summary["llm_calls"]:
        return 0.0
    price = prices.get(model or "")
    if price is None:
        return None
    cached = summary.get("cached_tokens", 0)
    uncached = summary.get("input_tokens", 0) - cached
    per_million = (
        uncached * price["input"]
        + cached * price["cached_input"]
        + summary.get("output_tokens", 0) * price["output"]
    )
    return per_million / 1_000_000


def off_peak(prices: dict[str, Any]) -> dict[str, Any]:
    """The price table at DeepSeek's off-peak rate, half of peak for every field."""
    return {
        model: {field: rate / 2 for field, rate in fields.items()}
        for model, fields in prices.items()
        if isinstance(fields, dict)
    }


def headline_rows(
    runs: dict[str, list[dict[str, Any]]], prices: dict[str, Any]
) -> list[dict[str, Any]]:
    """One row per arm. Each figure is computed per run, then averaged over repeats."""
    rows = []
    for label, payloads in runs.items():
        summaries = [p["summary"] for p in payloads]
        costs = [run_cost(p, prices) for p in payloads]
        rows.append(
            {
                "label": label,
                "runs": len(payloads),
                "cases": summaries[0]["total"],
                "pass": _spread([s["validator_pass_rate"] for s in summaries]),
                "detected_pass": _spread(
                    [
                        s.get("detected_validator_pass_rate", s["validator_pass_rate"])
                        for s in summaries
                    ]
                ),
                "truth": _spread([s["ground_truth_match_rate"] for s in summaries]),
                "detected_truth": _spread(
                    [
                        s.get("detected_ground_truth_match_rate", s["ground_truth_match_rate"])
                        for s in summaries
                    ]
                ),
                "detected_truth_ci": patient_interval(payloads),
                "class_balanced_truth": _measured(summaries, "class_balanced_ground_truth_rate"),
                "agreement": repeat_agreement(payloads),
                "output_agreement": repeat_agreement(payloads, key="output_sha256"),
                "llm_calls_per_case": _measured(summaries, "llm_calls", per_case=True),
                "failed_attempts": _measured(summaries, "llm_failed_attempts"),
                "truncated": _measured(summaries, "llm_truncated"),
                "cost_per_1000_cases": _cost(costs, summaries, lambda s: s["total"] / 1000),
                "cost_per_correct": cost_per_correct(costs, summaries),
                "defects_fixed": _measured(summaries, "defects_fixed"),
                "defects_missed": _measured(summaries, "defects_missed"),
                "defects_introduced": _measured(summaries, "defects_introduced"),
                "collateral_cases": _measured(summaries, "cases_with_collateral_changes"),
                "accepted_not_restored": _measured(summaries, "accepted_not_restored"),
                "rollbacks": _measured(summaries, "rollbacks"),
                "deleted_values_written": _measured(summaries, "deleted_values_written"),
                "deleted_value_cases": _measured(summaries, "deleted_value_cases"),
                "deleted_values_written_detected": _measured(
                    summaries, "deleted_values_written_detected"
                ),
                "deleted_value_cases_detected": _measured(
                    summaries, "deleted_value_cases_detected"
                ),
                "mean_ms": _mean([s["mean_duration_ms"] for s in summaries]),
                "p50_ms": _measured(summaries, "p50_duration_ms"),
                "p95_ms": _measured(summaries, "p95_duration_ms"),
            }
        )
    return rows


def patient_interval(
    payloads: list[dict[str, Any]],
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> tuple[float, float] | None:
    """95% interval for the detected ground-truth rate, resampling patients.

    Cases from one patient share a record, so they are not independent;
    resampling cases would give an interval that is too narrow. Each case is
    scored by its mean over repeats, patients are drawn with replacement,
    and the rate is recomputed over their cases. None for runs recorded
    without patient sources.
    """
    by_case: dict[str, list[bool]] = defaultdict(list)
    source_of: dict[str, str] = {}
    for payload in payloads:
        for result in payload.get("results", []):
            if not result.get("validator_detected", True):
                continue
            if not result.get("case_id") or not result.get("source"):
                return None
            by_case[result["case_id"]].append(bool(result["matches_ground_truth"]))
            source_of[result["case_id"]] = result["source"]
    if not by_case:
        return None

    by_patient: dict[str, list[float]] = defaultdict(list)
    for case, outcomes in by_case.items():
        by_patient[source_of[case]].append(sum(outcomes) / len(outcomes))
    patients = [by_patient[name] for name in sorted(by_patient)]

    rng = random.Random(seed)
    rates = []
    for _ in range(resamples):
        drawn = [rng.choice(patients) for _ in patients]
        rates.append(sum(sum(p) for p in drawn) / sum(len(p) for p in drawn))
    rates.sort()
    return rates[int(0.025 * resamples)], rates[int(0.975 * resamples) - 1]


def repeat_agreement(
    payloads: list[dict[str, Any]], key: str = "matches_ground_truth"
) -> float | None:
    """Share of cases whose `key` was the same in every repeat.

    The spread of a rate across repeats can be small while different cases
    flip each time; this counts the flips. With `key="output_sha256"` it
    asks the stricter question of whether the repaired resource itself was
    the same. None with one run, or for runs recorded without the field.
    """
    if len(payloads) < 2:
        return None
    outcomes: dict[str, set[Any]] = defaultdict(set)
    for payload in payloads:
        for result in payload.get("results", []):
            if "case_id" not in result or key not in result:
                return None
            outcomes[result["case_id"]].add(result[key])
    if not outcomes:
        return None
    return sum(1 for seen in outcomes.values() if len(seen) == 1) / len(outcomes)


def compare_arms(
    first: list[dict[str, Any]],
    second: list[dict[str, Any]],
    resamples: int = 10_000,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, Any] | None:
    """Paired difference in detected ground truth, `first` minus `second`.

    Each case's outcome is averaged over its arm's repeats and the two
    arms are differenced case by case, over the cases detected in every
    run of both. The interval resamples patients, with the same draw for
    both arms, so it reflects which patients the corpus happened to hold;
    it is conditional on these model runs. None for runs recorded without
    case ids and patient sources.
    """
    scores = [_case_scores(first), _case_scores(second)]
    if scores[0] is None or scores[1] is None:
        return None
    common = sorted(scores[0].keys() & scores[1].keys())
    if not common:
        return None
    diffs = {case: scores[0][case][1] - scores[1][case][1] for case in common}
    by_patient: dict[str, list[float]] = defaultdict(list)
    for case in common:
        by_patient[scores[0][case][0]].append(diffs[case])
    patients = [by_patient[name] for name in sorted(by_patient)]

    def weighted(groups: list[list[float]]) -> float:
        return sum(sum(g) for g in groups) / sum(len(g) for g in groups)

    rng = random.Random(seed)
    draws = sorted(weighted([rng.choice(patients) for _ in patients]) for _ in range(resamples))
    leave_one_out = [weighted(patients[:i] + patients[i + 1 :]) for i in range(len(patients))]
    return {
        "cases": len(common),
        "patients": len(patients),
        "difference": weighted(patients),
        "interval": (draws[int(0.025 * resamples)], draws[int(0.975 * resamples) - 1]),
        "leave_one_patient_out": (min(leave_one_out), max(leave_one_out)),
        "first_better": sum(1 for d in diffs.values() if d > 0),
        "second_better": sum(1 for d in diffs.values() if d < 0),
        "tied": sum(1 for d in diffs.values() if d == 0),
    }


def _case_scores(payloads: list[dict[str, Any]]) -> dict[str, tuple[str, float]] | None:
    """Each case detected in every run: its patient and mean exact match over runs."""
    outcomes: dict[str, list[bool]] = defaultdict(list)
    source_of: dict[str, str] = {}
    undetected: set[str] = set()
    for payload in payloads:
        for result in payload.get("results", []):
            if not result.get("case_id") or not result.get("source"):
                return None
            if not result.get("validator_detected", True):
                undetected.add(result["case_id"])
                continue
            outcomes[result["case_id"]].append(bool(result["matches_ground_truth"]))
            source_of[result["case_id"]] = result["source"]
    return {
        case: (source_of[case], sum(values) / len(values))
        for case, values in outcomes.items()
        if case not in undetected and len(values) == len(payloads)
    }


def render_comparison(label_a: str, label_b: str, result: dict[str, Any] | None) -> str:
    if result is None:
        return f"{label_a} minus {label_b}: n/a (runs lack case ids or patient sources)"
    low, high = result["interval"]
    loo_low, loo_high = result["leave_one_patient_out"]
    return (
        f"{label_a} minus {label_b}, detected ground truth, {result['cases']} cases "
        f"from {result['patients']} patients: {result['difference']:+.1%} "
        f"(95% CI {low:+.1%} to {high:+.1%} by patient; leaving one patient out "
        f"{loo_low:+.1%} to {loo_high:+.1%}). {label_a} better on {result['first_better']} "
        f"cases, {label_b} better on {result['second_better']}, tied on {result['tied']}."
    )


def class_rows(runs: dict[str, list[dict[str, Any]]]) -> tuple[list[str], list[list[str]]]:
    """Ground-truth match per mutation class, one column per arm."""
    labels = list(runs)
    classes = sorted({c for ps in runs.values() for p in ps for c in p["summary"]["by_mutation"]})
    table = []
    for name in classes:
        row = [name]
        for label in labels:
            rates = [
                p["summary"]["by_mutation"][name]["ground_truth_match_rate"]
                for p in runs[label]
                if name in p["summary"]["by_mutation"]
            ]
            row.append(_fmt_spread(_spread(rates)) if rates else "")
        table.append(row)
    return labels, table


def render(
    runs: dict[str, list[dict[str, Any]]], prices: dict[str, Any], by_class: bool = False
) -> str:
    rows = headline_rows(runs, prices)
    lines = [
        "Accuracy:",
        "",
        "| Arm | Runs | Cases | Validator pass | Pass, detected | Ground truth "
        "| Truth, detected | 95% CI by patient | Class-balanced truth | Repeat agreement "
        "| Same output |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        ci = row["detected_truth_ci"]
        lines.append(
            f"| {row['label']} | {row['runs']} | {row['cases']} | {_fmt_spread(row['pass'])} "
            f"| {_fmt_spread(row['detected_pass'])} | {_fmt_spread(row['truth'])} "
            f"| {_fmt_spread(row['detected_truth'])} "
            f"| {'n/a' if ci is None else f'{ci[0]:.1%} to {ci[1]:.1%}'} "
            f"| {_fmt(row['class_balanced_truth'], '.1%')} | {_fmt(row['agreement'], '.1%')} "
            f"| {_fmt(row['output_agreement'], '.1%')} |"
        )
    lines += [
        "",
        "Cost, speed and safety (totals are per run, averaged over repeats):",
        "",
        "| Arm | LLM calls/case | Failed attempts | Cut off | USD per 1k cases "
        "| USD per correct | Defects fixed / missed / introduced | Cases with collateral "
        "| Accepted, not restored | Rollbacks | Deleted values written | p50 ms | p95 ms |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        defects = "n/a"
        if row["defects_fixed"] is not None:
            defects = (
                f"{row['defects_fixed']:g} / {row['defects_missed']:g} "
                f"/ {row['defects_introduced']:g}"
            )
        deleted = _fmt(row["deleted_values_written"], "g")
        if row["deleted_value_cases"] is not None:
            deleted += f" of {row['deleted_value_cases']:g}"
        if row["deleted_value_cases_detected"] is not None:
            deleted += (
                f" (flagged: {row['deleted_values_written_detected']:g}"
                f" of {row['deleted_value_cases_detected']:g})"
            )
        lines.append(
            f"| {row['label']} | {_fmt(row['llm_calls_per_case'], '.2f')} "
            f"| {_fmt(row['failed_attempts'], 'g')} | {_fmt(row['truncated'], 'g')} "
            f"| {_fmt(row['cost_per_1000_cases'], '.3f')} | {_fmt(row['cost_per_correct'], '.5f')} "
            f"| {defects} | {_fmt(row['collateral_cases'], 'g')} "
            f"| {_fmt(row['accepted_not_restored'], 'g')} | {_fmt(row['rollbacks'], 'g')} "
            f"| {deleted} "
            f"| {_fmt(row['p50_ms'], '.0f')} | {_fmt(row['p95_ms'], '.0f')} |"
        )
    if by_class:
        labels, table = class_rows(runs)
        lines += [
            "",
            "Ground truth by mutation class:",
            "",
            "| Class | " + " | ".join(labels) + " |",
            "|---|" + "---:|" * len(labels),
        ]
        lines += ["| " + " | ".join(row) + " |" for row in table]
    return "\n".join(lines)


def cost_per_correct(costs: list[float | None], summaries: list[dict[str, Any]]) -> float | None:
    """Total spend over every repeat divided by the correct repairs they made.

    Pooled rather than averaged per run, so a repeat that spent money and
    fixed nothing still counts. Correct means an exact match on a case the
    validator flagged; an accepted mutation left as it was is not a repair.
    """
    if any(c is None for c in costs):
        return None
    correct = sum(
        s.get("detected_ground_truth_match_rate", s["ground_truth_match_rate"])
        * s.get("detected_total", s["total"])
        for s in summaries
    )
    spent = sum(c for c in costs if c is not None)
    return spent / correct if correct else None


def _cost(costs: list[float | None], summaries: list[dict[str, Any]], unit: Any) -> float | None:
    """Mean over repeats of each run's cost divided by its own `unit(summary)`."""
    if any(c is None for c in costs):
        return None
    per_run = [
        c / unit(s) for c, s in zip(costs, summaries, strict=True) if c is not None and unit(s)
    ]
    return _mean(per_run) if per_run else None


def _measured(summaries: list[dict[str, Any]], key: str, per_case: bool = False) -> float | None:
    """Mean of `key` over repeats, or None for runs recorded before it existed."""
    if any(key not in s for s in summaries):
        return None
    return _mean([s[key] / (s["total"] if per_case else 1) for s in summaries])


def _fmt(value: float | None, spec: str) -> str:
    return "n/a" if value is None else format(value, spec)


def _mean(values: list[float]) -> float:
    return statistics.fmean(values) if values else 0.0


def _spread(values: list[float]) -> tuple[float, float | None]:
    """Mean, and standard deviation when there is more than one repeat."""
    return _mean(values), statistics.stdev(values) if len(values) > 1 else None


def _fmt_spread(spread: tuple[float, float | None]) -> str:
    mean, sd = spread
    return f"{mean:.1%}" if sd is None else f"{mean:.1%} ± {sd:.1%}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Summarise benchmark runs.")
    parser.add_argument("runs", type=Path, nargs="+", help="Run files from benchmark.run.")
    parser.add_argument("--prices", type=Path, default=DEFAULT_PRICES)
    parser.add_argument("--by-class", action="store_true")
    parser.add_argument(
        "--off-peak",
        action="store_true",
        help="Price at DeepSeek's off-peak rate, half the peak prices in the table.",
    )
    parser.add_argument(
        "--compare",
        nargs=2,
        action="append",
        default=[],
        metavar=("FIRST", "SECOND"),
        help="Paired comparison of two arms by label, FIRST minus SECOND.",
    )
    args = parser.parse_args()

    prices = json.loads(args.prices.read_text(encoding="utf-8"))
    if args.off_peak:
        prices = off_peak(prices)
    try:
        runs = load_runs(args.runs)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    print(render(runs, prices, by_class=args.by_class))
    for first, second in args.compare:
        missing = [label for label in (first, second) if label not in runs]
        if missing:
            raise SystemExit(f"no runs labelled {', '.join(map(repr, missing))}")
        print()
        print(render_comparison(first, second, compare_arms(runs[first], runs[second])))


if __name__ == "__main__":
    main()
