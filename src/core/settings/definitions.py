"""What can be configured, declared once.

A setting is described here rather than read straight out of the store, so that
everything downstream, the resolver, the API, and the screen a person edits it
on, works from the same declaration. Adding a setting is one entry, not a new
endpoint and a new form field.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping
import os

from src.config.settings import DEFAULT_TOKEN_LIMIT, REVIEW_DRAFT_PRS
from src.models.config import ConfigType
from src.core.settings.review_defaults import DEFAULT_EXCLUSIONS

# Where a setting can be given a value. Order matters: the narrowest scope that
# has a value wins, which is what lets a repository depart from its
# organisation without detaching from it.
#
# An organisation here is the owner half of a repository's full name, so it is
# whoever holds the namespace on the forge rather than whoever is paying. A
# workspace is the account, and two of them can hold the same repository.
USER = "user"
REPOSITORY = "repository"
WORKSPACE = "workspace"
ORGANIZATION = "organization"

SCOPE_ORDER: tuple[str, ...] = (USER, REPOSITORY, WORKSPACE, ORGANIZATION)


@dataclass(frozen=True)
class Setting:
    key: str
    label: str
    description: str
    type: str
    scopes: tuple[str, ...]
    default: Any
    # What the number means, so a screen can say "days" without hardcoding it.
    unit: str | None = None
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[str, ...] = ()
    # Grouping for presentation, so related settings stay together.
    group: str = "General"
    # Whether the value is a credential. One is written like any other setting
    # and never read back: a screen shows whether it is set, and anything
    # answering with it would put it in a log the first time somebody debugged
    # the screen.
    secret: bool = False
    # Whether the value is several of something rather than one thing. Stored
    # one to a line; drawn as a list somebody adds to and removes from, because
    # a box of lines is a text editor pretending to be a list.
    listed: bool = False
    # Tuning rather than a choice, kept out of the way of the questions.
    advanced: bool = False

    def validate(self, value: Any) -> Any:
        """Return the value coerced to this setting's type, or raise ValueError."""
        coerced = _coerce(value, self.type)
        if self.key == "routing.policy":
            from src.core.repository_routing import RepositoryRoutingPolicy

            coerced = RepositoryRoutingPolicy.model_validate(coerced).model_dump()
        if self.key in {
            "model.profiles",
            "model.profile_credentials",
            "model.purposes",
        }:
            from src.core.model.profiles import ModelProfile, ProfileCredential

            if not isinstance(coerced, dict):
                raise ValueError(f"{self.key} must be an object")
            for name, entry in coerced.items():
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("Profile and purpose names must be nonempty")
                try:
                    if self.key == "model.profiles":
                        ModelProfile.model_validate(entry)
                    elif self.key == "model.profile_credentials":
                        ProfileCredential.model_validate(entry)
                    elif (
                        not isinstance(entry, list)
                        or not entry
                        or any(not isinstance(one, str) or not one for one in entry)
                    ):
                        raise ValueError("A purpose requires a list of profile names")
                except ValueError:
                    raise ValueError(f"Invalid entry in {self.key}") from None
        if self.choices and str(coerced) not in self.choices:
            raise ValueError(f"{self.key} must be one of {', '.join(self.choices)}")
        if self.minimum is not None and coerced < self.minimum:
            raise ValueError(f"{self.key} cannot be below {self.minimum}")
        if self.maximum is not None and coerced > self.maximum:
            raise ValueError(f"{self.key} cannot be above {self.maximum}")
        return coerced


def _coerce(value: Any, type_: str) -> Any:
    if type_ == ConfigType.BOOL:
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("true", "1", "yes", "on")
    if type_ == ConfigType.INT:
        return int(value)
    if type_ == ConfigType.FLOAT:
        return float(value)
    if type_ == ConfigType.JSON:
        return value
    return str(value)


