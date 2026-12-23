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
  const snapshots = [];
  const reelPages = {attempts:0, advanced:0};
  const rounds = input.group ? 5 : input.target ? (reel ? 4 : 3) : 1;
  for (let round = 0; round < rounds; round++) {
  const data = await page.evaluate(({target,postContext}) => {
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
      if (top.length===1 && !bound.length && (postContext || [...scopeRoot.querySelectorAll('a[href]')].some(exact)))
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
      text: ownText(a).slice(0,post ? (postContext ? 16000 : 10000) : 2800),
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
      }).filter(a => /^https:\/\/www\.facebook\.com\//.test(a.href)).slice(0,postContext ? 64 : 16)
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
  }, {target: input.target, postContext: input.postContext});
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
  const post_story = input.postContext ? await page.evaluate(POST_STORY, input.target) : undefined;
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
  return {...(input.postContext ? snapshots.at(-1) : snapshots[0]), post_story, original, comment_control, context, controls, articles, reel_pages:reelPages, read_state:"observed", observed_at:Date.now()/1000, identity_observed_at, coverage_complete:false, chronological_order_verified:false, pages_observed:rounds, reel_comment_control_opened:reelCommentControlOpened, external_interactions:0};
} catch (error) {
  return {read_state:"error", failure_step:step, reason:error?.name === "TimeoutError" ? "BrowserTimeout" : "BrowserReadFailed", external_interactions:0};
} finally { await page.close().catch(() => {}); }
