"""Opt-in account binding for the supplementary Facebook reader."""

import os


def enrolled(account_id: str) -> bool:
    configured = os.environ.get("AP_FACEBOOK_READER_ACCOUNT", "").strip()
    return bool(configured) and configured == account_id
