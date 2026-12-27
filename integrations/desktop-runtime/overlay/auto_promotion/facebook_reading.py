"""Bounded read-only Facebook discovery through a registered Tabbit session."""

import json
import logging
import re
import uuid
from pathlib import Path
from urllib.parse import urlparse

from . import desktop_site as site
from .backends.common import BackendError
from .backends.tabbit import cli
from .backends.tabbit_result import read_object
from .facebook_skips import apply_group_observation
from .meta_browser import MetaBrowser, identity_matches
from .routing import route_for

READ_LANE_WAIT_SECONDS = 45
LOG = logging.getLogger(__name__)


def valid_group_read_target(group):
    """Allow only a group homepage or its read-only about/rules pages."""
    group_url = urlparse(group)
    return (
        group_url.scheme == "https"
        and group_url.netloc == "www.facebook.com"
        and not group_url.query
        and not group_url.fragment
        and bool(re.fullmatch(r"/groups/[A-Za-z0-9._-]+(?:/(?:about|rules))?/?", group_url.path))
    )


def valid_public_reel_target(target):
    """Allow an exact public Facebook Reel without navigation parameters."""
    url = urlparse(target)
    return (
        url.scheme == "https"
        and url.netloc == "www.facebook.com"
        and not url.query
        and not url.fragment
        and bool(re.fullmatch(r"/reel/[0-9]+/?", url.path))
    )


def valid_public_post_target(target):
    """Allow only an exact public profile-post URL, without parameters."""
    url = urlparse(target)
    match = re.fullmatch(
        r"/([A-Za-z0-9._-]+)/(?:posts)/(pfbid[A-Za-z0-9]{15,200}|[0-9]+)/?", url.path
    )
    return (
        url.scheme == "https"
        and url.netloc == "www.facebook.com"
        and not url.query
        and not url.fragment
        and bool(match)
        and match.group(1).lower() not in {"groups", "reel", "share", "watch"}
    )


def matching_public_post_timestamp(observation, target):
    """Require a visible post timestamp to agree with the requested URL.

    Facebook can keep the requested address while presenting a different post.
    Ignore comments and non-time links, including a misleading translate link.
    Ambiguous or unavailable timestamp evidence remains unobservable.
    """
    times = set()
    relative = re.compile(
        r"^\s*\d+\s*(?:h|hr|hrs|hour|hours|小时|小時|m|min|mins|minute|minutes|分钟|分鐘|d|day|days|天|w|week|weeks|周|週)\s*$",
        re.I,
    )
    for article in observation.get("articles", []):
        if not isinstance(article, dict):
            continue
        for link in article.get("links", []):
            if not isinstance(link, dict):
                continue
            href, text = link.get("href", ""), link.get("text", "")
            if (
                isinstance(href, str)
                and isinstance(text, str)
                and relative.fullmatch(text)
                and valid_public_post_target(href)
            ):
                times.add(href.rstrip("/"))
    return times == {target.rstrip("/")}


def public_post_evidence(observation, target):
    """Keep an exact post excerpt even when its localized time control is missing."""
    if not valid_public_post_target(target) or observation.get("read_state") != "observed":
        return observation
    if matching_public_post_timestamp(observation, target):
        return observation
    wanted = target.rstrip("/")
    exact, urls = [], set()
    for article in observation.get("articles", []):
        if not isinstance(article, dict):
            continue
        refs = {
            x["href"].rstrip("/")
            for x in article.get("links", [])
            if isinstance(x, dict)
            and isinstance(x.get("href"), str)
            and valid_public_post_target(x["href"])
        }
        urls.update(refs)
        if refs == {wanted} and str(article.get("text") or "").strip():
            exact.append(article)
    base = dict(
        url=observation.get("url"),
        coverage_complete=False,
        external_interactions=0,
        comment_state="unverified",
        observed_at=observation.get("observed_at"),
    )
    if urls and urls != {wanted}:
        return dict(base, read_state="unobservable", reason="FacebookPostAmbiguous")
    original = observation.get("original") or {}
    if original.get("url") == target and original.get("source") == "exact_original":
        base["original"] = original
        if original.get("body") and original.get("published"):
            return observation
        if not exact and (original.get("body") or original.get("description_hint")):
            return dict(
                base,
                read_state="partial",
                reason="FacebookTimestampUnavailable",
                missing_fields=["timestamp", "comments"],
            )
    if not exact:
        return dict(base, read_state="unobservable", reason="FacebookPostBindingNotReady")
    return dict(
        base,
        read_state="partial",
        articles=exact,
        body_excerpt=exact[0]["text"][:2800],
        reason="FacebookTimestampUnavailable",
        missing_fields=["timestamp", "comments"],
    )


def tabbit_read_call(stage, arguments, instance, **kwargs):
    from .core import Conflict

    try:
        return cli(arguments, instance, **kwargs)
    except (RuntimeError, OSError) as error:
        code = error.safe_code if isinstance(error, BackendError) else type(error).__name__
        diagnostic = getattr(error, "browser_diagnostic", "")
        if diagnostic in {
            "TabbitCliTimeout",
            "TabbitCliAccessDenied",
            "TabbitCliLaunchFailed",
            "TabbitCliExited",
            "TabbitCliInvalidResponse",
            "TabbitCliRejected",
        }:
            code = f"{code}/{diagnostic}"
        raise Conflict(f"FacebookRead{stage}: {code}") from None


