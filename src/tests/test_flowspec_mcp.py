import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from src.core.flowspec.store import SQLSpecRepository
from src.core.requirements import SQLRequirementsRepository
from src.core.scope import Scope

BROKEN = """system "Invites"
actor Owner person "Owner"
actor App service "App"
flow Invite "Invite a teammate"
  trigger "the Owner sends an invitation"
  send: Owner -> Mailer : send an invitation
  end Sent "The invitation is sent"
scenario Sends "An invitation goes out"
  expect Sent
"""
FIXED = BROKEN.replace("Owner -> Mailer", "Owner -> App")


class ScriptedModel:
    """Answers each call by its purpose; reader answers are taken in order."""

    def __init__(self, readers):
        self.readers = list(readers)
        self.prompts = []

    def generate_structured(self, prompt, schema, *, purpose="text"):
        self.prompts.append((purpose, prompt))
        if purpose == "spec-draft":
            return json.dumps({"source": "```flow\n" + BROKEN + "```"})
        if purpose == "spec-repair":
            assert "unknown-actor" in prompt
            return json.dumps({"source": FIXED})
        return json.dumps({"findings": self.readers.pop(0)})


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'mcp.db'}")
    SQLRequirementsRepository(engine, create_schema=True)
    SQLSpecRepository(engine, create_schema=True)
    yield engine
    engine.dispose()


async def call(engine, model, monkeypatch, tool, arguments):
    from mcp.shared.memory import create_connected_server_and_client_session
    from src.core import model as models
    from src.core.context import DefaultContextProvider
    from src.core.mcp import create_mcp_server

    monkeypatch.setattr(
        models, "provider_for", lambda configuration, services=None, **_: model
    )
    server = create_mcp_server(
        DefaultContextProvider(),
        requirements=SQLRequirementsRepository(engine),
        specs=SQLSpecRepository(engine),
    )
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool(tool, arguments)
    return result


@pytest.mark.asyncio
async def test_draft_repairs_reviews_and_keeps_questions_as_questions(
    engine, monkeypatch
):
    model = ScriptedModel(
        [
            [
                {
                    "type": "question",
                    "target": "FR-Invite.send",
                    "severity": "blocker",
                    "text": "Expiry is not stated.",
                    "question": "How long does an invitation stay valid?",
                }
            ],
            [
                {
                    "type": "missing_branch",
                    "target": "FR-Invite.send",
                    "severity": "major",
                    "text": "Mail can bounce.",
                },
                {
                    "type": "missing_branch",
                    "target": "FR-Invite.resend",
                    "severity": "major",
                    "text": "Names a step the spec does not have.",
                },
            ],
            [],
        ]
    )
    result = await call(
        engine,
        model,
        monkeypatch,
        "draft_spec",
        {
            "scope": {"workspace": "one"},
            "id": "invites",
            "summary": "Owners invite teammates by email.",
        },
    )
    assert not result.isError, result.content
    data = result.structuredContent
    assert data["ok"] is True and data["state"] == "draft"
    assert [q["id"] for q in data["questions"]] == ["OQ1"]
    assert "How long does an invitation stay valid?" in data["source"]
    assert [(f["reader"], f["type"]) for f in data["findings"]] == [
        ("comprehension", "question"),
        ("readiness", "missing_branch"),
    ]
    assert data["next"] == (
        "1 blocking review finding is open. "
        "Approval is refused until each is fixed or the person contests it."
    )
    assert data["document"].endswith("/dashboard/specs/invites?workspace=one#document")
    assert data["document"].startswith("https://"), "a link a person can open"
    assert [purpose for purpose, _ in model.prompts] == [
        "spec-draft",
        "spec-repair",
        "spec-review",
        "spec-review",
        "spec-review",
    ]
    for purpose, prompt in model.prompts[2:]:
        assert "Owners invite teammates by email." in prompt
        assert "<reference>" not in prompt

    stored = await call(
        engine,
        model,
        monkeypatch,
        "get_spec",
        {"scope": {"workspace": "one"}, "id": "invites"},
    )
    assert len(stored.structuredContent["findings"]) == 2
    assert stored.structuredContent["requirements"][0]["id"] == "FR-Invite.send"


@pytest.mark.asyncio
async def test_a_hosted_draft_without_a_model_says_where_to_choose_one(
    engine, monkeypatch
):
    monkeypatch.delenv("SOURCEANT_UI_URL", raising=False)
    result = await call(
        engine,
        None,
        monkeypatch,
        "draft_spec",
        {"scope": {"workspace": "one"}, "id": "invites", "summary": "Invites."},
    )
    assert result.isError
    assert (
        "No model is configured for this workspace. Choose one in Settings → Model"
        in result.content[0].text
    )


