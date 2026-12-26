"""Validate the live native route before every handoff."""


def validate_route(routes, aid, pf, brand):
    r = next((v for v in routes["accounts"] if v["id"] == aid), None)
    defaults = routes["new_comment_defaults"]
    if (
        not r
        or r.get("platform") != pf
        or not r.get("resource")
        or brand not in routes["projects"]
        or not defaults.get("explicit_start")
        or not defaults.get("local_browser")
        or not defaults.get("single_account")
        or defaults.get("interval_seconds") != [1200, 4200]
        or set(defaults.get("quiet_zones", [])) != {"America/New_York", "America/Los_Angeles"}
        or defaults.get("actions", {}).get(pf) != ("reply" if pf == "x" else "comment")
        or brand == "nscandy"
        and aid in defaults.get("nscandy_excludes", [])
    ):
        raise ValueError("Unverified local route or policy")
