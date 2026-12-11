from typing import Protocol, runtime_checkable

from src.core.scope import Scope

from .models import SearchQuery, SearchResult


@runtime_checkable
class Searcher(Protocol):
    def search(self, query: SearchQuery) -> SearchResult: ...


@runtime_checkable
class CodeReader(Protocol):
    """One file of a repository, from wherever the repository is hosted.

    The scope names the repository, and a revision where one is wanted. None
    where the file does not exist or is not text; LookupError with the reason
    where the source cannot be reached at all.
    """

    def read(self, scope: Scope, path: str) -> str | None: ...