@pytest.mark.asyncio
async def test_a_draft_with_nothing_to_find_adds_no_questions(engine, monkeypatch):
    model = ScriptedModel([[], [], []])
    result = await call(
        engine,
        model,
        monkeypatch,
        "draft_spec",
        {
            "scope": {"workspace": "one"},
            "id": "invites",
            "summary": "Owners invite teammates by email.",
        },
    )
    data = result.structuredContent
    assert data["questions"] == [] and data["findings"] == []
    assert data["source"].strip() == FIXED.strip()


@pytest.mark.asyncio
async def test_mcp_cannot_edit_a_requirement_a_spec_owns(engine, monkeypatch):
    from src.core.flowspec.service import approve
    from src.core.scope import Scope

    specs = SQLSpecRepository(engine)
    scope = Scope.from_mapping({"workspace": "one"})
    saved = specs.save(scope, "invites", FIXED, "7")
    approve(
        specs,
        SQLRequirementsRepository(engine),
        scope,
        "invites",
        saved["revision"],
        "7",
    )
    result = await call(
        engine,
        ScriptedModel([]),
        monkeypatch,
        "put_requirement",
        {"scope": {"workspace": "one"}, "id": "FR-Invite.send", "summary": "Changed"},
    )
    assert result.isError
    assert "invites" in result.content[0].text


@pytest.mark.asyncio
async def test_scenarios_and_review_are_tools_mcp_clients_share(engine, monkeypatch):
    from src.tests.test_flowspec_api import SHOPLITE

    scope = {"workspace": "one"}
    model = ScriptedModel(
        [
            [],
            [
                {
                    "type": "missing_branch",
                    "target": "FR-PlaceOrder.charge",
                    "severity": "blocker",
                    "introduced": "by_change",
                    "text": "A charge that both succeeds and times out is not handled.",
                }
            ],
            [],
        ]
    )
    saved = await call(
        engine,
        model,
        monkeypatch,
        "put_spec",
        {"scope": scope, "id": "checkout", "source": SHOPLITE},
    )
    assert not saved.isError, saved.content

    played = await call(
        engine,
        model,
        monkeypatch,
        "run_scenario",
        {"scope": scope, "id": "checkout", "scenario": "GatewayDown"},
    )
    assert not played.isError, played.content
    assert played.structuredContent["outcome"] == "GatewayDown"
    assert [s["requirement"] for s in played.structuredContent["steps"]][-1] == (
        "FR-PlaceOrder.fail_t"
    )

    reviewed = await call(
        engine,
        model,
        monkeypatch,
        "review_spec",
        {"scope": scope, "id": "checkout", "request": "Checkout by card"},
    )
    assert not reviewed.isError, reviewed.content
    assert reviewed.structuredContent["blockers"] == 1
    assert all("Checkout by card" in prompt for _, prompt in model.prompts)


@pytest.mark.asyncio
async def test_a_review_that_finds_nothing_is_not_mistaken_for_no_review(
    engine, monkeypatch
):
    from src.tests.test_flowspec_api import SHOPLITE

    scope = {"workspace": "one"}
    model = ScriptedModel([[], [], []])
    await call(
        engine,
        model,
        monkeypatch,
        "put_spec",
        {"scope": scope, "id": "checkout", "source": SHOPLITE},
    )
    before = (
        await call(
            engine, model, monkeypatch, "get_spec", {"scope": scope, "id": "checkout"}
        )
    ).structuredContent
    reviewed = await call(
        engine,
        model,
        monkeypatch,
        "review_spec",
        {"scope": scope, "id": "checkout", "request": "Checkout by card"},
    )
    assert not reviewed.isError, reviewed.content
    after = (
        await call(
            engine, model, monkeypatch, "get_spec", {"scope": scope, "id": "checkout"}
        )
    ).structuredContent

    assert (before["review_state"], before["findings"]) == ("unreviewed", None)
    assert (after["review_state"], after["findings"]) == ("reviewed", [])
    assert after["next"] == "Open the link to read and approve it."


DRAFTED = (
    Path(__file__).parent / "fixtures" / "flowspec" / "library-holds.flow"
).read_text()
POLICIES = (
    'policy borrow_ok "Only a member who owes 10 or less in fines can borrow." '
    "for Desk when MemberRecord.fines <= 10\n"
    'policy hold_ok   "Only a member who owes 10 or less in fines can place holds." '
    "for Desk when MemberRecord.fines <= 10\n"
)


