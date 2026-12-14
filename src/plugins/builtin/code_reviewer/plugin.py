"""
Code Reviewer Plugin for SourceAnt.

Subscribes to pull request events and generates automated code reviews.
"""

import difflib
import functools
import time
from concurrent.futures import ThreadPoolExecutor
from src.core.parallel import SharedReader, submit
from src.core.review.exclusions import review_diff
from src.core.review.stopping import abandoned
import re
from typing import Dict, Any, Optional, List

from rapidfuzz import fuzz

from src.core.plugins import BasePlugin, PluginMetadata, PluginType
from src.core.plugins import event_hooks

from src.core.change_context import ChangeSet
from src.core.model import provider_for
from src.core.settings.configuration import Configuration
from src.core.review_performance import review_session
from src.core.mcp import contribute_tools
from src.core.review import Reviewer, WorkingTreeReviewer
from src.core.analysis import (
    ERROR,
    NOTE,
    WARNING,
    about_the_change,
    also_reported,
    examine,
    touched_lines,
)
from src.core.analysis.checkout import written_out
from src.core.review_coverage import (
    ANALYSIS,
    Coverage,
    GRAPH,
    REACH,
    read_and_unread,
    systems_read,
)
from src.plugins.builtin.code_reviewer.context import (
    changed_files,
    requirement_checks,
)
from src.core.requirements.checking import rendered as rendered_checks
from src.plugins.builtin.code_reviewer.reviewing import CodeReviewer, verdict_from
from src.plugins.builtin.code_reviewer.prompts import ReviewPrompts
from src.plugins.builtin.code_reviewer.overview import summarize_changes
from src.plugins.builtin.code_reviewer.tools import ReviewTools
from src.plugins.builtin.code_reviewer.working_tree import WorkingTreeReviews
from src.core.scope import Scope
from src.integrations.github.github import GitHub
from src.llms.llm_factory import llm
from src.models.code_review import Verdict, summary_from
from src.models.pull_request import PullRequest
from src.models.repository import Repository
from src.utils.diff_parser import parse_diff
from src.utils.line_mapper import LineMapper
from src.guards.base import GuardAction
from src.guards.duplicate_approval import DuplicateApprovalGuard
from src.utils.logger import logger
from src.utils.review_record_service import get_last_reviewed_sha, save_review_record


def resume_reviewing(repository: str, number: int) -> None:
    """Let a reopened pull request be reviewed again."""
    if not repository or not number:
        return
    from src.core.review.stopping import resume

    resume(repository, number)


def supersede_review(repository: str, number: int, revision: str) -> None:
    """Record the revision now under review and drop other queued reviews."""
    if not repository or not number or not revision:
        return
    from src.core.review.stopping import supersede

    supersede(repository, number, revision)
    _drop_queued(repository, number)


def stop_reviewing(repository: str, number: int) -> None:
    """Cancel a queued review of this pull request and stop a running one."""
    if not repository or not number:
        return
    from src.core.review.stopping import abandon

    abandon(repository, number)
    logger.info("Stopped reviewing %s#%s: it was closed", repository, number)
    _drop_queued(repository, number)


def _drop_queued(repository: str, number: int) -> None:
    """Cancel queued deliveries for this pull request."""
    from src.core.jobs import job_store
    from src.models.repository_event import RepositoryEvent

    try:
        store = job_store()
        waiting = list(store.pending())
    except Exception:  # noqa: BLE001
        logger.warning("Could not read the queue", exc_info=True)
        return

    for job in waiting:
        try:
            event_id = (job.payload or {}).get("repository_event_id")
            if event_id is None:
                continue
            event = RepositoryEvent.get(int(event_id))
            if (
                event is not None
                and event.repository_full_name == repository
                and event.number == number
            ):
                store.cancel(job.id)
        except Exception:  # noqa: BLE001
            logger.warning("Could not cancel job %s", job.id, exc_info=True)


def _with_severity(review) -> dict | None:
    """The review as sent to a reader, each finding carrying the severity
    policy gave it, so no reader has to decide it again."""
    if review is None:
        return None
    from src.models.code_review import severity_of

    dumped = review.model_dump(mode="json")
    for written, suggestion in zip(
        dumped.get("code_suggestions") or [], review.code_suggestions or []
    ):
        written["severity"] = severity_of(suggestion).value
    return dumped


def unreachable_model(model: str, missing, chosen: str) -> dict:
    """Why a review stopped before reading, in terms that name the model.

    The model that cannot be reached is often not the one somebody set: a
    model named at a scope the delivery does not resolve leaves the one the
    deployment was started with, and a list of variables alone sends the
    reader looking at a key that was never the problem.
    """
    return {
        "status": "error",
        "message": (
            f"No credentials are configured for {model or 'the review model'}: "
            + ", ".join(missing)
            + (
                ""
                if chosen
                else ". Nothing here names a model, so the one this deployment "
                "was started with was used."
            )
        ),
        "error_type": "no_credentials",
    }


