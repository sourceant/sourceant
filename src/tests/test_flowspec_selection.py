import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from src.core.flowspec.selection import SpecRequirementSelector
from src.core.flowspec.service import approve
from src.core.flowspec.store import SQLSpecRepository
from src.core.requirements import RequirementSelection, SQLRequirementsRepository
from src.core.scope import Scope
from src.plugins.builtin.code_reviewer.context import requirements_section

SHOPLITE = (
    Path(__file__).parent / "fixtures/flowspec/conformance/cases/shoplite-checkout.flow"
)
SCOPE = Scope.from_mapping({"workspace": "one"})


class Answer:
    def __init__(self, ids):
        self.ids = ids
        self.prompts = []

    def generate_structured(self, prompt, schema, *, purpose="text"):
        self.prompts.append(prompt)
        return json.dumps(
            {"requirements": [{"id": i, "reason": "changed"} for i in self.ids]}
        )


class Nothing:
    def select(self, selection):
        return ()


@pytest.fixture
def stores(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'select.db'}")
    requirements = SQLRequirementsRepository(engine, create_schema=True)
    specs = SQLSpecRepository(engine, create_schema=True)
    yield requirements, specs
    engine.dispose()


def approved(requirements, specs):
    saved = specs.save(SCOPE, "shoplite", SHOPLITE.read_text(), "7")
    approve(specs, requirements, SCOPE, "shoplite", saved["revision"], "7")


def select(requirements, specs, model, diff="+ charge(card)"):
    selector = SpecRequirementSelector(
        Nothing(), specs, requirements, lambda scope: model
    )
    return selector.select(
        RequirementSelection(scope=SCOPE, title="Retry charges", diff=diff)
    )


def test_a_change_is_held_to_the_spec_requirements_it_touches(stores):
    requirements, specs = stores
    approved(requirements, specs)
    model = Answer(["FR-PlaceOrder.charge", "can_retry"])
    chosen = select(requirements, specs, model)
    assert [item.id for item in chosen] == ["FR-PlaceOrder.charge", "can_retry"]
    assert "FR-PlaceOrder.charge: The Order Service shall charge" in model.prompts[0]

    class Known:
        requirements = chosen
        requirement_groups = {}

    section = requirements_section(Known)
    assert "- FR-PlaceOrder.charge (" in section
    assert "  Enforces: can_retry" in section


def test_a_change_touching_no_requirement_adds_none(stores):
    requirements, specs = stores
    approved(requirements, specs)
    assert select(requirements, specs, Answer([])) == ()


def test_an_invented_id_is_refused(stores):
    requirements, specs = stores
    approved(requirements, specs)
    assert select(requirements, specs, Answer(["FR-PlaceOrder.invented"])) == ()


def test_drafts_and_empty_diffs_ask_no_model(stores):
    requirements, specs = stores
    specs.save(SCOPE, "shoplite", SHOPLITE.read_text(), "7")
    model = Answer(["FR-PlaceOrder.charge"])
    assert select(requirements, specs, model) == ()
    approved(requirements, specs)
    assert select(requirements, specs, model, diff="") == ()
    assert model.prompts == []
