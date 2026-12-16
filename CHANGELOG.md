# Changelog

## Unreleased

### Added

- `RepairResult.llm_calls`: every LLM provider attempt made during a
  repair, including failed attempts, retries and calls whose action a later
  step replaced, with tokens, latency and `finish_reason`. The audit log's
  `llm` block also records `finish_reason`. `Completion.usage_reported` is
  False when a response carried no token counts, so unknown usage is not
  read as a free call.
- Benchmark runs record a case id and source patient for every case, the
  manifest's SHA-256, the corpus path and the validator's own name and
  version (read from its `/metadata`). Summaries add failed and cut-off LLM
  calls, defect leaves fixed and missed, p50 and p95 latency, class-balanced
  ground-truth rates, and the number of cases that deleted a value.
- `benchmark.run` appends every case to a case log beside its output
  (`<out>.cases.jsonl`) as it finishes: the result row, every LLM attempt,
  the actions with their paths and values, the remaining errors and the
  repaired resource. `--resume` continues a stopped run from it. A case
  that raises is logged and the run goes on; a provider rejection stops
  the run with the finished cases kept. Runs also record the git commit,
  start and finish times, package and prompt versions, the price table, the
  resolved config without its key, and `--meta KEY=VALUE` values.
- Benchmark runs record each session of a resumed run (`segments`) and
  the total active time; the report shows it.
- Per-case `accepted_not_restored` (the validator accepts the output but it
  is not the original), `rollbacks` and `output_sha256`; summaries split
  deleted-value counts by whether the validator flagged the case.
- `benchmark.report` adds a validator-pass column on detected cases,
  case-level agreement across repeats (both in outcome and in the repaired
  resource), cost per correct repair, and defects fixed, missed and
  introduced. `--off-peak` prices runs at DeepSeek's off-peak rate.
- `llm.options`, passed to every provider call: `max_tokens` and
  `temperature` override the adapter defaults (a null `temperature` sends
  none), and other keys go to the vendor as given, such as DeepSeek's
  `reasoning_effort`.
- Benchmark runs record LLM calls and tokens, the model id the server
  reported, fields changed that the mutation had left correct, and whether a
  value was written where a field was deleted. `--sample` runs a
  class-stratified pilot. `--workers N` runs cases concurrently.
- Corpus B under `benchmark/corpus/synthea_b/`: 100 Synthea resources from
  21 patients, at most one of each type per patient, regenerable byte for
  byte. New benchmark runs use it. Corpus A stays for the 0.2.0 results.
- Benchmark arm configs under `benchmark/configs/` (deterministic, hybrid,
  LLM only, and the published 0.2.0 table) and `benchmark.report`, which
  turns run files into tables, with cost from `benchmark/prices.json`.

### Fixed

- The corpus documentation said Synthea's output is released under CC0.
  Synthea states no licence for its generated data, and the clinical codes
  in it come from SNOMED CT, LOINC and RxNorm, which have their own terms;
  the documentation now says so.
- An LLM provider rejecting a request with 401, 402, 403 or 404 (a bad
  key, an empty balance, no access, an unknown model) became a refusal, so
  a run that ran out of credit carried on and scored every later case as
  the model declining. It now raises `ProviderRejected`, which ends the
  repair; the CLI exits 2 and the HTTP service answers 502.
- When the validator reported two errors at one field and the model
  declined the first, the second was dispatched too and paid for again.
  Each field now gets one decision per round. Errors on the whole resource
  are still dispatched separately.
- `limits.max_llm_calls_per_resource` was charged when an LLM strategy was
  invoked, so `llm.resolve_invariant` refusing a non-invariant error without
  calling the model still used up a call. It is now charged per request
  sent to the provider.
- The validator can report one bad value twice at the same path. Both
  errors were dispatched in the same batch, so an LLM strategy was paid
  twice for one fix. An error at a path an earlier fix in the batch wrote is
  now left for the next validation.
- The generic `llm` and `llm.suggest_terminology_match` strategies could
  write where no value was, creating an element, without
  `allow_add_missing_required_field`. They now refuse unless the guard
  allows it.
