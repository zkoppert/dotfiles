"""Keep private collector diagnostics separate from fixed public explanations."""

REASONS = {
    "reference_unsupported": (
        "identity",
        "The Action reference uses a form the reviewer cannot verify.",
        "Review the reference identity and supported workflow syntax.",
    ),
    "identity_unresolved": (
        "identity",
        "The pinned Action could not be tied to one verified stable release.",
        "Verify the source repository, commit pins, and release tags.",
    ),
    "graph_incomplete": (
        "graph",
        "The dependency graph does not cover every changed Action reference.",
        "Complete the immutable Action identity evidence before approval.",
    ),
    "graph_conflict": (
        "graph",
        "Dependency graph evidence conflicts with the workflow changes.",
        "Resolve the conflicting dependency identities before approval.",
    ),
    "source_unavailable": (
        "source",
        "Complete immutable upstream source could not be retrieved.",
        "Restore source access or complete a manual source review.",
    ),
    "source_incomplete": (
        "source",
        "The available source does not cover every changed file.",
        "Complete the source inventory before reviewing the update.",
    ),
    "large_review_required": (
        "size",
        "The complete change exceeds the automatic source-review limits.",
        "Complete a manual review. Automatic large-change review is not enabled.",
    ),
    "external_execution": (
        "source",
        "The Action executes code outside the verified source evidence.",
        "Review the external execution artifact before approval.",
    ),
    "advisory_unavailable": (
        "advisory",
        "Current vulnerability advisory data is incomplete or unavailable.",
        "Restore complete target advisory checks before approval.",
    ),
    "advisory_found": (
        "advisory",
        "Target dependency evidence reports a vulnerability.",
        "Inspect the private advisory findings before approving the update.",
    ),
    "repair_unverified": (
        "repair",
        "Automatic repair evidence does not match the evaluated revision.",
        "Review the repaired commit manually before approval.",
    ),
    "reviewer_failed": (
        "review",
        "The source reviewer could not return a valid evidence-bound result.",
        "Inspect the private reviewer diagnostics and retry safely.",
    ),
}


class ReviewBlocked(ValueError):
    """Carry a fixed reason code without publishing diagnostic exception text."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code if isinstance(code, str) and code in REASONS else None
        self.stage = REASONS[self.code][0] if self.code else None
