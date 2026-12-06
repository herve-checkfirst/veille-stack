"""Minimal Meilisearch client, shared by the connectors.

Uses urllib rather than the official SDK: the surface needed here is three
endpoints, and a dependency-free script is one less thing to keep current on
the server.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request

from schema import (
    FILTERABLE_ATTRIBUTES,
    INDEX_NAME,
    PRIMARY_KEY,
    SEARCHABLE_ATTRIBUTES,
    SORTABLE_ATTRIBUTES,
)

log = logging.getLogger(__name__)


class MeiliError(RuntimeError):
    pass


class MeiliClient:
    def __init__(self, url: str, key: str, timeout: int = 60):
        self.url = url.rstrip("/")
        self.key = key
        self.timeout = timeout

    def _request(self, method: str, path: str, payload=None) -> dict:
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            f"{self.url}{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.key}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read()
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:500]
            raise MeiliError(f"{method} {path} -> {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise MeiliError(f"{method} {path} unreachable: {exc.reason}") from exc

    def wait_until_ready(self, attempts: int = 30, delay: int = 2) -> None:
        """Block until Meilisearch answers, so a cold start is not a failure."""
        for attempt in range(1, attempts + 1):
            try:
                self._request("GET", "/health")
                return
            except MeiliError:
                if attempt == attempts:
                    raise
                log.info("waiting for Meilisearch (%d/%d)", attempt, attempts)
                time.sleep(delay)

    def ensure_index(self) -> None:
        """Create the index if absent and apply the shared settings.

        Settings are pushed on every run. It is idempotent, and it means a
        change to schema.py takes effect on the next sync rather than requiring
        a manual step someone will forget.
        """
        try:
            self._request("GET", f"/indexes/{INDEX_NAME}")
        except MeiliError:
            log.info("creating index %s", INDEX_NAME)
            task = self._request(
                "POST",
                "/indexes",
                {"uid": INDEX_NAME, "primaryKey": PRIMARY_KEY},
            )
            self.wait_for_task(task)

        task = self._request(
            "PATCH",
            f"/indexes/{INDEX_NAME}/settings",
            {
                "searchableAttributes": SEARCHABLE_ATTRIBUTES,
                "filterableAttributes": FILTERABLE_ATTRIBUTES,
                "sortableAttributes": SORTABLE_ATTRIBUTES,
            },
        )
        # Settings are applied asynchronously. Without this wait, the first run
        # on an empty instance filters on `source` (drop_missing) before it is
        # declared filterable, and Meilisearch answers 400.
        self.wait_for_task(task)

    def wait_for_task(self, task: dict, timeout: float = 60.0) -> None:
        """Block until an asynchronous Meilisearch task has finished."""
        uid = task.get("taskUid")
        if uid is None:
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self._request("GET", f"/tasks/{uid}").get("status")
            if status == "succeeded":
                return
            if status in ("failed", "canceled"):
                raise MeiliError(f"task {uid} {status}")
            time.sleep(0.2)
        raise MeiliError(f"task {uid} still pending after {timeout:.0f}s")

    def push(self, documents: list[dict], batch_size: int = 500) -> None:
        """Send documents in batches.

        Meilisearch upserts on the primary key, so re-pushing an unchanged
        document is harmless — the sync is idempotent and can run as often as
        you like.
        """
        for start in range(0, len(documents), batch_size):
            batch = documents[start : start + batch_size]
            self._request("POST", f"/indexes/{INDEX_NAME}/documents", batch)
            log.info("pushed %d documents", len(batch))

    def ids_where(self, source: str, field: str) -> set[str]:
        """Ids of `source` whose `field` is truthy.

        Lets a connector skip work it has already done on an earlier run. Reads only the id and the one field, so the cost is a filtered
        scan rather than pulling whole documents back.
        """
        found: set[str] = set()
        offset = 0
        while True:
            page = self._request(
                "POST",
                f"/indexes/{INDEX_NAME}/documents/fetch",
                {
                    "filter": f'source = "{source}"',
                    "fields": ["id", field],
                    "limit": 1000,
                    "offset": offset,
                },
            )
            results = page.get("results", [])
            if not results:
                break
            found.update(d["id"] for d in results if d.get(field))
            offset += len(results)
            if offset >= page.get("total", 0):
                break
        return found

    def drop_missing(self, source: str, seen_ids: set[str]) -> int:
        """Delete documents of `source` that no longer exist upstream.

        Without this, a bookmark deleted in Linkding stays searchable forever:
        pushing only updates and inserts, it never removes. Scoped by source so
        one connector cannot delete another's documents.
        """
        stale: list[str] = []
        offset = 0
        while True:
            page = self._request(
                "POST",
                f"/indexes/{INDEX_NAME}/documents/fetch",
                {
                    "filter": f'source = "{source}"',
                    "fields": ["id"],
                    "limit": 1000,
                    "offset": offset,
                },
            )
            results = page.get("results", [])
            if not results:
                break
            stale.extend(d["id"] for d in results if d["id"] not in seen_ids)
            offset += len(results)
            if offset >= page.get("total", 0):
                break

        if stale:
            log.info("removing %d document(s) gone from %s", len(stale), source)
            self._request(
                "POST", f"/indexes/{INDEX_NAME}/documents/delete-batch", stale
            )
        return len(stale)
