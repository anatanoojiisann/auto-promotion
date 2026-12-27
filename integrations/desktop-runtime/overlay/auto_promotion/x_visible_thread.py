"""Public, already rendered X posts only. No extra API call or hidden text."""

import re
from urllib.parse import urlsplit

ID = re.compile(r"[0-9]{1,25}")
BRAND = re.compile(
    r"(?<![a-z0-9])(?:aura\s*x(?:ailab)?\b|aurax\.one\b|com\.insvideo\.app\b|(?:id)?6779545792\b)",
    re.I,
)


def detail_edges(data, visible, facts=None):
    """Only keep public parent IDs for the same visible status IDs in this view."""
    links = {}
    stack = [data]
    budget = 18000
    while stack and budget:
        budget -= 1
        obj = stack.pop()
        if isinstance(obj, list):
            stack.extend(obj)
        elif isinstance(obj, dict):
            key, row = obj.get("rest_id"), obj.get("legacy")
            if (
                obj.get("__typename") == "Tweet"
                and isinstance(key, str)
                and key in visible
                and isinstance(row, dict)
                and row.get("id_str", key) == key
            ):
                parent = row.get("in_reply_to_status_id_str")
                for value in (parent, obj.get("in_reply_to_status_id_str")):
                    if isinstance(value, str) and ID.fullmatch(value):
                        links.setdefault(key, set()).add(value)
                if facts is not None:
                    thread = row.get("conversation_id_str") or obj.get("conversation_id_str")
                    count = row.get("reply_count")
                    if isinstance(thread, str) and ID.fullmatch(thread):
                        facts.setdefault(key, set()).add(
                            (thread, count if type(count) is int else None)
                        )
            stack.extend(v for v in obj.values() if isinstance(v, (list, dict)))
    return links if not stack else {}


def visible_edges(scan, ids, facts=None, conflicts=None):
    # Observe only the browser's successful, native detail loads. Never persist a
    # response body, headers, account data or any off-screen post as evidence.
    edges = {}
    for response in getattr(scan, "detail_views", ()):
        u = urlsplit(response.url)
        if (
            u.scheme != "https"
            or u.netloc not in ("x.com", "www.x.com", "api.x.com", "api.twitter.com", "twitter.com")
            or u.path.rstrip("/").split("/")[-1] != "TweetDetail"
        ):
            continue
        try:
            for key, values in detail_edges(response.json(), ids, facts).items():
                edges.setdefault(key, set()).update(values)
        except Exception:
            continue
    if conflicts is not None:
        conflicts.update(key for key, vals in edges.items() if len(vals) > 1)
    return {key: next(iter(values)) for key, values in edges.items() if len(values) == 1}


