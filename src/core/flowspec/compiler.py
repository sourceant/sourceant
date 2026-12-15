from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from .expressions import EvaluationError, Evaluator, Node, walk
from .look import build_look, look_lines
from .parser import (
    Assignment,
    Branch,
    Diagnostic,
    Ending,
    Expr,
    Flow,
    Scenario,
    Spec,
    Step,
    parse,
    strip_comment,
)

IR_VERSION = 1
LANGUAGE_VERSION = "0.2"
MAX_INSTRUCTIONS = 300
MAX_SOURCE = 200_000
NUMBER_TYPES = {"number", "money"}
DEFAULTS = {"number": 0, "money": 0, "bool": False, "text": "", "uuid": "", "date": ""}
STATUSES = ("met", "not_met", "pending", "simulated", "uncovered")
VERIFY_TARGETS = ("requirement", "scenario", "invariant", "policy", "quality")


class Stop(Exception):
    def __init__(self, reason: str, code: str):
        super().__init__(reason)
        self.reason = reason
        self.code = code


def requirement_id(flow: str, step: str) -> str:
    return f"FR-{flow}.{step}"


class Checker:
    def __init__(self, spec: Spec, diagnostics: list[Diagnostic]):
        self.spec = spec
        self.diagnostics = diagnostics
        self.enum_values = {
            value
            for entity in spec.entities.values()
            for spec_field in entity.fields.values()
            for value in spec_field.values
        }
        self.used_rules: set[str] = set()
        self.used_actors: set[str] = set()

    def error(self, code, message, line):
        self.diagnostics.append(Diagnostic("error", code, message, line))

    def warn(self, code, message, line):
        self.diagnostics.append(Diagnostic("warning", code, message, line))

    def field(self, entity: str, name: str, line: int):
        spec_entity = self.spec.entities.get(entity)
        spec_field = spec_entity.fields.get(name) if spec_entity else None
        if spec_field is None:
            self.error("unknown-field", f"Unknown field '{entity}.{name}'", line)
        return spec_field

    def expression(self, expr: Expr | None, own_rule: str | None = None):
        if expr is None:
            return
        for node in walk(expr.node):
            if node.op == "path":
                self.field(*node.value, expr.line)
            elif node.op == "name":
                name = node.value
                rule = self.spec.rules.get(name)
                if rule is not None:
                    if name != own_rule:
                        self.used_rules.add(name)
                    if rule.when is None:
                        self.error(
                            "rule-without-when",
                            f"Rule '{name}' has no 'when' and cannot be evaluated",
                            expr.line,
                        )
                elif name not in self.enum_values:
                    self.error("unknown-name", f"Unknown name '{name}'", expr.line)

    def assignment(self, entity: str, name: str, op: str, expr: Expr):
        target = self.field(entity, name, expr.line)
        self.expression(expr)
        if target is None:
            return
        path = f"{entity}.{name}"
        if target.derived is not None:
            return self.error(
                "derived-assign", f"'{path}' is derived and cannot be set", expr.line
            )
        if op in {"+=", "-="} and target.type not in NUMBER_TYPES:
            return self.error(
                "not-a-number",
                f"'{op}' needs a number field; '{path}' is {target.type}",
                expr.line,
            )
        node = expr.node
        literal = node.op == "lit" and isinstance(node.value, str)
        enum_name = node.op == "name" and node.value not in self.spec.rules
        if target.type == "enum":
            value = node.value if (literal or enum_name) else None
            if value is not None and value not in target.values:
                self.error(
                    "enum-value", f"'{value}' is not a value of '{path}'", expr.line
                )
        elif target.type in NUMBER_TYPES and (literal or enum_name):
            self.error(
                "number-assign",
                f"'{path}' is a number and cannot take '{expr.text}'",
                expr.line,
            )

    def check(self):
        spec = self.spec
        for entity in spec.entities.values():
            for spec_field in entity.fields.values():
                self.expression(spec_field.start)
                self.expression(spec_field.derived)
                if spec_field.start is not None:
                    if (
                        any(
                            node.op in {"path", "name"}
                            for node in walk(spec_field.start.node)
                        )
                        and spec_field.type != "enum"
                    ):
                        self.error(
                            "syntax", "A start value must be a literal", spec_field.line
                        )
                    self.assignment(entity.id, spec_field.name, "=", spec_field.start)
        for rule in spec.rules.values():
            self.expression(rule.when, rule.id)
        for policy in spec.policies.values():
            if policy.actor not in spec.actors:
                self.error(
                    "unknown-actor", f"Unknown actor '{policy.actor}'", policy.line
                )
            self.expression(policy.when)
        for invariant in spec.invariants.values():
            self.expression(invariant.when)
        for flow in spec.flows.values():
            self.flow(flow)
        for endpoint in spec.endpoints:
            flow = spec.flows.get(endpoint.flow)
            if flow is None:
                self.error(
                    "unknown-flow", f"Unknown flow '{endpoint.flow}'", endpoint.line
                )
                continue
            mapped = {outcome for outcome, _ in endpoint.codes}
            for outcome, _ in endpoint.codes:
                if outcome not in flow.outcomes:
                    self.error(
                        "unknown-outcome",
                        f"Flow '{flow.id}' has no outcome '{outcome}'",
                        endpoint.line,
                    )
            for outcome in flow.outcomes:
                if outcome not in mapped:
                    self.warn(
                        "outcome-without-code",
                        f"Outcome '{outcome}' has no status code on {endpoint.method} {endpoint.path}",
                        endpoint.line,
                    )
        for fixture in spec.fixtures.values():
            for assignment in fixture.sets:
                self.assignment(
                    assignment.entity, assignment.field, "=", assignment.expr
                )
        covered = set()
        for scenario in spec.scenarios.values():
            flow = self.scenario(scenario)
            if flow:
                covered.add(flow.id)
        for flow in spec.flows.values():
            if flow.id not in covered:
                self.warn(
                    "flow-without-scenario",
                    f"Flow '{flow.id}' has no scenario",
                    flow.line,
                )
        self.verify()
        for actor in spec.actors.values():
            if actor.id not in self.used_actors:
                self.warn(
                    "unused-actor",
                    f"Actor '{actor.id}' takes part in no flow",
                    actor.line,
                )
        for rule in spec.rules.values():
            if rule.id not in self.used_rules:
                self.warn(
                    "unused-rule",
                    f"Rule '{rule.id}' is used by no step or branch",
                    rule.line,
                )

    def flow(self, flow: Flow):
        for step in flow.steps.values():
            for actor in (step.source, step.target):
                if actor not in self.spec.actors:
                    self.error("unknown-actor", f"Unknown actor '{actor}'", step.line)
                self.used_actors.add(actor)
            for rule in step.rules:
                if rule not in self.spec.rules:
                    self.error("unknown-rule", f"Unknown rule '{rule}'", step.line)
                self.used_rules.add(rule)
            for effect in step.effects:
                self.assignment(effect.entity, effect.field, effect.op, effect.expr)
        handled: dict[str, set[str]] = {}

        def visit(body):
            for item in body:
                if isinstance(item, Branch):
                    if item.type == "if":
                        self.expression(item.expr)
                    elif item.step:
                        handled.setdefault(item.step, set()).add(item.answer)
                    visit(item.body)
                elif (
                    isinstance(item, Ending)
                    and item.type == "goto"
                    and item.target not in flow.steps
                ):
                    self.error(
                        "unknown-step", f"Unknown step '{item.target}'", item.line
                    )

        visit(flow.body)
        for step in flow.steps.values():
            for answer in step.answers[1:]:
                if answer not in handled.get(step.name, set()):
                    self.warn(
                        "unhandled-answer",
                        f"Answer '{answer}' of '{step.name}' has no 'on' branch and continues the main path",
                        step.line,
                    )
        if not flow.body or not (
            isinstance(flow.body[-1], Ending) and flow.body[-1].type == "end"
        ):
            self.warn(
                "no-final-end",
                f"Flow '{flow.id}' does not finish with 'end'",
                flow.line,
            )

    def scenario(self, scenario: Scenario) -> Flow | None:
        spec = self.spec
        if scenario.flow is None:
            if len(spec.flows) != 1:
                self.error(
                    "missing-flow",
                    f"Scenario '{scenario.id}' must say 'for Flow'",
                    scenario.line,
                )
                return None
            flow = next(iter(spec.flows.values()))
        else:
            flow = spec.flows.get(scenario.flow)
            if flow is None:
                self.error(
                    "unknown-flow",
                    f"Unknown flow '{scenario.flow}'",
                    scenario.lines.get("for", scenario.line),
                )
                return None
        if scenario.using and scenario.using not in spec.fixtures:
            self.error(
                "unknown-fixture",
                f"Unknown fixture '{scenario.using}'",
                scenario.lines.get("using", scenario.line),
            )
        for assignment in scenario.given:
            self.assignment(assignment.entity, assignment.field, "=", assignment.expr)
        for step_name, answers in scenario.answers.items():
            line = scenario.answer_lines[step_name]
            step = flow.steps.get(step_name)
            if step is None:
                self.error("unknown-step", f"Unknown step '{step_name}'", line)
            elif not step.answers:
                self.error(
                    "answer-without-await",
                    f"Step '{step_name}' does not await an answer",
                    line,
                )
            else:
                for answer in answers:
                    if answer not in step.answers:
                        self.error(
                            "unknown-answer",
                            f"Step '{step_name}' cannot answer '{answer}'",
                            line,
                        )
        if scenario.outcome and scenario.outcome not in flow.outcomes:
            self.error(
                "unknown-outcome",
                f"Flow '{flow.id}' has no outcome '{scenario.outcome}'",
                scenario.lines.get("outcome", scenario.line),
            )
        line = scenario.lines.get("blocked", scenario.line)
        for name in scenario.blocked:
            if name not in self.spec.rules and name not in self.spec.policies:
                self.error("unknown-rule", f"No rule or policy is named '{name}'", line)
        if scenario.blocked and (scenario.outcome or scenario.expects):
            self.error(
                "syntax",
                "A scenario that expects a block cannot also expect an outcome or a state",
                line,
            )
        for expect in scenario.expects:
            self.expression(expect)
        return flow

    def targets(self) -> dict[str, str]:
        spec = self.spec
        out = {}
        for flow in spec.flows.values():
            for step in flow.steps.values():
                out[requirement_id(flow.id, step.name)] = "requirement"
                if step.within:
                    out[requirement_id(flow.id, step.name) + "-T"] = "requirement"
        out.update({key: "scenario" for key in spec.scenarios})
        out.update({key: "invariant" for key in spec.invariants})
        out.update({key: "policy" for key in spec.policies})
        out.update({key: "quality" for key in spec.qualities})
        return out

    def verify(self):
        targets = self.targets()
        for line in self.spec.verify:
            if line.target not in targets:
                self.error(
                    "unknown-target",
                    f"Unknown verify target '{line.target}'",
                    line.line,
                )


