"""Benchmark harness.

The corpora live alongside the harness:

  - `corpus/synthea_b/`: Corpus B, 100 valid Synthea-generated resources
    from 21 patients, the corpus new runs use.
  - `corpus/synthea_full/`: Corpus A, the corpus the 0.2.0 results use,
    with 80 of its 100 resources from one patient.
  - `corpus/synthea_valid/`: 6 hand-curated resources, kept as a smoke
    fixture.
  - `corpus/synthea_mutated/`, `corpus/synthea_b_mutated/`: mutated copies
    of A and B, with ground-truth pairings back to the valid version.

`mutate.py` produces the mutated corpus; `run.py` runs the tool against the
mutated corpus and emits a leaderboard JSON.
"""
