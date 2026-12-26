"""The public entry point must be inert without an explicitly configured host."""

import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from operations import cli, operate, validate
from site_config import load_config, require_local_service


class Registration(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.folder = Path(d.name)
        self.config = self.folder / "local.json"

    def mapping(self, roles, **more):
        text = json.dumps(
            dict(roles=roles, service_root=str(self.folder), data_root=str(self.folder), **more)
        )
        self.config.write_text(text, encoding="utf-8")
        return load_config(self.config)

    def test_no_default_session_or_fallback_server(self):
        with patch("site_config.CONFIG", {}):
            self.assertRaises(ValueError, require_local_service)
        with patch("site_config.CONFIG", self.mapping({"x_reader_a": "synthetic-a"})):
            self.assertRaises(ValueError, require_local_service)

    def test_roles_must_be_unique_and_known(self):
        for m in (
            {},
            {"unspecified": "synthetic-a"},
            {"x_brand": "synthetic-a", "ig_primary": "synthetic-a"},
        ):
            with self.assertRaises(ValueError):
                self.mapping(m)

    def test_facebook_route_belongs_to_configuration(self):
        roles = {"fb_primary": "synthetic-fb"}
        with self.assertRaises(ValueError):
            self.mapping(roles)
        self.assertEqual(
            self.mapping(roles, instances={"fb_primary": "local-fixture"})["roles"], roles
        )

    def test_status_does_not_create_or_upgrade_a_foreign_database(self):
        args = cli().parse_args(["delivery-status", "--round", "2026-12-19"])
        db = self.folder / "other.db"
        self.assertRaises(ValueError, asyncio.run, operate(args, database=db))
        self.assertFalse(db.exists())
        sqlite3.connect(db).close()
        with self.assertRaises(ValueError):
            asyncio.run(operate(args, database=db))
        self.assertEqual(db.read_bytes(), b"")

    def test_retired_routes_cannot_be_selected(self):
        ops = next(a for a in cli()._actions if a.dest == "op").choices
        self.assertFalse(
            set(ops)
            & {
                "stage-first",
                "stage-next",
                "reviewed-set",
                "start-reviewed",
                "start",
                "release-elapsed-start",
            }
        )
        for args in (
            ["delivery-start", "--tasks", "one", "--digest", "digest"],
            ["delivery-resume", "--tasks", "extra", "--digest", "digest", "--live"],
            ["delivery-retime", "--digest", "digest", "--live"],
            ["delivery-stop", "--digest", "digest", "--worker-token", "other", "--live"],
        ):
            self.assertRaises(
                ValueError, validate, cli().parse_args([*args, "--round", "2026-12-19"])
            )
