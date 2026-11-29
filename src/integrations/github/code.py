"""GitHub as a code host: search and read a repository with one person's token."""

from __future__ import annotations

import httpx

from src.core.scope import Scope
from src.core.search import SearchMatch, SearchQuery, SearchResult
from src.core.topology.reading import contents_reader

API = "https://api.github.com"


def _matches(payload: dict, repository: str) -> tuple[SearchMatch, ...]:
    return tuple(
        SearchMatch(
            path=item["path"],
            revision="",
            start_line=0,
            end_line=0,
            text="\n...\n".join(
                match["fragment"]
                for match in item.get("text_matches", [])
                if match.get("property") == "content"
            ),
            repository=(item.get("repository") or {}).get("full_name", repository),
        )
        for item in payload.get("items", [])
    )


class GitHubCode:
    """A `Searcher` and a `CodeReader` over GitHub's API.

    Search covers a repository's default branch as GitHub last indexed it, so
    matches carry no line numbers or revision.
    """

    def __init__(self, token: str) -> None:
        self._token = token
        self._readers: dict[str, object] = {}

    def search(self, query: SearchQuery) -> SearchResult:
        repository = query.scope.get("repository")
        if not repository:
            return SearchResult(unavailable="GitHub search needs one repository")
        terms = " ".join(f'"{term.replace(chr(34), "")}"' for term in query.terms)
        try:
            response = httpx.get(
                f"{API}/search/code",
                params={"q": f"{terms} repo:{repository}", "per_page": query.limit},
                headers={
                    "Authorization": f"token {self._token}",
                    "Accept": "application/vnd.github.text-match+json",
                },
                timeout=20,
            )
        except httpx.HTTPError as error:
            return SearchResult(unavailable=f"GitHub search failed: {error}")
        if response.status_code != 200:
            return SearchResult(
                unavailable=f"GitHub search answered {response.status_code}"
            )
        payload = response.json()
        return SearchResult(
            matches=_matches(payload, repository),
            truncated=bool(payload.get("incomplete_results"))
            or payload.get("total_count", 0) > len(payload.get("items", [])),
        )

    def read(self, scope: Scope, path: str) -> str | None:
        repository = scope.get("repository")
        if not repository:
            raise LookupError("GitHub reads need a repository")
        revision = scope.get("revision") or ""
        key = f"{repository}@{revision}"
        if key not in self._readers:
            self._readers[key] = contents_reader(repository, self._token, revision)
        return self._readers[key](path)
