# Corpus A: full Synthea corpus

100 resources extracted from a Synthea v3.3.0 run: 20 each of `Patient`,
`Observation`, `Condition`, `MedicationRequest`, and `Encounter`. The 0.2.0
results in [RESULTS.md](../../../RESULTS.md) were measured on this corpus,
and it stays committed so they can be checked. New runs use
[Corpus B](../synthea_b/).

The 20 Patient resources come from 20 patients, but the other 80 all come
from the first one: the extractor of the time filled each quota from the
first bundle. 258 of the 410 benchmark cases are that one person's records.
The 6 hand-curated resources in [../synthea_valid/](../synthea_valid/)
remain the no-Java smoke fixture.

## Provenance

| Item | Value |
|---|---|
| Synthea version | v3.3.0 |
| Seed | 12345 |
| Population | 100 (`-p 100`), 113 bundles including deceased records |
| US Core IG | off (`--exporter.fhir.use_us_core_ig false`) |
| Years of history | 10 |
| Validated against | HAPI FHIR 7.4.0, 100/100 with zero errors |

This corpus cannot be regenerated. It was generated on 2026-08-25 without a
fixed reference date, timezone or clinician seed, and Synthea's output
depends on all three; see
[../SYNTHEA-GENERATION.md](../SYNTHEA-GENERATION.md#determinism).
`synthea_full-extraction.json` records the source bundle and original id for
every file.

## Why these transformations

Extraction strips `meta` and the generated `text` narrative, and rewrites
`urn:uuid:` references to `<Type>/<id>`. The reference rewriting is not
cosmetic: a `urn:uuid:` reference only resolves inside its own bundle, so
without it every extracted resource fails validation on dangling references
before any mutation is applied, and the benchmark would measure that instead
of repair quality.

## Content

Fully synthetic; see [Licensing](../SYNTHEA-GENERATION.md#licensing) for
the terms of Synthea's output and the clinical codes in it. The data is
synthetic by
construction, not by scrubbing: Synthea appends digits to every name
(`Claudia969 Galvan169`), SSNs use the reserved `999-` block that is never
issued, and phone numbers use the `555-` test prefix. No PHI.

## Mutation and benchmark

```bash
python -m benchmark.mutate benchmark/corpus/synthea_full benchmark/corpus/synthea_mutated
python -m benchmark.run \
  --corpus benchmark/corpus/synthea_mutated \
  --manifest benchmark/corpus/synthea_mutated/manifest.json \
  --config examples/repair-config.yaml \
  --out benchmark/results.json \
  --leaderboard benchmark/leaderboard.json \
  --label "deterministic only"
```

Mutating this corpus yields 410 cases across the 12 mutation classes (326
across the original 8). See
[RESULTS.md](../../../RESULTS.md) for the published baseline.
