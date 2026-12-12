"""The assistant that works on one spec beside the person changing it.

It reads, runs scenarios, edits and asks through tools, the way a person
would through the page. Two things stay out of its reach. It never approves:
approval is a person's act on the page. And it never reviews its own edit:
`review_spec` hands the request and the before and after source to readers
in fresh calls that never see this conversation, so what the assistant came
to believe while editing cannot excuse what the revision actually says.
"""

from __future__ import annotations

import difflib
import json
from dataclasses import dataclass, field

from agents import Budget, Exchange, Lent, Tool, ToolSpec, respond, schema

from src.core.conversations import CoreModel, harness
from src.core.search import code_tool_definitions

from .compiler import compile_spec
from .drafting import draft, language_reference, open_blockers, review_change
from .projection import project
from .store import SpecNotFound

MAX_STEPS = 12
MAX_DIFF_LINES = 200

TOOLS = [
    {
        "name": "get_spec",
        "description": (
            "Read a spec: its source, state, requirements with their status, scenario results, open "
            "questions and open review findings. Omit id for the spec this conversation is about."
        ),
        "parameters": {"id": {"type": "string", "description": "Another spec's id"}},
        "required": [],
    },
    {
        "name": "list_specs",
        "description": "List every spec in this workspace with its state.",
        "parameters": {},
        "required": [],
    },
    {
        "name": "run_scenario",
        "description": (
            "Run one scenario of this spec and show it to the person in the flow player. Returns "
            "each step with its requirement ID, the outcome, and which expectations held."
        ),
        "parameters": {"scenario": {"type": "string"}},
        "required": ["scenario"],
    },
    {
        "name": "put_spec",
        "description": (
            "Save new Flowspec source for this spec. Pass the complete source, never a fragment. "
            "It is compiled, its scenarios run, and it becomes a draft revision the person can undo. "
            "It changes no requirement until a person approves it."
        ),
        "parameters": {
            "source": {"type": "string", "description": "The complete Flowspec source"},
            "reason": {
                "type": "string",
                "description": "One sentence the person will read: what changed and why",
            },
        },
        "required": ["source", "reason"],
    },
    {
        "name": "draft_spec",
        "description": (
            "Write this spec from a plain description when it has no source yet. Fresh readers "
            "check the draft against the description."
        ),
        "parameters": {"summary": {"type": "string"}},
        "required": ["summary"],
    },
    {
        "name": "review_spec",
        "description": (
            "Have fresh readers review the current revision against what the person asked for, "
            "before it is offered for approval. Pass the person's request in their own words. "
            "Call it once the change compiles and its scenarios pass, and at most once more after "
            "fixing what they found."
        ),
        "parameters": {"request": {"type": "string"}},
        "required": ["request"],
    },
    *code_tool_definitions(),
    {
        "name": "link_code",
        "description": (
            "Record that an approved requirement is carried out in a file, or checked by a test "
            "file. Link only after read_source shows it. A change to a linked file brings the "
            "requirement into that change's code review."
        ),
        "parameters": {
            "requirement": {"type": "string", "description": "A requirement ID"},
            "repository": {"type": "string", "description": "owner/name"},
            "path": {"type": "string"},
            "test": {"type": "boolean", "description": "True for a test file"},
        },
        "required": ["requirement", "repository", "path"],
    },
    {
        "name": "ask_question",
        "description": (
            "Ask the person to decide something only they can, with two to four short answers "
            "shown as buttons. Use it instead of guessing. Your turn ends when you ask."
        ),
        "parameters": {
            "question": {"type": "string"},
            "options": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["question", "options"],
    },
]


def _diff(before: str, after: str) -> str:
    lines = list(
        difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=1)
    )[2:]
    if len(lines) > MAX_DIFF_LINES:
        lines = lines[:MAX_DIFF_LINES] + [f"... {len(lines) - MAX_DIFF_LINES} more"]
    return "\n".join(lines)


