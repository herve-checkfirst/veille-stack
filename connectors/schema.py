"""Shared document shape for every connector.

Both sources (Linkding bookmarks, FreshRSS articles) land in ONE Meilisearch
index, distinguished by the `source` field. One index means one query returns
bookmarks and articles together, and the interface filters by facet. One index
per source would force several queries and a hand-merge of the results, with no
way to rank across them.

The price is a common shape. A bookmark and an RSS article do not carry the
same fields, so each connector maps onto the shape
below. That mapping is the real work of a connector — the HTTP plumbing is
incidental.

Adding a source means writing another mapper onto this shape, not changing it.
"""

# Attributes Meilisearch searches, most important first. Order matters: it
# drives relevance ranking, so `title` beating `content` is a deliberate choice.
SEARCHABLE_ATTRIBUTES = [
    "title",
    "tags",
    "description",
    "content",
    "author",
    "url",
]

# Attributes usable as filters and facets. `source` is what lets the interface
# offer "bookmarks only" or "articles only".
#
# These MUST be declared before any query filters on them: Meilisearch refuses
# to filter on an undeclared attribute rather than silently returning nothing.
FILTERABLE_ATTRIBUTES = [
    "source",
    "tags",
    "year",
    "unread",
]

SORTABLE_ATTRIBUTES = [
    "date",
    "title",
]

INDEX_NAME = "knowledge"
PRIMARY_KEY = "id"


def make_document(
    *,
    source: str,
    source_id: str | int,
    title: str,
    url: str = "",
    description: str = "",
    content: str = "",
    tags: list[str] | None = None,
    author: str = "",
    date: str = "",
    year: int | None = None,
    extra: dict | None = None,
) -> dict:
    """Build one index document in the shared shape.

    The id is prefixed with the source (`linkding-42`) so that two sources
    numbering their records from 1 cannot collide and silently overwrite each
    other in the index.
    """
    document = {
        "id": f"{source}-{source_id}",
        "source": source,
        "title": title or "(untitled)",
        "url": url,
        "description": description,
        "content": content,
        "tags": tags or [],
        "author": author,
        "date": date,
        "year": year,
    }
    if extra:
        document.update(extra)
    return document
