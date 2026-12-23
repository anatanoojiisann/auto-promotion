"""Isolated yt-dlp Facebook parser for one unsigned public Reel page."""

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

WHEEL = Path(__file__).with_name("yt_dlp-2026.12.12-py3-none-any.whl")
DIGEST = "76b13e5485f34841bf10807be1103bb9d8e0551c0aef9aedbfd0e8eb69d9d974"
LIMIT = 8 * 1024 * 1024


def verified():
    try:
        return WHEEL.is_file() and hashlib.sha256(WHEEL.read_bytes()).hexdigest() == DIGEST
    except OSError:
        return False


def extractors():
    if not verified():
        raise ValueError("ReelParserIntegrity")
    os.environ["YTDLP_NO_PLUGINS"] = "1"
    sys.path.insert(0, str(WHEEL))
    from yt_dlp.extractor.facebook import FacebookIE, FacebookReelIE

    return FacebookIE, FacebookReelIE


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(url):
    # No cookies, browser profile, API, retries, manifests or media requests.
    route = re.fullmatch(r"https://www\.facebook\.com/watch/\?v=([1-9]\d{0,24})&_rdr", url)
    if not route:
        raise ValueError("ReelUnexpectedPage")
    # The watch alias is returned by FacebookReelIE, but can redirect or
    # fail without a session. Read the original canonical public target.
    url = f"https://www.facebook.com/reel/{route[1]}/"
    req = Request(
        url, headers={"Accept": "text/html", "User-Agent": "AutoPromotion-PublicMetadata/1.0"}
    )
    try:
        response = build_opener(NoRedirect()).open(req, timeout=8)
    except HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308):
            path = urlsplit(urljoin(url, exc.headers.get("Location") or "")).path
            exc.close()
            if path.startswith(("/login", "/checkpoint", "/captcha")):
                raise ValueError("ReelPublicLoginRequired") from None
            raise ValueError("ReelPublicRedirect") from None
        raise
    with response:
        if response.geturl() != url or response.headers.get_content_type() != "text/html":
            raise ValueError("ReelUnexpectedPage")
        raw = response.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise ValueError("ReelPageTooLarge")
        return raw.decode("utf-8")


def parse(reel_id, download=fetch):
    if not re.fullmatch(r"[1-9][0-9]{0,24}", reel_id):
        raise ValueError("ReelInvalidID")
    facebook, reel = extractors()
    entry = reel()._real_extract(f"https://www.facebook.com/reel/{reel_id}/")
    if entry.get("url") != f"https://m.facebook.com/watch/?v={reel_id}&_rdr":
        raise ValueError("ReelRouteMismatch")
    html = download(entry["url"].replace("://m.", "://www.", 1))
    if (
        re.search(r'<form\b[^>]*action=["\'][^"\']*/(?:checkpoint|captcha|login)[/?]', html, re.I)
        and "ScheduledServerJS" not in html
    ):
        return {"issue": "ReelPublicLoginRequired"}
    # Use the extractor's data-sjs decoder directly. Its full video path
    # can fetch extra manifests and can require a playable video format.
    todo = list(facebook._parse_all_data_sjs(html) or [])
    if not todo:
        # Newer HTML can quote the boolean attribute or split the JSON
        # across lines. Keep the original document data and yt-dlp parser.
        documents = []
        for script in re.finditer(r"<script\b([^>]{1,2048})>(.*?)</script\s*>", html, re.I | re.S):
            attributes, raw = script.groups()
            if (
                re.search(r"""\sdata-sjs(?:=(?:""|'')|(?=\s|$))""", attributes)
                and "ScheduledServerJS" in raw
                and reel_id in raw
            ):
                documents.append(
                    "<script data-sjs>"
                    + raw.strip().replace("\n", "").replace("\r", "")
                    + "</script>"
                )
        todo = list(facebook._parse_all_data_sjs("".join(documents)) or [])
    if __package__:
        from .reel_fields import collect
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from reel_fields import collect
    return collect(facebook, reel_id, html, todo)


if __name__ == "__main__":
    try:
        result = parse(sys.argv[1])
    except HTTPError as exc:
        result = {
            "issue": "ReelAccessLimited" if exc.code in (401, 403, 429) else "ReelPageUnavailable"
        }
    except OSError:
        result = {"issue": "ReelPublicConnectionFailed"}
    except ValueError as exc:
        result = {
            "issue": str(exc)
            if str(exc)
            in {
                "ReelPublicLoginRequired",
                "ReelPublicRedirect",
                "ReelAmbiguous",
                "ReelPageTooLarge",
                "ReelUnexpectedPage",
                "ReelParserIntegrity",
                "ReelRouteMismatch",
            }
            else "ReelMetadataUnavailable"
        }
    except Exception:
        result = {"issue": "ReelMetadataUnavailable"}
    print(json.dumps(result, ensure_ascii=True))
