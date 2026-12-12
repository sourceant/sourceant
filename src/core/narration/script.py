"""What a narrator says over each beat of a scenario film, written by a model.

A beat is the film's unit: the title, then one per event of the run. The model
is given what each beat shows and writes one spoken line for it. The answer is
checked against the run, so a line cannot skip a beat, invent one, or say a
check went the other way.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, create_model

from src.utils.logger import logger

SPOKEN = ("step", "blocked", "decision", "answer", "goto", "end", "stop")
MAX_WORDS = 45


class ScriptError(ValueError):
    pass


def _actor(compiled: dict, actor_id: str | None) -> dict:
    for actor in compiled.get("actors", []):
        if actor["id"] == actor_id:
            return {
                "name": actor["name"],
                "type": actor["type"],
                "role": actor.get("role") or "",
            }
    return {"name": actor_id or "", "type": "", "role": ""}


def _step(compiled: dict, flow: str, name: str | None) -> dict:
    for one in compiled.get("flows", []):
        if one["id"] == flow:
            for step in one.get("steps", []):
                if step["name"] == name:
                    return step
    return {}


def _requirement(compiled: dict, flow: str, step: str | None) -> str:
    for requirement in compiled.get("requirements", []):
        if (
            requirement.get("type") == "functional"
            and requirement.get("flow") == flow
            and requirement.get("step") == step
        ):
            return requirement["text"]
    return ""


def _ending(body: list[dict], outcome: str) -> str:
    for node in body:
        if node.get("type") == "end" and node.get("target") == outcome:
            return node.get("text") or ""
        found = _ending(node.get("body") or [], outcome)
        if found:
            return found
    return ""


def _rule(compiled: dict, rule_id: str) -> str:
    for one in [*compiled.get("rules", []), *compiled.get("policies", [])]:
        if one["id"] == rule_id:
            return one.get("text") or rule_id
    return rule_id


def beats(compiled: dict, run: dict) -> list[dict[str, Any]]:
    """The beats of one run's film, each with what it shows, keyed as the film keys them."""
    flow_id = run["flow"]
    flow = next((one for one in compiled.get("flows", []) if one["id"] == flow_id), {})
    scenario = next(
        (one for one in compiled.get("scenarios", []) if one["id"] == run["scenario"]),
        {},
    )
    found: list[dict[str, Any]] = [
        {
            "key": "title",
            "type": "title",
            "scenario": scenario.get("title") or run["scenario"],
            "trigger": flow.get("trigger") or "",
        }
    ]
    last_receiver = None
    for index, event in enumerate(run.get("trace", [])):
        event_type = event.get("type")
        if event_type not in SPOKEN:
            continue
        beat: dict[str, Any] = {"key": f"e{index}", "type": event_type}
        if event_type in ("step", "blocked"):
            step = _step(compiled, flow_id, event.get("step"))
            beat["from"] = _actor(compiled, step.get("from"))
            beat["to"] = _actor(compiled, step.get("to"))
            beat["action"] = step.get("action") or event.get("step")
            beat["requirement"] = _requirement(compiled, flow_id, event.get("step"))
            said = (
                compiled.get("look", {})
                .get("say", {})
                .get(f"{flow_id}.{event.get('step')}")
            )
            if said:
                beat["note"] = said
            if event_type == "blocked":
                beat["failed"] = [
                    _rule(compiled, one["id"])
                    for one in [
                        *(event.get("rules") or []),
                        *(event.get("policies") or []),
                    ]
                    if one.get("value") is False
                ]
            last_receiver = step.get("to")
        elif event_type == "decision":
            beat["checked_by"] = _actor(compiled, last_receiver)["name"]
            beat["question"] = event.get("label") or event.get("expression")
            beat["answer"] = "yes" if event.get("value") else "no"
        elif event_type == "answer":
            step = _step(compiled, flow_id, event.get("step"))
            beat["answered_by"] = _actor(compiled, step.get("to"))["name"]
            beat["answer"] = event.get("answer")
        elif event_type == "goto":
            step = _step(compiled, flow_id, event.get("step"))
            beat["back_to"] = step.get("action") or event.get("step")
            beat["by"] = _actor(compiled, step.get("from"))["name"]
        elif event_type == "end":
            beat["outcome"] = event.get("outcome")
            beat["meaning"] = _ending(
                flow.get("body") or [], event.get("outcome") or ""
            )
        elif event_type == "stop":
            beat["reason"] = event.get("reason") or ""
        found.append(beat)
    return found