@dataclass
class Instruction:
    op: str
    step: str | None = None
    expr: Expr | None = None
    label: str | None = None
    answer: str | None = None
    target: Any = None
    line: int | None = None


def flatten(flow: Flow) -> tuple[list[Instruction], dict[str, int]]:
    program: list[Instruction] = []
    steps: dict[str, int] = {}

    def emit(body, continues):
        for item in body:
            if isinstance(item, Step):
                steps[item.name] = len(program)
                program.append(Instruction("step", step=item.name, line=item.line))
            elif isinstance(item, Branch):
                head = Instruction(
                    item.type,
                    step=item.step,
                    expr=item.expr,
                    label=item.label
                    or (
                        item.expr.text
                        if item.expr
                        else f"{item.step} answers {item.answer}"
                    ),
                    answer=item.answer,
                    line=item.line,
                )
                program.append(head)
                inner: list[Instruction] = []
                emit(item.body, inner)
                head.target = len(program)
                for jump in inner:
                    jump.target = len(program)
            elif item.type == "end":
                program.append(Instruction("end", target=item.target, line=item.line))
            elif item.type == "goto":
                program.append(Instruction("goto", step=item.target, line=item.line))
            else:
                jump = Instruction("continue", line=item.line)
                continues.append(jump)
                program.append(jump)

    top: list[Instruction] = []
    emit(flow.body, top)
    for jump in top:
        jump.target = len(program)
    return program, steps