# This function is evaluated only on the exact target Reel and can only
# expand one unique visible caption control. It never types or submits.
REEL_CAPTION_JS = r"""(targetUrl) => {
  const u = new URL(targetUrl);
  if (location.origin !== 'https://www.facebook.com' || u.origin !== location.origin ||
      location.pathname.replace(/\/$/,'') !== u.pathname.replace(/\/$/,'') ||
      /(?:comment_id|reply_comment_id|multi_permalinks|story_fbid|fbid)=/.test(location.search)) return false;
  const vis = n => !!n.getClientRects().length && getComputedStyle(n).visibility !== 'hidden';
  const mains = [...new Set([...document.querySelectorAll('main,[role=main]')])].filter(vis);
  if (mains.length !== 1 || [...document.querySelectorAll('[role=dialog]')].some(vis)) return false;
  const buttons = [...mains[0].querySelectorAll('button,[role=button]')].filter(vis).filter(n => {
    const label=(n.innerText || n.getAttribute('aria-label') || '').trim();
    return /^(?:展开|展開|See more|Show more|查看更多)$/i.test(label) &&
           !n.closest('article,[role=article],a,form,[role=link],[contenteditable=true],nav,[role=navigation]') &&
           !n.querySelector('a,button,input') &&
           !n.disabled && n.getAttribute('aria-disabled') !== 'true';
  });
  if (buttons.length !== 1) return false;
  buttons[0].click();
  return true;
}"""


REEL_DISCUSSION_JS = r"""({target, advance}) => {
  const path = new URL(target).pathname.replace(/\/$/,'');
  const shown = n => n.getClientRects().length && getComputedStyle(n).visibility === 'visible';
  if (location.origin !== 'https://www.facebook.com' || !/^\/reel\/[0-9]+$/.test(path) ||
      location.pathname.replace(/\/$/,'') !== path || location.search || location.hash) return null;
  const dialogs = [...document.querySelectorAll('[role=dialog]')].filter(shown);
  const areas = dialogs.length ? dialogs : [...document.querySelectorAll('main,[role=main]')].filter(shown);
  if (areas.length !== 1) return null;
  const area = areas[0];
  const links = [...area.querySelectorAll('a[href*="comment_id="]')].filter(shown);
  if (!links.length) return null;
  const ids = new Set();
  for (const link of links) {
    const u = new URL(link.href);
    const top = u.searchParams.getAll('comment_id'), child = u.searchParams.getAll('reply_comment_id');
    // Non-numeric profile decoration is never a comment ID. It cannot
    // establish the panel or contribute to the pagination progress check.
    if (u.origin === location.origin && top.length === 1 && !/^\d+$/.test(top[0]) && !child.length &&
        (u.pathname === '/profile.php' || /^\/[\w.-]+$/.test(u.pathname))) continue;
    if (u.origin !== location.origin || u.pathname.replace(/\/$/,'') !== path ||
        top.length !== 1 || child.length > 1 || ![...top,...child].every(x=>/^[1-9]\d{0,24}$/.test(x)) ||
        ['fbid','story_fbid','multi_permalinks'].some(k=>u.searchParams.has(k))) return null;
    ids.add(top[0]+'/'+(child[0]||''));
  }
  if (!ids.size || [...area.querySelectorAll('[aria-busy=true],[role=progressbar]')].some(n=>shown(n)&&!n.closest('video'))) return null;
  if (!advance) return [...ids].sort();
  const allowed = /^(?:View (?:more|previous|all|\d{1,4}(?: more)?) (?:comments?|repl(?:y|ies))|(?:Show|See) (?:more|all) (?:comments|replies)|查看(?:更多|之前的|全部|\s*\d+\s*[条條則个個]?)\s*(?:评论|留言|回复|回覆))$/i;
  const buttons = [...area.querySelectorAll('button,[role=button]')].filter(n=>{
    const label = (n.innerText || n.getAttribute('aria-label') || '').trim().replace(/\s+/g,' ');
    if (!shown(n) || !allowed.test(label) || (n.ariaLabel && !allowed.test(n.ariaLabel.trim())) ||
        n.matches(':disabled,[aria-disabled=true],[aria-expanded=true],[aria-haspopup]') ||
        n.closest('form,a,[contenteditable=true],[role=menu],[role=textbox]') ||
        n.querySelector('button,a,input,[contenteditable=true]')) return false;
    const article = n.closest('article,[role=article]');
    return !article || links.some(a=>article.contains(a));
  });
  if (buttons.length !== 1) return null;
  buttons[0].click();
  return [...ids].sort();
}"""


def _search_reader():
    code = (Path(__file__).parent / "web/desktop-executor/executor.js").read_text("utf8")
    return code[
        code.index("  // BEGIN shared Facebook search.") : code.index(
            "  // END shared Facebook search."
        )
    ]


def _public_original():
    code = (Path(__file__).parent / "web/desktop-executor/executor.js").read_text("utf8")
    return code[
        code.index("  // BEGIN exact public post") : code.index("  function reelEditorStatus(")
    ]


def _reel_editor():
    code = (Path(__file__).parent / "web/desktop-executor/executor.js").read_text("utf8")
    return code[
        code.index("  function reelEditorStatus(") : code.index("  // END exact public post")
    ]


def _reel_control():
    # Both enrolled readers use exactly the same visible control check.
    code = (Path(__file__).parent / "web/desktop-executor/executor.js").read_text("utf8")
    start = code.index("  function reelCommentControl(main)")
    return code[start : code.index("  // END public Reel control.", start)]