SETTINGS: tuple[Setting, ...] = (
    Setting(
        key="routing.policy",
        label="Repository routing",
        description="Default workspace and automatic registration rules for repositories from your linked installations. Existing connections take precedence.",
        type=ConfigType.JSON,
        scopes=(USER,),
        default={
            "default_workspace_id": None,
            "accept_unconnected": False,
            "match_organization": False,
            "organization_rules": [],
        },
        group="Routing",
    ),
    Setting(
        key="model.profiles",
        label="Model profiles",
        description="Named models, endpoints and token limits for specialist tasks.",
        type=ConfigType.JSON,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default={},
        group="Model",
    ),
    Setting(
        key="model.profile_credentials",
        label="Profile credentials",
        description="Credentials bound to each profile's model and endpoint.",
        type=ConfigType.JSON,
        scopes=(USER, WORKSPACE),
        default={},
        secret=True,
        group="Model",
    ),
    Setting(
        key="model.purposes",
        label="Models by purpose",
        description="Profile names for review, review-evaluation, review-overview, review-search and skill-selection.",
        type=ConfigType.JSON,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default={},
        group="Model",
    ),
    Setting(
        key="narration.provider",
        label="Provider",
        description="Who voices scenario films. OpenAI compatible also reaches a speech server on this machine.",
        type=ConfigType.STRING,
        scopes=(USER, WORKSPACE, ORGANIZATION),
        default=os.getenv("SOURCEANT_NARRATION_PROVIDER", "none"),
        choices=("none", "openai", "cartesia", "elevenlabs"),
        group="Voice",
    ),
    Setting(
        key="narration.voice",
        label="Voice",
        description="The provider's voice id.",
        type=ConfigType.STRING,
        scopes=(USER, WORKSPACE, ORGANIZATION),
        default=os.getenv("SOURCEANT_NARRATION_VOICE", ""),
        group="Voice",
    ),
    Setting(
        key="narration.model",
        label="Speech",
        description="The provider's speech model. Cartesia and ElevenLabs have defaults.",
        type=ConfigType.STRING,
        scopes=(USER, WORKSPACE, ORGANIZATION),
        default=os.getenv("SOURCEANT_NARRATION_MODEL", ""),
        group="Voice",
    ),
    Setting(
        key="narration.base_url",
        label="Address",
        description="Where the speech server answers, such as http://127.0.0.1:8880/v1.",
        type=ConfigType.STRING,
        scopes=(USER, WORKSPACE, ORGANIZATION),
        default=os.getenv("SOURCEANT_NARRATION_BASE_URL", ""),
        group="Voice",
    ),
    Setting(
        key="narration.key",
        label="Key",
        description="The provider's API key.",
        type=ConfigType.STRING,
        scopes=(USER, WORKSPACE),
        default="",
        secret=True,
        group="Voice",
    ),
    Setting(
        key="review.plan",
        label="Review plan",
        description="Standard uses one reviewer. Premium runs independent reviews and evaluations in parallel.",
        type=ConfigType.STRING,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=os.getenv("SOURCEANT_REVIEW_PLAN", "standard"),
        choices=("standard", "premium"),
        group="Review",
    ),
    Setting(
        key="review.finding_scope",
        label="Finding scope",
        description="Report findings on changed lines or anywhere in the reviewed repository.",
        type=ConfigType.STRING,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default="changed-lines",
        choices=("changed-lines", "repository"),
        group="Review",
    ),
    Setting(
        key="review.discovery_passes",
        label="Independent readings per model",
        description="Number of independent discovery readings for each review model.",
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=3,
        minimum=1,
        maximum=10,
        group="Review",
    ),
    Setting(
        key="review.split_large_changes",
        label="Split large changes",
        description=(
            "Split a change into parts that each fit the reading budget, each "
            "read once, instead of reading the whole change several times."
        ),
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=False,
        group="Review",
    ),
    Setting(
        key="review.large_change_maximum_model_calls",
        label="Model calls for large PRs",
        description="Total model-call ceiling for all chunks, summaries, evaluations and recovery in a large review.",
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=256,
        minimum=1,
        maximum=1000,
        group="Review",
    ),
    Setting(
        key="review.maximum_model_calls",
        label="Model calls per review",
        description="Model-call allowance for a standard review or each planned source chunk in a large review. The large-PR ceiling still caps total spending.",
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=64,
        minimum=1,
        maximum=1000,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.time_budget",
        label="Time per review",
        description="Maximum time spent reviewing, including waiting for model capacity. The review stops before the worker deadline.",
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=900,
        minimum=1,
        maximum=1500,
        unit="seconds",
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.output_tokens",
        label="Output tokens per review call",
        description="Default generated token budget, including reasoning, when the model has no explicit output limit. A truncated structured response may retry once with twice this allowance.",
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=8192,
        minimum=1024,
        maximum=131072,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.include_change_digest",
        label="Include change digest",
        description=(
            "When a change is split, give each part the changed files with the "
            "definitions their changed lines fall in, so a definition changed in "
            "another part is visible."
        ),
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=False,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.maximum_parts",
        label="Most parts per change",
        description=(
            "The largest number of parts a change may be split into. A change "
            "that needs more is refused before any model is asked."
        ),
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=64,
        minimum=1,
        maximum=200,
        group="Review",
    ),
    Setting(
        key="review.evaluation_passes",
        label="Evaluations per model",
        description="Number of independent challenges for each evaluator model.",
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=1,
        minimum=0,
        maximum=10,
        group="Review",
    ),
    Setting(
        key="review.expert_readings",
        label="Readings that execute experts",
        description="Limit expert execution to the first readings per model. Zero runs experts in every reading.",
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=0,
        minimum=0,
        maximum=10,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.expert_execution",
        label="Expert execution",
        description="Run selected expert skills as separate passes or include their guidance in each discovery reading. Investigations always include guidance without additional passes.",
        type=ConfigType.STRING,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default="passes",
        choices=("passes", "guidance"),
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.concurrency",
        label="Parallel review participants",
        description="Maximum concurrent model requests across the whole review, including summaries, discovery, evaluations and retries.",
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=6,
        minimum=1,
        maximum=32,
        group="Review",
    ),
    Setting(
        key="review.group_related_files",
        label="Group related files",
        description=(
            "When a change is split, keep files that import each other and "
            "implementations with their tests in the same part, instead of "
            "balancing parts by size."
        ),
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=False,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.direct_dependencies_first",
        label="Direct dependencies first",
        description=(
            "Order imported files by distance from the change, with changed "
            "files first, instead of reading them in import order."
        ),
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=False,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.evaluation_policy",
        label="Finding evaluation policy",
        description=(
            "standard checks each finding against the source; behavioral also "
            "judges demonstrated harm apart from documented intent; "
            "verify-claims also verifies who can trigger a finding, who is "
            "affected and how badly, and ranks it by what was verified."
        ),
        type=ConfigType.STRING,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default="standard",
        choices=("standard", "behavioral", "verify-claims"),
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.evaluate_uncertain_findings",
        label="Evaluate uncertain findings",
        description=(
            "Reviews report findings they are unsure about instead of dropping "
            "them, and evaluation decides whether each is kept."
        ),
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=False,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.include_documentation_files",
        label="Include documentation files",
        description=(
            "Include the repository's documentation and instruction files "
            "(AGENTS.md, CLAUDE.md, CONVENTIONS.md, CONTRIBUTING.md, "
            "ARCHITECTURE.md, README.md) in every reading and evaluation, and "
            "list the rules they state, so findings can be checked against them."
        ),
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=False,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.include_callers_and_callees",
        label="Include callers and callees",
        description=(
            "Include the functions that call each changed definition and the "
            "functions it calls, from the code index where it knows them and "
            "otherwise matched by name in the source, each labelled with how it "
            "was found."
        ),
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=False,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.include_imported_files",
        label="Include imported files",
        description=(
            "Include the package manifests and the source files the changed files "
            "import in every reading and evaluation, within the reading budget."
        ),
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=False,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.evaluation_batch_size",
        label="Candidates per evaluation batch",
        description="Target candidates per evaluation call. Findings in the same file stay together with the full review context.",
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=16,
        minimum=1,
        maximum=100,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.minimum_support",
        label="Required supporting evaluations",
        description="Minimum supported judgments required to retain a model finding.",
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=1,
        minimum=0,
        maximum=100,
        group="Review",
    ),
    Setting(
        key="review.maximum_rejections",
        label="Allowed rejecting evaluations",
        description="Maximum rejecting judgments allowed for a retained model finding.",
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=0,
        minimum=0,
        maximum=100,
        group="Review",
    ),
    Setting(
        key="review.enabled",
        label="Review pull requests",
        description=(
            "Whether anything is reviewed here at all. Off, a delivery is "
            "still received and recorded, and nothing is posted on the pull "
            "request. Turn it off on a repository whose changes are not worth "
            "a review, or on the whole account while you are not paying for "
            "one."
        ),
        type=ConfigType.BOOL,
        scopes=(REPOSITORY, WORKSPACE, ORGANIZATION),
        default=True,
        group="Review",
    ),
    Setting(
        key="review.stop_when_closed",
        label="Stop reviewing a closed pull request",
        description=(
            "Stop a review that is still running when its pull request is "
            "closed or merged. Off, the review finishes and posts."
        ),
        type=ConfigType.BOOL,
        scopes=(REPOSITORY, WORKSPACE, ORGANIZATION),
        default=True,
        group="Review",
    ),
    Setting(
        key="review.stop_on_new_push",
        label="Stop reviewing a revision that has been replaced",
        description=(
            "Stop a review that is still running when new commits are pushed "
            "to its pull request. Off, the review of the older revision "
            "finishes and posts."
        ),
        type=ConfigType.BOOL,
        scopes=(REPOSITORY, WORKSPACE, ORGANIZATION),
        default=True,
        group="Review",
    ),
    Setting(
        key="review.draft_pull_requests",
        label="Review draft pull requests",
        description=(
            "Whether a pull request still marked draft is reviewed. A draft is "
            "usually still being written, so reviewing every push to one "
            "spends a review on a change its author has not finished making. "
            "Left off, the review arrives when the draft is marked ready."
        ),
        type=ConfigType.BOOL,
        scopes=(REPOSITORY, WORKSPACE, ORGANIZATION),
        default=REVIEW_DRAFT_PRS,
        group="Review",
    ),
    Setting(
        key="review.overview.show_minor_suggestions",
        label="Show minor suggestions in overview",
        description="Include minor suggestions in the overview when available.",
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=True,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.overview.show_critical_findings",
        label="Show critical findings in overview",
        description="Include critical findings in the overview when available.",
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=True,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.overview.show_regressions",
        label="Show regressions in overview",
        description="Include regressions in the overview when available.",
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=True,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.reuse_days",
        label="Reuse a review for",
        description=(
            "How long a generated review is served again for the same revision "
            "before it is generated afresh. A new commit is reviewed again "
            "regardless."
        ),
        type=ConfigType.INT,
        scopes=(REPOSITORY, ORGANIZATION),
        default=7,
        unit="days",
        minimum=0,
        maximum=90,
        group="Review",
    ),
    Setting(
        key="review.reuse_responses_days",
        label="Reuse what a model already answered for",
        description=(
            "A review asks a model several times, and the expensive part is "
            "over long before the last of them. Keeping each answer means a "
            "run that fails near the end, or is asked for again, pays only for "
            "what is genuinely missing. An answer is matched on exactly what "
            "was sent, so anything that changed the question is asked afresh. "
            "Set to zero to ask every time."
        ),
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, ORGANIZATION),
        default=1,
        unit="days",
        minimum=0,
        maximum=30,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.analysis_gate_errors",
        label="Stop reading a change with this many errors",
        description=(
            "Where deterministic tools report this many errors or more, say so "
            "and stop, rather than paying a model to read a branch that is "
            "already known to be broken. What was found is reported in full "
            "and the change is marked as needing work, so a run that stops "
            "here is never mistaken for one that approved. Set to zero to read "
            "every change however much is wrong with it."
        ),
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, ORGANIZATION),
        default=0,
        unit="errors",
        minimum=0,
        maximum=1000,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.include_nitpicks",
        label="Include nitpicks",
        description=(
            "Also mention naming, style, docs and optional tidying. Off, a "
            "review sticks to bugs, security and performance."
        ),
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=False,
        group="Review",
    ),
    Setting(
        key="review.expert_passes",
        label="Expert passes",
        description=(
            "auto lets the change decide. Name skill ids, one a line, to run "
            "only those. Empty runs none."
        ),
        type=ConfigType.STRING,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default="auto",
        group="Review",
        listed=True,
    ),
    Setting(
        key="review.exclude_patterns",
        label="Files a review skips",
        description=(
            "One glob a line. A name matches at any depth, a pattern with a "
            "slash matches from the repository root. Lockfiles are skipped "
            "already. Clear the list to review every file."
        ),
        type=ConfigType.STRING,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default=DEFAULT_EXCLUSIONS,
        group="Review",
        listed=True,
    ),
    Setting(
        key="review.reading_budget",
        label="How much a review reads at once",
        description=(
            "How much of a change is read in one go, in tokens. A larger "
            "change is read in parts of this size and the parts are put "
            "together. Dependency context has a separate allowance derived "
            "from this value. Files that exceed it are reported as omitted."
        ),
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, ORGANIZATION),
        default=50_000,
        unit="tokens",
        minimum=2_000,
        maximum=200_000,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.structural_context_file_limit",
        label="Structural context files",
        description=(
            "Maximum changed source files read to build temporary structural "
            "review context. The complete diff remains available to the review."
        ),
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, ORGANIZATION),
        default=20,
        unit="files",
        minimum=1,
        maximum=100,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="review.remember_findings",
        label="Remember what a review said",
        description=(
            "The next review knows what this one said, and anything you "
            "dismissed stays dismissed. A reviewer that rewords itself will "
            "still raise the odd duplicate."
        ),
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, ORGANIZATION),
        default=False,
        group="Review",
    ),
    Setting(
        key="review.check_skills_were_applied",
        label="Check the review honoured each skill",
        description=(
            "After a review, ask the model once per skill whether the change "
            "was actually judged against it, and record the answer. This is "
            "the only thing that tells a skill that was read from one that "
            "was merely attached, which is the whole reason for writing one. "
            "It costs a model call per skill, on a review that has already "
            "paid for several. What it finds is reported, never used to "
            "block: a skill the review missed is a gap in the review, not a "
            "fault in the change. Turn it off on a repository where the bill "
            "matters more than knowing."
        ),
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, ORGANIZATION),
        default=True,
        group="Review",
        advanced=True,
    ),
    Setting(
        key="initialization.candidate_limit",
        label="Maximum knowledge proposals",
        description=(
            "The most proposals one reading of a repository may offer, counted "
            "across the whole run rather than each part it is read in. A reading "
            "normally stops earlier, when a part of the repository stops "
            "yielding claims worth keeping; this is the backstop for one that "
            "does not. A reading stopped by this can be continued from where it "
            "left off."
        ),
        type=ConfigType.INT,
        default=35,
        minimum=1,
        maximum=50,
        scopes=(USER, REPOSITORY, ORGANIZATION),
        group="Knowledge",
    ),
    Setting(
        key="initialization.evidence_limit",
        label="Maximum evidence items",
        description="Maximum evidence items supplied during repository initialization.",
        type=ConfigType.INT,
        default=20,
        minimum=1,
        maximum=100,
        scopes=(REPOSITORY, ORGANIZATION),
        group="Initialization",
    ),
    Setting(
        key="initialization.evidence_character_limit",
        label="Evidence character budget",
        description="Maximum evidence characters supplied in one initialization stage.",
        type=ConfigType.INT,
        default=60_000,
        unit="characters",
        minimum=1_000,
        maximum=100_000,
        scopes=(USER, REPOSITORY, ORGANIZATION),
        group="Knowledge",
    ),
    Setting(
        key="initialization.community_limit",
        label="Maximum parts read separately",
        description=(
            "How many parts of related code a large repository is read in. "
            "Each is given the whole evidence budget and read on its own, so "
            "raising this reads more of the repository and costs proportionally "
            "more. One reads the repository as a single piece."
        ),
        type=ConfigType.INT,
        default=25,
        minimum=1,
        maximum=100,
        scopes=(REPOSITORY, ORGANIZATION),
        group="Initialization",
    ),
    Setting(
        key="initialization.excluded_paths",
        label="Paths left out of the index",
        description=(
            "Path patterns the index does not report. A pattern matches a whole "
            'path segment, so ".github" also leaves everything under it out. '
            "The index still holds them; what reads the index stops seeing them."
        ),
        type=ConfigType.JSON,
        default=(".github", ".codebase-memory"),
        scopes=(USER, REPOSITORY, ORGANIZATION),
        group="Index",
    ),
    Setting(
        key="initialization.investigation_limit",
        label="Maximum follow-up investigations",
        description="Maximum graph identities investigated after initial retrieval.",
        type=ConfigType.INT,
        default=12,
        minimum=0,
        maximum=50,
        scopes=(REPOSITORY, ORGANIZATION),
        group="Initialization",
    ),
    # Whose model, and whose bill. Reading a repository is deterministic and
    # needs none of this; anything that proposes rather than reads does, and it
    # stays off until somebody says which model to ask.
    Setting(
        key="model.name",
        label="Model",
        description=(
            "The model asked when something has to be written rather than "
            "read. Pick one, or name a model of your own reached through "
            "Endpoint."
        ),
        type=ConfigType.STRING,
        scopes=(USER, REPOSITORY, WORKSPACE),
        default="",
        group="Model",
    ),
    Setting(
        key="model.api_key",
        label="API key",
        description=(
            "Your key for that provider. It stays on this machine and is never "
            "shown again once saved."
        ),
        type=ConfigType.STRING,
        scopes=(USER, WORKSPACE),
        default="",
        group="Model",
        secret=True,
    ),
    Setting(
        key="model.base_url",
        label="Endpoint",
        description=(
            "Only for a provider that is not the default, or a model running "
            "on this machine. Leave it empty otherwise."
        ),
        type=ConfigType.STRING,
        scopes=(USER, REPOSITORY, WORKSPACE),
        default="",
        group="Model",
    ),
    Setting(
        key="model.cache_prompts",
        label="Ask the provider to keep the shared part of a prompt",
        description=(
            "A review asks the same model several times and most of what it "
            "sends is the same every time. That part is always put first, "
            "which is enough for a provider that caches on its own. This also "
            "marks where it ends, which is what a provider needs when it will "
            "not work that out for itself. Where the provider keeps a marked "
            "prompt in a store of its own rather than matching it for free, "
            "that store is billed for as long as it lives; turn this off on a "
            "repository where that costs more than the reading it saves."
        ),
        type=ConfigType.BOOL,
        scopes=(USER, REPOSITORY, WORKSPACE),
        default=True,
        group="Model",
        advanced=True,
    ),
    Setting(
        key="model.max_output_tokens",
        label="Maximum output tokens",
        description="Maximum generated tokens per model call, including reasoning. Zero uses the provider default.",
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, WORKSPACE),
        default=0,
        minimum=0,
        group="Model",
        advanced=True,
    ),
    Setting(
        key="model.reasoning_effort",
        label="Reasoning effort",
        description="Reasoning effort for supported models. Leave empty to use the provider default.",
        type=ConfigType.STRING,
        scopes=(USER, REPOSITORY, WORKSPACE),
        default="",
        choices=("", "none", "minimal", "low", "medium", "high", "xhigh", "max"),
        group="Model",
        advanced=True,
    ),
    Setting(
        key="model.token_limit",
        label="Model's context window",
        description=(
            "How many tokens the chosen model accepts. A larger change is read "
            "a file at a time instead of whole."
        ),
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, WORKSPACE),
        default=DEFAULT_TOKEN_LIMIT,
        group="Model",
        advanced=True,
    ),
    # A repository read once is a repository that answers about last month.
    # Reading again is cheap: unchanged files are recognised and skipped.
    Setting(
        key="index.every",
        label="Read repositories again every",
        description=(
            "Minutes between reads. Only changed files are read, so this costs "
            "almost nothing. Zero leaves reading to the button."
        ),
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, ORGANIZATION),
        default=60,
        minimum=0,
        maximum=10_080,
        unit="minutes",
        group="Schedule",
    ),
    # Asking a model costs money every time, so this is off until somebody
    # decides the answers are worth it.
    Setting(
        key="knowledge.every",
        label="Look for new knowledge every",
        description=(
            "Minutes between passes over what a repository says about itself. "
            "Each pass asks the model, so it costs money. Zero, the default, "
            "means only when you ask."
        ),
        type=ConfigType.INT,
        scopes=(USER, REPOSITORY, ORGANIZATION),
        default=0,
        minimum=0,
        maximum=10_080,
        unit="minutes",
        group="Schedule",
    ),
    # Nothing arrives agreed. A person looking at every proposal is the point
    # where most of this stops being used, so a team that trusts the reading
    # can say how sure is sure enough to skip that.
    Setting(
        key="knowledge.accept_above",
        label="Accept on its own above",
        description=(
            "How sure a proposal has to be before it is accepted without "
            "anybody looking, from 0 to 1. Zero, the default, means every "
            "proposal waits for a person. What a repository plainly states "
            "about itself is quoted rather than inferred and counts as one."
        ),
        type=ConfigType.FLOAT,
        scopes=(USER, REPOSITORY, ORGANIZATION),
        default=0.0,
        minimum=0.0,
        maximum=1.0,
        group="Knowledge",
        advanced=True,
    ),
    # The only place a synced skill's uses can be answered for.
    Setting(
        key="skills.uses",
        label="Skill uses set here",
        description=(
            "A skill id to the uses it applies to, as in "
            '{"pptx": {"review": false}}. What is set here outranks the skill\'s '
            "own file."
        ),
        type=ConfigType.JSON,
        scopes=(USER, REPOSITORY, WORKSPACE, ORGANIZATION),
        default={},
        group="Skills",
        advanced=True,
    ),
    # Skills are read from the folders each coding agent keeps them in, and
    # from this product's own. People keep them elsewhere too: in a repository
    # of their own, in a plugin, in a package of a monorepo. Nothing can guess
    # those, so they are named.
    Setting(
        key="skills.paths",
        label="Extra places to look for skills",
        description=(
            "One folder a line, on top of the ones your coding agents use. "
            "Each skill is a directory holding a SKILL.md."
        ),
        type=ConfigType.STRING,
        scopes=(USER, REPOSITORY, ORGANIZATION),
        default="",
        group="Skills",
        listed=True,
    ),
    # How much background work runs at once, and how much of it any one
    # customer may have. The cap is what stops a large backlog belonging to one
    # workspace from being the only thing running.
    Setting(
        key="jobs.per_workspace",
        label="Jobs at once for one workspace",
        description=(
            "How many pieces of background work may run at the same time for a "
            "single workspace. Everyone gets an equal turn up to this number, "
            "so a large backlog waits rather than crowding everybody else out."
        ),
        type=ConfigType.INT,
        scopes=(WORKSPACE, ORGANIZATION),
        default=3,
        minimum=1,
        maximum=100,
        group="Background work",
    ),
    Setting(
        key="jobs.keep_finished_for",
        label="Keep finished jobs for",
        description=(
            "How many days a finished job is kept before it is cleared away. "
            "Zero keeps them for ever, which makes this the largest table in "
            "the database soon enough."
        ),
        type=ConfigType.INT,
        scopes=(ORGANIZATION,),
        default=14,
        minimum=0,
        maximum=365,
        unit="days",
        group="Background work",
    ),
)

BY_KEY: Mapping[str, Setting] = {setting.key: setting for setting in SETTINGS}


def get(key: str) -> Setting:
    setting = BY_KEY.get(key)
    if setting is None:
        raise KeyError(f"Unknown setting: {key}")
    return setting


def for_scope(scope: str) -> tuple[Setting, ...]:
    """The settings that may be given a value at this scope."""
    return tuple(setting for setting in SETTINGS if scope in setting.scopes)


@dataclass(frozen=True)
class Resolved:
    """A value, and where it came from, so a screen can say which."""

    key: str
    value: Any
    # "user", "repository", "workspace", "organization", or "default".
    source: str
    # The scope the value was read from, absent when it is the default.
    source_id: str | None = None
    setting: Setting | None = field(default=None, compare=False)
