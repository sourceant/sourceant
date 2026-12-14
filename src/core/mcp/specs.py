from __future__ import annotations

import os
from contextvars import ContextVar
from typing import Any
from urllib.parse import quote

from src.core.mcp.capabilities import READ, WRITE_REQUIREMENTS, scoped
from src.core.scope import Scope


def _pages() -> str:
    """Where a person reads specs: the machine's own browser view when this
    runs on one, the dashboard otherwise."""
    local = os.getenv("SOURCEANT_UI_URL", "").rstrip("/")
    if local:
        return f"{local}/requirements"
    dashboard = os.getenv("DASHBOARD_URL") or "https://app.sourceant.ai"
    return f"{dashboard.rstrip('/')}/dashboard/specs"


# The dashboard opens whichever workspace the browser last chose, so a hosted
# link names the workspace the tool call was answered for.
_linked_workspace: ContextVar[str] = ContextVar("linked_workspace", default="")


def _in_workspace(link: str, query: str = "") -> str:
    workspace = _linked_workspace.get()
    parts = [query] if query else []
    if workspace and not os.getenv("SOURCEANT_UI_URL"):
        parts.append(f"workspace={quote(workspace)}")
    return f"{link}?{'&'.join(parts)}" if parts else link


def spec_link(spec_id: str, query: str = "", view: str = "") -> str:
    link = _in_workspace(f"{_pages()}/{spec_id}", query)
    return f"{link}#{view}" if view else link


def pinned(revision: str = "", query: str = "") -> str:
    parts = [query] if query else []
    if revision:
        parts.append(f"revision={quote(revision)}")
    return "&".join(parts)


def document_link(spec_id: str, revision: str = "") -> str:
    return spec_link(spec_id, pinned(revision), view="document")


def requirements_link() -> str:
    return _in_workspace(_pages())


def no_model() -> str:
    local = os.getenv("SOURCEANT_UI_URL", "").rstrip("/")
    if local:
        return f"No model is chosen on this machine. Choose one in {local}/settings"
    return "No model is configured for this workspace. Choose one in Settings → Model"


def _brief(spec: dict, revision: str = "") -> dict[str, Any]:
    ir = spec["compiled"]
    return {
        "id": spec["id"],
        "title": spec["title"],
        "state": spec["state"],
        "revision": spec["revision"],
        "approved_revision": spec["approved_revision"],
        "review_state": spec["review_state"],
        "ok": ir["ok"],
        "diagnostics": ir["diagnostics"],
        "summary": ir["summary"],
        "counts": {
            "requirements": sum(
                item["type"] == "functional" for item in ir["requirements"]
            ),
            "scenarios": len(ir["scenarios"]),
            "endpoints": len(ir["endpoints"]),
            "questions": len(ir["questions"]),
        },
        "questions": ir["questions"],
        "scenarios": [
            {
                "id": run["scenario"],
                "flow": run["flow"],
                "outcome": run.get("outcome"),
                "passed": run["passed"],
                **({"stopped": run["stop"]["reason"]} if run.get("stop") else {}),
            }
            for run in ir.get("runs", [])
        ],
        "twins": [
            {"scenarios": twin["scenarios"], "same": twin["same"]}
            for twin in (ir.get("look") or {}).get("twins", [])
        ],
        "link": spec_link(spec["id"], pinned(revision)),
        "document": document_link(spec["id"], revision),
        "next": _next(spec, ir),
    }


def _next(spec: dict, ir: dict) -> str:
    from src.core.flowspec.drafting import open_blockers

    if not ir["ok"]:
        return "Fix the diagnostics and save it again. A spec with errors cannot be approved."
    looks = sum(d["code"].startswith("look-") for d in ir["diagnostics"])
    styled = (
        f" The look has {looks} warning{'s' if looks > 1 else ''}; fix them so it plays as written."
        if looks
        else ""
    )
    if spec["approved_revision"] != spec["revision"]:
        blockers = len(open_blockers(spec["review"]))
        if blockers:
            many = blockers > 1
            return (
                f"{blockers} blocking review finding{'s are' if many else ' is'} open. "
                "Approval is refused until each is fixed or the person contests it."
                + styled
            )
        if spec["review_state"] == "unreviewed":
            return (
                "This revision is not reviewed. Run review_spec with the person's request, "
                "then open the link to read and approve it." + styled
            )
        if spec["review_state"] == "incomplete":
            return (
                "The review is incomplete: some readers could not answer. Run review_spec "
                "again or tell the person, then open the link to read and approve it."
                + styled
            )
        return "Open the link to read and approve it." + styled
    return "Approved. Reviews and CI now check code against it." + styled


