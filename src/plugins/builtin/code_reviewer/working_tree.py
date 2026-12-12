"""Reviews a checkout: the second way in to the reviewer in ``reviewing.py``.

``plugin.py`` is the first, taking a diff from a forge and posting comments
back. This one takes a folder and returns the answer for a screen to draw.

Folders and skills are resolved from whatever registered them.
"""

from __future__ import annotations

from src.plugins.builtin.code_reviewer.overview import summarize_changes

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Sequence

from src.models.code_review import summary_from

from src.core.change_context import (
    GitError,
    branch_of,
    commits_in,
    commits_since,
    default_branch,
    read_change,
)
from src.core.knowledge import KnowledgeQuery
from src.core.model import provider_for, purpose_provider
from src.core.parallel import MODEL_CONCURRENCY, parallel_map
from src.core.review_performance import review_session, background, stage
from src.core.settings.configuration import Configuration
from src.core.review import Told, reviewer
from src.core.analysis import (
    about_the_change,
    also_reported,
    examine,
    touched_lines,
)
from src.core.review_coverage import ANALYSIS, Coverage, read_and_unread
from src.core.scope import Scope
from src.utils.diff_parser import parse_diff
from src.utils.logger import logger
from src.core.skills import (
    BLOCKING,
    Change,
    LLMSkillChecker,
    Skill,
    SkillVerdict,
    split,
)

from src.core.environment import LOCAL
from src.core.repositories import registry
from src.core.services import ServiceRegistry, service_registry
from src.core.skills import SkillLibrary, SkillType

MAX_SKILLS = 5
MAX_KNOWLEDGE = 25

# How many baseline documents are worth asking about on their own. More than a
# couple and every review pays for the same answer twice.


class ReviewRefused(Exception):
    """A review that cannot be run, with the status to answer with.

    Carries the status rather than raising an HTTP error, since a plugin does
    not know it is behind a web server.
    """

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def on_disk(root: Path):
    """Reads a changed file from the checkout."""
    seen: dict[str, str | None] = {}

    def read(path: str) -> str | None:
        if path not in seen:
            target = root / path
            try:
                seen[path] = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                seen[path] = None
        return seen[path]

    return read


def told(recorded, skills) -> tuple[Told, ...]:
    """Recorded decisions and skills, as prose under headings."""
    sections: list[Told] = []

    if recorded:
        lines = [
            "Recorded against this repository. A change that contradicts one of "
            "these is worth raising even where the code reads well.\n"
        ]
        for item in recorded:
            why = dict(item.properties).get("why", "")
            lines.append(f"- **{item.id}** ({item.type}): {item.summary}")
            if why:
                lines.append(f"  Why: {why}")
        sections.append(Told("What this team has already decided", "\n".join(lines)))

    if skills:
        lines = [
            "Written by the team for whatever reads their code. Judge the change "
            "against these as well as against the code itself, and say which one "
            "a suggestion comes from where it comes from one.\n"
        ]
        for skill in skills:
            lines.append(f"### {skill.name}")
            if skill.description:
                lines.append(f"_{skill.description}_")
            body = (skill.body or "").strip()
            if body:
                lines.append(body[:6_000])
            lines.append("")
        sections.append(Told("What this team expects of work here", "\n".join(lines)))

    return tuple(sections)


def remember(review, scope, services, configuration: Configuration) -> None:
    """Keep what a review said, so the next one knows it has said it before.

    Off unless asked for: a reviewer that rewords itself raises the odd
    duplicate under any fingerprint. Nothing here fails a review.
    """
    from src.core.review import OPEN, ReviewFinding, finding_store, prints_for

    if not configuration.value("review.remember_findings"):
        return

    kept = finding_store(services)
    if kept is None or review is None:
        return

    for one in review.code_suggestions or ():
        names = prints_for(one.file_name, one.comment or "", one.suggested_code or "")
        try:
            # Under any name it already answers to, so a finding whose wording
            # changed but whose code did not keeps the state somebody set.
            known = next(
                (
                    name
                    for name in names
                    if getattr(kept, "get_finding", None)
                    and kept.get_finding(scope, name) is not None
                ),
                names[0],
            )
            kept.put_finding(
                scope,
                ReviewFinding(
                    id=known,
                    state=OPEN,
                    summary=one.comment or "",
                    # Where it was last seen. Useful to a reader, and never the
                    # identity: a line moves, a finding does not.
                    code_anchor=f"{one.file_name}:{one.start_line}",
                    properties={
                        "category": one.category.value if one.category else "",
                        "also": list(names[1:]),
                    },
                ),
            )
        except Exception as error:  # noqa: BLE001 - whatever a store raises
            # This one, not the rest. A store that refuses one finding is no
            # reason to forget the others a review just made.
            logger.warning(f"A finding was not kept: {error}")
            continue


