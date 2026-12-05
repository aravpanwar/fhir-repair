"""Tests for the Synthea bundle extractor.

The fixtures here mimic Synthea's export shape (transaction bundles with
urn:uuid intra-bundle references) without needing Java or a real Synthea
run.
"""

from __future__ import annotations

import json

import pytest

from benchmark.extract_synthea import extract_corpus, shortfall


def _bundle(*resources):
    return {
        "resourceType": "Bundle",
        "type": "transaction",
        "entry": [{"resource": r} for r in resources],
    }


def _patient(pid="p1"):
    return {
        "resourceType": "Patient",
        "id": pid,
        "meta": {"lastUpdated": "2026-01-01T00:00:00Z"},
        "text": {"status": "generated", "div": "<div>noise</div>"},
        "gender": "female",
        "birthDate": "1980-04-11",
    }


def _observation(oid="o1", subject="p1"):
    return {
        "resourceType": "Observation",
        "id": oid,
        "status": "final",
        "subject": {"reference": f"urn:uuid:{subject}"},
        "valueQuantity": {"value": 70.5, "unit": "kg"},
    }


def _write(tmp_path, name, bundle):
    path = tmp_path / name
    path.write_text(json.dumps(bundle), encoding="utf-8")
    return path


def test_extracts_one_file_per_resource(tmp_path):
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    out = tmp_path / "out"
    _write(bundles, "a.json", _bundle(_patient(), _observation()))

    manifest = extract_corpus(bundles, out)

    assert (out / "Patient-001.json").exists()
    assert (out / "Observation-001.json").exists()
    assert len(manifest) == 2


def test_strips_meta_and_narrative(tmp_path):
    """Synthea's meta and generated narrative add diff churn, not signal."""
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    out = tmp_path / "out"
    _write(bundles, "a.json", _bundle(_patient()))

    extract_corpus(bundles, out)
    written = json.loads((out / "Patient-001.json").read_text(encoding="utf-8"))

    assert "meta" not in written
    assert "text" not in written
    assert written["birthDate"] == "1980-04-11"


def test_rewrites_intra_bundle_reference(tmp_path):
    """urn:uuid only resolves inside the bundle, so it becomes Type/id."""
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    out = tmp_path / "out"
    _write(bundles, "a.json", _bundle(_patient("abc"), _observation("o1", subject="abc")))

    extract_corpus(bundles, out)
    obs = json.loads((out / "Observation-001.json").read_text(encoding="utf-8"))

    assert obs["subject"]["reference"] == "Patient/abc"


def test_drops_unresolvable_reference(tmp_path):
    """A dangling urn:uuid would fail validation before any mutation ran."""
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    out = tmp_path / "out"
    _write(bundles, "a.json", _bundle(_observation("o1", subject="not-in-bundle")))

    extract_corpus(bundles, out)
    obs = json.loads((out / "Observation-001.json").read_text(encoding="utf-8"))

    assert "reference" not in obs["subject"]


def test_relative_and_absolute_references_pass_through(tmp_path):
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    out = tmp_path / "out"
    observation = _observation()
    observation["subject"] = {"reference": "Patient/already-relative"}
    observation["performer"] = [{"reference": "https://example.test/fhir/Practitioner/1"}]
    _write(bundles, "a.json", _bundle(observation))

    extract_corpus(bundles, out)
    obs = json.loads((out / "Observation-001.json").read_text(encoding="utf-8"))

    assert obs["subject"]["reference"] == "Patient/already-relative"
    assert obs["performer"][0]["reference"] == "https://example.test/fhir/Practitioner/1"


def test_quota_caps_each_resource_type(tmp_path):
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    out = tmp_path / "out"
    many = [_observation(f"o{i}") for i in range(10)]
    _write(bundles, "a.json", _bundle(_patient(), *many))

    manifest = extract_corpus(bundles, out, quotas={"Observation": 3}, per_bundle=10)

    observations = [m for m in manifest if m["resource_type"] == "Observation"]
    assert len(observations) == 3
    # Patient was not in the quota map, so it is not extracted at all.
    assert not any(m["resource_type"] == "Patient" for m in manifest)