def _said(text: str) -> str:
    return " ".join(str(text).replace(";", ",").replace("#", "").split())


def _walk(ir: dict, run: dict) -> dict[str, Any]:
    """One scenario as a person reads it: who asks whom for what, in order,
    the questions decided along the way, and the same as a Mermaid diagram."""
    from src.core.flowspec.compiler import requirement_id

    names = {actor["id"]: actor["name"] for actor in ir["actors"]}
    flow = next((one for one in ir["flows"] if one["id"] == run["flow"]), {})
    actions = {step["name"]: step["action"] for step in flow.get("steps", [])}
    steps, lines, seen = [], ["sequenceDiagram"], []
    for event in run["trace"]:
        if event["type"] == "step":
            for actor in (event["from"], event["to"]):
                if actor not in seen:
                    seen.append(actor)
                    lines.insert(
                        len(seen),
                        f"  participant {actor} as {_said(names.get(actor, actor))}",
                    )
            action = actions.get(event["step"]) or event["step"]
            answer = f" -> {event['answer']}" if event.get("answer") else ""
            steps.append(
                {
                    "requirement": requirement_id(run["flow"], event["step"]),
                    "from": names.get(event["from"], event["from"]),
                    "to": names.get(event["to"], event["to"]),
                    "action": action,
                    "answer": event.get("answer"),
                    "changes": [
                        f"{one['path']}: {one['from']} -> {one['to']}"
                        for one in event.get("changes", [])
                    ],
                }
            )
            lines.append(f"  {event['from']}->>{event['to']}: {_said(action + answer)}")
        elif event["type"] == "decision" and seen:
            verdict = "yes" if event["value"] else "no"
            steps.append({"decision": event["label"], "value": event["value"]})
            lines.append(f"  Note over {seen[0]}: {_said(event['label'])}? {verdict}")
    return {"steps": steps, "mermaid": "\n".join(lines)}


def _checked(ir: dict) -> dict[str, Any]:
    return {
        "ok": ir["ok"],
        "diagnostics": ir["diagnostics"],
        "summary": ir["summary"],
        "questions": ir["questions"],
        "requirements": sum(
            item["type"] == "functional" for item in ir["requirements"]
        ),
        "scenarios": [
            {
                "scenario": run["scenario"],
                "flow": run["flow"],
                "passed": run["passed"],
                "outcome": run["outcome"],
            }
            for run in ir["runs"]
        ],
    }


def _changed(before: dict | None, after: dict) -> dict[str, Any]:
    """What a person would be agreeing to, against what they agreed to last."""
    now = {item["id"]: item["text"] for item in after["requirements"]}
    then = {
        item["id"]: item["text"]
        for item in (before or {"requirements": []})["requirements"]
    }
    scenarios_now = {one["id"] for one in after["scenarios"]}
    scenarios_then = {one["id"] for one in (before or {"scenarios": []})["scenarios"]}
    return {
        "added": [{"id": key, "text": now[key]} for key in now if key not in then],
        "removed": [{"id": key, "text": then[key]} for key in then if key not in now],
        "reworded": [
            {"id": key, "was": then[key], "now": now[key]}
            for key in now
            if key in then and then[key] != now[key]
        ],
        "scenarios_added": sorted(scenarios_now - scenarios_then),
        "scenarios_removed": sorted(scenarios_then - scenarios_now),
        "open_questions": after["questions"],
    }


