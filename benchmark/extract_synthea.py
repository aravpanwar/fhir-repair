"""Extract individual resources from Synthea FHIR bundles.

Synthea exports one transaction Bundle per patient, each holding hundreds of
entries. The benchmark corpus wants a flat directory of single resources, so
this walks the bundles, picks a quota of each resource type, and writes one
file per resource.

Three properties matter for the benchmark to mean anything:

  - Spread across patients. Each bundle gives at most `per_bundle`
    resources of each type, so a quota of 20 draws on at least 20 bundles.
    Synthea writes one bundle per patient, so that means 20 patients.
    Without the cap, the first bundle's hundreds of entries filled every
    quota but Patient, and 80 of 100 resources were one person's.
  - Determinism. Bundles are processed in sorted filename order. Within a
    bundle, resources of a type are ranked by a hash of the seed, the
    bundle name, the type and the resource id, so a pick depends on nothing
    else: not on other types, other bundles, or the Python version.
  - Round-trippable references. Extracting a resource out of its bundle
    breaks `urn:uuid:` references, which HAPI reports as errors and would
    show up as pre-existing validation failures in every benchmark run.
    References are rewritten to `<Type>/<id>` form when the target is in
    the same bundle, and dropped when it is not.

Usage:

    python -m benchmark.extract_synthea output/fhir benchmark/corpus/synthea_b

The output directory must not already hold resources: a rerun with a
smaller quota would leave the old files behind, and the mutation harness
reads every `*.json` there.

See `benchmark/corpus/SYNTHEA-GENERATION.md` for how to produce the input
bundles.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

# Resource types the corpus covers, with how many of each to keep. These are
# the types the mutation set can actually corrupt: mutations need a date, a
# decimal, a bound code, a telecom, or an identifier to work on.
DEFAULT_QUOTAS: dict[str, int] = {
    "Patient": 20,
    "Observation": 20,
    "Condition": 20,
    "MedicationRequest": 20,
    "Encounter": 20,
}

# Resources of each type taken from one bundle, that is, from one patient.
DEFAULT_PER_BUNDLE = 1

# Seed for the pick within a bundle (fingerprint.md). Taking the first
# entry instead would give every patient's earliest record of a type, which
# tends to be the same kind of record for everyone.
DEFAULT_SEED = 27373

# Elements stripped from every extracted resource. `meta` carries Synthea's
# own versioning and lastUpdated, which add churn to diffs without affecting
# validation. `text` is a generated narrative: large, noisy, and irrelevant
# to the structural errors the benchmark measures.
_STRIP_ELEMENTS = ("meta", "text")

# Line ending for written files, the same on every platform.
LF = "\n"


def extract_corpus(
    bundle_dir: Path,
    output_dir: Path,
    quotas: dict[str, int] | None = None,
    per_bundle: int = DEFAULT_PER_BUNDLE,
    seed: int = DEFAULT_SEED,
) -> list[dict[str, Any]]:
    """Extract resources from every bundle in `bundle_dir` into `output_dir`.

    Returns a manifest describing what was written, one entry per file, in
    the order written. A quota is a cap: with too few bundles holding a type,
    fewer are written, and `shortfall` reports by how much.
    """
    if per_bundle < 1:
        raise ValueError(f"per_bundle must be at least 1, got {per_bundle}")
    if output_dir.is_dir() and any(output_dir.glob("*.json")):
        raise FileExistsError(
            f"{output_dir} already holds resources; extract into an empty directory"
        )
    resolved_quotas = dict(quotas or DEFAULT_QUOTAS)
    counts: dict[str, int] = {rtype: 0 for rtype in resolved_quotas}
    manifest: list[dict[str, Any]] = []

    output_dir.mkdir(parents=True, exist_ok=True)

    for bundle_path in sorted(bundle_dir.glob("*.json")):
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        if bundle.get("resourceType") != "Bundle":
            continue

        resources = _bundle_resources(bundle)
        id_index = _build_id_index(resources)

        picks = _pick(resources, resolved_quotas, counts, per_bundle, seed, bundle_path.name)
        for resource in picks:
            rtype = resource["resourceType"]
            counts[rtype] += 1
            cleaned = _clean(resource, id_index)

            # Sequential names keep the corpus stable and readable, and match
            # the flat `<Type>-NNN.json` layout the mutation harness globs.
            filename = f"{rtype}-{counts[rtype]:03d}.json"
            # LF on every platform, so a corpus is the same bytes wherever it
            # is extracted.
            (output_dir / filename).write_text(
                json.dumps(cleaned, indent=2) + "\n",
                encoding="utf-8",
                newline=LF,
            )
            manifest.append(
                {
                    "file": filename,
                    "resource_type": rtype,
                    "source_bundle": bundle_path.name,
                    "original_id": resource.get("id"),
                }
            )

        if all(counts[rtype] >= resolved_quotas[rtype] for rtype in resolved_quotas):
            break

    return manifest


def shortfall(
    manifest: list[dict[str, Any]], quotas: dict[str, int] | None = None
) -> dict[str, int]:
    """Return how many resources of each type fell short of the quota."""
    written: dict[str, int] = {}
    for item in manifest:
        written[item["resource_type"]] = written.get(item["resource_type"], 0) + 1
    resolved = quotas or DEFAULT_QUOTAS
    return {
        rtype: quota - written.get(rtype, 0)
        for rtype, quota in resolved.items()
        if written.get(rtype, 0) < quota
    }


def _pick(
    resources: list[dict[str, Any]],
    quotas: dict[str, int],
    counts: dict[str, int],
    per_bundle: int,
    seed: int,
    bundle_name: str,
) -> list[dict[str, Any]]:
    """Choose this bundle's resources: up to `per_bundle` of each type.

    Each type's resources are ranked by `_rank` and the lowest kept, then
    put back in document order. Types are written in quota order.
    """
    picked: list[dict[str, Any]] = []
    for rtype, quota in quotas.items():
        room = min(per_bundle, quota - counts[rtype])
        if room <= 0:
            continue
        pool = [(i, r) for i, r in enumerate(resources) if r.get("resourceType") == rtype]
        ranked = sorted(pool, key=lambda item: _rank(seed, bundle_name, rtype, item))
        picked.extend(r for _, r in sorted(ranked[:room], key=lambda item: item[0]))
    return picked


def _rank(seed: int, bundle_name: str, rtype: str, item: tuple[int, dict[str, Any]]) -> str:
    """Hash one resource into its place in the pick order."""
    index, resource = item
    key = f"{seed}:{bundle_name}:{rtype}:{resource.get('id', index)}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _bundle_resources(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the resources in a bundle, in document order."""
    out = []
    for entry in bundle.get("entry", []):
        resource = entry.get("resource")
        if isinstance(resource, dict) and resource.get("resourceType"):
            out.append(resource)
    return out


