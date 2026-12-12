"""Searching, reading and tracing code, shared by every assistant that needs it.

A search tries the strongest source first and says which one answered: the
text of an indexed revision, then the names and paths in the code graph, then
the code host's own search. Every source is an interface a deployment fills,
so nothing here knows which host or index serves a repository.
"""

from __future__ import annotations

from dataclasses import asdict
from pathlib import PurePosixPath
from typing import Callable, Mapping

from src.core.code_index import (
    CodeGraphQuery,
    CodeGraphReader,
    CodeIndexReader,
    CodeSearch,
    CodeTraversal,
)
from src.core.scope import Scope

from .interfaces import CodeReader, Searcher
from .models import SearchQuery
from .terms import code_words

MAX_MATCHES = 12
MAX_LINES = 200
CHARACTER_LIMIT = 12_000
DIRECTIONS = ("inbound", "outbound", "both")


def source_page(path, revision, lines, start, count, character_limit=CHARACTER_LIMIT):
    """Numbered lines of one file, bounded by count and by characters."""
    if type(start) is not int or start < 1 or type(count) is not int or count < 1:
        raise ValueError("Source ranges must be positive integers")
    if not lines or start > len(lines):
        return {
            "error": "Source is unavailable or outside the size or line limits",
            "path": path,
            "revision": revision,
        }
    end = min(len(lines), start + count - 1)
    used = 0
    for number in range(start, end + 1):
        used += len(lines[number - 1]) + len(str(number)) + 3
        if used > character_limit:
            end = number - 1
            break
    if end < start:
        return {
            "error": "The requested line exceeds the source character limit",
            "path": path,
            "revision": revision,
        }
    return {
        "path": path,
        "revision": revision,
        "start_line": start,
        "end_line": end,
        "text": "\n".join(f"{n}: {lines[n - 1]}" for n in range(start, end + 1)),
        "total_lines": len(lines),
        "next_line": end + 1 if end < len(lines) else None,
        "partial": start > 1 or end < len(lines),
        "coverage": (
            "Only these source lines were read. "
            "Other paths and historical intent remain unexamined."
        ),
    }


def relative_path(path) -> str:
    if not isinstance(path, str) or not path or len(path) > 1000:
        raise ValueError("Supply a repository-relative file path")
    relative = PurePosixPath(path)
    if relative.is_absolute() or ".." in relative.parts or "\\" in path:
        raise ValueError("Supply a repository-relative file path")
    return path


def _words(value: str) -> set[str]:
    return set(code_words(value.replace("_", " ").replace("/", " ").replace(".", " ")))


def ranked_nodes(nodes, query: str, limit: int = MAX_MATCHES):
    """Graph nodes whose names, then paths, carry the words of a query."""
    terms = _words(query)
    ranked = []
    for node in nodes:
        name = str(node.properties.get("name", node.id))
        path = str(node.properties.get("file_path", ""))
        score = len(terms & _words(name + " " + node.id)) * 3
        score += len(terms & _words(path))
        if score:
            ranked.append((score, node))
    ranked.sort(key=lambda item: (-item[0], item[1].id))
    return [node for _, node in ranked[:limit]], len(ranked) > limit


class FirstReader:
    """The first reader that has the file; the reasons of those that had not."""

    def __init__(self, *readers: CodeReader | None) -> None:
        self.readers = [one for one in readers if one is not None]

    def read(self, scope: Scope, path: str) -> str | None:
        reasons = []
        for reader in self.readers:
            try:
                text = reader.read(scope, path)
            except LookupError as error:
                reasons.append(str(error))
                continue
            if text is not None:
                return text
        if reasons:
            raise LookupError("; ".join(reasons))
        return None