def _composer_review():
    """Use the executor's pure matchers, excluding the click, fill and submission paths."""
    code = (Path(__file__).parent / "web/desktop-executor/executor.js").read_text("utf8")

    def segment(first, stop):
        start = code.index("  " + first)
        return code[start : code.index("  " + stop, start)]

    return "".join(
        (
            segment("const visible =", "function hasReplyText("),
            segment("const editorSelector =", "function mediaLink("),
            segment("function facebookOwnerKey(", "// END Facebook structural review"),
            _public_original(),
            _reel_editor(),
            "const proof=/^\\/reel\\//.test(new URL(target).pathname) ? reelOwnerProof(target,original) : null;\n"
            "return facebookComposerReview(target,original,proof);",
        )
    )


def checked_composer_review(target, value):
    """Only retain the target-bound structural observation, never contents or permission."""
    invalid = dict(
        revision="fb-composer-v1",
        target=target,
        ready=False,
        button="unknown",
        reason="FacebookControlsUnverified",
    )
    if (
        not isinstance(value, dict)
        or value.get("revision") != "fb-composer-v1"
        or value.get("target") != target
    ):
        return invalid
    if value.get("ready") is not True:
        reason = value.get("reason")
        if isinstance(reason, str) and re.fullmatch(r"[A-Za-z]{1,75}", reason):
            invalid["reason"] = reason
        return invalid
    reel = valid_public_reel_target(target)
    if (
        not isinstance(value.get("author"), str)
        or not 0 < len(value["author"].strip()) <= 250
        or value.get("button") not in ("visible", "deferred", "disabled_empty")
        or value.get("author_basis")
        not in (("story_profile", "repeated_profile") if reel else ("post_header",))
        or value.get("thread_basis")
        not in (("linked_comment", "explicit_empty") if reel else ("exact_post",))
    ):
        return invalid
    return {
        k: value[k]
        for k in ("revision", "target", "author", "author_basis", "thread_basis", "button", "ready")
    }


def read(
    engine, account_id, instance, query="", target="", group="", *, pending=None, post_context=False
):
    """Retry a missing read result once after releasing its browser resources."""
    # Use only the same signed-in executor. Never fall through on a refused read.
    from . import facebook_chrome_reading as executor
    from .core import Conflict

    if account_id == executor.TABBIT_ACCOUNT and instance != executor.TABBIT_ACCOUNT_INSTANCE:
        raise Conflict("FacebookTabbitInstanceRequired")
    if not post_context and executor.supports_tabbit(engine, account_id, instance):
        return executor.read(
            engine,
            account_id,
            query,
            target,
            group,
            pending=pending,
            instance=instance,
            timeout=120,
        )

    try:
        return _read_once(
            engine,
            account_id,
            instance,
            query=query,
            target=target,
            group=group,
            pending=pending,
            post_context=post_context,
        )
    except Conflict as error:
        if str(error) != "FacebookReadResultUnavailable":
            raise
        LOG.warning("Facebook read result unavailable; retrying the read once")
    return _read_once(
        engine,
        account_id,
        instance,
        query=query,
        target=target,
        group=group,
        pending=pending,
        post_context=post_context,
    )


