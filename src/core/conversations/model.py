from __future__ import annotations

import json

from agents import Message, Reply, ToolCall, ToolSpec, arguments


def _wire(system: str, messages: list[Message]) -> list[dict]:
    out: list[dict] = [{"role": "system", "content": system}]
    for message in messages:
        if message.tool_results:
            out.extend(
                {
                    "role": "tool",
                    "tool_call_id": result.call_id,
                    "content": result.content,
                }
                for result in message.tool_results
            )
            continue
        if message.raw is not None:
            out.append(message.raw)
            continue
        entry: dict = {"role": message.role, "content": message.text}
        if message.tool_calls:
            entry["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": call.arguments.get("__invalid_json__")
                        or json.dumps(call.arguments),
                    },
                }
                for call in message.tool_calls
            ]
        out.append(entry)
    return out


class CoreModel:
    """A workspace's model, asked the way the `agents` loop asks."""

    def __init__(self, model, purpose: str) -> None:
        if not hasattr(model, "ask_with_tools"):
            raise ValueError("This workspace's model cannot use tools")
        self.model = model
        self.purpose = purpose

    def complete(
        self, system: str, messages: list[Message], tools: list[ToolSpec]
    ) -> Reply:
        answer = self.model.ask_with_tools(
            _wire(system, messages),
            [
                {
                    "type": "function",
                    "function": {
                        "name": spec.name,
                        "description": spec.description,
                        "parameters": spec.parameters,
                    },
                }
                for spec in tools
            ],
            purpose=self.purpose,
            require=False,
        )
        return Reply(
            text=answer.get("content") or "",
            tool_calls=[
                ToolCall(call["id"], call["name"], arguments(call.get("arguments")))
                for call in answer.get("tool_calls") or ()
            ],
            raw=answer.get("assistant_message"),
        )
