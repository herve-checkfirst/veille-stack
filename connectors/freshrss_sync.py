#!/usr/bin/env python3
"""Index FreshRSS articles into Meilisearch.

Uses the Google Reader compatible API rather than reading the database directly.
The API is the healthier coupling: it survives FreshRSS's internal schema
changes, whereas a direct SQL query breaks at the first upgrade. Direct SQL
would only be justified if the API proved too slow at volume.

Authentication is two-phase: POST credentials to ClientLogin, receive an Auth
token, then send it as a GoogleLogin header on every call.

The password is FreshRSS's **API password**, set per user in
Profile > API management. It is NOT the account password, and the API must be
enabled in Administration > Authentication first.

Run once:
    FRESHRSS_URL=http://freshrss FRESHRSS_USER=alice FRESHRSS_API_PASSWORD=... \
    MEILI_URL=http://meilisearch:7700 MEILI_KEY=... \
    python3 freshrss_sync.py --once

Run as a service (loops on SYNC_INTERVAL):
    python3 freshrss_sync.py
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from meili import MeiliClient, MeiliError
from schema import make_document

SOURCE = "freshrss"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("freshrss")

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


def strip_html(raw: str, limit: int = 20000) -> str:
    """Reduce an article body to plain text.

    Feed content is HTML, and indexing the markup would both bloat the index
    and pollute results with tag names. A regex is enough here: the goal is
    searchable text, not faithful rendering.

    Truncated because some feeds ship entire pages; 20k characters is far
    beyond what a search snippet needs.
    """
    if not raw:
        return ""
    text = _TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    text = _SPACE_RE.sub(" ", text).strip()
    return text[:limit]


def login(base_url: str, user: str, password: str) -> str:
    """Phase 1: exchange credentials for an Auth token."""
    url = f"{base_url.rstrip('/')}/api/greader.php/accounts/ClientLogin"
    data = urllib.parse.urlencode({"Email": user, "Passwd": password}).encode()
    request = urllib.request.Request(url, data=data, method="POST")

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read().decode(errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise SystemExit(
                "FreshRSS rejected the credentials. Check FRESHRSS_USER and "
                "FRESHRSS_API_PASSWORD — the password is the API password from "
                "Profile > API management, not the account password, and the "
                "API must be enabled in Administration > Authentication."
            ) from exc
        raise SystemExit(f"FreshRSS ClientLogin error {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"FreshRSS unreachable at {base_url}: {exc.reason}") from exc

    for line in body.splitlines():
        if line.startswith("Auth="):
            return line[len("Auth=") :].strip()

    raise SystemExit(
        "FreshRSS returned no Auth token. The API is likely disabled — enable "
        "it in Administration > Authentication."
    )


def fetch_articles(
    base_url: str, token: str, max_articles: int, batch: int = 100
) -> list[dict]:
    """Page through the reading list using the continuation cursor.

    The reading list holds every article FreshRSS knows about, read or not.
    `max_articles` bounds a first run against a large history — without it the
    initial sync could pull years of entries in one go.
    """
    endpoint = (
        f"{base_url.rstrip('/')}/api/greader.php/reader/api/0"
        "/stream/contents/reading-list"
    )
    articles: list[dict] = []
    continuation = None

    while len(articles) < max_articles:
        params = {"output": "json", "n": min(batch, max_articles - len(articles))}
        if continuation:
            params["c"] = continuation

        url = f"{endpoint}?{urllib.parse.urlencode(params)}"
        request = urllib.request.Request(
            url, headers={"Authorization": f"GoogleLogin auth={token}"}
        )

        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                page = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:300]
            raise SystemExit(f"FreshRSS API error {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise SystemExit(f"FreshRSS unreachable: {exc.reason}") from exc

        items = page.get("items", [])
        if not items:
            break

        articles.extend(items)
        log.info("fetched %d articles", len(articles))

        continuation = page.get("continuation")
        if not continuation:
            break

    return articles


def to_document(item: dict) -> dict:
    """Map a Google Reader item onto the shared document shape.

    The awkward parts of this format, all handled below:
    - ids look like `tag:google.com,2005:reader/item/000000000000abcd`
    - the body is under `summary.content` or `content.content` depending on feed
    - the link sits in a `canonical` list, not a plain field
    - `published` is a Unix timestamp, not ISO 8601
    """
    raw_id = item.get("id", "")
    # Keep the trailing segment only: the full tag URI is noise, and the
    # segment is stable per article.
    article_id = raw_id.rsplit("/", 1)[-1] if raw_id else ""

    # `or {}` rather than a .get default: the default only applies when the key
    # is ABSENT, and feeds legitimately ship "summary": null. Without this a
    # single such article raises AttributeError and kills the whole run, not
    # just that item.
    summary = item.get("summary") or {}
    body = summary.get("content") or (item.get("content") or {}).get("content", "")

    canonical = item.get("canonical") or []
    if canonical:
        url = canonical[0].get("href", "")
    else:
        url = (item.get("alternate") or [{}])[0].get("href", "")

    published = item.get("published") or 0
    date_iso = ""
    year = None
    if published:
        try:
            struct = time.gmtime(int(published))
            date_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", struct)
            year = struct.tm_year
        except (ValueError, OSError, OverflowError):
            # A malformed timestamp must not drop the article: index it undated.
            log.debug("unparseable timestamp %r on %s", published, article_id)

    # `origin` names the feed the article came from. Treated as the author,
    # since a feed rarely gives a real byline and the source publication is
    # what an analyst actually searches by.
    origin = item.get("origin", {}) or {}
    feed_title = origin.get("title", "")

    # Categories carry FreshRSS labels plus internal state markers
    # (`user/-/state/com.google/read`). Keep the labels, drop the machinery.
    tags = [
        c.rsplit("/", 1)[-1]
        for c in item.get("categories", [])
        if "/label/" in c
    ]

    return make_document(
        source=SOURCE,
        source_id=article_id,
        title=item.get("title", ""),
        url=url,
        description=feed_title,
        content=strip_html(body),
        tags=tags,
        author=feed_title,
        date=date_iso,
        year=year,
        extra={
            "unread": not any(
                c.endswith("state/com.google/read")
                for c in item.get("categories", [])
            ),
            "starred": any(
                c.endswith("state/com.google/starred")
                for c in item.get("categories", [])
            ),
        },
    )


def sync(base_url: str, user: str, password: str, meili: MeiliClient, cap: int) -> int:
    token = login(base_url, user, password)
    articles = fetch_articles(base_url, token, cap)
    if not articles:
        log.warning("FreshRSS returned no articles — nothing to index")
        return 0

    documents = [to_document(a) for a in articles]

    # An article whose id could not be parsed would collide on `freshrss-`.
    documents = [d for d in documents if d["id"] != f"{SOURCE}-"]

    meili.ensure_index()
    meili.push(documents)

    # Deliberately NOT calling drop_missing here: `max_articles` means a run
    # sees only the most recent slice of the reading list, so anything older
    # would look "missing" and be deleted on every sync. FreshRSS also expires
    # old articles by its own retention policy.
    log.info("indexed %d articles", len(documents))
    return len(documents)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="sync once and exit")
    args = parser.parse_args()

    base_url = os.environ.get("FRESHRSS_URL", "http://freshrss")
    user = os.environ.get("FRESHRSS_USER", "")
    password = os.environ.get("FRESHRSS_API_PASSWORD", "")
    meili_url = os.environ.get("MEILI_URL", "http://meilisearch:7700")
    meili_key = os.environ.get("MEILI_KEY", "")
    interval = int(os.environ.get("SYNC_INTERVAL", "3600"))
    cap = int(os.environ.get("MAX_ARTICLES", "2000"))

    if not user or not password:
        log.error(
            "FRESHRSS_USER and FRESHRSS_API_PASSWORD must be set "
            "(Profile > API management in FreshRSS)"
        )
        return 1
    if not meili_key:
        log.error("MEILI_KEY is not set")
        return 1

    meili = MeiliClient(meili_url, meili_key)

    if args.once:
        try:
            sync(base_url, user, password, meili, cap)
        except MeiliError as exc:
            log.error("Meilisearch: %s", exc)
            return 1
        return 0

    log.info("starting, syncing every %ds (max %d articles)", interval, cap)
    meili.wait_until_ready()

    while True:
        try:
            sync(base_url, user, password, meili, cap)
        except SystemExit as exc:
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
