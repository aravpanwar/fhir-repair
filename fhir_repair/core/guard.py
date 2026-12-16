"""Hallucination guard: the permissions a strategy needs before it runs.

Each strategy declares one permission. The repairer refuses to call a
strategy whose permission is denied and records the refusal in the audit
log. The guard checks permissions before a strategy runs; it does not check
the value a strategy writes. For example, `llm.suggest_terminology_match`
requires `allow_bind_required_valueset`, and the tool sends the edited
resource back to HAPI without checking the proposed code against the bound
ValueSet itself.
"""

from __future__ import annotations

from dataclasses import dataclass, fields

# The permission names are part of the audit log schema. Renaming a
# permission here breaks downstream log consumers, so any change is a
# major version bump on the audit schema.
PERMISSIONS: tuple[str, ...] = (
    "allow_reformat",
    "allow_bind_required_valueset",
    "allow_bind_extensible_valueset",
    "allow_add_missing_required_field",
    "allow_change_existing_clinical_value",
)


@dataclass
class HallucinationGuard:
    """Five permissions for the kinds of change a strategy can make.

    Changes to clinical content are off by default.
    """

    # Rewrite an existing value to a valid wire format. Lowest risk: the
    # clinical content is unchanged, only the encoding moves.
    allow_reformat: bool = True

    # Pick a code from a ValueSet bound with `required` strength. Medium
    # risk: the answer set is closed, but the mapping is interpretive.
    allow_bind_required_valueset: bool = True

    # Pick a code from a ValueSet bound with `extensible` or `preferred`
    # strength. Medium-high risk: the answer set is open and the LLM
    # may pick a code outside the suggested set.
    allow_bind_extensible_valueset: bool = False

    # Invent a value for a required field that was missing. High risk:
    # there is no source signal in the input, so any value is interpretation.
    allow_add_missing_required_field: bool = False

    # Replace or remove a clinical value the user provided.
    allow_change_existing_clinical_value: bool = False

    def is_allowed(self, permission: str) -> bool:
        """Check whether a named permission is granted.

        Raises ValueError if the permission name is unknown. This catches
        typos in strategy implementations early rather than silently
        denying.
        """
        if permission not in PERMISSIONS:
            raise ValueError(
                f"Unknown permission: {permission!r}. Known permissions: {', '.join(PERMISSIONS)}"
            )
        return bool(getattr(self, permission))

    def to_dict(self) -> dict[str, bool]:
        """Serialise the current permission set, e.g. for audit metadata."""
        return {f.name: bool(getattr(self, f.name)) for f in fields(self)}

    @classmethod
    def strict(cls) -> HallucinationGuard:
        """Deny every permission."""
        return cls(
            allow_reformat=False,
            allow_bind_required_valueset=False,
            allow_bind_extensible_valueset=False,
            allow_add_missing_required_field=False,
            allow_change_existing_clinical_value=False,
        )

    @classmethod
    def permissive(cls) -> HallucinationGuard:
        """Grant every permission. Intended for benchmarking only."""
        return cls(
            allow_reformat=True,
            allow_bind_required_valueset=True,
            allow_bind_extensible_valueset=True,
            allow_add_missing_required_field=True,
            allow_change_existing_clinical_value=True,
        )
