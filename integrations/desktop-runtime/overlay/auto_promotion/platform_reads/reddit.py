"""Bounded official Reddit HTTP reader."""

import asyncio
from urllib.parse import urlsplit

import httpx
from phone_fleet_protocol.reddit import RedditReader as ReaderInterface
from phone_fleet_protocol.reddit import RedditReadError


class RedditReader(ReaderInterface):
    def __init__(self, *, transport=None, access_token_provider=None):
        self.transport = transport
        self.access_token_provider = access_token_provider

    async def listing(self, context):
        # All URL pieces were validated by the immutable protocol, not a caller origin.
        origin = urlsplit(context.target_url)
        if origin.netloc not in {"www.reddit.com", "reddit.com"}:
            raise RedditReadError("RedditOriginInvalid")
        token = (
            await asyncio.to_thread(self.access_token_provider)
            if self.access_token_provider
            else None
        )
        if self.access_token_provider and not token:
            raise RedditReadError("RedditReadOAuthRequired")
        url = (
            "https://oauth.reddit.com/comments/" + context.post_id
            if token
            else "https://www.reddit.com/comments/" + context.post_id + "/.json"
        )
        async with httpx.AsyncClient(
            timeout=10, trust_env=False, follow_redirects=False, transport=self.transport
        ) as client:
            async with client.stream(
                "GET",
                url,
                params={"raw_json": "1", "sort": "new", "limit": "100"},
                headers={
                    "User-Agent": "phone-platform-verification/0.1",
                    **({"Authorization": "Bearer " + token} if token else {}),
                },
            ) as response:
                if response.status_code != 200:
                    raise RedditReadError("RedditReadHTTP" + str(response.status_code))
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > 2_000_000:
                        raise RedditReadError("RedditListingTooLarge")
        import json

        try:
            value = json.loads(content)
            posts = value[0]["data"]["children"]
            if len(posts) != 1 or posts[0]["kind"] != "t3":
                raise ValueError
            post = posts[0]["data"]
            if (
                post["id"] != context.post_id
                or post["title"] != context.title
                or post["subreddit"].casefold() != context.subreddit.casefold()
                or post["author"] != context.author
            ):
                raise ValueError
            return value, post
        except (ValueError, KeyError, IndexError, TypeError):
            raise RedditReadError("RedditTargetMismatch") from None
