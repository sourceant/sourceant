from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from src.api.routes import requirements, specs
from src.auth import get_current_user
from agents import SQLConversationStore

from src.core.flowspec.store import SQLSpecRepository
from src.core.requirements import SQLRequirementsRepository

SHOPLITE = (
    Path(__file__).parent
    / "fixtures"
    / "flowspec"
    / "conformance"
    / "cases"
    / "shoplite-checkout.flow"
).read_text()


@pytest.fixture
def api(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'specs.db'}")
    store = SQLRequirementsRepository(engine, create_schema=True)
    spec_store = SQLSpecRepository(engine, create_schema=True)
    threads = SQLConversationStore(engine, create_schema=True)
    app = FastAPI()
    app.include_router(requirements.router, prefix="/requirements")
    app.include_router(specs.router, prefix="/specs")
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": 7,
        "scope": {"workspace_id": "one"},
    }
    app.dependency_overrides[requirements.get_requirements] = lambda: store
    app.dependency_overrides[specs.get_specs] = lambda: spec_store
    app.dependency_overrides[specs.get_conversations] = lambda: threads
    monkeypatch.setattr(requirements, "connected_names", lambda user: [])
    monkeypatch.setattr(requirements, "grouping", lambda: None)
    with TestClient(app) as client:
        yield client
    engine.dispose()


def all_requirements(client):
    return {
        item["id"]: item
        for item in client.get("/requirements", params={"limit": 100}).json()["data"]
    }


def save(client, source=SHOPLITE):
    response = client.put("/specs/shoplite-checkout", json={"source": source})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_saving_a_spec_compiles_it_and_keeps_it_a_draft(api):
    saved = save(api)
    assert saved["state"] == "draft"
    assert saved["review_state"] == "unreviewed"
    assert saved["review"] == {}
    assert saved["title"] == "ShopLite Checkout"
    assert saved["compiled"]["ok"] is True
    assert saved["compiled"]["summary"] == {
        "met": 10,
        "not_met": 4,
        "pending": 1,
        "simulated": 3,
        "uncovered": 0,
    }
    assert all_requirements(api) == {}