def _build_id_index(resources: list[dict[str, Any]]) -> dict[str, str]:
    """Map each resource id to its `<Type>/<id>` reference form.

    Synthea writes intra-bundle references as `urn:uuid:<id>`, where `<id>`
    is the target's `id`. Indexing by bare id lets us rewrite those to the
    relative form that resolves outside the bundle.
    """
    index: dict[str, str] = {}
    for resource in resources:
        rid = resource.get("id")
        rtype = resource.get("resourceType")
        if isinstance(rid, str) and isinstance(rtype, str):
            index[rid] = f"{rtype}/{rid}"
    return index


def _clean(resource: dict[str, Any], id_index: dict[str, str]) -> dict[str, Any]:
    """Strip noisy elements and fix references, without mutating the input."""
    out = {k: v for k, v in resource.items() if k not in _STRIP_ELEMENTS}
    return _rewrite_references(out, id_index)


def _rewrite_references(node: Any, id_index: dict[str, str]) -> Any:
    """Rewrite or drop `urn:uuid:` references throughout a resource tree.

    A reference whose target is in the same bundle becomes `<Type>/<id>`.
    One whose target is not (Synthea references some resources it does not
    export) is dropped: leaving an unresolvable urn:uuid would make every
    resource fail validation before any mutation was applied.
    """
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key == "reference" and isinstance(value, str):
                rewritten = _resolve_reference(value, id_index)
                if rewritten is None:
                    continue
                out[key] = rewritten
            else:
                out[key] = _rewrite_references(value, id_index)
        # A Reference object whose only content was an unresolvable pointer
        # is dropped by the caller if it is now empty except for display.
        return out
    if isinstance(node, list):
        return [_rewrite_references(item, id_index) for item in node]
    return node


def _resolve_reference(value: str, id_index: dict[str, str]) -> str | None:
    """Turn a urn:uuid reference into relative form, or None if unresolvable.

    Non-urn references (already relative, or absolute URLs to an external
    server) pass through untouched.
    """
    if not value.startswith("urn:uuid:"):
        return value
    target_id = value[len("urn:uuid:") :]
    return id_index.get(target_id)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Extract single resources from Synthea FHIR bundles.",
    )
    parser.add_argument(
        "bundle_dir",
        type=Path,
        help="Directory of Synthea bundle JSON files (Synthea's output/fhir).",
    )
    parser.add_argument(
        "output_dir",
        type=Path,
        help="Where to write extracted resources.",
    )
    parser.add_argument(
        "--per-type",
        type=int,
        default=None,
        help="Override the per-resource-type quota for every type.",
    )
    parser.add_argument(
        "--per-bundle",
        type=int,
        default=DEFAULT_PER_BUNDLE,
        help="Most resources of one type to take from one bundle (one patient), at least 1.",
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = parser.parse_args()

    override = None
    if args.per_type is not None:
        override = {rtype: args.per_type for rtype in DEFAULT_QUOTAS}

    try:
        written = extract_corpus(
            args.bundle_dir,
            args.output_dir,
            quotas=override,
            per_bundle=args.per_bundle,
            seed=args.seed,
        )
    except (FileExistsError, ValueError) as exc:
        raise SystemExit(str(exc)) from None

    # Deliberately a sibling of the corpus directory, not inside it: the
    # mutation harness globs `*.json` in the corpus and would try to read
    # the manifest as a resource.
    manifest_path = args.output_dir.parent / f"{args.output_dir.name}-extraction.json"
    manifest_path.write_text(json.dumps(written, indent=2) + "\n", encoding="utf-8", newline=LF)

    by_type: dict[str, int] = {}
    for item in written:
        by_type[item["resource_type"]] = by_type.get(item["resource_type"], 0) + 1
    summary = ", ".join(f"{count} {rtype}" for rtype, count in sorted(by_type.items()))
    print(f"Wrote {len(written)} resources to {args.output_dir} ({summary})")
    short = shortfall(written, override)
    if short:
        missing = ", ".join(f"{n} {rtype}" for rtype, n in sorted(short.items()))
        raise SystemExit(f"quota not met, short by {missing}: too few bundles hold these types")
