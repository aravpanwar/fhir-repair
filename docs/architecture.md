# Architecture

This document describes how `fhir-repair` is put together: the data flow, the
component boundaries, the multi-error handling protocol, and the reasoning
behind the major design decisions.

## Data flow

```
Input resource
    |
    v
1. Validate with HAPI  ->  list of errors
    |
    +-- no errors --> return the resource unchanged, write no audit file
    |
    v
2. Plan: map each error's issue code to its strategy chain
   (the dispatch table) and group the errors by path depth,
   deepest first
    |
    v
3. For each depth batch:
   - skip errors an earlier batch already cleared, and a second
     error at a field already decided this round
   - for each error, try its chain's strategies in order until
     one does not refuse (deterministic and LLM strategies run
     the same way; the order is the configured order)
   - if anything changed, validate again; if a changed path
     picked up a new error, undo the batch and replay its
     actions one at a time, refusing the ones that still break
     something
    |
    v
4. Repeat from 2 with the errors that remain, until none remain,
   an attempt changes nothing (stuck), or `max_attempts` is spent
    |
    v
Output: fixed_resource, audit log (JSON Lines), unresolved errors,
        duration_ms, and every LLM call made (llm_calls)
```

## Components

| Layer | Module | Responsibility | Pluggable |
|---|---|---|---|
| Core repairer | `fhir_repair.core.repairer` | Orchestrates the loop, manages budget, writes audit log | No |
| Dispatcher | `fhir_repair.core.dispatcher` | Strategy lookup, leaf-first ordering, regression rollback | No |
| FHIRPath utility | `fhir_repair.core.fhirpath` | Reads, writes and removes the values at HAPI's error locations | No |
| Hallucination guard | `fhir_repair.core.guard` | Five independent permissions checked before each strategy runs | No |
| Audit writer | `fhir_repair.core.audit` | JSON Lines output with sealed v1 schema | Output destination configurable |
| Validator adapter | `fhir_repair.validators.hapi` | Wraps HAPI `$validate`, normalizes errors | Yes (Firely, Inferno later) |
| Strategy base | `fhir_repair.strategies.base` | Strategy Protocol; declares required permission | No |
| Deterministic strategies | `fhir_repair.strategies.deterministic.*` | Pure functions, one per fix pattern | Yes (community PRs) |
| LLM strategies | `fhir_repair.strategies.llm.*` | Runner, prompt templates | Yes |
| LLM provider | `fhir_repair.llm.*` | Provider adapters (Anthropic, OpenAI, etc.) | Yes (BYO via env) |
| Surfaces | `fhir_repair.cli.main`, `fhir_repair.service` | CLI entry point and optional FastAPI service | No |

## Multi-error interaction protocol

When a resource has multiple errors, naive parallel application produces wrong
results: fixing a parent path can undo a fix at a child path, and two fixes
at the same path can conflict. The dispatcher follows a fixed protocol:

### 1. Leaf-first ordering

Errors are sorted by FHIRPath depth, deepest first. Fixing
`Patient.contact[0].telecom[0].value` runs before any fix to
`Patient.contact`. At equal depth, deterministic strategies run before LLM
strategies.

Rationale: parent-level fixes (replacing an entire `Patient.contact` element)
will overwrite any child-level fix that happened first, wasting work. Going
leaf-first means each fix is durable.

### 2. Depth-batched application

All same-depth deterministic fixes are applied in one batch, then we
re-validate, then we proceed to the next depth. Pure-function strategies
have no IO, so a batch is conceptually parallel even though we run it in
declared order to make audit logs deterministic.

### 3. One decision per field per round

Within a batch, the repairer skips an error when:

- an earlier batch already cleared it (fixing a deeper error often clears
  its parent);
- an earlier error in the batch had the same issue code at the same field
  (HAPI can report one bad code twice at one path);
- an action in the batch already wrote the field or an element containing
  it.

Validation after the batch reports any of these again if the problem
remains. Errors on the whole resource are not deduplicated, because several
of them there are usually separate problems, such as two invariants.

### 4. Regression rollback

After re-validation, the dispatcher diffs the error list against the prior
list. If the new error list contains errors that:

- did not exist before the batch ran, and
- are at paths that a just-applied action touched

then the batch is rolled back, and each action is replayed on its own with
re-validation between actions. Replay writes the action's recorded result
at the path it originally wrote (which can differ from the error location:
an identifier system fix writes below the reported Identifier) and does not
run the strategy again, so an LLM is not called twice. An action that still
produces a regression on its own, or no longer applies, is undone and
recorded with `risk: "refused"` and the reason in `explanation`.

The paths an action touched are the paths it wrote, so a refused action
never counts towards a regression. A batch in which every action refused
changed nothing and is not re-validated.

### 5. Termination

Three limits bound the loop:

- `max_attempts` (default 5): caps the number of validate-fix-revalidate
  iterations.
