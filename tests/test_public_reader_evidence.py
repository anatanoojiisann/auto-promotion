"""Portable reader fixtures. No saved account, real post or browser is used."""

import os
import shutil
import subprocess
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from auto_promotion import (
    facebook_reading,
    fx_public,
    original_fields,
    post_binding,
    post_metadata_worker,
)
from auto_promotion import reel_metadata_worker as parser
from auto_promotion.core import Conflict

ACCOUNT = "sample-reader"
TARGET = "https://www.facebook.com/demo/posts/pfbidABCDEFGHIJKLMNOPQRST"
ALIAS = "/demo/posts/pfbidTSRQPONMLKJIHGFEDCBA"
CANONICAL = "https://www.facebook.com/demo/posts/123"
BODY = "Caption describing the example and the composition in enough detail."


def fixture():
    reply = dict(
        text="Reader\nGood idea\nReply",
        links=[dict(href="https://www.facebook.com" + ALIAS + "?comment_id=67")],
    )
    story = dict(
        post="123",
        authors=["Demo"],
        actors=["42"],
        clocks=[1704067200],
        messages=[BODY],
        links=[ALIAS],
        feedback_count=1,
        totals=[1],
    )
    root = dict(
        text="Demo\n2024年1月1日08:00\n" + BODY + "\n" + reply["text"],
        links=[
            dict(text="Demo", href="https://www.facebook.com/demo"),
            dict(text="1天", href="https://www.facebook.com" + ALIAS),
            dict(text="Original", href=TARGET),
            *reply["links"],
        ],
    )
    native = dict(
        account_id=ACCOUNT,
        url=TARGET,
        observed_at=1704153600,
        read_state="observed",
        identity_observed_at=1704153599,
        body_excerpt=root["text"],
        articles=[root, reply],
        post_story=dict(stories=[story], dialogs=1),
        external_interactions=0,
    )
    public = dict(
        account_id=ACCOUNT,
        target=TARGET,
        source="yt-dlp",
        review_only=True,
        external_interactions=0,
        diagnostics=dict(revision="post-v1", page_ids=["123"], og=CANONICAL),
        post=dict(permalink_id="123"),
    )
    return native, public


