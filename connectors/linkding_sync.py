#!/usr/bin/env python3
"""Index Linkding bookmarks into Meilisearch.

The simpler of the two connectors, and deliberately the first: it proves the
whole chain — read, map, push, search — before the harder sources.

Run once:
    LINKDING_URL=http://linkding:9090 LINKDING_TOKEN=... \
    MEILI_URL=http://meilisearch:7700 MEILI_KEY=... \
    python3 linkding_sync.py --once

Run as a service (loops on SYNC_INTERVAL, default hourly):
    python3 linkding_sync.py

The Linkding token is generated per user in Settings > Integrations.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from meili import MeiliClient, MeiliError
from schema import make_document

SOURCE = "linkding"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("linkding")


def fetch_bookmarks(base_url: str, token: str, page_size: int = 100) -> list[dict]:
    """Page through GET /api/bookmarks/.

    Follows the `next` URL the API returns rather than incrementing an offset:
    if a bookmark is added mid-run, following `next` keeps the cursor coherent
    where a manual offset would skip or repeat a record.
    """
    url = f"{base_url.rstrip('/')}/api/bookmarks/?limit={page_size}"
    bookmarks: list[dict] = []
    expected = None

    while url:
        request = urllib.request.Request(
            url, headers={"Authorization": f"Token {token}"}
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                page = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:300]
            if exc.code == 401:
                raise SystemExit(
                    "Linkding rejected the token (401). Check LINKDING_TOKEN — "
                    "generate one in Settings > Integrations."
                ) from exc
            raise SystemExit(f"Linkding API error {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise SystemExit(
                f"Linkding unreachable at {base_url}: {exc.reason}"
            ) from exc

        # A 200 whose body has no `results` key is a broken response — a proxy
        # error page, a truncated body, a changed API shape — not the end of
        # pagination. Treating it as the end would hand a short list to
        # drop_missing, which would then delete every bookmark it did not see.
        if "results" not in page:
            raise SystemExit(
                "Linkding returned a 200 without a `results` key. Refusing to "
                "continue: a partial fetch would look like mass deletion."
            )

        bookmarks.extend(page["results"])
        expected = page.get("count")
        url = page.get("next")
        log.info("fetched %d/%s bookmarks", len(bookmarks), expected or "?")

    # The API reports the total up front, so a mismatch means pagination ended
    # early. Same reasoning as above: better to fail than to prune against an
    # incomplete picture.
    if expected is not None and len(bookmarks) != expected:
        raise SystemExit(
            f"Linkding reported {expected} bookmarks but pagination yielded "
            f"{len(bookmarks)}. Refusing to continue on a partial fetch."
        )

    return bookmarks


def to_document(bookmark: dict) -> dict:
    """Map a Linkding bookmark onto the shared document shape.

    Linkding carries two layers of text: what the user wrote (title,
    description, notes) and what it scraped from the page (website_title,
    website_description). The user's own words win when present — they are the
    reason the bookmark was kept — with the scraped values as fallback.
    """
    title = bookmark.get("title") or bookmark.get("website_title") or ""
    description = (
        bookmark.get("description") or bookmark.get("website_description") or ""
    )

    # Notes are free-form and often the most valuable text on a bookmark, so
    # they go into `content` where full-text search reaches them.
    content = bookmark.get("notes") or ""

    date_added = bookmark.get("date_added") or ""
    year = None
    if len(date_added) >= 4 and date_added[:4].isdigit():
        year = int(date_added[:4])

    return make_document(
        source=SOURCE,
        source_id=bookmark["id"],
        title=title,
        url=bookmark.get("url", ""),
        description=description,
        content=content,
        tags=bookmark.get("tag_names") or [],
        date=date_added,
        year=year,
        extra={
            # Kept as a filterable flag: "what have I saved but not read?" is a
            # question worth asking of the index.
            "unread": bool(bookmark.get("unread")),
            "archived": bool(bookmark.get("is_archived")),
        },
    )


def sync(linkding_url: str, token: str, meili: MeiliClient) -> int:
    bookmarks = fetch_bookmarks(linkding_url, token)
    if not bookmarks:
        log.warning("Linkding returned no bookmarks — nothing to index")
        return 0

    documents = [to_document(b) for b in bookmarks]
    meili.ensure_index()
    meili.push(documents)

    # Bookmarks deleted in Linkding must disappear from the index too; pushing
    # alone never removes anything.
    removed = meili.drop_missing(SOURCE, {d["id"] for d in documents})

    log.info("indexed %d bookmarks, removed %d stale", len(documents), removed)
    return len(documents)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--once", action="store_true", help="sync once and exit, rather than looping"
    )
    args = parser.parse_args()

    linkding_url = os.environ.get("LINKDING_URL", "http://linkding:9090")
    token = os.environ.get("LINKDING_TOKEN", "")
    meili_url = os.environ.get("MEILI_URL", "http://meilisearch:7700")
    meili_key = os.environ.get("MEILI_KEY", "")
    interval = int(os.environ.get("SYNC_INTERVAL", "3600"))

    if not token:
        log.error("LINKDING_TOKEN is not set (Settings > Integrations in Linkding)")
        return 1
    if not meili_key:
        log.error("MEILI_KEY is not set")
        return 1

    meili = MeiliClient(meili_url, meili_key)

    if args.once:
        try:
            sync(linkding_url, token, meili)
        except MeiliError as exc:
            log.error("Meilisearch: %s", exc)
            return 1
        return 0

    log.info("starting, syncing every %ds", interval)
    meili.wait_until_ready()

    while True:
        try:
            sync(linkding_url, token, meili)
        except SystemExit as exc:
            # A bad token or an unreachable host should not kill the service:
            # log it and retry, since the cause is usually fixed elsewhere.
            log.error("%s", exc)
        except MeiliError as exc:
            log.error("Meilisearch: %s", exc)
        except Exception:
            log.exception("unexpected failure, will retry")
        time.sleep(interval)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        # SIGINT/SIGTERM on `docker-compose restart`, `stop` and `down`.
        # Caught here rather than around the loop's sleep because the wait in
        # meili.wait_until_ready() runs before the loop is ever entered — and
        # that is exactly where a connector sits when a dependency is down.
        # KeyboardInterrupt derives from BaseException, so the `except
        # Exception` inside the loop never sees it.
        log.info("interrupted, shutting down")
        sys.exit(0)
