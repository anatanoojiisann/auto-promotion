"""Read the two native thread views for a text reply with a saved X receipt."""

from urllib.parse import urlparse


def direct_reply_visible(page, parent_url, reply_url, *, reply_view):
    """Require the linked root and direct reply rows, not general thread membership."""
    return page.evaluate(
        r"""({parent, reply, replyView}) => {
            const visible = n => !!n && n.getClientRects().length > 0 &&
                getComputedStyle(n).visibility === 'visible';
            const path = value => {
                try {
                    if (!value) return '';
                    const url = new URL(value, location.origin);
                    if (!['x.com','www.x.com'].includes(url.hostname) || url.protocol !== 'https:' ||
                        url.port || url.search || url.hash) return '';
                    return url.pathname.toLowerCase();
                } catch {
                    return '';
                }
            };
            if (path(location.href) !== (replyView ? reply : parent)) return false;
            const heading = 'h1,h2,h3,[role=heading]';
            const sections = [...document.querySelectorAll('main section')].filter(section =>
                [...section.querySelectorAll(heading)].some(h =>
                    visible(h) && !h.closest('article') && h.textContent.trim() === 'Conversation'));
            if (sections.length !== 1) return false;
            const section = sections[0];
            const discover = [...section.querySelectorAll(heading)].find(h =>
                visible(h) && !h.closest('article') && h.textContent.trim() === 'Discover more');
            const cards = [...section.querySelectorAll('article')].filter(a =>
                visible(a) && !a.parentElement.closest('article') && (!discover ||
                    (a.compareDocumentPosition(discover) & Node.DOCUMENT_POSITION_FOLLOWING)));
            const exact = target => cards.filter(card =>
                [...card.querySelectorAll('a[href]')].filter(a =>
                    visible(a) && a.closest('article') === card && path(a.getAttribute('href')) === target
                ).length === 1);
            const roots = exact(parent), replies = exact(reply);
            if (roots.length !== 1 || replies.length !== 1 || roots[0] === replies[0]) return false;
            const [root] = roots, [child] = replies;
            const rootRow = root.closest('li[data-index]'), childRow = child.closest('li[data-index]');
            if (!rootRow || !childRow || !rootRow.parentElement.isSameNode(childRow.parentElement))
                return false;
            const list = rootRow.parentElement;
            if (!list.matches('ul') || list.parentElement.closest('li[data-index]') ||
                list.firstElementChild !== rootRow || rootRow.dataset.index !== '0') return false;
            const childIndex = [...list.children].indexOf(childRow);
            if (childIndex < 1 || childIndex > 24 || childRow.dataset.index !== String(childIndex)) return false;
            for (const row of [rootRow, childRow]) {
                const articles = [...row.querySelectorAll('article')].filter(visible);
                if (articles.length !== 1) return false;
            }
            const focused = (replyView ? child : root).closest('[data-navigation-stop]');
            const linked = (replyView ? root : child).closest('[data-navigation-stop]');
            if (!focused || focused.hasAttribute('data-href') || focused.hasAttribute('role') ||
                !linked?.matches('[role=link][data-href]') ||
                path(linked.getAttribute('data-href')) !== (replyView ? parent : reply)) return false;
            // The reply's permalink must show exactly one ancestor. A parent
            // branch on its own can also contain indirect replies.
            return !replyView || (list.children.length === 2 && childIndex === 1);
        }""",
        {
            "parent": urlparse(parent_url).path.casefold(),
            "reply": urlparse(reply_url).path.casefold(),
            "replyView": reply_view,
        },
    )


def native_parent(views, child_id, parent_id):
    """Return a three-state answer for a visible pair on a single receipt page."""
    from ..x_visible_thread import detail_edges

    parents = set()
    incomplete = False
    for response in views:
        try:
            endpoint = urlparse(response.url)
            if (
                endpoint.scheme != "https"
                or endpoint.netloc not in ("x.com", "www.x.com", "api.x.com")
                or endpoint.path.rstrip("/").split("/")[-1] != "TweetDetail"
                or response.status != 200
            ):
                continue
            edges = detail_edges(response.json(), {child_id, parent_id})
            parents.update(edges.get(child_id, ()))
        except Exception:
            incomplete = True
    if parents - {parent_id}:
        return False
    if incomplete:
        return False
    return True if parents == {parent_id} else None


PAIR = r"""({parent,child})=>{
 const linkPath = value => {
   try{
     const u=new URL(value,location.origin);
     if(u.protocol!=='https:' || !['x.com','www.x.com'].includes(u.host) ||
          u.search || u.hash || u.username || u.password) return '';
     return u.pathname.toLowerCase().replace(/\/history$/,'');
   }catch{return ''}
 };
 if(linkPath(location.href)!==child || parent===child) return false;
 const visible=n=>n.getClientRects().length && getComputedStyle(n).visibility==='visible';
 const root=document.querySelector('[data-testid=primaryColumn]') || document.querySelector('main');
 if(!root) return false;
 const cards=[...root.querySelectorAll('article,[data-testid=tweet]')].filter(n=>
    visible(n) && !n.parentElement.closest('article,[data-testid=tweet]') && !n.closest('[data-testid=quoteTweet]'));
 const match=path=>cards.filter(c=>{
    const anchors=[...c.querySelectorAll('a[href*="/status/"]')].filter(a=>visible(a)
      && !a.closest('[data-testid=quoteTweet]') && a.closest('article,[data-testid=tweet]')===c);
    const stamps=anchors.filter(a=>a.querySelector('time'));
    const paths=new Set((stamps.length ? stamps : anchors).map(a=>linkPath(a.href)).filter(Boolean));
    return paths.size===1 && paths.has(path);
 });
 const a=match(parent), b=match(child);
 return a.length===1 && b.length===1 && a[0]!==b[0] &&
    !!(a[0].compareDocumentPosition(b[0])&Node.DOCUMENT_POSITION_FOLLOWING);
}"""


def settle_pair(browser, views, target, reply):
    """Bounded observation in the same native page, without navigation or extra requests."""
    # Reply cards can render before either the directly linked parent or its
    # TweetDetail response. Keep the listener through the settling interval.
    for n in range(8):
        browser.page.wait_for_timeout(600)
        browser.check_state()
        if not views:
            continue
        # Do not parse the body of a response while the page is still loading.
        # Wait just for the DOM. The verifier independently checks all the edges.
        if n >= 1:
            try:
                ready = browser.page.evaluate(
                    PAIR,
                    dict(
                        parent=urlparse(target).path.casefold(),
                        child=urlparse(reply).path.casefold(),
                    ),
                )
            except Exception:
                return
            if ready is True:
                return


def observed_pair(page, views, target, reply):
    """Only use an exact direct edge. An earlier ancestor or a same-author post is insufficient."""
    import re

    paths = []
    for url in (target, reply):
        u = urlparse(url)
        if (
            u.scheme != "https"
            or u.netloc not in ("x.com", "www.x.com")
            or u.query
            or u.fragment
            or not re.fullmatch(r"/[A-Za-z0-9_]{1,15}/status/[0-9]{1,25}", u.path)
        ):
            return False
        paths.append(u.path.casefold())
    if not views:
        return None
    try:
        shown = page.evaluate(PAIR, dict(parent=paths[0], child=paths[1]))
    except Exception:
        return False
    proof = native_parent(views, paths[1].split("/")[-1], paths[0].split("/")[-1])
    if proof is False:
        return False
    return proof if shown is True else None