@patch.dict(os.environ, AP_FACEBOOK_READER_ACCOUNT=ACCOUNT)
class Evidence(unittest.TestCase):
    def test_fx_public_opt_in_respects_persisted_stop(self):
        fresh = SimpleNamespace(one=lambda *_: None)
        stopped = SimpleNamespace(one=lambda *_: {"value": "0"})
        with patch.dict(os.environ, AP_ENABLE_FX_PUBLIC="1"):
            self.assertEqual(fx_public.setting(fresh, fx_public.SWITCH), 1)
            self.assertEqual(fx_public.setting(fresh, fx_public.BACKOFF), 0)
            self.assertEqual(fx_public.setting(stopped, fx_public.SWITCH), 0)

    def test_nested_dialog_deduplicates_only_when_enclosed(self):
        n, p = fixture()
        row = n["articles"][0]
        n["articles"].insert(0, dict(row, text="Dialog\n" + row["text"]))
        result = post_binding.bind(TARGET, n, p)
        self.assertIsNone(result["evidence_issue"])
        self.assertTrue(result["review_only"])
        self.assertFalse(result["coverage_complete"])
        self.assertEqual(result["comment_edges"], [dict(id="67", parent_id="123")])
        n["articles"][0]["text"] = row["text"]
        self.assertEqual(post_binding.bind(TARGET, n, p)["evidence_issue"], "duplicate_roots")

    def test_public_id_cannot_override_original_or_comments(self):
        n, p = fixture()
        p["post"]["permalink_id"] = "999"
        self.assertEqual(post_binding.bind(TARGET, n, p)["evidence_issue"], "public_id_conflict")
        n, p = fixture()
        n["articles"][1]["links"][0]["href"] = CANONICAL + "9?comment_id=67"
        self.assertEqual(post_binding.bind(TARGET, n, p)["evidence_issue"], "comments_wrong_target")
        n, p = fixture()
        n["post_story"]["stories"][0]["clocks"][0] -= 120
        self.assertEqual(
            post_binding.bind(TARGET, n, p)["evidence_issue"], "native_header_unverified"
        )

    def test_no_identity_or_no_enrollment(self):
        n, p = fixture()
        n.pop("identity_observed_at")
        self.assertEqual(post_binding.bind(TARGET, n, p)["evidence_issue"], "native_unverified")
        with patch.dict(os.environ, AP_FACEBOOK_READER_ACCOUNT=""):
            with self.assertRaises(Conflict):
                post_binding.context(None, ACCOUNT, "", TARGET)

    def test_restricted_stops_before_public_read(self):
        n, p = fixture()
        n["post_story"]["stories"][0]["permissions"] = [False]
        engine = SimpleNamespace(store=SimpleNamespace(connect=lambda: nullcontext(None)))
        with (
            patch("auto_promotion.local_release_control.outbound_blocker", return_value=False),
            patch.object(facebook_reading, "read", return_value=n),
            patch("auto_promotion.reel_metadata.context") as external,
        ):
            result = post_binding.context(engine, ACCOUNT, "", TARGET)
            self.assertEqual(result["evidence_issue"], "interaction_skip")
            external.assert_not_called()

    def test_excerpt_is_never_a_replacement_for_body(self):
        n, p = fixture()
        p.update(
            issue="PostPublicPreviewOnly",
            diagnostics={"revision": "post-v1"},
            post={"title": "Demo", "excerpt": BODY},
        )
        self.assertEqual(
            post_binding.bind(TARGET, n, p)["post_proof"]["binding"],
            "visible_target_and_public_caption",
        )
        n["post_story"]["stories"][0]["messages"] = []
        self.assertNotIn("original", post_binding.bind(TARGET, n, p))

    def test_hidden_is_not_empty(self):
        n, p = fixture()
        row = n["articles"][0]
        row["links"].pop()
        row["text"] = row["text"].split("Reader")[0] + "查看隐藏的评论"
        n["articles"] = [row]
        self.assertEqual(post_binding.bind(TARGET, n, p)["evidence_issue"], "comments_hidden")
        row["text"] = row["text"].replace("查看隐藏的评论", "No comments yet")
        self.assertEqual(post_binding.bind(TARGET, n, p)["evidence_issue"], "feedback_conflict")
        n["post_story"]["stories"][0]["totals"] = [0]
        self.assertEqual(post_binding.bind(TARGET, n, p)["comment_state"], "empty")

    def test_instagram_collaborators_and_comment_boundary(self):
        url = "https://www.instagram.com/reel/TEST/"
        data = dict(
            root_time=1704153600,
            url=url,
            posts=[dict(url=url, author_id="author")],
            body_excerpt="author\nand\nartist\nauthor\n1h\nMy short film\nsomeone\n1m\nNice",
        )
        self.assertEqual(
            original_fields.owner_block(url, data),
            dict(
                author="author",
                body="My short film",
                collaborators=["artist"],
                evidence="media_owner_header",
            ),
        )
        self.assertEqual(original_fields.owner_block(url + "another/", data), {})
        data["posts"][0]["author_id"] = "other"
        self.assertEqual(original_fields.owner_block(url, data), {})

    def test_unverified_wheel_cannot_fetch(self):
        with patch.object(parser, "verified", return_value=False):
            with self.assertRaisesRegex(ValueError, "ReelParserIntegrity"):
                post_metadata_worker.parse(TARGET, lambda _: self.fail("unexpected fetch"))

    @unittest.skipUnless(parser.verified(), "Optional pinned yt-dlp wheel missing")
    def test_public_target_scope(self):
        for url, expected in [(CANONICAL, "123"), (CANONICAL + "4", None)]:
            data = post_metadata_worker.parse(
                CANONICAL, lambda _: f'<meta property="og:url" content="{url}">'
            )
            self.assertEqual(data.get("post", {}).get("permalink_id"), expected)
        for url in [
            TARGET + "?comment_id=1",
            TARGET.replace("demo", "groups"),
            TARGET.replace("demo", ".."),
        ]:
            with self.assertRaises(ValueError):
                post_metadata_worker.parse(url, lambda _: self.fail("unexpected fetch"))

    @unittest.skipUnless(
        shutil.which("node"), "Node.js needed to compile the local capture template"
    )
    def test_capture_templates_compile_without_a_browser(self):
        engine = SimpleNamespace(
            account=lambda _: dict(platform="facebook", mode="live", status="healthy"),
            clock=lambda: 1,
            lanes=SimpleNamespace(acquire=lambda *a, **k: nullcontext()),
        )
        conn = dict(
            browser="tabbit",
            profile_url="https://www.facebook.com/demo",
            identity="42",
            observation={},
        )
        with (
            patch.object(facebook_reading, "MetaBrowser") as meta,
            patch.object(facebook_reading, "identity_matches", return_value=True),
            patch.object(facebook_reading, "cli") as cli,
            patch.object(
                facebook_reading, "route_for", return_value=SimpleNamespace(resource="test")
            ),
        ):
            meta.return_value.connection.return_value = conn
            for url, post in [(TARGET, True), ("https://www.facebook.com/reel/123/", False)]:
                cli.reset_mock()
                cli.side_effect = [
                    dict(
                        status="succeeded", result=dict(value={"read_state": "error", "url": url})
                    ),
                    {},
                ]
                facebook_reading.read(
                    engine, ACCOUNT, "0123456789ABCDEF", target=url, post_context=post
                )
                js = cli.call_args_list[0].kwargs["code"]
                self.assertNotRegex(
                    js, "PUBLIC_ORIGINAL|REEL_(CAPTION|CONTROL|DISCUSSION|EDITOR_STATUS)|POST_STORY"
                )
                self.assertIn("const readStart", js)
                subprocess.run(
                    ["node", "--check"],
                    input="async function capture(page){\n" + js + "\n}",
                    text=True,
                    encoding="utf8",
                    check=True,
                )
