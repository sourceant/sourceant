from __future__ import annotations

from src.core.requirements import Requirement, RequirementQuery
from src.core.scope import Scope

from .drafting import open_blockers
from .projection import owning_spec, plan, project, spec_ref
from .store import SpecStale, SQLSpecRepository


class SpecConflict(ValueError):
    def __init__(self, ids: list[str]):
        super().__init__(
            "These requirement IDs already belong to another spec or were written by hand: "
            + ", ".join(ids)
        )
        self.ids = ids


class SpecNotReady(ValueError):
    pass


def _all(requirements, query: dict, scope: Scope) -> list[Requirement]:
    out, offset = [], 0
    while True:
        result = requirements.search(
            RequirementQuery(scope=scope, limit=100, offset=offset, **query)
        )
        out.extend(result.items)
        if not result.has_more:
            return out
        offset += 100


def existing(
    requirements, scope: Scope, spec_id: str, ids: list[str]
) -> list[Requirement]:
    found = {
        item.id: item
        for item in _all(
            requirements, {"external_refs": frozenset({spec_ref(spec_id)})}, scope
        )
    }
    for start in range(0, len(ids), 100):
        chunk = frozenset(ids[start : start + 100])
        for item in _all(requirements, {"ids": chunk}, scope):
            found[item.id] = item
    return list(found.values())


def approve(
    specs: SQLSpecRepository,
    requirements,
    scope: Scope,
    spec_id: str,
    revision: str,
    actor: str,
) -> dict:
    """Approve one revision and write the requirements it stands for."""
    spec = specs.get(scope, spec_id, revision)
    if spec["current_revision"] != revision:
        raise SpecStale(revision)
    ir = spec["compiled"]
    if not ir["ok"]:
        errors = sum(d["severity"] == "error" for d in ir["diagnostics"])
        raise SpecNotReady(
            f"Revision {revision[:12]} has {errors} errors; fix them before approving"
        )
    blockers = open_blockers(spec["review"])
    if blockers:
        many = len(blockers) > 1
        raise SpecNotReady(
            f"{len(blockers)} blocking review finding{'s are' if many else ' is'} open; "
            f"fix or contest {'them' if many else 'it'} before approving"
        )
    projected = project(ir, spec_id)
    with specs.approving(scope, spec_id, revision, actor):
        writes, conflicts = plan(
            existing(requirements, scope, spec_id, [item.id for item in projected]),
            projected,
            spec_id,
        )
        if conflicts:
            raise SpecConflict(conflicts)
        for item in writes:
            requirements.put(scope, item)
    approved = specs.get(scope, spec_id)
    return {
        **{
            key: value
            for key, value in approved.items()
            if key not in {"source", "compiled", "review"}
        },
        "written": len(projected),
        "retired": len(writes) - len(projected),
    }


def guard_edit(requirements, scope: Scope, requirement_id: str) -> None:
    """Refuse a direct edit of a requirement a spec owns."""
    result = requirements.search(
        RequirementQuery(scope=scope, ids=frozenset({requirement_id}), limit=1)
    )
    owner = owning_spec(result.items[0]) if result.items else None
    if owner:
        raise PermissionError(
            f"Requirement {requirement_id} comes from spec '{owner}'; change the spec instead"
        )


RESOLUTIONS = ("contested", "fixed")


def resolve_finding(
    specs: SQLSpecRepository,
    scope: Scope,
    spec_id: str,
    revision: str,
    index: int,
    resolution: str,
    note: str,
    actor: str,
) -> dict:
    """Record what a person decided about one review finding.

    A contested finding stays on the revision as an accepted trade-off; it is
    never deleted, so the decision can be read back later.
    """
    if resolution not in RESOLUTIONS:
        raise ValueError(f"A finding is resolved as one of: {', '.join(RESOLUTIONS)}")
    spec = specs.get(scope, spec_id, revision)
    review = spec["review"]
    findings = review.get("findings", [])
    if not 0 <= index < len(findings):
        raise LookupError(f"Revision {revision[:12]} has no finding {index}")
    findings[index] = {
        **findings[index],
        "resolution": resolution,
        "note": note,
        "resolved_by": actor,
    }
    return specs.set_review(scope, spec_id, revision, {**review, "findings": findings})


def with_results(spec: dict, requirements, acceptance, scope: Scope) -> dict:
    """A spec with what reviews and test runs found, and where its requirements
    live in the code.

    The compiled status says what the spec itself can show; a recorded result
    from real code replaces it.
    """
    from src.core.flowspec.compiler import STATUSES
    from src.core.requirements.models import CODE, TEST
    from src.core.requirements.results import standing, status

    ir = spec.get("compiled") or {}
    items = ir.get("requirements") or []
    if not items:
        return spec
    ids = frozenset(item["id"] for item in items)
    links: dict[str, list[dict]] = {}
    try:
        for link in requirements.get_links(scope, ids):
            if link.target_type in (CODE, TEST):
                links.setdefault(link.requirement_id, []).append(
                    {
                        "type": link.target_type,
                        "path": link.target_id,
                        "repository": link.properties.get("repository", ""),
                        "source_ref": link.properties.get("source_ref", ""),
                    }
                )
    except (ValueError, LookupError):
        links = {}
    updated, summary = [], {name: 0 for name in STATUSES}
    for item in items:
        decisions = standing(acceptance, scope, item["id"]) if acceptance else {}
        one = {
            **item,
            "compiled_status": item["status"],
            "status": status(item["status"], decisions),
            "results": decisions,
            "code": links.get(item["id"], []),
        }
        updated.append(one)
        if one["type"] == "functional":
            summary[one["status"]] += 1
    return {
        **spec,
        "compiled": {**ir, "requirements": updated, "summary": summary},
    }


def overview(spec: dict) -> dict:
    """What a list of specs shows for one: where it stands and what it needs."""
    ir = spec.get("compiled") or {}
    functional = [
        item
        for item in ir.get("requirements") or []
        if item.get("type") == "functional"
    ]
    approved = bool(spec.get("approved_revision"))
    return {
        "id": spec["id"],
        "title": spec.get("title") or spec["id"],
        "state": spec.get("state"),
        "approved": approved,
        "changed": approved
        and spec.get("approved_revision") != spec.get("current_revision"),
        "updated_at": spec.get("updated_at"),
        "summary": ir.get("summary") or {},
        "requirements": len(functional),
        "questions": len(ir.get("questions") or []),
        "unlinked": (
            sum(1 for item in functional if not item.get("code")) if approved else 0
        ),
        "ok": ir.get("ok", True),
    }


def overviews(specs, requirements, acceptance, scope: Scope) -> list[dict]:
    out = []
    for listed in specs.list(scope):
        spec = specs.get(scope, listed["id"])
        out.append(overview(with_results(spec, requirements, acceptance, scope)))
    return out
