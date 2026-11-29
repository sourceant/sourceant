"""Which requirements a JUnit report proves or disproves.

A test names the requirements it checks, either as a `requirement` property
(pytest's `record_property("requirement", "FR-Invite.send")`) or as `[ID]` in
its name. A test that names none is not counted for any requirement.
"""

from __future__ import annotations

import re
from xml.etree import ElementTree

PROPERTY_NAMES = frozenset({"requirement", "requirements"})
IN_NAME = re.compile(r"\[([A-Za-z][\w.-]*)\]")


def _named(case) -> list[str]:
    ids = []
    for prop in case.iter("property"):
        if prop.get("name") in PROPERTY_NAMES:
            ids += [one.strip() for one in (prop.get("value") or "").split(",")]
    ids += IN_NAME.findall(case.get("name") or "")
    return [one for one in dict.fromkeys(ids) if one]


def outcomes(xml: str) -> list[dict]:
    """One outcome per requirement: failed when any test naming it failed."""
    root = ElementTree.fromstring(xml)
    by_id: dict[str, dict] = {}
    for case in root.iter("testcase"):
        if case.find("skipped") is not None:
            continue
        failed = case.find("failure") is not None or case.find("error") is not None
        test = "::".join(
            part for part in (case.get("classname"), case.get("name")) if part
        )
        for requirement_id in _named(case):
            entry = by_id.setdefault(
                requirement_id,
                {"requirement_id": requirement_id, "outcome": "passed", "tests": []},
            )
            entry["tests"].append(test)
            if failed:
                entry["outcome"] = "failed"
    return list(by_id.values())