def reviewed(review) -> dict[str, Any]:
    """One review, in the shape a screen and an agent read."""
    if review is None:
        return {}
    summary = review.summary
    return {
        "execution": review.execution,
        "verdict": review.verdict.value if review.verdict else "",
        "summary": {
            "overview": summary.overview if summary else "",
            "key_improvements": list(summary.key_improvements) if summary else [],
            "minor_suggestions": list(summary.minor_suggestions) if summary else [],
            "critical_issues": list(summary.critical_issues) if summary else [],
        },
        "suggestions": [
            {
                "path": one.file_name,
                "start_line": one.start_line,
                "end_line": one.end_line,
                "side": one.side.value if one.side else "",
                "comment": one.comment,
                "category": one.category.value if one.category else "",
                # Both sides, so a suggestion reads as a change rather than as
                # an addition out of nowhere.
                "existing_code": one.existing_code or "",
                "suggested_code": one.suggested_code or "",
            }
            for one in (review.code_suggestions or [])
        ],
        "notes": {
            name: getattr(review, name)
            for name in (
                "code_quality",
                "potential_bugs",
                "performance",
                "readability",
                "security",
                "refactoring_suggestions",
                "documentation_suggestions",
            )
            if getattr(review, name)
        },
    }


def verdict_payload(verdict: SkillVerdict) -> dict[str, Any]:
    return {
        "skill": verdict.skill_id,
        "passed": verdict.passed,
        "note": verdict.note,
        "findings": [
            {
                "detail": finding.detail,
                "severity": finding.severity,
                "path": finding.path,
                "line": finding.line,
            }
            for finding in verdict.findings
        ],
    }


def skill_payload(skill: Skill, full: bool = False) -> dict[str, Any]:
    listed = {
        "id": skill.id,
        "name": skill.name,
        "description": skill.description,
        "origin": skill.origin,
        "path": skill.path,
        "paths": list(skill.paths),
        "reviews": skill.reviews,
        "automatic": skill.automatic,
    }
    if full:
        listed["body"] = skill.body
    return listed


