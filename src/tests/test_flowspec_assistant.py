import json

import pytest

from src.tests.test_flowspec_api import SHOPLITE, api  # noqa: F401

FIVE = (
    SHOPLITE.replace("Order.attempts < 3", "Order.attempts < 5")
    .replace("at most 3 payments", "at most 5 payments")
    .replace(
        "answer charge = declined, declined, declined",
        "answer charge = declined, declined, declined, declined, declined",
    )
)


def call(name, **arguments):
    return {"id": f"call-{name}", "name": name, "arguments": json.dumps(arguments)}


def says(text, *calls):
    return {"content": text, "tool_calls": list(calls)}


class ToolModel:
    """Plays back each round of a tool conversation and each reader's findings."""

    def __init__(self, rounds, readers=()):
        self.rounds = list(rounds)
        self.readers = list(readers)
        self.seen = []
        self.prompts = []
        self.tools = []

    def ask_with_tools(self, messages, tools, *, purpose="tools", require=False):
        self.seen.append(json.loads(json.dumps(messages)))
        self.tools.append(tools)
        return self.rounds.pop(0)

    def generate_structured(self, prompt, schema, *, purpose="text"):
        self.prompts.append((purpose, prompt))
        answer = self.readers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return json.dumps({"findings": answer})


@pytest.fixture
def use(monkeypatch):
    from src.core import model as models

    def install(model):
        monkeypatch.setattr(models, "provider_for", lambda *_, **__: model)
        return model

    return install


def approved_shoplite(client):
    saved = client.put("/specs/shoplite-checkout", json={"source": SHOPLITE}).json()[
        "data"
    ]
    response = client.post(
        "/specs/shoplite-checkout/approve", json={"revision": saved["revision"]}
    )
    assert response.status_code == 200, response.text
    return saved["revision"]