def test_one_bundle_cannot_fill_a_quota(tmp_path):
    """One patient's hundreds of entries once filled every quota but Patient."""
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    out = tmp_path / "out"
    _write(bundles, "a.json", _bundle(*[_observation(f"a{i}") for i in range(10)]))
    _write(bundles, "b.json", _bundle(*[_observation(f"b{i}") for i in range(10)]))

    manifest = extract_corpus(bundles, out, quotas={"Observation": 3})

    assert [m["source_bundle"] for m in manifest] == ["a.json", "b.json"]


def test_pick_within_a_bundle_is_seeded(tmp_path):
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    _write(bundles, "a.json", _bundle(*[_observation(f"o{i}") for i in range(37)]))

    def pick(seed, name):
        return extract_corpus(bundles, tmp_path / name, seed=seed)[0]["original_id"]

    assert pick(27373, "one") == pick(27373, "two")
    assert len({pick(seed, f"s{seed}") for seed in range(5)}) > 1


def test_pick_does_not_depend_on_other_types(tmp_path):
    """A shared RNG once let a Condition quota change which Observation was picked."""
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    conditions = [{"resourceType": "Condition", "id": f"c{i}"} for i in range(4)]
    observations = [_observation(f"o{i}") for i in range(7)]
    _write(bundles, "a.json", _bundle(*conditions, *observations))

    with_conditions = extract_corpus(
        bundles, tmp_path / "one", quotas={"Condition": 1, "Observation": 1}
    )
    alone = extract_corpus(bundles, tmp_path / "two", quotas={"Observation": 1})

    assert with_conditions[-1]["original_id"] == alone[0]["original_id"]


def test_refuses_an_output_directory_that_holds_resources(tmp_path):
    """A rerun with a smaller quota left the old files for the mutator to read."""
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    out = tmp_path / "out"
    _write(bundles, "a.json", _bundle(_patient()))
    extract_corpus(bundles, out)

    with pytest.raises(FileExistsError):
        extract_corpus(bundles, out)


def test_per_bundle_must_be_positive(tmp_path):
    with pytest.raises(ValueError):
        extract_corpus(tmp_path, tmp_path / "out", per_bundle=0)


def test_shortfall_names_unmet_quotas(tmp_path):
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    _write(bundles, "a.json", _bundle(_patient(), _observation()))
    quotas = {"Patient": 1, "Observation": 3, "Condition": 2}

    manifest = extract_corpus(bundles, tmp_path / "out", quotas=quotas)

    assert shortfall(manifest, quotas) == {"Observation": 2, "Condition": 2}


def test_writes_lf_line_endings(tmp_path):
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    out = tmp_path / "out"
    _write(bundles, "a.json", _bundle(_patient()))

    extract_corpus(bundles, out)

    assert b"\r" not in (out / "Patient-001.json").read_bytes()


def test_numbering_continues_across_bundles(tmp_path):
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    out = tmp_path / "out"
    _write(bundles, "a.json", _bundle(_patient("p1")))
    _write(bundles, "b.json", _bundle(_patient("p2")))

    extract_corpus(bundles, out, quotas={"Patient": 5})

    assert (out / "Patient-001.json").exists()
    assert (out / "Patient-002.json").exists()


def test_extraction_is_deterministic(tmp_path):
    """Same input, same corpus: the benchmark depends on it."""
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    _write(bundles, "b.json", _bundle(_patient("p2"), _observation("o2")))
    _write(bundles, "a.json", _bundle(_patient("p1"), _observation("o1")))

    first = extract_corpus(bundles, tmp_path / "one")
    second = extract_corpus(bundles, tmp_path / "two")

    assert first == second
    # Sorted bundle order, so a.json is processed first.
    assert first[0]["source_bundle"] == "a.json"


def test_non_bundle_files_are_skipped(tmp_path):
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    out = tmp_path / "out"
    _write(bundles, "practitioners.json", {"resourceType": "Patient", "id": "loose"})
    _write(bundles, "a.json", _bundle(_patient()))

    manifest = extract_corpus(bundles, out)

    assert len(manifest) == 1
    assert manifest[0]["source_bundle"] == "a.json"


def test_manifest_records_original_id(tmp_path):
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    out = tmp_path / "out"
    _write(bundles, "a.json", _bundle(_patient("original-uuid")))

    manifest = extract_corpus(bundles, out)

    assert manifest[0]["original_id"] == "original-uuid"
    assert manifest[0]["file"] == "Patient-001.json"
