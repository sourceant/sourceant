import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from src.api.routes import requirements, specs
from src.config import settings
from src.core.flowspec.store import SQLSpecRepository
from src.core.mcp.surface import personal_surface
from src.core.requirements import SQLRequirementsRepository
from src.core.requirements.acceptance_sql import SQLAcceptanceRepository
from src.tests.test_flowspec_mcp import ScriptedModel

UI = "http://127.0.0.1:8930"


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'machine.db'}")
    SQLRequirementsRepository(engine, create_schema=True)
    SQLSpecRepository(engine, create_schema=True)
    SQLAcceptanceRepository(engine, create_schema=True)
    yield engine
    engine.dispose()


@pytest.fixture
def browser(engine, monkeypatch):
    app = FastAPI()
    app.include_router(specs.router, prefix="/api/specs")
    app.include_router(requirements.router, prefix="/api/requirements")
    app.dependency_overrides[specs.get_specs] = lambda: SQLSpecRepository(engine)
    app.dependency_overrides[specs.optional_acceptance] = (
        lambda: SQLAcceptanceRepository(engine)
    )
    app.dependency_overrides[requirements.get_requirements] = (
        lambda: SQLRequirementsRepository(engine)
    )
    app.dependency_overrides[requirements.get_acceptance] = (
        lambda: SQLAcceptanceRepository(engine)
    )
    monkeypatch.setattr(requirements, "connected_names", lambda user: [])
    monkeypatch.setattr(requirements, "grouping", lambda: None)
    with TestClient(app) as client:
        yield client


async def mcp(engine, monkeypatch, tool, arguments, model=None):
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
        acceptance=SQLAcceptanceRepository(engine),
        specs=SQLSpecRepository(engine),
        surface=personal_surface(),
    )
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool(tool, arguments)
    assert not result.isError, result.content
    return result.structuredContent


@pytest.mark.asyncio
async def test_a_spec_drafted_over_mcp_opens_and_is_approved_in_the_local_browser(
    engine, browser, monkeypatch
):
    monkeypatch.setenv("SOURCEANT_UI_URL", UI)
    monkeypatch.setattr(settings, "LOCAL_MODE", True)

    drafted = await mcp(
        engine,
        monkeypatch,
        "draft_spec",
        {
            "scope": {"repository": "acme/shop"},
            "id": "invites",
            "summary": "Owners invite teammates by email.",
        },
        ScriptedModel([[], [], []]),
    )
    assert drafted["link"] == f"{UI}/requirements/invites"
    assert drafted["next"] == "Open the link to read and approve it."

    listed = browser.get("/api/specs").json()["data"]
    assert [(one["id"], one["approved"], one["requirements"]) for one in listed] == [
        ("invites", False, 1)
    ]
    spec = browser.get("/api/specs/invites").json()["data"]
    approved = browser.post(
        "/api/specs/invites/approve", json={"revision": spec["current_revision"]}
    )
    assert approved.status_code == 200, approved.text

    ran = await mcp(
        engine,
        monkeypatch,
        "record_test_results",
        {
            "scope": {},
            "source_ref": "ci/7",
            "results": [
                {
                    "requirement_id": "FR-Invite.send",
                    "outcome": "failed",
                    "tests": ["test_invites::test_sends"],
                },
                {
                    "requirement_id": "FR-Invite.none",
                    "outcome": "passed",
                    "tests": ["test_invites::test_other"],
                },
            ],
        },
    )
    assert ran == {
        "recorded": ["FR-Invite.send"],
        "unknown": ["FR-Invite.none"],
        "link": f"{UI}/requirements",
    }

    read = await mcp(engine, monkeypatch, "get_spec", {"scope": {}, "id": "invites"})
    send = next(one for one in read["requirements"] if one["id"] == "FR-Invite.send")
    assert send["status"] == "not_met"

    overview = (await mcp(engine, monkeypatch, "list_specs", {"scope": {}}))["specs"]
    assert overview[0]["summary"]["not_met"] == 1
    assert overview[0]["unlinked"] == 1
    assert overview[0]["link"] == f"{UI}/requirements/invites"


@pytest.mark.asyncio
async def test_drafting_without_a_model_says_where_to_choose_one(engine, monkeypatch):
    from mcp.shared.memory import create_connected_server_and_client_session
    from src.core import model as models
    from src.core.context import DefaultContextProvider
    from src.core.mcp import create_mcp_server

    monkeypatch.setenv("SOURCEANT_UI_URL", UI)
    monkeypatch.setattr(models, "provider_for", lambda *_, **__: None)
    server = create_mcp_server(
        DefaultContextProvider(),
        specs=SQLSpecRepository(engine),
        surface=personal_surface(),
    )
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool(
            "draft_spec", {"scope": {}, "id": "invites", "summary": "Invites."}
        )
    assert result.isError
    assert f"Choose one in {UI}/settings" in result.content[0].text


def test_only_this_machine_reads_specs_without_signing_in(browser, monkeypatch):
    monkeypatch.setattr(settings, "LOCAL_MODE", False)
    assert browser.get("/api/specs").status_code == 401
    monkeypatch.setattr(settings, "LOCAL_MODE", True)
    assert browser.get("/api/specs").json()["data"] == []


@pytest.mark.asyncio
async def test_a_spec_saved_for_another_workspace_still_opens_in_the_local_browser(
    engine, browser, monkeypatch
):
    monkeypatch.setenv("SOURCEANT_UI_URL", UI)
    monkeypatch.setattr(settings, "LOCAL_MODE", True)
    from src.tests.test_flowspec_api import SHOPLITE

    saved = await mcp(
        engine,
        monkeypatch,
        "put_spec",
        {"scope": {"workspace": "acme"}, "id": "invites", "source": SHOPLITE},
    )

    assert saved["link"] == f"{UI}/requirements/invites"
    opened = browser.get("/api/specs/invites")
    assert opened.status_code == 200, opened.text