class Run:
    def __init__(self, spec: Spec, flow: Flow, scenario: Scenario, program, step_index):
        self.spec = spec
        self.flow = flow
        self.scenario = scenario
        self.program = program
        self.step_index = step_index
        self.state: dict[str, dict[str, Any]] = {}
        self.trace: list[dict] = []
        self.answers: dict[str, str] = {}
        self.queues = {step: list(values) for step, values in scenario.answers.items()}
        self.outcome: str | None = None
        self.evaluated_rules: set[str] = set()

    def resolve(self, name):
        rule = self.spec.rules.get(name)
        if rule is not None:
            self.evaluated_rules.add(name)
            return "rule", rule.when.node
        return "enum", None

    def evaluate(self, node: Node):
        try:
            return Evaluator(self.state, self.resolve)(node)
        except (EvaluationError, KeyError, TypeError) as error:
            raise Stop(f"Cannot evaluate: {error}", "evaluation") from error

    def derive(self):
        derived = [
            (entity.id, spec_field)
            for entity in self.spec.entities.values()
            for spec_field in entity.fields.values()
            if spec_field.derived is not None
        ]
        for _ in range(max(1, len(derived))):
            for entity, spec_field in derived:
                self.state[entity][spec_field.name] = self.evaluate(
                    spec_field.derived.node
                )

    def set(self, entity: str, name: str, value, check_moves=True):
        spec_field = self.spec.entities[entity].fields[name]
        old = self.state[entity][name]
        if (
            check_moves
            and spec_field.moves
            and value != old
            and value not in spec_field.moves.get(old, [])
        ):
            raise Stop(
                f"{entity}.{name} cannot move from {old} to {value}", "state-machine"
            )
        self.state[entity][name] = value

    def invariants(self):
        for invariant in self.spec.invariants.values():
            if not self.evaluate(invariant.when.node):
                raise Stop(
                    f"Invariant '{invariant.id}' is broken: {invariant.text}",
                    "invariant",
                )

    def start(self):
        for entity in self.spec.entities.values():
            self.state[entity.id] = {}
            for spec_field in entity.fields.values():
                if spec_field.start is not None:
                    value = self.evaluate(spec_field.start.node)
                elif spec_field.type == "enum":
                    value = spec_field.values[0]
                else:
                    value = DEFAULTS.get(
                        spec_field.type, 0 if spec_field.derived else ""
                    )
                self.state[entity.id][spec_field.name] = value
        sets: list[Assignment] = []
        if self.scenario.using:
            sets.extend(self.spec.fixtures[self.scenario.using].sets)
        sets.extend(self.scenario.given)
        for assignment in sets:
            self.set(
                assignment.entity,
                assignment.field,
                self.evaluate(assignment.expr.node),
                check_moves=False,
            )
        self.derive()
        self.invariants()

    def step(self, step: Step):
        before = deepcopy(self.state)
        rules = []
        for name in step.rules:
            rule = self.spec.rules[name]
            value = None
            if rule.when is not None:
                self.evaluated_rules.add(name)
                value = self.evaluate(rule.when.node)
            rules.append({"id": name, "value": value})
        policies = [
            {"id": policy.id, "value": bool(self.evaluate(policy.when.node))}
            for policy in self.spec.policies.values()
            if policy.actor == step.source
        ]
        failed = [item["id"] for item in rules if item["value"] is False] + [
            item["id"] for item in policies if not item["value"]
        ]
        if failed:
            self.trace.append(
                {
                    "type": "blocked",
                    "step": step.name,
                    "rules": rules,
                    "policies": policies,
                }
            )
            names = ", ".join(failed)
            raise Stop(f"Step '{step.name}' is blocked by {names}", "blocked")
        for effect in step.effects:
            value = self.evaluate(effect.expr.node)
            if effect.op != "=":
                current = self.state[effect.entity][effect.field]
                value = current + value if effect.op == "+=" else current - value
            self.set(effect.entity, effect.field, value)
        self.derive()
        answer = None
        if step.answers:
            queue = self.queues.get(step.name)
            answer = queue.pop(0) if queue else step.answers[0]
            self.answers[step.name] = answer
        changes = [
            {"path": f"{entity}.{name}", "from": before[entity][name], "to": value}
            for entity, fields in self.state.items()
            for name, value in fields.items()
            if before[entity][name] != value
        ]
        event = {
            "type": "step",
            "step": step.name,
            "from": step.source,
            "to": step.target,
            "changes": changes,
            "rules": rules,
            "policies": policies,
            "answer": answer,
            "state": deepcopy(self.state),
        }
        self.trace.append(event)
        self.invariants()

    def execute(self) -> dict:
        stop = initial = None
        try:
            self.start()
            initial = deepcopy(self.state)
            pc = executed = 0
            while True:
                if pc >= len(self.program):
                    raise Stop(
                        "The run reached the end of the flow without 'end'", "no-end"
                    )
                if executed >= MAX_INSTRUCTIONS:
                    raise Stop(
                        f"The run executed {MAX_INSTRUCTIONS} instructions without reaching 'end'",
                        "limit",
                    )
                executed += 1
                instruction = self.program[pc]
                pc += 1
                if instruction.op == "step":
                    self.step(self.flow.steps[instruction.step])
                elif instruction.op == "if":
                    value = bool(self.evaluate(instruction.expr.node))
                    self.trace.append(
                        {
                            "type": "decision",
                            "label": instruction.label,
                            "expression": instruction.expr.text,
                            "value": value,
                            "line": instruction.line,
                        }
                    )
                    if not value:
                        pc = instruction.target
                elif instruction.op == "on":
                    if self.answers.get(instruction.step) == instruction.answer:
                        self.trace.append(
                            {
                                "type": "answer",
                                "step": instruction.step,
                                "answer": instruction.answer,
                                "label": instruction.label,
                                "line": instruction.line,
                            }
                        )
                    else:
                        pc = instruction.target
                elif instruction.op == "goto":
                    self.trace.append({"type": "goto", "step": instruction.step})
                    pc = self.step_index[instruction.step]
                elif instruction.op == "continue":
                    pc = instruction.target
                else:
                    self.outcome = instruction.target
                    self.trace.append({"type": "end", "outcome": instruction.target})
                    break
        except Stop as error:
            stop = {"code": error.code, "reason": error.reason}
            self.trace.append({"type": "stop", **stop})
        expectations = []
        if self.scenario.blocked:
            stopped = next(
                (event for event in reversed(self.trace) if event["type"] == "blocked"),
                None,
            )
            failed = (
                {
                    item["id"]
                    for item in stopped["rules"] + stopped["policies"]
                    if item["value"] is False
                }
                if stopped and stop and stop["code"] == "blocked"
                else set()
            )
            expectations.append(
                {
                    "expect": "blocked by " + ", ".join(self.scenario.blocked),
                    "held": bool(failed) and set(self.scenario.blocked) <= failed,
                    "actual": (
                        "blocked by " + ", ".join(sorted(failed))
                        if failed
                        else stop["reason"] if stop else f"ended {self.outcome}"
                    ),
                }
            )
        elif stop is None:
            if self.scenario.outcome:
                expectations.append(
                    {
                        "expect": self.scenario.outcome,
                        "held": self.outcome == self.scenario.outcome,
                        "actual": self.outcome,
                    }
                )
            for expect in self.scenario.expects:
                try:
                    held = bool(self.evaluate(expect.node))
                except Stop as error:
                    held = False
                    stop = {"code": error.code, "reason": error.reason}
                expectations.append({"expect": expect.text, "held": held})
        passed = (stop is None or bool(self.scenario.blocked)) and all(
            item["held"] for item in expectations
        )
        return {
            "scenario": self.scenario.id,
            "flow": self.flow.id,
            "passed": passed,
            "outcome": self.outcome,
            "stop": stop,
            "expectations": expectations,
            "start": initial,
            "trace": self.trace,
            "rules_evaluated": sorted(self.evaluated_rules),
        }


