import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from src.api.routes import requirements, specs
from src.auth import get_current_user
from src.core.flowspec.assistant import SpecTools
from src.core.search import CodeTools
from src.core.flowspec.store import SQLSpecRepository
from src.core.requirements import (
    LinkedRequirementSelector,
    RequirementQuery,
    RequirementSelection,
    SQLRequirementsRepository,
)
from src.core.requirements.acceptance_sql import SQLAcceptanceRepository
from src.core.requirements.checking import (
    Check,
    Finding,
    check_change,
    remember,
    rendered,
)
from src.core.requirements.junit import outcomes
from src.core.scope import Scope
from src.integrations.github.github import GitHub
from src.models.code_review import CodeReviewSummary

FIXTURES = Path(__file__).parent / "fixtures" / "flowspec"
SHOPLITE = (FIXTURES / "conformance" / "cases" / "shoplite-checkout.flow").read_text()
JUNIT = (FIXTURES / "pytest-junit.xml").read_text()
SCOPE = Scope.from_mapping({"workspace": "one"})


@pytest.fixture
def stores(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'results.db'}")
    found = (
        SQLRequirementsRepository(engine, create_schema=True),
        SQLSpecRepository(engine, create_schema=True),
        SQLAcceptanceRepository(engine, create_schema=True),
    )
    yield found
    engine.dispose()


@pytest.fixture
def api(stores, monkeypatch):
    store, spec_store, acceptance = stores
    app = FastAPI()
    app.include_router(requirements.router, prefix="/requirements")
    app.include_router(specs.router, prefix="/specs")
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": 7,
        "scope": {"workspace_id": "one"},
    }
    app.dependency_overrides[requirements.get_requirements] = lambda: store
    app.dependency_overrides[requirements.get_acceptance] = lambda: acceptance
    app.dependency_overrides[specs.get_specs] = lambda: spec_store
    app.dependency_overrides[specs.optional_acceptance] = lambda: acceptance
    monkeypatch.setattr(requirements, "connected_names", lambda user: [])
    monkeypatch.setattr(requirements, "grouping", lambda: None)
    with TestClient(app) as client:
        saved = client.put("/specs/shoplite-checkout", json={"source": SHOPLITE})
        approved = client.post(
            "/specs/shoplite-checkout/approve",
            json={"revision": saved.json()["data"]["revision"]},
        )
        assert approved.status_code == 200, approved.text
        yield client


def statuses(client):
    data = client.get("/specs/shoplite-checkout").json()["data"]["compiled"]
    return {item["id"]: item for item in data["requirements"]}, data["summary"]


def test_a_junit_report_counts_only_tests_that_name_a_requirement():
    assert outcomes(JUNIT) == [
        {
            "requirement_id": "FR-PlaceOrder.charge",
            "outcome": "passed",
            "tests": ["test_shop::test_charges_the_card"],
        },
        {
            "requirement_id": "FR-PlaceOrder.decline",
            "outcome": "failed",
            "tests": ["test_shop::test_declined_card_is_refused"],
        },
        {
            "requirement_id": "can_retry",
            "outcome": "passed",
            "tests": ["test_shop::test_retry_limit[can_retry]"],
        },
    ]


