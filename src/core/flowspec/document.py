from __future__ import annotations

STATUS = {
    "met": "Met",
    "not_met": "Not met",
    "pending": "Pending",
    "simulated": "Simulated",
    "uncovered": "Uncovered",
}


def _cell(value) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _table(headers: list[str], rows: list[list]) -> list[str]:
    if not rows:
        return ["None.", ""]
    out = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    out += ["| " + " | ".join(_cell(value) for value in row) + " |" for row in rows]
    return out + [""]


def _used_by(ir: dict, rule_id: str) -> str:
    places = []
    for flow in ir["flows"]:
        for step in flow["steps"]:
            if rule_id in step["rules"]:
                places.append(f"FR-{flow['id']}.{step['name']}")

        def visit(body):
            for item in body:
                if (
                    item["type"] == "if"
                    and rule_id
                    in (item["expression"] or "")
                    .replace("(", " ")
                    .replace(")", " ")
                    .split()
                ):
                    places.append(f"branch: {item['label'] or item['expression']}")
                if item.get("body"):
                    visit(item["body"])

        visit(flow["body"])
    return ", ".join(places) or "Not used"


def render(ir: dict) -> str:
    """The requirements document, as Markdown. Every line comes from the IR."""
    system = ir["system"]
    requirements = ir["requirements"]
    functional = [r for r in requirements if r["type"] == "functional"]
    performance = [r for r in requirements if r["type"] == "performance"]
    summary = ir["summary"]
    lines = [f"# {system['name'] or 'Untitled system'}", ""]
    if system["version"]:
        lines += [f"Version {system['version']} · revision `{ir['revision'][:12]}`", ""]

    lines += ["## 1. Purpose and scope", ""]
    if system["purpose"]:
        lines += [system["purpose"], ""]
    lines += [
        f"{len(ir['actors'])} actors, {len(ir['entities'])} entities, {len(ir['flows'])} flows, "
        f"{len(ir['endpoints'])} endpoints, {len(functional)} functional requirements, "
        f"{len(ir['scenarios'])} acceptance scenarios, {len(ir['questions'])} open questions.",
        "",
    ]
    lines += _table(
        ["Status", "Requirements"],
        [[STATUS[key], value] for key, value in summary.items()],
    )

    lines += ["## 2. Actors", ""]
    lines += _table(
        ["Actor", "ID", "Type", "Role"],
        [[a["name"], f"`{a['id']}`", a["type"], a["role"]] for a in ir["actors"]],
    )

    lines += ["## 3. Data model", ""]
    for entity in ir["entities"]:
        lines += [f"### {entity['id']}", ""]
        if entity["description"]:
            lines += [entity["description"], ""]
        rows = []
        for field in entity["fields"]:
            field_type = (
                " \\| ".join(field["values"])
                if field["type"] == "enum"
                else field["type"]
            )
            start = (
                f"derived: `{field['derived']}`"
                if field["derived"]
                else (field["start"] or "default")
            )
            rows.append([f"`{field['name']}`", field_type, start, field["description"]])
        lines += _table(["Field", "Type", "Start", "Description"], rows)
        for field in entity["fields"]:
            if field["moves"]:
                lines += [f"`{entity['id']}.{field['name']}` moves:", ""]
                lines += _table(
                    ["From", "To"],
                    [
                        [source, ", ".join(targets)]
                        for source, targets in field["moves"].items()
                    ],
                )

    lines += ["## 4. Interfaces", ""]
    rows = []
    for endpoint in ir["endpoints"]:
        for code in endpoint["codes"]:
            rows.append(
                [
                    f"`{endpoint['method']} {endpoint['path']}`",
                    endpoint["flow"],
                    code["outcome"],
                    code["status"],
                ]
            )
    lines += _table(["Call", "Flow", "Outcome", "Status"], rows)

    lines += ["## 5. Functional requirements", ""]
    for flow in ir["flows"]:
        lines += [f"### {flow['title']} (`{flow['id']}`)", ""]
        if flow["trigger"]:
            lines += [f"Trigger: {flow['trigger']}.", ""]
        for pre in flow["pre"]:
            lines += [f"Precondition: {pre}.", ""]
        lines += _table(
            ["ID", "Requirement", "Status"],
            [
                [f"`{r['id']}`", r["text"], STATUS[r["status"]]]
                for r in functional
                if r["flow"] == flow["id"]
            ],
        )
        outcomes = flow["outcomes"]
        if outcomes:
            lines += _table(
                ["Outcome", "Meaning"], [[f"`{o['id']}`", o["text"]] for o in outcomes]
            )

    lines += ["## 6. Business rules and policies", ""]
    rows = [
        [
            f"`{r['id']}`",
            r["text"],
            f"`{r['when']}`" if r["when"] else "Documentation only",
            _used_by(ir, r["id"]),
        ]
        for r in ir["rules"]
    ]
    rows += [
        [
            f"`{p['id']}`",
            p["text"],
            f"for {p['actor']} when `{p['when']}`",
            f"Every step by {p['actor']}",
        ]
        for p in ir["policies"]
    ]
    lines += _table(["ID", "Rule", "Condition", "Used by"], rows)

    lines += ["## 7. Invariants", ""]
    lines += _table(
        ["ID", "Invariant", "Condition"],
        [[f"`{i['id']}`", i["text"], f"`{i['when']}`"] for i in ir["invariants"]],
    )

    lines += ["## 8. Quality requirements", ""]
    rows = [[f"`{q['id']}`", q["category"], q["text"]] for q in ir["qualities"]]
    rows += [[f"`{r['id']}`", "performance (derived)", r["text"]] for r in performance]
    lines += _table(["ID", "Category", "Requirement"], rows)

    lines += ["## 9. Acceptance scenarios", ""]
    runs = {run["scenario"]: run for run in ir["runs"]}
    fixtures = {fixture["id"]: fixture for fixture in ir["fixtures"]}
    flows = {flow["id"]: flow for flow in ir["flows"]}
    for scenario in ir["scenarios"]:
        run = runs.get(scenario["id"])
        result = (
            "not run"
            if run is None
            else ("passes in simulation" if run["passed"] else "fails in simulation")
        )
        lines += [
            f"### {scenario['id']}: {scenario['title']}",
            "",
            f"Simulation: {result}.",
            "",
        ]
        flow = flows.get(scenario["flow"])
        given = list(flow["pre"]) if flow else []
        if scenario["using"] in fixtures:
            given += [
                f"`{s['path']} = {s['expression']}`"
                for s in fixtures[scenario["using"]]["sets"]
            ]
        given += [f"`{s['path']} = {s['expression']}`" for s in scenario["given"]]
        given += [
            f"`{step}` answers {', '.join(values)}"
            for step, values in scenario["answers"].items()
        ]
        lines.append(
            f"- **Given** {'; '.join(given) if given else 'the starting data'}"
        )
        if flow:
            lines.append(f"- **When** {flow['trigger'] or flow['title']}")
        then = (
            [f"the outcome is `{scenario['outcome']}`"] if scenario["outcome"] else []
        ) + [f"`{e}`" for e in scenario["expects"]]
        lines.append(f"- **Then** {'; '.join(then) if then else 'the run ends'}")
        exercised = [r["id"] for r in functional if scenario["id"] in r["scenarios"]]
        if exercised:
            lines.append(f"- Exercises: {', '.join(f'`{i}`' for i in exercised)}")
        lines.append("")

    lines += ["## 10. Verification and traceability", ""]
    lines += _table(
        ["Target", "Method", "Evidence", "Result"],
        [
            [f"`{v['target']}`", v["method"], v["evidence"], v["result"]]
            for v in ir["verify"]
        ],
    )
    lines += _table(
        ["Requirement", "Scenarios", "Status"],
        [
            [f"`{r['id']}`", ", ".join(r["scenarios"]) or "None", STATUS[r["status"]]]
            for r in requirements
        ],
    )

    lines += ["## 11. Open questions", ""]
    for question in ir["questions"]:
        where = (
            f" (after `FR-{question['flow']}.{question['after']}`)"
            if question["after"]
            else ""
        )
        lines.append(f"- **{question['id']}**: {question['text']}{where}")
    if not ir["questions"]:
        lines.append("None.")
    return "\n".join(lines).rstrip() + "\n"
