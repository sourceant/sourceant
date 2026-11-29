import json

import click


@click.group(name="flowspec")
def flowspec_group():
    """Check Flowspec specs."""


@flowspec_group.command(name="compile")
@click.argument("spec", type=click.File("r", encoding="utf-8"))
@click.option("--json", "as_json", is_flag=True, help="Print the compiled IR.")
def compile_command(spec, as_json):
    """Compile a spec, run its scenarios and fail on errors."""
    from src.core.flowspec import compile_spec

    ir = compile_spec(spec.read())
    if as_json:
        click.echo(json.dumps(ir, ensure_ascii=False))
    else:
        for item in ir["diagnostics"]:
            click.echo(
                f"{spec.name}:{item['line']}: {item['severity']} {item['code']}: {item['message']}"
            )
        for run in ir["runs"]:
            click.echo(f"{'pass' if run['passed'] else 'FAIL'}  {run['scenario']}")
        click.echo("  ".join(f"{key} {value}" for key, value in ir["summary"].items()))
    if not ir["ok"]:
        raise SystemExit(1)


@flowspec_group.command(name="verify")
@click.option(
    "--junit",
    "reports",
    multiple=True,
    required=True,
    type=click.File("r", encoding="utf-8"),
    help="A JUnit XML report. Repeat for several.",
)
@click.option("--url", envvar="SOURCEANT_URL", required=True, help="SourceAnt API URL.")
@click.option("--token", envvar="SOURCEANT_TOKEN", required=True, help="API token.")
@click.option("--repo", default="", help="Repository the requirements belong to.")
@click.option(
    "--source-ref",
    envvar="SOURCEANT_SOURCE_REF",
    required=True,
    help="Link to the CI run.",
)
@click.option(
    "--revision", envvar="SOURCEANT_REVISION", default="", help="Commit tested."
)
def verify_command(reports, url, token, repo, source_ref, revision):
    """Record test results against the requirements the tests name."""
    import httpx

    from src.core.requirements.junit import outcomes

    merged: dict[str, dict] = {}
    for report in reports:
        for one in outcomes(report.read()):
            entry = merged.setdefault(one["requirement_id"], {**one, "tests": []})
            entry["tests"] += one["tests"]
            if one["outcome"] == "failed":
                entry["outcome"] = "failed"
    if not merged:
        click.echo("No test names a requirement; nothing recorded.")
        return
    response = httpx.post(
        f"{url.rstrip('/')}/api/requirements/results",
        params={"repo": repo} if repo else None,
        headers={"Authorization": f"Bearer {token}"},
        json={
            "source_ref": source_ref,
            "revision": revision,
            "results": list(merged.values()),
        },
        timeout=60,
    )
    if response.status_code >= 400:
        raise click.ClickException(f"{response.status_code}: {response.text[:500]}")
    data = response.json().get("data", {})
    for requirement_id in data.get("recorded", []):
        click.echo(f"{merged[requirement_id]['outcome']:7} {requirement_id}")
    for requirement_id in data.get("unknown", []):
        click.echo(f"unknown {requirement_id}")
    if any(one["outcome"] == "failed" for one in merged.values()):
        raise SystemExit(1)