- LLM strategies called the model for errors reported against the whole
  resource (a missing required element), then refused because the answer
  had nowhere to go. They now refuse before calling.
- Benchmark ground truth, collateral changes and deleted-value matches
  compared JSON with Python's `==`, for which `True == 1` and `1 == 1.0`, so
  a repair that changed a value's JSON type could score as exact.
- A written null where the mutation deleted a field was scored as nothing
  written.
- `benchmark.report` averaged repeats under one label even when they ran
  different cases (a pilot and a full run), and normalised every repeat by
  the first run's case count. It now refuses runs with different case
  counts or manifests under one label, and normalises each run by its own.
  Pilot runs (`--sample`) get ` pilot-N` added to their label.
- A benchmark run with errored cases exited 0, so a launcher took it for a
  finished run. It now exits 1 after writing its results; `--resume`
  retries the errored cases.
- Resuming a benchmark run checked only its label, manifest and config, so
  cases run under another tool commit, validator or worker count could be
  merged into it. The run identity now covers those too, and names the
  cases by the content of their resources rather than the manifest file's
  bytes, which differed between platforms.
- An answered LLM call without token counts was priced at $0. Such calls
  are now counted (`llm_usage_unknown`) and leave the run's cost unpriced.
- The LLM API key is redacted from everything a benchmark run saves.
- A benchmark run wrote its results only when every case had finished, so
  a failure late in a paid run lost every case before it.
- `benchmark.report` divided cost per correct repair run by run and
  averaged, which dropped a repeat that spent money and fixed nothing; it
  now divides total spend by total correct repairs on flagged cases. It
  also refuses repeats that ran different case sets, list a case twice, or
  have errored cases.
- Benchmark LLM call and token counts came from the audit log, which keeps
  one action per error: calls a later strategy in the chain replaced, and
  failed attempts, were missing. They now come from `RepairResult.llm_calls`.
- The Synthea extractor filled each quota from the first bundle, so 80 of
  Corpus A's 100 resources, and 258 of its 410 cases, were one patient's
  records. Each bundle now gives at most one resource of each type
  (`--per-bundle`), picked by a seeded hash of the bundle, type and resource
  id, so no pick depends on another. The extractor also refuses an output
  directory that already holds resources (a rerun left stale files for the
  mutator), exits 1 when a quota cannot be met, and writes LF on every
  platform.
- The Synthea generation command left the reference date, timezone and
  clinician seed unpinned, so it could not reproduce a corpus. It pins all
  three now. Corpus A was made without them and cannot be regenerated.
- LLM refusals that followed a successful call dropped the call's tokens
  from the audit log, understating cost.
- DeepSeek cache hits were recorded as zero.
- A transient HAPI failure (HAPI 7.4.0 sometimes answers concurrent
  `$validate` calls with a 500) aborted a whole benchmark run. The validator
  now retries connection errors, timeouts and 5xx.
- An error that an earlier fix had already cleared was still dispatched,
  so the chain ran on a correct value and, with an LLM at its end, paid
  for a call to rewrite it.
- Rollback after a regression left the refused fix in the output, replayed
  an identifier system fix over the whole Identifier, and raised when
  replaying the removal of an element reported against the resource.
- An error no strategy could fix ran its strategy chain twice, so an LLM
  strategy made a second paid call for nothing.
- Errors cleared by a later fix were still reported as unresolved, and the
  audit summary's `fixed` count could go negative.
- A misspelled strategy id in the dispatch table raised partway through a
  repair instead of when the `Repairer` was built.
- A resource id containing path separators could place its audit log
  outside the audit directory.
- `limits.max_llm_calls_per_resource` was never enforced.
- `normalize_date` wrote days the calendar does not have (`1990-02-31`) and
  reported an already-ISO value, even `2023-13-45`, as a fix, which kept
  the rest of the dispatch chain from running. Now 1.1.0.
- `normalize_decimal` wrote back a rounded value when the input had more
  significant digits than a JSON number holds. It now refuses. Now 1.1.0.
