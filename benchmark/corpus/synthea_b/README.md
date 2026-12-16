# Corpus B: Synthea corpus across patients

100 resources extracted from a Synthea v3.3.0 run: 20 each of `Patient`,
`Observation`, `Condition`, `MedicationRequest`, and `Encounter`, drawn from
21 patients with at most one resource of each type per patient. This is the
corpus new benchmark runs use. It replaces [Corpus A](../synthea_full/),
whose non-Patient resources all came from one patient.

## Provenance

| Item | Value |
|---|---|
| Synthea version | v3.3.0 |
| Seeds | 12345 (`-s`, `-cs`); extraction pick 27373 (hashed) |
| Reference date | 2026-12-05 (`-r 20261205`), timezone UTC |
| Population | 100 (`-p 100`), 116 bundles including deceased records |
| US Core IG | off (`--exporter.fhir.use_us_core_ig false`) |
| Years of history | 10 |
| Validated against | HAPI FHIR 7.4.0, 100/100 with zero errors |

Regenerate with the commands in
[../SYNTHEA-GENERATION.md](../SYNTHEA-GENERATION.md); two runs of that
command extracted to identical files. `synthea_b-extraction.json` records the
source bundle and original id for every file.

## Content

Fully synthetic; see [Licensing](../SYNTHEA-GENERATION.md#licensing) for
the terms of Synthea's output and the clinical codes in it. The data is
synthetic by
construction, not by scrubbing: Synthea appends digits to every name, SSNs
use the reserved `999-` block that is never issued, and phone numbers use
the `555-` test prefix. No PHI.

## Mutation and benchmark

```bash
python -m benchmark.mutate benchmark/corpus/synthea_b benchmark/corpus/synthea_b_mutated
python -m benchmark.run \
  --corpus benchmark/corpus/synthea_b_mutated \
  --manifest benchmark/corpus/synthea_b_mutated/manifest.json \
  --config benchmark/configs/deterministic.yaml \
  --out benchmark/results.json \
  --label deterministic
```

Mutating this corpus yields 418 cases across the 12 mutation classes.