def _meaning(ir: dict | None) -> dict[str, str]:
    """Each requirement approval would write, by what it says rather than where it sits."""
    if not ir or not ir["ok"]:
        return {}
    out = {}
    for item in project(ir, "preview"):
        spec = {
            key: value
            for key, value in item.properties.get("spec", {}).items()
            if key not in {"id", "revision", "line", "scenarios"}
        }
        out[item.id] = json.dumps([item.summary, spec], sort_keys=True, default=str)
    return out


def changes(before: dict | None, after: dict) -> dict:
    """Which requirement IDs approving `after` would add, change or retire."""
    old, new = _meaning(before), _meaning(after)
    return {
        "new": sorted(set(new) - set(old)),
        "changed": sorted(key for key in set(new) & set(old) if new[key] != old[key]),
        "retired": sorted(set(old) - set(new)),
    }


def _evidence(ir: dict) -> list[str]:
    return sorted(
        json.dumps({k: v for k, v in line.items() if k != "line"}, sort_keys=True)
        for line in ir["verify"]
    )


def _runs(ir: dict) -> list[dict]:
    return [
        {
            "scenario": run["scenario"],
            "passed": run["passed"],
            "outcome": run["outcome"],
        }
        for run in ir["runs"]
    ]


@dataclass
class SpecTools:
    """Every tool the assistant has, bound to one spec, one scope and one person."""

    specs: object
    scope: object
    spec_id: str
    actor: str
    model: object
    blocks: list[dict] = field(default_factory=list)
    code: object = None
    requirements: object = None

    def _current(self) -> dict | None:
        try:
            return self.specs.get(self.scope, self.spec_id)
        except SpecNotFound:
            return None

    def _step(self, label: str, ok: bool = True) -> None:
        self.blocks.append({"type": "step", "label": label, "ok": ok})

    def run(self, name: str, arguments: str) -> str:
        try:
            given = json.loads(arguments or "{}")
            if not isinstance(given, dict):
                raise ValueError("Arguments must be an object")
            handler = getattr(self, f"_{name}", None)
            if handler is None or name not in {tool["name"] for tool in TOOLS}:
                raise ValueError(f"There is no tool named {name}")
            return json.dumps(handler(**given), default=str)
        except (TypeError, ValueError, LookupError) as error:
            self._step(f"{name} failed: {error}", ok=False)
            return json.dumps({"error": str(error)})

    def _get_spec(self, id: str = "") -> dict:
        spec_id = id or self.spec_id
        spec = self.specs.get(self.scope, spec_id)
        ir = spec["compiled"]
        self._step(f"Read {spec['title']}")
        return {
            "id": spec_id,
            "state": spec["state"],
            "revision": spec["revision"],
            "approved_revision": spec["approved_revision"],
            "source": spec["source"],
            "diagnostics": ir["diagnostics"],
            "requirements": [
                {
                    **{key: item[key] for key in ("id", "type", "text", "status")},
                    "code": self._linked().get(item["id"], []),
                }
                for item in ir["requirements"]
            ],
            "repositories": sorted(self.code.scopes) if self.code else [],
            "scenarios": _runs(ir),
            "questions": ir["questions"],
            "open_findings": [
                finding
                for finding in spec["review"].get("findings", [])
                if not finding.get("resolution")
            ],
        }

    def _list_specs(self) -> dict:
        self._step("Listed the specs")
        return {
            "specs": [
                {key: item[key] for key in ("id", "title", "state")}
                for item in self.specs.list(self.scope)
            ]
        }

    def _run_scenario(self, scenario: str) -> dict:
        spec = self.specs.get(self.scope, self.spec_id)
        ir = spec["compiled"]
        run = next((item for item in ir["runs"] if item["scenario"] == scenario), None)
        if run is None:
            names = ", ".join(item["scenario"] for item in ir["runs"]) or "none"
            raise LookupError(f"No scenario {scenario}; this spec has {names}")
        steps = [
            {
                "step": item["step"],
                "requirement": f"FR-{run['flow']}.{item['step']}",
                "from": item["from"],
                "to": item["to"],
                "answer": item.get("answer"),
            }
            for item in run["trace"]
            if item["type"] == "step"
        ]
        self.blocks.append(
            {
                "type": "play",
                "spec": self.spec_id,
                "revision": spec["revision"],
                "scenario": scenario,
            }
        )
        self._step(f"Played {scenario}")
        return {
            "scenario": scenario,
            "passed": run["passed"],
            "outcome": run["outcome"],
            "steps": steps,
            "expectations": run["expectations"],
            "stopped": run["stop"],
        }

    def _put_spec(self, source: str, reason: str) -> dict:
        before = self._current()
        if before is not None and _evidence(compile_spec(source)) != _evidence(
            before["compiled"]
        ):
            raise ValueError(
                "verify lines record real test and review results; keep every one exactly as it is"
            )
        saved = self.specs.save(self.scope, self.spec_id, source, self.actor)
        ir = saved["compiled"]
        errors = sum(d["severity"] == "error" for d in ir["diagnostics"])
        runs = _runs(ir)
        self.blocks.append(
            {
                "type": "edit",
                "spec": self.spec_id,
                "reason": reason,
                "previous": before["revision"] if before else None,
                "revision": saved["revision"],
                "diff": _diff(before["source"] if before else "", saved["source"]),
                "ok": ir["ok"],
                "errors": errors,
                "warnings": len(ir["diagnostics"]) - errors,
                "passed": sum(run["passed"] for run in runs),
                "scenarios": len(runs),
            }
        )
        return {
            "revision": saved["revision"],
            "ok": ir["ok"],
            "diagnostics": ir["diagnostics"],
            "scenarios": runs,
        }

    def _draft_spec(self, summary: str) -> dict:
        before = self._current()
        if before is not None and before["source"].strip():
            raise ValueError("This spec already has source; change it with put_spec")
        result = draft(self.model, summary)
        saved = self.specs.save(
            self.scope,
            self.spec_id,
            result["source"],
            self.actor,
            review=result["review"],
        )
        ir = saved["compiled"]
        runs = _runs(ir)
        self.blocks.append(
            {
                "type": "edit",
                "spec": self.spec_id,
                "reason": "Drafted from the description",
                "previous": None,
                "revision": saved["revision"],
                "diff": _diff("", saved["source"]),
                "ok": ir["ok"],
                "errors": sum(d["severity"] == "error" for d in ir["diagnostics"]),
                "warnings": 0,
                "passed": sum(run["passed"] for run in runs),
                "scenarios": len(runs),
            }
        )
        self.blocks.append(
            {
                "type": "review",
                "spec": self.spec_id,
                "revision": saved["revision"],
                "findings": result["review"]["findings"],
            }
        )
        return {
            "revision": saved["revision"],
            "ok": ir["ok"],
            "scenarios": runs,
            "findings": result["review"]["findings"],
        }

    def _review_spec(self, request: str) -> dict:
        spec = self.specs.get(self.scope, self.spec_id)
        base = (
            self.specs.get(self.scope, self.spec_id, spec["approved_revision"])
            if spec["approved_revision"]
            else None
        )
        review = review_change(
            self.model, request, base["source"] if base else "", spec["source"]
        )
        self.specs.set_review(self.scope, self.spec_id, spec["revision"], review)
        blockers = open_blockers(review)
        self._step("Fresh readers reviewed the revision without this conversation")
        self.blocks.append(
            {
                "type": "proposal",
                "spec": self.spec_id,
                "revision": spec["revision"],
                "findings": review["findings"],
                "existing": review["existing"],
                "unread": review["unread"],
                "blockers": len(blockers),
                "changes": changes(
                    base["compiled"] if base else None, spec["compiled"]
                ),
            }
        )
        note = (
            "Tell the person what the readers found. Offer to fix each finding you agree with. "
            "If you disagree with one, say why; contesting it is the person's choice on the page."
        )
        if review["unread"]:
            note += (
                " These readers could not answer, so the review is incomplete; say so: "
                + ", ".join(review["unread"])
                + "."
            )
        if blockers:
            note += (
                f" Approval is refused while {len(blockers)} blocking finding"
                f"{'s are' if len(blockers) > 1 else ' is'} open: do not say it can be approved."
            )
        return {
            "findings": review["findings"],
            "blockers": len(blockers),
            "note": note,
        }

    def _linked(self) -> dict[str, list[str]]:
        if self.requirements is None:
            return {}
        out: dict[str, list[str]] = {}
        try:
            links = self.requirements.get_links(self.scope, frozenset())
        except (ValueError, LookupError):
            return {}
        for one in links:
            if one.target_type in ("code", "test"):
                out.setdefault(one.requirement_id, []).append(
                    f"{one.properties.get('repository', '')}:{one.target_id}"
                )
        return out

    def _code(self):
        if self.code is None:
            raise LookupError("No repository is connected to this workspace")
        return self.code

    def _search_code(self, repository: str, query: str, path_prefix: str = "") -> dict:
        found = self._code().search(repository, query, path_prefix)
        self._step(f"Searched {repository} for {query}")
        return found

    def _read_source(
        self, repository: str, path: str, start_line: int = 1, line_count: int = 120
    ) -> dict:
        read = self._code().read(repository, path, start_line, line_count)
        self._step(f"Read {repository}/{path}")
        return read

    def _traverse_code(
        self, repository: str, node_ids: list, direction: str = "both"
    ) -> dict:
        traced = self._code().trace(repository, node_ids, direction)
        self._step(f"Followed {', '.join(map(str, node_ids))} in {repository}")
        return traced

    def _link_code(
        self, requirement: str, repository: str, path: str, test: bool = False
    ) -> dict:
        from .code import link

        if self.requirements is None:
            raise LookupError("Requirements cannot be linked here")
        self._code().scope(repository)
        made = link(
            self.requirements,
            self.scope,
            requirement,
            repository,
            path,
            test,
            self.actor,
        )
        self._step(f"Linked {requirement} to {repository}/{path}")
        return {"linked": made.id}

    def _ask_question(self, question: str, options: list) -> dict:
        choices = [str(option).strip() for option in options if str(option).strip()]
        if not question.strip() or not 2 <= len(choices) <= 4:
            raise ValueError("Ask one question with two to four answers")
        self.blocks.append(
            {"type": "question", "question": question, "options": choices}
        )
        return {"asked": question}