- LLM strategies retried 4xx responses such as a bad key or an unknown
  model. Only connection errors, timeouts, 408, 409, 429 and 5xx are
  retried now, and `llm.resolve_invariant` retries like the others.
- The CLI printed a traceback for bad input, a broken config or an
  unreachable validator, and its summary subtracted error counts from
  action counts.

### Changed

- The README, citation abstract, architecture and deployment guides now
  describe what the code does: the guard checks a strategy's permission
  before it runs, not the value it writes; a provider may use a default
  endpoint; and a rerun can give different numbers. RESULTS.md reports
  measured counts in place of verdicts.
- A simple fix costs half as many validator calls: the loop reuses the
  error list it already has instead of validating the same state again.
- The provider SDKs no longer retry on their own underneath the
  strategies' retry loop, which could turn three retries into twelve
  requests.
- The Bedrock adapter sends `temperature` only when asked and allows 16000
  output tokens, matching the Anthropic adapter.
- The CLI exits 2 when it cannot run, keeping 1 for errors left unresolved.
- Supports anthropic 2.x, openai 3.x and typer up to 0.29.
- A config without `strategies` now uses a default table that chains every
  deterministic strategy under `processing`, the code HAPI uses for
  malformed values. Before, the table was empty, so the README quickstart
  and the CLI without `--config` fixed nothing.
- The `deepseek` provider defaults to `deepseek-flash`. DeepSeek retired
  V4 Flash on 2026-09-10 and routes `deepseek-v4-flash` to its successor
  only temporarily.
- `OnPremProvider` moved into `fhir_repair.llm.openai`, as a subclass of
  `OpenAIProvider`; `fhir_repair.llm.on_prem` is gone.
- The audit log's `llm.model` is the model id the server reports, which can
  differ from the configured id when a provider routes an alias.

### Removed

- **Breaking for config files:** `llm.temperature`, `logging.log_level` and
  the `terminology` section. None of them was read, and a config that still
  sets one now fails to load.
- The `fhir_repair.terminology` package and the `specs/` code system index,
  which no strategy used.
- The spec retriever (`strategies.llm.rag`), which never had an index to
  read. The prompt templates are unchanged.
- `fhirpath.evaluate` and the `fhirpathpy` dependency, used only by the
  retriever.
- The `DELETE` sentinel, `dispatcher.check_permission` and the empty
  `fhir_repair._internal` package.

## 0.2.0 - 2026-10-08

### Added

- Deterministic strategies `normalize_telecom`, `normalize_codeable_concept`
  and `canonicalize_identifier_system` (#5).
- `llm.resolve_invariant`, a removal-only invariant repair strategy (#12).
- LLM providers: OpenAI (#8), AWS Bedrock and on-prem (#13), DeepSeek (#16).
- Retry with exponential backoff for transient LLM errors (#3).
- Optional HTTP service built on FastAPI (#9).
- Config validation after load (#11).
- Benchmark: the full 12-class mutation set (#6, #17), the leaderboard
  (#7), the Synthea bundle extractor (#14), and the 100-resource Synthea
  corpus (#15).
- Published benchmark runs, deterministic only and with DeepSeek V4 Flash
  and Pro. See [RESULTS.md](RESULTS.md).

### Changed

- The Anthropic provider defaults to `claude-sonnet-5-5`, sends
  `temperature` only when asked, and allows 16000 output tokens so thinking
  does not crowd out the answer.
- Benchmark runs record whether the validator flagged each case, and
  summaries report a detected-only rate (#16).

### Fixed

- Repair and benchmark bugs found by the full Synthea runs (#10, #15, #16,
  #17). See "Bugs these runs found" in [RESULTS.md](RESULTS.md).

### Removed

- The planned wild-sample error study and its screening procedure.

## 0.1.0 - 2026-04-27

First release. Repair loop with depth-batched dispatch and regression
rollback, the hallucination guard, the JSON Lines audit log, the HAPI
validator adapter, the Anthropic provider, a generic LLM runner, the
`normalize_date`, `normalize_decimal` and `unwrap_singleton` strategies, and
the CLI.