class CodeTools:
    """One set of repositories, each read through whichever sources serve it.

    `scopes` maps a repository's full name to the scope its index and readers
    know it by; a name outside it is refused, so an assistant reads no more
    than the conversation was given.
    """

    def __init__(
        self,
        scopes: Mapping[str, Scope],
        *,
        searcher: Searcher | None = None,
        reader: CodeReader | None = None,
        index: CodeIndexReader | None = None,
        host: Searcher | None = None,
        revision_of: Callable[[Scope], str | None] | None = None,
    ) -> None:
        self.scopes = dict(scopes)
        self.searcher = searcher
        self.reader = reader
        self.index = index
        self.host = host
        self.revision_of = revision_of

    def scope(self, repository) -> Scope:
        if repository not in self.scopes:
            listed = ", ".join(sorted(self.scopes)) or "none"
            raise LookupError(
                f"{repository} is not in this conversation's repositories: {listed}"
            )
        return self.scopes[repository]

    def _revision(self, scope: Scope) -> str | None:
        if self.revision_of is None:
            return scope.get("revision")
        return self.revision_of(scope)

    def search(self, repository: str, query: str, path_prefix: str = "") -> dict:
        scope = self.scope(repository)
        if not isinstance(query, str) or not query.strip() or len(query) > 300:
            raise ValueError("Supply a non-empty code query of at most 300 characters")
        prefix = relative_path(path_prefix) if path_prefix else ""
        terms = tuple(dict.fromkeys(code_words(query)))[:16]
        if self.searcher is not None and terms:
            revision = self._revision(scope)
            if revision or self.revision_of is None:
                found = self.searcher.search(
                    SearchQuery(
                        scope.extend({"revision": revision}) if revision else scope,
                        terms,
                        limit=MAX_MATCHES,
                    )
                )
                if found.unavailable is None:
                    return {
                        "repository": repository,
                        "source": "text",
                        "matches": [
                            {
                                "id": f"{match.path}:{match.start_line}",
                                "file_path": match.path,
                                "revision": match.revision,
                                "start_line": match.start_line,
                                "end_line": match.end_line,
                                "text": match.text,
                            }
                            for match in found.matches
                            if not prefix or match.path.startswith(prefix)
                        ],
                        "partial": found.truncated or bool(prefix),
                        "coverage": (
                            "Keyword matches from the indexed source revision. "
                            "Missing matches do not establish absence."
                        ),
                    }
        graph = self._graph(repository, scope, query, prefix)
        if graph is not None and (graph["matches"] or self.host is None):
            return graph
        if self.host is not None and terms:
            found = self.host.search(SearchQuery(scope, terms, limit=MAX_MATCHES))
            if found.unavailable is None:
                return {
                    "repository": repository,
                    "source": "host",
                    "matches": [
                        {"id": match.path, "file_path": match.path, "text": match.text}
                        for match in found.matches
                        if not prefix or match.path.startswith(prefix)
                    ],
                    "partial": found.truncated or bool(prefix),
                    "coverage": (
                        "The code host's search of its default branch, as it last "
                        "indexed it. Missing matches do not establish absence."
                    ),
                }
        if graph is not None:
            return graph
        raise LookupError(
            "No code search is available for this repository; read files by path"
        )

    def _graph(self, repository, scope, query, prefix) -> dict | None:
        if self.index is None:
            return None
        if isinstance(self.index, CodeGraphReader):
            found = self.index.graph(
                CodeGraphQuery(scope, include_tests=True, path_prefix=prefix)
            )
            nodes, partial = found.nodes, found.truncated
        else:
            found = self.index.search(CodeSearch(scope, limit=100))
            nodes, partial = found.nodes, found.has_more
            if prefix:
                nodes = tuple(
                    node
                    for node in nodes
                    if str(node.properties.get("file_path", "")).startswith(prefix)
                )
        matches, more = ranked_nodes(nodes, query)
        return {
            "repository": repository,
            "source": "graph",
            "matches": [
                {"id": node.id, "labels": sorted(node.labels), **dict(node.properties)}
                for node in matches
            ],
            "partial": partial or more,
            "indexed_nodes_examined": len(nodes),
            "coverage": (
                "Search of indexed names and paths, including tests. Read source "
                "for behavior; no match does not establish absence."
            ),
        }

    def read(
        self, repository: str, path: str, start_line: int = 1, line_count: int = 120
    ) -> dict:
        scope = self.scope(repository)
        path = relative_path(path)
        if type(line_count) is not int or not 1 <= line_count <= MAX_LINES:
            raise ValueError(f"line_count must be between 1 and {MAX_LINES}")
        if type(start_line) is not int or start_line < 1:
            raise ValueError("start_line must be a positive integer")
        if self.reader is None:
            raise LookupError("Source cannot be read here")
        revision = self._revision(scope)
        text = self.reader.read(
            scope.extend({"revision": revision}) if revision else scope, path
        )
        if text is None:
            raise LookupError(f"{path} is not a readable text file in {repository}")
        return {
            "repository": repository,
            **source_page(path, revision, text.splitlines(), start_line, line_count),
        }

    def trace(self, repository: str, node_ids, direction: str = "both") -> dict:
        scope = self.scope(repository)
        if (
            not isinstance(node_ids, list)
            or not 1 <= len(node_ids) <= 5
            or any(not isinstance(item, str) or not item for item in node_ids)
        ):
            raise ValueError("Supply between one and five indexed node IDs")
        if direction not in DIRECTIONS:
            raise ValueError(f"direction is one of {', '.join(DIRECTIONS)}")
        if self.index is None:
            raise LookupError("No code graph is kept for this repository")
        found = self.index.traverse(
            CodeTraversal(scope, tuple(node_ids), depth=1, direction=direction)
        )
        return {
            "nodes": [
                {"id": node.id, "labels": sorted(node.labels), **dict(node.properties)}
                for node in found.nodes
            ],
            "edges": [asdict(edge) for edge in found.edges],
            "partial": found.truncated,
            "coverage": (
                "One indexed hop; read the returned source locations "
                "before inferring behavior."
            ),
        }

    def run(self, name: str, args: Mapping, repository_key: str = "repository"):
        repository = args.get(repository_key)
        if name == "search_code":
            return self.search(
                repository, args.get("query", ""), args.get("path_prefix", "")
            )
        if name == "read_source":
            return self.read(
                repository,
                args.get("path"),
                args.get("start_line", 1),
                args.get("line_count", 120),
            )
        if name == "traverse_code":
            return self.trace(
                repository, args.get("node_ids"), args.get("direction", "both")
            )
        raise LookupError(f"There is no code tool named {name}")