class CodeReviewerPlugin(BasePlugin):
    """
    Code Reviewer Plugin that subscribes to pull request events.

    Generates automated code reviews using LLMs and posts them to GitHub.
    Only processes GitHub App events (not OAuth events which are for activity tracking).
    """

    _plugin_name = "code_reviewer"

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        """Initialize the Code Reviewer plugin."""
        super().__init__(config)

    @property
    def metadata(self) -> PluginMetadata:
        """Return plugin metadata."""
        return PluginMetadata(
            name="code_reviewer",
            version="1.0.0",
            description="Automated code review generation for pull requests",
            author="SourceAnt Team",
            plugin_type=PluginType.INTEGRATION,
            dependencies=[],
            config_schema={
                "type": "object",
                "properties": {
                    "enabled": {
                        "type": "boolean",
                        "description": "Enable/disable code reviews",
                        "default": True,
                    },
                },
            },
            enabled=True,
            priority=25,  # High priority for core functionality
        )

    async def _initialize(self) -> None:
        """Initialize the plugin."""
        logger.info("Initializing Code Reviewer plugin")

        # Subscribe to pull request events
        event_hooks.subscribe_to_events(
            plugin_name=self.metadata.name,
            callback=self._handle_event,
            event_types=[
                "pull_request.opened",
                "pull_request.synchronize",
                "pull_request.reopened",
                "pull_request.ready_for_review",
                "pull_request.closed",
            ],
        )

        logger.info("Code Reviewer plugin initialized and subscribed to PR events")

    async def _register_services(self) -> None:
        """Register the reviewer and the two ways in to it."""
        self.services.register(
            Reviewer,
            CodeReviewer(services=self.services),
            self.metadata.name,
        )
        self.services.register(
            WorkingTreeReviewer,
            WorkingTreeReviews(knowledge=self._knowledge(), services=self.services),
            self.metadata.name,
        )
        contribute_tools(
            ReviewTools(services=self.services), self.metadata.name, self.services
        )
        contribute_tools(
            ReviewPrompts(services=self.services), self.metadata.name, self.services
        )

    @staticmethod
    def _knowledge():
        """Recorded knowledge, or None where there is nowhere to keep it."""
        from src.config.db import get_engine
        from src.core.knowledge import SQLKnowledgeRepository

        engine = get_engine()
        if engine is None:
            return None
        try:
            return SQLKnowledgeRepository(engine)
        except Exception as error:  # noqa: BLE001 - a store that will not open
            logger.warning(f"Reviewing without recorded knowledge: {error}")
            return None

    async def _start(self) -> None:
        """Start the plugin."""
        logger.info("Starting Code Reviewer plugin")

        # Verify LLM is available
        try:
            llm_instance = llm()
            logger.info(f"Code Reviewer using LLM: {llm_instance.__class__.__name__}")
        except Exception as e:
            logger.error(f"Failed to initialize LLM for code reviews: {e}")
            raise

        logger.info("Code Reviewer plugin started successfully")

    async def _stop(self) -> None:
        """Stop the plugin."""
        logger.info("Stopping Code Reviewer plugin")
        # No background tasks to stop
        logger.info("Code Reviewer plugin stopped")

    async def _cleanup(self) -> None:
        """Cleanup plugin resources."""
        logger.info("Cleaning up Code Reviewer plugin")
        # Event subscriptions will be cleaned up by plugin manager
        logger.info("Code Reviewer plugin cleanup completed")

    async def _handle_event(
        self, event_type: str, event_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Handle pull request events for code review.

        Args:
            event_type: Type of event (e.g., "pull_request.opened")
            event_data: Event data from broadcaster

        Returns:
            Processing result dictionary
        """
        try:
            # Only process GitHub App events (not OAuth activity tracking)
            auth_type = event_data.get("auth_type", "github_app")
            if auth_type != "github_app":
                logger.debug(
                    f"Skipping {event_type} from {auth_type} - Code Reviewer only processes GitHub App events"
                )
                return {
                    "processed": False,
                    "reason": "OAuth events not processed for reviews",
                }

            # Check if plugin is enabled
            if not self.get_config("enabled", True):
                return {"processed": False, "reason": "Code Reviewer plugin disabled"}

            # Extract event data
            repository_event = event_data.get("repository_event")
            user_context = event_data.get("user_context")
            repository_context = event_data.get("repository_context")
            payload = event_data.get("payload", {})

            if not repository_event or not repository_context:
                return {"processed": False, "reason": "Missing required event data"}

            logger.info(
                f"Processing {event_type} for PR #{repository_event.get('number')} "
                f"in {repository_context.get('full_name')}"
            )

            # Create model instances
            repository = Repository(
                name=repository_context["name"], owner=repository_context["owner"]
            )

            pull_request_payload = payload.get("pull_request", {})
            head_sha = pull_request_payload.get("head", {}).get("sha")
            base_sha = pull_request_payload.get("base", {}).get("sha")

            pull_request = PullRequest(
                number=repository_event.get("number"),
                title=repository_event.get("title"),
                draft=pull_request_payload.get("draft", False),
                merged=pull_request_payload.get("merged", False),
                base_sha=base_sha,
                head_sha=head_sha,
            )

            settings = Configuration(
                repository=repository_context.get("full_name"),
                workspace=payload.get("sourceant_workspace_id"),
                user=payload.get("sourceant_owner_id"),
            ).with_workspace()

            if event_type.endswith(".closed"):
                if settings.value("review.stop_when_closed"):
                    stop_reviewing(
                        repository_context.get("full_name") or "",
                        pull_request.number or 0,
                    )
                return {"processed": False, "reason": "the pull request is closed"}

            if event_type.endswith(".reopened"):
                resume_reviewing(
                    repository_context.get("full_name") or "",
                    pull_request.number or 0,
                )

            stop_on_push = bool(settings.value("review.stop_on_new_push"))
            if head_sha and stop_on_push:
                supersede_review(
                    repository_context.get("full_name") or "",
                    pull_request.number or 0,
                    head_sha,
                )

            # Check if we should skip this PR
            skip_reason = self._should_skip_review(pull_request, settings)
            if skip_reason:
                logger.info(f"Skipping review: {skip_reason}")
                return {"processed": False, "reason": skip_reason}

            pr_metadata = {
                "title": repository_event.get("title"),
                "description": pull_request_payload.get("body"),
                "number": repository_event.get("number"),
                "base_ref": pull_request_payload.get("base", {}).get("ref"),
                "head_ref": pull_request_payload.get("head", {}).get("ref"),
            }

            # Generate and post review
            review_result = await self.generate_review(
                repository,
                pull_request,
                pr_metadata=pr_metadata,
                event_type=event_type,
                repository_full_name=repository_context.get("full_name"),
                # Both settled by whoever sent the delivery. A repository two
                # workspaces have connected names none on its own, and working
                # it out again here would throw away the answer.
                workspace=payload.get("sourceant_workspace_id"),
                user=payload.get("sourceant_owner_id"),
                revision=(head_sha or "") if stop_on_push else "",
                completion_event={
                    "repository": repository_context,
                    "pull_request": {
                        "number": pull_request.number,
                        "title": pull_request.title,
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                        "draft": pull_request.draft,
                    },
                    "user_context": user_context,
                    "original_event": event_data,
                },
            )

            if review_result.get("status") == "error":
                raise RuntimeError(review_result.get("message") or "Review failed")

            # Broadcast review completion event
            if review_result.get("status") == "success":
                await event_hooks.broadcast_event(
                    event_type="sourceant.review_completed",
                    event_data={
                        "repository": repository_context,
                        "pull_request": {
                            "number": pull_request.number,
                            "title": pull_request.title,
                            "base_sha": pull_request.base_sha,
                            "head_sha": pull_request.head_sha,
                            "draft": pull_request.draft,
                        },
                        "user_context": user_context,
                        "review_result": review_result,
                        "original_event": event_data,
                    },
                    source_plugin=self.metadata.name,
                )

            return {
                "processed": True,
                "review_result": review_result,
                "pr_number": pull_request.number,
                "repository": repository_context.get("full_name"),
            }

        except Exception as e:
            logger.error(f"Error processing {event_type} event: {e}", exc_info=True)

            # Broadcast error event
            await event_hooks.broadcast_event(
                event_type="sourceant.review_failed",
                event_data={
                    "error": str(e),
                    "event_type": event_type,
                    "event_data": event_data,
                },
                source_plugin=self.metadata.name,
            )

            return {"processed": False, "error": str(e)}

    def _should_skip_review(
        self, pull_request: PullRequest, configuration: Configuration
    ) -> Optional[str]:
        """
        Check if we should skip reviewing this pull request.

        Args:
            pull_request: PullRequest instance
            configuration: the scopes this delivery's settings resolve from

        Returns:
            Reason to skip or None if should proceed
        """
        if not configuration.value("review.enabled"):
            return "Reviews are turned off here"

        if pull_request.merged:
            return f"Pull request #{pull_request.number} is already merged"

        if pull_request.draft and not configuration.value("review.draft_pull_requests"):
            return f"Pull request #{pull_request.number} is a draft"

        if not pull_request.number:
            return "Invalid pull request number"

        return None

    @review_session
    async def generate_review(
        self,
        repository: Repository,
        pull_request: PullRequest,
        pr_metadata: Optional[Dict[str, Any]] = None,
        event_type: Optional[str] = None,
        repository_full_name: Optional[str] = None,
        post: bool = True,
        workspace: str | None = None,
        user: str | None = None,
        revision: str = "",
        completion_event: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """
        Generate code review and post it to GitHub.

        Args:
            repository: Repository instance
            pull_request: PullRequest instance
            pr_metadata: Optional PR metadata dict
            event_type: Event type string (e.g. "pull_request.synchronize")
            repository_full_name: Full repo name (e.g. "owner/repo")
            revision: Commit being reviewed. Empty disables the revision check,
                so the review runs whatever has since been pushed.

        Returns:
            Review generation and posting results
        """
        try:
            # Get GitHub client
            github = GitHub()

            repo_full_name = (
                repository_full_name or f"{repository.owner}/{repository.name}"
            )

            # Incremental review: on synchronize, only review new changes
            raw_diff = None
            if event_type == "pull_request.synchronize" and pull_request.head_sha:
                last_sha = get_last_reviewed_sha(repo_full_name, pull_request.number)
                if last_sha and last_sha != pull_request.head_sha:
                    try:
                        raw_diff = github.get_diff_between_shas(
                            owner=repository.owner,
                            repo=repository.name,
                            base_sha=last_sha,
                            head_sha=pull_request.head_sha,
                        )
                        logger.info(
                            f"Incremental review: diffing {last_sha[:8]}..{pull_request.head_sha[:8]}"
                        )
                    except ValueError:
                        logger.warning(
                            "Incremental diff failed (possible force push). Falling back to full diff."
                        )
                        raw_diff = None

            full_diff = github.get_diff(
                owner=repository.owner,
                repo=repository.name,
                pr_number=pull_request.number,
                base_sha=pull_request.base_sha,
                head_sha=pull_request.head_sha,
            )
            if not full_diff:
                return {
                    "status": "error",
                    "message": "No diff could be computed",
                    "error_type": "no_diff",
                }

            expected_files = pull_request.changed_files
            if (
                isinstance(expected_files, int)
                and expected_files > 0
                and len(parse_diff(full_diff)) != expected_files
            ):
                raise ValueError(
                    "The pull request diff is incomplete. No review was started."
                )
            raw_diff = raw_diff or full_diff

            from src.core.workspace import workspace_holding

            workspace = workspace or workspace_holding(repo_full_name)
            configuration = Configuration(
                repository=repo_full_name, workspace=workspace, user=user
            )
            full_diff, omitted = review_diff(full_diff, configuration)
            raw_diff, _ = review_diff(raw_diff, configuration)
            parsed_files = parse_diff(raw_diff)
            line_mapper = LineMapper(parse_diff(full_diff))
            if not raw_diff.strip():
                return {
                    "status": "skipped",
                    "message": "All changed files are excluded from review.",
                    "excluded_files": list(omitted),
                }
            llm_instance = provider_for(configuration, self.services, purpose="review")
            if llm_instance is None:
                return {
                    "status": "error",
                    "message": "No model is configured to review with",
                    "error_type": "no_model",
                }

            # Before the reading, not at the first call: the passes in between
            # are the expensive part and they are paid for either way.
            missing = llm_instance.missing_credentials()
            if missing:
                return unreachable_model(
                    getattr(llm_instance, "model", ""),
                    missing,
                    str(configuration.value("model.name") or ""),
                )

            from src.core.review.planning import (
                build_chunks,
                artifact_file,
                relationships,
                review_cost,
                reading_budget,
            )
            from src.core.review_performance import current_budget

            from src.core.review.planning import discovery_models

            import hashlib
            import json
            from uuid import uuid4
            from src.events.review_previews import review_run_key

            logical_run_key = review_run_key.get() or uuid4().hex
            identity = json.dumps(
                [
                    logical_run_key,
                    workspace or "",
                    repo_full_name,
                    pull_request.base_sha,
                    pull_request.head_sha,
                ]
            )
            run_id = hashlib.sha256(identity.encode()).hexdigest()

            planned_models = (
                discovery_models(configuration, self.services, llm_instance)
                if configuration.value("review.plan") == "premium"
                else (llm_instance,)
            )
            if not planned_models or any(
                model.missing_credentials() for model in planned_models
            ):
                raise ValueError(
                    "A planned review participant has no configured credentials"
                )
            costs = tuple(review_cost(model) for model in planned_models)
            preflight = build_chunks(
                raw_diff,
                review_id=run_id,
                cost=lambda text: max(cost(text) for cost in costs),
                input_budget=min(
                    reading_budget(configuration, model) for model in planned_models
                ),
                maximum_parts=int(configuration.value("review.maximum_parts") or 64),
                adjacency=relationships(
                    self.services,
                    Scope.from_mapping(
                        {
                            "repository": repo_full_name,
                            "revision": pull_request.head_sha or "",
                        }
                    ),
                ),
            )
            artifacts = tuple(file for file in parsed_files if artifact_file(file))
            artifact_paths = {file.file_path for file in artifacts}
            overview_diff = "\n".join(
                one.diff_text
                for one in parse_diff(full_diff)
                if one.file_path not in artifact_paths
            )
            from src.core.model import purpose_provider

            summary_model = purpose_provider(
                configuration, self.services, "review-overview", llm_instance
            )
            if summary_model is None or summary_model.missing_credentials():
                raise ValueError(
                    "The planned overview model has no configured credentials"
                )
            summary_plan = build_chunks(
                overview_diff,
                review_id=run_id,
                cost=summary_model.count_tokens,
                input_budget=reading_budget(configuration, summary_model),
                maximum_parts=int(configuration.value("review.maximum_parts") or 64),
            )
            large_review = len(preflight) > 1 or len(summary_plan) > 1
            active_budget = current_budget()
            if active_budget is not None and large_review:
                active_budget.stopped = lambda: abandoned(
                    repo_full_name, pull_request.number, revision
                )
                active_budget.check_current()
                calls_per_part = 1
                if configuration.value("review.plan") == "premium":
                    from src.core.model import providers_for

                    evaluations = int(
                        configuration.value("review.evaluation_passes") or 0
                    )
                    evaluation_models = (
                        providers_for(configuration, "review-evaluation", self.services)
                        if evaluations
                        else ()
                    )
                    if any(model.missing_credentials() for model in evaluation_models):
                        raise ValueError(
                            "A planned evaluator has no configured credentials"
                        )
                    calls_per_part = max(
                        1,
                        len(planned_models) + len(evaluation_models) * evaluations,
                    )
                active_budget.plan_parts(
                    max(1, len(preflight)),
                    configuration,
                    calls_per_part=calls_per_part,
                    extra_calls=max(0, 2 * len(summary_plan) - 1),
                )
            if active_budget is not None and large_review:
                import hashlib
                import json
                from src.config.db import get_engine
                from src.core.review.work_store import SQLReviewWork
                from src.core.settings.definitions import SETTINGS

                settings_digest = hashlib.sha256(
                    json.dumps(
                        {
                            setting.key: configuration.value(setting.key)
                            for setting in SETTINGS
                        },
                        sort_keys=True,
                        default=str,
                    ).encode()
                ).hexdigest()
                work = SQLReviewWork(get_engine())
                work.open(
                    run_id,
                    workspace=workspace or "",
                    repository=repo_full_name,
                    revision=pull_request.head_sha or "",
                    maximum_calls=active_budget.maximum_calls,
                    chunks=preflight,
                    plan={
                        "output_tokens": active_budget.output_tokens,
                        "intent": hashlib.sha256(
                            json.dumps(
                                [pull_request.title, pull_request.body, pr_metadata],
                                sort_keys=True,
                                default=str,
                            ).encode()
                        ).hexdigest(),
                        "base": pull_request.base_sha,
                        "digest": hashlib.sha256(raw_diff.encode()).hexdigest(),
                        "settings": settings_digest,
                    },
                )
                active_budget.work, active_budget.run_id = work, run_id
                from src.events.review_previews import running_preview

                if running_preview.get():
                    from src.core.cache import cache, Owner

                    cache().set(
                        "review.run",
                        str(running_preview.get()),
                        run_id,
                        ttl=86400,
                        scope=Owner("workspace", workspace or ""),
                    )

            total_tokens = sum(
                llm_instance.count_tokens(pf.diff_text) for pf in parsed_files
            )

            logger.info(f"Total tokens in diff: {total_tokens}")

            existing_comments = github.get_existing_bot_review_comments(
                repository.owner, repository.name, pull_request.number
            )
            previous_summary = github.get_previous_review_summary(
                repository.owner, repository.name, pull_request.number
            )
            read_changed_file = SharedReader(
                lambda path: github.get_file_content(
                    repository.owner, repository.name, path, pull_request.head_sha
                )
            )

            code_scope = Scope.from_mapping(
                {
                    "repository": repo_full_name,
                    "revision": pull_request.head_sha,
                }
            )
            changed = changed_files(parsed_files)
            if not changed:
                return {
                    "status": "error",
                    "message": "No reviewable files in diff",
                    "error_type": "no_diff",
                }

            from src.core.skills import SkillLibrary

            try:
                skill_library = self.services.resolve(SkillLibrary)
            except LookupError:
                review_skills = ()
            else:
                review_skills = skill_library.all(workspace or "", repo_full_name)

            coverage = Coverage()
            for artifact in artifacts:
                coverage.record(
                    "artifact integrity and provenance",
                    "artifact disposition",
                    answered=False,
                    target=artifact.file_path,
                    reason="Artifact contents require provenance and loader checks; excluded from model source reading",
                )
            for path in omitted:
                coverage.record(
                    "changed file",
                    "exclusion pattern",
                    answered=False,
                    target=path,
                    reason="excluded by review.exclude_patterns",
                )

            # A tool needs files on a disk and this path never clones one, so
            # the changed files are written out as they stand after the change.
            gate = int(configuration.value("review.analysis_gate_errors") or 0)
            analysis = None
            if configuration.value("review.plan") != "premium" or gate:
                with written_out(
                    [one.path for one in changed if one.path not in artifact_paths],
                    read_changed_file,
                ) as (
                    analysis_root,
                    analysis_paths,
                ):
                    analysis = examine(analysis_root, analysis_paths, self.services)
            gate_analysis = about_the_change(analysis, touched_lines(parsed_files))
            if configuration.value("review.finding_scope") == "changed-lines":
                analysis = gate_analysis
            for name in analysis.ran if analysis is not None else ():
                coverage.record(ANALYSIS, name, answered=True, target=repo_full_name)
            for name in analysis.unavailable if analysis is not None else ():
                coverage.record(
                    ANALYSIS,
                    name,
                    answered=False,
                    target=repo_full_name,
                    reason="could not run over this change",
                )

            errors = gate_analysis.counted(ERROR) if gate_analysis is not None else 0
            if gate and errors >= gate:
                return self._too_broken_to_read(
                    github, repository, pull_request, gate_analysis, gate, post
                )

            if not workspace:
                # A repository two workspaces both connected has no one graph
                # to read, so the walk is pointed at the repository alone and
                # arrives nowhere. Said, because an empty answer from a walk
                # that had nowhere to go reads exactly like a change that
                # reaches nothing.
                coverage.record(
                    REACH,
                    GRAPH,
                    answered=False,
                    target=repo_full_name,
                    reason=("nothing said which graph to read for this repository"),
                )
            with ThreadPoolExecutor(max_workers=1) as overview_pool:
                if overview_diff.strip():
                    overview = submit(
                        overview_pool,
                        summarize_changes,
                        overview_diff,
                        llm_instance,
                        configuration,
                        pr_metadata,
                        services=self.services,
                    )
                else:
                    from concurrent.futures import Future
                    from src.models.code_review import CodeReviewSummary

                    overview = Future()
                    overview.set_result(
                        CodeReviewSummary(
                            overview="Only artifacts changed. Provenance and loader checks remain incomplete.",
                            minor_suggestions=[],
                            critical_issues=[],
                        )
                    )
                change_guidance = ()
                if large_review:
                    import json
                    from src.core.review.models import Told

                    change_guidance = (
                        Told(
                            "Whole pull request context",
                            json.dumps(overview.result().model_dump(mode="json"))[
                                :16000
                            ],
                        ),
                    )
                reviewed = ChangeSet(
                    scope=Scope.from_mapping({"repository": repo_full_name}),
                    configuration=configuration,
                    knowledge_scopes=(
                        (
                            Scope.from_mapping({"repository": repo_full_name}),
                            Scope.from_mapping({"workspace": workspace}),
                        )
                        if workspace
                        else ()
                    ),
                    requirement_scopes=(
                        (
                            Scope.from_mapping(
                                {
                                    "workspace": workspace,
                                    "repository": repo_full_name,
                                }
                            ),
                            Scope.from_mapping({"workspace": workspace}),
                        )
                        if workspace
                        else ()
                    ),
                    impact_scope=(
                        Scope.from_mapping({"workspace": workspace})
                        if workspace
                        else None
                    ),
                    files=changed,
                    revision=pull_request.head_sha or "",
                    base_revision=pull_request.base_sha or "",
                    title=pull_request.title or "",
                    description=getattr(pull_request, "body", "") or "",
                    diff=raw_diff,
                    repository_paths=functools.cache(
                        lambda: tuple(
                            github.list_paths(
                                repository.owner,
                                repository.name,
                                pull_request.head_sha,
                            )
                        )
                    ),
                )
                final_review = CodeReviewer(services=self.services).review(
                    reviewed,
                    provider=llm_instance,
                    told=change_guidance,
                    skills=review_skills,
                    read_content=read_changed_file,
                    existing_comments=existing_comments,
                    previous_summary=previous_summary,
                    code_scope=code_scope,
                    metadata=pr_metadata,
                    coverage=coverage,
                    revision=revision,
                    analysis=analysis,
                )
                written_overview = overview.result()
            if final_review is None:
                return {
                    "status": "error",
                    "message": "No diff could be computed",
                    "error_type": "no_diff",
                }

            if existing_comments and final_review.code_suggestions:
                before_count = len(final_review.code_suggestions)
                final_review.code_suggestions = self._filter_duplicate_suggestions(
                    final_review.code_suggestions, existing_comments
                )
                removed = before_count - len(final_review.code_suggestions)
                if removed:
                    logger.info(
                        f"Filtered {removed} duplicate suggestion(s) already posted on PR"
                    )
                    if not final_review.execution:
                        final_review.verdict = verdict_from(
                            final_review.code_suggestions
                        )

            reviewed_summary = final_review.summary
            final_review.summary = summary_from(
                final_review.code_suggestions or (), written_overview
            )
            if final_review.execution and reviewed_summary is not None:
                final_review.summary.critical_issues = list(
                    dict.fromkeys(
                        [
                            *final_review.summary.critical_issues,
                            *reviewed_summary.critical_issues,
                        ]
                    )
                )
                final_review.summary.minor_suggestions = list(
                    dict.fromkeys(
                        [
                            *final_review.summary.minor_suggestions,
                            *reviewed_summary.minor_suggestions,
                        ]
                    )
                )
            if active_budget is not None and active_budget.continuation:
                from src.core.review_budget import ReviewContinuation

                raise ReviewContinuation("The review will continue automatically")
            also_reported(final_review, analysis)
            checks = requirement_checks(
                self.services, reviewed, final_review.code_suggestions
            )
            if final_review.summary is not None:
                final_review.summary.requirements = rendered_checks(checks)
                final_review.summary.systems = systems_read(
                    coverage, final_review.code_suggestions or ()
                )
                final_review.summary.coverage = read_and_unread(coverage)
            for attempt in coverage.attempts:
                if attempt.looked_for:
                    logger.info(
                        "Searched %s for %s: %s",
                        attempt.target,
                        ", ".join(attempt.looked_for),
                        ", ".join(attempt.found) or "nothing",
                    )
            logger.info("Review coverage: %s", coverage.as_dict())

            if artifacts and final_review.verdict == Verdict.APPROVE:
                final_review.verdict = Verdict.COMMENT

            if active_budget is not None and active_budget.work is not None:
                active_budget.check_current()
                active_budget.work.ensure_active(active_budget.run_id)

            # Apply review guards
            guards = [DuplicateApprovalGuard()]
            for guard in guards:
                result = guard.check(repository, pull_request, final_review, github)
                if result.action == GuardAction.BLOCK:
                    logger.info(f"Review blocked by guard: {result.reason}")
                    return {
                        "status": "blocked",
                        "message": result.reason,
                        "error_type": "guard_blocked",
                    }
                if result.review:
                    final_review = result.review
                    logger.info(f"Review modified by guard: {result.reason}")

            incomplete = bool(
                not final_review.coverage_complete or coverage.unread or artifacts
            )

            def completed(connection=None):
                if incomplete:
                    from src.core.events import emit

                    emit(
                        type="review.coverage_incomplete",
                        workspace=workspace,
                        data={
                            "repository": repo_full_name,
                            "review": active_budget.run_id if active_budget else "",
                            "provider": "",
                            "model": "",
                        },
                        session=connection,
                    )

            if active_budget is not None and active_budget.work is not None:
                if not active_budget.work.complete(
                    active_budget.run_id, on_completed=completed
                ):
                    raise RuntimeError("The review run was stopped before publication")
            else:
                completed()

            if post and checks:
                from src.core.requirements.checking import remember
                from src.plugins.builtin.code_reviewer.context import (
                    core_acceptance,
                    core_requirements,
                )

                writer = core_requirements()
                if writer is not None:
                    remember(
                        checks,
                        writer,
                        core_acceptance(),
                        repository=repo_full_name,
                        source_ref=pull_request.url,
                        revision=revision or pull_request.head_sha or "",
                    )

            # Post review to GitHub, unless this is a preview run
            post_result = None
            if post:
                from src.config.settings import QUEUE_MODE

                if QUEUE_MODE == "database":
                    from src.events.review_posting import queue_review

                    job_id = queue_review(
                        repository,
                        pull_request,
                        final_review,
                        full_diff,
                        configuration,
                        self.services,
                        completion_event,
                    )
                    return {
                        "status": "pending",
                        "message": "Review generated; delivery queued",
                        "posting_job_id": job_id,
                    }
                for attempt in range(3):
                    if abandoned(repo_full_name, pull_request.number, revision):
                        return {
                            "status": "skipped",
                            "message": "Review no longer wanted",
                        }
                    post_result = github.post_review(
                        repository=repository,
                        pull_request=pull_request,
                        code_review=final_review,
                        line_mapper=line_mapper,
                        configuration=configuration,
                    )
                    if post_result.get("status") != "pending" or attempt == 2:
                        break
                    time.sleep(max(post_result.get("retry_after", 60), 60 * 2**attempt))
                if post_result.get("status") in ("error", "pending"):
                    return {
                        "status": "error",
                        "message": post_result.get("message")
                        or "Review posting failed",
                        "error_type": "review_posting_failed",
                    }
                if pull_request.head_sha and pull_request.base_sha:
                    save_review_record(
                        repo_full_name,
                        pull_request.number,
                        pull_request.head_sha,
                        pull_request.base_sha,
                    )

            logger.info(
                f"Review generation {'and posting ' if post else '(preview) '}"
                f"completed for PR #{pull_request.number}"
            )

            return {
                "status": "success",
                "review_posted": post_result,
                "review": _with_severity(final_review),
                "suggestions_count": (
                    len(final_review.code_suggestions)
                    if final_review.code_suggestions
                    else 0
                ),
                "verdict": (
                    final_review.verdict.value if final_review.verdict else "COMMENT"
                ),
                "total_tokens": total_tokens,
                "coverage": coverage.as_dict(),
            }

        except Exception as e:
            from src.core.review_budget import ReviewContinuation
            from src.core.review_performance import current_budget

            pending_budget = current_budget()
            if pending_budget and pending_budget.cancelled:
                return {
                    "status": "skipped",
                    "message": "Review stopped",
                    "error_type": "review_cancelled",
                }
            if isinstance(e, ReviewContinuation) or (
                pending_budget and pending_budget.continuation
            ):
                from src.events.review_previews import running_preview, request_for
                from src.core.jobs import job_store

                response = {
                    "status": "pending",
                    "continuation": True,
                    "run_id": pending_budget.run_id,
                    "progress": pending_budget.work.progress(pending_budget.run_id),
                }
                if not running_preview.get():
                    queued = job_store().enqueue(
                        request_for(
                            repo_full_name,
                            pull_request,
                            pr_metadata,
                            workspace,
                            user,
                            post,
                            run_key=logical_run_key,
                            event_type=event_type,
                            completion_event=completion_event,
                            revision=revision,
                        )
                    )
                    response["job_id"] = queued
                    response["status"] = "queued"
                return response
            if pending_budget and pending_budget.work is not None:
                progress = pending_budget.work.progress(pending_budget.run_id)
                if progress and progress["state"] == "cancelled":
                    return {
                        "status": "skipped",
                        "message": "Review stopped",
                        "error_type": "review_cancelled",
                    }
                from src.core.review.events import report_failure

                pending_budget.work.fail(
                    pending_budget.run_id,
                    on_failed=lambda connection: report_failure(
                        e,
                        workspace=workspace,
                        repository=repository_full_name,
                        review=pending_budget.run_id,
                        session=connection,
                    ),
                )
            else:
                from src.core.review.events import report_failure

                report_failure(
                    e,
                    workspace=workspace,
                    repository=repository_full_name,
                    review=pending_budget.run_id if pending_budget else "",
                )
            logger.error(f"Error generating/posting review: {e}", exc_info=True)
            from src.core.notifications import report_failure

            report_failure(e, workspace=workspace, repository=repository.full_name)
            return {
                "status": "error",
                "message": str(e),
                "error_type": "review_generation_failed",
            }

    @staticmethod
    def _too_broken_to_read(github, repository, pull_request, analysis, gate, post):
        """Say what is wrong and stop, rather than paying to read past it.

        Nothing about this is an approval and it must never read as one: the
        findings go out in full, the verdict asks for changes, and the notice
        says which threshold stopped the reading and what it counted.
        """
        counted = ", ".join(
            f"{analysis.counted(severity)} {severity}"
            for severity in (ERROR, WARNING, NOTE)
            if analysis.counted(severity)
        )
        told = analysis.rendered() or ""
        message = (
            f"Static analysis reported {analysis.counted(ERROR)} errors on this "
            f"change, at or above the {gate} this repository stops at, so it "
            "has not been read further. Nothing here is an approval: what "
            f"follows is what the tools found ({counted}), not a review.\n\n"
            f"{told}"
        )
        logger.info(
            f"Not reading {repository.full_name}#{pull_request.number}: "
            f"{analysis.counted(ERROR)} errors at a threshold of {gate}"
        )
        if post:
            github.post_notice(
                repository.owner, repository.name, pull_request.number, message
            )
        return {
            "status": "success",
            "gated": True,
            "verdict": Verdict.REQUEST_CHANGES.value,
            "message": message,
            "analysis": {
                "errors": analysis.counted(ERROR),
                "warnings": analysis.counted(WARNING),
                "notes": analysis.counted(NOTE),
                "threshold": gate,
                "ran": list(analysis.ran),
                "unavailable": list(analysis.unavailable),
            },
        }

    @staticmethod
    def _filter_duplicate_suggestions(
        suggestions: List,
        existing_comments: List[Dict[str, Any]],
    ) -> List:
        """Remove suggestions that match already-posted bot comments."""
        filtered = []
        for suggestion in suggestions:
            if CodeReviewerPlugin._is_duplicate(suggestion, existing_comments):
                logger.info(
                    f"Filtering duplicate suggestion on {suggestion.file_name}:"
                    f"{suggestion.start_line}-{suggestion.end_line}"
                )
                continue
            filtered.append(suggestion)
        return filtered

    LINE_TOLERANCE = 3
    CODE_SIMILARITY_THRESHOLD = 85
    COMMENT_SIMILARITY_THRESHOLD = 70
    COMMENT_SIMILARITY_STRICT = 60

    @staticmethod
    def _extract_suggestion_code(body: str) -> Optional[str]:
        match = re.search(r"```suggestion\s*\n(.*?)```", body, re.DOTALL)
        return match.group(1).strip() if match else None

    @staticmethod
    def _normalize(text: str) -> str:
        return re.sub(r"\s+", " ", text.strip().lower())

    @staticmethod
    def _lines_overlap(
        s_start: int, s_end: int, ec_start: int, ec_end: int, tolerance: int = 0
    ) -> bool:
        return (s_start - tolerance) <= ec_end and (s_end + tolerance) >= ec_start

    @staticmethod
    def _text_similarity(a: str, b: str) -> float:
        """Return 0-100 similarity using the best of rapidfuzz and difflib."""
        if not a or not b:
            return 0.0
        rf_score = max(
            fuzz.ratio(a, b),
            fuzz.token_sort_ratio(a, b),
            fuzz.token_set_ratio(a, b),
        )
        dl_score = difflib.SequenceMatcher(None, a, b).ratio() * 100
        return max(rf_score, dl_score)

    @staticmethod
    def _is_duplicate(suggestion, existing_comments: List[Dict[str, Any]]) -> bool:
        for ec in existing_comments:
            if ec.get("path") != suggestion.file_name:
                continue

            ec_line = ec.get("line")
            ec_start = ec.get("start_line") or ec_line
            if not ec_line:
                continue

            s_start = suggestion.start_line
            s_end = suggestion.end_line

            exact_overlap = CodeReviewerPlugin._lines_overlap(
                s_start, s_end, ec_start, ec_line
            )
            fuzzy_overlap = CodeReviewerPlugin._lines_overlap(
                s_start,
                s_end,
                ec_start,
                ec_line,
                tolerance=CodeReviewerPlugin.LINE_TOLERANCE,
            )

            if not fuzzy_overlap:
                continue

            ec_body = ec.get("body", "")

            ec_code = CodeReviewerPlugin._extract_suggestion_code(ec_body)
            s_code = suggestion.suggested_code
            if ec_code and s_code:
                code_sim = CodeReviewerPlugin._text_similarity(
                    CodeReviewerPlugin._normalize(s_code),
                    CodeReviewerPlugin._normalize(ec_code),
                )
                if code_sim >= CodeReviewerPlugin.CODE_SIMILARITY_THRESHOLD:
                    return True

            s_comment = CodeReviewerPlugin._normalize(suggestion.comment or "")
            ec_comment = CodeReviewerPlugin._normalize(ec_body)
            comment_sim = CodeReviewerPlugin._text_similarity(s_comment, ec_comment)

            if (
                exact_overlap
                and comment_sim >= CodeReviewerPlugin.COMMENT_SIMILARITY_STRICT
            ):
                return True

            if comment_sim >= CodeReviewerPlugin.COMMENT_SIMILARITY_THRESHOLD:
                return True

        return False