def say(client, message):
    response = client.post(
        "/specs/shoplite-checkout/conversation", json={"message": message}
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["messages"]


def test_an_edit_is_reviewed_without_the_conversation_and_a_blocker_holds_approval(
    api, use
):
    approved_shoplite(api)
    use(ToolModel([says("Noted.")]))
    say(api, "Fraud signed off privately on raising the limit.")

    model = use(
        ToolModel(
            [
                says("", call("get_spec")),
                says(
                    "",
                    call("put_spec", source=FIVE, reason="Allow five payment tries"),
                ),
                says("", call("review_spec", request="Let customers try 5 cards")),
                says("One blocker: say what a sixth try does."),
            ],
            readers=[
                [],
                [
                    {
                        "type": "missing_branch",
                        "target": "can_retry",
                        "severity": "blocker",
                        "introduced": "by_change",
                        "text": "Nothing says what a sixth attempt does.",
                    }
                ],
                [],
            ],
        )
    )
    asked, answered = say(api, "Let customers try 5 cards")

    assert asked["role"] == "user"
    assert answered["body"] == "One blocker: say what a sixth try does."
    assert [block["type"] for block in answered["blocks"]] == [
        "step",
        "edit",
        "step",
        "proposal",
    ]
    edit, proposal = answered["blocks"][1], answered["blocks"][3]
    assert edit["ok"] is True and edit["passed"] == edit["scenarios"] == 6
    assert "-rule can_retry" in edit["diff"] and "+rule can_retry" in edit["diff"]
    assert proposal["blockers"] == 1
    assert "can_retry" in proposal["changes"]["changed"]

    history = model.seen[0]
    assert any("Fraud signed off privately" in m["content"] for m in history[1:])
    assert [purpose for purpose, _ in model.prompts] == ["spec-review"] * 3
    for _, prompt in model.prompts:
        assert "Let customers try 5 cards" in prompt
        assert "Fraud signed off privately" not in prompt
        assert "<before>" in prompt and "Order.attempts < 3" in prompt
        assert "Order.attempts < 5" in prompt

    revision = proposal["revision"]
    refused = api.post("/specs/shoplite-checkout/approve", json={"revision": revision})
    assert refused.status_code == 422
    assert "blocking" in refused.json()["detail"]

    resolved = api.post(
        "/specs/shoplite-checkout/findings/0",
        json={
            "revision": revision,
            "resolution": "contested",
            "note": "A sixth try is refused like the fourth was.",
        },
    )
    assert resolved.status_code == 200, resolved.text
    kept = resolved.json()["data"]["review"]["findings"][0]
    assert kept["resolution"] == "contested" and kept["resolved_by"] == "7"
    assert (
        api.post(
            "/specs/shoplite-checkout/approve", json={"revision": revision}
        ).status_code
        == 200
    )

    thread = api.get("/specs/shoplite-checkout/conversation").json()["data"]
    assert [m["role"] for m in thread] == ["user", "assistant", "user", "assistant"]
    assert thread[-1]["blocks"][-1]["type"] == "proposal"


def test_a_review_that_finds_nothing_leaves_approval_open(api, use):
    approved_shoplite(api)
    use(
        ToolModel(
            [
                says("", call("put_spec", source=FIVE, reason="Five tries")),
                says("", call("review_spec", request="Allow five tries")),
                says("Nothing found."),
            ],
            readers=[[], [], []],
        )
    )
    answered = say(api, "Allow five tries")[1]
    proposal = answered["blocks"][-1]
    assert proposal["type"] == "proposal" and proposal["findings"] == []
    response = api.post(
        "/specs/shoplite-checkout/approve", json={"revision": proposal["revision"]}
    )
    assert response.status_code == 200, response.text


def test_asking_ends_the_turn_with_the_choices(api, use):
    approved_shoplite(api)
    model = use(
        ToolModel(
            [
                says(
                    "PR 391 set three tries.",
                    call(
                        "ask_question",
                        question="Override the fraud decision?",
                        options=["Override", "Keep 3"],
                    ),
                ),
                says("never reached"),
            ]
        )
    )
    answered = say(api, "Allow five tries")[1]
    assert answered["body"] == "PR 391 set three tries."
    assert answered["blocks"] == [
        {
            "type": "question",
            "question": "Override the fraud decision?",
            "options": ["Override", "Keep 3"],
        }
    ]
    assert len(model.rounds) == 1


def test_a_bad_tool_call_is_reported_back_and_the_turn_goes_on(api, use):
    approved_shoplite(api)
    model = use(
        ToolModel(
            [
                says("", call("approve_spec")),
                says("", call("run_scenario", scenario="Nope")),
                says("", call("run_scenario", scenario="HappyPath")),
                says("It pays on the first try."),
            ]
        )
    )
    answered = say(api, "Show me the happy path")[1]
    assert [b["ok"] for b in answered["blocks"] if b["type"] == "step"] == [
        False,
        False,
        True,
    ]
    play = next(b for b in answered["blocks"] if b["type"] == "play")
    assert play["scenario"] == "HappyPath"
    tool_replies = [m for m in model.seen[-1] if m["role"] == "tool"]
    assert "Unknown tool approve_spec" in tool_replies[0]["content"]
    assert "HappyPath" in tool_replies[1]["content"]
    assert json.loads(tool_replies[2]["content"])["outcome"] == "Paid"


def test_undo_returns_the_spec_to_an_earlier_revision(api):
    first = approved_shoplite(api)
    api.put("/specs/shoplite-checkout", json={"source": FIVE})
    response = api.post("/specs/shoplite-checkout/revert", json={"revision": first})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["revision"] == first and data["state"] == "approved"


def test_the_assistant_needs_a_model_that_can_use_tools(api, use, monkeypatch):
    from src.core import model as models

    monkeypatch.setattr(models, "provider_for", lambda *_, **__: None)
    response = api.post(
        "/specs/shoplite-checkout/conversation", json={"message": "hello"}
    )
    assert response.status_code == 409

    use(object())
    response = api.post(
        "/specs/shoplite-checkout/conversation", json={"message": "hello"}
    )
    assert response.status_code == 409
    assert "cannot use tools" in response.json()["detail"]


def test_evidence_lines_cannot_be_rewritten(api, use):
    first = approved_shoplite(api)
    forged = FIVE.replace(
        '"e2e/checkout.spec: declined three times"  failed',
        '"e2e/checkout.spec: declined three times"  passed',
    )
    use(
        ToolModel(
            [
                says("", call("put_spec", source=forged, reason="Five tries")),
                says("I could not change the evidence."),
            ]
        )
    )
    answered = say(api, "Allow five tries")[1]
    assert answered["blocks"][0]["ok"] is False
    assert "verify lines" in answered["blocks"][0]["label"]
    current = api.get("/specs/shoplite-checkout").json()["data"]
    assert current["revision"] == first


def test_a_change_review_can_only_name_what_the_change_touched(api, use):
    approved_shoplite(api)
    reworded = SHOPLITE.replace(
        '"Card numbers are never stored, only the gateway token."',
        '"Card numbers are never stored; only the gateway token is kept."',
    )
    model = use(
        ToolModel(
            [
                says("", call("put_spec", source=reworded, reason="Reword")),
                says("", call("review_spec", request="Reword token_only")),
                says("Nothing to fix."),
            ],
            readers=[
                [],
                [
                    {
                        "type": "missing_branch",
                        "target": "signed_in_only",
                        "severity": "major",
                        "introduced": "by_change",
                        "text": "A signed-out customer has no failure path.",
                    }
                ],
                [],
            ],
        )
    )
    proposal = say(api, "Reword token_only")[1]["blocks"][-1]
    assert proposal["findings"] == []
    for _, prompt in model.prompts:
        assert "- token_only:" in prompt
        assert "- signed_in_only:" not in prompt
    stored = api.get("/specs/shoplite-checkout").json()["data"]["review"]
    assert stored["rejected"] == 1


def test_later_turns_carry_the_question_but_not_a_replay_of_actions(api, use):
    approved_shoplite(api)
    use(
        ToolModel(
            [
                says("", call("run_scenario", scenario="HappyPath")),
                says(
                    "PR 391 set three tries.",
                    call(
                        "ask_question",
                        question="Override the fraud decision?",
                        options=["Override", "Keep 3"],
                    ),
                ),
            ]
        )
    )
    say(api, "Allow five tries")
    model = use(ToolModel([says("Understood.")]))
    say(api, "Override")
    earlier = [m["content"] for m in model.seen[0][1:]]
    assert earlier[1].endswith("Override the fraud decision? Override / Keep 3")
    assert not any("Played" in text for text in earlier)


def test_a_gap_the_change_did_not_cause_is_kept_aside_and_never_blocks(api, use):
    approved_shoplite(api)
    use(
        ToolModel(
            [
                says("", call("put_spec", source=FIVE, reason="Five tries")),
                says("", call("review_spec", request="Allow five tries")),
                says("Nothing the change caused."),
            ],
            readers=[
                [],
                [
                    {
                        "type": "missing_branch",
                        "target": "FR-PlaceOrder.charge",
                        "severity": "blocker",
                        "introduced": "already_there",
                        "text": "A charge that is approved after the timeout is not handled.",
                    }
                ],
                [],
            ],
        )
    )
    proposal = say(api, "Allow five tries")[1]["blocks"][-1]
    assert proposal["findings"] == [] and proposal["blockers"] == 0
    assert [f["target"] for f in proposal["existing"]] == ["FR-PlaceOrder.charge"]
    response = api.post(
        "/specs/shoplite-checkout/approve", json={"revision": proposal["revision"]}
    )
    assert response.status_code == 200, response.text


def test_change_readers_are_given_the_scenario_results_as_facts(api, use):
    approved_shoplite(api)
    model = use(
        ToolModel(
            [
                says("", call("put_spec", source=FIVE, reason="Five tries")),
                says("", call("review_spec", request="Allow five tries")),
                says("Done."),
            ],
            readers=[[], [], []],
        )
    )
    say(api, "Allow five tries")
    for _, prompt in model.prompts:
        assert "- ThreeDeclines: passes, ends PaymentFailed" in prompt
        assert "Stock.reserved == 0 held" in prompt


def test_a_reader_that_cannot_answer_is_named_and_the_turn_finishes(api, use):
    from src.llms.errors import LLMError

    approved_shoplite(api)
    use(
        ToolModel(
            [
                says("", call("put_spec", source=FIVE, reason="Five tries")),
                says("", call("review_spec", request="Allow five tries")),
                says("One reader could not answer."),
            ],
            readers=[LLMError("Invalid spec-review output"), [], []],
        )
    )
    answered = say(api, "Allow five tries")[1]
    proposal = answered["blocks"][-1]
    assert proposal["unread"] == ["comprehension"]
    assert answered["body"] == "One reader could not answer."


def test_attachments_reach_the_model_and_stay_with_the_conversation(api, use):
    approved_shoplite(api)
    model = use(ToolModel([says("Read it."), says("Still have it.")]))
    attachments = [
        {"type": "reference", "target": "ThreeDeclines"},
        {
            "type": "file",
            "name": "fraud-signoff.md",
            "content": "Fraud signed off on five card attempts per order.",
        },
    ]
    response = api.post(
        "/specs/shoplite-checkout/conversation",
        json={"message": "Use the sign-off", "attachments": attachments},
    )
    assert response.status_code == 200, response.text
    asked = response.json()["data"]["messages"][0]
    assert asked["attachments"] == attachments
    sent = model.seen[0][-1]["content"]
    assert "They point at: ThreeDeclines." in sent
    assert '<attachment name="fraud-signoff.md">' in sent
    assert "five card attempts" in sent

    say(api, "And now?")
    replayed = [m["content"] for m in model.seen[1] if m["role"] == "user"]
    assert "five card attempts" in replayed[0]


def test_an_attachment_of_an_unknown_type_is_refused(api, use):
    approved_shoplite(api)
    use(ToolModel([]))
    response = api.post(
        "/specs/shoplite-checkout/conversation",
        json={"message": "Hi", "attachments": [{"type": "url", "target": "x"}]},
    )
    assert response.status_code == 422
    assert api.get("/specs/shoplite-checkout/conversation").json()["data"] == []


def test_a_failed_answer_stays_in_the_spec_conversation_with_its_error(api, use):
    approved_shoplite(api)

    class Down:
        def ask_with_tools(self, *args, **kwargs):
            raise RuntimeError("The model provider timed out")

    use(Down())
    response = api.post(
        "/specs/shoplite-checkout/conversation",
        json={"message": "What are these findings?"},
    )
    assert response.status_code == 200, response.text
    asked, answered = response.json()["data"]["messages"]
    assert answered["status"] == "failed"
    assert answered["error"] == "The model provider timed out"
    thread = api.get("/specs/shoplite-checkout/conversation").json()["data"]
    assert [(m["role"], m["body"], m["status"]) for m in thread] == [
        ("user", "What are these findings?", "succeeded"),
        ("assistant", "", "failed"),
    ]


def test_the_spec_assistant_is_the_shared_assistant_in_the_requirements_area(api, use):
    approved_shoplite(api)
    model = use(ToolModel([says("Hello.")]))
    say(api, "Hi")
    system = model.seen[0][0]["content"]
    assert system.startswith("You are SourceAnt's assistant.")
    assert "# Where you are: Requirements" in system
    assert "You are working on the spec 'shoplite-checkout'" in system
    assert '<reference name="flowspec">' in system
    names = [tool["function"]["name"] for tool in model.tools[0]]
    assert names[:9] == [
        "get_spec",
        "run_scenario",
        "put_spec",
        "review_spec",
        "search_code",
        "read_source",
        "traverse_code",
        "link_code",
        "ask_question",
    ]


def _shipped_contexts() -> dict[str, bytes]:
    from importlib import import_module
    from pathlib import Path

    from src.core.conversations import CONTEXTS

    files = sorted(Path(CONTEXTS).glob("*.md"))
    if files:
        return {path.name: path.read_bytes() for path in files}
    prefix = "core/conversations/contexts/"
    return {
        name.removeprefix(prefix): value
        for name, value in import_module("src._compiled_resources").resources().items()
        if name.startswith(prefix)
    }


def test_every_shipped_context_reads_strictly():
    from agents import parse

    from src.core.flowspec.assistant import NAMES

    shipped = _shipped_contexts()
    assert shipped
    for name, text in shipped.items():
        context = parse(text.decode("utf-8"))
        assert name == f"{context.app}.{context.type}.md"
    spec = parse(shipped["requirements.spec.md"].decode("utf-8"))
    assert set(spec.tools) <= NAMES


def test_a_compiled_build_reads_its_context_from_the_bundled_resources(
    tmp_path, monkeypatch
):
    import sys
    import types

    from src.core import conversations

    shipped = _shipped_contexts()["requirements.spec.md"]
    bundle = types.ModuleType("src._compiled_resources")
    bundle.resources = lambda: {
        "core/conversations/contexts/requirements.spec.md": shipped
    }
    monkeypatch.setitem(sys.modules, "src._compiled_resources", bundle)
    monkeypatch.setattr(conversations, "CONTEXTS", tmp_path)

    context = conversations.context("requirements", "spec")

    assert (context.app, context.type) == ("requirements", "spec")
