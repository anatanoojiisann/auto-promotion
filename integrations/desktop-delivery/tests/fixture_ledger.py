"""Private plan controls for synthetic tests."""

import uuid

from continuation import put, value
from review_intake import Queue as Queue
from review_intake import parse_round as parse_round


def begin(q, owners, *, goal):
    """Create one selected plan in the private test database."""
    with q.db:
        q.db.execute("UPDATE plans SET selected=1 WHERE day=?", (q.day,))
        put(
            q,
            "plan",
            dict(
                day=q.day,
                accounts=sorted(set(owners)),
                brand="both",
                active=True,
                generation=uuid.uuid4().hex,
                draft_goal=goal,
            ),
        )


def enable(q, active):
    with q.db:
        q.db.execute("BEGIN IMMEDIATE")
        p = value(q, "plan")
        if not p:
            raise ValueError("No research plan")
        if (
            active
            and not q.db.execute(
                "SELECT 1 FROM plans WHERE selected=1 AND day=?", (q.day,)
            ).fetchone()
        ):
            raise ValueError("Another plan is selected")
        p.update(active=active, generation=uuid.uuid4().hex)
        if not active:
            q.db.execute("DELETE FROM work WHERE day=?", (q.day,))
        put(q, "plan", p)
