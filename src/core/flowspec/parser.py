from __future__ import annotations

import re
from dataclasses import dataclass, field

from .expressions import ExpressionError, Node, parse as parse_expression

ID = r"[A-Za-z_]\w*"
ACTOR_TYPES = ("person", "ui", "service", "external")
BASE_TYPES = ("number", "money", "text", "bool", "uuid", "date")
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
VERIFY_METHODS = ("test", "review", "demo", "monitor", "inspection")
VERIFY_RESULTS = ("passed", "failed", "pending")
DURATION = re.compile(r"^(\d+(?:\.\d+)?)(ms|s|m|h)$")
_DURATION_MS = {"ms": 1, "s": 1000, "m": 60_000, "h": 3_600_000}


@dataclass
class Diagnostic:
    severity: str
    code: str
    message: str
    line: int | None = None

    def as_dict(self) -> dict:
        return {
            "severity": self.severity,
            "code": self.code,
            "message": self.message,
            "line": self.line,
        }


@dataclass
class Line:
    number: int
    indent: int
    text: str
    children: list["Line"] = field(default_factory=list)


@dataclass
class Expr:
    text: str
    node: Node
    line: int


@dataclass
class Actor:
    id: str
    type: str
    name: str
    role: str
    line: int


@dataclass
class Field:
    name: str
    type: str
    values: list[str]
    start: Expr | None
    derived: Expr | None
    description: str
    line: int
    moves: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class Entity:
    id: str
    description: str
    fields: dict[str, Field]
    line: int


@dataclass
class Rule:
    id: str
    text: str
    when: Expr | None
    line: int


@dataclass
class Policy:
    id: str
    text: str
    actor: str
    when: Expr
    line: int


@dataclass
class Invariant:
    id: str
    text: str
    when: Expr
    line: int


@dataclass
class Quality:
    id: str
    category: str
    text: str
    line: int


@dataclass
class Question:
    id: str
    text: str
    line: int
    flow: str | None = None
    after: str | None = None


@dataclass
class Endpoint:
    method: str
    path: str
    flow: str
    codes: list[tuple[str, int]]
    line: int


@dataclass
class Effect:
    entity: str
    field: str
    op: str
    expr: Expr


@dataclass
class Step:
    name: str
    source: str
    target: str
    action: str
    effects: list[Effect]
    rules: list[str]
    answers: list[str]
    within: str | None
    within_ms: float | None
    conditions: list[str]
    line: int


@dataclass
class Branch:
    type: str  # "if" or "on"
    label: str | None
    expr: Expr | None
    answer: str | None
    body: list
    line: int
    step: str | None = None


@dataclass
class Ending:
    type: str  # "end", "goto", "continue"
    target: str | None
    text: str
    line: int


@dataclass
class Flow:
    id: str
    title: str
    trigger: str | None
    pre: list[str]
    post: list[str]
    body: list
    line: int
    steps: dict[str, Step] = field(default_factory=dict)
    outcomes: dict[str, Ending] = field(default_factory=dict)


@dataclass
class Assignment:
    entity: str
    field: str
    expr: Expr


@dataclass
class Fixture:
    id: str
    sets: list[Assignment]
    line: int


@dataclass
class Scenario:
    id: str
    title: str
    line: int
    flow: str | None = None
    using: str | None = None
    given: list[Assignment] = field(default_factory=list)
    answers: dict[str, list[str]] = field(default_factory=dict)
    answer_lines: dict[str, int] = field(default_factory=dict)
    lines: dict[str, int] = field(default_factory=dict)
    outcome: str | None = None
    blocked: list[str] = field(default_factory=list)
    expects: list[Expr] = field(default_factory=list)


@dataclass
class Verify:
    target: str
    method: str
    evidence: str
    result: str
    line: int


@dataclass
class Spec:
    system: str | None = None
    version: str | None = None
    purpose: str | None = None
    actors: dict[str, Actor] = field(default_factory=dict)
    entities: dict[str, Entity] = field(default_factory=dict)
    rules: dict[str, Rule] = field(default_factory=dict)
    policies: dict[str, Policy] = field(default_factory=dict)
    invariants: dict[str, Invariant] = field(default_factory=dict)
    qualities: dict[str, Quality] = field(default_factory=dict)
    questions: dict[str, Question] = field(default_factory=dict)
    endpoints: list[Endpoint] = field(default_factory=list)
    flows: dict[str, Flow] = field(default_factory=dict)
    fixtures: dict[str, Fixture] = field(default_factory=dict)
    scenarios: dict[str, Scenario] = field(default_factory=dict)
    verify: list[Verify] = field(default_factory=list)
    look: list[Line] = field(default_factory=list)


