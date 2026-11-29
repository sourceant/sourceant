from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Callable

KEYWORDS = {"and", "or", "not", "true", "false"}
COMPARISONS = {"==", "!=", "<", "<=", ">", ">="}

_TOKEN = re.compile(
    r"""\s*(?:
    (?P<number>\d+(?:\.\d+)?)
  | (?P<string>"[^"]*")
  | (?P<path>[A-Za-z_]\w*\.[A-Za-z_]\w*)
  | (?P<name>[A-Za-z_]\w*)
  | (?P<op>==|!=|<=|>=|<|>|\+|-|\*|/|\(|\))
)""",
    re.VERBOSE,
)


class ExpressionError(ValueError):
    pass


class EvaluationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Node:
    op: str
    args: tuple = ()
    value: Any = None


def tokenize(text: str) -> list[tuple[str, str]]:
    tokens, position = [], 0
    text = text.rstrip()
    while position < len(text):
        match = _TOKEN.match(text, position)
        if not match or match.end() == position:
            raise ExpressionError(f"Cannot read '{text[position:].strip()}'")
        position = match.end()
        group = match.lastgroup
        tokens.append((group, match.group(group)))
    return tokens


class _Parser:
    def __init__(self, text: str):
        self.text = text
        self.tokens = tokenize(text)
        self.index = 0

    def peek(self):
        return (
            self.tokens[self.index] if self.index < len(self.tokens) else (None, None)
        )

    def take(self):
        token = self.peek()
        self.index += 1
        return token

    def accept(self, value: str) -> bool:
        token_type, text = self.peek()
        if text == value and token_type in {"op", "name"}:
            self.index += 1
            return True
        return False

    def parse(self) -> Node:
        if not self.tokens:
            raise ExpressionError("Expected an expression")
        node = self.orx()
        if self.index != len(self.tokens):
            raise ExpressionError(f"Unexpected '{self.peek()[1]}' in '{self.text}'")
        return node

    def orx(self):
        node = self.andx()
        while self.accept("or"):
            node = Node("or", (node, self.andx()))
        return node

    def andx(self):
        node = self.notx()
        while self.accept("and"):
            node = Node("and", (node, self.notx()))
        return node

    def notx(self):
        if self.accept("not"):
            return Node("not", (self.notx(),))
        return self.cmp()

    def cmp(self):
        node = self.sum()
        _, text = self.peek()
        if text in COMPARISONS:
            self.take()
            node = Node("cmp", (node, self.sum()), text)
            if self.peek()[1] in COMPARISONS:
                raise ExpressionError("Comparisons cannot be chained")
        return node

    def sum(self):
        node = self.prod()
        while self.peek()[1] in {"+", "-"}:
            op = self.take()[1]
            node = Node("bin", (node, self.prod()), op)
        return node

    def prod(self):
        node = self.unary()
        while self.peek()[1] in {"*", "/"}:
            op = self.take()[1]
            node = Node("bin", (node, self.unary()), op)
        return node

    def unary(self):
        if self.accept("-"):
            return Node("neg", (self.unary(),))
        return self.atom()

    def atom(self):
        token_type, text = self.take()
        if token_type == "number":
            return Node("lit", value=float(text) if "." in text else int(text))
        if token_type == "string":
            return Node("lit", value=text[1:-1])
        if token_type == "path":
            entity, field = text.split(".")
            return Node("path", value=(entity, field))
        if token_type == "name":
            if text == "true":
                return Node("lit", value=True)
            if text == "false":
                return Node("lit", value=False)
            if text in KEYWORDS:
                raise ExpressionError(f"Unexpected '{text}'")
            return Node("name", value=text)
        if text == "(":
            node = self.orx()
            if not self.accept(")"):
                raise ExpressionError("Missing ')'")
            return node
        raise ExpressionError(
            f"Unexpected '{text}'" if text else f"Incomplete expression '{self.text}'"
        )


def parse(text: str) -> Node:
    return _Parser(text).parse()


def walk(node: Node):
    yield node
    for child in node.args:
        yield from walk(child)


def value_type(value) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    return "text"


def _nan(value) -> bool:
    return isinstance(value, float) and math.isnan(value)


def _number(value, op):
    if value_type(value) != "number":
        raise EvaluationError(f"'{op}' needs numbers, got {value!r}")
    return value


class Evaluator:
    """Evaluates parsed expressions against a run's state.

    `resolve(name)` says what a bare name is: ("rule", Node) for an executable
    rule, ("enum", None) for an enum value. Anything else was rejected at
    compile time.
    """

    def __init__(self, state: dict, resolve: Callable[[str], tuple[str, Any]]):
        self.state = state
        self.resolve = resolve
        self.active: list[str] = []

    def __call__(self, node: Node):
        op = node.op
        if op == "lit":
            return node.value
        if op == "path":
            entity, field = node.value
            return self.state[entity][field]
        if op == "name":
            what, condition = self.resolve(node.value)
            if what == "enum":
                return node.value
            if node.value in self.active:
                raise EvaluationError(f"Rule '{node.value}' refers to itself")
            self.active.append(node.value)
            try:
                return bool(self(condition))
            finally:
                self.active.pop()
        if op == "not":
            return not self(node.args[0])
        if op == "and":
            return bool(self(node.args[0])) and bool(self(node.args[1]))
        if op == "or":
            return bool(self(node.args[0])) or bool(self(node.args[1]))
        if op == "neg":
            return -_number(self(node.args[0]), "-")
        if op == "bin":
            left = _number(self(node.args[0]), node.value)
            right = _number(self(node.args[1]), node.value)
            if node.value == "+":
                return left + right
            if node.value == "-":
                return left - right
            if node.value == "*":
                return left * right
            return math.nan if right == 0 else left / right
        if op == "cmp":
            return _compare(node.value, self(node.args[0]), self(node.args[1]))
        raise EvaluationError(f"Unknown operation {op}")


def _compare(op, left, right) -> bool:
    if _nan(left) or _nan(right):
        return False
    same = value_type(left) == value_type(right)
    if op == "==":
        return same and left == right
    if op == "!=":
        return not (same and left == right)
    if not same or value_type(left) == "bool":
        return False
    return {
        "<": left < right,
        "<=": left <= right,
        ">": left > right,
        ">=": left >= right,
    }[op]
