"""Order unbound, reviewed drafts. Never change copy, speaker, project or an existing task."""

import re
from collections import Counter

from review_queue import X_BRAND

AURAX = re.compile(
    r"(?<![a-z0-9])(?:aura\s*x(?:ailab)?(?![a-z0-9])|com\.insvideo\.app|(?:id)?6779545792\b)",
    re.I,
)
NS = re.compile(r"(?<![a-z0-9])(?:ns\s*candy|candy\s*yoga)(?![a-z0-9])", re.I)


def mention(text):
    matches = [
        brand for brand, pattern in (("aurax", AURAX), ("nscandy", NS)) if pattern.search(text)
    ]
    return "mixed" if len(matches) > 1 else matches[0] if matches else "conversation"


def confirmed_mix(row):
    """Native board totals include planned copy. Only use its confirmed breakdown."""
    total = row.get("confirmed")
    if total == 0:
        return dict(aurax=0, nscandy=0, conversation=0)
    ns = row.get("confirmed_website_mentions")
    ordinary = row.get("confirmed_conversation")
    if not all(type(n) is int and n >= 0 for n in (total, ns, ordinary)) or ns + ordinary > total:
        return None
    return dict(aurax=total - ns - ordinary, nscandy=ns, conversation=ordinary)


def phrases(text):
    tokens = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", text.casefold())
    return {" ".join(tokens[i : i + 6]) for i in range(len(tokens) - 5)}


def arrange(pools, limits, board, share=None, eligible=None):
    """Select one per account per round. Rebase on verified receipts every time."""
    pending = {aid: list(rows) for aid, rows in pools.items()}
    results = {aid: [] for aid in pools}
    mix, missing = Counter(), []
    actual_by_owner = {}
    for aid in pools:
        before = confirmed_mix(board.get(aid, {}))
        if before is None:
            missing.append(aid)
        else:
            mix.update(before)
            actual_by_owner[aid] = before
    actual = dict(mix) if not missing else None
    target = share if not missing else None
    sequence = []
    prior = {}
    for index in range(max(limits.values(), default=0)):
        turn = {}
        for aid, rows in pending.items():
            if index >= limits[aid] or len(results[aid]) != index:
                continue
            valid = [r for r in rows if eligible is None or eligible(r, index)]
            if valid:
                turn[aid] = valid
        # First determine the feasible mix for the entire wave. Give a
        # non-AuraX slot to the speaker furthest ahead of its share, so the
        # same account need not absorb every adjustment.
        if target is not None:
            choices = {a: {r["mention"] == "aurax" for r in rows} for a, rows in turn.items()}
            fixed = {a: next(iter(k)) for a, k in choices.items() if len(k) == 1}
            goal = int(target * (sum(mix.values()) + len(turn)) + 0.5) - mix["aurax"]

            def excess(a):
                base = actual_by_owner[a]
                n = sum(base.values()) + len(results[a])
                aura = base["aurax"] + sum(r["mention"] == "aurax" for r in results[a])
                return (aura - target * n, a)

            flexible = sorted((a for a in turn if a not in fixed), key=excess)
            take = max(0, goal - sum(fixed.values()))
            fixed.update({a: i < take for i, a in enumerate(flexible)})
            for a in turn:
                turn[a] = [r for r in turn[a] if (r["mention"] == "aurax") == fixed[a]]
        while turn:
            if target is None:
                aid = next(iter(turn))
            else:
                aim = target * (sum(mix.values()) + 1)
                aid = min(
                    turn,
                    key=lambda a: (
                        abs(mix["aurax"] + int(fixed[a]) - aim),
                        a != X_BRAND,
                        a,
                    ),
                )
            chosen = turn[aid][0]
            turn.pop(aid)
            pending[aid].remove(chosen)
            item = {k: v for k, v in chosen.items() if not k.startswith("_")}
            item["position"] = index + 1
            if index:
                item["starts_at"] = item["until"] = None
            marks = chosen.get("_phrases", set())
            hits = Counter(prior[p] for p in sorted(marks) if p in prior)
            if hits:
                item["similar_wording_to"] = hits.most_common(1)[0][0]
            for phrase in marks:
                prior[phrase] = item["root"]
            mix[item["mention"]] += 1
            results[aid].append(item)
            sequence.append(item)
    projected = dict(mix) if not missing else None
    return (
        results,
        sequence,
        dict(
            requested_share=share,
            applied=target is not None,
            missing_receipt_counts=missing,
            confirmed=actual,
            projection=projected,
            projected_aurax_share=(
                mix["aurax"] / sum(mix.values()) if not missing and sum(mix.values()) else None
            ),
            selected=dict(Counter(r["mention"] for r in sequence)),
            similar_wording=sum("similar_wording_to" in r for r in sequence),
        ),
    )
