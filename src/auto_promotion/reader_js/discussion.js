({target, advance}) => {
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
}