def _read_once(
    engine, account_id, instance, query="", target="", group="", *, pending=None, post_context=False
):
    from .core import Conflict

    if not re.fullmatch(r"[0-9A-F]{16}", instance or ""):
        raise Conflict("FacebookTabbitInstanceRequired")
    if sum(bool(value) for value in (query, target, group)) != 1 or len(query) > 200:
        raise Conflict("FacebookReadTargetOrQueryRequired")
    if query and (not query.isprintable() or not query.strip()):
        raise Conflict("FacebookInvalidQuery")
    if group:
        if not valid_group_read_target(group):
            raise Conflict("FacebookInvalidGroupTarget")
    if target:
        url = urlparse(target)
        group_post = (
            url.scheme == "https"
            and url.netloc == "www.facebook.com"
            and not url.fragment
            and bool(
                re.fullmatch(r"/groups/[A-Za-z0-9._-]+/(?:posts|permalink)/[0-9]+/?", url.path)
            )
        )
        if (
            not group_post
            and not valid_public_reel_target(target)
            and not valid_public_post_target(target)
        ):
            raise Conflict("FacebookInvalidContextTarget")
    account = engine.account(account_id)
    if post_context and (
        not valid_public_post_target(target)
        or account_id != site.account("fb_primary")
        or account.get("outbound_block")
        or account.get("status") != "healthy"
        or (account.get("cooldown_until") or 0) > engine.clock()
    ):
        raise Conflict("ReaderUnavailable")
    if account["platform"] != "facebook" or account["mode"] != "live" or account.get("disabled"):
        raise Conflict("LiveFacebookAccountRequired")
    meta = MetaBrowser(engine)
    connection = meta.connection(account_id)
    if connection["browser"] != "tabbit":
        raise Conflict("FacebookIdentityRecheckRequired")
    task = "Facebook read " + uuid.uuid4().hex
    request_id = "read-" + uuid.uuid4().hex
    # A suspended worker can forget its page build even after an earlier
    # successful poll. Keep the current read-only page for one poll, never
    # turn diagnostic history into fresh executor evidence.
    check_page = False
    if target and (valid_public_reel_target(target) or valid_public_post_target(target)):
        from .desktop_executor import DesktopExecutor

        check_page = any(
            v["account_id"] == account_id
            and v["state"] != "revoked"
            and v["build_state"] == "awaiting_content"
            and v["online"]
            and v["matches_release"]
            for v in DesktopExecutor(engine).status()
        )
    payload = json.dumps(
        {
            "query": query,
            "target": target,
            "group": group,
            "profile": connection["profile_url"],
            "check_page": check_page,
            "identity": connection["identity"],
        },
        ensure_ascii=False,
    )
    script = (
        r"""
const input = INPUT;
const readStart = Date.now();
let step = "profile_navigation";
try {
  await page.goto(input.profile, {waitUntil: "domcontentloaded", timeout: 30000});
  step = "identity_check";
  let verified = false;
  for (let attempt = 0; attempt < 15 && !verified; attempt++) {
    verified = await page.evaluate(({identity}) => {
      if (location.origin !== 'https://www.facebook.com') return false;
      const visible = n => n.getClientRects().length > 0 && getComputedStyle(n).visibility === "visible";
      return [...document.querySelectorAll('[data-pagelet="ProfileActions"]')].some(group => {
        const links = [...group.querySelectorAll('a[href]')].filter(visible).map(a => new URL(a.href));
        return links.some(u => u.origin === location.origin && u.pathname === '/profile.php' && u.searchParams.get('id') === identity && u.searchParams.has('fb_profile_edit_entry_point')) && links.some(u => u.origin === location.origin && /^\/stories\/create\/?$/.test(u.pathname));
      });
    }, input);
    if (!verified) await page.waitForTimeout(600);
  }
  if (!verified) return {read_state:"identity_unverified", observations:[], external_interactions:0};
  const identity_observed_at = Date.now()/1000;
  const url = input.target || input.group || 'https://www.facebook.com/search/posts/?q=' + encodeURIComponent(input.query);
  step = "target_navigation";
  await page.goto(url, {waitUntil:"domcontentloaded", timeout:30000});
  step = "extract_results";
  await page.waitForTimeout(3500);
  if (input.query) {
    const result=await page.evaluate(async query => {
      SHARED_FACEBOOK_SEARCH
      const state={seen:new WeakSet(),count:0,scanned:false};
      for(let i=0;i<=10;i++) {
        const value=facebookSearch(query,state,i===10);
        if (!value.waiting) return value;
        await new Promise(resolve=>setTimeout(resolve,500));
      }
    },input.query);
    return {...result,identity_observed_at,observed_at:Date.now()/1000,pages_observed:1,
            coverage_complete:false,chronological_order_verified:false,external_interactions:0};
  }
  const captureOriginal = async () => input.target ? await page.evaluate(target=>{PUBLIC_ORIGINAL
    const base = exactOriginal(target);
    return reelPublication(target, base);
  },input.target) : null;
  let original = await captureOriginal();
  let reelCommentControlOpened = false;
  const panelEvidence = {attempts:0,ready:false};
  const panel = () => page.evaluate((target) => {
    REEL_EDITOR_STATUS
    return reelEditorStatus(target);
  }, input.target);
  const reel = input.target && /^\/reel\/\d+\/?$/.test(new URL(input.target).pathname);
  if (reel) {
    let expandedCaption = await page.evaluate(REEL_CAPTION, input.target);
    if (!expandedCaption && Date.now()<readStart+39000) {
      await page.waitForTimeout(1100);
      expandedCaption = await page.evaluate(REEL_CAPTION, input.target);
    }
    panelEvidence.caption_expanded=expandedCaption;
    if (expandedCaption) await page.waitForTimeout(900);
    original = (await captureOriginal()) || original;
    const readyBy = Math.min(Date.now()+16500,readStart+53500);
    // Do not toggle a panel that is already open. On a newly hydrated page
    // require two consecutive observations of the exact same entry point.
    let readyControl = false;
    do {
    const opened = await page.evaluate(({url,readyControl}) => {
      REEL_CONTROL
      if (location.origin !== 'https://www.facebook.com' ||
          location.pathname.replace(/\/$/,'') !== new URL(url).pathname.replace(/\/$/,'') ||
          /(?:comment_id|multi_permalinks|story_fbid|fbid)=/.test(location.search)) return false;
      const visible = n => n.getClientRects().length && getComputedStyle(n).visibility !== 'hidden';
      const main = [...document.querySelectorAll('[role="main"],main')].filter(visible);
      if ([...document.querySelectorAll('a[href*="comment_id="],[role=textbox][contenteditable=true]')].some(visible)) return false;
      if (main.length !== 1 || [...document.querySelectorAll('[role=dialog]')].some(visible)) return null;
      const toggle = reelCommentControl(main[0]);
      if (!toggle) return null;
      if (!readyControl) return 'settling';
      toggle.click();
      return true;
    },{url:input.target,readyControl});
    if (opened === true || opened === false) {
      reelCommentControlOpened = opened === true;
      panelEvidence.attempts = opened===true ? 1 : 0;
      if (!opened) {
        const existing = await panel();
        reelCommentControlOpened = !!existing && existing.count===1 && typeof existing.disabled==='boolean';
      }
      break;
    }
    readyControl=opened==='settling';
    await page.waitForTimeout(750);
    } while (Date.now() < readyBy);
    if (reelCommentControlOpened) {
      const deadline = Math.min(Date.now()+15500,readStart+53000);
      do {
        await page.waitForTimeout(900);
        const state=await panel();
        if (state && state.count===1 && typeof state.disabled==='boolean') {
          panelEvidence.ready=true;
          break;
        }
      } while (Date.now()<deadline);
      if (panelEvidence.ready) await page.waitForTimeout(700);
      original = (await captureOriginal()) || original;
    }
  }
  if (input.target && !reel && /^\/groups\//.test(new URL(input.target).pathname)) {
    const more = page.getByRole('button', {name:/^(查看更多评论|查看之前的评论|View more comments|View previous comments)$/i});
    for (let i = 0; i < 2; i++) {
      if (!await more.count() || !await more.first().isVisible()) break;
      await more.first().click({timeout:3000}).catch(() => {});
      await page.waitForTimeout(1000);
    }
  }
  if (input.check_page) {
    const spare = 34500 - (Date.now()-identity_observed_at*1000);
    if (spare>0 && Date.now()+spare < readStart+56500) await page.waitForTimeout(spare);
  }
  const snapshots = [];
  const reelPages = {attempts:0, advanced:0};
  const rounds = input.group ? 5 : input.target ? (reel ? 4 : 3) : 1;
  for (let round = 0; round < rounds; round++) {
  const data = await page.evaluate((target) => {
    const dialogs = [...document.querySelectorAll('[role="dialog"]')].filter(node => node.getClientRects().length);
    const post = target && /^[/][^/]+[/]posts[/]/.test(new URL(target).pathname);
    const top = dialogs.filter(n=>!dialogs.some(d=>n!==d && n.contains(d)));
    const scopeRoot = post && top.length === 1 ? top[0] : document;
    const numericStory = u => {
      const ids=u.searchParams.getAll('id'), stories=u.searchParams.getAll('story_fbid');
      return u.origin===location.origin && u.pathname==='/permalink.php' && !u.hash &&
        ids.length===1 && /^\d+$/.test(ids[0]) && stories.length===1 &&
        /^(?:pfbid[A-Za-z0-9]+|\d+)$/.test(stories[0]) &&
        !['multi_permalinks','fbid'].some(k=>u.searchParams.has(k))
        ? '/'+ids[0]+'/posts/'+stories[0] : '';
    };
    const text = (target && dialogs.length ? (scopeRoot===document ? dialogs[dialogs.length-1] : scopeRoot).innerText : document.body?.innerText) || '';
    let cards = [...scopeRoot.querySelectorAll('[role="article"],article')];
    // Prefer the innermost exact article. Enclosing feed rows can contain
    // several unrelated posts and must not be taken as an extra root.
    if (post && top.length<=1) {
      const wanted = new URL(target).pathname.replace(/\/$/,'');
      const exact = a => {
        const u = new URL(a.href);
        const numeric=numericStory(u);
        return u.origin===location.origin && (numeric || u.pathname.replace(/\/$/,''))===wanted &&
          (numeric || !u.searchParams.has('story_fbid')) &&
          !['comment_id','reply_comment_id','fbid','multi_permalinks'].some(k=>u.searchParams.has(k)) &&
          !/^(?:查看翻译|查看翻譯|隐藏翻译|隱藏翻譯|See translation|Hide translation)$/i.test(a.innerText.trim());
      };
      const bound=cards.filter(c=>c.getClientRects().length && [...c.querySelectorAll('a[href]')].some(exact));
      const leaves=bound.filter(c=>!bound.some(b=>b!==c && c.contains(b)));
      if (leaves.length===1) cards=cards.filter(c=>c===leaves[0] || !c.contains(leaves[0]));
      if (top.length===1 && !bound.length && [...scopeRoot.querySelectorAll('a[href]')].some(exact))
        cards.unshift(scopeRoot);
    }
    const reelPage = target && /^\/reel\/\d+\/?$/.test(new URL(target).pathname);
    const ownText = a => {
      if (!reelPage || !a.querySelector('article,[role=article],button,[role=button]')) return a.innerText || '';
      const parts = [];
      const walk = node => {
        if (node.nodeType === Node.TEXT_NODE) {
          if (node.textContent.trim()) parts.push(node.textContent.trim());
          return;
        }
        if (node.nodeType !== Node.ELEMENT_NODE || !node.getClientRects().length ||
            getComputedStyle(node).visibility !== 'visible' ||
            (node!==a && node.matches('article,[role=article]')) ||
            (node.matches('button,[role=button]') &&
             /^(?:view|show|see|查看).*(?:repl|comment|评论|留言|回复|回覆)/i.test(node.innerText.trim()))) return;
        node.childNodes.forEach(walk);
      };
      walk(a);
      return parts.join('\n');
    };
    const articles = (post && top.length>1 ? [] : cards).filter(a => a.getClientRects().length).slice(0,25).map(a => ({
      text: ownText(a).slice(0,post ? 10000 : 2800),
      links: [...a.querySelectorAll('a[href]')].filter(link=>!reelPage ||
          (link.closest('article,[role=article]')===a && link.getClientRects().length &&
           getComputedStyle(link).visibility==='visible')).map(a => {
        const u = new URL(a.href);
        const group = u.pathname.match(/^\/groups\/([A-Za-z0-9._-]+)\/$/);
        const post = u.searchParams.get('multi_permalinks');
        const path = group && /^\d+$/.test(post || '') ? '/groups/' + group[1] + '/posts/' + post + '/' : u.pathname;
        const clean = new URL(path, u.origin);
        // Preserve the public numeric owner and exact story ID only; never
        // substitute the requested ID for an observed, different permalink.
        if (u.origin===location.origin && ['/profile.php','/permalink.php'].includes(path)){
          const ids=u.searchParams.getAll('id'), numeric=numericStory(u);
          if (numeric) clean.pathname=numeric+'/';
          else if (path==='/profile.php' && ids.length===1 && /^\d+$/.test(ids[0])) clean.searchParams.set('id',ids[0]);
        }
        // Preserve only native comment identifiers; discard tracking and other
        // query parameters so the exact independently read receipt remains usable.
        for (const key of ['comment_id', 'reply_comment_id']) {
          const values = u.searchParams.getAll(key);
          if (values.length) clean.searchParams.set(key, values.length!==1 && reelPage ? 'duplicate' :
              values.length===1 && /^\d+$/.test(values[0]) ? values[0] : 'invalid');
        }
        if (!numericStory(u)) for (const key of ['story_fbid','multi_permalinks','fbid']) {
          if (target && u.searchParams.has(key) && (/\/posts\//.test(path) || reelPage)) clean.searchParams.set(key,'conflict');
        }
        return {text:(a.innerText || a.getAttribute('aria-label') || a.title || '').slice(0,120), href:clean.href};
      }).filter(a => /^https:\/\/www\.facebook\.com\//.test(a.href)).slice(0,16)
    }));
    const controls = [...document.querySelectorAll('button,[role="button"],[role="menuitem"]')].filter(a => a.getClientRects().length).map(a => (a.innerText || a.getAttribute('aria-label') || '').trim()).filter(Boolean).slice(0,100);
    // Read only structural editor metadata. Do not type, click or collect the
    // editor's value: this is used to diagnose unavailable submit controls.
    const root = target && dialogs.length ? dialogs[dialogs.length - 1] : document;
    const editors = target ? [...root.querySelectorAll('textarea,[contenteditable="true"][role="textbox"]')]
      .filter(n => n.getClientRects().length).slice(0,8).map(n => {
        let region = n.closest('form');
        if (!region) { region = n; for (let i=0; i<4 && region.parentElement; i++) region=region.parentElement; }
        const nearby = [...region.querySelectorAll('button,[role="button"],input[type="submit"]')]
          .filter(b => b.getClientRects().length).slice(0,30).map(b => ({
            tag:b.tagName, role:b.getAttribute('role'), type:b.getAttribute('type'),
            label:b.getAttribute('aria-label'), title:b.getAttribute('title'),
            disabled:b.getAttribute('aria-disabled'),
            svgLabels:[...b.querySelectorAll('svg[aria-label]')].map(s=>s.getAttribute('aria-label')).slice(0,4)
          }));
        return {tag:n.tagName, role:n.getAttribute('role'), label:n.getAttribute('aria-label'),
                placeholder:n.getAttribute('placeholder') || n.getAttribute('data-placeholder'),
                keyshortcuts:n.getAttribute('aria-keyshortcuts'), inForm:!!n.closest('form'), nearby};
      }) : [];
    const groupUI = {};
    if (!target && /^\/groups\/[A-Za-z0-9._-]+\/?$/.test(location.pathname)) {
      // The first group navigation row precedes posts and their comments.
      const boundary = text.search(/\n\s*(?:讨论|討論|Discussion|小组动态排序方式|Sort group feed)\s*\n/i);
      if (boundary > 0) {
        groupUI.group_header = text.slice(0, Math.min(boundary, 1400));
        const headerLines = new Set(groupUI.group_header.split(/\n/).map(s=>s.trim()));
        groupUI.group_header_controls = controls.filter(c=>headerLines.has(c));
      }
    }
    // Structural metadata for a single exact Reel only. It never reads editor
    // values, interacts with the page, or exports URL query parameters.
    let reel_layout_diagnostics;
    if (target && /^\/reel\/\d+\/?$/.test(new URL(target).pathname)) {
      const vis = n => !!n.getClientRects().length && getComputedStyle(n).visibility !== 'hidden';
      const roots = dialogs.filter(d => !dialogs.some(other => other !== d && d.contains(other)));
      const scope = roots.length === 1 ? roots[0] : document;
      const postKey = new URL(target).pathname.replace(/\/$/, '');
      const visibleEditors = [...scope.querySelectorAll('textarea,[contenteditable="true"][role="textbox"]')].filter(vis);
      const mains=[...document.querySelectorAll('main,[role="main"]')].filter(vis);
      const allExecEditors=[...document.querySelectorAll('textarea, [role=textbox]:is([contenteditable=true], [contenteditable=""], [contenteditable=plaintext-only])')].filter(vis);
      let executorRoot=mains.length===1 ? mains[0] : null;
      if (executorRoot && allExecEditors.length===1 && !executorRoot.contains(allExecEditors[0])) {
        while (executorRoot && executorRoot!==document.body && !executorRoot.contains(allExecEditors[0])) executorRoot=executorRoot.parentElement;
        if (executorRoot===document.body) executorRoot=null;
      }
      const nodes = [...scope.querySelectorAll('a[href]')].filter(vis).map(a => {
        const u = new URL(a.href, location.href);
        return {label:(a.innerText || '').replace(/\s+/g,' ').trim().slice(0,80),
                path:u.origin === location.origin ? u.pathname : '',
                profile_id:u.origin === location.origin && u.pathname === '/profile.php' && /^\d+$/.test(u.searchParams.get('id') || '') ? u.searchParams.get('id') : '',
                before_editor:visibleEditors.length === 1 && !!(a.compareDocumentPosition(visibleEditors[0]) & Node.DOCUMENT_POSITION_FOLLOWING),
                same_reel:u.origin === location.origin && u.pathname.replace(/\/$/,'') === postKey,
                has_comment:u.searchParams.has('comment_id') || u.searchParams.has('reply_comment_id'),
                in_article:!!a.closest('article,[role="article"]'), in_dialog:!!a.closest('[role="dialog"]'),
                in_nav:!!a.closest('nav,[role="navigation"]'),
                executor_root:!!executorRoot && executorRoot.contains(a),
                executor_excluded:!!a.closest('nav,[role="navigation"],[aria-hidden="true"],[inert]'),
                profile_id_count:u.pathname==='/profile.php' ? u.searchParams.getAll('id').length : 0};
      }).filter(x => x.label || x.same_reel).slice(0,100);
      reel_layout_diagnostics = {visible_dialogs:dialogs.length, leaf_dialogs:roots.length,
        visible_articles:[...scope.querySelectorAll('article,[role="article"]')].filter(vis).length,
        visible_editors:visibleEditors.length, executor_mains:mains.length,
        executor_editors:allExecEditors.length, executor_root_available:!!executorRoot,
        links:nodes};
    }
    // The player and comment panel may repeat a long caption. Keep the
    // complete two headers, truncated before unrelated comments if possible.
    const heading=reelPage ? text.match(/(?:^|\n)(?:评论|留言|Comments)\s*(?:\n|$)/) : null;
    const end=heading ? Math.max(4000,Math.min(14000,heading.index+512)) : 4000;
    return {url:location.href, title:document.title, body_excerpt:text.slice(0,end), controls, articles, editor_diagnostics:editors, reel_layout_diagnostics, ...groupUI};
  }, input.target);
  snapshots.push(data);
  if (round + 1 < rounds) {
    if (reel && reelCommentControlOpened && reelPages.attempts === reelPages.advanced &&
        reelPages.attempts < 2 && Date.now() < readStart + 53500) {
      const inspect = advance => page.evaluate(REEL_DISCUSSION, {target:input.target, advance});
      const before = await inspect(true);
      if (before) {
        reelPages.attempts++;
        for (let check=0; check<6; check++) {
          await page.waitForTimeout(300);
          const after = await inspect(false);
          if (after && after.some(id=>!before.includes(id))) {
            reelPages.advanced++;
            break;
          }
        }
        continue;
      }
    }
    // Scrolling a Reel changes the current video, even if the URL stays put.
    if (!reel && (!input.target || /^\/groups\//.test(new URL(input.target).pathname))) await page.mouse.wheel(0, 1800);
    await page.waitForTimeout(1800);
  }
  }
  // Never collapse two independent post cards that happen to have the same text.
  const singlePost = input.target && !reel && !/^\/groups\//.test(new URL(input.target).pathname);
  const articles = singlePost ? snapshots.at(-1).articles.filter(a=>a.text)
    : [...new Map(snapshots.flatMap(s=>s.articles).filter(a=>a.text).map(a=>[JSON.stringify(a),a])).values()];
  const controls = [...new Set(snapshots.flatMap(s => s.controls))];
  const context = [...new Set(snapshots.map(s => s.body_excerpt).filter(Boolean))];
  // A -> B -> A should retain A as the final observation as well as
  // preserving the first snapshot for the explicit-empty panel check.
  if (reel && snapshots.at(-1).body_excerpt && context.at(-1)!==snapshots.at(-1).body_excerpt)
    context.push(snapshots.at(-1).body_excerpt);
  if (input.target && !/^\/groups\//.test(new URL(input.target).pathname) && snapshots.some(s=>new URL(s.url).origin!==new URL(url).origin ||
      new URL(s.url).pathname.replace(/\/$/,'')!==new URL(url).pathname.replace(/\/$/,'') ||
      /(?:comment_id|multi_permalinks|story_fbid|fbid)=/.test(new URL(s.url).search))) {
    return {read_state:"unobservable", reason:"FacebookReadTargetChanged", external_interactions:0};
  }
  if (reel && !context.length && !articles.length) {
    return {read_state:"unobservable", reason:"FacebookReelNotReady", external_interactions:0};
  }
  const comment_control = reelCommentControlOpened ? await panel() : null;
  if (reel) {
    panelEvidence.ready=!!(comment_control && comment_control.count===1 && typeof comment_control.disabled==='boolean');
    panelEvidence.frames=snapshots.length;
    panelEvidence.frames_with_editors=snapshots.filter(s=>s.reel_layout_diagnostics?.visible_editors>0).length;
    panelEvidence.consecutive_final=snapshots.slice(-2).length===2 &&
      snapshots.at(-2).body_excerpt===snapshots.at(-1).body_excerpt;
    reelPages.panel=panelEvidence;
  }
  const composer_review = input.target ? await page.evaluate(({target,original})=>{
    COMPOSER_REVIEW
  },{target:input.target,original}) : null;
  return {...snapshots[0], original, composer_review, comment_control, context, controls, articles, reel_pages:reelPages, read_state:"observed", observed_at:Date.now()/1000, identity_observed_at, coverage_complete:false, chronological_order_verified:false, pages_observed:rounds, reel_comment_control_opened:reelCommentControlOpened, external_interactions:0};
} catch (error) {
  return {read_state:"error", failure_step:step, reason:error?.name === "TimeoutError" ? "BrowserTimeout" : "BrowserReadFailed", external_interactions:0};
} finally { await page.close().catch(() => {}); }
""".replace("PUBLIC_ORIGINAL", _public_original(), 1)
        .replace("REEL_EDITOR_STATUS", _reel_editor(), 1)
        .replace("REEL_CAPTION", REEL_CAPTION_JS, 2)
        .replace(
            "REEL_CONTROL",
            _reel_control() if target and valid_public_reel_target(target) else "",
            1,
        )
        .replace("INPUT", payload, 1)
    )
    script = script.replace("SHARED_FACEBOOK_SEARCH", _search_reader() if query else "", 1)
    script = script.replace("REEL_DISCUSSION", REEL_DISCUSSION_JS, 1)
    if post_context:
        expression = (Path(__file__).parent / "post_story.js").read_text(encoding="utf8")
        script = script.replace(
            "const singlePost =",
            "const post_story = await page.evaluate("
            + expression
            + ", input.target);\n  const singlePost =",
        )
        script = script.replace(
            "return {...snapshots[0], original,",
            "return {...snapshots.at(-1), post_story, original,",
        )
        script = script.replace(
            "if (top.length===1 && !bound.length && [...scopeRoot.querySelectorAll('a[href]')].some(exact))",
            "if (top.length===1 && !bound.length)",
        )
        script = script.replace("slice(0,16)", "slice(0,64)").replace(
            "post ? 10000 :", "post ? 16000 :"
        )
    script = script.replace("COMPOSER_REVIEW", _composer_review() if target else "return null;", 1)
    settled = False
    with engine.lanes.acquire(
        account_id,
        resource=route_for(account, {}).resource,
        read_wait_seconds=READ_LANE_WAIT_SECONDS,
    ):
        current = meta.connection(account_id)
        identity_fields = ("browser", "profile_url", "identity")
        if any(current[key] != connection[key] for key in identity_fields):
            raise Conflict("FacebookIdentityRecheckRequired")
        try:
            started_at = engine.clock()
            result = tabbit_read_call(
                "Launch",
                ["nodejs", "--task", task, "--request-id", request_id, "--timeout-ms", "75000"],
                instance,
                code=script,
                timeout_seconds=85,
            )
            initial_task = (result.get("task") or {}).get("taskId")
            if result.get("status") in {"queued", "running"}:
                result = tabbit_read_call(
                    "Receipt",
                    ["receipt", "--task", task, "--request-id", request_id, "--wait-ms", "60000"],
                    instance,
                    timeout_seconds=65,
                )
            settled = result.get("status") in {"succeeded", "failed", "interrupted"}
            if result.get("status") != "succeeded":
                raise Conflict("FacebookReadFailedOrPending")
            try:
                observation = read_object(result, request_id, initial_task=initial_task)
            except BackendError as error:
                if error.safe_code == "TabbitReadResultUnavailable":
                    raise Conflict("FacebookReadResultUnavailable") from None
                raise Conflict(f"FacebookReadReceipt: {error.safe_code}") from None
            if target and (valid_public_reel_target(target) or valid_public_post_target(target)):
                observed = urlparse(observation.get("url") or "")
                requested = urlparse(target)
                if (
                    observed.scheme != "https"
                    or observed.netloc != "www.facebook.com"
                    or observed.path.rstrip("/") != requested.path.rstrip("/")
                    or re.search(
                        r"(?:^|&)(?:comment_id|reply_comment_id|story_fbid|fbid|multi_permalinks)=",
                        observed.query,
                    )
                ):
                    reason = (
                        "FacebookExactReelNotReady"
                        if valid_public_reel_target(target)
                        else "FacebookExactPostNotReady"
                    )
                    return {
                        "read_state": "unobservable",
                        "reason": reason,
                        "url": observation.get("url"),
                        "external_interactions": 0,
                        "coverage_complete": False,
                    }
            if observation.get("read_state") == "observed":
                observed_at = observation.get("identity_observed_at")
                proof = {key: connection[key] for key in identity_fields}
                proof.update(
                    identity_verified=True,
                    observed_at=observed_at,
                    evidence="The requested Tabbit read observed the registered owner profile controls.",
                )
                now = engine.clock()
                if (
                    not identity_matches(connection, proof, now)
                    or not started_at <= observed_at <= now
                ):
                    raise Conflict("FacebookIdentityRecheckRequired")
                if query:
                    from .facebook_chrome_reading import observation as sanitize
                    from .facebook_chrome_reading import read_url

                    if observation.get("external_interactions") != 0:
                        raise Conflict("FacebookSearchEvidenceInvalid")
                    clean = sanitize(read_url(query=query), observation)
                    if clean.get("read_state") != "observed":
                        raise Conflict("FacebookReadTargetChanged")
                    observation = dict(
                        clean,
                        read_id=request_id,
                        external_interactions=0,
                        observed_at=observation["observed_at"],
                        identity_observed_at=observed_at,
                        coverage_complete=False,
                        chronological_order_verified=False,
                        pages_observed=1,
                    )
                observation["account_id"] = account_id
                if target:
                    observation["composer_review"] = checked_composer_review(
                        target, observation.get("composer_review")
                    )
                with engine.store.connect(write=True) as db:
                    meta.save_identity_observation(db, account_id, proof)
                    if group or target:
                        apply_group_observation(db, account_id, group or target, observation)
            if target and (valid_public_post_target(target) or valid_public_reel_target(target)):
                from .facebook_visible import focus

                if post_context:
                    return dict(observation, review_only=True, coverage_complete=False)
                scoped = focus(target, observation, pending)
                if scoped.get("interaction_skip") or (
                    scoped.get("thread_binding") == "exact_permalink"
                    and (scoped.get("original") or {}).get("body")
                ):
                    return scoped
                return public_post_evidence(scoped, target)
            return observation
        finally:
            if settled:
                try:
                    tabbit_read_call("Cleanup", ["finish", "--task", task], instance)
                except Conflict as error:
                    LOG.warning("%s", error)