def strip_comment(text: str) -> str:
    quoted = False
    for index, char in enumerate(text):
        if char == '"':
            quoted = not quoted
        elif char == "#" and not quoted and (index == 0 or text[index - 1] in " \t"):
            return text[:index]
    return text


def read_lines(source: str, diagnostics: list[Diagnostic]) -> list[Line]:
    root = Line(0, -1, "")
    stack = [root]
    for number, raw in enumerate(source.splitlines(), start=1):
        text = strip_comment(raw).rstrip()
        if not text.strip():
            continue
        expanded = text.replace("\t", "  ")
        indent = len(expanded) - len(expanded.lstrip(" "))
        line = Line(number, indent, expanded.strip())
        while indent <= stack[-1].indent:
            stack.pop()
        parent = stack[-1]
        if parent.children and indent != parent.children[0].indent:
            diagnostics.append(
                Diagnostic(
                    "error",
                    "indentation",
                    "Lines in one block must share the same indentation",
                    number,
                )
            )
        parent.children.append(line)
        stack.append(line)
    return root.children


_STRING = re.compile(r'"([^"]*)"')


def _strings(text: str) -> list[str]:
    return _STRING.findall(text)


class SpecParser:
    def __init__(self, source: str):
        self.source = source
        self.diagnostics: list[Diagnostic] = []
        self.spec = Spec()

    def error(self, code: str, message: str, line: int | None):
        self.diagnostics.append(Diagnostic("error", code, message, line))

    def warn(self, code: str, message: str, line: int | None):
        self.diagnostics.append(Diagnostic("warning", code, message, line))

    def expr(self, text: str, line: int) -> Expr | None:
        try:
            return Expr(text.strip(), parse_expression(text), line)
        except ExpressionError as error:
            self.error("syntax", str(error), line)
            return None

    def unique(self, table: dict, key: str, what: str, line: int) -> bool:
        if key in table:
            self.error(f"duplicate-{what}", f"Duplicate {what} '{key}'", line)
            return False
        return True

    def parse(self) -> Spec:
        for line in read_lines(self.source, self.diagnostics):
            keyword = line.text.split(maxsplit=1)[0]
            handler = getattr(self, f"top_{keyword}", None)
            if handler is None:
                self.error("syntax", f"Cannot read '{line.text}'", line.number)
                continue
            if line.children and keyword not in {
                "entity",
                "flow",
                "fixture",
                "scenario",
                "look",
            }:
                self.error(
                    "indentation",
                    f"'{keyword}' takes no indented lines",
                    line.children[0].number,
                )
            handler(line)
        return self.spec

    def top_look(self, line: Line):
        """Kept as lines; the look is checked once behaviour has compiled."""
        if line.text != "look":
            return self.error(
                "syntax",
                "Write look on a line of its own, then indent its lines",
                line.number,
            )
        self.spec.look.append(line)

    def _single(self, line: Line, attribute: str):
        if getattr(self.spec, attribute) is not None:
            self.error("syntax", f"'{attribute}' may appear only once", line.number)

    def top_system(self, line: Line):
        self._single(line, "system")
        values = _strings(line.text)
        if len(values) != 1:
            return self.error("syntax", 'Write system "Name"', line.number)
        self.spec.system = values[0]

    def top_version(self, line: Line):
        self._single(line, "version")
        parts = line.text.split()
        if len(parts) != 2:
            return self.error(
                "syntax", "Write version followed by one word", line.number
            )
        self.spec.version = parts[1]

    def top_purpose(self, line: Line):
        self._single(line, "purpose")
        values = _strings(line.text)
        if len(values) != 1:
            return self.error("syntax", 'Write purpose "text"', line.number)
        self.spec.purpose = values[0]

    def top_actor(self, line: Line):
        match = re.fullmatch(
            rf'actor\s+({ID})\s+(\w+)\s+"([^"]*)"(?:\s+"([^"]*)")?', line.text
        )
        if not match:
            return self.error(
                "syntax", 'Write actor Id type "Display name" "Role"', line.number
            )
        actor_id, actor_type, name, role = match.groups()
        if actor_type not in ACTOR_TYPES:
            return self.error(
                "unknown-type",
                f"Unknown actor type '{actor_type}'; use {', '.join(ACTOR_TYPES)}",
                line.number,
            )
        if self.unique(self.spec.actors, actor_id, "actor", line.number):
            self.spec.actors[actor_id] = Actor(
                actor_id, actor_type, name, role or "", line.number
            )

    def top_entity(self, line: Line):
        match = re.fullmatch(rf'entity\s+({ID})(?:\s+"([^"]*)")?', line.text)
        if not match:
            return self.error("syntax", 'Write entity Id "description"', line.number)
        entity = Entity(match.group(1), match.group(2) or "", {}, line.number)
        moves = []
        for child in line.children:
            if child.children:
                self.error(
                    "indentation",
                    "Fields take no indented lines",
                    child.children[0].number,
                )
            move = re.fullmatch(rf"({ID})\s+moves\s+({ID})\s*->\s*(.+)", child.text)
            if move:
                moves.append((move, child.number))
                continue
            self.field(entity, child)
        for move, number in moves:
            name, start, targets = move.groups()
            spec_field = entity.fields.get(name)
            if spec_field is None:
                self.error(
                    "unknown-field", f"Unknown field '{entity.id}.{name}'", number
                )
                continue
            if not spec_field.values:
                self.error(
                    "moves-not-enum", f"'{entity.id}.{name}' is not an enum", number
                )
                continue
            ends = [target.strip() for target in targets.split("|")]
            for value in [start, *ends]:
                if value not in spec_field.values:
                    self.error(
                        "unknown-move-value",
                        f"'{value}' is not a value of '{entity.id}.{name}'",
                        number,
                    )
            spec_field.moves.setdefault(start, []).extend(ends)
        if self.unique(self.spec.entities, entity.id, "entity", line.number):
            self.spec.entities[entity.id] = entity

    def field(self, entity: Entity, line: Line):
        match = re.fullmatch(rf"({ID})\s*:\s*(.+)", line.text)
        if not match:
            return self.error("syntax", f"Cannot read field '{line.text}'", line.number)
        name, rest = match.groups()
        derived = start = None
        description = ""
        if ":=" in rest:
            type_text, value = rest.split(":=", 1)
            value, description = self._described(value)
            derived = self.expr(value, line.number)
        elif "=" in rest:
            type_text, value = rest.split("=", 1)
            value, description = self._described(value)
            start = self.expr(value, line.number)
        else:
            type_text, description = self._described(rest)
        type_text = type_text.strip()
        values: list[str] = []
        if "|" in type_text:
            values = [value.strip() for value in type_text.split("|")]
            if not all(re.fullmatch(ID, value) for value in values):
                return self.error(
                    "unknown-type", f"Unknown type '{type_text}'", line.number
                )
            field_type = "enum"
        elif type_text in BASE_TYPES:
            field_type = type_text
        elif re.fullmatch(ID, type_text):
            values, field_type = [type_text], "enum"
        else:
            return self.error(
                "unknown-type", f"Unknown type '{type_text}'", line.number
            )
        if name in entity.fields:
            return self.error(
                "duplicate-field", f"Duplicate field '{entity.id}.{name}'", line.number
            )
        entity.fields[name] = Field(
            name, field_type, values, start, derived, description, line.number
        )

    @staticmethod
    def _described(text: str) -> tuple[str, str]:
        text = text.strip()
        match = re.fullmatch(r'(.*\S)\s+"([^"]*)"', text)
        if match and match.group(1).strip():
            return match.group(1), match.group(2)
        return text, ""

    def top_rule(self, line: Line):
        match = re.fullmatch(
            rf'rule\s+({ID})\s+"([^"]*)"(?:\s+when\s+(.+))?', line.text
        )
        if not match:
            return self.error(
                "syntax", 'Write rule Id "text" [when expression]', line.number
            )
        rule_id, text, when = match.groups()
        condition = self.expr(when, line.number) if when else None
        if self.unique(self.spec.rules, rule_id, "rule", line.number):
            self.spec.rules[rule_id] = Rule(rule_id, text, condition, line.number)

    def top_policy(self, line: Line):
        match = re.fullmatch(
            rf'policy\s+({ID})\s+"([^"]*)"\s+for\s+({ID})\s+when\s+(.+)', line.text
        )
        if not match:
            return self.error(
                "syntax",
                'Write policy Id "text" for Actor when expression',
                line.number,
            )
        policy_id, text, actor, when = match.groups()
        condition = self.expr(when, line.number)
        if condition and self.unique(
            self.spec.policies, policy_id, "policy", line.number
        ):
            self.spec.policies[policy_id] = Policy(
                policy_id, text, actor, condition, line.number
            )

    def top_invariant(self, line: Line):
        match = re.fullmatch(
            rf'invariant\s+({ID})\s+"([^"]*)"\s+when\s+(.+)', line.text
        )
        if not match:
            return self.error(
                "syntax", 'Write invariant Id "text" when expression', line.number
            )
        invariant_id, text, when = match.groups()
        condition = self.expr(when, line.number)
        if condition and self.unique(
            self.spec.invariants, invariant_id, "invariant", line.number
        ):
            self.spec.invariants[invariant_id] = Invariant(
                invariant_id, text, condition, line.number
            )

    def top_quality(self, line: Line):
        match = re.fullmatch(rf'quality\s+({ID})\s+({ID})\s+"([^"]*)"', line.text)
        if not match:
            return self.error("syntax", 'Write quality Id category "text"', line.number)
        quality_id, category, text = match.groups()
        if self.unique(self.spec.qualities, quality_id, "quality", line.number):
            self.spec.qualities[quality_id] = Quality(
                quality_id, category, text, line.number
            )

    def question(self, line: Line, flow: str | None = None, after: str | None = None):
        match = re.fullmatch(rf'question\s+({ID})\s+"([^"]*)"', line.text)
        if not match:
            return self.error("syntax", 'Write question Id "text"', line.number)
        question_id, text = match.groups()
        if self.unique(self.spec.questions, question_id, "question", line.number):
            self.spec.questions[question_id] = Question(
                question_id, text, line.number, flow, after
            )

    def top_question(self, line: Line):
        self.question(line)

    def top_endpoint(self, line: Line):
        head, *pairs = [part.strip() for part in line.text.split("|")]
        match = re.fullmatch(rf"endpoint\s+(\w+)\s+(\S+)\s+starts\s+({ID})", head)
        if not match or match.group(1) not in METHODS:
            return self.error(
                "syntax",
                "Write endpoint METHOD /path starts Flow | Outcome code ...",
                line.number,
            )
        codes = []
        for pair in pairs:
            code = re.fullmatch(rf"({ID})\s+(\d{{3}})", pair)
            if not code:
                return self.error(
                    "syntax", f"Cannot read '{pair}'; write Outcome code", line.number
                )
            codes.append((code.group(1), int(code.group(2))))
        self.spec.endpoints.append(
            Endpoint(match.group(1), match.group(2), match.group(3), codes, line.number)
        )

    def top_flow(self, line: Line):
        match = re.fullmatch(rf'flow\s+({ID})\s+"([^"]*)"', line.text)
        if not match:
            return self.error("syntax", 'Write flow Id "title"', line.number)
        flow = Flow(match.group(1), match.group(2), None, [], [], [], line.number)
        children = list(line.children)
        while children and children[0].text.split()[0] in {"trigger", "pre", "post"}:
            header = children.pop(0)
            values = _strings(header.text)
            keyword = header.text.split()[0]
            if len(values) != 1:
                self.error("syntax", f'Write {keyword} "text"', header.number)
            elif keyword == "trigger":
                flow.trigger = values[0]
            elif keyword == "pre":
                flow.pre.append(values[0])
            else:
                flow.post.append(values[0])
        self._last_step = None
        flow.body = self.block(flow, children, [], top=True)
        if self.unique(self.spec.flows, flow.id, "flow", line.number):
            self.spec.flows[flow.id] = flow

    def block(
        self, flow: Flow, lines: list[Line], conditions: list[str], top=False
    ) -> list:
        body: list = []
        finished_at = None
        for line in lines:
            keyword = line.text.split()[0].rstrip(":")
            if finished_at is not None:
                self.warn("unreachable", "This line can never run", line.number)
                finished_at = None
            if line.children and keyword not in {"if", "on"}:
                self.error(
                    "indentation",
                    "Only if and on take indented lines",
                    line.children[0].number,
                )
            if keyword in {"trigger", "pre", "post"}:
                self.error(
                    "header-in-branch" if not top else "syntax",
                    f"'{keyword}' belongs at the top of the flow, before any step",
                    line.number,
                )
                continue
            step = re.fullmatch(
                rf"({ID})\s*:\s*({ID})\s*->\s*({ID})\s*:\s*([^|]*)(.*)", line.text
            )
            if step and keyword not in {"if", "on", "end", "goto", "question"}:
                parsed = self.step(step, conditions, line.number)
                if parsed:
                    if parsed.name in flow.steps:
                        self.error(
                            "duplicate-step",
                            f"Duplicate step '{parsed.name}'",
                            line.number,
                        )
                    flow.steps[parsed.name] = parsed
                    body.append(parsed)
                    self._last_step = parsed.name
                continue
            if keyword == "if":
                match = re.fullmatch(r'if\s+(.+?)(?:\s+"([^"]*)")?', line.text)
                condition = self.expr(match.group(1), line.number) if match else None
                if not condition:
                    continue
                label = match.group(2)
                branch = Branch("if", label, condition, None, [], line.number)
                if not line.children:
                    self.error("empty-branch", "This branch has no lines", line.number)
                branch.body = self.block(
                    flow, line.children, conditions + [label or condition.text]
                )
                body.append(branch)
                continue
            if keyword == "on":
                match = re.fullmatch(rf'on\s+({ID})(?:\s+"([^"]*)")?', line.text)
                if not match:
                    self.error("syntax", 'Write on answer "label"', line.number)
                    continue
                answer, label = match.groups()
                previous = body[-1] if body else None
                owner = (
                    previous.name
                    if isinstance(previous, Step)
                    else (
                        previous.step
                        if isinstance(previous, Branch) and previous.type == "on"
                        else None
                    )
                )
                branch = Branch("on", label, None, answer, [], line.number, owner)
                if owner is None or not flow.steps[owner].answers:
                    self.error(
                        "on-without-await",
                        "'on' must follow a step that awaits an answer",
                        line.number,
                    )
                elif answer not in flow.steps[owner].answers:
                    self.error(
                        "unknown-answer",
                        f"Step '{owner}' cannot answer '{answer}'",
                        line.number,
                    )
                if not line.children:
                    self.error("empty-branch", "This branch has no lines", line.number)
                text = label or f"{owner} answers {answer}"
                branch.body = self.block(flow, line.children, conditions + [text])
                body.append(branch)
                continue
            if keyword == "question":
                self.question(line, flow.id, self._last_step)
                continue
            if keyword in {"end", "goto", "continue"}:
                ending = self.ending(keyword, line)
                if ending:
                    if ending.type == "end":
                        if ending.target in flow.outcomes:
                            self.error(
                                "duplicate-outcome",
                                f"Duplicate outcome '{ending.target}'",
                                line.number,
                            )
                        flow.outcomes[ending.target] = ending
                    body.append(ending)
                    if ending.type in {"end", "goto"}:
                        finished_at = line.number
                continue
            self.error("syntax", f"Cannot read '{line.text}'", line.number)
        return body

    def ending(self, keyword: str, line: Line) -> Ending | None:
        if keyword == "end":
            match = re.fullmatch(rf'end\s+({ID})\s+"([^"]*)"', line.text)
            if not match:
                return self.error("syntax", 'Write end Outcome "text"', line.number)
            return Ending("end", match.group(1), match.group(2), line.number)
        if keyword == "goto":
            match = re.fullmatch(rf"goto\s+({ID})", line.text)
            if not match:
                return self.error("syntax", "Write goto step", line.number)
            return Ending("goto", match.group(1), "", line.number)
        if line.text != "continue":
            return self.error("syntax", "Write continue on its own", line.number)
        return Ending("continue", None, "", line.number)

    def step(self, match, conditions: list[str], number: int) -> Step | None:
        name, source, target, action, notes = match.groups()
        step = Step(
            name,
            source,
            target,
            action.strip(),
            [],
            [],
            [],
            None,
            None,
            list(conditions),
            number,
        )
        if not step.action:
            return self.error("syntax", "A step needs an action", number)
        for note in [part.strip() for part in notes.split("|")[1:]]:
            words = note.split(maxsplit=1)
            head = words[0] if words else ""
            if head in {"rule", "await"} and len(words) == 2:
                names = [value.strip() for value in words[1].split(",")]
                if not all(re.fullmatch(ID, value) for value in names):
                    self.error("syntax", f"Cannot read '{note}'", number)
                    continue
                (step.rules if head == "rule" else step.answers).extend(names)
                continue
            if head == "within" and len(words) == 2:
                duration = DURATION.fullmatch(words[1].strip())
                if not duration:
                    self.error(
                        "bad-duration", f"Cannot read duration '{words[1]}'", number
                    )
                    continue
                step.within = words[1].strip()
                step.within_ms = (
                    float(duration.group(1)) * _DURATION_MS[duration.group(2)]
                )
                continue
            effect = re.fullmatch(rf"({ID})\.({ID})\s*(\+=|-=|=)\s*(.+)", note)
            if effect:
                expression = self.expr(effect.group(4), number)
                if expression:
                    step.effects.append(
                        Effect(
                            effect.group(1),
                            effect.group(2),
                            effect.group(3),
                            expression,
                        )
                    )
                continue
            self.error("syntax", f"Cannot read note '{note}'", number)
        return step

    def assignment(self, line: Line) -> Assignment | None:
        match = re.fullmatch(rf"({ID})\.({ID})\s*=\s*(.+)", line.text)
        if not match:
            return self.error("syntax", "Write Entity.field = expression", line.number)
        expression = self.expr(match.group(3), line.number)
        return (
            Assignment(match.group(1), match.group(2), expression)
            if expression
            else None
        )

    def top_fixture(self, line: Line):
        match = re.fullmatch(rf"fixture\s+({ID})", line.text)
        if not match:
            return self.error("syntax", "Write fixture Id", line.number)
        sets = [value for child in line.children if (value := self.assignment(child))]
        if self.unique(self.spec.fixtures, match.group(1), "fixture", line.number):
            self.spec.fixtures[match.group(1)] = Fixture(
                match.group(1), sets, line.number
            )

    def top_scenario(self, line: Line):
        match = re.fullmatch(rf'scenario\s+({ID})\s+"([^"]*)"', line.text)
        if not match:
            return self.error("syntax", 'Write scenario Id "title"', line.number)
        scenario = Scenario(match.group(1), match.group(2), line.number)
        for child in line.children:
            words = child.text.split(maxsplit=1)
            head, rest = words[0], (words[1] if len(words) > 1 else "")
            if head in {"for", "using"} and re.fullmatch(ID, rest):
                setattr(scenario, "flow" if head == "for" else "using", rest)
                scenario.lines[head] = child.number
            elif head == "given":
                assignment = self.assignment(Line(child.number, 0, rest))
                if assignment:
                    scenario.given.append(assignment)
            elif head == "answer":
                answer = re.fullmatch(rf"({ID})\s*=\s*(.+)", rest)
                values = (
                    [value.strip() for value in answer.group(2).split(",")]
                    if answer
                    else []
                )
                if not answer or not all(re.fullmatch(ID, value) for value in values):
                    self.error("syntax", "Write answer step = a, b, c", child.number)
                    continue
                scenario.answers[answer.group(1)] = values
                scenario.answer_lines[answer.group(1)] = child.number
            elif head == "expect" and rest:
                by = re.fullmatch(rf"blocked\s+by\s+({ID}(?:\s*,\s*{ID})*)", rest)
                if by:
                    scenario.blocked = [one.strip() for one in by.group(1).split(",")]
                    scenario.lines["blocked"] = child.number
                elif re.fullmatch(ID, rest) and rest not in {"true", "false"}:
                    scenario.outcome = rest
                    scenario.lines["outcome"] = child.number
                else:
                    expression = self.expr(rest, child.number)
                    if expression:
                        scenario.expects.append(expression)
            else:
                self.error("syntax", f"Cannot read '{child.text}'", child.number)
        if self.unique(self.spec.scenarios, scenario.id, "scenario", line.number):
            self.spec.scenarios[scenario.id] = scenario

    def top_verify(self, line: Line):
        match = re.fullmatch(r'verify\s+(\S+)\s+(\w+)\s+"([^"]*)"\s+(\w+)', line.text)
        if (
            not match
            or match.group(2) not in VERIFY_METHODS
            or match.group(4) not in VERIFY_RESULTS
        ):
            return self.error(
                "syntax",
                'Write verify Target method "evidence" result; method is '
                + ", ".join(VERIFY_METHODS)
                + "; result is "
                + ", ".join(VERIFY_RESULTS),
                line.number,
            )
        self.spec.verify.append(Verify(*match.groups(), line.number))


def parse(source: str) -> tuple[Spec, list[Diagnostic]]:
    parser = SpecParser(source)
    return parser.parse(), parser.diagnostics