def _reason(run: dict) -> str:
    failed = [item for item in run["expectations"] if not item["held"]]
    if failed and failed[0]["expect"].startswith("blocked by "):
        return f"Expected {failed[0]['expect']}; got {failed[0]['actual']}"
    if run["stop"]:
        return run["stop"]["reason"]
    item = failed[0]
    if "actual" in item:
        return f"Expected outcome {item['expect']}, the run ended with {item['actual']}"
    return f"Expected {item['expect']}, which is false at the end of the run"


def _sentence(spec: Spec, step: Step, within=False) -> str:
    def lower(text):
        return (
            text[0].lower() + text[1:] if len(text) > 1 and text[1].islower() else text
        )

    actors = spec.actors
    source = actors[step.source]
    target = actors[step.target]
    if source.type == "person":
        core = f"the {target.name} shall let the {source.name} {step.action}"
    else:
        core = f"the {source.name} shall {step.action}"
    if within:
        core += f" within {step.within}"
    if step.conditions:
        text = "If " + " and ".join(lower(c) for c in step.conditions) + ", " + core
    else:
        text = core[0].upper() + core[1:]
    return text + "."


def _status(
    direct: list[tuple[str, str]],
    scenario_evidence: list[tuple[str, str]],
    simulated: bool,
) -> str:
    if direct:
        results = {result for _, result in direct}
        if "failed" in results:
            return "not_met"
        if "pending" in results:
            return "pending"
        if ("test", "passed") in direct:
            return "met"
    results = {result for _, result in scenario_evidence}
    if ("test", "passed") in scenario_evidence:
        return "met"
    if "failed" in results:
        return "not_met"
    if "pending" in results:
        return "pending"
    return "simulated" if simulated else "uncovered"