def scope(posts, target, parents, diagnostics, dom=None, facts=None, conflicts=None):
    """Walk exact parents, never assume the next card or a quote is a reply."""
    dom = dom or {}
    lookup = {p["id"]: p for p in posts}
    if target not in lookup or len(posts) != len(lookup):
        diagnostics["reply_scope"] = "unverified"
        return
    # A rendered recommendation can precede the heading. Only a distinct,
    # unambiguous conversation of the visible card proves that it is unrelated.
    # Reply counts may change between native pages. A different conversation
    # for the same ID, however, invalidates every path through that ID.
    threads = {k: {cid for cid, _ in v} for k, v in (facts or {}).items()}
    info = {}
    for k, ids in threads.items():
        if len(ids) == 1:
            counts = {n for _, n in facts[k] if type(n) is int and n >= 0}
            info[k] = (next(iter(ids)), max(counts, default=None))
    ambiguous = {k for k, ids in threads.items() if len(ids) > 1} | set(conflicts or ())
    if target in ambiguous:
        diagnostics.update(
            reply_scope="unverified", scope_incomplete=True, conversation_conflict=True
        )
        return
    thread, count = info.get(target, (None, None))
    other = {k for k, (cid, _) in info.items() if thread and cid != thread}
    after = [k for k in dom.get("after", ()) if k not in other]
    parent = parents.get(target)
    if parent and parent != target and parent in lookup and parent not in other | ambiguous:
        # Parent may itself be a reply. Keep only a platform-observed direct edge.
        lookup[target]["visible_parent_id"] = parent
    replies, hits = [], []
    by_thread = 0
    for key, post in lookup.items():
        if key == target or key in other or ("after" in dom and key not in after):
            continue
        cursor, seen = key, set()
        while (
            cursor in lookup
            and cursor not in seen
            and cursor != target
            and cursor not in other
            and cursor not in ambiguous
        ):
            seen.add(cursor)
            cursor = parents.get(cursor)
        if cursor != target:
            # A virtualized parent can be off-screen. Bind a visible
            # child to its native conversation root only, never a subthread.
            if (
                not thread
                or thread != target
                or not cursor
                or cursor in lookup
                or cursor in other
                or cursor in ambiguous
                or not seen
                or any(info.get(k, (None, None))[0] != target for k in seen)
            ):
                continue
            by_thread += 1
        if parents[key] in lookup:
            post["visible_parent_id"] = parents[key]
        post["visible_thread_target"] = target
        replies.append(key)
        if BRAND.search(post["text"]) or BRAND.search(post.get("query_visible_text", "")):
            hits.append(key)
    diagnostics.update(
        visible_reply_ids=replies,
        brand_review_ids=hits,
        visible_replies=len(replies),
        reply_scope="unverified",
        conflicting_edges=len(ambiguous),
        bound_by_conversation=by_thread,
        unassigned_ids=[key for key in after if key and key not in replies],
        missing_cards=sum(k not in lookup for k in after if k),
    )
    direct = [key for key in replies if parents[key] == target]
    reported = diagnostics.get("reported_reply_count")
    diagnostics.update(
        direct_reply_ids=direct,
        nested_replies=len(replies) - len(direct),
        direct_count_gap=max(0, reported - len(direct)) if type(reported) is int else None,
    )
    if replies:
        diagnostics["reply_scope"] = "visible_chain"
        diagnostics["reply_visibility"] = "partial_replies"
    elif (
        diagnostics.get("reported_reply_count") == 0
        and not dom.get("collapsed")
        and (dom.get("empty_boundary") or (count == 0 and dom.get("stable_empty")))
        and count in (None, 0)
        and not dom.get("busy")
        and not dom.get("incomplete")
        and not after
    ):
        diagnostics.update(reply_scope="visible_empty", reply_visibility="zero_replies_reported")
    elif diagnostics.get("reported_reply_count"):
        diagnostics["reply_visibility"] = "replies_unavailable"
    # A "show more" control is not itself a visible reply. It rules out
    # an empty thread, but does not invalidate individually verified edges.
    if dom.get("collapsed"):
        diagnostics["collapsed_replies"] = True
        diagnostics["scope_incomplete"] = True
    if dom.get("busy") or dom.get("incomplete") or any(k not in replies for k in after):
        diagnostics["scope_incomplete"] = True
        diagnostics["scope_busy"] = bool(dom.get("busy"))
        diagnostics["scope_hidden_or_ambiguous"] = bool(dom.get("incomplete"))
        diagnostics["scope_unassigned_cards"] = sum(k not in replies for k in after)