@pytest.mark.asyncio
async def test_an_agent_designs_a_spec_with_the_person_in_turns(engine, monkeypatch):
    """A drafted spec contradicts itself; the agent tries a fix, makes it, walks
    the person through a scenario, and says what approving would change."""
    from src.core.flowspec.service import approve

    scope = {"workspace": "one"}
    ask = lambda tool, arguments: call(  # noqa: E731
        engine, None, monkeypatch, tool, arguments
    )

    drafted = (
        await ask("put_spec", {"scope": scope, "id": "holds", "source": DRAFTED})
    ).structuredContent
    assert drafted["ok"] is False
    assert POLICIES in DRAFTED

    tried = await ask("check_spec", {"source": DRAFTED.replace(POLICIES, "")})
    assert not tried.isError, tried.content
    assert tried.structuredContent["ok"] is True
    assert all(one["passed"] for one in tried.structuredContent["scenarios"])
    unchanged = await ask("get_spec", {"scope": scope, "id": "holds"})
    assert unchanged.structuredContent["revision"] == drafted["revision"]

    missing = await ask(
        "edit_spec",
        {"scope": scope, "id": "holds", "edits": [{"old": "no such line", "new": ""}]},
    )
    assert missing.isError
    assert "appears 0 times" in missing.content[0].text

    fixed = await ask(
        "edit_spec",
        {"scope": scope, "id": "holds", "edits": [{"old": POLICIES, "new": ""}]},
    )
    assert fixed.structuredContent["ok"] is True
    assert fixed.structuredContent["state"] == "draft"

    shown = (
        await ask(
            "show_flow", {"scope": scope, "id": "holds", "scenario": "ReturnWithHold"}
        )
    ).structuredContent
    assert shown["passed"] is True and shown["outcome"] == "HeldForNext"
    assert [
        one.get("requirement") or one.get("decision") for one in shown["steps"]
    ] == [
        "FR-Return.accept",
        "Someone holds the book",
        "FR-Return.set_aside",
    ]
    assert "Desk->>Holds: set the copy aside for the first person in line" in (
        shown["mermaid"]
    )
    assert shown["link"].endswith("/holds?scenario=ReturnWithHold&workspace=one#flow")
    listed = await ask("show_flow", {"scope": scope, "id": "holds"})
    assert len(listed.structuredContent["scenarios"]) == 12

    approve(
        SQLSpecRepository(engine),
        SQLRequirementsRepository(engine),
        Scope.from_mapping(scope),
        "holds",
        fixed.structuredContent["revision"],
        "person",
    )
    reworded = await ask(
        "edit_spec",
        {
            "scope": scope,
            "id": "holds",
            "edits": [
                {
                    "old": "set the copy aside for the first person in line",
                    "new": "set the copy aside for the member first in line",
                }
            ],
        },
    )
    changes = (
        await ask("compare_spec", {"scope": scope, "id": "holds"})
    ).structuredContent
    assert changes["approved_revision"] == fixed.structuredContent["revision"]
    assert [one["id"] for one in changes["reworded"]] == ["FR-Return.set_aside"]
    assert changes["added"] == [] and changes["removed"] == []
    assert [one["id"] for one in changes["open_questions"]] == [
        "OQ1",
        "OQ2",
        "OQ3",
        "OQ4",
    ]

    agreed = await ask("get_spec_document", {"scope": scope, "id": "holds"})
    draft = await ask(
        "get_spec_document",
        {
            "scope": scope,
            "id": "holds",
            "revision": reworded.structuredContent["revision"],
        },
    )
    assert "member first in line" not in agreed.structuredContent["markdown"]
    assert "member first in line" in draft.structuredContent["markdown"]
    approved_revision = fixed.structuredContent["revision"]
    draft_revision = reworded.structuredContent["revision"]
    assert agreed.structuredContent["link"].endswith(
        f"/holds?revision={approved_revision}&workspace=one#document"
    )
    assert draft.structuredContent["link"].endswith(
        f"/holds?revision={draft_revision}&workspace=one#document"
    )

    earlier = (
        await ask(
            "show_flow",
            {
                "scope": scope,
                "id": "holds",
                "scenario": "ReturnWithHold",
                "revision": approved_revision,
            },
        )
    ).structuredContent
    assert earlier["link"].endswith(
        f"/holds?scenario=ReturnWithHold&revision={approved_revision}"
        "&workspace=one#flow"
    )
    read = (
        await ask(
            "get_spec",
            {"scope": scope, "id": "holds", "revision": approved_revision},
        )
    ).structuredContent
    assert read["revision"] == approved_revision
    assert read["link"].endswith(f"/holds?revision={approved_revision}&workspace=one")