def _evidence(spec: Spec, target: str) -> list[tuple[str, str]]:
    return [(line.method, line.result) for line in spec.verify if line.target == target]


def _requirements(spec: Spec, runs: list[dict]) -> list[dict]:
    reached: dict[tuple[str, str], list[dict]] = {}
    for run in runs:
        for event in run["trace"]:
            if event["type"] == "step":
                bucket = reached.setdefault((run["flow"], event["step"]), [])
                if run not in bucket:
                    bucket.append(run)
    items = []
    for flow in spec.flows.values():
        for step in flow.steps.values():
            key = requirement_id(flow.id, step.name)
            scenario_runs = reached.get((flow.id, step.name), [])
            results = [
                result
                for run in scenario_runs
                for result in _evidence(spec, run["scenario"])
            ]
            base = {
                "flow": flow.id,
                "step": step.name,
                "conditions": step.conditions,
                "rules": step.rules,
                "scenarios": [run["scenario"] for run in scenario_runs],
                "line": step.line,
            }
            items.append(
                {
                    "id": key,
                    "type": "functional",
                    "text": _sentence(spec, step),
                    "status": _status(
                        _evidence(spec, key),
                        results,
                        any(run["passed"] for run in scenario_runs),
                    ),
                    **base,
                }
            )
            if step.within:
                items.append(
                    {
                        "id": key + "-T",
                        "type": "performance",
                        "text": _sentence(spec, step, within=True),
                        "status": _status(_evidence(spec, key + "-T"), [], False),
                        "within_ms": step.within_ms,
                        **base,
                    }
                )
    return items


