"""Stable signatures of observations and exact visible discussions."""

import hashlib

from review_queue import dump, key


def observation_id(q, row):
    return hashlib.sha256(
        dump(
            [
                q.day,
                row["root"],
                row["url"],
                row["brand"],
                row["reader"],
                row["evidence"],
            ]
        ).encode()
    ).hexdigest()


def discussion(data):
    """Compare observed discussion content without volatile like, view and clock fields."""
    snapshot = set()
    target = key(data["url"]).split("#", 1)[1]
    for name in (
        "replies",
        "visible_replies",
        "comments",
        "articles",
        "threads",
        "candidates",
    ):
        items = data.get(name)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, str):
                item = {"text": item}
            if not isinstance(item, dict) or str(item.get("id")) == target:
                continue
            text = item.get("text") or item.get("body")
            if isinstance(text, str) and text.strip():
                snapshot.add(
                    (
                        str(item.get("id") or item.get("url") or ""),
                        str(item.get("author_id") or item.get("author") or ""),
                        " ".join(text.split()),
                    )
                )
    if not snapshot and isinstance(data.get("body_excerpt"), str) and data["body_excerpt"].strip():
        snapshot.add(("excerpt", "", " ".join(data["body_excerpt"].split())))
    return sorted(snapshot)
