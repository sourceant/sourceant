from __future__ import annotations

from src.core.requirements import Requirement

REF_PREFIX = "flowspec:"
RETIRED = "retired"


def spec_ref(spec_id: str) -> str:
    return REF_PREFIX + spec_id


def owning_spec(requirement: Requirement) -> str | None:
    ref = requirement.external_ref or ""
    return ref[len(REF_PREFIX) :] if ref.startswith(REF_PREFIX) else None


def _flow(ir: dict, flow_id: str) -> dict:
    return next(flow for flow in ir["flows"] if flow["id"] == flow_id)


def _gherkin(ir: dict, requirement: dict) -> str | None:
    flow = _flow(ir, requirement["flow"])
    scenarios = [s for s in ir["scenarios"] if s["id"] in requirement["scenarios"]]
    if not scenarios:
        return None
    fixtures = {fixture["id"]: fixture for fixture in ir["fixtures"]}
    lines = [f"Feature: {requirement['id']}", f"  {requirement['text']}", ""]
    for scenario in scenarios:
        given = [*flow["pre"]]
        if scenario["using"]:
            given += [
                f"{s['path']} = {s['expression']}"
                for s in fixtures[scenario["using"]]["sets"]
            ]
        given += [f"{s['path']} = {s['expression']}" for s in scenario["given"]]
        given += [
            f"{step} answers {', '.join(values)}"
            for step, values in scenario["answers"].items()
        ]
        then = (
            [f"the outcome is {scenario['outcome']}"] if scenario["outcome"] else []
        ) + scenario["expects"]
        lines += [f"  @id:{scenario['id']}", f"  Scenario: {scenario['title']}"]
        lines += [
            f"    {'Given' if index == 0 else 'And'} {text}"
            for index, text in enumerate(given or ["the starting data"])
        ]
        lines.append(f"    When {flow['trigger'] or flow['title']}")
        lines += [
            f"    {'Then' if index == 0 else 'And'} {text}"
            for index, text in enumerate(then or ["the run ends"])
        ]
        lines.append("")
    return "\n".join(lines)


def _direct(ir: dict, target: str) -> list[str]:
    return [line["result"] for line in ir["verify"] if line["target"] == target]


def _evidence_status(results: list[str], otherwise: str) -> str:
    if "failed" in results:
        return "not_met"
    if "pending" in results:
        return "pending"
    return "met" if results else otherwise


def _evaluated_rules(ir: dict) -> set[str]:
    return {name for run in ir["runs"] for name in run["rules_evaluated"]}


def project(ir: dict, spec_id: str) -> list[Requirement]:
    """The requirement records a compiled spec stands for.

    Step requirements carry the compiler's status. Rules, policies, invariants
    and quality requirements are recorded too, so a review can cite them; their
    status comes from evidence aimed at them, or from the scenario runs.
    """
    if not ir["ok"]:
        raise ValueError("Only a spec that compiles without errors can be projected")
    ref = spec_ref(spec_id)
    base = {"id": spec_id, "revision": ir["revision"]}
    all_passed = bool(ir["runs"]) and all(run["passed"] for run in ir["runs"])
    simulated = "simulated" if all_passed else "uncovered"
    out: list[Requirement] = []
    for item in ir["requirements"]:
        properties = {
            "spec": {
                **base,
                "flow": item["flow"],
                "step": item["step"],
                "conditions": item["conditions"],
                "rules": item["rules"],
                "scenarios": item["scenarios"],
                "line": item["line"],
            },
            "verification": "test",
        }
        source = _gherkin(ir, item) if item["type"] == "functional" else None
        if source:
            properties["behavior"] = {"source": source}
        out.append(
            Requirement(
                item["id"], item["type"], item["status"], item["text"], ref, properties
            )
        )
    evaluated = _evaluated_rules(ir)
    for rule in ir["rules"]:
        status = "simulated" if rule["id"] in evaluated and all_passed else "uncovered"
        out.append(
            Requirement(
                rule["id"],
                "rule",
                status,
                rule["text"],
                ref,
                {"spec": {**base, "when": rule["when"]}},
            )
        )
    for policy in ir["policies"]:
        out.append(
            Requirement(
                policy["id"],
                "policy",
                _evidence_status(_direct(ir, policy["id"]), simulated),
                policy["text"],
                ref,
                {"spec": {**base, "actor": policy["actor"], "when": policy["when"]}},
            )
        )
    for invariant in ir["invariants"]:
        out.append(
            Requirement(
                invariant["id"],
                "invariant",
                _evidence_status(_direct(ir, invariant["id"]), simulated),
                invariant["text"],
                ref,
                {"spec": {**base, "when": invariant["when"]}},
            )
        )
    for quality in ir["qualities"]:
        out.append(
            Requirement(
                quality["id"],
                "quality",
                _evidence_status(_direct(ir, quality["id"]), "uncovered"),
                quality["text"],
                ref,
                {"spec": {**base, "category": quality["category"]}},
            )
        )
    return out


def plan(
    existing: list[Requirement], projected: list[Requirement], spec_id: str
) -> tuple[list[Requirement], list[str]]:
    """What approving a spec writes, and which IDs it may not take.

    Requirements the spec owned before but no longer declares are kept and
    marked retired, so their evidence and links survive. An ID already owned by
    another spec or written by hand is a conflict, never overwritten.
    """
    ref = spec_ref(spec_id)
    by_id = {item.id: item for item in existing}
    conflicts = sorted(
        item.id
        for item in projected
        if item.id in by_id and by_id[item.id].external_ref != ref
    )
    keep = {item.id for item in projected}
    retired = [
        Requirement(
            item.id,
            item.type,
            RETIRED,
            item.summary,
            item.external_ref,
            item.properties,
            item.priority,
        )
        for item in existing
        if item.external_ref == ref and item.id not in keep and item.status != RETIRED
    ]
    return [*projected, *retired], conflicts