def add_spec_tools(
    server, specs, resolve_scope, model_for, acceptance=None, requirements=None
) -> None:
    """Spec tools for MCP clients. Approval is left to a person in the browser."""
    if specs is None:
        return

    def workspace(scope: dict[str, str]) -> Scope:
        """A spec belongs to the workspace, whichever repository asked."""
        resolved = resolve_scope(Scope.from_mapping(scope))
        _linked_workspace.set(resolved.get("workspace") or "")
        if resolved.get("workspace"):
            return Scope.from_mapping({"workspace": resolved.get("workspace")})
        return resolved

    def actor() -> str:
        from mcp.server.auth.middleware.auth_context import get_access_token

        token = get_access_token()
        return str(token.subject or token.client_id) if token else "local"

    from src.core.flowspec.drafting import MAX_REPAIRS

    approvable = (
        "The person can approve it only when it compiles and every blocking review finding "
        "is fixed or contested; nothing becomes a requirement until then."
    )

    @server.tool(
        name="draft_spec",
        description=(
            "Turn a plain description of what a system should do into a Flowspec spec: actors, "
            "flows of steps, rules, scenarios and open questions. The spec is compiled and, when "
            f"it has errors, the model gets up to {MAX_REPAIRS} repair attempts; diagnostics "
            "still left come back in the answer. Its scenarios run and fresh reviewers look for "
            f"gaps. It is saved as a draft for a person to approve in SourceAnt. {approvable} "
            "Pass what you know "
            "about the codebase in context. Writing the spec yourself with put_spec keeps what you "
            "know of the code and the conversation; use this when you cannot."
        ),
        structured_output=True,
    )
    @scoped(WRITE_REQUIREMENTS)
    def draft_spec(
        scope: dict[str, str], id: str, summary: str, context: str = ""
    ) -> dict[str, Any]:
        from src.core.flowspec.drafting import draft

        resolved = workspace(scope)
        model = model_for(resolved)
        if model is None:
            raise ValueError(no_model())
        result = draft(model, summary, context)
        saved = specs.save(
            resolved, id, result["source"], actor(), review=result["review"]
        )
        return {
            **_brief(saved),
            "findings": result["review"]["findings"],
            "source": result["source"],
        }

    @server.tool(
        name="put_spec",
        description=(
            "Save Flowspec source you wrote for a spec; read get_spec_language first. It is "
            "compiled and its scenarios run, and the answer carries any diagnostics, the open "
            "questions and the link where the person reads, plays and approves it. Save again "
            "to fix diagnostics; every save is kept as a revision. Saving does not review it: "
            "review_state stays unreviewed until you run review_spec. " + approvable
        ),
        structured_output=True,
    )
    @scoped(WRITE_REQUIREMENTS)
    def put_spec(scope: dict[str, str], id: str, source: str) -> dict[str, Any]:
        saved = specs.save(workspace(scope), id, source, actor())
        return _brief(saved)

    @server.tool(
        name="get_spec_language",
        description=(
            "The Flowspec language: how to write actors, entities, flows of steps, rules, "
            "scenarios and open questions, with examples. Read it before writing a spec for put_spec."
        ),
        structured_output=True,
    )
    @scoped(READ)
    def get_spec_language() -> dict[str, Any]:
        from src.core.flowspec.drafting import SPEC_VERSION, language_reference

        return {"version": SPEC_VERSION, "language": language_reference()}

    @server.tool(
        name="find_icons",
        description=(
            "Search the icon libraries a spec's look can use: solar (duotone and line), lucide, "
            "tabler, and logos (company and product logos in colour). Pass a word or two, such as "
            "'credit card' or 'postgres', and optionally one library. Answers names to write as "
            "library:name, best first."
        ),
        structured_output=True,
    )
    @scoped(READ)
    def find_icons(query: str, library: str = "", limit: int = 30) -> dict[str, Any]:
        from src.core.flowspec import icon_catalogue

        names = icon_catalogue.search(query, library or None, max(1, min(limit, 100)))
        return {
            "icons": names,
            "libraries": icon_catalogue.libraries(),
            "next": (
                "Write one as library:name in the look."
                if names
                else "Nothing matched. Names describe the picture, not the business: try what it looks like (utensils, not restaurant)."
            ),
        }

    @server.tool(
        name="get_spec",
        description=(
            "Read a spec: its source, compile diagnostics, requirement statuses, open questions "
            "and review findings. findings is null when no reviewer has read this revision "
            "(review_state unreviewed) and an empty list when reviewers found nothing."
        ),
        structured_output=True,
    )
    @scoped(READ)
    def get_spec(scope: dict[str, str], id: str, revision: str = "") -> dict[str, Any]:
        resolved = workspace(scope)
        spec = specs.get(resolved, id, revision or None)
        if requirements is not None:
            from src.core.flowspec.service import with_results

            spec = with_results(spec, requirements, acceptance, resolved)
        return {
            **_brief(spec, revision),
            "source": spec["source"],
            "requirements": [
                {
                    key: item[key]
                    for key in ("id", "type", "text", "status", "scenarios", "code")
                    if key in item
                }
                for item in spec["compiled"]["requirements"]
            ],
            "findings": (
                None
                if spec["review_state"] == "unreviewed"
                else spec["review"].get("findings", [])
            ),
        }

    @server.tool(
        name="get_spec_document",
        description=(
            "The requirements document for a spec, as Markdown, from its approved revision when "
            "there is one. Pass a revision, such as the one put_spec or edit_spec returned, to read "
            "a draft the person has not approved yet."
        ),
        structured_output=True,
    )
    @scoped(READ)
    def get_spec_document(
        scope: dict[str, str], id: str, revision: str = ""
    ) -> dict[str, Any]:
        from src.core.flowspec.document import render

        resolved = workspace(scope)
        spec = specs.get(resolved, id)
        chosen = revision or spec["approved_revision"] or spec["current_revision"]
        current = specs.get(resolved, id, chosen)
        return {
            "revision": chosen,
            "approved": chosen == spec["approved_revision"],
            "markdown": render(current["compiled"]),
            "link": document_link(id, chosen),
        }

    def tools_for(resolved, model=None):
        from src.core.flowspec.assistant import SpecTools

        return lambda spec_id: SpecTools(specs, resolved, spec_id, actor(), model)

    @server.tool(
        name="run_scenario",
        description=(
            "Run one scenario of a spec: each step with its requirement ID, the outcome, and which "
            "expectations held."
        ),
        structured_output=True,
    )
    @scoped(READ)
    def run_scenario(scope: dict[str, str], id: str, scenario: str) -> dict[str, Any]:
        resolved = workspace(scope)
        return tools_for(resolved)(id)._run_scenario(scenario)

    @server.tool(
        name="review_spec",
        description=(
            "Have fresh reviewers judge a spec's current revision against the request that caused "
            "it, comparing it with the approved revision. They never see your conversation. "
            "Findings rank as blocker, major or nit; a person must fix or contest every blocker "
            "before approving in SourceAnt. Pass the request in the person's own words."
        ),
        structured_output=True,
    )
    @scoped(WRITE_REQUIREMENTS)
    def review_spec(scope: dict[str, str], id: str, request: str) -> dict[str, Any]:
        resolved = workspace(scope)
        model = model_for(resolved)
        if model is None:
            raise ValueError(no_model())
        result = tools_for(resolved, model)(id)._review_spec(request)
        return {
            "findings": result["findings"],
            "blockers": result["blockers"],
            "link": spec_link(id),
            "document": document_link(id),
        }

    @server.tool(
        name="list_specs",
        description=(
            "The specs in this workspace: whether each is approved, how many of its "
            "requirements are met, failing or unlinked, its open questions, and a link."
        ),
        structured_output=True,
    )
    @scoped(READ)
    def list_specs(scope: dict[str, str]) -> dict[str, Any]:
        from src.core.flowspec.service import overviews

        listed = overviews(specs, requirements, acceptance, workspace(scope))
        return {
            "specs": [{**one, "link": spec_link(one["id"])} for one in listed],
            "link": requirements_link(),
        }

    @server.tool(
        name="record_test_results",
        description=(
            "Record one test run against requirements: for each requirement ID, whether "
            "the tests naming it passed or failed. A failure marks the requirement not "
            "met; a pass marks it met. IDs this workspace does not know come back unknown."
        ),
        structured_output=True,
    )
    @scoped(WRITE_REQUIREMENTS)
    def record_test_results(
        scope: dict[str, str],
        source_ref: str,
        results: list[dict[str, Any]],
        revision: str = "",
    ) -> dict[str, Any]:
        from src.core.requirements.results import record_run

        if acceptance is None:
            raise ValueError("Results cannot be kept here")
        if not source_ref or not results or len(results) > 500:
            raise ValueError("Name the run and give between 1 and 500 results")
        for one in results:
            if (
                not isinstance(one.get("requirement_id"), str)
                or one.get("outcome") not in ("passed", "failed")
                or not isinstance(one.get("tests"), list)
                or not one["tests"]
            ):
                raise ValueError(
                    "Each result needs requirement_id, outcome passed or failed, "
                    "and the tests that ran"
                )
        return {
            **record_run(
                acceptance, workspace(scope), source_ref, revision, results, actor()
            ),
            "link": requirements_link(),
        }

    @server.tool(
        name="check_spec",
        description=(
            "Compile Flowspec source and run its scenarios without saving anything. Use it to "
            "try a change before putting it to the person."
        ),
        structured_output=True,
    )
    @scoped(READ)
    def check_spec(source: str) -> dict[str, Any]:
        from src.core.flowspec.compiler import compile_spec

        return _checked(compile_spec(source))

    @server.tool(
        name="edit_spec",
        description=(
            "Change part of a spec's current source: each edit replaces old, which must appear "
            "exactly once, with new. All edits apply or none do. The result is saved as a draft "
            "for the person to approve. " + approvable
        ),
        structured_output=True,
    )
    @scoped(WRITE_REQUIREMENTS)
    def edit_spec(
        scope: dict[str, str], id: str, edits: list[dict[str, str]]
    ) -> dict[str, Any]:
        resolved = workspace(scope)
        source = specs.get(resolved, id)["source"]
        for number, edit in enumerate(edits, 1):
            old, new = edit.get("old", ""), edit.get("new", "")
            found = source.count(old) if old else 0
            if found != 1:
                raise ValueError(
                    f"Edit {number}: old appears {found} times in the source; "
                    "it must appear exactly once"
                )
            source = source.replace(old, new)
        return _brief(specs.save(resolved, id, source, actor()))

    @server.tool(
        name="show_flow",
        description=(
            "Show the person what one scenario does, step by step: who asks whom for what, "
            "the requirement each step makes, the state it changes, and a Mermaid sequence "
            "diagram. Leave scenario empty to list the scenarios. The link opens the scenario "
            "in SourceAnt, at the revision you passed when you pass one."
        ),
        structured_output=True,
    )
    @scoped(READ)
    def show_flow(
        scope: dict[str, str], id: str, scenario: str = "", revision: str = ""
    ) -> dict[str, Any]:

        ir = specs.get(workspace(scope), id, revision or None)["compiled"]
        if not scenario:
            return {**_checked(ir), "link": spec_link(id, pinned(revision), "flow")}
        run = next((one for one in ir["runs"] if one["scenario"] == scenario), None)
        if run is None:
            known = ", ".join(one["scenario"] for one in ir["runs"]) or "none"
            raise ValueError(
                f"No scenario called {scenario}. The scenarios are: {known}"
            )
        return {
            "scenario": scenario,
            "flow": run["flow"],
            "passed": run["passed"],
            "outcome": run["outcome"],
            "expectations": run["expectations"],
            **_walk(ir, run),
            "link": spec_link(
                id, pinned(revision, f"scenario={quote(scenario)}"), "flow"
            ),
        }

    @server.tool(
        name="compare_spec",
        description=(
            "What approving the current draft would change, against the revision the person "
            "last approved: requirements added, removed or reworded, scenarios added or "
            "removed, and the questions still open. Give this to the person before asking them "
            "to approve."
        ),
        structured_output=True,
    )
    @scoped(READ)
    def compare_spec(scope: dict[str, str], id: str) -> dict[str, Any]:
        resolved = workspace(scope)
        spec = specs.get(resolved, id)
        approved = spec["approved_revision"]
        before = specs.get(resolved, id, approved)["compiled"] if approved else None
        return {
            "revision": spec["revision"],
            "approved_revision": approved,
            **_changed(before, spec["compiled"]),
            "link": spec_link(id),
        }

    @server.tool(
        name="resolve_finding",
        description=(
            "Record what the person decided about one review_spec finding: fixed, or contested "
            "as an accepted trade-off with their reason in note. Only record a decision the "
            "person made; a blocker must be resolved before they can approve."
        ),
        structured_output=True,
    )
    @scoped(WRITE_REQUIREMENTS)
    def resolve_finding(
        scope: dict[str, str],
        id: str,
        index: int,
        resolution: str,
        note: str = "",
        revision: str = "",
    ) -> dict[str, Any]:
        from src.core.flowspec.service import resolve_finding as record

        resolved = workspace(scope)
        chosen = revision or specs.get(resolved, id)["revision"]
        saved = record(specs, resolved, id, chosen, index, resolution, note, actor())
        return {
            "findings": saved["review"].get("findings", []),
            "link": spec_link(id),
        }