def definitions(repository_key: str = "repository") -> list[dict]:
    """The code tools as name, description, parameters and required fields."""
    repository = {repository_key: {"type": "string", "description": "owner/name"}}
    return [
        {
            "name": "search_code",
            "description": (
                "Find code by identifiers, words or paths, including tests. Use short "
                "identifiers or path terms, then read_source for implementation and "
                "tests. Narrow path_prefix when results are partial. The answer says "
                "whether indexed text, the code graph or the code host answered."
            ),
            "parameters": {
                **repository,
                "query": {"type": "string"},
                "path_prefix": {"type": "string"},
            },
            "required": [repository_key, "query"],
        },
        {
            "name": "read_source",
            "description": (
                "Read bounded source lines of one file. Cite repository, revision, "
                "path and lines. Use next_line to continue; unexamined code and "
                "historical intent remain unknown."
            ),
            "parameters": {
                **repository,
                "path": {"type": "string"},
                "start_line": {"type": "integer", "minimum": 1},
                "line_count": {"type": "integer", "minimum": 1, "maximum": MAX_LINES},
            },
            "required": [repository_key, "path"],
        },
        {
            "name": "traverse_code",
            "description": (
                "Find callers and callees of indexed symbols to follow behavior "
                "across files. Returns graph relationships and source locations, "
                "not inferred architectural rules."
            ),
            "parameters": {
                **repository,
                "node_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 5,
                },
                "direction": {"type": "string", "enum": list(DIRECTIONS)},
            },
            "required": [repository_key, "node_ids"],
        },
    ]
