(() => {
  "use strict";
  const used = new Set();
  let prepared;
  let instagramCommentsOpened = false;
  const visible = (node) => node.getClientRects().length > 0 && getComputedStyle(node).visibility !== "hidden";
  const text = (node) => (node?.innerText || node?.textContent || "").trim();
  const normalize = (value) => String(value).replace(/\s+/g, " ").trim();
  function instagramMedia(url) {
    if (url.protocol !== "https:" || !["www.instagram.com", "instagram.com"].includes(url.host) ||
        url.username || url.password) return null;
    const match = /^\/(?:([\w.]+)\/)?(?:p|reel|reels)\/([\w-]+)(?:\/c\/(\d+)(?:\/r\/(\d+))?)?\/?$/.exec(url.pathname);
    if (!match) return null;
    const comment = url.searchParams.get("comment_id"), reply = url.searchParams.get("reply_comment_id");
    if (url.searchParams.getAll("comment_id").length > 1 || url.searchParams.getAll("reply_comment_id").length > 1 ||
        (comment !== null && !/^\d+$/.test(comment)) || (reply !== null && !/^\d+$/.test(reply)) ||
        (match[3] && comment && match[3] !== comment) || (match[4] && reply && match[4] !== reply) ||
        ((match[4] || reply) && !(match[3] || comment))) return null;
    return {author: match[1]?.toLowerCase() || "", id: match[2],
            comment: match[3] || comment || "", reply: match[4] || reply || ""};
  }
  function targetKey(value) {
    const url = new URL(value);
    if (["www.instagram.com", "instagram.com"].includes(url.hostname)) {
      const media = instagramMedia(url);
      return media ? ["instagram", media.id, media.comment, media.reply].join("/") : url.origin + url.pathname.replace(/\/$/, "") + url.search;
    }
    const id = url.pathname === "/profile.php" ? url.searchParams.get("id")
      : (url.searchParams.get("story_fbid") || url.searchParams.get("fbid"));
    return url.origin + url.pathname.replace(/\/$/, "") + (id ? "?post=" + id : "");
  }
  function disabledControl(node) {
    return !!(node.disabled || node.readOnly || node.closest(
      '[inert],[aria-disabled=true],[aria-readonly=true],fieldset[disabled],[aria-hidden=true]'));
  }
  function submitButtons(scope, editor) {
    const form = editor?.closest("form");
    if (location.hostname === "www.facebook.com" && editor) {
      // Limit matching to the nearest composer, never the whole action bar.
      // FB can put the send icon beside the form or label only its SVG.
      const strong = /^(?:post (?:a |your )?comment|send (?:a |your )?(?:reply|comment)|submit comment|post reply|貼文留言|贴文留言|發佈留言|發布留言|發表留言|傳送留言|送出留言|发送评论|发布评论|发表评论|發佈評論|發表評論|发布留言|发表留言|发表回复|发布回复)$/i;
      const brief = /^(?:post|send|publish|submit|发布|發佈|發布|发表|發表|发送|發送|傳送|送出)$/i;
      // Lexical can mount the submit icon several wrappers above the editor.
      // Stop at the composer boundary, even when the visual icon sits next to the form.
      if (!scope?.contains(editor) || (form && !scope.contains(form))) return [];
      const excluded = 'a,[inert],[aria-hidden=true],nav,[role=navigation],[role=menu],[role=log]';
      const owner = editor.closest(facebookArticleSelector);
      const dialog = editor.closest('[role=dialog]');
      for (let box=editor.parentElement, depth=0; box && scope.contains(box) && depth<40;
           box=box.parentElement, depth++) {
        if (visibleAll(box,editorSelector).length !== 1 || box.closest(excluded)) break;
        if (form && box!==form && form.contains(box)) continue;
        const outsideForm = box!==form && (!form || !form.contains(box));
        if (outsideForm && (box===scope || box.matches(facebookArticleSelector) ||
            visibleAll(box,'article,[role=article],video,nav,[role=feed],[role=menu],form')
              .some(n=>n!==form && !n.contains(editor)))) break;
        const controls=visibleAll(box,'button,[role=button],input[type=submit]').filter(n=>{
          if (n.contains(editor) || editor.contains(n) || n.closest(excluded) ||
              (n.closest('form') && n.closest('form')!==form) || (n.form && n.form!==form) ||
              (n.hasAttribute('form') && (!form || n.form!==form)) ||
              n.closest(facebookArticleSelector)!==owner || n.closest('[role=dialog]')!==dialog) return false;
          const by = (n.getAttribute('aria-labelledby') || '').trim().split(/\s+/).filter(Boolean);
          const refs = by.map(id=>document.getElementById(id));
          if (refs.some(ref=>!ref || !box.contains(ref) || editor.contains(ref) ||
              ref.closest(facebookArticleSelector)!==owner || ref.closest('[role=dialog]')!==dialog)) return false;
          const accessible = by.length ? refs.map(text).join(' ') : n.getAttribute('aria-label');
          const labels = accessible ? [accessible] : [n.getAttribute('title'),n.value,
            n.querySelector('svg[aria-label]')?.getAttribute('aria-label'),
            n.querySelector('svg title')?.textContent,text(n)];
          const local = (form && form.contains(n)) || (depth<=2 && box!==scope);
          const names = labels.filter(Boolean).map(normalize);
          return names.some(l=>strong.test(l) || (local && brief.test(l))) ||
            (!names.length && form && n.form===form && n.matches('button[type=submit],input[type=submit]'));
        });
        if (controls.length) {
          return controls;
        }
        if (box===scope || box.matches(facebookArticleSelector)) break;
      }
      return [];
    }
    const region = form && scope.contains(form) ? form : scope;
    return [...region.querySelectorAll('button,[role=button],input[type=submit]')].filter(node => {
      if (!visible(node)) return false;
      if (region === form && node.matches('button[type=submit],input[type=submit]')) return true;
      const label = normalize(node.getAttribute("aria-label") || text(node));
      if (location.hostname === "www.facebook.com" && /^(貼文留言|贴文留言)$/.test(label)) return true;
      return /^(post|send|comment|post comment|发布|发布评论|发布留言|發佈|發佈留言|發佈評論|发表|发表评论|發表|發表留言|發表評論|发送|發送)$/i.test(label);
    });
  }
  function hasReplyText(article, editor, expected) {
    if (editor.isContentEditable && text(editor)) {
      const copy = article.cloneNode(true);
      for (const draft of copy.querySelectorAll(editorSelector)) draft.remove();
      return normalize(text(copy)).includes(normalize(expected));
    }
    return normalize(text(article)).includes(normalize(expected));
  }
  const editorSelector = 'textarea, [role=textbox]:is([contenteditable=true], [contenteditable=""], [contenteditable=plaintext-only])';
  const visibleAll = (scope, selector) => [...scope.querySelectorAll(selector)].filter(visible);
  const facebookArticleSelector = 'article,[role="article"]';
  const facebookExcluded = 'nav,[role="navigation"],[aria-hidden="true"],[inert]';

  function isFacebookPostLink(href, target) {
    const url = new URL(href, location.href);
    if (url.searchParams.has('comment_id') || url.searchParams.has('reply_comment_id')) return false;
    if (targetKey(url.href) === target) return true;
    // Facebook can link a group post's timestamp through the group feed with
    // multi_permalinks instead of the /posts/ path. Bind both group and post.
    const expected = new URL(target);
    const post = /^\/groups\/([^/]+)\/posts\/(\d+)\/?$/.exec(expected.pathname);
    const group = /^\/groups\/([^/]+)\/?$/.exec(url.pathname);
    const ids = url.searchParams.getAll('multi_permalinks');
    return Boolean(post && group && url.origin === expected.origin && group[1] === post[1] &&
      ids.length === 1 && ids[0] === post[2]);
  }

  function hasFacebookOriginalPost(article, author, target) {
    // Replies are nested articles. Their author links and timestamps belong to
    // the reply even when their URLs use the original post path.
    const links = visibleAll(article, 'a[href]').filter(link => link.closest(facebookArticleSelector) === article);
    return links.some(link => normalize(text(link)) === author && new URL(link.href, location.href).origin === location.origin) &&
      links.some(link => isFacebookPostLink(link.href, target));
  }

  function facebookProfilePostDialog(dialog, author, target) {
    const expected = new URL(target);
    const match = /^\/([A-Za-z0-9._-]+)\/posts\/(?:pfbid[A-Za-z0-9]{15,200}|\d+)\/?$/.exec(expected.pathname);
    if (!match || /^(groups|reel|share|watch)$/i.test(match[1])) return null;
    const editors = visibleAll(dialog, editorSelector);
    if (editors.length !== 1 || editors[0].closest(facebookExcluded)) return null;
    const links = visibleAll(dialog, 'a[href]').filter(link => !link.closest(facebookExcluded));
    const authorLinks = links.filter(link => {
      const url = new URL(link.href, location.href);
      // Numeric profile posts render the author's native link as profile.php?id=...
      // Require exactly the same account number. No aliases or display-name-only match.
      const numeric = /^\d+$/.test(match[1]) && url.pathname === "/profile.php" &&
        url.searchParams.getAll("id").length === 1 && url.searchParams.get("id") === match[1] &&
        !["story_fbid","comment_id","reply_comment_id","fbid"].some(k=>url.searchParams.has(k));
      return normalize(text(link)) === author && url.origin === expected.origin &&
        (numeric || url.pathname.replace(/\/$/, '').toLowerCase() === ('/' + match[1]).toLowerCase());
    });
    const translation = /^(?:see translation|view translation|查看翻译|查看翻譯|显示翻译|顯示翻譯|翻譯年糕)$/i;
    const postLinks = links.filter(link => isFacebookPostLink(link.href, target) &&
      !translation.test(normalize(text(link))) && !translation.test(normalize(link.getAttribute('aria-label') || '')));
    // Some profile posts have a flat dialog header. The exact author and post
    // links must precede the only editor and live outside comment articles.
    // The permalink is stable even when Facebook renders an obfuscated time label.
    const headerPosts = postLinks.filter(link => !link.closest(facebookArticleSelector));
    const headerAuthors = authorLinks.filter(link => !link.closest(facebookArticleSelector));
    if (headerAuthors.length && headerPosts.length) {
      if (headerPosts.length !== 1) return null;
      const [postLink] = headerPosts;
      const beforePost = headerAuthors.filter(link => link.compareDocumentPosition(postLink) & Node.DOCUMENT_POSITION_FOLLOWING);
      if (beforePost.length !== 1) return null;
      const [authorLink] = beforePost;
      if (!(authorLink.compareDocumentPosition(postLink) & Node.DOCUMENT_POSITION_FOLLOWING) ||
          !(postLink.compareDocumentPosition(editors[0]) & Node.DOCUMENT_POSITION_FOLLOWING)) return null;
      return {dialog, article: dialog};
    }
    const articles = visibleAll(dialog, facebookArticleSelector);
    const roots = articles.filter(article => !articles.some(other => other !== article && other.contains(article)));
    if (roots.length !== 1 || authorLinks.filter(link => link.closest(facebookArticleSelector) === roots[0]).length !== 1) return null;
    return facebookProfilePostArticle(dialog, roots[0], postLinks);
  }

  function facebookProfilePostArticle(dialog, article, postLinks) {
    // On this layout the native timestamp is a sibling of the original article.
    const relative = /^\d+\s*(?:h|hr|hrs|hours?|m|min|mins|minutes?|d|days?|w|weeks?|小時|小时|分鐘|分钟|天|週|周)$/i;
    const stamps = postLinks.filter(link => {
      const owner = link.closest(facebookArticleSelector);
      if (owner && owner !== article) return false;
      const label = normalize(text(link));
      const aria = normalize(link.getAttribute('aria-label') || '');
      return relative.test(label) || relative.test(aria) || Boolean(link.querySelector('time[datetime],abbr[title]'));
    });
    return stamps.length === 1 ? {dialog, article} : null;
  }

  function mediaLink(anchor) {
    return instagramMedia(new URL(anchor.href, location.href));
  }
  function profileHandle(anchor) {
    const url = new URL(anchor.href, location.href);
    if (url.origin !== location.origin) return "";
    return (/^\/([\w.]{1,30})\/?$/.exec(url.pathname)?.[1] || "").toLowerCase();
  }
  function instagramPostContext(payload, target) {
    const canonical = document.querySelector('link[rel~="canonical"][href]');
    const canonicalMedia = canonical && mediaLink(canonical);
    if (!canonicalMedia) return {ready: false, waiting: true, reason: "InstagramCanonicalPending"};
    if (canonicalMedia.id !== target.id || canonicalMedia.comment || canonicalMedia.reply) {
      return {ready: false, waiting: true, reason: "InstagramCanonicalMismatch"};
    }
    const editors = visibleAll(document, editorSelector).filter(editor =>
      editor.closest('main,[role=main],[role=dialog]') && editor.closest('form'));
    if (!editors.length) return {ready: false, waiting: true, reason: "InstagramCommentFormUnavailable"};
    if (editors.length !== 1) return {ready: false, reason: "InstagramCommentFormAmbiguous"};
    const [editor] = editors;
    const form = editor.closest('form');
    const boundary = editor.closest('main,[role=main],[role=dialog]');
    const expectedAuthor = String(payload.source_author_id || target.author).replace(/^@/, "").toLowerCase();
    const timestamps = visibleAll(boundary, 'a[href]').filter(anchor => {
      const media = mediaLink(anchor);
      return media?.id === target.id && !media.comment && !media.reply &&
        visibleAll(anchor, 'time[datetime]').length === 1;
    });
    if (!timestamps.length) return {ready: false, waiting: true, reason: "InstagramPostTimestampUnavailable"};
    if (timestamps.length !== 1) return {ready: false, reason: "InstagramPostTimestampAmbiguous"};
    const [stamp] = timestamps;
    const author = mediaLink(stamp).author || expectedAuthor;
    if (!author || (expectedAuthor && author !== expectedAuthor)) {
      return {ready: false, reason: "InstagramPostAuthorMismatch"};
    }
    // Use the largest region shared by the form and the original timestamp
    // that still excludes recommended posts and other comment editors.
    let article;
    for (let node = form.parentElement; node && node !== boundary; node = node.parentElement) {
      if (!node.contains(stamp)) continue;
      if (visibleAll(node, editorSelector).length !== 1 || visibleAll(node, 'a[href]').some(anchor => {
        const media = mediaLink(anchor);
        return media && media.id !== target.id && !media.comment && !media.reply;
      })) break;
      article = node;
    }
    if (!article) return {ready: false, reason: "InstagramPostScopeUnverified"};
    if (!visibleAll(article, 'a[href]').some(anchor => profileHandle(anchor) === author &&
        normalize(text(anchor)).toLowerCase() === author)) {
      return {ready: false, waiting: true, reason: "InstagramPostAuthorUnavailable"};
    }
    if (hasReplyText(article, editor, payload.text)) return {ready: false, reason: "PossibleDuplicateReply"};
    const buttons = submitButtons(form, editor);
    if (buttons.length > 1) return {ready: false, reason: "UniqueReplyControlsRequired"};
    return {ready: true, article, scope: form, editor, source_quote: text(article).slice(0, 2000)};
  }
  // A page may render a separate comment panel. The read-only resolver
  // below never invokes this action. Only the executor can open the thread here.
  const openedThreads = new Set();
  function openCommentThread(region, target) {
    if (openedThreads.has(target) || visibleAll(region,editorSelector).length) return false;
    const button = reelCommentControl(region);
    if (!button) return false;
    openedThreads.add(target);
    button.click();
    return true;
  }
  function facebookOwnerKey(href) {
    let u;
    try { u=new URL(href, location.origin); } catch { return ""; }
    if (u.origin!==location.origin || u.username || u.password || u.hash ||
        ["comment_id","reply_comment_id","story_fbid","fbid","multi_permalinks"].some(k=>u.searchParams.has(k))) return "";
    const path=u.pathname.replace(/\/$/,"");
    if (path==="/profile.php") {
      const ids=u.searchParams.getAll("id");
      return ids.length===1 && /^\d+$/.test(ids[0]) ? "id:"+ids[0] : "";
    }
    if (u.searchParams.has("id") || !/^\/[\w.]+$/.test(path) ||
        /^\/(?:reel|reels|posts|watch|videos|groups|share|settings|search|story\.php|permalink\.php)$/i.test(path)) return "";
    return /^\/\d+$/.test(path) ? "id:"+path.slice(1) : "path:"+path.toLowerCase();
  }
  function reelOwnerProof(target, base=null) {
    const owner={ids:new Set(),urls:new Set(),conflict:false};
    const publication=reelPublication(target,base,owner);
    const story=publication?.reel_story;
    const diag=publication?.clock_diagnostics;
    const keys=new Set([...owner.ids].map(id=>"id:"+id));
    for (const url of owner.urls) {
      const key=facebookOwnerKey(url);
      if (key) keys.add(key);
    }
    const conflict=owner.conflict || diag?.conflict || diag?.limited || story?.author_count>1 ||
      story?.permission_conflict || [...keys].filter(k=>k.startsWith("id:")).length>1 ||
      [...keys].filter(k=>k.startsWith("path:")).length>1;
    return {keys, conflict, name:normalize(story?.author || ""),
      blocked:story?.viewer_can_comment===false, publication};
  }
  // Empty must be explicit and next to this one editor. A caption, the
  // pending comment itself, or an unmounted thread cannot prove an empty list.
  function emptyReelPanel(editor, main) {
    const empty=/^(?:还没有任何评论哦?|还没有评论|尚無留言|還沒有留言|暫無留言|目前沒有留言|目前尚無留言|尚未有留言|還沒有人留言|留言搶頭香|no comments yet|be the first to comment)[!！.。]?$/i;
    for (let p=editor.parentElement,i=0;p && p!==document.body && p!==main && i<40;p=p.parentElement,i++) {
      if (p.querySelector('article,[role=article],video,[role=progressbar],nav,[role=navigation],a[href*="comment_id="]') ||
          text(p).length>3200) break;
      const parts=visibleAll(p,'h1,h2,h3,h4,[role=heading],div,span,p').filter(n=>
        !n.contains(editor) && !editor.contains(n) && !n.closest('form,a,button,[role=button],'+facebookExcluded));
      const lines=parts.map(n=>normalize(text(n)));
      if (lines.some(t=>/^(?:回覆|回复|Reply|分享|Share)$/i.test(t))) break;
      if (lines.some(t=>/^(?:留言|評論|评论|Comments)$/i.test(t)) && lines.some(t=>empty.test(t))) return p;
    }
    return null;
  }
  function facebookReelContext(payload, target, author, proof) {
    const fail = reason => ({ready:false, reason});
    const wait = reason => ({ready:false, waiting:true, reason});
    if (!/^\/reel\/\d+\/?$/.test(new URL(payload.target).pathname)) return fail("ExactTargetRequired");
    const dialogs=visibleAll(document,'[role=dialog]');
    if (dialogs.length>1) return fail("FacebookReelDialogAmbiguous");
    const mains = dialogs.length ? dialogs : visibleAll(document, 'main,[role="main"]');
    if (mains.length !== 1) return wait("FacebookReelMainUnavailable");
    let main = mains[0];
    const allEditors = visibleAll(document, editorSelector);
    // A split panel is admissible only when the exact original header and
    // native comment permalink are in a unique shared, non-body container.
    if (allEditors.length===1 && !main.contains(allEditors[0])) {
      if (dialogs.length) return fail("FacebookReelScopeAmbiguous");
      while (main && main!==document.body && !main.contains(allEditors[0])) main=main.parentElement;
      if (!main || main===document.body) return fail("FacebookReelScopeAmbiguous");
    }
    const editors = visibleAll(main, editorSelector);
    if (!editors.length) {
      return {...wait("FacebookCommentEditorNotReady"), threadRoot:!allEditors.length ? main : null};
    }
    if (editors.length !== 1 || allEditors.length !== 1) return fail("FacebookCommentEditorAmbiguous");
    const editor = editors[0];
    const status=reelEditorStatus(payload.target);
    if (!status || status.count!==1 || status.disabled!==false ||
        disabledControl(editor) || editor.closest(facebookExcluded))
      return wait("FacebookCommentEditorNotReady");
    const owner=proof || reelOwnerProof(payload.target);
    if (owner.blocked) return fail("FacebookCommentsDisabled");
    if (owner.conflict || (owner.name && owner.name!==author)) return fail("FacebookReelAuthorConflict");
    const headers=visibleAll(main,"a[href]").filter(a=>{
      if (a.closest(facebookExcluded+",form,[role=log],[role=listitem],li") ||
          normalize(text(a))!==author || !(a.compareDocumentPosition(editor)&Node.DOCUMENT_POSITION_FOLLOWING)) return false;
      const article=a.closest(facebookArticleSelector);
      // A dialog may wrap the real header in the original article. Do
      // not accept a byline from a comment, reply or nested article.
      return !article || (dialogs.length===1 && !article.parentElement.closest(facebookArticleSelector) &&
        hasFacebookOriginalPost(article,author,target) && !visibleAll(article,"a[href]").some(link=>
          link.closest(facebookArticleSelector)===article && new URL(link.href).searchParams.has("comment_id")));
    });
    const keys=new Set(headers.map(a=>facebookOwnerKey(a.href)));
    if (keys.has("") || keys.size>1 || (owner.keys.size && [...keys].some(key=>!owner.keys.has(key))))
      return fail("FacebookReelAuthorConflict");
    // A single profile link is sufficient only when the exact video story
    // independently supplies its key and author. Never trust a name alone.
    const [key]=keys;
    const bound=!!owner.name && owner.keys.has(key);
    const repeated=headers.length===2 && key?.startsWith("id:");
    if (!bound && !repeated) return wait("FacebookReelAuthorUnverified");
    const expected = new URL(payload.target);
    const validCommentLink = a => {
      const u = new URL(a.href, location.href);
      const ids = u.searchParams.getAll('comment_id');
      return u.origin === expected.origin && u.pathname.replace(/\/$/,'') === expected.pathname.replace(/\/$/,'') &&
        ids.length === 1 && /^\d+$/.test(ids[0]) && !u.searchParams.has('reply_comment_id') &&
        !["story_fbid","fbid","multi_permalinks"].some(k=>u.searchParams.has(k)) &&
        !a.closest(facebookExcluded) && Boolean(a.closest(facebookArticleSelector+",li,[role=listitem]"));
    };
    const empty=owner.name===author && !visibleAll(main,'a[href*="comment_id="]').length &&
      !visibleAll(main,'article,[role=article],[role=progressbar]').length && emptyReelPanel(editor,main);
    let region;
    for (let n = editor.parentElement; n && main.contains(n); n = n.parentElement) {
      if (!headers.every(a => n.contains(a)) || visibleAll(n, editorSelector).length !== 1 ||
          !(empty && n.contains(empty)) && !visibleAll(n, 'a[href]').some(validCommentLink)) continue;
      const unrelated = visibleAll(n, 'a[href]').some(a => {
        const u = new URL(a.href, location.href);
        return u.origin === expected.origin && /^\/reel\/\d+\/?$/.test(u.pathname) &&
          u.pathname.replace(/\/$/,'') !== expected.pathname.replace(/\/$/,'');
      });
      if (unrelated) return fail("FacebookReelScopeAmbiguous");
      region = n; break;
    }
    if (!region) return wait("FacebookOriginalPostNotReady");
    const quote = text(region);
    if (!quote) return fail("SourceTextRequired");
    return {ready:true, article:region, scope:region, editor, source_quote:quote.slice(0,2000),
      authorBasis:bound?"story_profile":"repeated_profile",threadBasis:empty?"explicit_empty":"linked_comment"};
  }
  function facebookTargetContext(payload, author, proof) {
      const target = targetKey(payload.target);
    if (location.origin!=="https://www.facebook.com" || location.hash ||
          targetKey(location.href)!==target ||
          !isFacebookPostLink(payload.target, target) || !isFacebookPostLink(location.href, target)) {
        return {ready: false, reason: "ExactTargetRequired"};
      }
      const dialogs = visibleAll(document, '[role="dialog"]');
      const leaves = dialogs.filter(dialog => !dialogs.some(other => other !== dialog && dialog.contains(other)));
      if (/^\/reel\/\d+\/?$/.test(new URL(payload.target).pathname)) {
        return facebookReelContext(payload, target, author, proof);
      }
      let matches = leaves.flatMap(dialog => visibleAll(dialog, facebookArticleSelector)
        .filter(article => hasFacebookOriginalPost(article, author, target))
        .map(article => ({dialog, article})));
      if (!matches.length) matches = leaves.flatMap(dialog => {
        const candidate = facebookProfilePostDialog(dialog, author, target);
        return candidate ? [candidate] : [];
      });
      if (!matches.length) return {ready: false, waiting: true, reason: "FacebookOriginalPostNotReady"};
      if (matches.length !== 1) return {ready: false, reason: "FacebookOriginalPostAmbiguous"};
      const {dialog, article} = matches[0];
      const editors = visibleAll(dialog, editorSelector);
      if (!editors.length) {
        return {ready:false, waiting:true, reason:"FacebookCommentEditorNotReady",
          threadRoot:leaves.length===1 ? dialog : null};
      }
      if (editors.length !== 1) return {ready: false, reason: "FacebookCommentEditorAmbiguous"};
      const editor=editors[0], owner=editor.closest(facebookArticleSelector);
      if (disabledControl(editor) || editor.closest(facebookExcluded) || (owner && owner!==article) ||
          /reply|回复|回覆|search|搜索|搜尋/i.test(editor.getAttribute("aria-label")||""))
        return {ready:false, reason:"FacebookCommentEditorUnavailable"};
      const quote = text(article);
      if (!quote) return {ready: false, reason: "SourceTextRequired"};
      return {ready:true, article, scope:dialog, editor, source_quote:quote.slice(0,2000),
        authorBasis:"post_header",threadBasis:"exact_post"};
  }
  // Shared read-only projection. No focus, page changes, draft text or authority.
  function facebookComposerReview(targetUrl, original, proof) {
    const result={revision:"fb-composer-v1",target:targetUrl,ready:false,button:"unknown"};
    const fail=reason=>({...result,reason});
    const reel=/^\/reel\/\d+\/?$/.test(new URL(targetUrl).pathname);
    const declared=normalize(original?.author || proof?.name || "");
    const region=visibleAll(document,'[role=dialog]')[0] || document;
    const authors=declared ? [declared] : [...new Set(visibleAll(region,"a[href]").filter(a=>
      !a.closest(facebookExcluded) && (!reel || !a.closest(facebookArticleSelector)) &&
      facebookOwnerKey(a.href)).map(a=>normalize(text(a))).filter(s=>s && s.length<=250))].slice(0,20);
    const matches=[];
    let reason="FacebookOriginalPostNotReady";
    for (const author of authors) {
      const ctx=facebookTargetContext({target:targetUrl}, author, proof);
      if (ctx.ready) matches.push({author,ctx});
      else if (ctx.reason) reason=ctx.reason;
    }
    if (matches.length!==1) return fail(matches.length?"FacebookOriginalPostAmbiguous":reason);
    const {author,ctx}=matches[0];
    const {editor,scope}=ctx;
    if ((editor.value??text(editor)).trim()) return fail("ExistingDraft");
    const controls=submitButtons(scope,editor);
    if (controls.length>1) return fail("UniqueReplyControlsRequired");
    // Many Facebook composers mount or enable their submit button only after input.
    // Successful observation never grants a submit. ap-fill must find it for real.
    const button=!controls.length?"deferred":disabledControl(controls[0])?"disabled_empty":"visible";
    return {...result,ready:true,button,author,author_basis:ctx.authorBasis,thread_basis:ctx.threadBasis};
  }
  // END Facebook structural review
  function inspect(job) {
    const payload = job.payload;
    if (targetKey(location.href) !== targetKey(payload.target)) return {ready: false, reason: "ExactTargetRequired"};
    if (!["comment", "reply"].includes(payload.action)) return {ready: false, reason: "CommentActionRequired"};
    const ig = location.hostname === "www.instagram.com" || location.hostname === "instagram.com";
    if (ig && !instagramMedia(new URL(payload.target))) return {ready: false, reason: "ExactTargetRequired"};
    if (location.hostname === "www.facebook.com" && payload.action === "comment") {
      const author=normalize(payload.source_author_id || payload.recipient_id || "");
      if (!author || !payload.text || (payload.recipient_id && normalize(payload.recipient_id)!==author))
        return {ready:false,reason:"PostAuthorRequired"};
      const ctx=facebookTargetContext(payload,author);
      if (ctx.threadRoot && openCommentThread(ctx.threadRoot,targetKey(payload.target)))
        return {ready:false,waiting:true,reason:"FacebookReelThreadPending"};
      if (!ctx.ready) return ctx;
      const {editor,scope}=ctx;
      const duplicate=ctx.threadBasis==="exact_post" ? [...scope.querySelectorAll('span,[dir=auto]')].some(node=>
        visible(node) && !node.contains(editor) && !editor.contains(node) && normalize(text(node))===normalize(payload.text)
      ) : hasReplyText(scope,editor,payload.text);
      if (duplicate) return {ready:false,reason:"PossibleDuplicateReply"};
      return ctx;
    }
    const containers = visibleAll(document, "article, [role=article]");
    const target = ig && instagramMedia(new URL(payload.target));
    if (target && payload.action === "comment") {
      if (target.comment || target.reply) return {ready: false, reason: "ExactTargetRequired"};
      if (document.querySelector('link[rel~="canonical"][href]') || !containers.length) {
        return instagramPostContext(payload, target);
      }
    }
    const exact = containers.filter((node) => [...node.querySelectorAll("a[href]")].some(
      (link) => targetKey(link.href) === targetKey(payload.target)));
    let candidates = exact;
    if (!exact.length && ig && containers.length === 1 &&
        ![...containers[0].querySelectorAll("a[href]")].some(link => instagramMedia(new URL(link.href)))) {
      candidates = containers;
    }
    if (payload.action === "reply") {
      const url = new URL(payload.target);
      const parent = target ? target.comment : url.searchParams.get("comment_id");
      if (!parent || (target ? target.reply : url.searchParams.has("reply_comment_id"))) {
        return {ready: false, reason: "ParentCommentObservationRequired"};
      }
      const anchors = [...document.querySelectorAll("a[href]")].filter(link =>
        visible(link) && targetKey(link.href) === targetKey(payload.target) &&
        (target ? mediaLink(link)?.comment === parent && !mediaLink(link)?.reply :
          new URL(link.href).searchParams.get("comment_id") === parent &&
          !new URL(link.href).searchParams.has("reply_comment_id")));
      candidates = [...new Set(anchors.map(link => link.closest("[role=article],li")).filter(Boolean))];
    }
    if (candidates.length !== 1) return {ready: false, reason: "UniqueTargetArticleRequired"};
    const article = candidates[0];
    const editors = visibleAll(article, editorSelector);
    if (!editors.length && payload.action === "reply") {
      const replyButtons = [...article.querySelectorAll('button,[role=button]')].filter(node =>
        visible(node) && /^(reply|回复|回覆)$/i.test(node.getAttribute("aria-label") || text(node)));
      if (replyButtons.length === 1) {
        replyButtons[0].click();
        return {waiting: true, ready: false};
      }
    }
    const buttons = submitButtons(article, editors[0]);
    if (editors.length !== 1 || buttons.length > 1 || (!ig && buttons.length !== 1)) {
      return {ready: false, reason: "UniqueReplyControlsRequired"};
    }
    if (hasReplyText(article, editors[0], payload.text)) return {ready: false, reason: "PossibleDuplicateReply"};
    const quote = text(article.querySelector('[data-ad-preview=message],h1,[dir=auto],span')) || text(article);
    if (!quote) return {ready: false, reason: "SourceTextRequired"};
    return {ready: true, article, scope: article, editor: editors[0], button: buttons[0], source_quote: quote.slice(0, 2000)};
  }
  function instagramReceiptLinks(scope, target, identity, expectedText) {
    const stamps = visibleAll(scope, 'a[href] time[datetime]').filter(stamp => {
      const media = mediaLink(stamp.closest('a'));
      return media?.id === target.id && media.comment;
    });
    const anchors = new Set(stamps.map(stamp => stamp.closest('a')));
    const receipts = [];
    for (const anchor of anchors) {
      const media = mediaLink(anchor);
      if (target.comment ? media.comment !== target.comment || !media.reply : media.reply) continue;
      for (let row = anchor.parentElement; row && row !== scope; row = row.parentElement) {
        const rowAnchors = visibleAll(row, 'a[href] time[datetime]').map(stamp => stamp.closest('a'));
        if (new Set(rowAnchors).size !== 1) break;
        const authors = visibleAll(row, 'a[href]').filter(link => {
          const handle = profileHandle(link);
          return handle && normalize(text(link)).toLowerCase() === handle;
        });
        if (authors.length > 1 || (authors.length === 1 && profileHandle(authors[0]) !== identity)) break;
        const matches = visibleAll(row, 'span[dir=auto],div[dir=auto]').some(body =>
          !body.closest('a') && !body.querySelector('time') && text(body) === expectedText);
        if (authors.length === 1 && matches) {
          receipts.push(anchor.href);
          break;
        }
      }
    }
    return receipts;
  }

  function facebookUrl(value) {
    const url = new URL(value, location.href);
    return url.protocol === "https:" && ["facebook.com", "www.facebook.com", "m.facebook.com"].includes(url.host) &&
      !url.username && !url.password && !url.hash ? url : null;
  }

  function facebookReceiptAuthor(href, config) {
    const url = facebookUrl(href);
    if (!url) return false;
    if (url.pathname === "/profile.php") {
      const ids = url.searchParams.getAll("id");
      return ids.length === 1 && /^[0-9]+$/.test(ids[0]) && ids[0] === config.identity;
    }
    const groupUser = /^\/groups\/[^/]+\/user\/([0-9]+)\/?$/.exec(url.pathname);
    if (groupUser) return groupUser[1] === config.identity;
    const registered = facebookUrl(config.profileUrl);
    return Boolean(registered && /^\/[\w.-]+\/?$/.test(url.pathname) &&
      url.pathname.replace(/\/$/, "").toLowerCase() === registered.pathname.replace(/\/$/, "").toLowerCase() &&
      registered.pathname !== "/profile.php");
  }

  function facebookReceiptPost(url) {
    const group = /^\/groups\/[^/]+\/(?:posts|permalink)\/([0-9]+)\/?$/.exec(url.pathname);
    if (group) return "group:" + group[1];
    const post = /^\/[^/]+\/posts\/([^/]+)\/?$/.exec(url.pathname);
    if (post) return "post:" + post[1];
    const reel = /^\/reel\/([0-9]+)\/?$/.exec(url.pathname);
    if (reel) return "reel:" + reel[1];
    const ids = url.searchParams.getAll("story_fbid");
    if (["/story.php", "/permalink.php"].includes(url.pathname) && ids.length === 1 && ids[0]) return "post:" + ids[0];
    return null;
  }

  function facebookReceiptLinks(candidates, job, config) {
    const target = facebookUrl(job.payload.target);
    const post = target && facebookReceiptPost(target);
    const links = new Map();
    if (!post) return links;
    const parent = target.searchParams.get("comment_id");
    const parentReply = target.searchParams.get("reply_comment_id");
    for (const row of candidates) {
      const ownLinks = visibleAll(row, 'a[href]').filter(link => link.closest('[role=article],li') === row);
      if (!ownLinks.length || !facebookReceiptAuthor(ownLinks[0].href, config)) continue;
      for (const link of ownLinks) {
        const url = facebookUrl(link.href);
        if (!url || facebookReceiptPost(url) !== post) continue;
        const comments = url.searchParams.getAll("comment_id"), replies = url.searchParams.getAll("reply_comment_id");
        const [comment] = comments, [reply] = replies;
        if (comments.length !== 1 || !/^[0-9]+$/.test(comment) || replies.length > 1) continue;
        if (parent) {
          if (comment !== parent || !reply || !/^[0-9]+$/.test(reply) || reply === parent || reply === parentReply) continue;
        } else if (replies.length) continue;
        links.set([comment, reply].join("/"), link.href);
      }
    }
    return links;
  }

  function receipt(job, config) {
    const base = {status: "unknown", observed_at: Date.now() / 1000, identity: config.identity};
    if (targetKey(location.href) !== targetKey(job.payload.target)) return base;
    const parent = instagramMedia(new URL(job.payload.target));
    const nativeInstagram = parent && document.querySelector('link[rel~="canonical"][href]');
    const nativeCanonical = nativeInstagram && mediaLink(nativeInstagram);
    if (nativeInstagram && (nativeCanonical?.id !== parent.id || nativeCanonical.comment || nativeCanonical.reply)) {
      return base;
    }
    const receipts = parent ? instagramReceiptLinks(document, parent, config.identity.toLowerCase(), job.payload.text) : [];
    const leaves = nativeInstagram ? [] : visibleAll(document, 'span,[dir=auto]').filter(node =>
      text(node) === job.payload.text && ![...node.children].some(child => text(child) === job.payload.text));
    const candidates = [...new Set(leaves.map(node => node.closest('[role=article],li')).filter(Boolean))];
    if (parent) {
      for (const node of candidates) {
        const authorLink = [...node.querySelectorAll("a[href]")].find(visible);
        const author = authorLink && targetKey(authorLink.href) === targetKey(config.profileUrl);
        const links = [...node.querySelectorAll("a[href]")].map((link) => link.href).filter(href => {
          const child = instagramMedia(new URL(href));
          return child && child.id === parent.id && child.comment &&
            (parent.comment ? child.comment === parent.comment && child.reply : !child.reply);
        });
        if (author && links.length === 1) receipts.push(links[0]);
      }
    }
    const byTarget = config.platform === "facebook" ? facebookReceiptLinks(candidates, job, config) :
      new Map(receipts.map(link => [targetKey(link), link]));
    if (byTarget.size !== 1) return base;
    return {...base, status: "confirmed", verified: true, author_verified: true, parent_verified: true,
            parent_target: job.payload.target, external_reference: [...byTarget.values()][0], observed_text: job.payload.text,
            evidence: "Independent target read contains the exact text, own profile and native comment permalink"};
  }
  function instagramCommentControl(boundary) {
    const commentEditors = visibleAll(boundary, 'textarea,[role="textbox"][contenteditable="true"]').filter(node => {
      const label = [node.getAttribute('aria-label'), node.getAttribute('placeholder'),
                     node.getAttribute('data-placeholder')].filter(Boolean).join(' ');
      return /(?:add|write|leave)\s+(?:a\s+)?comment|添加评论|添加留言|写评论|寫留言|留言/i.test(label);
    });
    return commentEditors.length === 1 ? {
      revision: "ig-comment-control-20261221-v1",
      count: 1,
      disabled: !!commentEditors[0].disabled || !!commentEditors[0].readOnly ||
                commentEditors[0].getAttribute('aria-disabled') === 'true' ||
                commentEditors[0].getAttribute('aria-readonly') === 'true' ||
                !!commentEditors[0].closest('[inert],[aria-disabled="true"],fieldset[disabled]'),
      label: (commentEditors[0].getAttribute('aria-label') || commentEditors[0].getAttribute('placeholder') ||
              commentEditors[0].getAttribute('data-placeholder') || '').slice(0,120)
    } : {revision: "ig-comment-control-20261221-v1", count: commentEditors.length, disabled: null, label: ''};
  }

  function readInstagram(requestedUrl, finalPass) {
    if (location.hostname !== "www.instagram.com") return {read_state:"unobservable", url:location.href};
    if (document.readyState === "loading" || !document.body)
      return {waiting:true,reason:"InstagramDocumentLoading"};
    const requested = new URL(requestedUrl);
    const expected = instagramMedia(requested);
    const links = visibleAll(document, 'a[href]').flatMap(anchor => {
      const url = new URL(anchor.href, location.href);
      const media = instagramMedia(url);
      if (!media || media.comment || media.reply || (expected && media.id !== expected.id)) return [];
      return [{url:"https://www.instagram.com/" + (/\/reel\//.test(url.pathname) ? "reel" : "p") + "/" + media.id + "/",
               text:text(anchor).slice(0,500)}];
    });
    const posts = [...new Map(links.map(item => [item.url, item])).values()].slice(0,100);
    if (!expected) {
      const excerpt = text(document.querySelector('main,[role=main]') || document.body).slice(0,12000);
      if (!posts.length && !/no (?:search )?results|未找到结果|没有找到相关结果/i.test(excerpt)) {
        return {waiting:true,reason:"InstagramSearchResultsNotReady"};
      }
      return {read_state:"observed",url:location.href,body_excerpt:excerpt,posts};
    }
    const landed = instagramMedia(new URL(location.href));
    if (landed?.id !== expected.id || landed.comment || landed.reply) {
      return {waiting:true,reason:"InstagramExactPostNotReady"};
    }
    // A ready document can still contain only the footer and navigation while
    // the exact media, caption and comments load.
    const exact = n => visibleAll(n, 'a[href]').some(a => mediaLink(a)?.id === expected.id);
    const dialogs = visibleAll(document, '[role=dialog]').filter(n =>
      visibleAll(n, 'time[datetime],video').length || exact(n));
    const articles = visibleAll(document, 'article').filter(exact);
    const main = visibleAll(document, 'main,[role=main]')[0];
    const boundary = dialogs.length === 1 ? dialogs[0] : !dialogs.length && articles.length === 1 ?
      articles[0] : !dialogs.length && !articles.length && main && !visibleAll(main,"article").length ? main : null;
    if (!boundary) return {waiting:true,reason:"InstagramPostBoundaryNotReady"};
    const stamped = visibleAll(boundary, 'time[datetime]');
    const scoped = stamped.map(n => (n.closest('a[href]') ? mediaLink(n.closest('a[href]')) : null)).filter(Boolean);
    if (scoped.some(m => m.id !== expected.id))
      return {waiting:true,reason:"InstagramMixedMedia"};
    const excerpt = text(boundary).slice(0,12000);
    const times = stamped.map(node => node.getAttribute('datetime')).filter(Boolean);
    const anchors = stamped.filter(n => {
      const m = (n.closest('a[href]') ? mediaLink(n.closest('a[href]')) : null);
      return m?.id === expected.id && !m.comment && !m.reply;
    });
    const roots = [...new Set(anchors.map(n => n.getAttribute("datetime")).filter(Boolean))];
    // A comment can be newer than the creation time. Only a canonical match can supply a missing root.
    if (!roots.length) {
      const canonical=[...document.querySelectorAll('link[rel="canonical"],meta[property="og:url"]')].map(n=>{
        try{return instagramMedia(new URL(n.href||n.content));}catch{return null;}
      });
      const dates=[...new Set([...document.querySelectorAll('meta[property="article:published_time"]')].map(n=>n.content))];
      if(canonical.length && canonical.every(m=>m?.id===expected.id && !m.comment && !m.reply) && dates.length===1 &&
        /(?:Z|[+-]\d\d:\d\d)$/.test(dates[0]) && Number.isFinite(Date.parse(dates[0]))) {
        roots.push(dates[0]);
        times.unshift(dates[0]);
      }
    }
    const root_time = roots.length === 1 ? roots[0] : null;
    const hasThread = visibleAll(boundary,'a[href]').some(anchor => {
      const link=mediaLink(anchor);
      return link?.id === expected.id && !!(link.comment || link.reply);
    });
    const noComments = !hasThread && /^(?:no comments yet\.?|be the first to comment\.?|暂无评论|还没有(?:人)?评论|還沒有留言)$/im.test(excerpt);
    const comment_state = hasThread ? "visible" : noComments ? "empty" : "unverified";
    // Read only, inside the exact media boundary. The observation is evidence
    // of a visible control and does not establish posting permission.
    const comment_control = instagramCommentControl(boundary);
    const fields = {url:location.href,body_excerpt:excerpt,posts,root_time,comment_state,
                    visible_times:[...new Set(times)].slice(0,30),comment_control};
    if (!root_time || !times.length || excerpt.length < 12) {
      const reason=excerpt.length < 12 ? "InstagramPostBodyNotReady" : "InstagramTimestampUnavailable";
      return finalPass ? {...fields,read_state:"partial",reason} : {waiting:true,reason};
    }
    if (!finalPass && !noComments && !hasThread && !instagramCommentsOpened) {
      const controls = visibleAll(boundary, 'button,[role=button]').filter(node => {
        const label = node.getAttribute("aria-label") || node.querySelector('svg[aria-label]')?.getAttribute('aria-label');
        return /^(comments?|view comments|show comments|评论|查看评论|留言|查看留言)$/i.test(label || "");
      });
      if (controls.length === 1) {
        instagramCommentsOpened = true;
        controls[0].click();
        return {waiting:true,reason:"InstagramCommentsNotReady"};
      }
    }
    if (!noComments && !hasThread && !finalPass) return {waiting:true,reason:"InstagramCommentsNotReady"};
    return {...fields,read_state:"observed"};
  }

  const hoveredTimes = new WeakSet();
  const searchState = {seen:new WeakSet(), count:0, scanned:false};
  function isTimeLabel(label) {
    return /[\u034f\u200b]|\d+\s*(?:h|d|m|天|小時|小时|分鐘|分钟)|昨天|今天|年\d+月/i.test(label);
  }
  // BEGIN shared Facebook search. Also evaluated by the enrolled Tabbit reader.
  // Use only an explicit public post URL supplied on this very page. No
  // URL construction from a numeric ID, no background requests or API calls.
  function searchStoryHints(cards,clean,norm,safePath,rendered,diag,unbound) {
    const byStory=new Map(), matched=new Map(), clockRows=new Map();
    let bytes=0, nodes=0;
    const limited=()=>{diag.limited=1;return new Map();};
    const publicPath=p=>p && !p.startsWith("/groups/") && (p.includes("/posts/") || p.startsWith("/reel/"));
    const add=s=>{
      if(typeof s.id==="string" && s.id.length<=280 && (!s.__typename || s.__typename==="Story") &&
          !s.comment_id && !s.reply_comment_id && !s.is_reshare && /^\d{10}$/.test(String(s.creation_time))) {
        const ms=Number(s.creation_time)*1000;
        if(ms>=Date.UTC(2004,0,1) && ms<=Date.now()){
          if(!clockRows.has(s.id))clockRows.set(s.id,new Set());
          clockRows.get(s.id).add(ms);
        }
      }
      if(typeof s.id!=="string" || !s.id || s.id.length>280 ||
          !(s.__typename==="Story" || s.post_id || s.comet_sections?.timestamp?.story))return;
      if(!byStory.has(s.id))byStory.set(s.id,{urls:new Set(),owners:new Set(),messages:new Set(),deny:false,preferred:new Set(),times:new Set()});
      const h=byStory.get(s.id);
      if(s.is_reshare===true || s.attached_story || s.shareable?.__typename==="Group" ||
          s.to?.__typename==="Group" || s.group || s.comment_id || s.reply_comment_id) h.deny=true;
      const parts=[s,s.comet_sections?.content?.story,s.comet_sections?.timestamp?.story,s.comet_sections?.actor_photo?.story,
                   s.comet_sections?.context_layout?.story,s.comet_sections?.content?.story?.comet_sections?.message?.story];
      for(const v of parts) {
        if(!v || (v.id && v.id!==s.id))continue;
        for (const raw of [v.url,v.permalink_url,v.wwwURL,v.shareable?.url]) {
          const p=safePath(raw);
          if(p?.startsWith("/groups/"))h.deny=true;
          if(publicPath(p)) {
            h.urls.add(p);
            if(raw===v.permalink_url)h.preferred.add(p);
          }
        }
        if(Array.isArray(v.actors)) for(const a of v.actors) {
          if(typeof a?.name==="string" && norm(a.name))h.owners.add(norm(a.name));
        }
        if(typeof v.message?.text==="string" && norm(v.message.text))h.messages.add(norm(v.message.text));
      }
    };
    for(const node of document.querySelectorAll('script[type="application/json"][data-sjs]')) {
      const raw=node.textContent||"";
      if (!raw.includes("Story") && !raw.includes("post_id") && !raw.includes("creation_time"))continue;
      bytes+=raw.length;
      if(bytes>20000000 || raw.length>9000000)return limited();
      let stack;
      try {stack=[JSON.parse(raw)];} catch {continue;}
      while(stack.length) {
        const x=stack.pop();
        if(!x || typeof x!=="object")continue;
        if(++nodes>240000 || byStory.size>1500)return limited();
        if (!Array.isArray(x))add(x);
        for(const v of Object.values(x)) if(v && typeof v==="object")stack.push(v);
      }
    }
    const compact=t=>norm(t).replace(/[\s\u00ad\u202a-\u202e\u2066-\u2069\ufe0f]/gu,"");
    // Only use an absolute calendar minute from the header. Never use an
    // elapsed age, the order of embedded stories or a guessed zone offset.
    const wall=d=>[d.getFullYear(),d.getMonth()+1,d.getDate(),d.getHours(),d.getMinutes()].join("/");
    function headerMinutes(text) {
      const times=new Set();
      const dates=/(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日\s*(?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)|(?:星期|周|週)[一二三四五六日天])?\s*(AM|PM|上午|下午)?\s*(\d{1,2}):(\d{2})(?!\d)/gi;
      for(const m of norm(text).slice(0,400).matchAll(dates)) {
        const [,y,month,day,period,h,min]=m;
        if(Number(h)>23 || (period && (+h<1 || +h>12)) || +min>59)continue;
        const hour=period ? (+h%12)+(/PM|下午/i.test(period)?12:0) : +h;
        times.add([+y,+month,+day,hour,+min].join("/"));
      }
      return times;
    }
    const targets=cards.map(card=>{
      const header=[...card.querySelectorAll("h2,h3,h4,strong,[role=heading],a,[role=link]")].filter(rendered);
      const labels=new Set(header.slice(0,16).map(n=>norm(clean(n))).filter(Boolean));
      const nested=card.querySelector('article,[role=article],a[href*="/groups/"]');
      const text=clean(card);
      const heading=norm(text).replace(/^(?:上線狀態指標 在線上|在线状态指示器 在线)\s*/,"");
      return {card,labels,summary:compact(text).slice(0,4800),nested,heading,minutes:headerMinutes(text)};
    });
    diag.stories=byStory.size;
    for(const [storyId,h] of byStory) {
      h.times=clockRows.get(storyId)||h.times;
      if(h.urls.size)diag.with_address++;
      if(h.messages.size)diag.with_caption++;
      if(h.owners.size)diag.owners++;
      if(h.deny){diag.excluded++;continue;}
      const addresses=h.urls.size===1 ? h.urls : h.preferred;
      if(addresses.size!==1 || h.messages.size!==1 || h.owners.size>1){diag.ambiguous++;continue;}
      const [owner]=h.owners,[msg]=h.messages,[address]=addresses;
      const full=compact(msg);
      if(!/[\p{L}\p{N}]/u.test(full))continue;
      if(h.times.size===1)diag.story_clocks++;
      const minute=h.times.size===1 ? wall(new Date([...h.times][0])) : null;
      // Displayed translations and short previews can have no verbatim
      // source text. Require the unique author and the exact same minute.
      const byClock=targets.filter(t=>minute && !t.nested && owner && owner.length>=2 &&
        t.minutes.size===1 && t.minutes.has(minute) &&
        (t.labels.has(owner) || (t.heading.startsWith(owner) &&
          /^\s*(?:──|·)/.test(t.heading.slice(owner.length)))) &&
        compact(t.heading).indexOf(compact(owner))===0);
      // Compare visible text, including captions clipped behind "See more".
      // A prefix alone needs both the original actor and a visible truncation marker.
      const hits=targets.filter(t=>{
        if(!t.summary || t.nested || full.length<20)return false;
        const who=owner?compact(owner):"";
        const actorPos=who?t.summary.indexOf(who):-1;
        const actor=who.length>=2 && actorPos>=0 && actorPos<240 &&
          (t.labels.has(owner) || (t.heading.startsWith(owner) && /^\s*(?:──|·)/.test(t.heading.slice(owner.length))));
        const exact=t.summary.indexOf(full);
        if(exact>=0 && exact===t.summary.lastIndexOf(full)) {
          if(actor && exact>actorPos)return true;
          // An actor-free record has to be long, verbatim and visible exactly once.
          return !who && full.length>=48 && new Set(full).size>=12;
        }
        if(!actor)return false;
        const min=t.labels.has(owner) && compact(t.heading).startsWith(who) &&
          (!minute || !t.minutes.size || byClock.includes(t)) ? 12 : 44;
        if(full.length<=min)return false;
        const prefix=full.slice(0,min),pos=t.summary.indexOf(prefix);
        if(pos<=actorPos || pos!==t.summary.lastIndexOf(prefix))return false;
        let k=min;
        while(k<full.length && t.summary[pos+k]===full[k])k++;
        if(k<44 && (new Set(full.slice(0,k)).size<7 || !t.minutes.size))return false;
        return /^(?:…|\.{3}|查看更多|显示更多|顯示更多|展開|Seemore)/i.test(t.summary.slice(pos+k));
      });
      // Do not attach unbound story URLs to an arbitrary result card. Expose them
      // separately for an exact public re-read, without a caption or attribution.
      if(!hits.length && byClock.length===1 && (h.urls.size===1 || h.preferred.size===1)) {
        hits.push(byClock[0]);
        diag.clock_matches++;
      } else if(hits.length===1 && byClock.length && !byClock.includes(hits[0])) {
        diag.ambiguous++;
        continue;
      }
      if(!hits.length && full.length>=20 && unbound.length<24 && !unbound.includes(address))unbound.push(address);
      if(hits.length!==1)continue;
      const card=hits[0].card;
      if(!matched.has(card)) matched.set(card,new Set());
      matched.get(card).add(address);
      diag.matched++;
    }
    return matched;
  }
  function facebookSearch(query, state, finalPass) {
    const origin = "https://www.facebook.com", here = new URL(location.href);
    const fail = reason => ({read_state:"unobservable", reason});
    if (here.origin !== origin || !/^\/search\/posts\/?$/.test(here.pathname) || here.hash ||
        here.searchParams.getAll("q").length !== 1 || here.searchParams.get("q") !== query ||
        ["comment_id","reply_comment_id","story_fbid","fbid","multi_permalinks"].some(k=>here.searchParams.has(k)))
      return fail("FacebookReadTargetChanged");
    const rendered = n => n.isConnected && n.getClientRects().length && getComputedStyle(n).visibility==="visible" &&
      !n.closest('[hidden],[inert],[aria-hidden=true],nav,[role=navigation],[role=dialog],aside,[role=complementary],form,[contenteditable=true]');
    const root = [...document.querySelectorAll('main,[role=main]')].find(rendered);
    const wait = () => ({waiting:true,reason:"FacebookSearchLinksPending"});
    if (!root) return finalPass ? fail("FacebookContentUnavailable") : wait();
    const clean = n => (n.innerText || "").replace(/(?:^Facebook\n){3,}/gm,"\n").trim();
    const excerpt = clean(root).slice(0,9000);
    if (/你目前無法查看|目前无法显示此内容|目前無法顯示此內容|this content isn't available|page isn't available/i.test(excerpt.slice(0,380)))
      return fail("FacebookContentUnavailable");
    const safePath = raw => {
      if (!raw || typeof raw!=="string" || raw.length>8000 || /[\x00-\x20\\]/.test(raw)) return "";
      let u;
      try { u = new URL(raw,here); } catch {return "";}
      if (u.origin!==origin || u.username || u.password || u.hash) return "";
      const q=u.searchParams;
      if (["comment_id","reply_comment_id","fbid"].some(k=>q.has(k)) ||
          ["id","story_fbid","multi_permalinks"].some(k=>q.getAll(k).length>1)) return "";
      let p=u.pathname.replace(/\/$/,"");
      if (/^\/groups\/[\w.-]+$/.test(p) && !q.has("story_fbid") && !q.has("id") &&
          /^\d{1,25}$/.test(q.get("multi_permalinks")||"")) p+="/posts/"+q.get("multi_permalinks");
      else if (/^\/(?:permalink|story)\.php$/.test(p) && !q.has("multi_permalinks") &&
          /^\d{1,25}$/.test(q.get("id")||"") && /^(?:\d{1,25}|pfbid[a-zA-Z0-9]{15,200})$/.test(q.get("story_fbid")||""))
        p="/"+q.get("id")+"/posts/"+q.get("story_fbid");
      else if (["id","multi_permalinks","story_fbid"].some(k=>q.has(k))) return "";
      if (!/^\/(?:groups\/[\w.-]+\/(?:posts|permalink)\/\d{1,25}|reel\/\d{1,25}|[\w.-]+\/posts\/(?:pfbid[a-zA-Z0-9]{15,200}|\d{1,25}))$/.test(p) ||
          /^\/(?:groups|reel|share|watch|search)\/posts\//i.test(p)) return "";
      return p;
    };
    const pathOf=a=>safePath(a.getAttribute("href"));
    const norm=t=>String(t||"").normalize("NFC").replace(/[\u034f\u200b\u200e\u200f\u2060\ufeff]/g,"").replace(/\s+/g," ").trim();
    const placeholder=u=>u.origin===origin && !u.username && !u.password &&
      u.pathname.replace(/\/$/,"")===here.pathname.replace(/\/$/,"") &&
      (!u.searchParams.has("q") || (u.searchParams.getAll("q").length===1 && u.searchParams.get("q")===query)) &&
      !["comment_id","reply_comment_id","story_fbid","fbid","multi_permalinks"].some(k=>u.searchParams.has(k)) &&
      (!u.hash || /^#(?:\?|!|[a-zA-Z0-9_-]{1,150})$/.test(u.hash));
    const frame=a=>a.closest('article,[role=article],[data-pagelet^=FeedUnit]') || a.parentElement?.parentElement;
    // Only the same, still-rendered DOM node can claim a previously seen
    // address. Do not transfer addresses by card index or by similar text.
    if (state.page && state.page!==here.href) return fail("FacebookReadTargetChanged");
    state.page=here.href;
    const history=state.history ||= new WeakMap();
    const remember=a=>{
      const p=pathOf(a), f=frame(a);
      if (!p || !f || !rendered(a)) return;
      const stamp=norm(clean(f)).slice(0,600);
      let old=history.get(a);
      if (!old || old.f!==f || old.stamp!==stamp) old={f,stamp,paths:new Set()};
      old.paths.add(p);
      history.set(a,old);
    };
    const recalled=a=>{
      const h=history.get(a);
      if (!h || h.f!==frame(a) || !h.stamp || norm(clean(h.f)).slice(0,600)!==h.stamp || !rendered(a)) return [];
      if (!pathOf(a)) {
        let u;
        try {u=new URL(a.getAttribute("href")||"#",here);} catch {return [];}
        if (!placeholder(u)) return [];
      }
      return [...h.paths];
    };
    // Inspect visible time controls before applying any link limit. No clicks, typing or form events.
    const links=[...root.querySelectorAll('a,[role=link]')].filter(rendered).slice(0,600);
    const timed=[], tags=new Set(), pendingHover=[];
    for (const a of links) {
      if (a.closest('button,[role=button],[role=menuitem]')) continue;
      const t=[a.innerText,a.getAttribute("aria-label"),a.title,a.textContent].join(" ").replace(/[\u034f\u200b]/g,"");
      if (!(a.querySelector("time,abbr,[data-utime]") || /\d+\s*(?:[hmd]\b|天|小時|小时|分鐘|分钟|月|hours?\b|mins?\b)|昨天|今天|剛剛|刚刚|yesterday|\bago\b/i.test(t) ||
            /[\u034f\u200b]/.test(a.textContent||""))) continue;
      let u;
      try { u=new URL(a.getAttribute("href")||"#",here); } catch {continue;}
      if (u.origin!==origin) continue;
      timed.push(a);
      remember(a);
      if (finalPass || state.count>=20 || state.seen.has(a) || !placeholder(u)) continue;
      pendingHover.push(a);
    }
    // A focus change can immediately restore the previous timestamp's "#".
    // Let one control settle per pass. Re-observe all previous links first.
    for(const a of pendingHover.slice(0,1)) {
      state.seen.add(a);
      state.count++;
      const dest=[...a.querySelectorAll("time,abbr,span[dir],span")].find(rendered)||a;
      const rect=dest.getBoundingClientRect();
      const init={bubbles:true,view:window,pointerType:"mouse",isPrimary:true,
        composed:true,clientX:Math.round(rect.x+rect.width/2),clientY:Math.round(rect.y+rect.height/2)};
      dest.dispatchEvent(new PointerEvent("pointerover",init));
      a.dispatchEvent(new PointerEvent("pointerenter",{...init,bubbles:false}));
      dest.dispatchEvent(new MouseEvent("mouseover",init));
      a.dispatchEvent(new MouseEvent("mouseenter",{...init,bubbles:false}));
      dest.dispatchEvent(new MouseEvent("mousemove",init));
      remember(a);
      if (a.matches('a,[role=link][tabindex]')) a.focus({preventScroll:true});
      remember(a);
    }
    for (const a of timed) if (a.isConnected && pathOf(a)) tags.add(a);
    const block='article,[role=article]';
    // Keep embedded shares in their outer result. Never attach a shared caption to one arbitrary URL.
    const cards=[...root.querySelectorAll(block)].filter(n=>rendered(n) && !n.parentElement.closest(block));
    const markers=[...root.querySelectorAll('button[aria-label],[role=button][aria-label]')].filter(b=>
      rendered(b) && /的這則貼文採取|的这篇帖子执行|Actions for .*post/i.test(b.getAttribute("aria-label")));
    const direct=links.filter(a=>pathOf(a)||recalled(a).length);
    for (const node of [...markers,...timed,...direct]) {
      if (cards.some(c=>c.contains(node))) continue;
      let p=node.parentElement;
      for(let depth=0; p && p!==root && depth<10; ++depth,p=p.parentElement) {
        if (p.matches('[role=feed]') || cards.some(c=>p.contains(c)) || markers.filter(m=>p.contains(m)).length>1) break;
        if (!p.querySelector('a[href]')) continue;
        if (p.matches('[data-pagelet^=FeedUnit]') || p.parentElement===root ||
            p.parentElement.matches('[role=feed]') || (clean(p).length>=80 && p.querySelector('button,[role=button]'))) {
          cards.push(p);
          break;
        }
      }
    }
    const search_links=[], articles=[], search_review=[], seen=new Set(), controls=[];
    let missing=0,multiple=0,duplicates=0,skipped=0;
    const visibleCards=cards.slice(0,40);
    const diag={time_recovered:0,story_recovered:0,stories:0,with_address:0,with_caption:0,matched:0,limited:0,
                placeholder:0,other:0,standard:0,anchors:links.length,owners:0,excluded:0,ambiguous:0,
                story_clocks:0,clock_matches:0};
    for (const a of timed) {
      const raw=a.getAttribute("href");
      if(pathOf(a))diag.standard++;else if(!raw || raw==="#" || raw===here.href)diag.placeholder++;else diag.other++;
    }
    const unbound=[];
    const storyHints=finalPass ? searchStoryHints(visibleCards,clean,norm,safePath,rendered,diag,unbound) : new Map();
    for(const card of visibleCards) {
      const found=new Map();
      const summary=clean(card).slice(0,1500);
      for(const a of card.querySelectorAll('a[href],[role=link][href]')) {
        if (!rendered(a)) continue;
        const path=pathOf(a);
        for (const older of recalled(a)) if(!found.has(older)) found.set(older,a);
        if (path && (!found.has(path) || tags.has(a))) found.set(path,a);
      }
      if(!found.size && storyHints.has(card)) {
        for(const candidate of storyHints.get(card)) found.set(candidate,null);
      }
      const paths=[...found.keys()];
      if (paths.length!==1) {
        if (paths.length) multiple++; else missing++;
        search_review.push({reason:paths.length?"multiple_permalinks":"missing_permalink",
                            urls:paths.slice(0,5).map(p=>origin+p),preview:summary.slice(0,160)});
        continue;
      }
      const p=paths[0], a=found.get(p), id=p.split("/").at(-1);
      if(seen.has(id)) { duplicates++;continue; }
      seen.add(id);
      if(articles.length>=24){skipped++;continue;}
      if(!a)diag.story_recovered++;
      else if(pathOf(a)!==p)diag.time_recovered++;
      const href=origin+p, label=a?(a.innerText||a.getAttribute("aria-label")||a.title||"").trim().slice(0,100):"";
      const preview=summary.replace(/\s+/g," ").slice(0,400);
      articles.push({text:summary,links:[{href,text:label}]});
      search_links.push({href,label,preview});
    }
    const pending=timed.some(a=>!pathOf(a));
    if (!finalPass && (!excerpt || !articles.length || pending || missing || !state.scanned)) {
      state.scanned=true;
      return wait();
    }
    for (const a of timed.slice(0,15)) controls.push(pathOf(a) ? "resolved" : "unresolved");
    return {read_state:"observed",layout:"search",url:origin+"/search/posts/?q="+encodeURIComponent(query),
      title:document.title.slice(0,250),body_excerpt:excerpt,articles,search_links,search_review,
      timestamp_controls:controls,comment_state:"unverified",context:[],controls:[],link_diagnostics:diag,
      review_only_urls:unbound.filter(p=>!seen.has(p.split("/").at(-1))).map(p=>origin+p),
      search_stats:{revision:"fb-search-v2",cards:visibleCards.length,unique:articles.length,missing,multiple,duplicates,
                    truncated:Math.max(0,cards.length-40)+skipped,time_controls:timed.length,hovered:state.count}};
  }
  // END shared Facebook search.
  // No editor input, form actions or outgoing job operations.
  let openedReel = "";
  // BEGIN exact public post
  function exactOriginal(targetUrl) {
    const wanted=new URL(targetUrl), here=new URL(location.href);
    const clean=u=>u.pathname.replace(/\/$/,"");
    const detail=u=>["reply_comment_id","comment_id","multi_permalinks","story_fbid","fbid"].some(k=>u.searchParams.has(k));
    const same=u=>u.origin==="https://www.facebook.com" && clean(u)===clean(wanted) && !detail(u);
    if (!same(here) || !same(wanted) || !/\/(?:posts|permalink|reel)\/[a-z0-9]+$/i.test(clean(wanted))) return null;
    const view=n=>n.getClientRects().length && getComputedStyle(n).visibility!=="hidden";
    const row=n=>n.closest('[role="article"],article');
    const abs=s=>{try{return new URL(s,location.href);}catch{return null;}};
    const canonical=[...document.querySelectorAll('link[rel="canonical"],meta[property="og:url"]')].map(n=>abs(n.href||n.content));
    if(canonical.some(u=>!u||!same(u)))return null;
    const anchors=[...document.querySelectorAll("a[href]")].filter(view).filter(n=>{const u=abs(n.href);return u && same(u);});
    const cards=[...new Set(anchors.map(row).filter(Boolean))];
    if (cards.length>1) return null;
    const mains=[...document.querySelectorAll('main,[role="main"]')].filter(view);
    const fallback=canonical.length && mains.length===1 && !mains[0].querySelector('article,[role="article"],[contenteditable="true"],[role="dialog"]') &&
      [...mains[0].querySelectorAll("video")].filter(view).length<=1 ? mains[0] : null;
    const card=cards[0] || fallback;
    const val=n=>(n.innerText||n.textContent||"").trim();
    const unique=values=>{
      const v=[...new Set(values.filter(Boolean))];
      return v.length===1?v[0]:null;
    };
    const meta=name=>unique([...document.querySelectorAll('meta[property="'+name+'"]')].map(n=>n.content));
    const visible=sel=>card?[...card.querySelectorAll(sel)].filter(n=>view(n)&&(row(n)===card || (card===fallback && !row(n)))&&!n.closest('[contenteditable="true"],form')):[];
    if (card && visible('a[href]').some(n=>{
      const u=abs(n.href);
      return u && (detail(u) || (/\/(?:posts|permalink|reel)\//.test(u.pathname) && !same(u)));
    })) return null;
    const text=unique(visible('[data-ad-preview="message"],[data-ad-comet-preview="message"],[data-testid="post_message"]').map(val));
    const iso=s=>s && /(?:Z|[+-]\d\d:\d\d)$/.test(s) && Number.isFinite(Date.parse(s)) ? s : null;
    const date=unique([...anchors.flatMap(n=>[...n.querySelectorAll('time[datetime]')].map(t=>iso(t.getAttribute('datetime')))),
                       canonical.length?iso(meta("article:published_time")):null]);
    const author=unique(visible('h2 a[href],h3 a[href],strong a[role="link"]').map(val));
    const description=canonical.length?meta("og:description"):null;
    if(!text && !date && !description && !author)return null;
    return {url:targetUrl,source:"exact_original",body:text?.slice(0,4000)||null,
      description_hint:description?.slice(0,1800)||null,author:author?.slice(0,160)||null,
      published:date,displayed_time:unique(anchors.map(n=>n.getAttribute("aria-label")||n.title))?.slice(0,120)||null};
  }

  // Shared by the registered Chrome and Tabbit readers. Only inspect public
  // metadata already loaded on the exact Reel. Never return page JSON or IDs.
  function reelPublication(target, base, ownerProof=null) {
    const wanted = new URL(target), id = wanted.pathname.match(/^\/reel\/(\d+)\/?$/)?.[1];
    if (!id || wanted.origin !== "https://www.facebook.com") return base;
    const same = href => {
      if (!href || typeof href !== "string") return false;
      try {
        const u = new URL(href, wanted.origin);
        return u.origin === wanted.origin && !u.username && !u.password && !u.hash &&
          u.pathname.replace(/\/$/,"") === wanted.pathname.replace(/\/$/,"") &&
          !["comment_id","reply_comment_id","fbid","story_fbid","multi_permalinks"].some(k=>u.searchParams.has(k));
      } catch { return false; }
    };
    if (!same(location.href) || !same(target)) return null;
    const references = href => {
      if (same(href)) return true;
      if (typeof href !== "string" || !href.includes("/videos/")) return false;
      try {
        const u = new URL(href, wanted.origin);
        return u.origin===wanted.origin && !u.username && !u.password && !u.search && !u.hash &&
          u.pathname.match(/^\/(?:[\w.-]+\/)?videos\/(\d+)\/?$/)?.[1]===id;
      } catch { return false; }
    };
    const diag = {revision:"reel-story-v2", documents:0, matching_videos:0, matching_stories:0,
      bound_fragments:0, limited:false, conflict:false};
    const times=new Set(), storyIds=new Set(), clocks=[], seeds=new Set(), fragments=[];
    // Keep only the fields of the linked original. Never read a message
    // from a descendant comment, a recommended video or the audio track.
    const stories=[], messages=new Set(), authors=new Set(), rights=new Set();
    const feedbackKeys=new Set(),feedbackRows=[];
    // The exact story and its feedback permission may be in separate
    // fragments. Join only on the original's one opaque feedback ID.
    function collectFeedback(f) {
      if (!f || typeof f!=="object" || (f.__typename && f.__typename!=="Feedback")) return;
      if (typeof f.id==="string" && f.id) feedbackKeys.add(f.id);
      if (typeof f.can_viewer_comment==="boolean") rights.add(f.can_viewer_comment);
    }
    let explicitEmpty=false;
    function addStoryFields(s) {
      if (!allowedStory(s) || !seeds.has(s.id) || s.is_reshare===true ||
          (s.post_id && !posts.has(s.post_id)) ||
          (s.attachments && !ownsMedia(s)) || (s.video && s.video.id!==id)) return;
      if (Array.isArray(s.actors) && s.actors.length===1 && typeof s.actors[0]?.name==="string") {
        authors.add(s.actors[0].name.trim());
        // Only the local matcher sees profile keys, never the serialized reader result.
        if (ownerProof) {
          const a=s.actors[0];
          if (typeof a.id==="string" && /^\d+$/.test(a.id)) ownerProof.ids.add(a.id);
          if (typeof a.url==="string") ownerProof.urls.add(a.url);
        }
      } else if (ownerProof && Array.isArray(s.actors) && s.actors.length>1) ownerProof.conflict=true;
      const caption=s.message?.text;
      if (typeof caption==="string" && caption.trim()) messages.add(caption.trim());
      if (s.message===null || caption==="") explicitEmpty=true;
      const ctx=s.feedback_context?.feedback_target_with_context;
      for(const feedback of [s.feedback,ctx?.feedback,ctx?.ufi_renderer?.feedback,
             ctx?.comet_ufi_summary_and_actions_renderer?.feedback,
             s.comet_sections?.feedback?.story?.id===s.id?s.comet_sections.feedback.story.feedback:null])
        collectFeedback(feedback);
    }
    function add(v) {
      const at = (typeof v==="number" || typeof v==="string") && /^\d{10}$/.test(String(v)) ? Number(v)*1000 :
        typeof v==="string" && /^\d{4}-\d\d-\d\dT.*(?:Z|[+-]\d\d:\d\d)$/.test(v) ? Date.parse(v) : NaN;
      if (Number.isFinite(at) && at>=Date.UTC(2004,0,1) && at<=Date.now()) times.add(Math.floor(at/1000));
    }
    const allowedStory = s => s && typeof s==="object" && (!s.__typename || s.__typename==="Story") &&
      !s.is_reshare && !s.comment_id && !s.reply_comment_id &&
      (!s.permalink_url || references(s.permalink_url)) && (!s.url || references(s.url));
    function rememberStory(story) {
      if (!allowedStory(story)) return;
      diag.matching_stories++;
      add(story.creation_time);
      const header=story.comet_sections?.timestamp?.story;
      if (story.id && typeof story.id==="string") {
        storyIds.add(story.id);
        if (header?.id===story.id && allowedStory(header)) add(header.creation_time);
      }
    }
    // The creation story, its permalink and its publication clock can be
    // three separate untyped result.data objects. Never join on video alone.
    const ownsMedia = s => {
      if (!Array.isArray(s?.attachments) || s.attachments.length!==1) return false;
      const v=s.attachments[0]?.media;
      return v?.__typename==="Video" && v.id===id && (!v.permalink_url || references(v.permalink_url));
    };
    function collect(data) {
      if (!data || typeof data!=="object") return;
      const video=data.video, seed=video?.creation_story;
      if (video?.id===id && (!video.__typename || video.__typename==="Video") &&
          allowedStory(seed) && typeof seed.id==="string" && seed.id && ownsMedia(seed) &&
          references(seed.attachments[0].media.permalink_url)) seeds.add(seed.id);
      if (typeof data.id==="string" && data.id && typeof data.post_id==="string" &&
          /^\d+$/.test(data.post_id) && (data.creation_time!=null || video?.id===id)) fragments.push(data);
    }
    const urls=[...document.querySelectorAll('link[rel=canonical],meta[property="og:url"]')].map(n=>n.href||n.content);
    if (urls.length && urls.every(same)) {
      for (const n of document.querySelectorAll('meta[property="video:release_date"],meta[property="article:published_time"],meta[itemprop="uploadDate"]')) add(n.content);
    }
    if (base?.url===target && base.source==="exact_original") add(base.published);
    let remaining=250000;
    for (const tag of document.querySelectorAll('script[type="application/ld+json"],script[type="application/json"][data-sjs]')) {
      const text=tag.textContent || "";
      if (!text.includes(id)) continue;
      if (text.length>8000000 || ++diag.documents>64) {diag.limited=true;break;}
      let stack;
      try { stack=[JSON.parse(text)]; } catch {continue;}
      let budget=75000;
      while(stack.length && --budget && --remaining>0) {
        const x=stack.pop();
        if (!x || typeof x!=="object") continue;
        if (x.__bbox?.result?.data) collect(x.__bbox.result.data);
        if (typeof x.id==="string" && typeof x.can_viewer_comment==="boolean" &&
            (!x.__typename || x.__typename==="Feedback") && !x.comment_id && !x.reply_comment_id &&
            feedbackRows.length<4096) feedbackRows.push(x);
        if (typeof x.id==="string" && (x.message!==undefined || x.actors || x.feedback || x.feedback_context) &&
            stories.length<4096) stories.push(x);
        if (x["@type"]==="VideoObject" && references(x.url || x["@id"])) add(x.uploadDate || x.datePublished);
        if (String(x.id)===id && (x.__typename==="Video" || references(x.permalink_url))
            && (!x.permalink_url || references(x.permalink_url))) {
          diag.matching_videos++;
          add(x.publish_time);
          if (x.__typename==="Video") rememberStory(x.creation_story);
        }
        if (x.__typename==="Story" || x.comet_sections?.timestamp?.story) {
          if (references(x.permalink_url || x.url)) rememberStory(x);
          if (x.id && x.__typename==="Story" && x.creation_time && allowedStory(x)) clocks.push([x.id,x.creation_time]);
        }
        for (const v of Object.values(x)) if (v && typeof v==="object") stack.push(v);
      }
      if (stack.length) {diag.limited=true;break;}
    }
    for (const [story,at] of clocks) if (storyIds.has(story)) add(at);
    const posts=new Set();
    if (seeds.size>1) diag.conflict=true;
    for (const f of fragments) {
      if (!seeds.has(f.id)) continue;
      if (!allowedStory(f) || !ownsMedia(f) || (f.video && f.video.id!==id)) {diag.conflict=true;continue;}
      if (f.video?.id===id && same(f.url)) posts.add(f.post_id);
    }
    if (posts.size>1) diag.conflict=true;
    if (posts.size===1 && seeds.size===1) {
      for (const f of fragments) {
        if (!seeds.has(f.id)) continue;
        if (!posts.has(f.post_id)) {diag.conflict=true;continue;}
        if (f.creation_time!=null && allowedStory(f) && ownsMedia(f) && f.is_reshare===false) {
          diag.bound_fragments++;
          add(f.creation_time);
        }
      }
      if (diag.bound_fragments) diag.matching_stories++;
    }
    diag.distinct_times=times.size;
    if (times.size>1) diag.conflict=true;
    const result={...(base||{}),url:target,source:"exact_original",clock_diagnostics:diag};
    delete result.published;
    delete result.time_source;
    if (times.size===1 && !diag.limited && !diag.conflict) Object.assign(result,{
      published:new Date([...times][0]*1000).toISOString(),
      time_source:diag.bound_fragments?"exact_reel_creation_story":"exact_reel_publication"});
    if (result.published && diag.bound_fragments && seeds.size===1 && posts.size===1 && stories.length<4096) {
      for(const story of stories) addStoryFields(story);
      // A separate message fragment may reference the exact creation story
      // but not its numeric video ID. Only collect text for this one seed.
      const [keyStory]=seeds;
      let extra=100000, incomplete=false;
      for(const node of document.querySelectorAll('script[type="application/json"][data-sjs]')) {
        const raw=node.textContent||"";
        if(raw.includes(id) || !raw.includes(keyStory) || !raw.includes('"message"'))continue;
        if(raw.length>8000000 || extra<=0){incomplete=true;break;}
        let stack;
        try{stack=[JSON.parse(raw)];}catch{incomplete=true;break;}
        while(stack.length && extra-- > 0) {
          const x=stack.pop();
          if(!x || typeof x!=="object")continue;
          if(x.id===keyStory && allowedStory(x) && !x.attached_story && !x.is_reshare &&
              (!x.post_id || posts.has(x.post_id)) && (!x.attachments || ownsMedia(x)) &&
              (!x.video || x.video.id===id) && typeof x.message?.text==="string" && x.message.text.trim()) {
            if(x.actors && (!Array.isArray(x.actors) || x.actors.length!==1 || !authors.has(x.actors[0]?.name)))incomplete=true;
            else messages.add(x.message.text.trim());
          }
          for(const v of Object.values(x)) if(v && typeof v==="object")stack.push(v);
        }
        if(stack.length){incomplete=true;break;}
      }
      let permissionIncomplete=false;
      if(feedbackKeys.size===1) {
        const key=[...feedbackKeys][0];
        // Permission-only fragments need not contain the numeric video ID.
        let budget=80000;
        for(const node of document.querySelectorAll('script[type="application/json"][data-sjs]')) {
          const raw=node.textContent||"";
          if(raw.includes(id)||!raw.includes("can_viewer_comment")||!raw.includes(key))continue;
          if(raw.length>8000000 || budget<=0) {permissionIncomplete=true;break;}
          let stack;
          try{ stack=[JSON.parse(raw)]; }catch{permissionIncomplete=true;break;}
          while(stack.length && (budget--)>0) {
            const item=stack.pop();
            if (!item || typeof item!=="object")continue;
            if(item.id===key && !item.comment_id && !item.reply_comment_id) collectFeedback(item);
            for(const v of Object.values(item)) if(v && typeof v==="object")stack.push(v);
          }
          if(stack.length) {permissionIncomplete=true;break;}
        }
      }
      if(feedbackKeys.size===1 && feedbackRows.length<4096)
        for(const row of feedbackRows) if(feedbackKeys.has(row.id)) collectFeedback(row);
      const ambiguous=permissionIncomplete || feedbackKeys.size>1 || feedbackRows.length===4096 || rights.size>1;
      const caption=[...messages][0], owner=[...authors][0];
      result.reel_story={
        revision:"reel-fields-v1", message_count:messages.size, author_count:authors.size,
        explicit_empty:explicitEmpty, permission_conflict:ambiguous, feedback_count:feedbackKeys.size,
        viewer_can_comment:!ambiguous && rights.size===1?[...rights][0]:null,
        author:authors.size===1 && owner.length>0 && owner.length<=250?owner:null,
        message:!incomplete && messages.size===1 && caption.length<=4000 && !/(?:…|\.\.\.)\s*$/.test(caption)?caption:null
      };
    }
    return result;
  }

  // Only structural state of the single visible top-level comment editor.
  // Never focus it, return its contents or treat visibility as permission.
  function reelEditorStatus(target) {
    const u=new URL(target), here=new URL(location.href), key=x=>x.pathname.replace(/\/$/,"");
    if (u.origin!=="https://www.facebook.com" || here.origin!==u.origin || key(u)!==key(here) ||
        !/^\/reel\/\d+$/.test(key(u)) || here.hash ||
        ["comment_id","reply_comment_id","story_fbid","fbid","multi_permalinks"].some(k=>here.searchParams.has(k))) return null;
    const vis=n=>n.getClientRects().length && getComputedStyle(n).visibility!=="hidden" &&
      !n.closest('[aria-hidden=true],nav,[role=navigation],[role=log]');
    const dialogs=[...document.querySelectorAll('[role=dialog]')].filter(vis);
    if (dialogs.length>1) return null;
    const region=dialogs[0]||document;
    const candidates=[...region.querySelectorAll('textarea,[role=textbox][contenteditable],[contenteditable=true],[contenteditable=plaintext-only]')];
    const editors=candidates.filter(n=>vis(n) && (n.matches('textarea,[role=textbox]') ||
      (!n.closest('article,[role=article]') && !n.querySelector('[role=textbox]') &&
       /评论|評論|留言|comment/i.test(n.getAttribute('aria-label') || n.getAttribute('data-placeholder') || ''))));
    const state={revision:"reel-editor-v1",count:editors.length,disabled:null,
      editable_nodes:candidates.filter(vis).length,hidden_nodes:candidates.filter(n=>!vis(n)).length,
      dialogs:dialogs.length,placeholder_only:!editors.length &&
        [...region.querySelectorAll('span,[role=button]')].some(n=>vis(n)&&
         !n.closest('article,[role=article],form') &&
         /^(?:写评论|寫留言|撰寫留言|write a comment|comment as .{1,64})(?:…|\.{3})?$/i.test(n.innerText?.trim()))};
    if (editors.length!==1) return state;
    const n=editors[0];
    const label=[n.getAttribute("aria-label"),n.getAttribute("placeholder"),n.getAttribute("data-placeholder")].filter(Boolean).join(" ");
    // An unlabelled textbox needs a native form and a linked top-level
    // comment. Empty panels always require the labelled comment editor.
    const unlabeled=!label.trim() && !!n.closest('form');
    if (n.closest('article,[role=article]') || (!unlabeled && !/评论|評論|留言|comment/i.test(label)) ||
        /回复|回覆|reply|search|搜索|搜尋/i.test(label)) return state;
    const links=[...region.querySelectorAll('a[href*="comment_id="]')].filter(vis);
    const exact=a=>{
      const l=new URL(a.href,location.href);
      return l.origin===u.origin && key(l)===key(u) &&
        l.searchParams.getAll("comment_id").length===1 && /^\d+$/.test(l.searchParams.get("comment_id")) &&
        !["story_fbid","fbid","multi_permalinks"].some(k=>l.searchParams.has(k));
    };
    if (unlabeled && !links.some(a=>exact(a) && !new URL(a.href).searchParams.has("reply_comment_id") &&
        a.closest('article,[role=article],li,[role=listitem]'))) return state;
    for (const a of links) {
      if (exact(a)) continue;
      // A profile beside the real permalink may also carry comment_id.
      // It is never itself a permalink or a reason to accept another Reel.
      const link=new URL(a.href,location.href), row=a.closest('article,[role=article],li,[role=listitem]');
      if (link.origin!==u.origin || !/^\/[\w.]+\/?$/.test(link.pathname) ||
          /^(?:\/(?:reels?|watch|videos?|posts?|groups?|permalink\.php|story\.php))\/?$/i.test(link.pathname) ||
          !row || ![...row.querySelectorAll('a[href*="comment_id="]')].some(b=>vis(b) && exact(b))) return state;
    }
    if (!links.length && ![...region.querySelectorAll('span,div[role=heading]')].some(s=>vis(s) &&
        /^(?:还没有任何评论哦?|还没有评论|尚無留言|還沒有留言|暫無留言|目前沒有留言|目前尚無留言|尚未有留言|還沒有人留言|留言搶頭香|no comments yet|be the first to comment)[!！.。]?$/i.test(s.innerText?.trim()))) return state;
    state.disabled=!!(n.disabled || n.readOnly || (!n.matches("textarea") && !n.isContentEditable) ||
      n.closest('[aria-disabled=true],[aria-readonly=true],[inert],fieldset[disabled]'));
    return state;
  }
  // END exact public post
  let savedOriginal=null;
  let reelCaption = null;
  let captionExpanded = false;
  function captureReelCaption(main, wanted, finalPass) {
    if (!main || visibleAll(main,editorSelector).length || visibleAll(main,'a[href*="comment_id="]').length) return false;
    const links = visibleAll(main,'a[href]').map(a => new URL(a.href)).filter(u => /^\/reel\/\d+\/?$/.test(u.pathname));
    if (!links.some(u=>u.origin===location.origin && u.pathname.replace(/\/$/,"")===wanted) ||
        links.some(u=>u.origin!==location.origin || u.pathname.replace(/\/$/,"")!==wanted)) return false;
    const controls = visibleAll(main,'button,[role="button"]').filter(n =>
      !n.closest('a,input,form,[contenteditable=true],[aria-disabled=true],:disabled') &&
      /^(?:see more|展开|查看更多|顯示更多|顯示完整內容)$/i.test(text(n)));
    if (controls.length===1 && !finalPass && !captionExpanded) {
      captionExpanded=true;
      controls[0].click();
      return true;
    }
    const caption=text(main).slice(0,1800);
    if (caption) reelCaption={wanted,caption};
    return false;
  }
  // BEGIN public Reel control. Self-contained for the Tabbit reader too.
  function reelCommentControl(main) {
    const label = n => (n.getAttribute("aria-label") || "").replace(/\s+/g," ").trim();
    const shown = n => {
      const box = n.getBoundingClientRect();
      const x = box.left + box.width/2, y = box.top + box.height/2;
      return box.width > 0 && box.height > 0 && x >= 0 && y >= 0 && x < innerWidth && y < innerHeight &&
        getComputedStyle(n).visibility !== "hidden" && n.contains(document.elementFromPoint(x,y));
    };
    const buttons = '[role="button"][aria-label],button[aria-label]';
    const candidates = [...main.querySelectorAll(buttons)].filter(n => {
      const counted = /^(?:(?:留言|评论|評論)[,，] ?[\d,.]+\s*(?:則留言|条评论|則評論)|(?:comments?[,，] ?)?[\d,.]+\s+comments?)$/i.test(label(n));
      const plain = /^(?:留言|评论|評論|查看留言|查看评论|comments?|view comments|show comments)$/i.test(label(n));
      if (!(counted || plain) || n.disabled || n.form || n.isContentEditable ||
          n.closest('form,a,[contenteditable=true],[role="textbox"],[aria-disabled="true"],[aria-hidden="true"],[inert]') ||
          n.getAttribute("aria-expanded") === "true" || n.getAttribute("aria-pressed") === "true" || !shown(n)) return false;
      if (counted) return true;
      // The active card may have a bare label while a preloaded card has a count.
      // Require its own on-screen Like + Share toolbar without an editor.
      let p = n.parentElement;
      for (let i=0; p && p!==main && i<8; i++,p=p.parentElement) {
        if (p.querySelector('form,textarea,[contenteditable=true],[role=textbox]')) return false;
        const labels = [...p.querySelectorAll(buttons)].filter(shown).map(label);
        if (labels.some(s=>/^(?:讚|赞|Like)(?:$|[,，])/i.test(s)) &&
            labels.some(s=>/^(?:分享|Share)(?:$|[,，])/i.test(s))) return true;
      }
      return false;
    });
    return candidates.length === 1 ? candidates[0] : null;
  }
  // END public Reel control.

  // A Reel may render its public thread in an unlabelled sibling of main.
  // Only take text from a visible comment row owning a native link to this Reel.
  const expandedCommentLinks = new Set();
  function reelDiscussion(want, main, clicked, finalPass) {
    const key = want.pathname.replace(/\/$/, "");
    const ignore = 'nav,header[role=banner],[role=navigation],[role=menu],[role=log],[role=textbox],form,[contenteditable=true],[aria-hidden=true],[inert]';
    const rendered = n => visible(n) && !n.closest(ignore);
    const links = [...document.querySelectorAll('a[href*="comment_id="]')].filter(rendered);
    const exact = a => {
      let u;
      try { u = new URL(a.href,location.href); } catch { return null; }
      const ids = u.searchParams.getAll("comment_id"), replies = u.searchParams.getAll("reply_comment_id");
      if (u.origin!==want.origin || u.username || u.password || u.pathname.replace(/\/$/, "")!==key ||
          ids.length!==1 || !/^\d+$/.test(ids[0]) || replies.length>1 ||
          (replies.length && (!/^\d+$/.test(replies[0]) || replies[0]===ids[0])) ||
          ["story_fbid","fbid","multi_permalinks"].some(k=>u.searchParams.has(k))) return null;
      const url = new URL(want.origin+key+"/");
      url.searchParams.set("comment_id",ids[0]);
      if (replies.length) url.searchParams.set("reply_comment_id",replies[0]);
      return url.href;
    };
    const rowSelector='[role=article],article,li,[role=listitem]';
    const seen = new Set(), rows = [];
    let sibling=0, matched=0, aux=0, clipped=0;
    const rejected = new Set();
    function sameCommentReference(p,href) {
      // Facebook also decorates the author/profile link with comment_id.
      // Never emit that URL or use it as evidence for a comment.
      let u;
      try { u=new URL(p.href,location.href); } catch { return false; }
      if (u.origin!==want.origin || u.username || u.password) {rejected.add("offsite");return false;}
      const ref = new URL(href);
      const kind=u.pathname.replace(/\/$/,"")===key?"same_reel":
        /^\/reels?\//.test(u.pathname)?"other_reel":
        /^\/photo(?:\.php)?\/?$/.test(u.pathname)?"photo":
        /\/(?:posts?|permalink|story|videos?|groups?|watch|share)(?:\.php)?(?:\/|$)/.test(u.pathname)?"post":
        /^\/(?:profile\.php|[\w.]+)\/?$/.test(u.pathname) && !/^\/(?:reels?|messages|notifications|login|settings|search)\/?$/.test(u.pathname)?"profile":"other";
      const id=u.searchParams.get("comment_id"), target=ref.searchParams.get("comment_id");
      const issue=()=>{rejected.add(kind+"_"+(!id?"missing":id===target?"same":/^\d+$/.test(id)?"different":"opaque"));return false;};
      if (!["profile","photo"].includes(kind) || ["story_fbid","multi_permalinks"].some(k=>u.searchParams.has(k)) ||
          (kind==="profile" && u.searchParams.has("fbid")) || (kind==="photo" && !p.querySelector('img'))) return issue();
      for (const k of ["comment_id","reply_comment_id"]) {
        if (u.searchParams.getAll(k).length>1) return issue();
        const value=u.searchParams.get(k), expected=ref.searchParams.get(k);
        if (value===expected) continue;
        // Some profile anchors use a public comment:<post>_<comment> tag.
        // The numeric Reel permalink is still required and is the only output.
        if (!expected || !/^Y29tbWVud[A-Za-z0-9+/]{4,120}={0,2}$/.test(value||"")) return issue();
        try {
          const ids=/^comment:(\d+)_(\d+)$/.exec(atob(value));
          if (!ids || ids[2]!==expected) return issue();
        } catch { return issue(); }
      }
      return true;
    }
    for (const a of links) {
      const href=exact(a);
      if (!href) continue;
      matched++;
      if (seen.has(href)) continue;
      let row=a.closest(rowSelector);
      if (!row) {
        // Some layouts use a div around the comment + its Reply control.
        for(let p=a.parentElement,i=0;p && p!==main && p!==document.body && i<10;i++,p=p.parentElement) {
          if (p.querySelector('textarea,[role=textbox],form') || p.querySelectorAll('a[href*="comment_id="]').length>1) break;
          if ([...p.querySelectorAll('button,[role=button]')].some(b=>rendered(b) &&
              /^(?:回复|回覆|回應|Reply)$/i.test(normalize(b.innerText||b.getAttribute("aria-label")||"")))) {
            row=p;break;
          }
        }
      }
      if (!row || !rendered(row)) { rejected.add("row_missing");continue; }
      if (row.querySelector('textarea,[role=textbox],[contenteditable=true]')) { rejected.add("contains_editor"); continue; }
      const points=[...row.querySelectorAll('a[href*="comment_id="]')].filter(rendered);
      if (points.some(p=>{
        const u=exact(p);
        if (u) return p.closest(rowSelector)===a.closest(rowSelector) && u!==href;
        if (sameCommentReference(p,href)) { aux++;return false; }
        return true;
      })) { rejected.add("conflicting_links");continue; }
      let body=(row.innerText||"").trim();
      // A parent can contain nested replies. Keep each distinct comment local to its link.
      for (const child of row.querySelectorAll(rowSelector)) {
        if (rendered(child) && !child.contains(a) && child.innerText) body=body.replace(child.innerText,"");
      }
      const timeLabel=normalize(a.innerText||a.getAttribute("aria-label")||"").slice(0,120);
      if (!body || normalize(body)===timeLabel) {rejected.add("no_body");continue;}
      // Expand only the inline disclosure in a verified public comment.
      // Never follow links, open a menu, expand replies, or act in a form.
      if (/(?:…|\.{3})\s*(?:查看更多|顯示更多|展开|展開|See more)(?:\s|$)/i.test(body)) {
        clipped++;
        if (clicked && !finalPass && !expandedCommentLinks.has(href) &&
            expandedCommentLinks.size<4 && a.closest(rowSelector)===row && !row.querySelector('form')) {
          const more=[...row.querySelectorAll('button,[role=button]')].filter(n=>{
            if (n.closest(rowSelector)!==row || !rendered(n) || n.isContentEditable || n.disabled || n.form ||
                n.closest('a,[role=link],form,[contenteditable],[role=textbox],[aria-disabled=true],[aria-haspopup],[aria-controls],[role=menuitem]') ||
                n.getAttribute('aria-expanded')==='true' || n.getAttribute('aria-pressed')!==null) return false;
            const label=normalize(n.innerText||"");
            if (!/^(?:查看更多|顯示更多|展开|展開|See more)$/i.test(label) ||
                normalize(n.getAttribute('aria-label')||label)!==label ||
                !/(?:…|\.{3})\s*(?:查看更多|顯示更多|展开|展開|See more)$/i.test(normalize(n.parentElement?.innerText||""))) return false;
            const b=n.getBoundingClientRect(), x=b.left+b.width/2,y=b.top+b.height/2;
            return b.width>0 && b.height>0 && x>=0 && y>=0 && x<innerWidth && y<innerHeight && n.contains(document.elementFromPoint(x,y));
          });
          if (more.length===1) {
            expandedCommentLinks.add(href);
            more[0].click();
            return {expanding:true};
          }
        }
      }
      if (!main?.contains(row)) sibling++;
      rows.push({text:body.slice(0,3000),links:[{href,text:timeLabel}]});
      seen.add(href);
      if (rows.length>=12) break;
    }
    const editors = [...document.querySelectorAll(editorSelector)].filter(n=>visible(n) &&
       !n.closest('nav,[role=log],[role=menu],[aria-hidden=true],[inert]') &&
       /(?:留言|評論|评论|comment)/i.test(n.getAttribute("aria-label")||n.getAttribute("placeholder")||""));
    const blocks = [...document.querySelectorAll('[role="article"],article')].filter(rendered);
    // Reveal a lazily rendered public timestamp without navigating or focusing any editor.
    if (clicked && !rows.length && !matched) {
      for (const block of blocks.slice(0,20)) {
        if (!/(?:^|\n)(?:回覆|回复|Reply)(?:\n|$)/i.test(block.innerText||"")) continue;
        for (const link of block.querySelectorAll('a[href],[role=link]')) {
          if (!rendered(link) || hoveredTimes.has(link) || !isTimeLabel(link.innerText||link.getAttribute("aria-label")||"")) continue;
          hoveredTimes.add(link);
          const init={bubbles:true,view:window,pointerType:"mouse",isPrimary:true};
          link.dispatchEvent(new PointerEvent("pointerover",init));
          link.dispatchEvent(new MouseEvent("mouseover",init));
        }
      }
    }
    const context=[clicked?"reel_thread_opened_v6":"reel_page_checked_v6",
      "public_rows="+blocks.length,"visible_comment_links="+links.length,"matching_links="+matched,
      "sibling_rows="+sibling,"comment_editors="+editors.length,"profile_refs="+aux,
      "inline_disclosures="+expandedCommentLinks.size,"clipped_rows="+clipped,...rejected];
    if (rows.length) context.push("exact_reel_comment_link");
    const emptyLabel=/^(?:还没有任何评论哦?|还没有评论|尚無留言|還沒有留言|暫無留言|目前沒有留言|目前尚無留言|尚未有留言|還沒有人留言|留言搶頭香|no comments yet|be the first to comment)[!！.。]?$/i;
    // Only accept an explicit empty-state label adjacent to the Reel comment
    // editor on this page. Silence and a missing panel are not evidence.
    let empty="";
    if (clicked && !rows.length && !links.length && editors.length===1 && !text(editors[0]) && !editors[0].value) {
      let reason="panel_missing";
      for(let p=editors[0].parentElement,i=0;p && i<40 && p!==document.body && p!==main;p=p.parentElement,i++) {
        if (p.querySelector('article,[role=article],video,[role=progressbar],nav,[role=navigation]')) {reason="panel_boundary";break;}
        if (p.innerText?.length>2400) {reason="panel_ambiguous";break;}
        const lines=(p.innerText||"").split('\n').map(normalize);
        if (lines.some(t=>/^(?:回覆|回复|Reply|分享|Share)$/i.test(t))) {reason="panel_conflict";break;}
        const label=lines.find(t=>emptyLabel.test(t));
        if (!label) continue;
        if (!lines.some(t=>/^(?:留言|評論|评论|Comments)$/i.test(t))) {reason="panel_no_heading";continue;}
        empty=label;
        context.push("reel_empty_panel="+key.split("/").pop(),"empty_label="+label,"panel_depth="+(i+1));
        break;
      }
      if (!empty) context.push(reason);
    }
    return {rows,context,empty,matched};
  }

  function readFacebook(targetUrl, finalPass) {
    const want = new URL(targetUrl), here = new URL(location.href);
    const fail = reason => ({read_state:"unobservable",reason});
    const path = u => u.pathname.replace(/\/$/,"");
    const search = path(want) === "/search/posts";
    const group = /^\/groups\/[\w.-]+(?:\/(?:about|rules))?$/.test(path(want));
    if (want.origin !== "https://www.facebook.com" || here.origin !== want.origin) return fail("FacebookReadOriginChanged");
    if (/^\/(?:login|checkpoint|challenge|two_step_verification)(?:\/|$)/.test(here.pathname))
      return fail(here.pathname.startsWith("/login") ? "DesktopLoginRequired" : "DesktopPlatformVerification");
    if (path(want) !== path(here) && /\/posts\//.test(want.pathname) && facebookReceiptPost(want) &&
        facebookReceiptPost(want) === facebookReceiptPost(here) && !here.search && !here.hash)
      return {...fail("FacebookReadTargetChanged"),canonical_candidate:here.origin + here.pathname};
    if (path(want) !== path(here) || (search && want.searchParams.get("q") !== here.searchParams.get("q")) ||
        ["comment_id","reply_comment_id","story_fbid","fbid","multi_permalinks"].some(k => here.searchParams.has(k)))
      return fail("FacebookReadTargetChanged");
    const age = performance.now();
    const wait = reason => ({waiting:true,reason});
    if (!finalPass && (document.readyState === "loading" || age < 4100)) return wait("FacebookPageLoading");
    const dialogs = visibleAll(document,'[role="dialog"]').filter(n => !visibleAll(n,'[role="dialog"]').length);
    const main = visibleAll(document,'[role="main"],main')[0];
    const detail = !search && !group;
    const reel = /^\/reel\/\d+$/.test(path(want));
    const currentOriginal=detail ? exactOriginal(targetUrl) : null;
    if (currentOriginal && !openedReel && !dialogs.length) savedOriginal=currentOriginal;
    const original=currentOriginal || (savedOriginal?.url===targetUrl ? savedOriginal : null);
    if (reel && dialogs.length > 1) return fail("FacebookReelDialogAmbiguous");
    if (reel) {
      if (openedReel && openedReel !== path(want)) return fail("FacebookReadTargetChanged");
      if (!main && !dialogs.length) return !finalPass ? wait("FacebookReelLoading") : fail("FacebookContentUnavailable");
      if (!dialogs.length && captureReelCaption(main,path(want),finalPass)) return wait("FacebookReelTextPending");
      const thread = reelDiscussion(want,main,openedReel===path(want),finalPass);
      if (thread.expanding) return wait("FacebookReelTextPending");
      if (main && !dialogs.length && !openedReel && !finalPass && !thread.matched &&
          !visibleAll(main,editorSelector).length && !visibleAll(main,'a[href*="comment_id="]').length) {
        const toggle = reelCommentControl(main);
        if (toggle) {
          openedReel = path(want);
          toggle.click();
          return wait("FacebookReelThreadPending");
        }
      }
      if (!finalPass && (age<11500 || (!thread.rows.length && !thread.empty && age < 24500))) return wait("FacebookReelThreadPending");
      const verified=thread.rows.length>0;
      const caption=main && !visibleAll(main,editorSelector).length && !visibleAll(main,'a[href*="comment_id="]').length &&
        visibleAll(main,'button[aria-label],[role="button"][aria-label]').filter(n=>/^(?:追蹤|关注|Follow )\S/.test(n.getAttribute("aria-label")||"")).length===1
        ? text(main).replace(/(?:\n[\d,.萬万KkMm]+)+$/g,"").slice(0,1800) : "";
      const excerpt=[caption || (reelCaption?.wanted===path(want) ? reelCaption.caption : ""),thread.rows.map(r=>r.text).join("\n\n") || thread.empty].filter(Boolean).join("\n\n");
      const comment_state=verified?"visible":thread.empty?"empty":"unverified";
      const diag=verified||thread.empty?"":thread.matched?"FacebookReelCommentTextUnavailable":
        openedReel?"FacebookReelThreadUnverified":"FacebookReelControlUnavailable";
      // Do not treat text or counters on a preloaded neighbouring card as comments.
      const proof=reelOwnerProof(targetUrl, original);
      const published=proof.publication;
      return {read_state:"observed",url:targetUrl,title:document.title.slice(0,250),layout:"reel",
        original:published,composer_review:facebookComposerReview(targetUrl,published,proof),
        comment_control:openedReel===path(want) && (verified || thread.empty) ? reelEditorStatus(targetUrl) : null,
        body_excerpt:excerpt.slice(0,15500),context:thread.context,articles:thread.rows,
        matched_authors:[],controls:[],context_reason:diag,comment_state,editor_diagnostics:[]};
    }
    const root = detail && dialogs.length === 1 ? dialogs[0] : main;
    if (!root && !finalPass && age < 11500) return wait("FacebookContentPending");
    if (!root) return fail("FacebookContentUnavailable");
    if (search) {
      // A background tab may be older than 11s on the first worker poll.
      // Bound the retry window from the first actual observation, not navigation.
      searchState.started ??= age;
      return facebookSearch(want.searchParams.get("q"),searchState,finalPass || age-searchState.started>=5000);
    }
    const excerpt = text(root).replace(/(?:^Facebook\n){3,}/gm,"\n").slice(0,16000);
    if (/你目前無法查看|目前无法显示此内容|目前無法顯示此內容|this content isn't available|page isn't available/i.test(excerpt.slice(0,380)))
      return fail("FacebookContentUnavailable");
    const linkList = scope => {
      const result = [];
      for (const link of visibleAll(scope,"a[href]")) {
        let u;
        try { u = new URL(link.href); } catch { continue; }
        if (u.origin !== want.origin || /^\/(?:messages|notifications|settings|login|search)(?:\/|$)/.test(u.pathname)) continue;
        const multi = u.searchParams.get("multi_permalinks");
        const m = /^\/groups\/([\w.-]+)\/?$/.exec(u.pathname);
        const url = new URL(want.origin + u.pathname);
        if (m && /^\d+$/.test(multi || "")) url.pathname = "/groups/" + m[1] + "/posts/" + multi + "/";
        for (const key of ["comment_id","reply_comment_id","id","story_fbid","fbid"]) {
          const v = u.searchParams.get(key);
          if (v && /^(?:\d+|pfbid\w+)$/.test(v) && (key!=="id" || /^\/(?:profile|permalink|story)\.php$/.test(u.pathname))) url.searchParams.set(key,v);
        }
        const label = normalize(text(link) || link.getAttribute("aria-label") || link.title || "").slice(0,120);
        if (label || /\/(?:posts|reel|permalink)\//.test(url.pathname)) result.push({text:label,href:url.href});
        if (result.length >= 32) break;
      }
      return result;
    };
    const editors = visibleAll(root,editorSelector);
    const blocks = visibleAll(root,facebookArticleSelector);
    const items = detail ? [root, ...blocks] : blocks;
    if (!finalPass && age < 11500 && (!excerpt || (detail && (!editors.length || !dialogs.length))))
      return wait("FacebookReadContextPending");
    const articles = items.slice(0,14).map(n=>({text:text(n).slice(0,3100),links:linkList(n).slice(0,28)}));
    const controls = visibleAll(root,'button,[role="button"],[role="menuitem"]').map(n=>
      normalize(n.getAttribute("aria-label") || text(n)).slice(0,120)).filter(Boolean).slice(0,85);
    const empty = /还没有任何评论|还没有评论|尚無留言|還沒有留言|暫無留言|目前沒有留言|留言搶頭香|no comments yet|be the first to comment/i.test(excerpt);
    const replies = articles.some(a => a.links.some(l=>l.href.includes("comment_id="))) ||
      /(?:^|\n)(?:回复|回覆|Reply)(?:\n|$)/i.test(excerpt);
    const matched = [];
    let context_reason = "";
    if (detail && !reel && dialogs.length === 1) {
      const names = [...new Set((articles[0]?.links || []).map(l=>l.text).filter(s=>s && s.length < 90 &&
        !/^(上線狀態指標|在线状态|Active status|限時動態|查看翻譯|翻譯年糕)/i.test(s)))].slice(0,12);
      for (const name of names) {
        // Only run the existing read-only context check. No call to fill or submit.
        const info = facebookTargetContext({target:targetUrl},normalize(name));
        if (info.ready) matched.push(name);
        else if (!context_reason) context_reason=info.reason;
      }
    }
    const out = {read_state:"observed",url:targetUrl,title:document.title.slice(0,250),
      layout:detail ? (dialogs.length===1?"dialog":"page") : search?"search":"group",
      original,body_excerpt:excerpt,context:[],articles,controls,matched_authors:matched,
      context_reason:matched.length?"":context_reason,
      comment_state:replies?"visible":empty?"empty":"unverified",
      editor_diagnostics:detail ? editors.map(n=>({label:n.getAttribute("aria-label"),inForm:!!n.closest("form"),
          enabled:!n.disabled && !n.readOnly && n.getAttribute("aria-disabled")!=="true",empty:!(n.value??text(n)).trim()})):[]};
    if (detail) out.composer_review=facebookComposerReview(targetUrl,original);
    if (group) {
      out.group_header=excerpt.split(/\n(?:讨论|討論區|Discussion|Featured|精選|精选)\n/i)[0].slice(0,2400);
      out.group_header_controls=controls.filter(s=>out.group_header.split("\n").some(v=>v.trim()===s));
    }
    return out;
  }

  // Read only the target comment. Never return surrounding rows or unrelated account history.
  const reelIgnored = 'nav,header,[role=navigation],[role=menu],[role=log],form,textarea,[role=textbox],[contenteditable=true],[hidden],[aria-hidden=true],[inert]';
  const reelRow = '[role=article],article,li,[role=listitem]';
  const reelShown = n => visible(n) && !n.closest(reelIgnored);
  const numberId = s => /^[1-9]\d{0,24}$/.test(s);
  function safeFB(href) {
    try {
      const u = new URL(href);
      if (u.origin === 'https://www.facebook.com' && !u.hash && !u.username && !u.password) return u;
    } catch {}
    return null;
  }
  function reelLink(href, post) {
    const url = safeFB(href);
    if (!url || url.pathname.replace(/\/$/,'') !== post || url.searchParams.has('reply_comment_id') ||
        url.searchParams.has('story_fbid') || url.searchParams.has('fbid')) return null;
    const ids = url.searchParams.getAll('comment_id');
    return ids.length === 1 && numberId(ids[0]) ? ids[0] : null;
  }
  function bodyWithEmoji(el) {
    // Keep punctuation, variation selectors and spaces. Never fill gaps from the draft.
    const parts = [];
    function visit(n) {
      if (n.nodeType === 3) { parts.push(n.nodeValue); return; }
      if (n.nodeType !== 1 || !reelShown(n)) return;
      if (n.tagName === 'BR') { parts.push('\n'); return; }
      if (n.tagName === 'IMG') {
        const alt = n.getAttribute('alt') || '';
        parts.push(/^(?=[\s\S]*[\p{Extended_Pictographic}\p{Regional_Indicator}\u20e3])[\p{Extended_Pictographic}\p{Regional_Indicator}\p{Emoji_Modifier}\uFE0F\u200D\u20E30-9*#]+$/u.test(alt) ? alt : '\uFFFC');
        return;
      }
      for (const c of n.childNodes) visit(c);
    }
    visit(el);
    return parts.join('').trim();
  }
  function ownActivity(spec, config) {
    const here = safeFB(location.href);
    const profile = safeFB(config.profileUrl);
    if (!here || !profile || !/^\/(?:me|[\w.]+)\/allactivity\/?$/.test(here.pathname) ||
        here.searchParams.getAll('category_key').length!==1 ||
        here.searchParams.get('category_key')!=='COMMENTSCLUSTER') return {reason:'ActivityUnavailable'};
    const owner = here.pathname.split('/')[1];
    if (owner !== 'me' && owner !== config.identity && profile.pathname !== '/' + owner) return {reason:'ActivityOwnerUnverified'};
    const post = new URL(spec.target).pathname.replace(/\/$/,'');
    const found = new Set();
    for (const link of visibleAll(document,'a[href*="comment_id="]').filter(reelShown)) {
      const id = reelLink(link.href,post);
      if (!id || (spec.comment_id && id!==spec.comment_id)) continue;
      const row = link.closest(reelRow);
      if (!row || !reelShown(row) || row.querySelector(reelRow) ||
          !/^(?:You commented (?:on|in) |[你您](?:评论了|評論了|回應了)|[你您]在[^\n]{1,160}(?:发表了评论|發表了評論|留言了|留下了回應))/i.test(text(row))) continue;
      const links = [...row.querySelectorAll('a[href*="comment_id="]')].filter(reelShown);
      if (links.every(a => reelLink(a.href,post)===id) &&
          visibleAll(row,'[dir=auto],span').some(el => !el.closest('button,[role=button]') && bodyWithEmoji(el)===spec.text))
        found.add(id);
    }
    if (found.size!==1) return {reason:found.size?'ActivityAmbiguous':'ActivityNotVisible',waiting:!found.size};
    return {comment_id:[...found][0],reason:'OwnCommentActivity'};
  }
  function readReelProof(spec, config, finalPass) {
    const target=safeFB(spec.target), here=safeFB(location.href);
    const post=target?.pathname.replace(/\/$/,'');
    const fail = (reason,wait=false) => ({reason,waiting:wait&&!finalPass});
    if (!target || target.search || !/^\/reel\/[1-9]\d{0,24}$/.test(post) || !here ||
        here.pathname.replace(/\/$/,'')!==post || here.searchParams.has('reply_comment_id') ||
        (here.searchParams.has('comment_id') && (!spec.comment_id || reelLink(here.href,post)!==spec.comment_id)))
      return fail('WrongReel');
    if (document.querySelector('input[type=password],iframe[src*="captcha"],form[action*="checkpoint"]')) return fail('AccessCheck');
    const links=visibleAll(document,'a[href*="comment_id="]').filter(reelShown);
    const roots=links.filter(a=>reelLink(a.href,post));
    const main=visibleAll(document,'main,[role=main]');
    if (!links.length && !openedReel && !finalPass && main.length===1 && document.readyState!=='loading' &&
        !visibleAll(document,'[role=dialog]').length && !visibleAll(main[0],editorSelector).length) {
      const button=reelCommentControl(main[0]);
      if (button) { openedReel=post; button.click(); return fail('PanelOpening',true); }
    }
    const candidates=new Map();
    let reason=roots.length?'TextNotVisible':'CommentNotVisible';
    for (const link of roots) {
      const id=reelLink(link.href,post);
      if (spec.comment_id && id!==spec.comment_id) continue;
      let row=link.closest(reelRow);
      if (!row) {
        for (let p=link.parentElement,i=0;p && p!==document.body && i<10;p=p.parentElement,i++) {
          if (p.querySelector('form,textarea,[role=textbox]') || p.querySelectorAll('a[href*="comment_id="]').length>1) break;
          if (visibleAll(p,'button,[role=button]').some(b=>/^(回复|回覆|回應|Reply)$/i.test(text(b)))) { row=p;break; }
        }
      }
      if (!row || !reelShown(row) || row.querySelector('form,textarea,[role=textbox]')) continue;
      const local = el => reelShown(el) && (!el.closest(reelRow) || el.closest(reelRow)===row);
      const own=visibleAll(row,'a[href]').filter(local);
      const bodies=visibleAll(row,'[dir=auto],span').filter(el=>local(el) && !el.closest('a,button,[role=button],time') &&
        !el.querySelector('a,button,time,[role=button],'+reelRow));
      // Use the complete outer body, not a matching substring in a longer comment.
      const outer=bodies.filter(el=>!bodies.some(b=>b!==el&&b.contains(el)));
      const exact=outer.filter(n=>bodyWithEmoji(n)===spec.text);
      if (!exact.length) continue;
      if (exact.length!==1 || candidates.has(id) && candidates.get(id).row!==row) return fail('AmbiguousComment');
      if (/(?:待審核|待审核|等待管理|審核中|审核中|已隐藏|已隱藏|pending (?:admin |group )?(?:approval|review)|awaiting approval|hidden by|comment (?:is )?hidden)/i.test(text(row))) return fail('ModerationOrHidden');
      const native=own.filter(a=>safeFB(a.href)?.pathname.replace(/\/$/,'')===post);
      if (!native.length || native.some(a=>reelLink(a.href,post)!==id)) return fail('ConflictingLinks');
      // Examine author anchors before the timestamp/body, never mentions inside the body.
      const profiles=new Set();
      for (const a of own) {
        if (a===link || (a.compareDocumentPosition(exact[0]) & Node.DOCUMENT_POSITION_PRECEDING)) break;
        const u=safeFB(a.href);
        if (!u || u.searchParams.has('reply_comment_id')) continue;
        if (u.pathname==='/profile.php') {
          const ids=u.searchParams.getAll('id');
          if (ids.length!==1 || !numberId(ids[0])) return fail('AuthorAmbiguous');
          profiles.add(u.origin+'/profile.php?id='+ids[0]);
        } else if (/^\/[\w.-]+\/?$/.test(u.pathname) && !/^\/(?:me|reel|watch|photo|groups|share|login|home)(\/|\.php|$)/i.test(u.pathname))
          profiles.add(u.origin+u.pathname.replace(/\/$/,''));
      }
      if (profiles.size>1) return fail('AuthorAmbiguous');
      const author=[...profiles][0]||'';
      if (author && !facebookReceiptAuthor(author,config)) return fail('AuthorMismatch');
      const time=link.querySelector('time[datetime]');
      let epoch=time && Date.parse(time.dateTime)/1000;
      // Only use date labels from this comment or its linked tooltip, never a nested reply.
      const labels = [link.getAttribute('aria-label'),link.title];
      for (const token of (link.getAttribute('aria-describedby')||'').split(/\s+/).filter(Boolean)) {
        const tip = document.getElementById(token);
        if (tip && reelShown(tip) && tip.getAttribute('role')==='tooltip') labels.push(text(tip));
      }
      for (const el of visibleAll(row,'div,span,time,abbr,a').filter(local)) {
        if (el.closest(reelRow)!==link.closest(reelRow) || el.contains(exact[0]) || exact[0].contains(el) ||
            el.querySelector(reelRow) || el.closest('button,[role=button]')) continue;
        if (el.closest('a') && el.closest('a')!==link) continue;
        labels.push(text(el));
      }
      const dates=[...new Set(labels.filter(Boolean).map(s=>s.trim()).filter(s=>/^\d{4}年\d+月\d+日.{0,16}\d{1,2}:\d{2}$/.test(s)))];
      if (dates.length>1) return fail('TimeAmbiguous');
      if (!epoch && !dates.length && !finalPass && !hoveredTimes.has(link)) {
        hoveredTimes.add(link);
        link.dispatchEvent(new MouseEvent('mouseover',{bubbles:true,view:window}));
      }
      candidates.set(id,{row,data:{comment_id:id,reference:link.href,author,body:bodyWithEmoji(exact[0]),
        timestamp:epoch||null,minute:dates.length===1?dates[0]:'',target:spec.target,visible:true}});
    }
    if (candidates.size!==1) return fail(candidates.size?'AmbiguousComment':reason,!candidates.size);
    const result=[...candidates.values()][0].data;
    if (!result.minute && !result.timestamp && !finalPass) return fail('TimePending',true);
    return {reason:'Observed',...result};
  }

  chrome.runtime.onMessage.addListener((message, sender, respond) => {
    if (sender.id !== chrome.runtime.id || !message?.type?.startsWith("ap-")) return;
    try {
      if (message.type === "ap-build") {
        return respond({content: "92fc952fcfba2ef3da16e4e056d15e00d0012dfc15b5343f76f34417dadefba5", profile: globalThis.__apProfileBuild});
      }
      const {job, config} = message;
      if (message.type === "ap-read-facebook") {
        return respond(readFacebook(message.targetUrl, message.finalPass));
      }
      if (message.type === "ap-read-instagram") {
        return respond(readInstagram(message.targetUrl, message.finalPass));
      }
      if (message.type === "ap-reel-row") return respond(readReelProof(message.spec,config,message.finalPass));
      if (message.type === "ap-reel-activity") return respond(ownActivity(message.spec,config));
      if (message.type === "ap-read-receipt") return respond(receipt(job, config));
      if (message.type === "ap-inspect-context") {
        const observed = inspect(job);
        return respond({ready: observed.ready, waiting: observed.waiting, reason: observed.reason, source_quote: observed.source_quote});
      }
      if (message.type === "ap-fill") {
        prepared = undefined;
        const observed = inspect(job);
        if (!observed.ready) return respond({ready: false, waiting: observed.waiting, reason: observed.reason});
        const {editor} = observed;
        const initial = editor.value ?? text(editor);
        if (initial && initial !== job.payload.text) return respond({ready:false, reason:"ExistingDraft"});
        if (!initial) {
          if (location.hostname === "www.facebook.com") {
            editor.click();
            if (!editor.isConnected) return respond({ready:false, waiting:true, reason:"DesktopEditorRemounted"});
          }
          editor.focus({preventScroll: true});
          if (!editor.isConnected || editor.disabled || editor.readOnly || document.activeElement !== editor) {
            return respond({ready: false, waiting: true, reason: "DesktopEditorFocusUnavailable"});
          }
          const focusedText = editor.value ?? text(editor);
          if (focusedText && focusedText !== job.payload.text) return respond({ready: false, reason: "ExistingDraft"});
          if (!focusedText) {
            if (editor.tagName === "TEXTAREA") {
              editor.setSelectionRange(0, 0);
            } else {
              const caret = document.createRange();
              caret.selectNodeContents(editor);
              caret.collapse(true);
              const selection = document.getSelection();
              if (!selection) return respond({ready: false, waiting: true, reason: "DesktopEditorFocusUnavailable"});
              selection.removeAllRanges();
              selection.addRange(caret);
            }
            document.execCommand("insertText", false, job.payload.text);
          }
        }
        if (initial === job.payload.text && location.hostname === "www.facebook.com" &&
            document.activeElement !== editor) {
          editor.focus({preventScroll:true});
          if (document.activeElement !== editor) return respond({ready:false,waiting:true,reason:"DesktopEditorFocusUnavailable"});
        }
        if (!editor.isConnected || (editor.value ?? text(editor)) !== job.payload.text) {
          return respond({ready: false, waiting: true, reason: "DesktopEditorValueNotRetained"});
        }
        const buttons = submitButtons(observed.scope, editor);
        if (!buttons.length) return respond({ready:false, waiting:true, reason:"SubmitControlUnavailable"});
        if (buttons.length !== 1) return respond({ready:false, reason:"UniqueReplyControlsRequired"});
        if (disabledControl(buttons[0])) {
          return respond({ready:false, waiting:true, reason:"SubmitControlDisabled"});
        }
        prepared = {id: job.item_id, ...observed, button:buttons[0], text: job.payload.text};
        return respond({ready: true});
      }
      if (message.type === "ap-submit") {
        if (!prepared || prepared.id !== job.item_id || used.has(job.item_id) ||
            !prepared.editor.isConnected || !prepared.button.isConnected ||
            (prepared.editor.value ?? text(prepared.editor)) !== prepared.text ||
            disabledControl(prepared.button) || disabledControl(prepared.editor) ||
            !visible(prepared.button) || targetKey(location.href) !== targetKey(job.payload.target)) {
          return respond({submitted: false});
        }
        if (job.payload.action === "comment" || instagramMedia(new URL(job.payload.target))) {
          const current = inspect(job);
          const controls = submitButtons(prepared.scope, prepared.editor);
          if (!current.ready || current.editor !== prepared.editor || current.scope !== prepared.scope ||
              current.article !== prepared.article ||
              controls.length !== 1 || controls[0] !== prepared.button) return respond({submitted: false});
        } else if (location.hostname === "www.facebook.com" && [...prepared.scope.querySelectorAll('span,[dir=auto]')].some(node => (
          visible(node) && !node.contains(prepared.editor) && !prepared.editor.contains(node) && normalize(text(node)) === normalize(prepared.text)
        ))) {
          return respond({submitted: false});
        }
        used.add(job.item_id);
        prepared.button.click();
        return respond({submitted: true});
      }
      respond({ready: false});
    } catch {
      respond({ready: false, waiting: document.readyState !== "complete", reason: "DesktopContentScriptError"});
    }
  });
})();
