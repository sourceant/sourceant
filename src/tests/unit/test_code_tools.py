import json
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from src.core.code_index import CodeEdge, CodeNode, InMemoryCodeIndex
from src.core.context import DefaultContextProvider
from src.core.mcp.server import create_mcp_server
from src.core.scope import Scope
from src.core.search import (
    CodeTools,
    FirstReader,
    SearchMatch,
    SearchResult,
)

REPO = Scope.from_mapping({"provider": "github", "repository": "acme/shop"})
GITHUB_SEARCH = json.loads(
    (
        Path(__file__).parents[1] / "fixtures" / "flowspec" / "github-code-search.json"
    ).read_text()
)


def graph():
    index = InMemoryCodeIndex()
    for node in (
        CodeNode(
            "file:orders/checkout.py",
            frozenset({"File"}),
            {"file_path": "orders/checkout.py"},
        ),
        CodeNode(
            "function:charge_order",
            frozenset({"Function"}),
            {
                "name": "charge_order",
                "file_path": "orders/checkout.py",
                "start_line": 3,
            },
        ),
        CodeNode(
            "function:refund",
            frozenset({"Function"}),
            {"name": "refund", "file_path": "orders/refunds.py", "start_line": 1},
        ),
    ):
        index.put_node(REPO, node)
    index.put_edge(
        REPO,
        CodeEdge("calls", "function:refund", "function:charge_order", "CALLS"),
    )
    return index


class Text:
    def __init__(self, result):
        self.result = result
        self.queries = []

    def search(self, query):
        self.queries.append(query)
        return self.result


class Files:
    def __init__(self, files=None, reason=None):
        self.files = files or {}
        self.reason = reason

    def read(self, scope, path):
        if self.reason:
            raise LookupError(self.reason)
        return self.files.get(path)


def test_indexed_text_answers_first_at_the_indexed_revision():
    text = Text(
        SearchResult(
            matches=(
                SearchMatch("orders/checkout.py", "abc", 3, 3, "def charge_order():"),
            )
        )
    )
    tools = CodeTools(
        {"acme/shop": REPO},
        searcher=text,
        index=graph(),
        revision_of=lambda scope: "abc",
    )
    found = tools.search("acme/shop", "chargeOrder")
    assert found["source"] == "text"
    assert found["matches"][0]["id"] == "orders/checkout.py:3"
    assert text.queries[0].scope.get("revision") == "abc"
    assert text.queries[0].terms == ("charge", "order")


def test_the_graph_ranks_names_over_paths_when_text_is_not_indexed():
    text = Text(SearchResult(unavailable="not indexed"))
    tools = CodeTools({"acme/shop": REPO}, searcher=text, index=graph())
    found = tools.search("acme/shop", "charge order")
    assert found["source"] == "graph"
    assert [one["id"] for one in found["matches"]] == ["function:charge_order"]

    traced = tools.trace("acme/shop", ["function:charge_order"], "inbound")
    assert {node["id"] for node in traced["nodes"]} == {
        "function:charge_order",
        "function:refund",
    }


def test_the_code_host_answers_where_no_index_knows_the_words(monkeypatch):
    from src.integrations.github import code

    class Answered:
        status_code = 200

        def json(self):
            return GITHUB_SEARCH

    monkeypatch.setattr(code.httpx, "get", lambda url, **options: Answered())
    tools = CodeTools({"acme/shop": REPO}, index=graph(), host=code.GitHubCode("t"))
    found = tools.search("acme/shop", "requirement_selector")
    assert found["source"] == "host"
    assert (
        found["matches"][0]["file_path"]
        == "src/plugins/builtin/code_reviewer/context.py"
    )


def test_only_the_conversations_repositories_are_searched_or_read():
    tools = CodeTools({"acme/shop": REPO}, index=graph(), reader=Files({"a.py": "x"}))
    with pytest.raises(LookupError):
        tools.search("other/private", "charge")
    with pytest.raises(ValueError):
        tools.read("acme/shop", "../secret")
    with pytest.raises(ValueError):
        tools.read("acme/shop", "a.py", line_count=201)


def test_a_reader_without_the_file_falls_through_to_the_next():
    reader = FirstReader(
        Files(reason="This index has no source snapshot"),
        Files({"orders/checkout.py": "import x\ndef charge_order():\n    pass\n"}),
    )
    tools = CodeTools({"acme/shop": REPO}, reader=reader)
    page = tools.read("acme/shop", "orders/checkout.py", 2, 1)
    assert page["text"] == "2: def charge_order():"
    assert page["next_line"] == 3

    with pytest.raises(LookupError, match="no source snapshot"):
        CodeTools(
            {"acme/shop": REPO}, reader=FirstReader(Files(reason="no source snapshot"))
        ).read("acme/shop", "orders/checkout.py")


@pytest.mark.asyncio
async def test_mcp_search_code_ranks_symbols_by_the_words_of_a_query():
    index = graph()
    server = create_mcp_server(DefaultContextProvider(code=index), code=index)
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool(
            "search_code",
            {
                "scope": {"provider": "github", "repository": "acme/shop"},
                "query": "chargeOrder",
            },
        )
    assert result.isError is False
    assert [node["id"] for node in result.structuredContent["nodes"]] == [
        "function:charge_order"
    ]
    assert result.structuredContent["partial"] is False