def test_approving_writes_requirements_with_scenarios_and_status(api):
    saved = save(api)
    approved = api.post(
        "/specs/shoplite-checkout/approve", json={"revision": saved["revision"]}
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["data"]["state"] == "approved"

    items = all_requirements(api)
    charge = items["FR-PlaceOrder.charge"]
    assert charge["type"] == "functional"
    assert charge["status"] == "met"
    assert (
        charge["summary"]
        == "The Order Service shall charge the order total to the card."
    )
    assert charge["external_ref"] == "flowspec:shoplite-checkout"
    scenario_ids = {s["id"] for s in charge["properties"]["behavior"]["scenarios"]}
    assert scenario_ids == {"HappyPath", "RetryThenPay", "ThreeDeclines", "GatewayDown"}
    assert items["FR-PlaceOrder.decline"]["status"] == "not_met"
    assert items["FR-PlaceOrder.send"]["status"] == "pending"
    assert items["FR-PlaceOrder.send-T"]["type"] == "performance"
    assert items["can_retry"]["type"] == "rule"
    assert items["charge_once"]["status"] == "met"
    assert items["Q1"]["status"] == "uncovered"


def test_spec_owned_requirements_cannot_be_edited_directly(api):
    saved = save(api)
    api.post("/specs/shoplite-checkout/approve", json={"revision": saved["revision"]})
    edit = api.put(
        "/requirements",
        json={
            "id": "FR-PlaceOrder.charge",
            "type": "functional",
            "status": "met",
            "summary": "Charge twice",
        },
    )
    assert edit.status_code == 409
    assert "shoplite-checkout" in edit.json()["detail"]
    assert api.delete("/requirements/FR-PlaceOrder.charge").status_code == 409


def test_a_removed_step_retires_its_requirement(api):
    first = save(api)
    api.post("/specs/shoplite-checkout/approve", json={"revision": first["revision"]})
    edited = SHOPLITE.replace(
        "  number:  Orders -> WebApp     : return the order number\n", ""
    )
    second = save(api, edited)
    assert second["state"] == "draft"
    assert (
        api.post(
            "/specs/shoplite-checkout/approve", json={"revision": second["revision"]}
        ).json()["data"]["retired"]
        == 1
    )
    assert all_requirements(api)["FR-PlaceOrder.number"]["status"] == "retired"


def test_a_spec_with_errors_cannot_be_approved_and_has_no_document(api):
    broken = save(api, SHOPLITE.replace("Orders -> Payments", "Orders -> Bank"))
    assert broken["compiled"]["ok"] is False
    response = api.post(
        "/specs/shoplite-checkout/approve", json={"revision": broken["revision"]}
    )
    assert response.status_code == 422
    assert api.get("/specs/shoplite-checkout/document").status_code == 422


def test_an_id_written_by_hand_is_not_overwritten(api):
    api.put(
        "/requirements",
        json={
            "id": "can_retry",
            "type": "requirement",
            "status": "open",
            "summary": "Hand written",
        },
    )
    saved = save(api)
    response = api.post(
        "/specs/shoplite-checkout/approve", json={"revision": saved["revision"]}
    )
    assert response.status_code == 409
    assert "can_retry" in response.json()["detail"]
    assert all_requirements(api)["can_retry"]["summary"] == "Hand written"


def test_document_and_history(api):
    first = save(api)
    save(api, SHOPLITE + '\nquestion OQ9 "Is a gift card a card?"\n')
    history = api.get("/specs/shoplite-checkout/history").json()["data"]
    assert len(history) == 2 and all(item["ok"] for item in history)
    document = api.get(
        "/specs/shoplite-checkout/document", params={"revision": first["revision"]}
    ).json()["data"]
    markdown = document["markdown"]
    assert markdown.startswith("# ShopLite Checkout")
    assert (
        "| `FR-PlaceOrder.retry` | If the card is declined and the customer has payment attempts left, the Web App shall ask for another payment method. | Not met |"
        in markdown
    )
    assert (
        "**OQ2**: Should a timed-out charge be checked with the gateway before the order is failed? (after `FR-PlaceOrder.release_t`)"
        in markdown
    )
    assert "OQ9" not in markdown


def test_compile_returns_diagnostics_without_saving(api):
    response = api.post("/specs/compile", json={"source": 'actor U person "User"\n'})
    data = response.json()["data"]
    assert [d["code"] for d in data["diagnostics"]] == ["unused-actor"]
    assert api.get("/specs").json()["data"] == []


def test_draft_saves_a_reviewed_draft_and_needs_a_model(api, monkeypatch):
    from src.core import model as models
    from src.tests.test_flowspec_mcp import FIXED, ScriptedModel

    client = api
    monkeypatch.setattr(models, "provider_for", lambda configuration, *_, **__: None)
    response = client.post(
        "/specs/invites/draft", json={"summary": "Owners invite teammates."}
    )
    assert response.status_code == 409

    model = ScriptedModel([[], [], []])
    model_scope = []

    def provider(configuration, *_, **__):
        model_scope.append(configuration.workspace)
        return model

    monkeypatch.setattr(models, "provider_for", provider)
    response = client.post(
        "/specs/invites/draft", json={"summary": "Owners invite teammates."}
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["state"] == "draft" and data["source"].strip() == FIXED.strip()
    assert data["review"]["repairs"] == 1
    assert data["review_state"] == "reviewed"
    assert data["review"]["findings"] == []
    assert model_scope == ["one"]
    assert client.post("/specs/Bad_Id/draft", json={"summary": "x"}).status_code == 422


def test_a_draft_without_context_is_accepted_as_the_gateway_sends_it(api, monkeypatch):
    from src.core import model as models
    from src.tests.test_flowspec_mcp import ScriptedModel

    monkeypatch.setattr(
        models, "provider_for", lambda *_, **__: ScriptedModel([[], [], []])
    )
    response = api.post(
        "/specs/invites/draft",
        json={"summary": "Owners invite teammates.", "context": None},
    )
    assert response.status_code == 200, response.text


SHOPLITE_LOOK = """
look
  place Shop device "The customer's phone"
  place Ours room "Our services"
  place Outside cloud "Outside"
  actor Customer in Shop icon solar:user-bold-duotone
  actor WebApp in Shop screen phone
  actor Orders in Ours
  actor Inventory in Ours icon lucide:boxes
  actor Payments in Outside icon logos:stripe
  actor Mailer in Outside
  tone PlaceOrder.PaymentFailed bad
"""


def test_restyling_an_approved_spec_keeps_it_approved_and_changing_it_does_not(api):
    first = save(api)
    api.post("/specs/shoplite-checkout/approve", json={"revision": first["revision"]})
    before = all_requirements(api)

    styled = save(api, SHOPLITE + SHOPLITE_LOOK)
    assert styled["revision"] != first["revision"]
    assert styled["state"] == "approved"
    assert styled["approved_revision"] == styled["revision"]
    assert styled["compiled"]["look"]["actors"]["Payments"]["icon"] == "logos:stripe"
    assert all_requirements(api) == before

    changed = save(
        api,
        SHOPLITE.replace("charge the order total to the card", "charge the card")
        + SHOPLITE_LOOK,
    )
    assert changed["state"] == "draft"
    assert changed["approved_revision"] == styled["revision"]


def test_approving_a_revision_that_was_replaced_is_refused(api):
    first = save(api)
    edited = SHOPLITE.replace(
        "  number:  Orders -> WebApp     : return the order number\n", ""
    )
    second = save(api, edited)
    api.post("/specs/shoplite-checkout/approve", json={"revision": second["revision"]})

    stale = api.post(
        "/specs/shoplite-checkout/approve", json={"revision": first["revision"]}
    )

    assert stale.status_code == 409
    assert "no longer the current one" in stale.json()["detail"]
    spec = api.get("/specs/shoplite-checkout").json()["data"]
    assert spec["approved_revision"] == second["revision"]
    assert "FR-PlaceOrder.number" not in all_requirements(api)


def test_a_save_during_approval_waits_and_lands_as_a_new_draft(api, monkeypatch):
    import threading

    first = save(api)
    edited = SHOPLITE.replace(
        "  number:  Orders -> WebApp     : return the order number\n", ""
    )
    written = SQLRequirementsRepository.put
    saving = {}

    def put_while_someone_saves(self, scope, item):
        if "thread" not in saving:
            saving["thread"] = threading.Thread(
                target=lambda: saving.update(
                    response=api.put(
                        "/specs/shoplite-checkout", json={"source": edited}
                    )
                )
            )
            saving["thread"].start()
            saving["thread"].join(1.0)
            saving["finished_during_approval"] = not saving["thread"].is_alive()
        written(self, scope, item)

    monkeypatch.setattr(SQLRequirementsRepository, "put", put_while_someone_saves)
    approved = api.post(
        "/specs/shoplite-checkout/approve", json={"revision": first["revision"]}
    )
    saving["thread"].join(10)
    monkeypatch.setattr(SQLRequirementsRepository, "put", written)

    assert approved.status_code == 200, approved.text
    assert not saving["finished_during_approval"]
    assert saving["response"].status_code == 200
    spec = api.get("/specs/shoplite-checkout").json()["data"]
    assert spec["approved_revision"] == first["revision"]
    assert spec["current_revision"] == saving["response"].json()["data"]["revision"]
    assert spec["state"] == "draft"
    assert "FR-PlaceOrder.number" in all_requirements(api)


def test_the_document_is_the_revision_the_page_shows(api):
    first = save(api)
    api.post("/specs/shoplite-checkout/approve", json={"revision": first["revision"]})
    draft = save(api, SHOPLITE + '\nquestion OQ9 "Is a gift card a card?"\n')

    document = api.get("/specs/shoplite-checkout/document").json()["data"]

    assert document["revision"] == draft["revision"]
    assert "OQ9" in document["markdown"]


def test_a_link_to_an_earlier_revision_reads_that_revision(api):
    first = save(api)
    api.post("/specs/shoplite-checkout/approve", json={"revision": first["revision"]})
    save(api, SHOPLITE + '\nquestion OQ9 "Is a gift card a card?"\n')

    spec = api.get(
        "/specs/shoplite-checkout", params={"revision": first["revision"]}
    ).json()["data"]
    document = api.get(
        "/specs/shoplite-checkout/document", params={"revision": first["revision"]}
    ).json()["data"]

    assert spec["revision"] == first["revision"]
    assert "OQ9" not in spec["source"]
    assert document["revision"] == first["revision"]
    assert document["approved"] is True
    assert "OQ9" not in document["markdown"]
