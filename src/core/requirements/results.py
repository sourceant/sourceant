"""Results a review or a test run records against a requirement.

Each requirement gets one standing criterion per way of checking it, so a new
result supersedes the last one of its kind instead of piling up beside it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import uuid4

from src.core.scope import Scope

from .acceptance import AcceptanceCriterion, CriterionAssessment, EvidenceRecord

REVIEW = "review"
TEST = "test"
STATEMENTS = {
    REVIEW: "A code review of each change that touches this requirement finds it still holds.",
    TEST: "Every automated test that names this requirement passes.",
}


@dataclass(frozen=True)
class Result:
    requirement_id: str
    method: str
    outcome: str
    title: str
    source_ref: str
    rationale: str
    revision: str = ""
    details: Mapping[str, Any] = field(default_factory=dict)
    producer: str = "sourceant"


def _criterion(acceptance, scope: Scope, requirement_id: str, method: str, actor):
    report = acceptance.report(scope, requirement_id)
    current = next((item for item in report["criteria"] if item["id"] == method), None)
    previous = ((current or {}).get("assessment") or {}).get("id", "")
    if current is None or current["requirement_revision"] != report["revision"]:
        revised = acceptance.put_criterion(
            scope,
            AcceptanceCriterion(
                id=method,
                requirement_id=requirement_id,
                statement=STATEMENTS[method],
                method=method,
            ),
            current["revision"] if current else "",
            actor,
        )
        return revised, report["revision"], previous
    return current, report["revision"], previous


def record(acceptance, scope: Scope, result: Result, actor: str) -> dict:
    """Store what was observed and decide the requirement's criterion with it."""
    if result.method not in STATEMENTS:
        raise ValueError(f"A result comes from one of: {', '.join(STATEMENTS)}")
    criterion, revision, previous = _criterion(
        acceptance, scope, result.requirement_id, result.method, actor
    )
    evidence = EvidenceRecord(
        id=f"{result.method}-{uuid4().hex}",
        type=result.method,
        title=result.title,
        source_ref=result.source_ref,
        observed_at=datetime.now(timezone.utc).isoformat(),
        result={"outcome": result.outcome, **dict(result.details)},
        subject_revision=result.revision,
        producer=result.producer,
        properties={"requirement_id": result.requirement_id},
    )
    acceptance.record_evidence(scope, evidence, actor)
    return acceptance.assess(
        scope,
        CriterionAssessment(
            id=uuid4().hex,
            requirement_id=result.requirement_id,
            criterion_id=result.method,
            requirement_revision=revision,
            criterion_revision=criterion["revision"],
            outcome=result.outcome,
            rationale=result.rationale,
            evidence_ids=(evidence.id,),
            supersedes=previous,
        ),
        actor,
    )


def record_run(
    acceptance,
    scope: Scope,
    source_ref: str,
    revision: str,
    outcomes,
    actor: str,
) -> dict[str, list[str]]:
    """One test run: each outcome names a requirement, its tests and whether
    they passed. Requirements this scope does not know come back as unknown."""
    recorded, unknown = [], []
    for one in outcomes:
        tests = list(one["tests"])
        try:
            record(
                acceptance,
                scope,
                Result(
                    requirement_id=one["requirement_id"],
                    method=TEST,
                    outcome=one["outcome"],
                    title=f"{len(tests)} test{'s' if len(tests) > 1 else ''} in {source_ref}",
                    source_ref=source_ref,
                    rationale=one.get("message")
                    or f"{one['outcome'].capitalize()}: {', '.join(tests[:20])}",
                    revision=revision,
                    details={"tests": tests},
                    producer="ci",
                ),
                actor,
            )
            recorded.append(one["requirement_id"])
        except ValueError:
            unknown.append(one["requirement_id"])
    return {"recorded": recorded, "unknown": unknown}


def standing(acceptance, scope: Scope, requirement_id: str) -> dict[str, dict]:
    """The latest decision of each kind, with the evidence it rests on."""
    try:
        report = acceptance.report(scope, requirement_id)
    except (ValueError, LookupError):
        return {}
    out = {}
    for item in report["criteria"]:
        decision = item.get("assessment")
        if item["id"] not in STATEMENTS or not item["active"] or decision is None:
            continue
        out[item["id"]] = {
            "outcome": decision["outcome"],
            "state": item["state"],
            "rationale": decision["rationale"],
            "evidence": list(decision["evidence_ids"]),
            "recorded_at": decision.get("recorded_at", ""),
        }
    return out


def status(compiled: str, decisions: Mapping[str, Mapping]) -> str:
    """A requirement's status once real results are counted.

    A failed review or test outranks everything; a passing test is what makes a
    requirement met. A passing review shows the code was read, not that it was
    run, so it leaves the compiled status in place.
    """
    current = {
        method: one["outcome"]
        for method, one in decisions.items()
        if one.get("state") != "needs_review"
    }
    if "failed" in current.values():
        return "not_met"
    if current.get(TEST) == "passed":
        return "met"
    return compiled