def _expr(expr: Expr | None):
    return expr.text if expr else None


def _body(body) -> list[dict]:
    out = []
    for item in body:
        if isinstance(item, Step):
            out.append({"type": "step", "step": item.name})
        elif isinstance(item, Branch):
            out.append(
                {
                    "type": item.type,
                    "label": item.label,
                    "expression": _expr(item.expr),
                    "step": item.step,
                    "answer": item.answer,
                    "line": item.line,
                    "body": _body(item.body),
                }
            )
        else:
            out.append(
                {"type": item.type, "target": item.target, "text": item.text or None}
            )
    return out


def _model(spec: Spec) -> dict:
    return {
        "system": {
            "name": spec.system,
            "version": spec.version,
            "purpose": spec.purpose,
        },
        "actors": [
            {"id": a.id, "type": a.type, "name": a.name, "role": a.role}
            for a in spec.actors.values()
        ],
        "entities": [
            {
                "id": e.id,
                "description": e.description,
                "fields": [
                    {
                        "name": f.name,
                        "type": f.type,
                        "values": f.values,
                        "start": _expr(f.start),
                        "derived": _expr(f.derived),
                        "moves": f.moves,
                        "description": f.description,
                    }
                    for f in e.fields.values()
                ],
            }
            for e in spec.entities.values()
        ],
        "rules": [
            {"id": r.id, "text": r.text, "when": _expr(r.when)}
            for r in spec.rules.values()
        ],
        "policies": [
            {"id": p.id, "text": p.text, "actor": p.actor, "when": _expr(p.when)}
            for p in spec.policies.values()
        ],
        "invariants": [
            {"id": i.id, "text": i.text, "when": _expr(i.when)}
            for i in spec.invariants.values()
        ],
        "qualities": [
            {"id": q.id, "category": q.category, "text": q.text}
            for q in spec.qualities.values()
        ],
        "questions": [
            {"id": q.id, "text": q.text, "flow": q.flow, "after": q.after}
            for q in spec.questions.values()
        ],
        "endpoints": [
            {
                "method": e.method,
                "path": e.path,
                "flow": e.flow,
                "codes": [{"outcome": o, "status": c} for o, c in e.codes],
            }
            for e in spec.endpoints
        ],
        "flows": [
            {
                "id": f.id,
                "title": f.title,
                "trigger": f.trigger,
                "pre": f.pre,
                "post": f.post,
                "steps": [
                    {
                        "name": s.name,
                        "from": s.source,
                        "to": s.target,
                        "action": s.action,
                        "effects": [
                            {
                                "path": f"{e.entity}.{e.field}",
                                "op": e.op,
                                "expression": e.expr.text,
                            }
                            for e in s.effects
                        ],
                        "rules": s.rules,
                        "await": s.answers,
                        "within": s.within,
                        "within_ms": s.within_ms,
                        "conditions": s.conditions,
                        "line": s.line,
                    }
                    for s in f.steps.values()
                ],
                "outcomes": [
                    {"id": o.target, "text": o.text} for o in f.outcomes.values()
                ],
                "body": _body(f.body),
            }
            for f in spec.flows.values()
        ],
        "fixtures": [
            {
                "id": x.id,
                "sets": [
                    {"path": f"{a.entity}.{a.field}", "expression": a.expr.text}
                    for a in x.sets
                ],
            }
            for x in spec.fixtures.values()
        ],
        "scenarios": [
            {
                "id": s.id,
                "title": s.title,
                "flow": s.flow
                or (next(iter(spec.flows)) if len(spec.flows) == 1 else None),
                "using": s.using,
                "given": [
                    {"path": f"{a.entity}.{a.field}", "expression": a.expr.text}
                    for a in s.given
                ],
                "answers": s.answers,
                "outcome": s.outcome,
                "expects": [e.text for e in s.expects],
                "blocked": s.blocked,
            }
            for s in spec.scenarios.values()
        ],
        "verify": [
            {
                "target": v.target,
                "method": v.method,
                "evidence": v.evidence,
                "result": v.result,
            }
            for v in spec.verify
        ],
    }


