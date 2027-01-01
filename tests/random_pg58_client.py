"""Reference client policy for seeded Random draws (rndpg58 helper, no test cases here).

The rules encoded below are the client half of ``rndpg58-contract.md``:

* a deliberate refresh sends ``refresh=true`` and adopts the seed the server returns,
* pagination and "back from the player" reuse the stored seed with ``refresh=false``,
* a failed or cancelled request never resets the stored seed or the page position,
* the walk stops only on ``has_more=false``, so a page stays full while results remain.

Keeping the policy in one module lets the contract suite assert it against both a
mocked HTTP transport and pages that a real PostgreSQL draw produced.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


class RandomWalkError(RuntimeError):
    """The server answered something the contract does not allow."""


class RandomWalkIncomplete(Exception):
    """The client gave up mid-walk; used to prove cancellation keeps the position."""


@dataclass
class Page:
    offset: int
    items: list[str]
    has_more: bool
    total_count: int | None
    seed: str | None


@dataclass
class RandomClient:
    """Seeded random walker: one draw session, stable pages, explicit refresh only."""

    fetch: Callable[[dict[str, Any]], dict[str, Any]]
    base_params: dict[str, Any] = field(default_factory=dict)
    limit: int = 50
    seed: str | None = None
    offset: int = 0
    pages: list[Page] = field(default_factory=list)
    errors: int = 0
    cancelled: bool = False

    def _params(self, *, refresh: bool) -> dict[str, Any]:
        params = {"sort": "random", "limit": self.limit, "offset": self.offset}
        params.update(self.base_params)
        if self.seed is not None and not refresh:
            params["seed"] = self.seed
        if refresh:
            params["refresh"] = "true"
        return params

    def refresh_draw(self) -> Page:
        """Deliberate "shuffle again": the only call allowed to send refresh=true."""
        self.offset = 0
        return self._draw(refresh=True)

    def next_page(self) -> Page:
        """Advance one page inside the current draw, reusing the stored seed."""
        self.offset += self.limit
        return self._draw(refresh=False)

    def resume(self) -> Page:
        """Back from the player: ask again for the page the user was looking at."""
        return self._draw(refresh=False)

    def _draw(self, *, refresh: bool) -> Page:
        payload = self.fetch(self._params(refresh=refresh))
        page = _page_from_payload(payload)
        if page.seed is not None:
            self.seed = page.seed
        self.pages.append(page)
        return page


def _page_from_payload(payload: dict[str, Any]) -> Page:
    items = [str(item["id"] if isinstance(item, dict) else item) for item in payload.get("items", [])]
    return Page(
        offset=int(payload.get("offset", 0)),
        items=items,
        has_more=bool(payload.get("has_more")),
        total_count=payload.get("total_count"),
        seed=payload.get("seed"),
    )


def walk_random_pages(
    client: RandomClient,
    *,
    first_is_seeded: bool,
    max_pages: int = 1000,
) -> list[Page]:
    """Page through one draw until has_more=false. Returns every page in order."""
    pages: list[Page] = []
    page = client.refresh_draw() if first_is_seeded else client.next_page()
    pages.append(page)
    while page.has_more:
        if len(pages) >= max_pages:
            raise RandomWalkError(f"walk exceeded {max_pages} pages")
        page = client.next_page()
        pages.append(page)
    return pages