def _schema(keys: list[str]) -> type[BaseModel]:
    line = create_model(
        "Line",
        key=(
            Literal[tuple(keys)],
            Field(description="The beat this line is spoken over"),
        ),
        text=(str, Field(min_length=1, description="What the narrator says")),
        states_answer=(
            str | None,
            Field(
                default=None,
                description="For a decision or answer beat, the answer the line states, as given in the beat; otherwise null",
            ),
        ),
    )
    return create_model("Script", lines=(list[line], ...))


PROMPT = """You are writing the narration for a short animated film of one scenario of a software specification. The film shows people and systems passing messages; a narrator speaks over each beat.

Write exactly one spoken line for every beat below, in order, keyed by the beat's key.

How the lines should sound:
- Spoken English for the ear, present tense, like someone explaining the scenario to a colleague. One or two short sentences, at most {max_words} words.
- Say what happens and who does it, using the names as a person would say them. Do not read out identifiers, field paths, requirement wording such as "shall", or labels from the screen.
- A decision beat is a check. Ask it as a real question, then give its answer, in a way that makes clear which way it went.
- An answer beat is someone replying. Say who replied and what they said.
- The lines follow on from each other, so do not repeat what the previous line said, and do not announce what comes next; the next beat says it.
- Say only what the beat contains. Add nothing that is not there.
- For decision and answer beats, also return states_answer: the answer your line states, exactly as the beat gives it.

Specification: {system}

Beats (JSON):
{beats}
"""


def write(model, compiled: dict, run: dict) -> list[dict[str, str]]:
    """One checked line per beat of the run's film, in film order."""
    shown = beats(compiled, run)
    keys = [beat["key"] for beat in shown]
    schema = _schema(keys)
    system = (compiled.get("system") or {}).get("name") or ""
    prompt = PROMPT.format(
        max_words=MAX_WORDS, system=system, beats=json.dumps(shown, indent=1)
    )
    try:
        written = model.generate_structured(prompt, schema, purpose="narration")
        answer = schema.model_validate_json(written)
    except (ValidationError, ValueError) as error:
        raise ScriptError(
            f"The narration the model wrote was not usable: {error}"
        ) from error
    return check(shown, [line.model_dump() for line in answer.lines])


def check(
    shown: list[dict[str, Any]], lines: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """The lines in film order, or ScriptError naming what is wrong with them."""
    by_key: dict[str, dict[str, Any]] = {}
    for line in lines:
        if line["key"] in by_key:
            raise ScriptError(f"The narration has two lines for beat {line['key']}")
        by_key[line["key"]] = line
    missing = [beat["key"] for beat in shown if beat["key"] not in by_key]
    if missing:
        raise ScriptError(f"The narration has no line for beats {', '.join(missing)}")
    ordered = []
    for beat in shown:
        line = by_key[beat["key"]]
        text = " ".join(line["text"].split())
        if len(text.split()) > MAX_WORDS:
            raise ScriptError(
                f"The line for beat {beat['key']} is longer than {MAX_WORDS} words"
            )
        if any(mark in text for mark in "{}<>"):
            raise ScriptError(f"The line for beat {beat['key']} has markup in it")
        if beat["type"] in ("decision", "answer"):
            stated = str(line.get("states_answer") or "").strip().lower()
            if stated != str(beat["answer"]).strip().lower():
                raise ScriptError(
                    f"The line for beat {beat['key']} states {stated or 'no answer'}, but the run answered {beat['answer']}"
                )
        ordered.append({"key": beat["key"], "text": text})
    logger.info(f"Narration written for {len(ordered)} beats")
    return ordered
