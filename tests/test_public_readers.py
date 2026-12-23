"""Synthetic cases only. No account, managed release or network required."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from auto_promotion import facebook_visible, fx_public
from auto_promotion import reel_metadata_worker as worker
from auto_promotion import x_visible_thread as x
from auto_promotion.reel_metadata import worker as run_worker

FB = "https://www.facebook.com/reel/123/"
XID = 1900000000000000000


def fb_article(query):
    return dict(text="Anna\nHello", links=[dict(href=FB + "?" + query)])


def fx(i, parent=None):
    return dict(
        type="status",
        author=dict(screen_name="user"),
        id=str(i),
        text="post",
        created_timestamp=((i >> 22) + 1288834974657) // 1000,
        replying_to={"status": str(parent)} if parent else None,
        replies=2,
    )


class Reader(unittest.TestCase):
    def test_cross_post_and_profiles(self):
        def observe(*links):
            a = dict(
                text="Top contributor\nA name\nComment", links=[dict(href=href) for href in links]
            )
            return facebook_visible.reel_discussion(
                "/reel/123", dict(reel_comment_control_opened=True, articles=[a])
            )

        profile = "https://www.facebook.com/profile.php?id=66&comment_id=invalid"
        comment = FB + "?comment_id=12345"
        good = observe(profile, profile, comment)
        self.assertEqual(good["ignored_reel_profiles"], 2)
        self.assertEqual(good["articles"][0]["links"], [dict(href=comment)])
        for bad in (
            profile.replace("invalid", "123"),
            profile.replace("invalid", "duplicate"),
            comment.replace("/123/", "/999/"),
            comment + "&fbid=1",
            comment + "&comment_id=5",
            "https://www.facebook.com/watch?comment_id=invalid",
            comment + "1",
        ):
            self.assertEqual(observe(bad, comment)["comment_state"], "unverified", bad)
        self.assertEqual(observe(profile, profile)["comment_state"], "unverified")

    def test_native_conversation_only_and_ambiguous(self):
        posts = [dict(id=k, text="test") for k in ["1", "2", "3", "4"]]
        diag = dict(expansion_attempts=1, expansion_stalled=False, reported_reply_count=4)
        x.scope(
            posts,
            "1",
            {"2": "9", "3": "1", "4": "5"},
            diag,
            dict(after=["2", "3", "4"]),
            {k: {("1", 3)} for k in ("1", "2", "3", "4")},
            {"4"},
        )
        self.assertEqual(diag["direct_reply_ids"], ["3"])
        self.assertEqual(diag["visible_reply_ids"], ["2", "3"])
        self.assertNotIn("visible_parent_id", posts[1])
        self.assertTrue(diag["scope_incomplete"])
        diag = {}
        x.scope(posts, "2", {"3": "9"}, diag, dict(after=["3"]), {"2": {("1", 4)}, "3": {("1", 3)}})
        self.assertEqual(diag["visible_reply_ids"], [])

    @unittest.skipUnless(worker.verified(), "Optional pinned yt-dlp wheel missing")
    def test_actual_wheel(self):
        def fixture(*videos):
            return "<script data-sjs>" + json.dumps({"ScheduledServerJS": videos}) + "</script>"

        video = dict(
            __typename="Video",
            id="123",
            owner=dict(name="Author"),
            publish_time=1700000000,
            savable_description={"text": "Caption"},
        )

        def offline(url):
            self.assertEqual(url, "https://www.facebook.com/watch/?v=123&_rdr")
            return fixture(video, video, dict(video, id="124", publish_time=1700000010))

        self.assertEqual(
            {k: v for k, v in worker.parse("123", offline).items() if k != "diagnostics"},
            dict(id="123", published=1700000000, author="Author", body="Caption"),
        )
        formatted = fixture(video).replace("data-sjs>", 'data-sjs="">\n')
        self.assertEqual(worker.parse("123", lambda _: formatted)["body"], "Caption")
        self.assertEqual(
            worker.parse("123", lambda _: fixture(dict(video, savable_description=None)))["issue"],
            "ReelPublicCaptionMissing",
        )
        self.assertEqual(
            worker.parse("123", lambda _: fixture(video, dict(video, publish_time=1700000020)))[
                "issue"
            ],
            "ReelAmbiguous",
        )
        alternate = dict(
            __typename="Video",
            id="123",
            creation_time=1700000000,
            creation_story=dict(actors=[dict(name="Author")], message={"text": "Caption"}),
        )
        self.assertEqual(worker.parse("123", lambda _: fixture(alternate))["author"], "Author")
        self.assertIn(
            "issue",
            worker.parse(
                "123", lambda _: fixture(video, dict(alternate, creation_time=1700000002))
            ),
        )
        self.assertIn("issue", worker.parse("124", lambda _: fixture(video)))
        self.assertIn("issue", run_worker("invalid"))

    def test_settled_headers(self):
        h = "Author\n·\nFollow\nAuthor · Original audio\n"
        current = dict(
            url=FB,
            source="exact_original",
            published=1700000000,
            clock_diagnostics=dict(bound_fragments=1, distinct_times=1),
            reel_story=dict(
                revision="reel-fields-v1",
                author_count=1,
                author="Author",
                message_count=0,
                explicit_empty=True,
            ),
        )

        def read(*frames):
            return facebook_visible.focus(
                FB,
                dict(
                    url=FB,
                    original=current,
                    context=list(frames),
                    read_state="observed",
                    reel_comment_control_opened=True,
                    external_interactions=0,
                ),
            )

        blank = h + "20\n" + h + "Comments\nNo comments yet"
        full = h + "A long text\n20\n" + h + "A long... See more\nComments\nNo comments yet"
        self.assertEqual(read(blank)["reel_fields"]["state"], "no_visible_caption")
        self.assertEqual(read(blank)["original"]["author"], "Author")
        self.assertFalse(read(blank)["original"].get("body"))
        self.assertEqual(read("Reels", full)["original"]["body"], "A long text")
        self.assertFalse(read(full.replace("Author", "Fake"), full)["original"].get("body"))
        self.assertFalse(read(full.replace("A long text", "bad"), full)["original"].get("body"))
        current["reel_story"].update(
            viewer_can_comment=False, message_count=1, message="Caption", explicit_empty=False
        )
        self.assertEqual(read(blank)["original"]["body"], "Caption")
        self.assertEqual(read(blank)["interaction_skip"]["reason"], "reel_viewer_cannot_comment")

    def test_public_pagination(self):
        one = dict(status=fx(XID), replies=[fx(XID + 1, XID)], cursor={"bottom": "a"})
        two = dict(
            replies=[fx(XID + 1, XID), fx(XID + 2, XID + 1), fx(XID + 3, XID - 9)],
            cursor={"bottom": "a"},
        )
        with patch.object(fx_public, "fetch", side_effect=[one, two]) as get:
            r = fx_public.discussion(SimpleNamespace(clock=lambda: 1), str(XID), "user")
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args.args[-1], "a")
        self.assertEqual([s["id"] for s in r["visible_replies"]], [str(XID + 1), str(XID + 2)])
        diag = r["context_layout_diagnostics"]
        self.assertEqual(
            (diag["stop"], diag["direct_count_gap"], diag["nested_replies"], diag["unbound"]),
            ("no_progress", 1, 1, 1),
        )
        self.assertEqual(r["comment_state"], "unverified")
        self.assertTrue(r["review_only"])
        two["replies"][0]["text"] = "changed"
        with patch.object(fx_public, "fetch", side_effect=[one, two]):
            r = fx_public.discussion(SimpleNamespace(clock=lambda: 1), str(XID), "user")
        self.assertEqual(r["visible_replies"], [])

    def test_visible_only(self):
        posts = [dict(id=str(i), text="post") for i in range(1, 7)]
        posts[2]["text"] = "AuraX"
        diag = dict(reported_reply_count=3)
        facts = {"1": {("1", 2), ("1", 3)}, "4": {("4", 2)}, "6": {("1", 1), ("2", 1)}}
        x.scope(posts, "1", dict(zip("23456", "12141")), diag, dict(collapsed=True), facts)
        self.assertEqual(diag["visible_reply_ids"], ["2", "3"])
        self.assertEqual(diag["brand_review_ids"], ["3"])
        self.assertEqual(diag["direct_reply_ids"], ["2"])
        self.assertTrue(diag["scope_incomplete"])
        self.assertEqual(diag["direct_count_gap"], 2)

    def test_link_edges(self):
        def check(*queries):
            return facebook_visible.reel_discussion(
                "/reel/123",
                dict(reel_comment_control_opened=True, articles=[fb_article(q) for q in queries]),
            )

        rows = check(
            "comment_id=12",
            "comment_id=12&reply_comment_id=34",
            "comment_id=12&reply_comment_id=34",
        )
        self.assertEqual(
            rows["comment_edges"][1], dict(id="34", parent_id="12", parent_visible=True)
        )
        self.assertEqual(
            check("comment_id=12&reply_comment_id=34", "comment_id=13&reply_comment_id=34")[
                "comment_state"
            ],
            "unverified",
        )
        self.assertEqual(check("comment_id=12&reply_comment_id=12")["comment_state"], "unverified")
        self.assertEqual(check("comment_id=12&comment_id=11")["comment_state"], "unverified")