def test_ci_results_replace_the_compiled_status(api):
    before, counts = statuses(api)
    simulated = next(
        key
        for key, item in before.items()
        if item["status"] == "simulated" and item["type"] == "functional"
    )
    met = "FR-PlaceOrder.charge"
    assert before[met]["status"] == "met"

    response = api.post(
        "/requirements/results",
        json={
            "source_ref": "https://ci.example/runs/41",
            "revision": "abc123",
            "results": [
                {"requirement_id": simulated, "outcome": "passed", "tests": ["t::a"]},
                {"requirement_id": met, "outcome": "failed", "tests": ["t::b"]},
                {
                    "requirement_id": "FR-Nowhere.x",
                    "outcome": "passed",
                    "tests": ["t::c"],
                },
            ],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {
        "recorded": [simulated, met],
        "unknown": ["FR-Nowhere.x"],
    }

    after, recounted = statuses(api)
    assert after[simulated]["status"] == "met"
    assert after[simulated]["compiled_status"] == "simulated"
    assert after[simulated]["results"]["test"]["outcome"] == "passed"
    assert after[met]["status"] == "not_met"
    assert recounted["met"] == counts["met"]
    assert recounted["simulated"] == counts["simulated"] - 1
    assert recounted["not_met"] == counts["not_met"] + 1


def test_a_later_passing_run_supersedes_a_failure(api):
    for outcome in ("failed", "passed"):
        api.post(
            "/requirements/results",
            json={
                "source_ref": f"https://ci.example/runs/{outcome}",
                "results": [
                    {
                        "requirement_id": "FR-PlaceOrder.charge",
                        "outcome": outcome,
                        "tests": ["t::charge"],
                    }
                ],
            },
        )
    after, _ = statuses(api)
    assert after["FR-PlaceOrder.charge"]["status"] == "met"
    assert after["FR-PlaceOrder.charge"]["results"]["test"]["outcome"] == "passed"


class Judge:
    def __init__(self, answer):
        self.answer = answer
        self.prompts = []

    def generate_structured(self, prompt, schema, purpose=""):
        self.prompts.append((prompt, schema, purpose))
        return json.dumps(self.answer)


def approved_requirement(store, requirement_id):
    return store.search(
        RequirementQuery(scope=SCOPE, ids=frozenset({requirement_id}))
    ).items[0]


def test_review_links_the_code_and_records_a_broken_requirement(api, stores):
    store, _, acceptance = stores
    charge = approved_requirement(store, "FR-PlaceOrder.charge")
    judge = Judge(
        {
            "requirements": [
                {
                    "id": "FR-PlaceOrder.charge",
                    "verdict": "breaks",
                    "files": ["src/orders/checkout.py"],
                    "reason": "`gateway.charge(total)` now runs twice on retry.",
                }
            ]
        }
    )
    diff = "diff --git a/src/orders/checkout.py b/src/orders/checkout.py\n+gateway.charge(total)\n"
    checks = check_change(
        judge,
        [(SCOPE, charge)],
        title="Retry charges",
        description="",
        diff=diff,
        paths=["src/orders/checkout.py", "README.md"],
        findings=[Finding("src/orders/checkout.py", 1, "Charges twice")],
    )
    assert [(one.verdict, one.files) for one in checks] == [
        ("breaks", ("src/orders/checkout.py",))
    ]
    prompt, schema, purpose = judge.prompts[0]
    assert purpose == "requirement-check"
    assert "src/orders/checkout.py:1: Charges twice" in prompt
    with pytest.raises(ValueError):
        schema.model_validate(
            {
                "requirements": [
                    {
                        "id": "FR-Invented.x",
                        "verdict": "holds",
                        "files": [],
                        "reason": "",
                    }
                ]
            }
        )

    remember(
        checks,
        store,
        acceptance,
        repository="acme/shop",
        source_ref="https://github.com/acme/shop/pull/9",
        revision="def456",
    )

    later = LinkedRequirementSelector(store).select(
        RequirementSelection(scope=SCOPE, paths=("src/orders/checkout.py",))
    )
    assert [item.id for item in later] == ["FR-PlaceOrder.charge"]

    after, _ = statuses(api)
    charge_now = after["FR-PlaceOrder.charge"]
    assert charge_now["status"] == "not_met"
    assert charge_now["results"]["review"]["outcome"] == "failed"
    assert charge_now["code"] == [
        {
            "type": "code",
            "path": "src/orders/checkout.py",
            "repository": "acme/shop",
            "source_ref": "https://github.com/acme/shop/pull/9",
        }
    ]

    section = rendered(checks)
    assert "❌ Breaks **FR-PlaceOrder.charge**" in section
    body = GitHub.__new__(GitHub)._format_summary(
        CodeReviewSummary(
            overview="One issue.",
            minor_suggestions=[],
            critical_issues=[],
            requirements=section,
        )
    )
    assert "### 📋 Requirements" in body


def test_a_change_touching_no_requirement_records_nothing(stores):
    store, _, acceptance = stores
    assert (
        check_change(
            Judge({"requirements": []}),
            [],
            title="",
            description="",
            diff="+x\n",
            paths=["a.py"],
        )
        == []
    )


def test_the_assistant_reads_and_links_code_in_connected_repositories(api, stores):
    store, spec_store, _ = stores
    files = {
        "src/orders/checkout.py": "def place(order):\n    gateway.charge(order.total)\n"
    }
    tools = SpecTools(
        spec_store,
        SCOPE,
        "shoplite-checkout",
        "7",
        model=None,
        code=CodeTools(
            {"acme/shop": Scope.from_mapping({"repository": "acme/shop"})},
            reader=Files(files),
        ),
        requirements=store,
    )

    read = json.loads(
        tools.run(
            "read_source",
            json.dumps({"repository": "acme/shop", "path": "src/orders/checkout.py"}),
        )
    )
    assert read["text"] == "1: def place(order):\n2:     gateway.charge(order.total)"

    outside = json.loads(
        tools.run("read_source", json.dumps({"repository": "evil/other", "path": "x"}))
    )
    assert "not in this conversation's repositories" in outside["error"]

    searched = json.loads(
        tools.run(
            "search_code", json.dumps({"repository": "acme/shop", "query": "charge"})
        )
    )
    assert "read files by path" in searched["error"]

    linked = json.loads(
        tools.run(
            "link_code",
            json.dumps(
                {
                    "requirement": "FR-PlaceOrder.charge",
                    "repository": "acme/shop",
                    "path": "src/orders/checkout.py",
                }
            ),
        )
    )
    assert linked == {"linked": "FR-PlaceOrder.charge:code:src/orders/checkout.py"}
    spec = json.loads(tools.run("get_spec", "{}"))
    charge = next(
        item for item in spec["requirements"] if item["id"] == "FR-PlaceOrder.charge"
    )
    assert charge["code"] == ["acme/shop:src/orders/checkout.py"]
    assert spec["repositories"] == ["acme/shop"]
    assert [block["label"] for block in tools.blocks if block["type"] == "step"][
        -2:
    ] == [
        "Linked FR-PlaceOrder.charge to acme/shop/src/orders/checkout.py",
        "Read ShopLite Checkout",
    ]


def test_a_link_only_selects_its_requirement_for_changes_in_its_repository(api, stores):
    store, _, acceptance = stores
    charge = approved_requirement(store, "FR-PlaceOrder.charge")
    remember(
        [Check(charge, SCOPE, "holds", ("src/checkout.py",), "Charges once.")],
        store,
        acceptance,
        repository="acme/shop",
        source_ref="https://github.com/acme/shop/pull/3",
        revision="1",
    )
    selector = LinkedRequirementSelector(store)

    def chosen(repository):
        return [
            item.id
            for item in selector.select(
                RequirementSelection(
                    scope=SCOPE, paths=("src/checkout.py",), repository=repository
                )
            )
        ]

    assert chosen("acme/shop") == ["FR-PlaceOrder.charge"]
    assert chosen("acme/admin") == []


class Files:
    def __init__(self, files):
        self.files = files

    def read(self, scope, path):
        return self.files.get(path)