# One atomic snapshot per pass. Recommendations and nested quotes are never evidence.
BOUNDS = r"""arg => {
 const {target,advance=false,verified=[]} = typeof arg === 'string' ? {target:arg} : arg;
 const visible = n => n.getClientRects().length && getComputedStyle(n).visibility === 'visible';
 const primary = document.querySelector('[data-testid="primaryColumn"]');
 if (!primary) return null;
 const own = (root,n) => n.closest('[data-testid=tweet]') === root &&
    !n.closest('[data-testid=quoteTweet]') && visible(n);
 const insideQuote = (root,n) => {
   const container=n.closest('div[role=link][tabindex="0"]');
   return container && root.contains(container) && container!==root &&
          !!container.querySelector('[data-testid=User-Name]');
 };
 const raw = [...primary.querySelectorAll('[data-testid=tweet]')].filter(n =>
     visible(n) && !n.parentElement.closest('[data-testid=tweet]'));
 // Placement wrappers alone are not evidence of an ad on timestamped
 // cards. An explicitly requested original can itself be promoted.
 const ad = n => (!n.querySelector('a[href*="/status/"] time') &&
    !!(n.closest('[data-testid=placementTracking]')||n.querySelector('[data-testid=placementTracking]'))) ||
    [...n.querySelectorAll('[data-testid=promotedIndicator]')].some(s=>own(n,s)) ||
    [...n.querySelectorAll('[data-testid=User-Name] span,[data-testid=User-Name] + div span')].some(s=>
       own(n,s) && !insideQuote(n,s) && !s.closest('a,[data-testid=tweetText]') &&
       /^(?:Ad|Promoted|广告|廣告|推广|推廣|贊助推文)$/.test(s.innerText.trim()));
 const keys = new Map();
 const stamps = new Map();
 for (const n of raw) {
   const links=[...n.querySelectorAll('a[href*="/status/"] time')].filter(t=>own(n,t));
   const primaryLinks=links.filter(t=>!insideQuote(n,t));
   const header=links.filter(t=>t.closest('[data-testid=User-Name]'));
   const exact=links.length===1?links:primaryLinks.length?primaryLinks:header;
   const urls=exact.map(t=>new URL(t.closest('a').href));
   const paths=urls.map(u=>u.protocol==='https:' && /^(www\.)?x\.com$/.test(u.host) &&
     !u.search && !u.hash && u.pathname.match(/^\/(\w{1,15})\/status\/(\d{1,25})(?:\/history)?$/));
   if (!paths.length || paths.some(p=>!p || p[2]!==paths[0][2] || p[1]!==paths[0][1])) continue;
   keys.set(n,paths[0][2]);
   stamps.set(n,{id:paths[0][2],author:paths[0][1],when:exact[0].getAttribute('datetime')});
 }
 const key=n=>keys.get(n)||null;
 const cards = raw.filter(n=>key(n)===target || !ad(n));
 const exact=cards.filter(n=>key(n)===target);
 if (exact.length!==1) return null;
 const root=exact[0], section=root.closest('section,[role=region]')||primary;
 const later=(a,b)=>Boolean(a.compareDocumentPosition(b)&Node.DOCUMENT_POSITION_FOLLOWING);
 const outside=n=>visible(n)&&!n.closest('article,[data-testid=tweet]')&&later(root,n);
 const boundary=[...section.querySelectorAll('h1,h2,h3,[role=heading],[data-testid=cellInnerDiv] [dir=auto]')].find(n=>
   outside(n)&&/^(Discover more|More posts|You might like|发现更多|探索更多|顯示更多|為你推薦|为你推荐)$/i.test(n.innerText.trim()));
 const between=n=>later(root,n)&&(!boundary||later(n,boundary));
 const after=cards.filter(n=>section.contains(n)&&between(n));
 const pending=[...section.querySelectorAll('[role=progressbar],[data-testid=spinner],[aria-busy=true]')].some(n=>
   visible(n)&&!n.closest('video,[data-testid=videoPlayer],[data-testid=tweetPhoto]')&&
   (n.contains(root)||between(n))) || section.getAttribute("aria-busy")==="true";
 const label=n=>(n.innerText||n.getAttribute('aria-label')||'').trim().replace(/\s+/g,' ');
 const controls=[...section.querySelectorAll('button,[role=button]')].filter(n=>outside(n)&&between(n)&&
   /^(?:(?:show|view|load|see).{0,64}(?:repl|spam)|(?:显示|查看|顯示|檢視|加载|載入).{0,36}(?:回复|回覆|垃圾|垃圾訊息))/i.test(label(n)));
 // Public inline disclosure controls only. No hidden-replies routes, safety
 // confirmations, form controls or navigation to another conversation.
 const allowed=/^(?:(?:show|view|load|see)(?: (?:all|additional|more|older|other|\d{1,5})){0,3} repl(?:y|ies)(?: \(\d{1,5}\))?|(?:显示|查看|顯示|檢視|加载|載入)(?:更多|全部|其他)?(?:\s*\d+\s*[条條則个個]?)?\s*(?:更多)?(?:回复|回覆))$/i;
 const probable=/^(?:Show probable spam|显示可能的垃圾信息|顯示可能的垃圾訊息|显示可能是垃圾信息的回复|顯示可能是垃圾訊息的回覆)$/i;
 const permitted=(b,s)=>allowed.test(s)||(probable.test(s)&&b.closest('[data-testid=cellInnerDiv]'));
 const eligible=controls.filter(b=>permitted(b,label(b))&&(!b.ariaLabel||permitted(b,b.ariaLabel.trim()))&&
   !b.matches(':disabled,[aria-disabled=true],[aria-expanded=true],[aria-haspopup]')&&
   !b.closest('a,form,[role=link],[contenteditable=true],[role=dialog],[data-testid=placementTracking]')&&
   !b.querySelector('a,button,input,[contenteditable=true]'));
 const route=/^https:\/\/(?:www\.)?x\.com$/.test(location.origin) &&
    /^(?:\/\w{1,15}|\/i\/web)\/status\/\d+\/?$/.test(location.pathname) &&
    location.pathname.split('/').filter(Boolean).at(-1)===target && !location.search && !location.hash;
 if (advance) {
   if (!route||pending||!eligible.length||[...document.querySelectorAll('[role=dialog]')].some(visible))
      return false;
   let choice=eligible[0];
   if(eligible.length>1){
     // Multiple branches may independently offer the same label. Only
     // select a control adjacent to a uniquely identified, verified branch.
     const verifiedSet=new Set(verified);
     const pairs=eligible.map(b=>{
       const preceding=[root,...after].filter(n=>later(n,b)).at(-1);
       const anchor=key(preceding);
       if(!anchor||!verifiedSet.has(anchor)||!b.closest('[data-testid=cellInnerDiv]'))return null;
       return {button:b,anchor,kind:probable.test(label(b))?'probable':'more'};
     }).filter(Boolean);
     const candidate=pairs.find(p=>pairs.filter(q=>p.anchor===q.anchor&&p.kind===q.kind).length===1);
     if(!candidate)return false;
     choice=candidate.button;
   }
   choice.click();
   return true;
 }
 // innerText drops emoji delivered as Twemoji <img>. Preserve only rendered
 // glyphs, never use arbitrary alt text, hidden nodes or a quoted post.
 const content=n=>{
   if (!n.querySelector('img[alt]')) return n.innerText;
   let parts=[];
   const walk=t=>{
     if(t.nodeType===Node.TEXT_NODE){parts.push(t.nodeValue);return;}
     if(t.nodeType!==Node.ELEMENT_NODE||!visible(t)||t.getAttribute('aria-hidden')==='true'&&t.tagName!=='IMG') return;
     if(t.tagName==='BR'){parts.push('\n');return;}
     if(t.tagName==='IMG'){
       if(/^(?=.{1,32}$)(?=.*[\p{Extended_Pictographic}\p{Regional_Indicator}\u20e3])[\p{Extended_Pictographic}\p{Regional_Indicator}\p{Emoji_Modifier}\ufe0f\u200d\u20e3#*0-9]+$/u.test(t.alt)) parts.push(t.alt);
       return;
     }
     t.childNodes.forEach(walk);
   };
   walk(n);
   return parts.join('');
 };
 const rows=[];
 for(const n of [...cards.filter(x=>later(x,root)).slice(-3),root,...after.slice(0,96)]){
    if(!key(n)||!stamps.get(n).when)continue;
    const nodes=[...n.querySelectorAll('[data-testid=tweetText]')].filter(t=>own(n,t));
    const bodies=nodes.filter(t=>!insideQuote(n,t));
    if(bodies.length>1)continue;
    const text=bodies.length?content(bodies[0]):'';
    const media=[...n.querySelectorAll('[data-testid=tweetPhoto] img,[data-testid=videoPlayer] video,[data-testid=videoPlayer] > div,[data-testid=videoComponent] video,[data-testid="card.wrapper"] img')].some(m=>own(n,m)&&!insideQuote(n,m));
    if(!text.trim()&&n!==root&&(!media||n.querySelector('[aria-busy=true],[role=progressbar]'))) continue;
    rows.push({...stamps.get(n),text,context:n.innerText.slice(0,2000)});
 }
 const empty=[...section.querySelectorAll('[data-testid=emptyState],[role=status]')].some(n=>outside(n)&&
    /^(no replies yet|be the first to reply|暂无回复|尚無回覆)[.!。]?$/i.test(n.innerText.trim()));
 return {after:after.map(key),rows,busy:pending,filtered_promotions:raw.length-cards.length,
    incomplete:after.some(n=>!key(n)),ambiguous_cards:after.filter(n=>!key(n)).length,
    collapsed:controls.length>0,eligible_controls:eligible.length,unknown_controls:controls.length-eligible.length,
    empty_boundary:Boolean(boundary||empty),recommendation_articles:cards.filter(n=>boundary&&later(boundary,n)).length};
}"""