NAMES = {one["name"] for one in TOOLS}


def where(spec_id: str, current: dict | None) -> str:
    if current:
        return (
            f"You are working on the spec '{spec_id}', currently {current['state']} at "
            f"revision {current['revision'][:12]}."
        )
    return (
        f"You are working on the spec '{spec_id}'. It has no source yet; draft it with "
        "draft_spec once you know what it should describe."
    )


def lend(tools: SpecTools) -> Lent:
    """The spec tools as the shared loop runs them; the blocks they show go with the answer."""
    return Lent(
        tools=[
            Tool(
                ToolSpec(
                    one["name"],
                    one["description"],
                    schema(one["parameters"], one["required"]),
                ),
                lambda given, name=one["name"]: tools.run(name, json.dumps(given)),
                ends_turn=one["name"] == "ask_question",
            )
            for one in TOOLS
        ],
        blocks=tools.blocks,
        observe=lambda call, result: (
            tools._step(f"{call.name} failed: {result.content}", ok=False)
            if result.is_error and call.name not in NAMES
            else None
        ),
    )


def converse(
    model,
    specs,
    conversations,
    owner: tuple[str, str],
    scope,
    spec_id: str,
    actor: str,
    message: str,
    attachments: list[dict] | None = None,
    *,
    code=None,
    requirements=None,
) -> Exchange:
    """One exchange in the spec's conversation, answered by the shared assistant."""
    provider = CoreModel(model, "spec-assistant")
    tools = SpecTools(
        specs, scope, spec_id, actor, model, code=code, requirements=requirements
    )
    thread = conversations.open(owner, ("spec", spec_id), actor)
    return respond(
        conversations,
        thread["id"],
        actor,
        message,
        provider=provider,
        harness=harness(
            "requirements",
            "spec",
            where(spec_id, tools._current()),
            {"flowspec": language_reference()},
        ),
        lent=lend(tools),
        name="requirements.spec",
        attachments=attachments,
        budget=Budget(max_steps=MAX_STEPS),
    )
