import json
import re
from pathlib import Path

import pytest

from src.core.flowspec import compile_spec

CASES = Path(__file__).parent / "fixtures" / "flowspec" / "conformance" / "cases"
MARKER = re.compile(r"#\s*expect:\s*(.+)$")


def expected_diagnostics(source: str) -> list[tuple[int, str, str]]:
    found = []
    for number, line in enumerate(source.splitlines(), start=1):
        marker = MARKER.search(line)
        if marker:
            for item in marker.group(1).split(","):
                severity, code = item.split()
                found.append((number, severity, code))
    return sorted(found)


@pytest.mark.parametrize(
    "case", sorted(CASES.glob("*.flow")), ids=lambda path: path.stem
)
def test_conformance(case):
    source = case.read_text()
    ir = compile_spec(source)

    actual = sorted((d["line"], d["severity"], d["code"]) for d in ir["diagnostics"])
    assert actual == expected_diagnostics(source), json.dumps(
        ir["diagnostics"], indent=1
    )
    assert ir["ok"] == all(severity != "error" for _, severity, _ in actual)

    expected_path = case.with_suffix(".expected.json")
    if not expected_path.exists():
        return
    expected = json.loads(expected_path.read_text())
    runs = {run["scenario"]: run for run in ir["runs"]}
    for scenario, want in expected.get("runs", {}).items():
        assert runs[scenario]["outcome"] == want["outcome"], runs[scenario]["trace"][-1]
        assert runs[scenario]["passed"] == want["passed"], runs[scenario]
    if "summary" in expected:
        assert ir["summary"] == expected["summary"]
    statuses = {item["id"]: item["status"] for item in ir["requirements"]}
    for requirement, status in expected.get("requirements", {}).items():
        assert statuses[requirement] == status, requirement


def test_the_cli_fails_a_spec_with_errors_and_passes_a_clean_one(tmp_path):
    from click.testing import CliRunner

    from src.cli.main import cli

    clean = CASES / "shoplite-checkout.flow"
    result = CliRunner().invoke(cli, ["flowspec", "compile", str(clean)])
    assert result.exit_code == 0, result.output
    assert "met 10  not_met 4  pending 1  simulated 3" in result.output

    broken = CASES / "unknown-actor.flow"
    result = CliRunner().invoke(cli, ["flowspec", "compile", str(broken)])
    assert result.exit_code == 1
    assert "error unknown-actor" in result.output