def compile_spec(source: str) -> dict:
    """Compile Flowspec source into the versioned IR.

    Errors block every output except the diagnostics and the parsed model.
    """
    if not isinstance(source, str):
        raise TypeError("source must be text")
    revision = sha256(source.encode()).hexdigest()
    if len(source.encode()) > MAX_SOURCE:
        diagnostics = [
            Diagnostic(
                "error", "too-large", f"A spec must not exceed {MAX_SOURCE // 1000} KB"
            )
        ]
        return _ir(revision, Spec(), diagnostics, [], [], behaviour=revision)
    spec, diagnostics = parse(source)
    Checker(spec, diagnostics).check()
    runs: list[dict] = []
    requirements: list[dict] = []
    if not any(d.severity == "error" for d in diagnostics):
        programs = {flow.id: flatten(flow) for flow in spec.flows.values()}
        for scenario in spec.scenarios.values():
            flow = (
                spec.flows[scenario.flow]
                if scenario.flow
                else next(iter(spec.flows.values()))
            )
            run = Run(spec, flow, scenario, *programs[flow.id]).execute()
            runs.append(run)
            if not run["passed"]:
                diagnostics.append(
                    Diagnostic(
                        "error",
                        "scenario-failed",
                        f"Scenario '{scenario.id}' fails: {_reason(run)}",
                        scenario.line,
                    )
                )
        requirements = _requirements(spec, runs)
    look = build_look(spec, spec.look, runs, diagnostics)
    return _ir(
        revision,
        spec,
        diagnostics,
        runs,
        requirements,
        behaviour=behaviour_revision(source, spec),
        look=look,
    )


def behaviour_revision(source: str, spec: Spec) -> str:
    """The revision of what the spec does: look blocks, comments and blank
    lines left out, since none of them change behaviour."""
    skipped = look_lines(spec.look)
    kept = [
        line.rstrip()
        for number, line in enumerate(source.splitlines(), start=1)
        if number not in skipped and strip_comment(line).strip()
    ]
    return sha256("\n".join(kept).encode()).hexdigest()


def _ir(
    revision, spec, diagnostics, runs, requirements, *, behaviour, look=None
) -> dict:
    diagnostics = sorted(diagnostics, key=lambda d: (d.line or 0, d.severity, d.code))
    errors = sum(d.severity == "error" for d in diagnostics)
    summary = {status: 0 for status in STATUSES}
    for item in requirements:
        if item["type"] == "functional":
            summary[item["status"]] += 1
    return {
        "ir": IR_VERSION,
        "language": LANGUAGE_VERSION,
        "revision": revision,
        "behaviour": behaviour,
        "ok": errors == 0,
        "diagnostics": [d.as_dict() for d in diagnostics],
        **_model(spec),
        "requirements": requirements,
        "runs": runs,
        "summary": summary,
        "look": look,
    }
