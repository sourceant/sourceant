from dataclasses import asdict
from pathlib import Path
from threading import Lock
from typing import Any

from src.cli.index_commands import _excluded_paths
from src.core.code_index import CodeIndexWriter, CodeSearch
from src.core.code_index.interfaces import (
    CodeIndexDigestReader,
    PathScopedCodeIndexWriter,
)
from src.core.code_index.indexer import RepositoryIndexer
from src.core.environment import LOCAL


def add_index_tools(server, repositories, read_index):
    lock = Lock()

    @server.tool(
        name="get_index_status",
        description="Check whether a registered local repository has indexed files.",
        structured_output=True,
    )
    def get_index_status(repository: str) -> dict[str, Any]:
        entry = repositories.named(LOCAL, repository)
        result = read_index().search(
            CodeSearch(entry.scope, labels=frozenset({"File"}), limit=1)
        )
        return {
            "repository": entry.name,
            "indexed_files": result.total,
            "has_index": result.total > 0,
            "freshness": "unknown",
        }

    @server.tool(
        name="index_repository",
        description=(
            "Update the index of one registered local repository. Reparse changed "
            "files only. Returns after indexing completes; no source is uploaded."
        ),
        structured_output=True,
    )
    def index_repository(repository: str) -> dict[str, Any]:
        entry = repositories.named(LOCAL, repository)
        index = read_index()
        if not isinstance(index, CodeIndexWriter):
            raise ValueError("The configured index cannot be written to")
        if not isinstance(index, CodeIndexDigestReader) or not isinstance(
            index, PathScopedCodeIndexWriter
        ):
            raise ValueError(
                "The configured index does not support incremental updates"
            )
        if not lock.acquire(blocking=False):
            raise ValueError("An MCP index update is already running; retry later")
        try:
            result = RepositoryIndexer(index).index(
                entry.scope,
                Path(entry.path),
                update=True,
                excluded_paths=_excluded_paths(entry.name),
            )
        finally:
            lock.release()
        return {"repository": entry.name, "status": "complete", **asdict(result)}


def add_setup_tool(server, repositories, read_index, specs, model):
    """What a coding agent setting SourceAnt up still has to do, in order,
    each step with the command to run or the page the person must open."""
    import os

    from src.core.scope import Scope

    @server.tool(
        name="get_setup",
        description=(
            "Check how far SourceAnt is set up on this machine: whether a model is chosen, "
            "which repositories are added and indexed, and which specs exist. Each missing "
            "step says the command to run or the page to give the person. Call it first when "
            "asked to set SourceAnt up, and again after each step."
        ),
        structured_output=True,
    )
    def get_setup() -> dict[str, Any]:
        ui = os.getenv("SOURCEANT_UI_URL", "http://127.0.0.1:8930").rstrip("/")
        steps: list[dict[str, Any]] = []

        chosen = model() is not None
        steps.append(
            {
                "step": "model",
                "done": chosen,
                "next": (
                    None
                    if chosen
                    else (
                        f"Either give the person {ui}/settings to choose a model and enter "
                        "its key (never ask for the key yourself), or, to use their Claude "
                        "Code or Codex subscription, help them run a CLI to API proxy such "
                        "as CLIProxyAPI on this machine, let them sign in to it themselves, "
                        "then call use_model_endpoint with its address."
                    )
                ),
            }
        )

        added = []
        for entry in repositories.all(LOCAL):
            files = (
                read_index()
                .search(CodeSearch(entry.scope, labels=frozenset({"File"}), limit=1))
                .total
            )
            added.append({"repository": entry.name, "indexed_files": files})
        steps.append(
            {
                "step": "repository",
                "done": any(one["indexed_files"] for one in added),
                "repositories": added,
                "next": (
                    None
                    if any(one["indexed_files"] for one in added)
                    else (
                        "Run `sourceant repo add <path>` in a terminal for the repository the "
                        "person is working in."
                        if not added
                        else f"Call index_repository for {added[0]['repository']}."
                    )
                ),
            }
        )

        listed = specs.list(Scope.from_mapping({"workspace": LOCAL})) if specs else []
        steps.append(
            {
                "step": "spec",
                "done": bool(listed),
                "specs": len(listed),
                "next": (
                    None
                    if listed
                    else (
                        "Ask the person what the code should do, then call draft_spec and give "
                        "them the link it returns to read and approve."
                    )
                ),
            }
        )

        waiting = next((one for one in steps if not one["done"]), None)
        return {
            "ready": waiting is None,
            "steps": steps,
            "next": (
                waiting["next"]
                if waiting
                else (
                    f"Set up. Run `sourceant review` before opening a pull request, and see {ui}."
                )
            ),
        }


def _from_the_container(address: str) -> str:
    """A loopback address as the core can reach it.

    In a container, loopback is the container. The agent says how to reach
    the host in SOURCEANT_AGENT_URL, so a proxy named on 127.0.0.1 is asked
    for on that host instead."""
    import os
    from urllib.parse import urlsplit, urlunsplit

    agent = urlsplit(os.getenv("SOURCEANT_AGENT_URL", ""))
    named = urlsplit(address)
    if agent.hostname != "host.docker.internal" or named.hostname not in (
        "127.0.0.1",
        "localhost",
        "::1",
    ):
        return address
    netloc = "host.docker.internal" + (f":{named.port}" if named.port else "")
    return urlunsplit(named._replace(netloc=netloc))


def add_model_endpoint_tool(server):
    @server.tool(
        name="use_model_endpoint",
        description=(
            "Point SourceAnt at a model server on this machine, such as a CLI to API proxy "
            "that serves a Claude Code or Codex subscription. One small request is sent to "
            "check it answers; the model is saved only if it does. When the proxy needs an "
            "access key, have the person save it as the model key in SourceAnt's settings "
            "first; never ask for it or pass it yourself."
        ),
        structured_output=True,
    )
    def use_model_endpoint(model: str, base_url: str) -> dict[str, Any]:
        from src.core.model import catalogue
        from src.core.settings.definitions import USER, get
        from src.core.settings.resolver import _stored, set_value

        address = _from_the_container(base_url.rstrip("/"))
        key = str(_stored(get("model.api_key"), USER, LOCAL) or "")
        why = catalogue.refused(
            model, key or "local", address, attribution={"user": LOCAL}
        )
        if why is not None:
            return {"saved": False, "reason": why, "base_url": address}
        set_value(USER, LOCAL, "model.name", model)
        if not key:
            set_value(USER, LOCAL, "model.api_key", "local")
        set_value(USER, LOCAL, "model.base_url", address)
        return {"saved": True, "model": model, "base_url": address}
