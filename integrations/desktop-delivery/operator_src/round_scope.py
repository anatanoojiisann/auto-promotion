"""Targets and board scope are per plan, independent of platform quotas."""

DEFAULT_GOAL = 8
ACCOUNT_GOALS = (DEFAULT_GOAL, 9)


def account_goal(plan, account_id=None):
    goal = plan.get("draft_goal", DEFAULT_GOAL)
    if type(goal) is not int or goal not in ACCOUNT_GOALS:
        raise ValueError("Expected 8 or 9 drafts per account")
    overrides = plan.get("account_goals", {})
    if not isinstance(overrides, dict) or any(
        aid not in plan.get("accounts", []) or type(value) is not int or value not in (5, 8, 9)
        for aid, value in overrides.items()
    ):
        raise ValueError("Invalid per-account goals")
    if account_id is not None:
        goal = overrides.get(account_id, goal)
    return goal


def board_args(q):
    from continuation import value

    p = value(q, "plan", {})
    args = {"planning_date": q.day}
    if p.get("carry_round"):
        ids = set(p["carry_round"]["items"])
        ids.update(
            r[0]
            for r in q.db.execute(
                "SELECT json_extract(v,'$.item_id') FROM settings WHERE k LIKE 'staged:%' AND json_valid(v) AND json_type(v,'$.item_id')='text'"
            )
        )
        args.update(carry_items=sorted(ids))
    return args