# The fallback locator is independently tied to the requested permalink.
TWEET_TEXT = (
    "n=>{ const visible=t=>t.getClientRects().length && getComputedStyle(t).visibility==='visible'; "
    + BOUNDS[BOUNDS.index("const content=n=>") : BOUNDS.index("const rows=[];")]
    + "return content(n);}"
)


FEED = r"""cards => cards.slice(0,100).flatMap(card=>{
 const visible=n=>n.getClientRects().length && getComputedStyle(n).visibility!=='hidden';
 if (!visible(card) || card.parentElement.closest('article') || card.querySelector('[data-testid=promotedIndicator]') && !card.querySelector('time')) return [];
 const own=n=>n.closest('article')===card&&!n.closest('[data-testid=quoteTweet]')&&visible(n);
 const links=[...card.querySelectorAll('a[href*="/status/"]')].filter(own);
 const stamps=links.filter(n=>[...n.querySelectorAll('time')].some(own));
 const paths=[...new Set((stamps.length?stamps:links).map(n=>new URL(n.href)).filter(u=>
   u.protocol==='https:' && ['x.com','www.x.com'].includes(u.host) && !u.search && !u.hash &&
   /^\/\w{1,15}\/status\/\d{1,25}(?:\/history)?$/.test(u.pathname)).map(u=>u.pathname.replace(/\/history$/,'')))];
 let texts=[...card.querySelectorAll('[data-testid=tweetText]')].filter(own);
 if(!texts.length) texts=[...card.querySelectorAll('div[lang][dir="auto"]')].filter(own);
 return paths.length===1 && texts.length===1 && texts[0].innerText.trim() ?
   [{path:paths[0],text:texts[0].innerText.trim(),context:card.innerText.slice(0,2000)}] : [];
})"""


def feed_rows(articles):
    rows = articles.evaluate_all(FEED)
    for row in rows:
        match = re.fullmatch(r"/([a-zA-Z0-9_]{1,15})/status/([0-9]{1,25})", row["path"])
        if not match or not row["text"].strip():
            continue
        yield dict(
            id=match[2],
            url="https://x.com" + row["path"],
            author_id="@" + match[1],
            text=row["text"],
            source_event_at=((int(match[2]) >> 22) + 1288834974657) / 1000,
            query_visible_text=row["context"][:2000],
            context="",
            context_status="missing",
        )
