# Analysis plan: deterministic-first versus LLM-first FHIR repair

Status: **draft, 2026-12-06.** It is frozen by the commit that removes this
status line, which must come before any paid study run. Changes after that
go under [Deviations](#deviations) with a date and a reason, and analyses
not described here are reported as exploratory.

Open before freezing (the author's decision):

1. The non-inferiority margin in [Interpretation](#interpretation),
   proposed as 2 percentage points.
2. The spending cap and the gate to stage 2 in [Staging](#staging).
3. Whether stage 2 (V4 Pro, thinking off) runs at all.

## Question

For repairing FHIR R4 resources that fail validation, how does
deterministic-first repair (rules, then an LLM for what is left) compare
with LLM-first repair (the same LLM steps on everything) on accuracy, cost,
latency, run-to-run stability and unwanted edits?

## Arms

| Arm | Config | Role |
|---|---|---|
| Deterministic | `configs/deterministic.yaml` | Baseline, no LLM |
| Hybrid | `configs/hybrid.yaml` | Deterministic strategies, then the LLM tail |
| LLM-only | `configs/llm-only.yaml` | The LLM tail alone |
| Hybrid, thinking off | `configs/hybrid-no-thinking.yaml` | Stage 2 |
| LLM-only, thinking off | `configs/llm-only-no-thinking.yaml` | Stage 2 |

The LLM tail is `llm.resolve_invariant` followed by `llm`, and
`tests/benchmark/test_configs.py` pins the hybrid table to the
deterministic table followed by the LLM-only table. The two LLM arms share
guard permissions, options (`max_tokens: 8000`), call limits and retries.
The paper names the second arm "LLM-only under the same validator-triggered
interface": it reaches only errors the validator reports, through the same
strategies.

Models: `deepseek-flash` (primary), `deepseek-v4-pro` (stage 2). The
0.2.0 drift arm is dropped: the current code cannot reproduce the 0.2.0
orchestration, so a difference could not be attributed to the model.

## Cases

Corpus B (`corpus/synthea_b/`), mutated with `python -m benchmark.mutate`
at seed 12345: 418 cases, manifest SHA-256
`21b92e654d00e182258617bd9313ba53664902f0d337e89d9f5279192569e263`.

- Primary cohort: the cases the validator flags in every run of both
  primary arms. Two scans on 2026-12-06 flagged the same 338.
- The 80 accepted cases are controls: reported, not repairs.
- Interface ceilings, reported with the results: 43 flagged cases are a
  missing required element reported against the whole resource, which no
  strategy can write to, and 17 are a comparator that only deletion fixes,
  which the generic strategy cannot express. At most 278 of the 338 can
  be restored exactly through this interface.

## Execution

- Stage 1 runs three blocks. Each block runs both primary arms on all 418
  cases, in the order hybrid then LLM-only in blocks 1 and 3, and LLM-only
  then hybrid in block 2.
- Repeats of an arm share a label (`ARM-MODEL`); the report refuses repeats
  that ran different cases, list a case twice, or have errored cases.
- One HAPI FHIR 7.4.0 container for the whole study, its image digest
  recorded with `--meta`. Eight workers in every run. Off-peak DeepSeek
  hours only (weekdays outside 06:30-09:30 and 11:30-15:30 IST, or the
  weekend), with each run's start and finish times recorded.
- The DeepSeek balance is read before and after each run, so the
  difference can be checked against the cost computed from tokens.
- A provider rejection (an empty balance, a bad key) stops a run; it is
  resumed with `--resume` once fixed. A case that errors is retried by
  resuming. A block counts only when both of its runs completed every case.

## Primary endpoint

Exact restoration on the primary cohort: the repaired resource equals the
original, comparing JSON values and types (`true` is not `1`, `1` is not
`1.0`). Decimal precision written as text (`5.50` against `5.5`) is not
distinguished, because both parse to the same number.

Estimate: hybrid minus LLM-only, in percentage points. Each case's
outcome is averaged over the three blocks per arm, differenced case by
case, and averaged over cases.

Uncertainty: a paired bootstrap over the 21 patients, drawing patients
with replacement and the same draw for both arms, 10,000 draws, seed
27373, 95% percentile interval. Also reported: the leave-one-patient-out
range and the number of cases each arm won. This is
`python -m benchmark.report RUNS --compare hybrid-deepseek-flash llm-only-deepseek-flash`.
The interval reflects which patients the corpus holds, conditional on these
model runs; 21 synthetic patients give limited precision, and three
repeats describe these runs rather than the provider's variance in general.

### Interpretation

- If the interval excludes zero, the arms differ in that direction.
- Hybrid is non-inferior to LLM-only if the interval's lower bound is
  above minus 2 percentage points (margin to be confirmed before freezing).
- Otherwise the comparison is inconclusive, and is reported as such. A
  non-significant difference is not evidence of equivalence.

## Secondary endpoints

Reported for every arm, without hypothesis tests:

- Cost: USD per 1,000 cases and per correct repair (total spend over
  total exact restorations on flagged cases), at peak and off-peak prices
  from `prices.json`, with LLM calls per case, failed attempts and
  answers cut off by the token limit.
- Latency: p50 and p95 per-case service time at eight workers, and wall
  time per run. Service time includes validator calls; it is not
  single-request latency.
- Unwanted edits: cases the validator accepts that are not restored
  (`accepted_not_restored`), cases with collateral changes, values written
  where the mutation deleted one (split by whether the validator flagged
  the case), and rollbacks.
- Stability: the share of cases with the same outcome in all three blocks,
  and the share with the same repaired resource.
- Breadth: per-class exact restoration, the class-balanced rate (each of
  the 12 classes weighted equally, since two classes hold 200 of 418
  cases), validator pass rates, and rates over all 418 cases.

Leaf counts (defects fixed, missed, introduced) depend on how the JSON is
flattened (unwrapping one singleton counts as two leaves) and are reported
as diagnostics only.

## Staging

Stage 1 is the primary comparison above: six runs, estimated under $1 at
off-peak rates. Stage 2 runs only if all of the following hold after
stage 1, and then repeats the same protocol for the V4 Pro pair and the
thinking-off pair:

- all three blocks complete;
- no answers cut off by the token limit;
- failed attempts under 5% of attempts;
- the spend reconciles with the balance difference within 10%;
- the total spend so far is under the cap (to be set before freezing).

Stage 2 results are secondary. They are not used to revise the primary
analysis.

## What this study cannot show

Synthetic records and synthetic errors, one mutation per case, one
validator and version, one FHIR version, one LLM vendor, no clinical
review of the edits, and a class mix chosen by the benchmark rather than
measured in practice. The safety measures describe how often unwanted
edits happened under this guard and interface, not that the guard prevents
them: a strategy that rewrites a whole element can add a field inside it.

## Deviations

None yet.