@dataclass
class WorkingTreeReviews:
    """Assembles a checkout's change and asks the registered reviewer about it."""

    repositories: Any = None
    skills: SkillLibrary | None = None
    knowledge: Any = None
    services: ServiceRegistry = field(default=service_registry)

    def _folders(self):
        found = self.repositories or registry(self.services)
        if found is None:
            raise ReviewRefused(503, "Nothing here knows which folders to review.")
        return found

    def _library(self) -> SkillLibrary:
        found = self.skills
        if found is None:
            try:
                found = self.services.resolve(SkillLibrary)
            except LookupError:
                found = None
        if found is None:
            raise ReviewRefused(503, "Nothing here knows where the skills are.")
        return found

    def _entry(self, repository: str):
        """The folder to review, registering a checkout nobody has filed yet."""
        folders = self._folders()
        if repository.startswith(("/", "~", ".")):
            return folders.named(LOCAL, repository, register=True)
        return folders.named(LOCAL, repository)

    def _requirements(self, changes, repository: str, suggestions) -> list[dict]:
        """Each approved requirement the change touches, and whether it holds.

        What is found is also kept, so the requirement page shows it and later
        reviews of these files start from the requirement.
        """
        from src.core.requirements.checking import remember
        from src.plugins.builtin.code_reviewer.context import (
            core_acceptance,
            core_requirements,
            requirement_checks,
        )

        workspace = Scope.from_mapping({"workspace": LOCAL})
        scoped = replace(
            changes,
            requirement_scopes=(
                workspace.extend({"repository": repository}),
                workspace,
            ),
        )
        try:
            checks = requirement_checks(self.services, scoped, suggestions or ())
        except Exception as error:  # noqa: BLE001 - a review stands without them
            logger.warning("Requirement checks failed: %s", type(error).__name__)
            return []
        writer = core_requirements()
        if checks and writer is not None:
            remember(
                checks,
                writer,
                core_acceptance(),
                repository=repository,
                source_ref=f"local review of {changes.title or repository}",
                revision=changes.revision or "",
                actor=LOCAL,
            )
        return [
            {
                "id": one.requirement.id,
                "text": one.requirement.summary,
                "verdict": one.verdict,
                "files": list(one.files),
                "reason": one.reason,
            }
            for one in checks
        ]

    @review_session
    def review(
        self,
        *,
        repository: str,
        against: str = "",
        title: str = "",
        description: str = "",
        skills: Sequence[str] = (),
        use_model: bool = True,
        system: str = "",
        head: str = "",
    ) -> dict[str, Any]:
        """What changed, what applies to it, and what the reviewer made of it."""
        entry = self._entry(repository)
        repository = entry.name
        root = Path(entry.path)
        if head:
            from src.core.change_context.git import _git

            if not against or _git(root, "rev-parse", "HEAD").strip() != head:
                raise ReviewRefused(
                    400, "The checkout does not match the requested head"
                )
            if _git(root, "status", "--porcelain", "--untracked-files=all"):
                raise ReviewRefused(400, "The requested head requires a clean checkout")
        configuration = Configuration(repository=repository, user=LOCAL)
        code_index = None
        read_content = on_disk(root)
        services = self.services
        if head:
            from src.core.code_index import InMemoryCodeIndex, CodeIndexReader
            from src.core.code_index.emit import emit_file_graph
            from src.core.review.checkout import checkout_source
            from src.core.review.source_search import searchable_snapshot

            paths, read_content = checkout_source(root, head)
            code_index = InMemoryCodeIndex()
            for path in paths:
                source = read_content(path)
                if source is not None:
                    emit_file_graph(code_index, entry.scope, path, source)
            services = services.with_service(CodeIndexReader, code_index, "checkout")
            services = searchable_snapshot(
                services, entry.scope, paths, read_content, revision=head
            )

        try:
            changes = read_change(
                root,
                entry.scope,
                against=against,
                title=title,
                description=description,
                complete_diff=bool(head),
                impact_scope=(
                    Scope.from_mapping({"workspace": system}) if system else None
                ),
            )
        except GitError as error:
            raise ReviewRefused(400, str(error)) from error

        # Named explicitly: several worktrees of one repository look alike.
        where = {
            "path": str(root),
            "branch": branch_of(root),
            "against": against or default_branch(root),
        }

        if changes is None:
            return {
                "ready": True,
                "changed": [],
                "skills": [],
                "knowledge": [],
                "verdicts": [],
                "review": {},
                "where": {**where, "base": "", "commits": 0},
                "note": "Nothing has changed in this checkout.",
            }

        from src.core.review.exclusions import review_diff

        filtered_diff, omitted = review_diff(changes.diff, configuration)
        analysis_task = None
        if use_model and filtered_diff.strip():
            paths = [path for path in changes.paths if path not in omitted]

            def analyze():
                with stage("static-analysis-preparation", files=len(paths)):
                    return examine(root, paths, self.services)

            analysis_task = background(analyze)

        everything = self._library().all(LOCAL, repository)
        if skills:
            wanted = set(skills)
            chosen = tuple(skill for skill in everything if skill.id in wanted)
        else:
            from src.core.skills.selection import for_review, said_here

            # No model where nothing is judged, so no call to choose skills either.
            picking = (
                provider_for(configuration, self.services, purpose="review")
                if use_model
                else None
            )
            if picking is not None:
                picking = purpose_provider(
                    configuration, self.services, "skill-selection", picking
                )
            try:
                chosen = for_review(
                    everything,
                    Change(
                        title=changes.title,
                        description=changes.description,
                        paths=changes.paths,
                    ),
                    configuration.value("review.expert_passes"),
                    limit=MAX_SKILLS,
                    said=said_here(configuration.value("skills.uses")),
                    ask=picking.generate_text if picking is not None else None,
                    model=picking.model if picking is not None else "",
                )
            except ValueError as error:
                raise ReviewRefused(400, str(error)) from error

        recorded = ()
        if self.knowledge is not None:
            recorded = self.knowledge.search(
                KnowledgeQuery(scope=entry.scope, limit=MAX_KNOWLEDGE)
            ).items

        answer: dict[str, Any] = {
            "changed": [
                {
                    "path": item.path,
                    "change": item.change,
                    "patch": dict(item.properties).get("patch", ""),
                }
                for item in changes.files
            ],
            "base": changes.base_revision,
            "where": {
                **where,
                "base": changes.base_revision,
                "commits": commits_since(root, changes.base_revision),
            },
            "commits": commits_in(root, changes.base_revision),
            "skills": [skill_payload(skill) for skill in chosen],
            "knowledge": [
                {"id": item.id, "type": item.type, "summary": item.summary}
                for item in recorded
            ],
            "verdicts": [],
            "review": {},
            "ready": True,
            "note": "",
        }

        if not use_model:
            answer["note"] = (
                "Read what changed and what applies to it. Nothing was judged."
            )
            return answer

        provider = provider_for(configuration, self.services, purpose="review")
        if provider is None:
            raise ReviewRefused(
                400,
                "No model is configured. Choose one in "
                "Settings, or ask for what changed without judging it.",
            )

        if not chosen and configuration.value("review.plan") != "premium":
            answer["note"] = "No skill here bears on what changed."
            answer["requirements"] = self._requirements(changes, repository, ())
            answer["ready"] = not any(
                one["verdict"] == "breaks" for one in answer["requirements"]
            )
            return answer

        judge = reviewer(services)
        if head:
            from src.plugins.builtin.code_reviewer.reviewing import CodeReviewer

            if isinstance(judge, CodeReviewer):
                judge = replace(judge, services=services)
        if judge is None:
            raise ReviewRefused(
                503, "Nothing here is able to review. The code reviewer is not loaded."
            )

        coverage = Coverage()
        diff = filtered_diff
        for path in omitted:
            coverage.record(
                "changed file",
                "exclusion pattern",
                answered=False,
                target=path,
                reason="excluded by review.exclude_patterns",
            )
        if not diff.strip():
            answer["note"] = "All changed files are excluded from review."
            answer["coverage"] = coverage.as_dict()
            return answer
        changes = replace(
            changes,
            diff=diff,
            files=tuple(f for f in changes.files if f.path not in omitted),
        )

        from src.plugins.builtin.code_reviewer.overview import prepare_overview

        prepared_overview = None
        try:
            prepared_overview = prepare_overview(
                changes.diff,
                provider,
                configuration,
                {"title": changes.title, "description": changes.description},
                services=services,
            )
        except Exception as error:
            logger.warning("Overview preparation failed: %s", type(error).__name__)

        whole = split(
            [
                skill
                for skill in chosen
                if skill.type
                not in {SkillType.REVIEW_PASS, SkillType.INITIALIZATION_PASS}
            ]
        )
        subject = Change(
            title=changes.title,
            description=changes.description,
            paths=changes.paths,
            diff=changes.diff,
        )
        checker = LLMSkillChecker(ask=provider.generate_text, model=provider.model)

        def check_skills():
            with stage("skill-checks", count=len(whole)):
                return parallel_map(
                    lambda skill: checker.check(skill, subject),
                    whole,
                    MODEL_CONCURRENCY,
                )

        checked_skills = background(check_skills) if whole else None

        # This path has a real checkout, so the tools read it where it sits.
        analysis = (
            None
            if configuration.value("review.plan") == "premium"
            else analysis_task.result()
        )
        if configuration.value("review.finding_scope") == "changed-lines":
            analysis = about_the_change(
                analysis, touched_lines(parse_diff(changes.diff))
            )
        for name in analysis.ran if analysis is not None else ():
            coverage.record(ANALYSIS, name, answered=True, target=repository)
        for name in analysis.unavailable if analysis is not None else ():
            coverage.record(
                ANALYSIS,
                name,
                answered=False,
                target=repository,
                reason="could not run over this change",
            )

        try:
            review = judge.review(
                replace(
                    changes,
                    title=changes.title or f"Work on {where['branch']}",
                    configuration=configuration,
                ),
                provider=provider,
                read_content=read_content,
                root=root,
                **({"code_index": code_index} if code_index is not None else {}),
                coverage=coverage,
                told=told(
                    recorded,
                    [
                        skill
                        for skill in chosen
                        if skill.type
                        not in {SkillType.REVIEW_PASS, SkillType.INITIALIZATION_PASS}
                    ],
                )
                + (
                    (
                        Told(
                            "Finding locations",
                            "Use RIGHT-side line numbers from the head checkout. Anchor removed guards to the surviving code whose behavior is affected.",
                        ),
                    )
                    if head
                    else ()
                ),
                skills=tuple(
                    skill for skill in chosen if skill.type == SkillType.REVIEW_PASS
                ),
                expert_passes="\n".join(
                    skill.id for skill in chosen if skill.type == SkillType.REVIEW_PASS
                ),
                # A checkout is indexed as it is, not as a commit, so the
                # graph is filed under the repository alone.
                code_scope=entry.scope,
                analysis=analysis,
                analysis_task=analysis_task,
            )
            if review is not None:
                reviewed_summary = review.summary
                try:
                    review.summary = summarize_changes(
                        changes.diff,
                        provider,
                        configuration,
                        {"title": changes.title, "description": changes.description},
                        review.code_suggestions or (),
                        services=self.services,
                        prepared=prepared_overview,
                    )
                except Exception as error:  # noqa: BLE001
                    logger.warning("Review overview failed: %s", type(error).__name__)
                    answer["note"] = (
                        "Overview generation failed; evaluated review retained."
                    )
                    review.summary = summary_from(
                        list(review.code_suggestions or ()), reviewed_summary
                    )
                if review.execution and reviewed_summary is not None:
                    review.summary.critical_issues = list(
                        dict.fromkeys(
                            [
                                *review.summary.critical_issues,
                                *reviewed_summary.critical_issues,
                            ]
                        )
                    )
                    review.summary.minor_suggestions = list(
                        dict.fromkeys(
                            [
                                *review.summary.minor_suggestions,
                                *reviewed_summary.minor_suggestions,
                            ]
                        )
                    )
                also_reported(review, analysis)
        except ReviewRefused:
            raise
        except Exception as error:  # noqa: BLE001 - whatever a provider raises
            raise ReviewRefused(502, str(error)) from error

        answer["coverage"] = coverage.as_dict()
        if review is None:
            answer["note"] = "Nothing in this change could be read as code."
            return answer

        if review.summary is not None:
            review.summary.coverage = read_and_unread(coverage)
        answer["review"] = reviewed(review)
        remember(review, entry.scope, self.services, configuration)

        focused = [skill for skill in chosen if skill.type == SkillType.REVIEW_PASS]
        answer["skills"] = [skill_payload(skill) for skill in (*whole, *focused)]

        # Concurrent: asked in turn, five rules is a minute, which is long
        # enough for something in between to time out.
        try:
            verdicts = []
            if checked_skills is not None:
                verdicts = checked_skills.result()
        except Exception as error:  # noqa: BLE001 - whatever a provider raises
            raise ReviewRefused(502, str(error)) from error

        answer["verdicts"] = [verdict_payload(verdict) for verdict in verdicts]
        answer["requirements"] = self._requirements(
            changes, repository, review.code_suggestions
        )
        blocked = any(
            finding.severity == BLOCKING
            for verdict in verdicts
            for finding in verdict.findings
        ) or any(one["verdict"] == "breaks" for one in answer["requirements"])
        answer["ready"] = (
            not blocked
            and answer["review"].get("verdict") != "REQUEST_CHANGES"
            and (
                not answer["review"].get("execution")
                or answer["review"].get("verdict") == "APPROVE"
            )
        )
        return answer