@pytest.mark.asyncio
async def test_a_person_contests_a_finding_through_their_agent(engine, monkeypatch):
    scope = {"workspace": "one"}
    saved = SQLSpecRepository(engine).save(
        Scope.from_mapping(scope),
        "holds",
        DRAFTED.replace(POLICIES, ""),
        "agent",
        review={
            "findings": [
                {
                    "reader": "readiness",
                    "type": "missing_branch",
                    "target": "Collect",
                    "severity": "blocker",
                    "text": "Nothing says what happens to fines on collection.",
                }
            ]
        },
    )

    result = await call(
        engine,
        None,
        monkeypatch,
        "resolve_finding",
        {
            "scope": scope,
            "id": "holds",
            "index": 0,
            "resolution": "contested",
            "note": "Fines are settled at the desk, not on collection.",
        },
    )

    assert not result.isError, result.content
    finding = result.structuredContent["findings"][0]
    assert finding["resolution"] == "contested"
    assert finding["note"] == "Fines are settled at the desk, not on collection."
    stored = SQLSpecRepository(engine).get(
        Scope.from_mapping(scope),
        "holds",
        saved["revision"],
    )
    assert stored["review"]["findings"][0]["resolution"] == "contested"


class NoModel:
    """The agent writes the spec, so saving it must never reach for a model."""

    def generate_structured(self, *_args, **_kwargs):
        raise AssertionError("put_spec asked a model")


@pytest.mark.asyncio
async def test_an_agent_writes_the_spec_and_sourceant_records_it(engine, monkeypatch):
    language = await call(engine, NoModel(), monkeypatch, "get_spec_language", {})
    assert not language.isError, language.content
    assert "scenario" in language.structuredContent["language"]

    written = (
        Path(__file__).parent
        / "fixtures/flowspec/conformance/cases/shoplite-checkout.flow"
    ).read_text()
    broken = await call(
        engine,
        NoModel(),
        monkeypatch,
        "put_spec",
        {
            "scope": {"workspace": "one"},
            "id": "checkout",
            "source": written + "\nflow {",
        },
    )
    assert not broken.isError, broken.content
    assert broken.structuredContent["ok"] is False
    assert broken.structuredContent["diagnostics"]
    assert broken.structuredContent["next"] == (
        "Fix the diagnostics and save it again. A spec with errors cannot be approved."
    )

    saved = await call(
        engine,
        NoModel(),
        monkeypatch,
        "put_spec",
        {"scope": {"workspace": "one"}, "id": "checkout", "source": written},
    )
    data = saved.structuredContent
    assert data["ok"] is True and data["state"] == "draft"
    assert data["counts"]["scenarios"] > 0
    assert data["link"].endswith("/dashboard/specs/checkout?workspace=one")
    assert data["review_state"] == "unreviewed"
    assert data["next"] == (
        "This revision is not reviewed. Run review_spec with the person's request, "
        "then open the link to read and approve it."
    )
    read = await call(
        engine,
        NoModel(),
        monkeypatch,
        "get_spec",
        {"scope": {"workspace": "one"}, "id": "checkout"},
    )
    assert read.structuredContent["findings"] is None


@pytest.mark.asyncio
async def test_an_agent_finds_icons_and_hears_about_a_broken_look(engine, monkeypatch):
    language = await call(engine, NoModel(), monkeypatch, "get_spec_language", {})
    text = language.structuredContent["language"]
    assert "## 12. Look" in text and "find_icons" in text

    found = await call(
        engine,
        NoModel(),
        monkeypatch,
        "find_icons",
        {"query": "credit card", "limit": 5},
    )
    assert not found.isError, found.content
    names = found.structuredContent["icons"]
    assert 0 < len(names) <= 5 and all(":" in name for name in names)
    assert {one["library"] for one in found.structuredContent["libraries"]} == {
        "solar",
        "lucide",
        "tabler",
        "logos",
    }

    written = (
        Path(__file__).parent
        / "fixtures/flowspec/conformance/cases/shoplite-checkout.flow"
    ).read_text() + '\nlook\n  place Shop device "Shop"\n  actor Customer in Shop icon solar:no-such-icon\n'
    saved = await call(
        engine,
        NoModel(),
        monkeypatch,
        "put_spec",
        {"scope": {"workspace": "one"}, "id": "styled", "source": written},
    )
    data = saved.structuredContent
    assert data["ok"] is True
    assert any(d["code"] == "look-unknown-icon" for d in data["diagnostics"])
    assert "look has" in data["next"] and "warning" in data["next"]
    scenarios = {one["id"]: one for one in data["scenarios"]}
    assert len(scenarios) == data["counts"]["scenarios"]
    assert all(one["passed"] for one in scenarios.values())
    assert all(one["outcome"] for one in scenarios.values())