- Stuck detector: an attempt that leaves the error set (by code and
  location) as it found it ends the loop, since another attempt would make
  the same moves.
- `max_llm_calls_per_resource` (default 5): caps the requests sent to the
  LLM provider for one resource; a retried request counts once, and a
  strategy that refuses without calling costs nothing. Once it is spent,
  LLM strategies refuse. Every attempt, failed ones included, is listed in
  `RepairResult.llm_calls`.

Whatever the last validation reports is the unresolved list, so an error a
later fix cleared is not reported, and one a fix uncovered is.

## Hallucination guard

LLM-introduced changes are not one risk class. The guard splits them into
five independent permissions:

| Permission | Default | What it allows | Risk |
|---|---|---|---|
| `allow_reformat` | true | Rewrite an existing value to a valid wire format | Low |
| `allow_bind_required_valueset` | true | Pick a code from a `required`-strength bound ValueSet | Medium |
| `allow_bind_extensible_valueset` | false | Pick a code from `extensible` or `preferred` strength | Medium-high |
| `allow_add_missing_required_field` | false | Invent a value for a required field that was absent | High |
| `allow_change_existing_clinical_value` | false | Replace a clinical value the user provided | High |

Strategies declare which permission they need via a `PERMISSION` constant.
The repairer checks the permission before invoking the strategy. If the
permission is denied, the strategy is skipped and the error remains in the
unresolved list, recorded as `risk: "refused"` with the permission name in
`explanation`.

The generic `llm` and `llm.suggest_terminology_match` strategies also refuse
to write where no value is, unless `allow_add_missing_required_field` is
granted.

### Known limitation: the guard gates invocation, not output

The guard checks a strategy's permission before calling it. For example,
`llm.suggest_terminology_match` requires `allow_bind_required_valueset`. The
tool sends the edited resource back to HAPI. It does not independently check
the proposed code against the bound ValueSet.

The generic `llm` strategy can return any replacement value while holding
only the bind permission. When the error is reported on a parent element,
such as a whole `Quantity`, its answer replaces that element and can add
fields inside it. HAPI may accept a wrong value that is well formed, such
as a plausible code that is not the right one.

Rollback is a separate rule: a batch whose changed paths pick up new
validator errors is undone and replayed one action at a time (see
[Regression rollback](#4-regression-rollback)). It catches edits HAPI
rejects, not wrong values HAPI accepts. Every action is written to the audit
log with its before and after values, so review the edits from LLM
strategies before using the output, and keep the permissions conservative
for data you cannot review.

## Caching as a provider capability

The Anthropic API offers an explicit `cache_control: {type: "ephemeral"}`
marker that lets you cache a stable prompt prefix across calls (~10% input
cost on cache hit). Other providers handle caching differently: OpenAI does
automatic prefix caching with no manual markers, AWS Bedrock has its own
scheme, and on-prem vLLM caches transparently.

To keep the core LLM runner provider-agnostic, prompts are passed as a list
of `PromptSegment` objects:

```python
@dataclass
class PromptSegment:
    role: Literal["system", "user", "assistant"]
    text: str
    stable: bool = False
```

The runner sets `stable=True` on segments that repeat across calls (the
system prompt) and `stable=False` on
segments that vary per request (the broken resource, the error list). Each
provider adapter maps the hint to its native primitive:

- Anthropic adapter: emits `cache_control` markers on `stable=True` blocks.
- OpenAI adapter: ignores the hint (automatic prefix caching handles it).
- Bedrock adapter: emits Bedrock's caching markers where supported.
- On-prem adapters: ignore the hint (vLLM caches transparently).

No vendor-specific syntax appears in the core runner. Switching providers
is a configuration change.

## FHIRPath handling

Paths returned by HAPI's `$validate` are FHIRPath expressions, but only a
small subset of FHIRPath: member access, integer indices, and the choice
forms `value.ofType(Quantity)` and `value[x]`. `fhir_repair.core.fhirpath`
parses that subset directly and walks the resource as a dict, which is what
reading, writing and removing a value at an error location needs. General
FHIRPath assignment is undefined, and invariants are checked by HAPI, not
evaluated here.

## Reproducibility

Every repair records the configured versions in `RepairResult.metadata`:

- FHIR version
- HAPI validator version
- LLM model identifier
- Prompt version
- Dispatch table version

The metadata records the configured versions. Model responses can vary
between runs. Use the saved case results to reproduce the published tables.

## Statelessness and no telemetry

The library has no shared state, no database, no session. Every `repair()`
call is self-contained.

The library makes no outbound network calls except to the validator and
the LLM you configure. There is no analytics, no
phone-home, no version check. This is what makes the legal posture work:
"deployable in HIPAA-compliant environments per deployer's configuration"
is only true if there are no surprise endpoints.

See [DEPLOYMENT-COMPLIANCE.md](../DEPLOYMENT-COMPLIANCE.md) for how to
verify this in your environment.
